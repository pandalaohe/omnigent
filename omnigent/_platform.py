"""Central, dependency-light platform flags and OS-portability helpers.

omnigent grew up on Linux/macOS and bakes a number of POSIX assumptions into
process management, shells, and user identity. This module is the single place
that answers "which OS are we on?" and provides the small portable primitives
that the rest of the package uses instead of branching on :data:`os.name`
ad hoc.

Keep this module import-cheap and free of heavy/optional dependencies: it is
imported very early (and on Windows it must import before any POSIX-only module
would otherwise crash), so it must never pull in ``fcntl``/``termios``/``pty``
or anything platform-specific at module top level.
"""

from __future__ import annotations

import getpass
import hashlib
import logging
import os
import platform
import shutil
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

CLI_FALLBACK_DIRS_ENV_VAR = "OMNIGENT_CLI_FALLBACK_DIRS"


_SCOPED_ENV: ContextVar[Mapping[str, str] | None] = ContextVar("omnigent_scoped_env", default=None)


def effective_env(env: Mapping[str, str] | None = None) -> Mapping[str, str]:
    """Return *env*, else the active scoped environment, else ``os.environ``."""
    if env is not None:
        return env
    scoped = _SCOPED_ENV.get()
    return os.environ if scoped is None else scoped


@contextmanager
def scoped_env(env: Mapping[str, str] | None) -> Iterator[None]:
    """Temporarily bind *env* for environment-aware lookups in this context."""
    if env is None:
        yield
        return
    token = _SCOPED_ENV.set(env)
    try:
        yield
    finally:
        _SCOPED_ENV.reset(token)


# Common global install dirs for npm/homebrew CLIs, probed when a binary isn't
# on ``PATH``. The host daemon snapshots ``PATH`` at spawn and never refreshes
# it, so a CLI installed into an nvm/npm/homebrew bin dir that only interactive
# shell init puts on ``PATH`` is invisible to ``shutil.which``.
def _cli_fallback_dirs() -> tuple[Path, ...]:
    """Return the global install dirs to probe when a CLI isn't on ``PATH``.

    Includes nvm's version-specific bin dirs (``~/.nvm/versions/node/*/bin``),
    where npm global installs land under nvm — the common driver of a CLI that
    a foreground shell sees but the daemon's frozen ``PATH`` doesn't.
    ``OMNIGENT_CLI_FALLBACK_DIRS`` replaces this list with path-separated
    directories; an empty value disables fallback discovery.
    """
    resolved_env = effective_env()
    if (override := resolved_env.get(CLI_FALLBACK_DIRS_ENV_VAR)) is not None:
        return tuple(Path(directory) for directory in override.split(os.pathsep) if directory)
    home = Path.home()
    dirs = [
        home / ".local" / "bin",
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
        home / ".npm-global" / "bin",
    ]
    if IS_WINDOWS:
        from omnigent._windows_launcher import windows_known_cli_dirs

        known = windows_known_cli_dirs(home=home)
        existing = {str(d).lower() for d in known}
        tail = [d for d in dirs if str(d).lower() not in existing]
        dirs = [*known, *tail]
    # nvm keeps global bins per Node version; newest first so a current install
    # wins over a stale one. Sort by parsed numeric version (so v10 > v9, not
    # the lexicographic order in which "v10" < "v9").
    nvm_versions = home / ".nvm" / "versions" / "node"
    with suppress(OSError):
        version_dirs = [p for p in nvm_versions.iterdir() if p.is_dir()]
        version_dirs.sort(key=lambda p: _parse_node_version(p.name), reverse=True)
        dirs.extend(p / "bin" for p in version_dirs)
    return tuple(dirs)


def _parse_node_version(name: str) -> tuple[int, ...]:
    """Parse an nvm version dir name (e.g. ``"v20.5.0"``) into a sortable tuple.

    Non-numeric or malformed names sort lowest (empty tuple) so real versions
    win over anything unparseable.
    """
    parts = name.lstrip("v").split(".")
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return ()


def resolve_cli_binary(
    name: str,
    *,
    env_var: str | None = None,
    which: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve a CLI binary that may live off the process ``PATH``.

    Checks an optional ``env_var`` override first (an explicit path or a name
    on ``PATH``), then ``PATH`` via :func:`shutil.which`, then a ladder of
    common global install dirs (:func:`_cli_fallback_dirs`). This survives the
    host daemon's frozen ``PATH``, which omits nvm/npm/homebrew bin dirs that
    only interactive shell init adds. Returns ``None`` when none resolve; the
    caller decides whether that's fatal.

    :param name: The binary name, e.g. ``"codex"`` or ``"claude"``.
    :param env_var: Optional env var holding an override path/name, e.g.
        ``"OMNIGENT_CODEX_PATH"``.
    :param which: PATH-lookup hook, defaulting to :func:`shutil.which` (scoped to
        ``env["PATH"]`` when *env* is provided). The native harness resolvers
        thread their own test seam through here; the fallback ladder always uses
        the real filesystem.
    :param env: Optional environment mapping to inspect instead of ``os.environ``.
    :returns: An absolute path to the executable, or ``None``.
    """
    resolved_env = effective_env(env)
    if which is None:
        if resolved_env is not os.environ:
            env_path = resolved_env.get("PATH")
            which = lambda target: shutil.which(target, path=env_path)  # noqa: E731
        else:
            which = shutil.which
    if env_var:
        override = resolved_env.get(env_var, "").strip()
        if override:
            resolved = which(override)
            if resolved:
                return resolved
            if IS_WINDOWS:
                from omnigent._windows_launcher import probe_windows_binary_in_dir

                override_path = Path(override)
                if override_path.parent != Path(".") or os.path.isabs(override):
                    probed = probe_windows_binary_in_dir(override_path.parent, override_path.name)
                    if probed:
                        return probed
            if os.access(override, os.X_OK) and os.path.isfile(override):
                return override
            # A set-but-unresolvable override (typo, moved/non-executable
            # binary) silently falling through to PATH would launch a
            # *different* binary than intended — warn so the misconfig surfaces.
            _logger.warning(
                "%s=%r does not resolve to an executable file; falling back to PATH for %r.",
                env_var,
                override,
                name,
            )
    on_path = which(name)
    if on_path is not None:
        return on_path
    with scoped_env(resolved_env):
        if IS_WINDOWS:
            from omnigent._windows_launcher import (
                probe_windows_binary_in_dir,
                windows_registry_path_dirs,
            )

            # Probe Machine + User registry PATH when fallback discovery is not
            # overridden, so tools installed after host startup resolve too.
            if resolved_env.get(CLI_FALLBACK_DIRS_ENV_VAR) is None:
                for directory in windows_registry_path_dirs():
                    probed = probe_windows_binary_in_dir(directory, name)
                    if probed:
                        return probed
            for directory in _cli_fallback_dirs():
                probed = probe_windows_binary_in_dir(directory, name)
                if probed:
                    return probed
                candidate = directory / name
                # Keep shutil.which fallback for tests that stub shutil.which on a virtual path.
                resolved = which(str(candidate))
                if resolved:
                    return resolved
            return None
        for directory in _cli_fallback_dirs():
            candidate = directory / name
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return str(candidate)
        return None


#: True on native Windows (cmd/PowerShell), i.e. ``os.name == "nt"``. This is
#: *not* true under WSL, where Python reports a Linux platform.
IS_WINDOWS = os.name == "nt"
#: True on any POSIX host (Linux, macOS, BSD, WSL).
IS_POSIX = os.name == "posix"
#: True on Linux specifically (the only platform with bwrap + seccomp).
IS_LINUX = sys.platform.startswith("linux")
#: True on macOS specifically (the seatbelt sandbox platform).
IS_DARWIN = sys.platform == "darwin"


def is_wsl() -> bool:
    """Return whether this Linux process is running under Windows Subsystem for Linux.

    WSL reports itself as Linux to Python, so this deliberately checks the
    kernel identity rather than relying on :data:`sys.platform`.
    """
    if not IS_LINUX:
        return False
    try:
        version = Path("/proc/version").read_text(encoding="utf-8")
    except OSError:
        version = ""
    kernel_identity = " ".join(
        (version, platform.release(), platform.version(), platform.uname().release)
    ).lower()
    return "microsoft" in kernel_identity or "wsl" in kernel_identity


#: Non-sensitive Windows environment variables that a spawned omnigent
#: subprocess needs to function, for env-passthrough allowlists that otherwise
#: assume POSIX names. Python uppercases env keys on Windows, so these match
#: ``os.environ`` as stored; they are absent on POSIX, so including them in an
#: allowlist is a no-op there (only present vars pass through).
#:
#: - ``SYSTEMROOT`` is MANDATORY: Winsock loads its providers from
#:   ``%SystemRoot%\system32\mswsock.dll``, so a child without it dies at
#:   ``import asyncio`` with ``WinError 10106`` (WSAEPROVIDERFAILEDINIT).
#: - ``USERPROFILE`` / ``HOMEDRIVE`` / ``HOMEPATH`` let ``Path.home()`` /
#:   ``expanduser("~")`` resolve (the Windows analog of POSIX ``HOME``).
#: - ``APPDATA`` / ``LOCALAPPDATA`` are where Windows apps (keyring, pip, npm,
#:   …) keep per-user config and cache.
#: - ``PROGRAMDATA``: Win32-OpenSSH resolves ``%ProgramData%\ssh`` at startup;
#:   without it ssh / ssh-keygen / ssh-add exit 255 silently, breaking git over SSH.
#: - ``PROGRAMFILES`` / ``PROGRAMFILES(X86)`` locate tools like MSVC's vswhere
#:   (x86 first, then native); ``PROGRAMW6432`` is the 64-bit Program Files
#:   path needed by 32-bit WOW64 children.
#: - The rest let a Windows process and shell resolve binaries normally.
#:
#: All are path/identity constants, not credentials — consistent with POSIX
#: ``HOME``/``PATH`` already being allowed.
WINDOWS_ENV_PASSTHROUGH: tuple[str, ...] = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
)


#: Directories holding Windows' own ``bash.exe`` — the launcher that boots the
#: default WSL distro instead of running commands on the Windows host:
#: ``%SystemRoot%\System32`` (``Sysnative`` under WoW64) and the Store alias
#: under ``%LocalAppData%\Microsoft\WindowsApps``.
_WSL_LAUNCHER_DIRS = frozenset({"system32", "sysnative", "windowsapps"})


def _is_wsl_bash_launcher(path: str) -> bool:
    """Return whether *path* is Windows' ``bash.exe`` launcher for WSL.

    Recognised by location alone (:data:`_WSL_LAUNCHER_DIRS`), so the check
    depends neither on the host OS nor on ``SystemRoot`` being set; no POSIX
    ``PATH`` carries a bash under those directories, so it is a no-op there.

    :param path: Executable path, e.g. ``"C:\\Windows\\System32\\bash.exe"``.
    :returns: ``True`` for the WSL launcher locations.
    """
    candidate = Path(path)
    return (
        candidate.name.lower() in ("bash", "bash.exe")
        and candidate.parent.name.lower() in _WSL_LAUNCHER_DIRS
    )


def _shell_on_path(name: str) -> str | None:
    """Return the first ``name`` on ``PATH`` that is not the WSL launcher."""
    for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
        found = shutil.which(name, path=directory) if directory else None
        if found is not None and not _is_wsl_bash_launcher(found):
            return found
    return None


def _git_for_windows_bash() -> str | None:
    """Return Git for Windows' ``bin\\bash.exe``, or ``None`` when Git is absent.

    Looks beside the ``git`` on ``PATH`` first (Git installs ``cmd\\git.exe``
    next to ``bin\\bash.exe``), then in the standard per-machine and per-user
    install locations. The env keys are spelled as Windows stores them.
    """
    git_roots: list[str] = []
    git = shutil.which("git")
    if git:
        git_roots.append(os.path.dirname(os.path.dirname(os.path.abspath(git))))
    install_bases = [
        os.environ.get(var) for var in ("PROGRAMFILES", "PROGRAMW6432", "PROGRAMFILES(X86)")
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        install_bases.append(os.path.join(local_app_data, "Programs"))
    git_roots.extend(os.path.join(base, "Git") for base in install_bases if base)
    for root in git_roots:
        candidate = os.path.join(root, "bin", "bash.exe")
        if os.path.isfile(candidate):
            return candidate
    return None


def posix_shell_path() -> str | None:
    """Locate the POSIX shell that runs agent commands on this host.

    Takes the first ``bash`` on ``PATH`` that is not the WSL launcher, so a Git
    for Windows, MSYS2, or Cygwin bash behind the launcher still wins. On
    Windows it then probes Git for Windows' bash, because a PowerShell-started
    host usually has Git's ``cmd`` dir on ``PATH`` but not its ``usr\\bin``.
    Falls back to ``sh``.

    :returns: Absolute path to the shell, or ``None`` when none is installed.
    """
    bash = _shell_on_path("bash")
    if bash is not None:
        return bash
    if IS_WINDOWS:
        git_bash = _git_for_windows_bash()
        if git_bash is not None:
            return git_bash
    return _shell_on_path("sh")


@cache
def _windows_os_env_shell_selection() -> tuple[str, bool]:
    posix = posix_shell_path()
    if posix is not None:
        return posix, True
    return os.environ.get("COMSPEC", "cmd.exe"), False


def windows_os_env_shell_path() -> str:
    """Share the Windows shell selection until its POSIX executable disappears."""
    shell, posix = _windows_os_env_shell_selection()
    if posix and not os.path.isfile(shell):
        _windows_os_env_shell_selection.cache_clear()
        shell, _ = _windows_os_env_shell_selection()
    return shell


def default_shell_argv(command: str) -> list[str]:
    """
    Build the argv to run ``command`` through the host's default shell.

    On POSIX this mirrors the long-standing behavior: prefer ``bash`` with
    ``--noprofile --norc`` (skip user rc files for a predictable environment),
    falling back to ``sh -c``. On Windows there is no ``/bin/sh``; route through
    ``cmd.exe`` (``%COMSPEC%``) with ``/c``.

    :param command: The shell command string to execute.
    :returns: An argv list suitable for :func:`subprocess.Popen` (no
        ``shell=True`` needed).
    """
    if IS_WINDOWS:
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", command]
    import shutil

    bash = shutil.which("bash")
    if bash:
        return [bash, "--noprofile", "--norc", "-c", command]
    sh = shutil.which("sh") or "/bin/sh"
    return [sh, "-c", command]


#: Interactive shells we honor as a POSIX user's login shell. Unsupported or
#: unresolved login shells fall back to bash for a predictable pane.
_POSIX_INTERACTIVE_SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh"})

#: Native Windows shells in offer order. Only these are discovered on Windows;
#: bash/WSL and POSIX login-shell rules do not apply there.
_WINDOWS_INTERACTIVE_SHELLS = ("pwsh", "powershell", "cmd")
#: Windows PowerShell builds suppress their startup banner and initialize UTF-8
#: console/pipeline encodings without touching the user's ``$PROFILE``.
_WINDOWS_POWERSHELL_SHELLS = frozenset({"pwsh", "powershell"})
_WINDOWS_POWERSHELL_UTF8_INIT = (
    "[Console]::InputEncoding = [Console]::OutputEncoding = "
    "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)"
)
_WINDOWS_POWERSHELL_ARGS = ("-NoLogo", "-NoExit", "-Command", _WINDOWS_POWERSHELL_UTF8_INIT)
#: A real Windows shell is a native image; ``shutil.which`` also returns
#: npm-style ``.cmd``/``.bat`` shims, which ConPTY cannot spawn as a shell.
_WINDOWS_NATIVE_EXECUTABLE_SUFFIXES = (".exe", ".com")

#: Every shell basename host/server normalization accepts, on any OS: a POSIX
#: server must accept a Windows host's inventory (and vice versa). Resolution
#: stays OS-scoped (see :func:`_resolve_interactive_shell`).
_KNOWN_INTERACTIVE_SHELLS = _POSIX_INTERACTIVE_SHELLS | frozenset(_WINDOWS_INTERACTIVE_SHELLS)

#: Mainstream interactive shells we proactively offer as launch choices (the
#: "New shell" picker), in display order. The user's login shell is
#: offered first regardless (see :func:`installed_interactive_shells`); this is
#: the set of well-known alternatives we surface beyond it.
_OFFERED_INTERACTIVE_SHELLS = ("bash", "zsh", "fish")


def interactive_shell_args(name: str, *, standalone: bool) -> list[str]:
    """Return the extra argv for an interactive shell terminal.

    POSIX keeps the historical argv: a standalone host shell is a login shell
    (``-l``), while a shell launched on a session's behalf takes no arguments
    (TS36). Windows PowerShell suppresses its startup banner and initializes
    UTF-8 console/pipeline encodings in both modes while preserving
    ``$PROFILE``; ``-Command`` must remain the trailing option. ``cmd`` takes
    no arguments.

    :param name: Shell basename from a normalized inventory.
    :param standalone: ``True`` for a user-facing host shell pane, ``False`` for
        a shell spawned on a session's behalf.
    :returns: Extra argv entries, e.g. ``["-l"]`` or PowerShell UTF-8 startup args.
    """
    if IS_WINDOWS:
        return list(_WINDOWS_POWERSHELL_ARGS) if name in _WINDOWS_POWERSHELL_SHELLS else []
    return ["-l"] if standalone else []


def normalize_interactive_shells(shells: object) -> list[str]:
    """Return supported shell basenames in input order, without duplicates."""
    if not isinstance(shells, (list, tuple)):
        return []
    normalized: list[str] = []
    for shell in shells:
        if (
            isinstance(shell, str)
            and shell in _KNOWN_INTERACTIVE_SHELLS
            and shell not in normalized
        ):
            normalized.append(shell)
    return normalized


#: Standard absolute locations for interactive shells, probed when a shell
#: isn't on ``PATH``. The host daemon snapshots ``PATH`` at spawn; a daemon
#: launched from a GUI / ``launchd`` / minimal-env context inherits a stripped
#: ``PATH`` that omits ``/bin`` (or ``/usr/bin``), where the system shells live
#: — so a bare ``shutil.which("zsh")`` misses them there even though they exist.
_INTERACTIVE_SHELL_DIRS = ("/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin")


def _resolve_windows_interactive_shell(name: str) -> str | None:
    """Resolve a native Windows shell, ignoring ``.cmd``/``.bat`` shims.

    ``shutil.which`` honors ``PATHEXT``, so it also returns npm-style
    ``.cmd``/``.bat`` shims, which are not spawnable shell processes. Only a
    native ``.exe``/``.com`` counts as installed. ``$SHELL`` and the POSIX
    fallback dirs are never consulted on Windows.

    :param name: A shell basename such as ``"pwsh"`` or ``"cmd"``.
    :returns: An executable path, or ``None`` when no native shell resolves.
    """
    if name not in _WINDOWS_INTERACTIVE_SHELLS:
        return None
    resolved = shutil.which(name)
    if resolved is None:
        return None
    if Path(resolved).suffix.lower() not in _WINDOWS_NATIVE_EXECUTABLE_SUFFIXES:
        return None
    return resolved


def _posix_login_shell() -> str:
    """Read the host's login shell even when started without ``$SHELL``."""
    shell = os.environ.get("SHELL", "").strip()
    if shell:
        return shell

    import pwd

    with suppress(KeyError, OSError):
        return pwd.getpwuid(os.getuid()).pw_shell.strip()
    return ""


def _resolve_interactive_shell(name: str) -> str | None:
    """Resolve an interactive-shell basename to an executable, off ``PATH`` too.

    Accepts known basenames only. A matching absolute login shell executable
    wins, followed by ``PATH`` and the well-known absolute shell dirs
    (:data:`_INTERACTIVE_SHELL_DIRS`). This survives the host
    daemon's frozen/stripped ``PATH`` — the driver of the "only bash offered"
    bug on GUI/launchd-launched hosts — where the shells exist on disk but not
    on the daemon's ``PATH``.

    :param name: A shell basename such as ``"zsh"`` or ``"bash"``.
    :returns: An executable path, or ``None`` when the shell isn't installed.
        On Windows, only a native ``.exe``/``.com`` resolved from ``PATH``
        counts; ``$SHELL`` and the POSIX dirs are not consulted.
    """
    import shutil

    if os.path.basename(name) != name or name not in _KNOWN_INTERACTIVE_SHELLS:
        return None
    if IS_WINDOWS:
        # Native Windows discovery only; no $SHELL, no POSIX fallback dirs.
        return _resolve_windows_interactive_shell(name)
    if name not in _POSIX_INTERACTIVE_SHELLS:
        # Windows names are in the normalization allowlist so a server accepts a
        # Windows host's inventory, but they are not POSIX login shells.
        return None

    login_shell = _posix_login_shell()
    if (
        os.path.isabs(login_shell)
        and os.path.basename(login_shell) == name
        and os.path.isfile(login_shell)
        and os.access(login_shell, os.X_OK)
    ):
        return login_shell

    on_path = shutil.which(name)
    if on_path is not None:
        return on_path
    for directory in _INTERACTIVE_SHELL_DIRS:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def default_interactive_shell() -> str:
    """
    Basename of the user's login shell for an interactive terminal.

    Uses ``$SHELL`` or the OS account record and keeps its basename when it
    names a known POSIX shell that resolves. The runner resolves that basename
    using the same login shell, then ``PATH``, then the standard shell dirs
    (:func:`_resolve_interactive_shell`). Without a resolvable login shell the
    default is ``"bash"``. On Windows it is the first native shell that resolves (``cmd``
    nominally when none do; the inventory itself stays empty then).

    :returns: A shell basename such as ``"zsh"``, ``"fish"``, or ``"bash"``.
    """
    if IS_WINDOWS:
        # Native tmux/PTY terminals are unsupported on Windows; the inventory
        # is whatever native PowerShell/cmd actually resolves (possibly empty).
        inventory = installed_interactive_shells()
        return inventory[0] if inventory else "cmd"

    shell = _posix_login_shell()
    name = os.path.basename(shell)
    if name in _POSIX_INTERACTIVE_SHELLS:
        # Honor an absolute executable login shell directly
        # rather than re-resolving its basename against a ``PATH`` that may be
        # stripped, so the login shell is honored even on a frozen-PATH daemon.
        if os.path.isabs(shell) and os.path.isfile(shell) and os.access(shell, os.X_OK):
            return name
        if _resolve_interactive_shell(name):
            return name
    return "bash"


def installed_interactive_shells() -> list[str]:
    """
    Ordered, deduped shell basenames to offer for a new interactive terminal.

    The user's login shell (:func:`default_interactive_shell`) comes first — so
    the "New shell" affordance can treat entry ``[0]`` as the click default —
    followed by any mainstream alternatives (bash/zsh/fish) that resolve
    (:func:`_resolve_interactive_shell`, which also probes standard shell dirs
    off ``PATH``). On POSIX the result is always non-empty (the default is
    always present, and bash is the ultimate fallback). On Windows it lists the
    native shells that actually resolve (possibly empty — never a phantom
    bash).

    :returns: Basenames such as ``["zsh", "bash", "fish"]`` — the default first.
    """
    if IS_WINDOWS:
        return [
            name
            for name in _WINDOWS_INTERACTIVE_SHELLS
            if _resolve_windows_interactive_shell(name) is not None
        ]

    ordered = [default_interactive_shell()]
    for name in _OFFERED_INTERACTIVE_SHELLS:
        if name not in ordered and _resolve_interactive_shell(name):
            ordered.append(name)
    return ordered


def _windows_os_username() -> str | None:
    """Query the current Windows login name via Win32, independent of env vars."""
    if not IS_WINDOWS or os.name != "nt":
        return None
    try:
        import ctypes

        win_dll: Any = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return None
        advapi32: Any = win_dll("advapi32", use_last_error=True)
        get_user_name: Any = advapi32.GetUserNameW
        get_user_name.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        get_user_name.restype = ctypes.c_int
        size = ctypes.c_ulong(257)
        buf = ctypes.create_unicode_buffer(size.value)
        if get_user_name(buf, ctypes.byref(size)) and buf.value:
            return buf.value
        get_last_error: Any = getattr(ctypes, "get_last_error", None)
        if callable(get_last_error) and get_last_error() == 122 and 257 < size.value <= 65536:
            buf = ctypes.create_unicode_buffer(size.value)
            if get_user_name(buf, ctypes.byref(size)) and buf.value:
                return buf.value
    except (ImportError, OSError, AttributeError):
        return None
    return None


def stable_user_id() -> str:
    """
    A stable, filesystem-safe token identifying the current OS user.

    Used to namespace per-user scratch directories (e.g.
    ``omnigent-<id>`` / ``claude-<id>`` under the temp dir). On POSIX this is
    the numeric uid, matching historical behavior. Windows has no ``getuid``;
    query Win32 ``GetUserNameW`` (so stripped child envs such as
    ``clean_agent_env()`` match the parent runner) before falling back to
    ``getpass.getuser()`` / env vars, then derive a short hex digest.

    The digest is for path namespacing only — not security — so ``getuser``'s
    value never needs to be recoverable or collision-proof against an
    adversary; it just needs to be stable and filesystem-safe. SHA-256 with
    ``usedforsecurity=False`` documents that intent (and avoids flagging SHA-1).

    :returns: A short string with no path separators or shell-special chars.
    """
    if IS_POSIX and hasattr(os, "getuid"):
        return str(os.getuid())
    name = _windows_os_username()
    if not name:
        try:
            name = getpass.getuser()
        except (OSError, KeyError, ModuleNotFoundError):
            name = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
    return hashlib.sha256(name.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def resolve_repo_symlink(path: Path) -> Path:
    """
    Follow a Git symlink that a no-symlink Windows checkout left as a text file.

    On Windows with ``core.symlinks=false`` (the default when Developer Mode is
    off and Git was not run elevated), Git materializes a repository symlink as a
    *regular file* whose entire content is the link target — e.g. the checked-out
    ``omnigent/resources/examples/polly`` is a 23-byte file containing
    ``../../../examples/polly`` rather than a link to that directory. Code that
    expects to open the linked directory then reads this stub instead (the
    symptom: ``expected YAML mapping at top level, got str``).

    Detect that exact shape — a small, single-line regular file whose content,
    resolved relative to the stub's parent, names an existing path — and return
    the real target. Everything else (real directories, real symlinks, genuine
    single-file specs, multi-line or unresolvable content) is returned
    unchanged. No-op off Windows, where the symlink is followed natively.

    :param path: The path as resolved from packaged resources.
    :returns: The dereferenced target on Windows when *path* is a Git-symlink
        stub, otherwise *path* unchanged.
    """
    if not IS_WINDOWS:
        return path
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return path
        body = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return path
    target = body.strip()
    if not target or "\n" in target:
        return path
    candidate = path.parent / target
    if candidate.exists():
        return candidate.resolve()
    return path
