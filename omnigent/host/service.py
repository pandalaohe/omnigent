"""Install the Omnigent host as a per-user operating-system service."""

from __future__ import annotations

import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import psutil
import yaml

from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.config import global_config_path, load_global_config
from omnigent.process_logging import data_dir

if TYPE_CHECKING:
    from omnigent.host.daemon_lifecycle import HostDaemonRecord

LAUNCHD_LABEL = "ai.omnigent.host"
SYSTEMD_UNIT = "omnigent-host.service"
# launchctl bootout returns before the job is gone; poll for the unload to land.
_LAUNCHD_UNLOAD_TIMEOUT = 10.0
_LAUNCHD_UNLOAD_POLL_INTERVAL = 0.2
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class HostServiceError(RuntimeError):
    """Raised when a host service cannot be installed or removed."""


@dataclass(frozen=True)
class HostService:
    """Description of the current platform's per-user host service."""

    kind: Literal["launchd", "systemd_user", "windows_task"]
    path: Path
    label: str
    log_path: Path | None = None


def _current_uid() -> int:
    """Return the POSIX uid used to address a launchd GUI domain."""
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        raise HostServiceError("The current platform does not expose a POSIX user id.")
    return int(getuid())


def _service_for_current_platform() -> HostService:
    """Return the current platform's per-user service description."""
    system = platform.system()
    if system == "Windows":
        from omnigent.host.windows_task import description

        try:
            return description()
        except (OSError, subprocess.SubprocessError) as exc:
            raise HostServiceError(f"Cannot identify the Windows host service: {exc}") from exc
    if system == "Darwin":
        home = Path(os.environ.get("HOME", Path.home())).expanduser()
        log_path = data_dir() / "logs" / "host" / "service.log"
        return HostService(
            kind="launchd",
            path=home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist",
            label=LAUNCHD_LABEL,
            log_path=log_path,
        )
    if system == "Linux":
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return HostService(
            kind="systemd_user",
            path=config_home / "systemd" / "user" / SYSTEMD_UNIT,
            label=SYSTEMD_UNIT,
        )
    raise HostServiceError(
        "Host services are supported on macOS, Linux and Windows, "
        f"not {system or 'this platform'}."
    )


def _wrapper_command(environment: Mapping[str, str]) -> list[str] | None:
    """Return the configured CLI wrapper, resolved to an absolute path.

    A wrapper's cache venv can be deleted between boots, so don't pin its interpreter.
    """
    configured = environment.get(WRAPPER_COMMAND_ENV, "").strip()
    if not configured:
        return None
    try:
        executable, *arguments = shlex.split(configured)
    except ValueError as exc:
        raise HostServiceError(f"Cannot parse {WRAPPER_COMMAND_ENV}={configured!r}.") from exc
    resolved = shutil.which(executable, path=environment.get("PATH"))
    if resolved is None:
        raise HostServiceError(
            f"Cannot find {executable!r} from {WRAPPER_COMMAND_ENV} on PATH; "
            "the host service launches through it."
        )
    # Resolve parent traversal through symlinks, preserving the wrapper's final symlink.
    try:
        parent = os.path.realpath(os.path.dirname(resolved), strict=True)
    except OSError as exc:
        raise HostServiceError(f"Cannot resolve wrapper directory for {executable!r}.") from exc
    absolute = os.path.join(parent, os.path.basename(resolved))
    if shutil.which(absolute) is None:
        raise HostServiceError(f"Cannot execute the resolved wrapper {absolute!r}.")
    return [absolute, *arguments]


def _service_command(server_url: str | None, environment: Mapping[str, str]) -> list[str]:
    """Build the persistent service entry-point command."""
    mode = ["--server", server_url] if server_url else ["--local"]
    wrapper = _wrapper_command(environment)
    if wrapper is not None:
        return [*wrapper, "host-service-entry", *mode]
    return [sys.executable, "-P", "-m", "omnigent.host.service_entry", *mode]


def launchd_service_launcher_prefix() -> list[str]:
    """Read and validate the host owner's optional launchd argv prefix."""
    path = global_config_path()
    try:
        config = load_global_config(path)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise HostServiceError(f"Cannot read host service configuration from {path}.") from exc
    host = config.get("host") if isinstance(config, dict) else None
    if not isinstance(host, dict) or "service_launcher" not in host:
        return []

    prefix = host["service_launcher"]
    setting = f"host.service_launcher in {path}"
    if (
        not isinstance(prefix, list)
        or not prefix
        or not all(isinstance(arg, str) for arg in prefix)
    ):
        raise HostServiceError(f"{setting} must be a nonempty list of string arguments.")
    if any(_CONTROL_CHAR_RE.search(arg) for arg in prefix):
        raise HostServiceError(f"{setting} arguments must not contain control characters.")
    executable = os.path.expanduser(prefix[0])
    if not os.path.isabs(executable):
        raise HostServiceError(f"{setting} must start with an absolute executable path.")
    if shutil.which(executable) is None:
        raise HostServiceError(f"{setting} executable is missing or not executable: {executable}")
    return [executable, *prefix[1:]]


def _clean_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Validate environment values before persisting them in a service file."""
    cleaned: dict[str, str] = {}
    for key, value in environment.items():
        valid_name = (
            bool(key) and "=" not in key and "\x00" not in key
            if platform.system() == "Windows"
            else _ENV_NAME_RE.fullmatch(key) is not None
        )
        if not valid_name:
            raise HostServiceError(f"Cannot persist invalid environment variable name {key!r}.")
        # launchd plists turn a carriage return into a newline; NUL cannot reach a process env.
        if "\x00" in value or "\r" in value:
            raise HostServiceError(
                f"Cannot persist environment variable {key!r} containing NUL or a carriage return."
            )
        cleaned[key] = value
    return dict(sorted(cleaned.items()))


def _posix_account_home() -> str | None:
    """Return the current user's absolute account home directory, if known."""
    env_home = os.environ.get("HOME", "")
    if os.path.isabs(env_home):
        return env_home
    try:
        import pwd

        pw_dir = pwd.getpwuid(_current_uid()).pw_dir
    except (HostServiceError, ImportError, KeyError, OSError):
        return None
    return pw_dir if os.path.isabs(pw_dir) else None


def _persisted_posix_environment(
    environment: Mapping[str, str],
    *,
    working_dir: str | Path | None,
) -> dict[str, str]:
    """Return *environment* with PATH narrowed to existing, unique directories."""
    persisted = dict(environment)
    path_value = persisted.get("PATH")
    if path_value is None:
        return persisted
    existing = [
        entry
        for entry in dict.fromkeys(path_value.split(os.pathsep))
        if entry
        and (
            os.path.isdir(entry)
            if os.path.isabs(entry)
            else working_dir is not None and os.path.isdir(os.path.join(working_dir, entry))
        )
    ]
    # Keep the original PATH when nothing resolves so a wholly unmounted or
    # synthetic PATH never collapses into an empty value.
    if existing:
        persisted["PATH"] = os.pathsep.join(existing)
    return persisted


def _launchd_payload(
    service: HostService,
    *,
    command: Sequence[str],
    environment: Mapping[str, str],
) -> bytes:
    """Render a launchd user-agent plist."""
    assert service.log_path is not None
    payload = {
        "Label": service.label,
        "ProgramArguments": list(command),
        "EnvironmentVariables": _persisted_posix_environment(environment, working_dir="/"),
        "RunAtLoad": True,
        # service_entry maps permanent host failures to a successful exit.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": str(service.log_path),
        "StandardErrorPath": str(service.log_path),
        # No ProcessType: the default (Standard) keeps runner/harness children
        # out of the background QoS band, which would starve their deadlines.
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _systemd_quote(value: str, *, escape_dollar: bool = False) -> str:
    """Quote one systemd unit value without invoking a shell."""
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("%", "%%")
    )
    if escape_dollar:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


def _systemd_unit(
    *,
    command: Sequence[str],
    environment: Mapping[str, str],
) -> bytes:
    """Render a systemd user service unit."""
    persisted_environment = _persisted_posix_environment(
        environment, working_dir=_posix_account_home()
    )
    env_lines = [
        f"Environment={_systemd_quote(f'{key}={value}')}"
        for key, value in persisted_environment.items()
    ]
    lines = [
        "[Unit]",
        "Description=Omnigent host",
        "Wants=network-online.target",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        *env_lines,
        # systemd expands dollars in arguments, but treats argv[0] literally.
        "ExecStart="
        + " ".join(
            _systemd_quote(part, escape_dollar=index > 0) for index, part in enumerate(command)
        ),
        "Restart=on-failure",
        "RestartPreventExitStatus=78 143",
        "RestartSec=10s",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines).encode()


def _atomic_write(path: Path, content: bytes) -> None:
    """Atomically write a private service definition."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        path.chmod(0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_path.exists():
            temp_path.unlink()


def _run_checked(args: Sequence[str]) -> None:
    """Run one service-manager command and surface a concise failure."""
    try:
        subprocess.run(
            list(args),
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise HostServiceError(f"Required service manager {args[0]!r} was not found.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise HostServiceError(
            f"Service manager command failed ({' '.join(args)}){suffix}"
        ) from exc


def _run_best_effort(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an idempotent service-manager cleanup command."""
    try:
        return subprocess.run(
            list(args),
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise HostServiceError(f"Required service manager {args[0]!r} was not found.") from exc


def _wait_for_launchd_unload(service_target: str) -> bool:
    """Wait for launchd to finish unloading a booted-out job.

    ``launchctl bootout`` unloads asynchronously, so a ``launchctl print``
    issued right after it can still report the job during the unload window.
    """
    deadline = time.monotonic() + _LAUNCHD_UNLOAD_TIMEOUT
    while True:
        if _run_best_effort(["launchctl", "print", service_target]).returncode != 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_LAUNCHD_UNLOAD_POLL_INTERVAL)


def _restore_file(path: Path, previous: bytes | None) -> None:
    """Restore a service definition after a manager command fails."""
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        _atomic_write(path, previous)


def _enable_launchd(service: HostService, content: bytes) -> None:
    assert service.log_path is not None
    service.log_path.parent.mkdir(parents=True, exist_ok=True)
    previous = service.path.read_bytes() if service.path.exists() else None
    domain = f"gui/{_current_uid()}"
    _run_best_effort(["launchctl", "bootout", f"{domain}/{service.label}"])
    _atomic_write(service.path, content)
    try:
        _run_checked(["launchctl", "bootstrap", domain, str(service.path)])
    except HostServiceError:
        _restore_file(service.path, previous)
        if previous is not None:
            _run_best_effort(["launchctl", "bootstrap", domain, str(service.path)])
        raise


def _enable_systemd(service: HostService, content: bytes) -> None:
    previous = service.path.read_bytes() if service.path.exists() else None
    changed = previous != content
    _atomic_write(service.path, content)
    try:
        _run_checked(["systemctl", "--user", "daemon-reload"])
        _run_checked(["systemctl", "--user", "enable", "--now", service.label])
        if previous is not None and changed:
            _run_checked(["systemctl", "--user", "restart", service.label])
    except HostServiceError:
        _restore_file(service.path, previous)
        _run_best_effort(["systemctl", "--user", "daemon-reload"])
        raise


def _record_service(service: HostService) -> None:
    """Add the service to the uninstall ledger."""
    from omnigent.install_ledger import LaunchAgentEntry, record_launch_agent

    try:
        record_launch_agent(
            LaunchAgentEntry(
                kind=service.kind,
                path=str(service.path),
                label=service.label,
                source="recorded",
                confidence="certain",
            )
        )
    except OSError as exc:
        raise HostServiceError(
            f"The service was enabled, but its uninstall record could not be written: {exc}"
        ) from exc


def _forget_service(service: HostService) -> None:
    """Remove the service from install ledgers."""
    from omnigent.install_ledger import remove_launch_agent

    try:
        remove_launch_agent(kind=service.kind, label=service.label)
    except OSError as exc:
        raise HostServiceError(
            f"The service was disabled, but its uninstall record could not be updated: {exc}"
        ) from exc


def validate_user_host_service(
    server_url: str | None,
    *,
    environment: Mapping[str, str],
) -> None:
    """Raise :class:`HostServiceError` if the host service cannot be defined.

    :param server_url: Remote server URL, or ``None`` for local mode.
    :param environment: Environment the service would persist.
    """
    service = _service_for_current_platform()
    clean_environment = _clean_environment(environment)
    if service.kind != "windows_task":
        _service_command(server_url, clean_environment)
    if service.kind == "launchd":
        launchd_service_launcher_prefix()


def enable_user_host_service(
    server_url: str | None,
    *,
    environment: Mapping[str, str],
) -> HostService:
    """Install, enable, and start the current user's host service."""
    service = _service_for_current_platform()
    clean_environment = _clean_environment(environment)
    if service.kind == "launchd":
        content = _launchd_payload(
            service,
            command=[
                *launchd_service_launcher_prefix(),
                *_service_command(server_url, clean_environment),
            ],
            environment=clean_environment,
        )
        _enable_launchd(service, content)
    elif service.kind == "systemd_user":
        command = _service_command(server_url, clean_environment)
        content = _systemd_unit(command=command, environment=clean_environment)
        _enable_systemd(service, content)
    else:
        from omnigent.host.windows_task import enable

        try:
            enable(service, server_url, clean_environment)
        except OSError as exc:
            raise HostServiceError(str(exc)) from exc
    _record_service(service)
    return service


def disable_user_host_service() -> HostService:
    """Stop, disable, and remove the current user's host service."""
    service = _service_for_current_platform()
    still_running = False
    if service.kind == "windows_task":
        from omnigent.host.windows_task import disable, installed

        snapshot = installed(service)
        if snapshot is not None:
            service = snapshot[0]
        else:
            from omnigent.install_ledger import backfill_ledger_path, ledger_path, load_ledger

            # A failed file removal keeps its ledger row even though the task
            # is already gone, including a previous config-home destination.
            for path in (ledger_path(), backfill_ledger_path()):
                ledger = load_ledger(path)
                if ledger is None:
                    continue
                entry = next(
                    (
                        entry
                        for entry in ledger.entries.launch_agents
                        if entry.kind == service.kind and entry.label == service.label
                    ),
                    None,
                )
                if entry is not None:
                    service = HostService(service.kind, Path(entry.path), service.label)
                    break
        disable(service)
    elif service.kind == "launchd":
        domain = f"gui/{_current_uid()}"
        service_target = f"{domain}/{service.label}"
        _run_best_effort(["launchctl", "bootout", service_target])
        still_running = not _wait_for_launchd_unload(service_target)
        # Unlink even when the job lingers: a retained RunAtLoad plist would
        # silently restore the service at the next login.
        service.path.unlink(missing_ok=True)
    else:
        disable_args = ["systemctl", "--user", "disable", "--now", service.label]
        if service.path.exists():
            _run_checked(disable_args)
        else:
            _run_best_effort(disable_args)
        service.path.unlink(missing_ok=True)
        _run_checked(["systemctl", "--user", "daemon-reload"])
    _forget_service(service)
    if still_running:
        raise HostServiceError(
            f"launchd service {service.label!r} is still running; its definition "
            "was removed, so it will not return at the next login."
        )
    return service


def _read_posix_service(
    service: HostService,
) -> tuple[list[str], str | None, str | None]:
    """Read the installed argv, server target and optional saved wrapper setting."""
    try:
        content = service.path.read_bytes()
        command: list[str] = []
        wrapper_setting = None
        if service.kind == "launchd":
            payload = plistlib.loads(content)
            if not isinstance(payload, dict):
                raise ValueError("Expected a plist dictionary")
            command = payload.get("ProgramArguments", [])
            if not isinstance(command, list) or not all(isinstance(p, str) for p in command):
                raise ValueError("Expected program arguments")
            environment = payload.get("EnvironmentVariables")
            if isinstance(environment, dict):
                recorded = environment.get(WRAPPER_COMMAND_ENV)
                if isinstance(recorded, str):
                    wrapper_setting = recorded
        else:
            for line in content.decode().splitlines():
                if line.startswith("ExecStart="):
                    # Match _systemd_unit: argv[0] never double-escapes dollars.
                    parts = shlex.split(line[len("ExecStart=") :])
                    command = [
                        (part.replace("$$", "$") if index else part).replace("%%", "%")
                        for index, part in enumerate(parts)
                    ]
                    break
        # The service mode comes after any launcher or wrapper flags.
        if command[-2:-1] == ["--server"]:
            target = command[-1]
        elif command[-1:] == ["--local"]:
            target = None
        else:
            raise ValueError("Expected a host service mode")
    except (OSError, ValueError, IndexError, plistlib.InvalidFileException) as exc:
        raise HostServiceError(
            f"Cannot read the target of the installed host service {service.path}."
        ) from exc
    return command, target, wrapper_setting


def installed_user_host_service() -> tuple[HostService, str | None] | None:
    """Read the installed service and its target; unsupported platforms return None."""
    if platform.system() not in ("Darwin", "Linux", "Windows"):
        return None
    service = _service_for_current_platform()
    if service.kind == "windows_task":
        from omnigent.host.windows_task import installed

        return installed(service)
    if not service.path.exists():
        return None
    _command, target, _wrapper = _read_posix_service(service)
    return service, target


def installed_posix_wrapper_command(service: HostService) -> str | None:
    """Recover the exact wrapper argv for a service refresh from an unwrapped CLI."""
    command, target, wrapper_setting = _read_posix_service(service)
    arguments = command[: -(2 if target is not None else 1)]
    if arguments[-1:] != ["host-service-entry"]:
        return None
    wrapper = arguments[:-1]
    if service.kind == "launchd":
        if wrapper_setting is not None and wrapper_setting.strip():
            try:
                count = len(shlex.split(wrapper_setting))
            except ValueError as exc:
                raise HostServiceError("Cannot parse the installed host wrapper setting.") from exc
            wrapper = wrapper[-count:]
        else:
            prefix = launchd_service_launcher_prefix()
            if wrapper[: len(prefix)] == prefix:
                wrapper = wrapper[len(prefix) :]
    return shlex.join(wrapper) if wrapper else None


def stop_user_host_service(service: HostService) -> None:
    """Stop the service while preserving its installed definition."""
    if service.kind == "windows_task":
        from omnigent.host.windows_task import stop

        stop(service)
    elif service.kind == "launchd":
        domain = f"gui/{_current_uid()}"
        service_target = f"{domain}/{service.label}"
        _run_best_effort(["launchctl", "bootout", service_target])
        if not _wait_for_launchd_unload(service_target):
            raise HostServiceError(
                f"launchd service {service.label!r} did not stop before the update."
            )
    else:
        _run_checked(["systemctl", "--user", "stop", service.label])


def start_user_host_service(service: HostService) -> None:
    """Start the installed service definition as-is."""
    if service.kind == "windows_task":
        from omnigent.host.windows_task import start

        start(service)
        return
    if not service.path.exists():
        raise HostServiceError(f"Host service definition disappeared: {service.path}")
    if service.kind == "launchd":
        _run_checked(
            [
                "launchctl",
                "bootstrap",
                f"gui/{_current_uid()}",
                str(service.path),
            ]
        )
    else:
        _run_checked(["systemctl", "--user", "daemon-reload"])
        _run_checked(["systemctl", "--user", "start", service.label])


def current_platform_host_service() -> HostService | None:
    """Return the current platform's fixed host service target, or ``None``."""
    try:
        return _service_for_current_platform()
    except HostServiceError:
        return None


def running_in_omnigent_session_env(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the caller environment marks an Omnigent session."""
    source = os.environ if env is None else env
    return bool(
        source.get("OMNIGENT_RUNNER_ID")
        or source.get("OMNIGENT_SESSION_ID")
        or source.get("OMNIGENT") == "1"
    )


def _external_terminal_hint() -> str:
    system = platform.system()
    if system == "Windows":
        return "a plain PowerShell window outside Omnigent"
    if system == "Darwin":
        return "a plain terminal outside Omnigent (such as macOS Terminal)"
    return "a plain terminal outside Omnigent"


def format_inside_host_refusal(action: str) -> str:
    """Build the refusal message when a command would stop its own host tree."""
    return (
        f"Refusing to run `{action}` from inside the Omnigent host process tree: "
        "stopping the host would terminate this session before the command can finish. "
        f"Re-run the same command and arguments from {_external_terminal_hint()}."
    )


def _current_process_ancestors() -> list[psutil.Process]:
    """Return the current process followed by its living ancestors."""
    try:
        current = psutil.Process(os.getpid())
        return [current, *current.parents()]
    except psutil.Error:
        return []


_HOST_RUNTIME_MODULES = frozenset(
    {
        "omnigent.host.service_entry",
        "omnigent.host._daemon_entry",
        "omnigent.runner._entry",
        "omnigent.runner._zygote",
    }
)
_HOST_MANAGEMENT_SUBCOMMANDS = frozenset(
    {
        "enable",
        "disable",
        "stop",
        "status",
        "sessions",
        "logs",
        "update",
        "rebind",
        "restart",
        "doctor",
        "list",
        "info",
    }
)
_PYTHON_NAME_RE = re.compile(r"pythonw?\d+(?:\.\d+)*")


def _basename_lower(path_text: str) -> str:
    return re.split(r"[/\\]", path_text)[-1].casefold()


def _is_python_executable(argv0: str) -> bool:
    name = _basename_lower(argv0)
    if name.endswith(".exe"):
        name = name[:-4]
    return name in ("python", "pythonw", "pypy", "pypy3") or bool(_PYTHON_NAME_RE.fullmatch(name))


def cmdline_invokes_python_module(args: Sequence[str], modules: frozenset[str]) -> bool:
    """Return True when *args* launches one of *modules* via a Python ``-m`` entrypoint."""
    if len(args) < 2 or not _is_python_executable(args[0]):
        return False
    lowered = [arg.casefold() for arg in args]
    index = 1
    while index < len(lowered):
        token = lowered[index]
        if token in ("-", "--") or not token.startswith("-"):
            return False
        if token.startswith("--"):
            index += 2 if token == "--check-hash-based-pycs" else 1
            continue
        # Parse CPython short-option clusters (e.g. -P, -Ic<code>, -Pm<mod>, -IW<opt>).
        consumed_next = False
        for pos in range(1, len(token)):
            ch = token[pos]
            if ch == "c":
                return False
            if ch == "m":
                mod = (
                    token[pos + 1 :]
                    if pos + 1 < len(token)
                    else (lowered[index + 1] if index + 1 < len(lowered) else "")
                )
                return mod in modules
            if ch in ("w", "x"):
                consumed_next = pos == len(token) - 1
                break
        index += 2 if consumed_next else 1
    return False


def cmdline_is_host_runtime(args: Sequence[str]) -> bool:
    """Return True when *args* launches an Omnigent host service, daemon, or runner."""
    if len(args) < 2:
        return False
    lowered = [arg.casefold() for arg in args]
    exe_name = _basename_lower(args[0])
    if (
        exe_name in ("omni", "omnigent", "omni.exe", "omnigent.exe")
        and len(lowered) >= 4
        and lowered[1:3] == ["host", "--server"]
        and bool(lowered[3])
        and not any(arg in _HOST_MANAGEMENT_SUBCOMMANDS for arg in lowered[4:])
    ):
        return True
    if _is_python_executable(args[0]):
        return cmdline_invokes_python_module(args, _HOST_RUNTIME_MODULES)
    # Non-Python wrapper entry: <wrapper> [subcmd] host-service-entry (--local | --server <url>)
    for index in range(1, min(len(lowered), 3)):
        if lowered[index] == "host-service-entry":
            tail = lowered[index + 1 :]
            valid_tail = tail == ["--local"] or (
                len(tail) == 2 and tail[0] == "--server" and bool(tail[1])
            )
            if valid_tail and not any(
                flag in ("-c", "-command", "--command", "/c", "/k") for flag in lowered[1:index]
            ):
                return True
            break
    return False


def _launchd_service_pid(label: str) -> int | None:
    """Return the running PID of launchd job *label*, or ``None`` if not running."""
    try:
        result = _run_best_effort(["launchctl", "list"])
    except (HostServiceError, OSError, subprocess.SubprocessError):
        return None
    if not isinstance(result, subprocess.CompletedProcess) or result.returncode != 0:
        return None
    for row in result.stdout.splitlines():
        columns = row.split(None, 2)
        if len(columns) == 3 and columns[2] == label and columns[0].isdigit():
            pid = int(columns[0])
            if pid > 0:
                return pid
    return None


def _in_systemd_unit_cgroup(unit: str, cgroup_path: Path = Path("/proc/self/cgroup")) -> bool:
    """Return True when the current process belongs to systemd unit *unit*."""
    try:
        content = cgroup_path.read_text(encoding="utf-8")
    except OSError:
        return False
    for line in content.splitlines():
        _, separator, path = line.partition("::")
        if not separator:
            parts = line.split(":", 2)
            path = parts[2] if len(parts) == 3 else ""
        if unit in path.strip().split("/"):
            return True
    return False


def _systemd_service_pid(label: str) -> int | None:
    """Return the MainPID of systemd user service *label*, or ``None``."""
    try:
        result = _run_best_effort(
            ["systemctl", "--user", "show", "--property", "MainPID", "--value", label]
        )
    except (HostServiceError, OSError, subprocess.SubprocessError):
        return None
    if not isinstance(result, subprocess.CompletedProcess) or result.returncode != 0:
        return None
    text = result.stdout.strip()
    if text.isdigit():
        pid = int(text)
        return pid if pid > 0 else None
    return None


def is_descendant_of_host_service(
    service: HostService,
    *,
    ancestors: Sequence[psutil.Process] | None = None,
) -> bool:
    """Return True when the current process descends from *service*."""
    chain = list(_current_process_ancestors() if ancestors is None else ancestors)
    ancestor_pids = {proc.pid for proc in chain}
    if service.kind == "launchd":
        job_pid = _launchd_service_pid(service.label)
        return job_pid is not None and job_pid in ancestor_pids
    if service.kind == "systemd_user":
        if _in_systemd_unit_cgroup(service.label):
            return True
        main_pid = _systemd_service_pid(service.label)
        return main_pid is not None and main_pid in ancestor_pids
    if service.kind == "windows_task" and platform.system() == "Windows":
        own_pid = os.getpid()
        for proc in chain:
            if proc.pid == own_pid:
                continue
            try:
                args = proc.cmdline()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if cmdline_is_host_runtime(args):
                return True
    return False


def _ancestor_matches_daemon_records(
    records: Sequence[HostDaemonRecord],
    ancestor_pids: set[int],
) -> bool:
    if not records or not ancestor_pids:
        return False
    from omnigent.host.daemon_lifecycle import pid_is_recorded_daemon

    return any(
        record.pid in ancestor_pids and pid_is_recorded_daemon(record) for record in records
    )


def _process_listens_on_port(proc: psutil.Process, port: int) -> bool | None:
    """Return True/False if *proc* listens on *port*, or None if inaccessible."""
    try:
        connections = proc.net_connections(kind="tcp")
    except (psutil.AccessDenied, AttributeError):
        return None
    except psutil.Error:
        return False
    return any(
        conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port
        for conn in connections
    )


def _ancestor_matches_local_server(
    ancestors: Sequence[psutil.Process],
    ancestor_pids: set[int],
) -> bool:
    if not ancestor_pids:
        return False
    from omnigent.host.local_server import (
        _DEFAULT_LOCAL_PORT,
        _local_server_health_ok,
        _pid_alive,
        _process_uses_local_data_dir,
        _read_local_server_pid_file,
        find_untracked_local_server_pid,
    )

    existing = _read_local_server_pid_file()
    if existing is not None:
        pid, _tracked_port = existing
        if _pid_alive(pid) and pid in ancestor_pids:
            return True
    # Always check whether an ancestor is the live listener on the canonical port,
    # even when local_server.pid holds a stale/recycled PID.
    needs_port_sweep = False
    for proc in ancestors:
        if not isinstance(proc, psutil.Process):
            needs_port_sweep = True
            continue
        listens = _process_listens_on_port(proc, _DEFAULT_LOCAL_PORT)
        if listens is True:
            if _process_uses_local_data_dir(proc.pid) and _local_server_health_ok(
                f"http://127.0.0.1:{_DEFAULT_LOCAL_PORT}"
            ):
                return True
        elif listens is None and _process_uses_local_data_dir(proc.pid):
            needs_port_sweep = True
    if needs_port_sweep:
        untracked_pid = find_untracked_local_server_pid()
        if untracked_pid is not None and untracked_pid in ancestor_pids:
            return True
    return False


def ensure_not_inside_host_tree(
    *,
    action: str,
    service: HostService | None = None,
    services: Sequence[HostService] = (),
    daemon_records: Sequence[HostDaemonRecord] = (),
    extra_pids: Sequence[int] | set[int] = (),
    check_local_server: bool = False,
    check_session_env: bool = True,
    allow_if_other_daemon_is_ancestor: Sequence[HostDaemonRecord] = (),
) -> None:
    """Raise :class:`HostServiceError` if running *action* would stop our own host.

    Refuses before any drain or stop call when the invoking process descends
    from a target daemon, local server, or OS host service, or carries Omnigent
    session environment markers for a matching host teardown.
    """
    ancestors = _current_process_ancestors()
    ancestor_pids = {proc.pid for proc in ancestors}
    if _ancestor_matches_daemon_records(daemon_records, ancestor_pids):
        raise HostServiceError(format_inside_host_refusal(action))
    if extra_pids and ancestor_pids:
        from omnigent.host.local_server import _pid_alive

        if any(pid in ancestor_pids and _pid_alive(pid) for pid in extra_pids):
            raise HostServiceError(format_inside_host_refusal(action))
    if check_local_server and _ancestor_matches_local_server(ancestors, ancestor_pids):
        raise HostServiceError(format_inside_host_refusal(action))
    target_services = [*([] if service is None else [service]), *services]
    for target_service in target_services:
        if is_descendant_of_host_service(target_service, ancestors=ancestors):
            raise HostServiceError(format_inside_host_refusal(action))
    if check_session_env and running_in_omnigent_session_env():
        if allow_if_other_daemon_is_ancestor:
            target_pids = {record.pid for record in daemon_records}
            other_records = [
                record
                for record in allow_if_other_daemon_is_ancestor
                if record.pid not in target_pids
            ]
            if _ancestor_matches_daemon_records(other_records, ancestor_pids):
                return
        raise HostServiceError(format_inside_host_refusal(action))
