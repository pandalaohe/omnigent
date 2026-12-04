"""Cross-platform child-process spawning and tree teardown.

Historically omnigent terminated child agent processes by killing their POSIX
process group (``os.killpg``), which only works because children are spawned
with ``start_new_session=True`` so ``pid == pgid``. Neither process groups nor
``os.killpg`` exist on Windows, so this module centralizes the portable
equivalents:

* :func:`spawn_kwargs` — the ``Popen``/``create_subprocess_exec`` keyword args
  that put a child in its own group/session (so signals don't leak to the
  parent and the whole tree can be torn down).
* :func:`terminate_tree` / :func:`kill_tree` — recursively stop a process and
  all of its descendants, using the process-group fast path on POSIX and
  :mod:`psutil` walking on every platform.
* :func:`process_alive` — liveness check that doesn't rely on ``os.kill(pid, 0)``.
* :func:`run_isolated` — ``subprocess.run`` built on the above, so a timeout
  kills the child's whole tree instead of only the direct child.

:mod:`psutil` is already a core dependency, so the descendant walk needs no new
package.
"""

from __future__ import annotations

import ctypes
import logging
import ntpath
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Protocol, TypedDict

import psutil  # type: ignore[import-untyped]

from omnigent._platform import IS_LINUX, IS_POSIX

logger = logging.getLogger(__name__)

# glibc allocator defaults for spawned children. glibc creates up to 8*ncpu
# malloc arenas by default; on a many-core host a threaded child (the runner
# uses asyncio.to_thread heavily) multiplies RSS across arenas that never
# return to the OS. Capping arenas and setting a trim threshold bounds that
# growth. Both are read by the C runtime at startup, so the parent must set
# them in the child env before exec.
_DEFAULT_MALLOC_ARENA_MAX = "2"
_DEFAULT_MALLOC_TRIM_THRESHOLD = "134217728"  # 128 MiB


def malloc_tuning_env() -> dict[str, str]:
    """Env vars that bound glibc allocator RSS for a spawned child.

    Arena multiplication is specific to glibc's allocator. macOS libmalloc uses
    per-CPU magazines with madvise-based reclaim and exposes no equivalent knob
    (``MALLOC_ARENA_MAX`` is simply ignored there), so macOS hosts get their
    reduction from the threadpool cap instead — see ``_entry`` — not from here.

    Returns an empty dict off Linux (macOS has no ``mallopt``; Windows and musl
    ignore these), so callers can merge unconditionally without a platform
    branch. Honors operator overrides ``OMNIGENT_RUNNER_MALLOC_ARENA_MAX``
    (default ``"2"``; ``"0"`` disables the cap) and
    ``OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD`` (default 128 MiB).

    :returns: Mapping to merge into a child ``env`` dict, e.g.
        ``{"MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "134217728"}``.
    """
    if not IS_LINUX:
        return {}
    out: dict[str, str] = {}
    arena_max = os.environ.get(
        "OMNIGENT_RUNNER_MALLOC_ARENA_MAX", _DEFAULT_MALLOC_ARENA_MAX
    ).strip()
    if arena_max and arena_max != "0":
        out["MALLOC_ARENA_MAX"] = arena_max
    trim = os.environ.get(
        "OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD", _DEFAULT_MALLOC_TRIM_THRESHOLD
    ).strip()
    if trim:
        out["MALLOC_TRIM_THRESHOLD_"] = trim
    return out


# Resolved via getattr so this module type-checks and imports on Windows, where
# process groups and SIGKILL do not exist. None on non-POSIX hosts.
_killpg_fn = getattr(os, "killpg", None)
_getpgid_fn = getattr(os, "getpgid", None)
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_CREATE_NEW_PROCESS_GROUP = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
_owned_process_groups: weakref.WeakKeyDictionary[object, int] = weakref.WeakKeyDictionary()
_owned_process_identities: weakref.WeakKeyDictionary[object, dict[int, float]] = (
    weakref.WeakKeyDictionary()
)
_WINDOWS_SYNCHRONIZE = 0x00100000
_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_WAIT_OBJECT_0 = 0x00000000
_WINDOWS_WAIT_TIMEOUT = 0x00000102
_WINDOWS_ERROR_ACCESS_DENIED = 5
_WINDOWS_ERROR_INVALID_PARAMETER = 87
_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_KERNEL32_LOCK = threading.Lock()
_WINDOWS_KERNEL32_CACHE: Any | None = None
_WINDOWS_KERNEL32_INIT_FAILED = False
_CENSUS_MAX_ITERATIONS = 3
_CENSUS_MAX_SECONDS = 0.05
_RUN_ISOLATED_REAP_TIMEOUT_S = 2.0
_WINDOWS_REAP_SETTLE_SECONDS = 0.05
_WINDOWS_TASKKILL_BUDGET_SECONDS = 5.0


class SpawnKwargs(TypedDict, total=False):
    """Platform-specific process-group arguments accepted by subprocess APIs."""

    start_new_session: bool
    creationflags: int


class _ProcessLike(Protocol):
    """The subset of ``subprocess.Popen`` / ``asyncio.subprocess.Process`` used here."""

    @property
    def pid(self) -> int | None:
        pass

    @property
    def returncode(self) -> int | None:
        pass

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def windows_no_window_flags() -> int:
    """Return ``CREATE_NO_WINDOW`` on Windows, or ``0`` on POSIX."""
    if IS_POSIX:
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def no_window_kwargs() -> SpawnKwargs:
    """Keyword args suppressing a Windows console window without changing process grouping."""
    flags = windows_no_window_flags()
    if not flags:
        return {}
    return {"creationflags": flags}


def spawn_kwargs() -> SpawnKwargs:
    """
    Keyword args that isolate a child process into its own group/session.

    On POSIX returns ``{"start_new_session": True}`` (new session, so the child
    becomes a process-group leader and ``os.killpg(pid, ...)`` reaps the whole
    tree). On Windows returns
    ``{"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}`` so the
    child is in its own Ctrl-C group, opens no console window, and can be torn
    down independently of the parent console.

    Pass via ``**spawn_kwargs()`` to :class:`subprocess.Popen` or
    :func:`asyncio.create_subprocess_exec`.
    """
    if IS_POSIX:
        return {"start_new_session": True}
    return {"creationflags": _CREATE_NEW_PROCESS_GROUP | windows_no_window_flags()}


def pipe_supervised_command(command: str, *args: str) -> tuple[str, ...]:
    """Retain a POSIX group leader while descendants hold captured output pipes.

    Use with ``spawn_kwargs()`` and captured stdout/stderr. The supervisor
    inherits stdin, cwd and env, and buffers output until EOF, like communicate.
    Windows retains direct execution and its existing tree-cleanup behavior.
    """
    if not IS_POSIX:
        return (command, *args)
    return (
        sys.executable,
        "-I",
        str(Path(__file__).with_name("_pipe_supervisor.py")),
        command,
        *args,
    )


def remember_process_group(process: _ProcessLike) -> None:
    """Remember the isolated group while its leader is still observable."""
    pid = process.pid
    if not IS_POSIX or pid is None or pid <= 1 or _getpgid_fn is None:
        return
    try:
        pgid = _getpgid_fn(pid)
        if pgid == pid and pgid != _getpgid_fn(0):
            _owned_process_groups[process] = pgid
    except (ProcessLookupError, PermissionError, OSError, TypeError):
        return
    identities = _snapshot_identities(pid)
    if identities:
        with suppress(TypeError):
            _owned_process_identities[process] = identities


def refresh_process_tree(process: _ProcessLike | None) -> None:
    """Add currently observable descendants without adopting a reused root PID."""
    if process is None or process.pid is None or process.returncode is not None:
        return
    pid = process.pid
    remembered = _remember_identities(process, {})
    current = _snapshot_identities(pid)
    expected_root = remembered.get(pid)
    if expected_root is not None and current.get(pid) != expected_root:
        return
    _remember_identities(process, current)


def has_unresolved_identities(process: _ProcessLike) -> bool:
    """Whether teardown retained unconfirmed descendant identities for retry."""
    try:
        return bool(_owned_process_identities.get(process))
    except TypeError:
        return False


def _owned_process_group(process: _ProcessLike, *, remove: bool = False) -> int | None:
    try:
        if remove:
            return _owned_process_groups.pop(process, None)
        return _owned_process_groups.get(process)
    except TypeError:
        return None


def _killpg(pid: int, sig: int, *, owned_pgid: int | None = None) -> bool:
    """
    POSIX fast path: signal the child's whole process group.

    Refuses to signal our OWN process group. A child spawned without
    ``start_new_session`` never becomes a group leader, so ``getpgid(pid)``
    resolves to the group we *share* with our parent — pytest, the
    harness/runner supervisor, the CI job step. ``killpg`` on that group would
    take down this process and everything around it (observed in CI as a
    job-wide "runner received shutdown signal" cancelling e2e at ~96%). The old
    code passed ``pid`` itself as the pgid, which failed safe for a non-leader
    (no group is numbered ``pid`` → ``ProcessLookupError`` → caller falls back);
    resolving the real group removed that accidental safety. Returning False
    here makes :func:`terminate_tree` / :func:`kill_tree` fall back to the
    psutil per-descendant walk, which signals only the real target subtree.

    :returns: True if the group signal was delivered, False if process groups
        are unavailable (Windows), the lookup failed, or the target group is
        our own.
    """
    if not IS_POSIX or _killpg_fn is None or _getpgid_fn is None:
        return False
    try:
        target_pgid = owned_pgid if owned_pgid is not None else _getpgid_fn(pid)
        # pgid <= 1 is never a real agent group: killpg(1, sig) is kill(-1,
        # sig) - a broadcast to every process this user may signal (it took
        # down the CI runner when a mocked pid coerced to 1) - and 0/negative
        # would re-target our own group.
        if target_pgid <= 1 or target_pgid == _getpgid_fn(0):
            return False
        _killpg_fn(target_pgid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _walk_descendants(pid: int) -> list[psutil.Process]:
    """Return the process plus all live descendants, innermost-last is not guaranteed."""
    try:
        root = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return []
    procs = [root]
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        procs.extend(root.children(recursive=True))
    return procs


def process_create_time(pid: int) -> float | None:
    """Return the OS start time identifying the process at *pid*, or ``None``.

    Pairs with the PID to detect reuse: a recycled PID reports a different
    start time, letting a caller reject a stale PID before acting on it.
    """
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        return _process_start_stamp(psutil.Process(pid))
    return None


def _process_start_stamp(proc: psutil.Process) -> float:
    """Return ``proc``'s creation time on a clock that wall-clock steps can't move.

    Linux ``create_time()`` adds ``/proc/stat`` btime, which shifts when NTP or a
    hypervisor steps the clock; psutil 7 exposes the boot-relative start instead.
    """
    platform_create_time = getattr(getattr(proc, "_proc", None), "create_time", None)
    if callable(platform_create_time):
        with suppress(TypeError):  # psutil < 7 and non-Linux take no monotonic flag
            stamp = platform_create_time(monotonic=True)
            if isinstance(stamp, float):
                return stamp
    return proc.create_time()


def native_server_pid(root_pid: int | None, subcommand: str) -> int | None:
    """Return the innermost native server pid under ``root_pid``, else None.

    Only ``argv[1] == subcommand`` matches; an incomplete view returns None.
    """
    if root_pid is None or root_pid <= 1:
        return None
    try:
        root = psutil.Process(root_pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return None
    matches: list[psutil.Process] = []
    for proc in procs:
        try:
            cmdline = proc.cmdline()
        except psutil.Error:
            # An unreadable candidate could hide the real inner server.
            return None
        if len(cmdline) >= 2 and cmdline[1] == subcommand:
            matches.append(proc)
    match_pids = {proc.pid for proc in matches}
    ancestor_pids: set[int] = set()
    for proc in matches:
        try:
            ancestor_pids.update(parent.pid for parent in proc.parents())
        except psutil.Error:
            return None
    innermost_pids = match_pids - ancestor_pids
    if len(innermost_pids) != 1:
        return None
    return innermost_pids.pop()


def _snapshot_identities(pid: int) -> dict[int, float]:
    """Snapshot a process tree using PID plus creation time identity."""
    identities: dict[int, float] = {}
    for proc in _walk_descendants(pid):
        if proc.pid <= 1 or proc.pid == os.getpid():
            continue
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            identities[proc.pid] = _process_start_stamp(proc)
    return identities


def _remember_identities(
    process: _ProcessLike,
    identities: dict[int, float],
    *,
    remove: bool = False,
) -> dict[int, float]:
    try:
        if remove:
            remembered = _owned_process_identities.pop(process, {})
            remembered.update(identities)
        else:
            remembered = _owned_process_identities.get(process, {})
            remembered.update(identities)
            _owned_process_identities[process] = remembered
        return dict(remembered)
    except TypeError:
        return dict(identities)


def _signal_identities(identities: dict[int, float], *, force: bool) -> None:
    """Signal only PIDs whose current creation time matches the snapshot."""
    for pid, create_time in identities.items():
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) != create_time:
                continue
            if force:
                proc.kill()
            else:
                proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue


def snapshot_process_tree(pid: int, expected_start_stamp: float | None) -> dict[int, float]:
    """Capture ancestry before teardown; detached processes are outside this snapshot."""
    root = psutil.Process(pid)
    if expected_start_stamp is None or _process_start_stamp(root) != expected_start_stamp:
        return {}
    processes = [root, *root.children(recursive=True)]
    return {
        proc.pid: _process_start_stamp(proc)
        for proc in processes
        if proc.pid > 1 and proc.pid != os.getpid()
    }


def surviving_process_snapshot(identities: dict[int, float]) -> dict[int, float]:
    """Return live or unreadable identities; PID reuse is never a survivor."""
    surviving = {}
    for pid, stamp in identities.items():
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) == stamp and proc.status() != psutil.STATUS_ZOMBIE:
                surviving[pid] = stamp
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            surviving[pid] = stamp
    return surviving


def _identity_in_group(identities: dict[int, float], pgid: int) -> bool:
    """Whether the group still contains at least one identity we observed."""
    if _getpgid_fn is None:
        return False
    for pid, create_time in identities.items():
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) != create_time:
                continue
            # An unreaped leader still reserves its PID/group on macOS even
            # though getpgid can no longer resolve the zombie.
            if pid == pgid and proc.status() == psutil.STATUS_ZOMBIE:
                return True
            if _getpgid_fn(pid) == pgid:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return False


def _snapshot_group_identities(pgid: int) -> dict[int, float]:
    """Find current group members and their descendants after a leader exits."""
    identities: dict[int, float] = {}
    if _getpgid_fn is None:
        return identities
    for member in psutil.process_iter():
        try:
            if _getpgid_fn(member.pid) == pgid:
                identities.update(_snapshot_identities(member.pid))
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return identities


def _signal_tree_census(
    process: _ProcessLike,
    pid: int,
    *,
    force: bool,
    remove: bool,
    snapshot_root: bool,
    owned_pgid: int | None,
) -> dict[int, float]:
    """Signal a bounded union of remembered and currently observable descendants."""
    remembered = _remember_identities(process, {}, remove=False)
    current = _snapshot_identities(pid) if snapshot_root else {}
    expected_root = remembered.get(pid)
    if expected_root is not None and current.get(pid) != expected_root:
        # The direct child was already reaped and its PID was reused. Never
        # adopt the replacement process or its descendants into this tree.
        current = {}
        snapshot_root = False
    identities = _remember_identities(process, current, remove=remove)
    deadline = time.monotonic() + _CENSUS_MAX_SECONDS
    for _ in range(_CENSUS_MAX_ITERATIONS):
        current = _snapshot_identities(pid) if snapshot_root else {}
        if expected_root is not None and current.get(pid) != expected_root:
            current = {}
            snapshot_root = False
        if owned_pgid is not None and _identity_in_group(identities, owned_pgid):
            current.update(_snapshot_group_identities(owned_pgid))
        before = len(identities)
        identities.update(current)
        _signal_identities(identities, force=force)
        if len(identities) == before or time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    if not remove:
        _remember_identities(process, identities)
    return identities


def terminate_tree(process: _ProcessLike | None, *, grace: float = 0.0) -> None:
    """
    Gracefully stop ``process`` and all of its descendants.

    Sends ``SIGTERM`` (POSIX) / ``terminate()`` (Windows ``TerminateProcess``)
    to the whole tree. On POSIX the process-group fast path is tried first;
    otherwise (and on Windows) the tree is walked with :mod:`psutil`. Already
    exited processes are no-ops. All "process gone / not permitted" errors are
    swallowed — teardown is best-effort.

    :param process: A ``Popen``/``asyncio`` process handle, or ``None``.
    :param grace: Optional seconds to wait for the tree to exit after signaling.
    """
    if process is None:
        return
    pid = process.pid
    if pid is None:
        with suppress(Exception):
            process.terminate()
        return

    owned_pgid = _owned_process_group(process)
    if process.returncode is not None and owned_pgid is None:
        return
    leader_live = process.returncode is None
    observed = _remember_identities(process, {})
    current = _snapshot_identities(pid) if leader_live else {}
    if observed.get(pid) is not None and current.get(pid) != observed[pid]:
        current = {}
        leader_live = False
    observed = _remember_identities(process, current)
    group_is_owned = owned_pgid is None or _identity_in_group(observed, owned_pgid)
    identities = _signal_tree_census(
        process,
        pid,
        force=False,
        remove=False,
        snapshot_root=leader_live,
        owned_pgid=owned_pgid if group_is_owned else None,
    )
    group_signaled = group_is_owned and _killpg(pid, signal.SIGTERM, owned_pgid=owned_pgid)
    if not group_signaled and not identities:
        with suppress(Exception):
            process.terminate()
    if grace:
        _wait_gone(pid, grace)


def kill_tree(process: _ProcessLike | None) -> None:
    """
    Forcibly kill ``process`` and all of its descendants.

    Like :func:`terminate_tree` but with ``SIGKILL`` (POSIX) /
    ``TerminateProcess`` (Windows). Use after a grace period when a graceful
    terminate did not take.

    After the leader exits, unobserved descendants may survive: signaling
    their former group requires a remembered live identity to avoid PID reuse.
    """
    if process is None:
        return
    pid = process.pid
    if pid is None:
        with suppress(Exception):
            process.kill()
        return

    owned_pgid = _owned_process_group(process, remove=True)
    observed = _remember_identities(process, {})
    if process.returncode is not None and owned_pgid is None and not observed:
        return
    leader_live = process.returncode is None
    current = _snapshot_identities(pid) if leader_live else {}
    if observed.get(pid) is not None and current.get(pid) != observed[pid]:
        current = {}
        leader_live = False
    observed = _remember_identities(process, current)
    group_is_owned = (
        leader_live if owned_pgid is None else _identity_in_group(observed, owned_pgid)
    )
    identities = _signal_tree_census(
        process,
        pid,
        force=True,
        remove=True,
        snapshot_root=leader_live,
        owned_pgid=owned_pgid if group_is_owned else None,
    )
    group_signaled = group_is_owned and _killpg(pid, _SIGKILL, owned_pgid=owned_pgid)
    if not group_signaled and not identities:
        with suppress(Exception):
            process.kill()
    if not IS_POSIX:
        unresolved = _reap_windows_survivors(pid, identities)
        if unresolved:
            _remember_identities(process, unresolved)


def _is_windows_drive_absolute(path: str) -> bool:
    """Whether ``path`` is a local Windows drive-rooted path like ``C:\\Windows``."""
    return (
        len(path) >= 3
        and path[0].isascii()
        and path[0].isalpha()
        and path[1] == ":"
        and path[2] in ("\\", "/")
    )


def _windows_system_directory() -> str | None:
    """Return the OS-reported Windows system directory, or ``None`` if unavailable."""
    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None)
    get_system_dir = getattr(kernel32, "GetSystemDirectoryW", None)
    if not callable(get_system_dir):
        return None
    buf = ctypes.create_unicode_buffer(260)
    raw_length = get_system_dir(buf, len(buf))
    if not isinstance(raw_length, int):
        return None
    length = raw_length
    if length >= len(buf):
        buf = ctypes.create_unicode_buffer(length + 1)
        raw_length = get_system_dir(buf, len(buf))
        if not isinstance(raw_length, int):
            return None
        length = raw_length
    if length <= 0:
        return None
    system_dir = buf.value.strip()
    if not _is_windows_drive_absolute(system_dir):
        return None
    return system_dir


def _windows_taskkill_path() -> str | None:
    """Return the absolute path to Windows ``taskkill.exe``, or ``None`` if unresolvable."""
    system_dir = _windows_system_directory()
    if system_dir is not None:
        return ntpath.join(system_dir, "taskkill.exe")
    system_root = (os.environ.get("SYSTEMROOT") or "").strip()
    if not _is_windows_drive_absolute(system_root):
        return None
    return ntpath.join(system_root, "System32", "taskkill.exe")


@contextmanager
def _pin_windows_process(pid: int) -> Iterator[bool]:
    """Hold a Windows process handle so the kernel cannot recycle ``pid`` mid-kill."""
    windll = getattr(ctypes, "windll", None)
    kernel32 = getattr(windll, "kernel32", None)
    open_process = getattr(kernel32, "OpenProcess", None)
    close_handle = getattr(kernel32, "CloseHandle", None)
    if not callable(open_process) or not callable(close_handle):
        yield True
        return
    # PROCESS_QUERY_LIMITED_INFORMATION (0x1000) keeps the PID reserved while open.
    handle = open_process(0x1000, False, pid)
    if not handle:
        yield False
        return
    try:
        yield True
    finally:
        with suppress(Exception):
            close_handle(handle)


def _safe_surviving_snapshot(identities: dict[int, float]) -> dict[int, float]:
    """Best-effort survivor snapshot that preserves identities on OS/psutil errors."""
    try:
        return surviving_process_snapshot(identities)
    except (OSError, psutil.Error):
        return dict(identities)


def _verified_windows_survivors(identities: dict[int, float]) -> dict[int, float]:
    """Return only live survivors whose PID and start stamp still match."""
    verified: dict[int, float] = {}
    for pid, stamp in identities.items():
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) == stamp and proc.status() != psutil.STATUS_ZOMBIE:
                verified[pid] = stamp
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return verified


def _run_windows_taskkill(taskkill_path: str, pid: int, *, timeout: float) -> None:
    """Best-effort forced whole-tree kill via absolute-path ``taskkill.exe``."""
    if pid <= 1 or pid == os.getpid() or timeout <= 0:
        return
    with suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [taskkill_path, "/T", "/F", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
            **no_window_kwargs(),
        )


def _wait_briefly_for_exit(identities: dict[int, float], timeout: float) -> dict[int, float]:
    """Wait briefly for signaled processes to clear before escalating to taskkill."""
    survivors = _verified_windows_survivors(identities)
    if not survivors or timeout <= 0:
        return survivors
    deadline = time.monotonic() + timeout
    for pid, stamp in list(survivors.items()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired, OSError):
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) == stamp:
                proc.wait(timeout=remaining)
    return _verified_windows_survivors(identities)


def _reap_windows_survivors(
    root_pid: int,
    identities: dict[int, float],
) -> dict[int, float]:
    """Fall back to ``taskkill.exe /T /F`` on Windows for verified survivors only."""
    if IS_POSIX or not identities:
        return {}
    survivors = _wait_briefly_for_exit(identities, _WINDOWS_REAP_SETTLE_SECONDS)
    if not survivors:
        return _safe_surviving_snapshot(identities)
    taskkill_path = _windows_taskkill_path()
    if taskkill_path is None:
        return _safe_surviving_snapshot(identities)
    deadline = time.monotonic() + _WINDOWS_TASKKILL_BUDGET_SECONDS
    ordered_pids = [root_pid] if root_pid in survivors else []
    ordered_pids.extend(pid for pid in survivors if pid != root_pid)
    for target_pid in ordered_pids:
        if deadline - time.monotonic() <= 0:
            break
        with _pin_windows_process(target_pid) as pinned:
            if not pinned:
                continue
            if not _verified_windows_survivors({target_pid: survivors[target_pid]}):
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _run_windows_taskkill(taskkill_path, target_pid, timeout=remaining)
    return _safe_surviving_snapshot(identities)


def _kill_surviving_leader(process: subprocess.Popen[Any]) -> None:
    # If the leader outlived group teardown (a denied killpg, or a kill still
    # pending), end it directly so Popen.__exit__'s unbounded wait() can't hang.
    if process.poll() is None:
        with suppress(Exception):
            process.kill()


def run_isolated(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    capture_output: bool = False,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """
    Run ``args`` to completion like :func:`subprocess.run`, tearing down its
    process group and discoverable descendants on timeout.

    ``subprocess.run(timeout=...)`` kills only its direct child, so anything that
    child spawned (an updater, a ``git fetch``) survives the timeout and is
    re-parented to this process or to init. Here the child starts in its own
    session/process group (:func:`spawn_kwargs`) and a timeout runs
    :func:`kill_tree` over it before re-raising :class:`subprocess.TimeoutExpired`.

    :param args: The argv to execute, e.g. ``["claude", "--version"]``.
    :param timeout: Seconds to wait before killing the tree; ``None`` waits forever.
    :param capture_output: Capture stdout and stderr, as in :func:`subprocess.run`.
    :param popen_kwargs: Remaining :class:`subprocess.Popen` keyword arguments
        (``stdin``, ``text``, ``env``, ...).
    :returns: The completed process; a non-zero exit is returned, not raised.
    :raises ValueError: For ``capture_output`` conflicts or kwargs this helper owns.
    :raises subprocess.TimeoutExpired: After the tree has been killed.
    :raises OSError: When the child cannot be started.
    """
    if capture_output:
        if popen_kwargs.get("stdout") is not None or popen_kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    isolation = spawn_kwargs()
    conflicts = popen_kwargs.keys() & isolation.keys()
    if conflicts:
        raise ValueError(f"run_isolated manages process isolation; remove {sorted(conflicts)}")
    with subprocess.Popen(args, **popen_kwargs, **isolation) as process:
        remember_process_group(process)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                kill_tree(process)
            finally:
                # Run teardown even if kill_tree raised: reap the leader without
                # blocking on a surviving descendant holding the pipes, then end
                # the leader directly so Popen.__exit__'s wait() cannot hang.
                with suppress(Exception):
                    reaped: tuple[Any, Any] = process.communicate(
                        timeout=_RUN_ISOLATED_REAP_TIMEOUT_S
                    )
                    exc.stdout, exc.stderr = reaped
                _kill_surviving_leader(process)
            raise
        except BaseException:
            try:
                kill_tree(process)
            finally:
                with suppress(Exception):
                    process.communicate(timeout=_RUN_ISOLATED_REAP_TIMEOUT_S)
                _kill_surviving_leader(process)
            raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def _wait_gone(pid: int, timeout: float) -> None:
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        psutil.Process(pid).wait(timeout=timeout)


def _windows_kernel32() -> Any | None:
    """Return a lazily configured ``kernel32`` WinDLL with ``use_last_error=True``."""
    global _WINDOWS_KERNEL32_CACHE, _WINDOWS_KERNEL32_INIT_FAILED
    if _WINDOWS_KERNEL32_CACHE is not None:
        return _WINDOWS_KERNEL32_CACHE
    if _WINDOWS_KERNEL32_INIT_FAILED or IS_POSIX:
        return None
    with _WINDOWS_KERNEL32_LOCK:
        if _WINDOWS_KERNEL32_CACHE is not None:
            return _WINDOWS_KERNEL32_CACHE
        if _WINDOWS_KERNEL32_INIT_FAILED:
            return None
        win_dll = getattr(ctypes, "WinDLL", None)
        if not callable(win_dll):
            _WINDOWS_KERNEL32_INIT_FAILED = True
            return None
        try:
            k32: Any = win_dll("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.WaitForSingleObject.restype = ctypes.c_uint32
            k32.GetExitCodeProcess.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            k32.GetExitCodeProcess.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
        except (OSError, AttributeError):
            _WINDOWS_KERNEL32_INIT_FAILED = True
            return None
        _WINDOWS_KERNEL32_CACHE = k32
        return k32


def _windows_get_last_error() -> int:
    get_last_error = getattr(ctypes, "get_last_error", None)
    if callable(get_last_error):
        val = get_last_error()
        if isinstance(val, int):
            return val
    return 0


def _windows_process_alive(pid: int) -> bool | None:
    """O(1) Windows liveness probe avoiding ``psutil.Process.status()`` table scans.

    Returns ``None`` only when ``kernel32`` is unavailable or a query-only fallback
    returns an ambiguous/failed status, so :func:`process_alive` falls back to
    ``psutil``.
    """
    if pid > 0xFFFFFFFF:
        return False
    k32 = _windows_kernel32()
    if k32 is None:
        return None
    handle = k32.OpenProcess(_WINDOWS_SYNCHRONIZE, False, pid)
    if handle:
        try:
            wait_rc = int(k32.WaitForSingleObject(handle, 0))
            if wait_rc == _WINDOWS_WAIT_TIMEOUT:
                return True
            if wait_rc == _WINDOWS_WAIT_OBJECT_0:
                return False
            return None
        finally:
            k32.CloseHandle(handle)
    err = _windows_get_last_error()
    if err == _WINDOWS_ERROR_INVALID_PARAMETER:
        return False
    if err != _WINDOWS_ERROR_ACCESS_DENIED:
        return None
    query_handle = k32.OpenProcess(_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not query_handle:
        query_err = _windows_get_last_error()
        if query_err == _WINDOWS_ERROR_INVALID_PARAMETER:
            return False
        if query_err == _WINDOWS_ERROR_ACCESS_DENIED:
            # Exists, protected/other user -> matches psutil.AccessDenied -> alive.
            return True
        return None
    try:
        exit_code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(query_handle, ctypes.byref(exit_code)):
            return None
        if int(exit_code.value) != _WINDOWS_STILL_ACTIVE:
            return False
        # Exit code 259 (STILL_ACTIVE) is ambiguous without SYNCHRONIZE; let
        # the psutil fallback settle whether the process is still running.
        return None
    finally:
        k32.CloseHandle(query_handle)


def process_alive(pid: int) -> bool:
    """
    Whether ``pid`` names a process that has not exited.

    Cross-platform replacement for the ``os.kill(pid, 0)`` liveness probe (which
    behaves differently on Windows). A process that has exited counts as not
    alive, whether it is a zombie or in Linux's dead state during reaping.

    :param pid: The process id to probe.
    :returns: True if the process exists and has not exited.
    """
    if pid <= 0:
        return False
    if not IS_POSIX:
        win_result = _windows_process_alive(pid)
        if win_result is not None:
            return win_result
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        # Includes psutil.ZombieProcess (a NoSuchProcess subclass).
        return False
    except psutil.AccessDenied:
        # Exists but belongs to another user / can't introspect -> alive.
        return True
