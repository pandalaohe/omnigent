"""Bounded, read-only probes that observe the progress of a durable wait.

The probe layer is deliberately small and defensive: it never executes a shell,
never forwards credentials, never follows symlinks for file waits, and never
returns the contents of a file or command output to the caller. Callers get a
status plus a short, fixed detail token they can store and display.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import psutil

from omnigent._platform import WINDOWS_ENV_PASSTHROUGH
from omnigent.permission_tiers.pi_light import _is_key_material
from omnigent.session_wait import (
    WAIT_COMMAND_MAX_OUTPUT_BYTES,
    WAIT_COMMAND_TIMEOUT_S,
    WAIT_FILE_MAX_BYTES,
    CommandWaitSpec,
    FileWaitSpec,
    ManualWaitSpec,
    ProcessWaitSpec,
    WaitSpec,
    validate_command_probe_argv,
)

WaitProbeStatus = Literal["waiting", "ended", "failed", "probe_error"]

PROBE_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TMP",
    "TEMP",
    "TZ",
    "TERM",
    "TERMINFO",
    "TERMINFO_DIRS",
    "LANG",
    "PYTHONUTF8",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "XDG_CONFIG_HOME",
    "XDG_CONFIG_DIRS",
    "XDG_RUNTIME_DIR",
)

PROBE_ENV_PREFIXES: tuple[str, ...] = ("LC_",)

_SECRET_DIR_NAMES: frozenset[str] = frozenset({".secret", ".se"})
_SECRET_DIR_SUFFIXES: tuple[str, ...] = (".secret", ".se")
_SECRET_FILE_SUFFIXES: tuple[str, ...] = (".secret.md", ".se.md")
_PATH_SPLIT = re.compile(r"[\\/]+")
_CREATE_TIME_TOLERANCE_S = 1.0
_READ_CHUNK_BYTES = 4096
_STREAM_DRAIN_S = 0.5
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# macOS exposes these top-level names as symlinks into ``/private``; the
# component-wise, no-follow walk may step through exactly those links and no
# other. Any other link along the path is a rejection, as before.
_MACOS_TOPLEVEL_LINKS: dict[str, str] = {
    "/tmp": "private/tmp",
    "/var": "private/var",
    "/etc": "private/etc",
}


@dataclass(frozen=True)
class WaitProbeRequest:
    """One wait to observe, with the working directory that anchors relative paths."""

    wait_id: str
    spec: WaitSpec
    cwd: str | None = None
    deadline_monotonic: float | None = None


@dataclass(frozen=True)
class WaitProbeResult:
    """Observed outcome of one probe; ``detail`` never contains file or command text."""

    wait_id: str
    status: WaitProbeStatus
    detail: str = ""
    duration_ms: int = 0


def _path_parts(path: str) -> list[str]:
    return [part for part in _PATH_SPLIT.split(path.lower()) if part]


def _is_secret_probe_path(path: str) -> bool:
    """Return whether a path names secret material or lives in a secret region."""
    if _is_key_material(path):
        return True
    parts = _path_parts(path)
    if any(part in _SECRET_DIR_NAMES or part.endswith(_SECRET_DIR_SUFFIXES) for part in parts):
        return True
    name = parts[-1] if parts else ""
    return name.endswith(_SECRET_FILE_SUFFIXES)


def _resolve_probe_path(raw_path: str, cwd: str | None) -> tuple[str, str | None]:
    """Resolve a probe path against ``cwd``; report relative paths without one."""
    if os.path.isabs(raw_path):
        return os.path.normpath(raw_path), None
    if not cwd:
        return "", "relative_path_without_cwd"
    return os.path.normpath(os.path.join(cwd, raw_path)), None


def _read_bounded(fd: int) -> str:
    """Read at most ``WAIT_FILE_MAX_BYTES`` from an open descriptor."""
    data = b""
    while len(data) < WAIT_FILE_MAX_BYTES:
        chunk = os.read(fd, min(_READ_CHUNK_BYTES, WAIT_FILE_MAX_BYTES - len(data)))
        if not chunk:
            break
        data += chunk
    return data.decode("utf-8", errors="replace")


def _windows_handle_path(fd: int) -> str | None:
    """Resolve the kernel final path of an open Windows descriptor."""
    from omnigent.inner.acp_executor import _windows_final_handle_path

    return _windows_final_handle_path(fd)


def _windows_handle_is_reparse_point(fd: int) -> bool | None:
    """Return whether an open Windows descriptor carries the reparse attribute."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        get_osfhandle: Any = getattr(msvcrt, "get_osfhandle", None)
        windll: Any = getattr(ctypes, "windll", None)
        if not callable(get_osfhandle) or windll is None:
            return None

        class _FileTime(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        class _ByHandleFileInformation(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", _FileTime),
                ("ftLastAccessTime", _FileTime),
                ("ftLastWriteTime", _FileTime),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        handle = get_osfhandle(fd)
        info = _ByHandleFileInformation()
        get_info = windll.kernel32.GetFileInformationByHandle
        get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInformation)]
        get_info.restype = wintypes.BOOL
        if not get_info(wintypes.HANDLE(handle), ctypes.byref(info)):
            return None
        reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        return bool(info.dwFileAttributes & reparse_point)
    except (OSError, ValueError, AttributeError):
        return None


def _read_windows_probe_file(resolved: str) -> tuple[bool, str, str | None]:
    """Read a non-reparse regular file on Windows without exceeding ``WAIT_FILE_MAX_BYTES``."""
    path = Path(resolved)
    if not path.is_absolute():
        path = Path(os.path.abspath(resolved))
    parts = path.parts
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    for index in range(1, len(parts) + 1):
        component = str(Path(*parts[:index]))
        try:
            info = os.lstat(component)
        except FileNotFoundError:
            return False, "", None
        except OSError as exc:
            return False, "", f"open_error:{exc.errno}"
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & reparse_point):
            return False, "", "not_regular_file"
        if index < len(parts):
            if not stat.S_ISDIR(info.st_mode):
                return False, "", "not_regular_file"
        elif not stat.S_ISREG(info.st_mode):
            return False, "", "not_regular_file"
    try:
        fd = os.open(
            resolved,
            os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0),
        )
    except FileNotFoundError:
        return False, "", None
    except OSError as exc:
        return False, "", f"open_error:{exc.errno}"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False, "", "not_regular_file"
        if _windows_handle_is_reparse_point(fd) is not False:
            return False, "", "not_regular_file"
        final = _windows_handle_path(fd)
        if final is None:
            return False, "", "not_regular_file"
        if _is_secret_probe_path(final):
            return False, "", "secret_path_blocked"
        expected_final = os.path.normcase(os.path.normpath(str(path)))
        if os.path.normcase(os.path.normpath(final)) != expected_final:
            return False, "", "not_regular_file"
        data = b""
        while len(data) < WAIT_FILE_MAX_BYTES:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, WAIT_FILE_MAX_BYTES - len(data)))
            if not chunk:
                break
            data += chunk
        return True, data.decode("utf-8", errors="replace"), None
    except OSError as exc:
        return False, "", f"read_error:{exc.errno}"
    finally:
        os.close(fd)


def _open_dir_no_follow(
    parent_fd: int, name: str, full_path: str
) -> tuple[int | None, str | None]:
    """Open one directory component without following links (macOS ``/private`` excepted)."""
    try:
        return os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=parent_fd), None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        target = _MACOS_TOPLEVEL_LINKS.get(full_path) if sys.platform == "darwin" else None
        if target is None or not os.path.islink(full_path):
            return None, f"open_error:{exc.errno}"
        private, _, child = target.partition("/")
        private_fd, error = _open_dir_no_follow(parent_fd, private, f"/{private}")
        if error is not None:
            return None, error
        if private_fd is None:
            return None, None
        try:
            return _open_dir_no_follow(private_fd, child, full_path)
        finally:
            os.close(private_fd)


def _open_posix_probe_file(resolved: str) -> tuple[int | None, str | None]:
    """Open a probe file leaf by walking each component with ``O_NOFOLLOW``."""
    path = Path(resolved)
    if not path.is_absolute():
        path = Path(os.path.abspath(resolved))
    parts = path.parts
    if not parts:
        return None, "not_regular_file"
    try:
        root_fd = os.open("/", os.O_RDONLY | _O_DIRECTORY)
    except OSError as exc:
        return None, f"open_error:{exc.errno}"
    opened = [root_fd]
    parent_fd = root_fd
    try:
        current = ""
        for name in parts[1:-1]:
            current = f"{current}/{name}" if current else f"/{name}"
            next_fd, error = _open_dir_no_follow(parent_fd, name, current)
            if error is not None:
                return None, error
            if next_fd is None:
                return None, None
            opened.append(next_fd)
            parent_fd = next_fd
        try:
            leaf_fd = os.open(parts[-1], os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=parent_fd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            return None, f"open_error:{exc.errno}"
        return leaf_fd, None
    finally:
        for fd in opened:
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_probe_file(raw_path: str, cwd: str | None) -> tuple[bool, str, str | None]:
    """Read a small regular file without following links or touching secrets.

    Returns ``(exists, text, error_reason)``. ``error_reason`` is a short token
    such as ``secret_path_blocked``; ``text`` is empty whenever it is set.
    """
    resolved, reason = _resolve_probe_path(raw_path, cwd)
    if reason is not None:
        return False, "", reason
    if _is_secret_probe_path(resolved) or _is_secret_probe_path(os.path.realpath(resolved)):
        return False, "", "secret_path_blocked"
    if os.name == "posix":
        fd, error = _open_posix_probe_file(resolved)
        if error is not None:
            return False, "", error
        if fd is None:
            return False, "", None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return False, "", "not_regular_file"
            return True, _read_bounded(fd), None
        except OSError as exc:
            return False, "", f"read_error:{exc.errno}"
        finally:
            os.close(fd)
    return _read_windows_probe_file(resolved)


def _filtered_probe_env() -> dict[str, str]:
    """Return only non-secret OS essentials for a command probe."""

    allowed = set(PROBE_ENV_ALLOWLIST)
    if os.name == "nt":
        allowed.update(WINDOWS_ENV_PASSTHROUGH)
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        if name in allowed or name.startswith(PROBE_ENV_PREFIXES):
            env[name] = value
    return env


def _process_running(spec: ProcessWaitSpec) -> tuple[bool, str | None]:
    """Return ``(running, error)``; a reused pid or a zombie counts as exited."""
    try:
        process = psutil.Process(spec.pid)
        create_time = process.create_time()
        status = process.status()
    except psutil.NoSuchProcess:
        return False, None
    except psutil.AccessDenied:
        return False, "process_access_denied"
    except (psutil.Error, OSError):
        return False, "process_probe_error"
    if abs(create_time - spec.create_time) > _CREATE_TIME_TOLERANCE_S:
        return False, None
    if status == psutil.STATUS_ZOMBIE:
        return False, None
    return True, None


def _probe_process(spec: ProcessWaitSpec, cwd: str | None) -> tuple[WaitProbeStatus, str]:
    running, error = _process_running(spec)
    if error is not None:
        return "probe_error", error
    if running:
        return "waiting", "process_alive"
    if spec.exit_file is not None:
        exists, text, reason = _read_probe_file(spec.exit_file, cwd)
        if reason is not None:
            return "probe_error", reason
        if exists and spec.fail_match is not None and spec.fail_match in text:
            return "failed", "exit_file_failed"
    return "ended", "process_exited"


def _probe_file(spec: FileWaitSpec, cwd: str | None) -> tuple[WaitProbeStatus, str]:
    exists, text, reason = _read_probe_file(spec.path, cwd)
    if reason is not None:
        return "probe_error", reason
    if spec.condition == "absent":
        if exists:
            return "waiting", "file_present"
        return "ended", "file_absent"
    if not exists:
        return "waiting", "file_missing"
    if spec.fail_match is not None and spec.fail_match in text:
        return "failed", "file_fail_match"
    if spec.condition == "exists":
        return "ended", "file_exists"
    if spec.match is not None and spec.match in text:
        return "ended", "file_match"
    return "waiting", "file_no_match"


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate the probe's process group so no grandchild survives a timeout."""
    if os.name == "posix":
        # ``start_new_session`` makes the child a group leader, so its pid is
        # also the group id — use it directly; the leader may already be gone
        # while grandchildren still hold the pipe open.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    else:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=3,
                check=False,
            )
    with contextlib.suppress(OSError):
        process.kill()


def _classify_command(
    spec: CommandWaitSpec, output: str, returncode: int | None
) -> tuple[WaitProbeStatus, str]:
    """Map an exit code plus bounded output onto a wait status, in a fixed order."""
    if spec.fail_output is not None and spec.fail_output in output:
        return "failed", "command_fail_output"
    if spec.done_output is not None and spec.done_output in output:
        return "ended", "command_done_output"
    if spec.waiting_output is not None and spec.waiting_output in output:
        return "waiting", "command_waiting_output"
    if spec.waiting_codes is not None and returncode in spec.waiting_codes:
        return "waiting", "command_waiting_code"
    if spec.mode == "exit_zero_done":
        if returncode == 0:
            return "ended", "command_exit_zero"
        return "failed", "command_exit_nonzero"
    if returncode != 0:
        return "ended", "command_exit_nonzero"
    return "failed", "command_exit_zero"


def _attach_windows_job(pid: int) -> Any:
    """Bind a probe subprocess to a Windows kill-on-close Job Object at launch."""
    if os.name != "nt":
        return None
    from omnigent.inner.windows_jobobject_sandbox import create_kill_on_close_job

    return create_kill_on_close_job(pid)


def _run_command_probe(
    spec: CommandWaitSpec, cwd: str | None, deadline_monotonic: float | None = None
) -> tuple[WaitProbeStatus, str]:
    """Run one bounded status command and classify the result."""
    error = validate_command_probe_argv(spec.argv)
    if error is not None:
        return "probe_error", "command_not_allowed"
    # The caller holds the command semaphore here: bail before spawning when
    # this worker was queued past the frame/host deadline.
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return "probe_error", "command_timeout"
    run_cwd = cwd if cwd and os.path.isdir(cwd) else None
    creation_flags = 0
    if os.name == "nt":
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0
        )
    try:
        process = subprocess.Popen(
            spec.argv,
            shell=False,
            cwd=run_cwd,
            env=_filtered_probe_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
            creationflags=creation_flags,
        )
    except (OSError, ValueError):
        return "probe_error", "command_start_error"
    job = None
    chunks: list[bytes] = []
    captured = 0
    stream = process.stdout
    read_fd = stream.fileno() if stream is not None else None
    reader: threading.Thread | None = None

    def _drain() -> None:
        nonlocal captured
        if read_fd is None:
            return
        try:
            while True:
                # Read the raw descriptor so no buffered lock can block a
                # caller that decides to stop waiting for this pipe.
                chunk = os.read(read_fd, _READ_CHUNK_BYTES)
                if not chunk:
                    return
                if captured >= WAIT_COMMAND_MAX_OUTPUT_BYTES:
                    # Keep draining (and discarding) so a chatty child can exit
                    # instead of blocking on a full pipe; memory stays bounded.
                    continue
                keep = chunk[: WAIT_COMMAND_MAX_OUTPUT_BYTES - captured]
                chunks.append(keep)
                captured += len(keep)
        except (OSError, ValueError):
            return

    timed_out = False
    returncode: int | None = None
    try:
        job = _attach_windows_job(process.pid)
        if os.name == "nt" and job is None and process.poll() is None:
            return "probe_error", "command_start_error"
        reader = threading.Thread(target=_drain, name="wait-probe-reader", daemon=True)
        reader.start()
        timeout_s = WAIT_COMMAND_TIMEOUT_S
        if deadline_monotonic is not None:
            timeout_s = min(
                WAIT_COMMAND_TIMEOUT_S, max(0.05, deadline_monotonic - time.monotonic())
            )
        try:
            returncode = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = None
    finally:
        # Close any Windows kill-on-close job and terminate the process group
        # before reaping/draining so grandchildren cannot hold the pipe or
        # outlive the semaphore slot.
        if job is not None:
            with contextlib.suppress(OSError):
                job.close()
        _kill_process_group(process)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.wait(timeout=1.0)
        if os.name == "nt" and process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                process.wait(timeout=1.0)
        if reader is not None:
            reader.join(timeout=_STREAM_DRAIN_S)
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        if reader is not None and reader.is_alive():
            reader.join(timeout=0.2)
    if timed_out:
        return "probe_error", "command_timeout"
    output = b"".join(chunks).decode("utf-8", errors="replace")
    return _classify_command(spec, output, returncode)


def _probe(
    spec: WaitSpec,
    cwd: str | None,
    command_semaphore: threading.Semaphore | None,
    deadline_monotonic: float | None = None,
) -> tuple[WaitProbeStatus, str]:
    if isinstance(spec, ProcessWaitSpec):
        return _probe_process(spec, cwd)
    if isinstance(spec, FileWaitSpec):
        return _probe_file(spec, cwd)
    if isinstance(spec, CommandWaitSpec):
        if command_semaphore is None:
            return _run_command_probe(spec, cwd, deadline_monotonic)
        with command_semaphore:
            return _run_command_probe(spec, cwd, deadline_monotonic)
    if isinstance(spec, ManualWaitSpec):
        return "waiting", "manual_wait"
    return "probe_error", "unsupported_wait_kind"


def run_wait_probe(
    req: WaitProbeRequest, *, command_semaphore: threading.Semaphore | None = None
) -> WaitProbeResult:
    """Observe one wait and return its status, detail token, and elapsed time."""
    started = time.monotonic()
    status, detail = _probe(req.spec, req.cwd, command_semaphore, req.deadline_monotonic)
    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return WaitProbeResult(
        wait_id=req.wait_id, status=status, detail=detail, duration_ms=duration_ms
    )
