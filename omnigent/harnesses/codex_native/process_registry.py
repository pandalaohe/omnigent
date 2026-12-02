"""Crash-safe process registry for native Codex app-server children."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass
from pathlib import Path

from filelock import FileLock

from omnigent._platform import IS_WINDOWS
from omnigent.harnesses.codex_native.state import _codex_native_state_root
from omnigent.inner import _proc
from omnigent.native import owner_claim, windows_processes

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)
_REGISTRY_FILE = "process-registry.json"
_OWNER_LOCK_DIR = "process-owners"
_TAG_ARG_PREFIX = "omnigent_crash_teardown_tag="
# Seconds to wait after SIGTERM before escalating a process group to SIGKILL.
_PROCESS_GROUP_GRACE_S = 1.5
_PROCESS_GROUP_POLL_S = 0.05
# Model-probe tag family and how long a probe may run before an
# orphaned-to-init process counts as stranded:
# app_server._MODEL_CATALOG_PROBE_TIMEOUT_SECONDS (30 s) plus a wide margin.
_MODEL_PROBE_TAG_PREFIX = "codex-model-probe-"
_MODEL_PROBE_ORPHAN_MIN_AGE_S = 300.0
_REGISTRY_LOCK_TIMEOUT_S = 10.0
_REGISTRY_LOCK_POLL_S = 0.01


class _RegistryLockTimeout(TimeoutError):
    """Raised when the shared process registry lock stays contended past its deadline."""

    def __init__(self, lock_path: Path, holder_pid: int | None) -> None:
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        holder_detail = f" (holder pid={holder_pid})" if holder_pid is not None else ""
        super().__init__(f"Codex process registry lock timed out: {lock_path}{holder_detail}")


def _write_registry_lock_holder_pid(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f" {os.getpid()}\n".encode("ascii"))


def _clear_registry_lock_holder_pid(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)


def _read_registry_lock_holder_pid(lock_path: Path) -> int | None:
    try:
        with open(lock_path, "rb", buffering=0) as handle:
            try:
                raw = handle.read(64)
            except OSError:
                # Windows mandatory byte-0 lock allows reading the PID written at offset 1+.
                handle.seek(1)
                raw = handle.read(64)
    except OSError:
        return None
    text = raw.decode("ascii", errors="ignore").strip()
    if not text or not text.isdigit():
        return None
    pid = int(text)
    return pid if pid > 0 else None


def log_registry_lock_timeout(operation: str, error: TimeoutError) -> None:
    """Log one warning naming the lock path and holder PID when a registry lock times out."""
    if isinstance(error, _RegistryLockTimeout):
        lock_path = error.lock_path
        holder_pid = error.holder_pid
    else:
        lock_path = Path(f"{codex_native_process_registry_path()}.lock")
        holder_pid = _read_registry_lock_holder_pid(lock_path)
    if holder_pid is not None:
        _logger.warning(
            "codex-native process registry %s skipped: lock %s busy (holder pid=%d)",
            operation,
            lock_path,
            holder_pid,
        )
    else:
        _logger.warning(
            "codex-native process registry %s skipped: lock %s busy (holder pid=unknown)",
            operation,
            lock_path,
        )


def _model_probe_tag_prefix() -> str:
    root = str(_codex_native_state_root().resolve()).encode("utf-8")
    return f"{_MODEL_PROBE_TAG_PREFIX}{hashlib.sha256(root).hexdigest()[:8]}-"


def codex_model_probe_session_tag() -> str:
    """Create a probe tag scoped to this native state root."""
    return f"{_model_probe_tag_prefix()}{uuid.uuid4().hex}"


@dataclass(frozen=True)
class CodexNativeProcessEntry:
    """
    One crash-reapable native Codex subprocess registry entry.

    :param pid: Child process id.
    :param pgid: Child process group id.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param session_tag: Unique tag also embedded in the child command line.
    :param process_start_identity: Kernel-backed process birth identity used
        to distinguish the registered child from a later process reusing its
        PID. ``None`` is accepted for entries written by older versions.
    :param owner_lock_path: Lock file held by the parent while it owns
        the child. If the lock is still held during reconciliation, the
        child is a live sibling and must not be reaped.
    """

    pid: int
    pgid: int
    tmux_session_name: str | None
    session_tag: str
    process_start_identity: str | None = None
    owner_lock_path: str | None = None


def _unlink_windows_owner_evidence(lock_path: Path, *, include_lock: bool = False) -> None:
    """Remove Windows ``.owner`` and tree census files beside *lock_path*."""
    with contextlib.suppress(OSError):
        lock_path.with_name(lock_path.name + ".owner").unlink()
    if include_lock:
        with contextlib.suppress(OSError):
            lock_path.unlink()
    for record in lock_path.parent.glob(f"{lock_path.name}.*.tree.json"):
        with contextlib.suppress(OSError):
            record.unlink()


def cleanup_windows_owner_evidence(owner_lock_path: Path, *, check_registry: bool = True) -> None:
    """Remove Windows ``.owner`` and tree census files if *owner_lock_path* is unregistered."""
    if not IS_WINDOWS:
        return
    if not check_registry:
        _unlink_windows_owner_evidence(owner_lock_path)
        return
    # Keep ownership evidence if a failed teardown left a registry entry.
    try:
        with _registry_lock(codex_native_process_registry_path()):
            entries = _read_registry(codex_native_process_registry_path())
            if entries is not None and not any(
                entry.owner_lock_path == str(owner_lock_path) for entry in entries
            ):
                _unlink_windows_owner_evidence(owner_lock_path)
    except _RegistryLockTimeout as error:
        log_registry_lock_timeout("owner cleanup", error)


@dataclass
class CodexNativeProcessOwnerLock:
    """
    Kernel-backed liveness handle for a native Codex launcher process.

    :param path: Path to the owner lock file.
    :param fd: Open descriptor; POSIX holds a flock, Windows records an owner claim.
    """

    path: Path
    fd: int

    def close(
        self,
        *,
        check_registry: bool = True,
        cleanup_windows_evidence: bool = True,
    ) -> None:
        """
        Release the owner lock.

        :param check_registry: Whether Windows cleanup verifies the registry before
            removing ``.owner`` and tree census evidence. Pass ``False`` when the
            entry was never registered.
        :param cleanup_windows_evidence: Whether to inspect/remove Windows ``.owner``
            and tree census files. Pass ``False`` when registry cleanup could not
            settle or timed out so evidence stays intact without another lock wait.
        :returns: None.
        """
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self.fd)
        with contextlib.suppress(OSError):
            self.path.unlink()
        if cleanup_windows_evidence:
            cleanup_windows_owner_evidence(self.path, check_registry=check_registry)


def codex_native_process_registry_path() -> Path:
    """
    Return the stable on-disk registry file path.

    :returns: Registry path under the existing codex-native state root.
    """
    return _codex_native_state_root() / _REGISTRY_FILE


def acquire_codex_native_process_owner_lock() -> CodexNativeProcessOwnerLock | None:
    """
    Acquire a per-launcher owner lock for crash-safe reconciliation.

    The lock is intentionally held by an open file descriptor for the
    launcher process lifetime. If the launcher crashes, the OS releases
    the flock, making its children eligible for the next reconciliation
    sweep. A healthy concurrent launcher still holds the lock, so its
    child entries are skipped even when their child PID/tag are live.
    Windows records the launcher's boot-qualified PID alongside the lock instead.

    :returns: Held owner lock, or ``None`` if it could not be created.
    """
    if fcntl is None and not IS_WINDOWS:
        return None
    root = _codex_native_state_root() / _OWNER_LOCK_DIR
    fd: int | None = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / f"{uuid.uuid4().hex}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
        if IS_WINDOWS:
            owner_claim.write_owner_claim(root, filename=path.name + ".owner")
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _logger.warning("codex-native process owner lock create failed", exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None
    assert fd is not None
    return CodexNativeProcessOwnerLock(path=path, fd=fd)


def codex_native_session_tag_cmdline_arg(session_tag: str) -> str:
    """
    Carry the crash-reap tag in a recognized Codex telemetry setting.

    :param session_tag: Unique per-process tag.
    :returns: Command-line marker value.
    :raises ValueError: If *session_tag* is empty.
    """
    if not session_tag:
        raise ValueError("session_tag must be non-empty")
    return f"otel.environment={json.dumps(f'{_TAG_ARG_PREFIX}{session_tag}')}"


def _cmdline_has_teardown_tag(command: str, session_tag: str, *, prefix: bool = False) -> bool:
    # Legacy children can outlive an upgrade, so retain their bare markers.
    legacy = f"{_TAG_ARG_PREFIX}{session_tag}"
    wrapped = codex_native_session_tag_cmdline_arg(session_tag)
    needles = (legacy, wrapped[:-1] if prefix else wrapped)
    return any(
        token.startswith(needles) if prefix else token in needles for token in command.split()
    )


def register_codex_native_process(
    *,
    pid: int,
    pgid: int,
    session_tag: str,
    owner_lock_path: Path | str | None,
    tmux_session_name: str | None = None,
    registry_path: Path | None = None,
    lock_deadline: float | None = None,
    raise_on_lock_timeout: bool | None = None,
) -> bool:
    """
    Add or replace one native Codex process registry entry.

    :param pid: Child process id.
    :param pgid: Child process group id.
    :param session_tag: Unique tag embedded in the child command line.
    :param owner_lock_path: Lock file held by the launcher process.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param registry_path: Test override for the registry file path.
    :param lock_deadline: Optional monotonic deadline for probe registration.
    :param raise_on_lock_timeout: Whether a lock timeout raises instead of
        logging a warning and returning ``False``. Defaults to ``True`` when
        *lock_deadline* is set, ``False`` otherwise.
    :returns: Whether the entry was written.
    """
    if pid <= 0 or pgid <= 0 or not session_tag:
        return False
    entry = CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=_process_start_identity(pid),
        owner_lock_path=str(owner_lock_path) if owner_lock_path is not None else None,
    )
    path = registry_path or codex_native_process_registry_path()
    strict_timeout = (
        lock_deadline is not None if raise_on_lock_timeout is None else raise_on_lock_timeout
    )
    try:
        with _registry_lock(path, deadline=lock_deadline):
            current = _read_registry(path)
            if current is None or (
                lock_deadline is not None and time.monotonic() >= lock_deadline
            ):
                return False
            entries = [existing for existing in current if existing.session_tag != session_tag]
            entries.append(entry)
            return _write_registry(path, entries)
    except _RegistryLockTimeout as error:
        if strict_timeout:
            raise
        log_registry_lock_timeout("registration", error)
        return False


def unregister_codex_native_process(
    session_tag: str,
    *,
    registry_path: Path | None = None,
    raise_on_lock_timeout: bool = False,
) -> None:
    """
    Remove one native Codex process registry entry.

    :param session_tag: Unique per-process registry tag.
    :param registry_path: Test override for the registry file path.
    :param raise_on_lock_timeout: Whether to propagate registry lock timeouts.
    :returns: None.
    """
    if not session_tag:
        return
    path = registry_path or codex_native_process_registry_path()
    try:
        with _registry_lock(path):
            current = _read_registry(path)
            if current is None:
                return
            entries = [entry for entry in current if entry.session_tag != session_tag]
            _write_registry(path, entries)
    except _RegistryLockTimeout as error:
        if raise_on_lock_timeout:
            raise
        log_registry_lock_timeout("unregistration", error)


def reconcile_codex_native_process_registry(
    *,
    registry_path: Path | None = None,
    lock_deadline: float | None = None,
    raise_on_lock_timeout: bool = False,
) -> int:
    """
    Reap crash-leftover native Codex children recorded by prior runs.

    PID reuse is guarded by comparing the process birth identity recorded at
    spawn. Older entries without that identity retain the command-line tag
    fallback. Takes a non-blocking cross-process sweep lock before collecting so
    concurrent reconcilers never double-reap, collects under the registry lock,
    reaps outside it, and re-takes the registry lock to merge survivors so slow
    reaping cannot block launches or drop concurrently registered entries.

    :param registry_path: Test override for the registry file path.
    :param lock_deadline: Optional monotonic deadline for the initial collection lock.
    :param raise_on_lock_timeout: Whether to propagate registry lock timeouts.
    :returns: Number of reaped process trees.
    """
    path = registry_path or codex_native_process_registry_path()
    with _reconcile_sweep_lock(path) as sweep_acquired:
        if not sweep_acquired:
            return 0
        try:
            with _registry_lock(path, deadline=lock_deadline):
                entries = _read_registry(path)
        except _RegistryLockTimeout as error:
            if raise_on_lock_timeout:
                raise
            log_registry_lock_timeout("reconciliation", error)
            return 0
        if not entries:
            return 0

        reaped = 0
        removed_by_tag: dict[str, CodexNativeProcessEntry] = {}
        windows_scan_loaded = False
        windows_scan: _WindowsTaggedScan | None = None

        def _cached_windows_scan() -> _WindowsTaggedScan | None:
            nonlocal windows_scan_loaded, windows_scan
            if not windows_scan_loaded:
                windows_scan = _scan_windows_tagged_processes()
                windows_scan_loaded = True
            return windows_scan

        for entry in entries:
            if _owner_lock_held(entry.owner_lock_path):
                continue
            if IS_WINDOWS:
                result = _reap_windows_entry(entry, get_scan=_cached_windows_scan)
                if result is None:
                    continue
                if result:
                    reaped += 1
                removed_by_tag[entry.session_tag] = entry
                continue
            matches_entry = _process_matches_entry(entry)
            if matches_entry is None:
                continue
            if not matches_entry:
                # The recorded leader is gone, but the tree it wrapped can
                # outlive it: reap a tagged survivor in the same group before
                # dropping the entry.
                result = _reap_tagged_group_survivors(entry)
                if result is None:
                    continue
                if result:
                    reaped += 1
                    _reap_tmux_session(entry.tmux_session_name)
                removed_by_tag[entry.session_tag] = entry
                continue
            result = _terminate_process_group(entry)
            if not result:
                continue
            reaped += 1
            _reap_tmux_session(entry.tmux_session_name)
            removed_by_tag[entry.session_tag] = entry

        if not removed_by_tag:
            return reaped

        try:
            with _registry_lock(path):
                current = _read_registry(path)
                if current is None:
                    return reaped
                merged = [
                    entry for entry in current if removed_by_tag.get(entry.session_tag) != entry
                ]
                saved = True if len(merged) == len(current) else _write_registry(path, merged)
                if saved and IS_WINDOWS:
                    surviving_locks = {
                        survivor.owner_lock_path
                        for survivor in merged
                        if survivor.owner_lock_path is not None
                    }
                    for entry in removed_by_tag.values():
                        if entry.owner_lock_path and entry.owner_lock_path not in surviving_locks:
                            _unlink_windows_owner_evidence(
                                Path(entry.owner_lock_path), include_lock=True
                            )
        except _RegistryLockTimeout as error:
            if raise_on_lock_timeout:
                raise
            log_registry_lock_timeout("reconciliation writeback", error)
        return reaped


@dataclass(frozen=True)
class _WindowsTaggedScan:
    """One process-table snapshot of same-user processes carrying teardown tags."""

    by_tag: dict[str, list[tuple[int, float]]]
    complete: bool


def _scan_windows_tagged_processes() -> _WindowsTaggedScan | None:
    """Scan same-user Windows processes once for crash-teardown tag arguments.

    Protected/system/other-account processes routinely raise ``AccessDenied`` on
    ``username()`` on Windows and can never belong to this launcher, so they
    are skipped. ``AccessDenied`` on ``cmdline()`` or ``create_time()`` after
    confirming the process belongs to the current user marks the scan
    incomplete so reconciliation retains the entry for retry.
    """
    try:
        username = windows_processes.psutil.Process().username()
        by_tag: dict[str, list[tuple[int, float]]] = {}
        complete = True
        own_pid = os.getpid()
        for process in windows_processes.psutil.process_iter():
            if process.pid == own_pid:
                continue
            try:
                proc_user = process.username()
            except (windows_processes.psutil.NoSuchProcess, windows_processes.psutil.AccessDenied):
                continue
            if proc_user != username:
                continue
            try:
                cmdline = process.cmdline()
            except windows_processes.psutil.NoSuchProcess:
                continue
            except windows_processes.psutil.AccessDenied:
                complete = False
                continue
            matched_args = {arg for arg in cmdline if _TAG_ARG_PREFIX in arg}
            if not matched_args:
                continue
            try:
                started = process.create_time()
            except windows_processes.psutil.NoSuchProcess:
                continue
            except windows_processes.psutil.AccessDenied:
                complete = False
                continue
            for arg in matched_args:
                by_tag.setdefault(arg, []).append((process.pid, started))
        return _WindowsTaggedScan(by_tag=by_tag, complete=complete)
    except windows_processes.psutil.Error:
        return None


def _windows_tagged_matches(scan: _WindowsTaggedScan, session_tag: str) -> list[tuple[int, float]]:
    needles = (
        f"{_TAG_ARG_PREFIX}{session_tag}",
        codex_native_session_tag_cmdline_arg(session_tag),
    )
    seen: dict[tuple[int, float], None] = {}
    for needle in needles:
        for match in scan.by_tag.get(needle, ()):
            seen[match] = None
    return list(seen)


def _record_members(record_path: Path | None) -> set[tuple[int, float]]:
    if record_path is None:
        return set()
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    members = data.get("members") if isinstance(data, dict) else None
    if not isinstance(members, list):
        return set()
    result: set[tuple[int, float]] = set()
    for item in members:
        if isinstance(item, dict):
            pid, birth = item.get("pid"), item.get("create_time")
            if type(pid) is int and isinstance(birth, (int, float)):
                result.add((pid, float(birth)))
    return result


def _reap_windows_tagged_matches(
    matches: list[tuple[int, float]],
    *,
    lock_path: Path | None,
) -> bool:
    complete = True
    reaped_members: set[tuple[int, float]] = set()
    for pid, started in matches:
        if (pid, float(started)) in reaped_members:
            continue
        record = (
            lock_path.with_name(f"{lock_path.name}.{pid}.tree.json")
            if lock_path is not None
            else None
        )
        if not windows_processes.reap_tree(pid, started, record_path=record):
            complete = False
        else:
            reaped_members.update(_record_members(record))
    return complete


def reap_windows_tagged_processes(
    session_tag: str,
    *,
    owner_lock_path: Path | str | None = None,
) -> bool:
    """Confirm no same-user Windows process still carries *session_tag*, reaping survivors.

    :param session_tag: Exact teardown tag embedded in child argv.
    :param owner_lock_path: Optional launcher lock path used for durable tree census files.
    :returns: ``True`` only when the scan completed and no tagged survivor remains.
    """
    if not IS_WINDOWS or not session_tag:
        return False
    lock_path = Path(owner_lock_path) if owner_lock_path is not None else None
    if lock_path is not None:
        for record in lock_path.parent.glob(f"{lock_path.name}.*.tree.json"):
            if not windows_processes.reap_record(record):
                return False
    scan = _scan_windows_tagged_processes()
    if scan is None:
        return False
    matches = _windows_tagged_matches(scan, session_tag)
    reaped_ok = _reap_windows_tagged_matches(matches, lock_path=lock_path)
    return scan.complete and reaped_ok


def _reap_windows_entry(
    entry: CodexNativeProcessEntry,
    *,
    get_scan: Callable[[], _WindowsTaggedScan | None] = _scan_windows_tagged_processes,
) -> bool | None:
    """Use a qualified dead owner and whole argv tags instead of POSIX groups."""
    if not entry.owner_lock_path:
        return None
    lock_path = Path(entry.owner_lock_path)
    claim = owner_claim.read_owner_claim(lock_path.parent, filename=lock_path.name + ".owner")
    if claim is None or not owner_claim.owner_is_gone(claim, process_alive=_pid_alive):
        return None
    if not entry.process_start_identity or not entry.process_start_identity.startswith("windows:"):
        return None
    try:
        birth = float(entry.process_start_identity.removeprefix("windows:"))
    except ValueError:
        return None
    reaped = False
    for record in lock_path.parent.glob(f"{lock_path.name}.*.tree.json"):
        if not windows_processes.reap_record(record):
            return None
        reaped = True
    if _pid_alive(entry.pid):
        current_identity = _process_start_identity(entry.pid)
        if current_identity is None:
            if _pid_alive(entry.pid):
                return None
        elif current_identity == entry.process_start_identity:
            record = lock_path.with_name(f"{lock_path.name}.{entry.pid}.tree.json")
            return (
                True if windows_processes.reap_tree(entry.pid, birth, record_path=record) else None
            )
    # The launcher shim exited (or its PID was reused), but a tagged app-server may survive.
    scan = get_scan()
    if scan is None:
        return None
    matches = _windows_tagged_matches(scan, entry.session_tag)
    reaped_ok = _reap_windows_tagged_matches(matches, lock_path=lock_path)
    return bool(matches) or reaped if scan.complete and reaped_ok else None


@contextlib.contextmanager
def _exclusive_file_lock(
    lock_path: Path,
    *,
    deadline: float | None,
    blocking: bool,
    fallback_on_oserror: bool,
) -> Generator[bool, None, None]:
    """Acquire an exclusive lock on *lock_path* across threads and processes."""
    effective_deadline = (
        time.monotonic() + _REGISTRY_LOCK_TIMEOUT_S if deadline is None else deadline
    )
    if IS_WINDOWS:
        lock: FileLock | None = None
        acquired_proxy = None
        try:
            lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = FileLock(str(lock_path))
            if blocking:
                timeout = max(0.0, effective_deadline - time.monotonic())
                acquired_proxy = lock.acquire(timeout=timeout, poll_interval=_REGISTRY_LOCK_POLL_S)
            else:
                acquired_proxy = lock.acquire(blocking=False)
        except TimeoutError as error:
            if blocking:
                raise _RegistryLockTimeout(
                    lock_path, _read_registry_lock_holder_pid(lock_path)
                ) from error
        except OSError:
            if blocking or not fallback_on_oserror:
                raise
            _logger.warning("codex-native process lock failed", exc_info=True)
            yield True
            return
        if acquired_proxy is None:
            yield False
            return
        with acquired_proxy:
            fd = getattr(getattr(lock, "_context", None), "lock_file_fd", None)
            has_fd = isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0
            if has_fd:
                _write_registry_lock_holder_pid(fd)
            try:
                yield True
            finally:
                if has_fd:
                    _clear_registry_lock_holder_pid(fd)
        return
    if fcntl is None:
        if deadline is not None and blocking:
            raise OSError("Codex probe registry lock is unavailable")
        yield True
        return
    acquired = True
    fd: int | None = None
    try:
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if not blocking:
                    acquired = False
                    break
                remaining = effective_deadline - time.monotonic()
                if remaining <= 0:
                    raise _RegistryLockTimeout(
                        lock_path, _read_registry_lock_holder_pid(lock_path)
                    ) from error
                time.sleep(min(_REGISTRY_LOCK_POLL_S, remaining))
        if acquired:
            _write_registry_lock_holder_pid(fd)
        else:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
    except _RegistryLockTimeout:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
        raise
    except OSError:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
        if not fallback_on_oserror or (deadline is not None and blocking):
            raise
        _logger.warning("codex-native process registry lock failed", exc_info=True)
    try:
        yield acquired
    finally:
        if fd is not None:
            _clear_registry_lock_holder_pid(fd)
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


@contextlib.contextmanager
def _reconcile_sweep_lock(path: Path) -> Generator[bool, None, None]:
    """Try non-blocking exclusive sweep ownership so concurrent reconciles skip."""
    with _exclusive_file_lock(
        Path(f"{path}.sweep.lock"),
        deadline=0.0,
        blocking=False,
        fallback_on_oserror=True,
    ) as acquired:
        yield acquired


@contextlib.contextmanager
def _registry_lock(path: Path, *, deadline: float | None = None) -> Generator[None, None, None]:
    """
    Serialize the read-modify-write on the shared registry file with a bounded wait.

    The registry is a single host-global file mutated by every concurrent
    launcher, so an unlocked read-modify-write can drop an entry written by
    another launcher between its read and its write — leaving an orphan that
    crash reconciliation can never reap. Uses non-blocking ``LOCK_NB`` polling
    (POSIX) or bounded ``FileLock`` acquisition (Windows), recording the holder
    PID in the lock file for diagnostics and raising :class:`_RegistryLockTimeout`
    on expiry without entering the protected section.

    :param path: Registry file path being mutated.
    :param deadline: Optional monotonic deadline; ``None`` uses
        ``_REGISTRY_LOCK_TIMEOUT_S``.
    :returns: Context manager guarding the mutation.
    """
    with _exclusive_file_lock(
        Path(f"{path}.lock"),
        deadline=deadline,
        blocking=True,
        fallback_on_oserror=True,
    ):
        yield


def _read_registry(path: Path) -> list[CodexNativeProcessEntry] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError):
        _logger.warning("codex-native process registry read failed", exc_info=True)
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        _logger.warning("codex-native process registry JSON is malformed; ignoring")
        return None
    if not isinstance(payload, list):
        return None
    entries: list[CodexNativeProcessEntry] = []
    for item in payload:
        entry = _entry_from_json(item)
        if entry is None:
            return None
        entries.append(entry)
    return entries


def _write_registry(path: Path, entries: list[CodexNativeProcessEntry]) -> bool:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = []
        for entry in entries:
            item = asdict(entry)
            if entry.process_start_identity is None:
                item.pop("process_start_identity")
            payload.append(item)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        _logger.warning("codex-native process registry write failed", exc_info=True)
        return False


def _entry_from_json(item: object) -> CodexNativeProcessEntry | None:
    if not isinstance(item, dict):
        return None
    pid = item.get("pid")
    pgid = item.get("pgid")
    session_tag = item.get("session_tag")
    process_start_identity = item.get("process_start_identity")
    tmux_session_name = item.get("tmux_session_name")
    owner_lock_path = item.get("owner_lock_path")
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not isinstance(pgid, int) or pgid <= 0:
        return None
    if not isinstance(session_tag, str) or not session_tag:
        return None
    if process_start_identity is not None and not isinstance(process_start_identity, str):
        process_start_identity = None
    if tmux_session_name is not None and not isinstance(tmux_session_name, str):
        tmux_session_name = None
    if owner_lock_path is not None and not isinstance(owner_lock_path, str):
        owner_lock_path = None
    return CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=process_start_identity,
        owner_lock_path=owner_lock_path,
    )


def _owner_lock_held(owner_lock_path: str | None) -> bool:
    if IS_WINDOWS:
        if not owner_lock_path:
            return True
        path = Path(owner_lock_path)
        claim = owner_claim.read_owner_claim(path.parent, filename=path.name + ".owner")
        return claim is None or not owner_claim.owner_is_gone(claim, process_alive=_pid_alive)
    if not owner_lock_path:
        return False
    if fcntl is None:
        return False
    try:
        fd = os.open(owner_lock_path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        return False
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _pid_alive(pid: int) -> bool:
    if IS_WINDOWS:
        return _proc.process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_matches_entry(entry: CodexNativeProcessEntry) -> bool | None:
    if entry.process_start_identity is not None:
        current_identity = _process_start_identity(entry.pid)
        if current_identity is None:
            return None if _pid_alive(entry.pid) else False
        return current_identity == entry.process_start_identity
    if not _pid_alive(entry.pid):
        return False
    cmdline = _process_cmdline(entry.pid)
    if not cmdline:
        return None
    return _cmdline_has_teardown_tag(cmdline, entry.session_tag)


def _process_start_identity(pid: int) -> str | None:
    if IS_WINDOWS:
        birth = windows_processes.process_birth(pid)
        return f"windows:{birth}" if birth is not None else None
    proc_stat = Path("/proc") / str(pid) / "stat"
    with contextlib.suppress(OSError, IndexError):
        raw = proc_stat.read_text(encoding="utf-8")
        fields_after_name = raw.rsplit(")", 1)[1].split()
        start_ticks = fields_after_name[19]
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if boot_id:
            return f"linux:{boot_id}:{start_ticks}"
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "lstart="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    started_at = proc.stdout.strip()
    return f"ps:{started_at}" if proc.returncode == 0 and started_at else None


def _process_cmdline_has_tag(pid: int, session_tag: str) -> bool:
    cmdline = _process_cmdline(pid)
    return _cmdline_has_teardown_tag(cmdline, session_tag)


def _ps_output(columns: str) -> str | None:
    """Run ``ps`` with *columns*; return None when the snapshot fails."""
    try:
        # macOS ps passes raw argv bytes through, so decode leniently: one
        # foreign process with non-UTF-8 argv must not crash the reaper.
        proc = subprocess.run(
            ["ps", "-axww", "-o", columns],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
        return proc.stdout if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _ps_rows(columns: str, field_count: int) -> list[list[str]] | None:
    """Parse ``ps -o <columns>`` output into *field_count* whitespace-split rows."""
    rows: list[list[str]] = []
    output = _ps_output(columns)
    if output is None:
        return None
    for line in output.splitlines():
        fields = line.split(None, field_count - 1)
        if len(fields) == field_count:
            rows.append(fields)
    return rows


def _parse_ps_elapsed_seconds(value: str) -> float | None:
    """Parse a ``ps -o etime=`` value (``[[dd-]hh:]mm:ss``) into seconds."""
    text = value.strip()
    if not text:
        return None
    days = 0
    if "-" in text:
        day_text, _, text = text.partition("-")
        if not day_text.isdigit():
            return None
        days = int(day_text)
    parts = text.split(":")
    if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
        return None
    hours = int(parts[0]) if len(parts) == 3 else 0
    minutes, seconds = int(parts[-2]), int(parts[-1])
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _process_cmdline(pid: int) -> str:
    proc_cmdline = Path("/proc") / str(pid) / "cmdline"
    with contextlib.suppress(OSError):
        raw = proc_cmdline.read_bytes()
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _terminate_process_group(entry: CodexNativeProcessEntry) -> bool:
    if not _process_group_matches_entry(entry):
        return False
    return _reap_tagged_group_survivors(entry) is True


def _tagged_process_group_members(
    pgid: int, session_tag: str, *, prefix: bool = False
) -> list[int] | None:
    """Return same-UID group members carrying a whole teardown-tag token."""
    if os.name != "posix" or pgid <= 1 or pgid == os.getpgrp():
        return []
    rows = _ps_rows("pid=,pgid=,uid=,command=", 4)
    if rows is None:
        return None
    members: list[int] = []
    for pid_text, pgid_text, uid_text, command in rows:
        try:
            pid, member_pgid, uid = int(pid_text), int(pgid_text), int(uid_text)
        except ValueError:
            continue
        tagged = _cmdline_has_teardown_tag(command, session_tag, prefix=prefix)
        if member_pgid == pgid and uid == os.getuid() and tagged:
            members.append(pid)
    return members


def _reap_tagged_group_survivors(
    entry: CodexNativeProcessEntry,
    *,
    prefix: bool = False,
    grace_s: float | None = None,
) -> bool | None:
    """
    Reap a tagged member that outlived the entry's recorded group leader.

    :param entry: Registry entry whose recorded pid is already dead.
    :returns: True when a signalled group is confirmed gone, False when no
        tagged member remains, or None when observation or signalling fails.
    """
    if os.name != "posix" or entry.pgid <= 1 or entry.pgid == os.getpgrp():
        return False
    members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
    if members is None:
        return None
    if not members:
        return False
    try:
        os.killpg(entry.pgid, signal.SIGTERM)
    except ProcessLookupError:
        members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
        return None if members is None else not members
    except (PermissionError, OSError):
        return None
    deadline = time.monotonic() + (grace_s if grace_s is not None else _PROCESS_GROUP_GRACE_S)
    while time.monotonic() < deadline:
        members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
        if members is None:
            return None
        if not members:
            return True
        time.sleep(_PROCESS_GROUP_POLL_S)
    # This snapshot is the authorization for KILL, even if the leader died.
    members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
    if members is None:
        return None
    if not members:
        return True
    try:
        os.killpg(entry.pgid, signal.SIGKILL)
    except ProcessLookupError:
        members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
        return None if members is None else not members
    except (PermissionError, OSError):
        return None
    deadline = time.monotonic() + 1.0
    while True:
        members = _tagged_process_group_members(entry.pgid, entry.session_tag, prefix=prefix)
        if members is None:
            return None
        if not members:
            return True
        if time.monotonic() >= deadline:
            return None
        time.sleep(_PROCESS_GROUP_POLL_S)


def _process_group_matches_entry(entry: CodexNativeProcessEntry) -> bool:
    if os.name != "posix" or entry.pgid <= 1:
        return False
    try:
        current_pgid = os.getpgid(entry.pid)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return False
    return current_pgid == entry.pgid and current_pgid != os.getpgrp()


def _reap_tmux_session(tmux_session_name: str | None) -> None:
    if not tmux_session_name:
        return
    if _tmux_session_exists(tmux_session_name):
        _kill_tmux_session(tmux_session_name)


def _tmux_session_exists(tmux_session_name: str) -> bool:
    try:
        proc = subprocess.run(
            ["tmux", "has-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _kill_tmux_session(tmux_session_name: str) -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            ["tmux", "kill-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )


def _live_codex_app_server_processes(state_dir: Path) -> dict[int, int] | None:
    """
    Map live Codex app-server pids to pgids for *state_dir*'s session.

    Identity is the session state dir baked into the app-server command
    line (its ``-c`` config overrides name the bridge dir), which — unlike
    the argv0 crash tag — survives the npm shim's ``exec``.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.omnigent/codex-native/<sha256(session)[:32]>``.
    :returns: ``pid -> pgid`` for matching live processes, or ``None`` when
        the process table could not be listed (non-posix, or ``ps`` failed
        or exited nonzero).
    """
    if os.name != "posix":
        return None
    raw = str(state_dir)
    # The bridge MCP args reach the command line JSON-encoded (see
    # ``bridge.codex_mcp_config_overrides``), which escapes non-ASCII as
    # ``\uXXXX``: match that spelling too so a live owner is never missed.
    needles = {raw, json.dumps(raw)[1:-1]}
    try:
        # macOS ps passes raw argv bytes through, so decode leniently: one
        # foreign process with non-UTF-8 argv must not crash the caller.
        result = subprocess.run(
            ["ps", "-axww", "-o", "pid=,pgid=,command="],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        # An unsuccessful listing is unknown, never "no owner".
        return None
    listing = result.stdout or ""
    own_pgid = os.getpgid(0)
    matches: dict[int, int] = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        pid_text, pgid_text, command = parts
        try:
            pid, pgid = int(pid_text), int(pgid_text)
        except ValueError:
            continue
        # "app-server" scopes the match to the codex app-server itself (the
        # session's bridge MCP child also carries the state dir, but it is a
        # member of the app-server's process group and dies with it).
        if "app-server" not in command or not any(n in command for n in needles):
            continue
        if pid == os.getpid() or pgid <= 0 or pgid == own_pgid:
            continue
        matches[pid] = pgid
    return matches


def codex_native_process_alive_for_state_dir(state_dir: Path) -> bool:
    """
    Report whether a live Codex app-server is still bound to *state_dir*.

    :param state_dir: The session's codex-native state dir.
    :returns: ``True`` when a matching process is live — or when liveness
        could not be determined, so callers that need proof of death treat
        the unknown case as alive.
    """
    live = _live_codex_app_server_processes(state_dir)
    return live is None or bool(live)


def reap_codex_native_processes_for_state_dir(
    state_dir: Path,
    *,
    grace_s: float = 1.5,
) -> int:
    """
    Kill any live Codex app-server still bound to *state_dir*'s session.

    A runner that dies without finishing graceful shutdown (host restart,
    hard exit) strands its app-server: the process runs in its own
    session, survives, and keeps holding the codex thread's writer lock —
    so every later ``thread/resume`` for the session is refused with
    "already has an active writer". Launch time is when that matters, so
    the launch path calls this first. Matches (see
    :func:`_live_codex_app_server_processes` for the identity) are killed
    by process group, taking their bridge/hook children with them.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.omnigent/codex-native/<sha256(session)[:32]>``.
    :param grace_s: Seconds to wait after SIGTERM before escalating the
        survivors to SIGKILL, e.g. ``1.5``.
    :returns: Number of matched processes signalled.
    """
    victims = _live_codex_app_server_processes(state_dir)
    if not victims:
        return 0
    for pgid in sorted(set(victims.values())):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in victims):
        time.sleep(0.05)
    for pid, pgid in victims.items():
        if _pid_alive(pid):
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
    _logger.warning(
        "reaped %d stale codex app-server process(es) for state dir %s",
        len(victims),
        state_dir.name,
    )
    return len(victims)


def reap_orphaned_codex_model_probes(
    *,
    min_age_s: float = _MODEL_PROBE_ORPHAN_MIN_AGE_S,
    grace_s: float = _PROCESS_GROUP_GRACE_S,
) -> int:
    """
    Kill model-probe trees orphaned to init that outlived the probe budget.

    Registry-independent backstop for probes whose registry entry was lost.
    The scan requires ppid 1, this state root's model-probe tag prefix, the
    current user, and an age past the probe's bounded budget.

    :param min_age_s: Minimum process age in seconds before a match counts
        as stranded, e.g. ``300.0``.
    :param grace_s: Seconds to wait after SIGTERM before escalating the
        survivors to SIGKILL, e.g. ``1.5``.
    :returns: Number of selected processes whose tagged groups are confirmed gone.
    """
    if os.name != "posix":
        return 0
    tag_prefix = _model_probe_tag_prefix()
    own_uid = os.getuid()
    own_pgid = os.getpgrp()
    victims: dict[int, int] = {}
    rows = _ps_rows("pid=,ppid=,pgid=,uid=,etime=,command=", 6)
    if rows is None:
        return 0
    for pid_text, ppid_text, pgid_text, uid_text, etime_text, command in rows:
        try:
            pid, ppid, pgid, uid = (
                int(pid_text),
                int(ppid_text),
                int(pgid_text),
                int(uid_text),
            )
        except ValueError:
            continue
        if ppid != 1 or uid != own_uid or pid == os.getpid():
            continue
        if (
            pgid <= 1
            or pgid == own_pgid
            or not _cmdline_has_teardown_tag(command, tag_prefix, prefix=True)
        ):
            continue
        age_s = _parse_ps_elapsed_seconds(etime_text)
        if age_s is None or age_s < min_age_s:
            continue
        victims[pid] = pgid
    if not victims:
        return 0
    reaped = 0
    for pgid in sorted(set(victims.values())):
        entry = CodexNativeProcessEntry(0, pgid, None, tag_prefix)
        if _reap_tagged_group_survivors(entry, prefix=True, grace_s=grace_s):
            reaped += sum(group == pgid for group in victims.values())
    if reaped:
        _logger.warning("reaped %d orphaned codex model-probe process(es)", reaped)
    return reaped
