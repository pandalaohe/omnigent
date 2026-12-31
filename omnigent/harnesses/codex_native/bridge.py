"""Bridge state for native Codex TUI sessions."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from omnigent.debug_logging import PRIMARY_SESSION_ID_ENV_VAR
from omnigent.harnesses.codex_egress import CertificateFailure
from omnigent.native import native_bridge_common, policy_allow_cache
from omnigent.process_logging import DATA_DIR_ENV_VAR
from omnigent.util.codex_home_lock import config_writer, replace_config

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.native.native_terminal_generation import NativeTerminalGeneration

_logger = logging.getLogger(__name__)

CODEX_NATIVE_BRIDGE_ID_LABEL_KEY = "omnigent.codex_native.bridge_id"
CODEX_NATIVE_BRIDGE_DIR_ENV_VAR = "HARNESS_CODEX_NATIVE_BRIDGE_DIR"
CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR = "HARNESS_CODEX_NATIVE_REQUEST_SESSION_ID"

# Maximum time for a fresh TUI to emit ``thread/started``. Deliberately
# generous because a host-spawned TUI cold-starts over the runner.
CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS = 180.0
# A configured command (for example ``codex-wrapper``) may do bounded setup
# before it execs Codex. Direct launches retain the watchdog above; this
# allowance is advertised only for an explicit command override.
CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS = 180.0
# Give the runner time to publish bridge state or its startup error at the end
# of the configured-command watchdog before the executor reports a generic miss.
CODEX_NATIVE_STARTUP_PUBLICATION_GRACE_SECONDS = 5.0
# Startup-record code for a live pane that is still starting past its budget.
# Chat turns wait on it rather than fail; the thread start or the launch's end
# replaces it.
CODEX_STARTUP_PENDING_CODE = "agent_startup_pending"

_CODEX_COMPOSER_GLYPH = "›"
_CODEX_DISABLED_COMPOSER_TEXT = frozenset(
    {
        "Input disabled.",
        "Shutting down...",
        "Answer the questions to continue.",
        "Respond to the tool suggestion to continue.",
        "Respond to the MCP server request to continue.",
    }
)

_STATE_FILE = "state.json"
# The server compares turn revisions across transports for the same session.
_CLEARED_TURN_REVISION_FILE = "cleared-turn-revision.json"
# Survives runtime-state resets so a relaunched pane keeps its resource owner.
_RESOURCE_OWNER_FILE = "resource-owner.json"
_STATE_LOCK_FILE = "state.lock"
_CONTEXT_CATALOG_FILE = "context_catalog.json"
_STARTUP_ERROR_FILE = "startup_error.json"
_STARTUP_TIMEOUT_FILE = "startup_timeout.json"
_EGRESS_CERTIFICATE_FILE = "egress_certificate_failure.json"
# Applied model/effort that config.toml failed to record, for every reader of it.
_UNMIRRORED_SETTINGS_FILE = "unmirrored_settings.json"
_UNMIRRORED_SETTINGS_LOCK_FILE = "unmirrored_settings.lock"
_STARTUP_TIMEOUT_MAX_BYTES = 256
# Per-MCP-server startup state mirrored from Codex's
# ``mcpServer/startupStatus/updated`` notifications. Written by the
# forwarder (and by ``wait_for_thread_started`` while it drains startup
# events), read by the executor's first-turn gate and the runner's
# Stop handler.
_MCP_STARTUP_FILE = "mcp_startup.json"
# Usage each Codex child thread inherited at its fork (zeros when fresh), kept
# across forwarder restarts because resumed threads report their totals again.
_CHILD_USAGE_BASELINES_FILE = "child_usage_baselines.json"
_CHILD_USAGE_BASELINES_LOCK_FILE = "child_usage_baselines.lock"
_ACTIVE_CHILD_TURNS_FILE = "active_child_turns.json"
_ACTIVE_CHILD_TURNS_LOCK_FILE = "active_child_turns.lock"

# Startup states mirrored from Codex's ``McpServerStartupState`` enum.
MCP_STARTUP_STARTING = "starting"
MCP_STARTUP_READY = "ready"
MCP_STARTUP_FAILED = "failed"
MCP_STARTUP_CANCELLED = "cancelled"
MCP_STARTUP_STATES = frozenset(
    {MCP_STARTUP_STARTING, MCP_STARTUP_READY, MCP_STARTUP_FAILED, MCP_STARTUP_CANCELLED}
)
# Must match ``_CONFIG_FILE`` in ``claude_native_bridge.py`` because
# ``serve-mcp`` reads this filename for the token.
_MCP_CONFIG_FILE = "bridge.json"
# Config the codex-native PreToolUse/PostToolUse policy hook subprocess
# reads to reach the Omnigent server. Mirrors Claude-native's
# ``permission_hook.json`` (see ``claude_native_bridge``). Kept in a
# separate file from ``state.json`` because it is written once at bridge
# prep time (the Omnigent URL + auth do not change across thread rotations),
# whereas ``state.json`` mutates on every turn/thread change.
_POLICY_HOOK_FILE = "policy_hook.json"
_BRIDGE_ROOT = native_bridge_common.native_bridge_data_dir() / "codex-native"
_ORPHAN_RETENTION_SECONDS = native_bridge_common.ORPHAN_RETENTION_SECONDS
_ORPHAN_CACHE_TRIM_SECONDS = 7 * 24 * 60 * 60
#: Regenerable ``codex-home`` entries safe to drop from a resumable bridge.
_ORPHAN_CACHE_TRIM_NAMES = frozenset(
    {"cache", "models_cache.json", "plugins", "shell_snapshots", "skills", "tmp"}
)


def _codex_composer_interactive(pane: str) -> bool:
    """Return whether Codex's message composer is accepting input.

    Codex renders its live composer as the last pane row whose trimmed text
    starts with ``›``. The same glyph is dimmed while input is disabled, so
    reject the disabled placeholder text that accompanies those states.

    :param pane: ANSI-stripped tmux pane text.
    :returns: ``True`` when the Codex message composer is mounted and enabled.
    """
    for line in reversed(pane.splitlines()):
        row = line.lstrip()
        if not row.startswith(_CODEX_COMPOSER_GLYPH):
            continue
        composer_text = row[len(_CODEX_COMPOSER_GLYPH) :].strip()
        return composer_text not in _CODEX_DISABLED_COMPOSER_TEXT
    return False


def codex_terminal_interactive(bridge_dir: Path, pane: str) -> bool:
    """Return whether Codex has a live thread and accepts terminal input.

    A fresh TUI renders before its app-server thread exists, while a resume
    preloads bridge state before launching the TUI. Requiring both bridge state
    and the enabled composer gives the same semantic endpoint for both paths
    without waiting for MCP servers to finish starting.

    :param bridge_dir: Per-session Codex bridge directory.
    :param pane: ANSI-stripped tmux pane text.
    :returns: ``True`` when a message typed now can enter the Codex thread.
    """
    return read_bridge_state(bridge_dir) is not None and _codex_composer_interactive(pane)


def bridge_root() -> Path:
    """
    Return the configured Codex-native bridge root.

    Tests may monkeypatch :data:`_BRIDGE_ROOT` to isolate bridge files.

    :returns: Absolute root for Codex-native bridge directories, e.g.
        ``Path("~/.omnigent/codex-native")``.
    """
    return _BRIDGE_ROOT


@dataclass(frozen=True)
class CodexStartupFailure:
    """
    Why a native Codex app-server has not started its thread.

    :param message: Human-readable cause, e.g. ``"Codex is waiting for a
        sign-in in this session's terminal."``.
    :param code: Semantic failure code for the turn error, e.g.
        ``"databricks_sign_in_pending"``; ``None`` for records written
        without one.
    :param title: Short headline for the error card, or ``None``.
    :param remediation: Concrete next step, e.g. the sign-in link and
        code, or ``None``.
    """

    message: str
    code: str | None = None
    title: str | None = None
    remediation: str | None = None


#: What a turn reports when its session's app-server is gone, and the record
#: :func:`record_app_server_stopped` leaves so the next terminal ensure replaces the pane.
CODEX_APP_SERVER_STOPPED = CodexStartupFailure(
    message="Codex's app-server for this session stopped, so this message was not delivered.",
    code="codex_app_server_stopped",
    title="Codex stopped unexpectedly",
    remediation="Send your message again. If it keeps failing, start a new session.",
)


@dataclass(frozen=True)
class CodexNativeBridgeState:
    """
    Runtime state shared by the native Codex wrapper and harness.

    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param socket_path: Unix socket path for the Codex app-server,
        e.g. ``"/home/user/.omnigent/codex-native/x/app-server.sock"``.
    :param thread_id: Codex app-server thread id, e.g.
        ``"0196..."``.
    :param codex_home: Private per-session ``CODEX_HOME`` path, e.g.
        ``"/home/user/.omnigent/codex-native/x/codex-home"``.
    :param cwd: Native Codex thread working directory, e.g.
        ``"/home/user/project"``.
    :param active_turn_id: Current Codex turn id, if one is running,
        e.g. ``"turn_abc123"``.
    :param pending_shell_command_id: Submission awaiting authoritative turn reconciliation.
    :param pending_shell_parent_turn_id: Turn that was active before that submission.
    :param active_shell_turn_id: Standalone shell turn that cannot process prompts.
    :param active_turn_revision: Incremented whenever the active turn is set or
        cleared, so a late acknowledgement can tell that turns changed meanwhile.
    """

    session_id: str
    socket_path: str
    thread_id: str
    codex_home: str
    active_turn_id: str | None = None
    cwd: str | None = None
    usage_admission_id: str | None = None
    usage_turn_id: str | None = None
    permission_profile: str | None = None
    helper_stop_pending: bool = False
    input_id: str | None = None
    input_turn_id: str | None = None
    pending_shell_command_id: str | None = None
    pending_shell_parent_turn_id: str | None = None
    active_shell_turn_id: str | None = None
    active_turn_revision: int = 0
    last_terminal_turn_id: str | None = None
    last_terminal_outcome: str | None = None
    pending_server_request_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CodexNativeBridgeStateRead:
    """One state-file observation, with content-free evidence when unavailable."""

    state: CodexNativeBridgeState | None
    status: Literal[
        "ready",
        "missing",
        "not_file",
        "unreadable",
        "invalid_encoding",
        "invalid_json",
        "invalid_state",
    ]
    os_errno: int | None = None


def bridge_dir_for_bridge_id(bridge_id: str) -> Path:
    """
    Return the bridge directory for a native Codex bridge id.

    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
    :returns: Absolute bridge directory under
        ``~/.omnigent/codex-native``.
    """
    digest = hashlib.sha256(bridge_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def build_codex_native_spawn_env(
    conversation_id: str,
    *,
    bridge_id: str | None = None,
) -> dict[str, str]:
    """
    Build spawn env for the ``codex-native`` harness process.

    :param conversation_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param bridge_id: Opaque bridge id from
        :data:`CODEX_NATIVE_BRIDGE_ID_LABEL_KEY`, e.g.
        ``"bridge_abc123"``. ``None`` uses *conversation_id*.
    :returns: Environment variables needed by the Codex-native
        harness executor.
    """
    resolved_bridge_id = bridge_id or conversation_id
    return {
        CODEX_NATIVE_BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_bridge_id(resolved_bridge_id)),
        CODEX_NATIVE_REQUEST_SESSION_ID_ENV_VAR: conversation_id,
        PRIMARY_SESSION_ID_ENV_VAR: conversation_id,
    }


def prepare_bridge_dir(bridge_id: str) -> Path:
    """
    Create the bridge directory for *bridge_id*.

    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
    :returns: Prepared absolute bridge directory.
    """
    bridge_dir = bridge_dir_for_bridge_id(bridge_id)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bridge_dir, 0o700)
        # Owner-pid marker for the periodic dead-owner prune; refreshed every
        # turn so it always names the current runner. See native_bridge_common.
        native_bridge_common.write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs(*, expire_history: bool = True) -> int:
    """
    Remove inactive codex-native bridge dirs whose owner is dead or absent.

    A runner restart is a normal Codex resume boundary. After 7 days of
    inactivity, regenerable caches are trimmed in place; the rollout and
    bridge remain resumable until 70 days of inactivity. Unmarked bridges
    follow the same retention only when they contain bridge artifacts.
    Explicit session deletion remains immediate. Global maintenance calls
    this via ``native_bridge_common.reap_orphaned_native_bridge_dirs`` at startup.

    :returns: The number of orphaned bridge dirs pruned.
    """
    return native_bridge_common.prune_orphaned_dirs(
        bridge_root(),
        should_prune=lambda bridge_dir: _codex_orphan_retention_expired(
            bridge_dir, expire_history=expire_history
        ),
    )


def prune_orphaned_bridge_runtime_files() -> int:
    return prune_orphaned_bridge_dirs(expire_history=False)


def _codex_newest_activity_time(bridge_dir: Path) -> float | None:
    """Return the newest marker, top-level or rollout mtime; unknown means keep."""
    owner_marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    try:
        newest = owner_marker.stat().st_mtime
    except FileNotFoundError:
        try:
            if not (
                (bridge_dir / _MCP_CONFIG_FILE).exists()
                or codex_home_for_bridge_dir(bridge_dir).exists()
                or (bridge_dir / "launch.json").is_file()
            ):
                return None
            newest = max(
                bridge_dir.stat().st_mtime,
                *(child.lstat().st_mtime for child in bridge_dir.iterdir()),
            )
        except OSError:
            return None
    except OSError:
        return None

    sessions_dir = bridge_dir / "codex-home" / "sessions"
    if sessions_dir.is_symlink():
        return None
    try:
        sessions_mode = sessions_dir.stat().st_mode
    except FileNotFoundError:
        return newest
    except OSError:
        return None
    if not stat.S_ISDIR(sessions_mode):
        return None

    scan_failed = False

    def _record_scan_failure(_error: OSError) -> None:
        nonlocal scan_failed
        scan_failed = True

    try:
        for directory, _subdirs, filenames in os.walk(
            sessions_dir,
            onerror=_record_scan_failure,
        ):
            for filename in filenames:
                if not filename.startswith("rollout-") or not filename.endswith(".jsonl"):
                    continue
                rollout = Path(directory) / filename
                try:
                    rollout_mtime = rollout.stat().st_mtime
                except FileNotFoundError:
                    continue
                except OSError:
                    return None
                if rollout_mtime > newest:
                    newest = rollout_mtime
    except OSError:
        return None
    return None if scan_failed else newest


def _trim_codex_orphan_caches(bridge_dir: Path) -> None:
    """Remove regenerable ``codex-home`` caches from an inactive bridge dir."""
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    if codex_home.is_symlink() or not codex_home.is_dir():
        return
    try:
        home_stat = codex_home.stat()
        entries = list(codex_home.iterdir())
    except OSError:
        return
    _trim_codex_orphan_plugin_bundle(codex_home)
    for entry in entries:
        if entry.name not in _ORPHAN_CACHE_TRIM_NAMES and not entry.name.startswith("logs_"):
            continue
        if entry.is_symlink():
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
        except OSError:
            continue
    try:
        # Removing caches updates this directory, which unmarked homes use as
        # activity evidence. Maintenance must not extend their retention.
        current = codex_home.lstat()
        if (current.st_dev, current.st_ino) == (home_stat.st_dev, home_stat.st_ino):
            restored = (home_stat.st_atime_ns, home_stat.st_mtime_ns)
            try:
                os.utime(codex_home, ns=restored, follow_symlinks=False)
            except NotImplementedError:
                # Windows has no utime follow_symlinks; the inode check above
                # proved the path is this directory rather than a symlink.
                os.utime(codex_home, ns=restored)
    except OSError:
        _logger.warning("Could not preserve Codex orphan cache activity time")


def _plugin_bundle_expired(paths: list[Path]) -> bool:
    """Require every bundle entry, including nested directories, to be old."""
    cutoff = time.time() - _ORPHAN_CACHE_TRIM_SECONDS

    def scan_error(error: OSError) -> None:
        raise error

    try:
        for path in paths:
            root_stat = path.lstat()
            if root_stat.st_mtime > cutoff:
                return False
            if path.is_dir():
                for directory, dirs, files in os.walk(path, onerror=scan_error, followlinks=False):
                    for name in dirs + files:
                        info = (Path(directory) / name).lstat()
                        # lsof +D does not inspect nested filesystems by default.
                        if info.st_dev != root_stat.st_dev or info.st_mtime > cutoff:
                            return False
    except OSError:
        return False
    return True


def _plugin_bundle_warnings_relevant(warnings: str, paths: list[Path]) -> bool:
    """Only ignore Darwin mount warnings proven to name other devices."""
    if not warnings:
        return False
    if sys.platform != "darwin":
        return True
    devices: set[int] = set()
    try:
        devices = {path.stat().st_dev & 0xFFFFFFFF for path in paths}
    except OSError:
        return True
    # Darwin lsof prints its mount-table fallback st_dev with C's unsigned %x.
    pattern = (
        r"lsof: WARNING: can't stat\(\) \S+ file system /[^\n]+\n"
        r"      Output information may be incomplete\.\n"
        r'      assuming "dev=([0-9a-fA-F]{1,8})" from mount table\n'
    )
    consumed = 0
    for warning in re.finditer(pattern, warnings):
        if warning.start() != consumed or int(warning[1], 16) in devices:
            return True
        consumed = warning.end()
    return consumed != len(warnings)


def _plugin_bundle_in_use(paths: list[Path], lock_fd: int) -> bool:
    """Keep on any open descriptor or incomplete lsof inspection."""
    command = ["lsof", "-Fpf"]
    for path in paths:
        if path.is_dir():
            command.extend(["+D", str(path)])
    command.extend(["--", *(str(path) for path in paths if not path.is_dir())])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return True
    if result.returncode not in {0, 1} or _plugin_bundle_warnings_relevant(result.stderr, paths):
        return True
    # Unmatched bundle members make lsof return 1 even with our lock listed.
    pid = ""
    saw_own_lock = False
    for field in result.stdout.splitlines():
        if field.startswith("p") and field[1:].isdigit():
            pid = field[1:]
        elif field.startswith("f"):
            if pid != str(os.getpid()) or field[1:] != str(lock_fd):
                return True
            saw_own_lock = True
        else:
            return True
    return not saw_own_lock


def _trim_codex_orphan_plugin_bundle(codex_home: Path) -> None:
    """Trim only the curated plugin mirror, under Codex's startup-sync lock."""
    try:
        import fcntl
    except ImportError:
        return
    tmp = codex_home / ".tmp"
    if tmp.is_symlink() or not tmp.is_dir():
        return
    paths: list[Path] = []
    try:
        for name in ("plugins", "plugins.sha", "plugins.sync.lock"):
            path = tmp / name
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not (stat.S_ISDIR(mode) if name == "plugins" else stat.S_ISREG(mode)):
                return
            paths.append(path)
        lock_path = tmp / "plugins.sync.lock"
        if lock_path not in paths or not _plugin_bundle_expired(paths):
            return
        # Rust File.lock() uses flock on Unix, not POSIX record locks (lockf).
        fd = os.open(lock_path, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = os.fstat(fd)
            current = lock_path.lstat()
            if (locked.st_dev, locked.st_ino) != (current.st_dev, current.st_ino):
                return
            if _plugin_bundle_in_use(paths, fd) or not _plugin_bundle_expired(paths):
                return
            plugins = tmp / "plugins"
            staging: Path | None = None
            if plugins in paths:
                cache_tmp = codex_home / "tmp"
                if cache_tmp.is_symlink():
                    return
                cache_tmp.mkdir(exist_ok=True)
                staging = Path(tempfile.mkdtemp(prefix="plugins-trim-", dir=cache_tmp))
                retired = staging / "plugins"
                # Never leave a partially removed mirror at Codex's reusable path.
                # Interrupted staging is reclaimed by the existing top-level tmp trim.
                plugins.rename(retired)
                paths[paths.index(plugins)] = retired
            for path in paths:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            if staging is not None:
                staging.rmdir()
        finally:
            os.close(fd)
    except OSError:
        return


def _codex_orphan_retention_expired(bridge_dir: Path, *, expire_history: bool = True) -> bool:
    """Return whether a dead-owner Codex bridge is past whole-dir retention.

    Retiring a bridge is two-stage: caches are trimmed in place once it has
    been inactive for :data:`_ORPHAN_CACHE_TRIM_SECONDS`, and the directory is
    reclaimed whole at :data:`_ORPHAN_RETENTION_SECONDS`. A bridge whose
    activity time cannot be established is always kept.
    """
    newest = _codex_newest_activity_time(bridge_dir)
    if newest is None:
        return False
    now = time.time()
    if expire_history and newest <= now - _ORPHAN_RETENTION_SECONDS:
        return True
    if newest <= now - _ORPHAN_CACHE_TRIM_SECONDS:
        _trim_codex_orphan_caches(bridge_dir)
    return False


#: An archived session keeps its bridge this long, so unarchive-and-resume
#: still finds its ``codex-home``.
ARCHIVED_SESSION_RETENTION_SECONDS = 14 * 24 * 60 * 60
#: Bridge dirs are named by a 32-hex digest (:func:`bridge_dir_for_bridge_id`).
_BRIDGE_DIR_NAME = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class SessionRetentionState:
    """
    The server's answer about the session that owns a bridge dir.

    :param status: ``"archived"``, ``"active"`` (not archived),
        ``"not_found"``, or ``"unknown"`` (no authoritative answer).
    :param archived_at: Archive time in epoch seconds, e.g. ``1795000000``.
    :param stop: Whether the server cannot answer at all, so the sweep asks
        nothing more this pass.
    :param child: Whether the server reports a parent session; an unknown
        role counts as a main session.
    :param parent: The parent session id the server reported, if any.
    """

    status: Literal["archived", "active", "not_found", "unknown"]
    archived_at: int | None = None
    stop: bool = False
    child: bool = False
    parent: str | None = None


def _archived_child_expired(answer: SessionRetentionState | None, now: float) -> bool:
    """Only a child session archived at least 14 days ago may leave."""
    return (
        answer is not None
        and answer.status == "archived"
        and answer.child
        and answer.archived_at is not None
        and now - answer.archived_at >= ARCHIVED_SESSION_RETENTION_SECONDS
    )


def _read_owner_pid(bridge_dir: Path) -> int | None:
    """Return the marker's pid; a missing or unreadable marker names none."""
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    try:
        return int(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _read_owner_session(bridge_dir: Path) -> str | None:
    """Return the session in the dir's own regular ``state.json``; anything else is none."""
    try:
        # Non-blocking, so a FIFO is rejected by the type check instead of hanging.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(bridge_dir / _STATE_FILE, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    session_id = raw.get("session_id") if isinstance(raw, dict) else None
    return session_id if isinstance(session_id, str) and session_id else None


def _newest_mtime(bridge_dir: Path) -> float | None:
    """Return the newest mtime of the dir and anything in it; unknown when a scan fails."""
    failed = False

    def _scan_failed(_error: OSError) -> None:
        nonlocal failed
        failed = True

    try:
        newest = bridge_dir.lstat().st_mtime
        for directory, subdirs, filenames in os.walk(
            bridge_dir, onerror=_scan_failed, followlinks=False
        ):
            for name in (*subdirs, *filenames):
                newest = max(newest, os.lstat(Path(directory) / name).st_mtime)
    except OSError:
        return None
    return None if failed else newest


def _bridge_dir_bytes(bridge_dir: Path) -> int:
    """Sum the apparent size of every file under *bridge_dir*, never following links."""
    total = 0
    for directory, _subdirs, filenames in os.walk(bridge_dir, followlinks=False):
        for filename in filenames:
            with contextlib.suppress(OSError):
                total += os.lstat(Path(directory) / filename).st_size
    return total


def _trusted_root_identity(root: Path) -> tuple[int, int] | None:
    """Return the root's identity when it is a real dir at ``<data dir>/codex-native``."""
    expected = Path(native_bridge_common.native_bridge_data_dir()).resolve() / root.name
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or root.resolve() != expected:
            return None
    except OSError:
        return None
    return info.st_dev, info.st_ino


def prune_bridge_dirs_by_session_state(
    candidate: Callable[[str], SessionRetentionState | None],
    confirm: Callable[[str], SessionRetentionState],
    *,
    now: float | None = None,
    remove: bool = True,
    should_stop: Callable[[], bool] = lambda: False,
    max_reads: int | None = None,
) -> dict[str, int]:
    """
    Remove dead-owner bridge dirs of child sessions archived at least 14 days.

    *candidate* proposes; a fresh *confirm* read authorizes, and a second one
    inside the cleanup lock right before the delete must again report an
    archived child at least :data:`ARCHIVED_SESSION_RETENTION_SECONDS` old
    with the same parent. No read starts once *should_stop* says so or
    *max_reads* reads were made. A dir also needs a
    32-hex name, its own regular ``state.json`` naming the session, no live
    ``owner.pid``, and nothing in it modified for 14 days. Main sessions,
    unknown roles and sessions the server does not show are kept. The whole
    pass is refused unless the root is a real dir at ``<data dir>/codex-native``,
    and stops if its identity changes. Removal re-checks the owner under the
    bridge's cleanup lock and logs the session id and bytes.

    :param candidate: The server's listed answer for a session, or ``None``.
    :param confirm: Reads the session's current state from the server.
    :param now: Epoch seconds for the age checks; ``None`` uses the clock.
    :param remove: ``False`` only reports, taking no lock and writing nothing.
    :param should_stop: Returns ``True`` to stop before the next read or delete.
    :param max_reads: *confirm* calls allowed in the pass; ``None`` is no cap.
    :returns: Counts, e.g. ``{"removable": 2, "removable_bytes": 4096,
        "removed": 2, "kept_main": 5, "stopped": 0}``.
    """
    from omnigent.inner.terminal import _process_alive

    now = time.time() if now is None else now
    counts = {"removable": 0, "removable_bytes": 0, "removed": 0, "stopped": 0}

    def keep(reason: str) -> None:
        counts[f"kept_{reason}"] = counts.get(f"kept_{reason}", 0) + 1

    reads = 0

    def may_read() -> bool:
        if should_stop() or (max_reads is not None and reads >= max_reads):
            counts["interrupted"] = 1
            return False
        return True

    def ask(session_id: str) -> SessionRetentionState:
        nonlocal reads
        reads += 1
        try:
            return confirm(session_id)
        except Exception:
            _logger.exception("Codex session retention re-check failed for %s", session_id)
            return SessionRetentionState("unknown", stop=True)

    root = bridge_root()
    root_identity = _trusted_root_identity(root)
    if root_identity is None:
        if os.path.lexists(root):
            _logger.warning("Refusing codex-native retention: %s is not a trusted root", root)
            counts["refused"] = 1
        return counts
    for entry in sorted(root.iterdir()):
        if should_stop():
            counts["interrupted"] = 1
            break
        if not _BRIDGE_DIR_NAME.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        pid = _read_owner_pid(entry)
        if pid is not None and _process_alive(pid):
            keep("owner")
            continue
        session_id = _read_owner_session(entry)
        if session_id is None:
            keep("no_session")
            continue
        listed = candidate(session_id)
        if not _archived_child_expired(listed, now):
            if listed is None:
                keep("unlisted")
            elif listed.status == "archived" and not listed.child:
                keep("main")
            else:
                keep("recent_archive" if listed.status == "archived" else listed.status)
            continue
        newest = _newest_mtime(entry)
        if newest is None or now - newest < ARCHIVED_SESSION_RETENTION_SECONDS:
            keep("recent_activity")
            continue
        if not may_read():
            break
        fresh = ask(session_id)
        if not _archived_child_expired(fresh, now):
            keep("unconfirmed")
            if fresh.stop:
                counts["stopped"] = 1
                break
            continue
        if not remove:
            size = _bridge_dir_bytes(entry)
            counts["removable"] += 1
            counts["removable_bytes"] += size
            _logger.info(
                "Would remove codex-native bridge dir %s for session %s: %d bytes",
                entry.name,
                session_id,
                size,
            )
            continue
        if should_stop():
            counts["interrupted"] = 1
            break
        if _trusted_root_identity(root) != root_identity:
            _logger.warning("Stopping codex-native retention: %s changed identity", root)
            counts["refused"] = 1
            break
        with native_bridge_common.try_bridge_dir_cleanup_lock(entry) as acquired:
            if not acquired:
                keep("busy")
                continue
            # A resume between the checks and the lock rewrites the marker.
            if (
                _read_owner_pid(entry) != pid
                or (pid is not None and _process_alive(pid))
                or _read_owner_session(entry) != session_id
            ):
                keep("owner")
                continue
            size = _bridge_dir_bytes(entry)
            if not may_read():
                break
            # The archive state can change without this lock; read it once more.
            final = ask(session_id)
            if not _archived_child_expired(final, now) or final.parent != fresh.parent:
                keep("unconfirmed")
                if final.stop:
                    counts["stopped"] = 1
                    break
                continue
            if should_stop():
                counts["interrupted"] = 1
                break
            counts["removable"] += 1
            counts["removable_bytes"] += size
            shutil.rmtree(entry, ignore_errors=True)
            if entry.exists():
                keep("remove_failed")
                continue
            counts["removed"] += 1
            _logger.info(
                "Removed codex-native bridge dir %s for session %s: %d bytes",
                entry.name,
                session_id,
                size,
            )
    return counts


def write_mcp_bridge_config(bridge_dir: Path) -> None:
    """
    Write a minimal ``bridge.json`` so ``serve-mcp`` can boot.

    The config contains only an authentication token (no ``workspace``
    key), so the MCP server serves **relay tools only** (from
    ``tool_relay.json``) — no ``sys_os_*`` tools. This is correct for
    codex-native: Codex owns its own filesystem tools.

    Idempotent: skips if a config already exists (avoids overwriting
    a token that the relay HTTP server was started with).

    :param bridge_dir: Codex bridge directory, e.g.
        ``Path("~/.omnigent/codex-native/<hash>")``.
    """
    config_path = bridge_dir / _MCP_CONFIG_FILE
    if config_path.exists():
        return
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"token": secrets.token_urlsafe(32)}
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_MCP_CONFIG_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# Omnigent's tools can wait a day for a person, such as a workflow question;
# Codex otherwise ends an MCP tool call after 60 seconds. A little over the
# runner's wait, so the runner's own "no answer" reaches the agent first.
OMNIGENT_MCP_TOOL_TIMEOUT_S = 86400 + 600


def codex_mcp_config_overrides(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> list[str]:
    """
    Return ``-c`` config overrides that register the Omnigent MCP server.

    The overrides configure codex to launch ``serve-mcp`` from
    :mod:`omnigent.harnesses.claude_native.bridge` as a stdio MCP server.
    ``serve-mcp`` reads ``tool_relay.json`` from *bridge_dir*
    dynamically on every ``tools/list`` call, so relay tools appear
    as soon as the runner writes the file.

    :param bridge_dir: Codex bridge directory containing
        ``bridge.json`` and (eventually) ``tool_relay.json``.
    :param python_executable: Python executable to run, e.g.
        ``"/path/to/python"``. ``None`` uses :data:`sys.executable`.
    :returns: Codex ``-c`` config override strings, e.g.
        ``['mcp_servers.omnigent.command="python"', ...]``.
    """
    python = python_executable or sys.executable
    # -I: codex launches this MCP server in the workspace, so cwd must stay off
    # sys.path or a workspace that is an omnigent checkout shadows the installed
    # package. Matches every other bridge's serve-mcp invocation.
    args_toml = json.dumps(
        [
            "-I",
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ]
    )
    return [
        f'mcp_servers.omnigent.command="{python}"',
        f"mcp_servers.omnigent.args={args_toml}",
        f"mcp_servers.omnigent.tool_timeout_sec={OMNIGENT_MCP_TOOL_TIMEOUT_S}",
        f"mcp_servers.omnigent.env.{DATA_DIR_ENV_VAR}={json.dumps(str(native_bridge_common.native_bridge_data_dir()))}",
    ]


def write_policy_hook_config(
    bridge_dir: Path,
    *,
    ap_server_url: str,
    ap_auth_headers: dict[str, str],
) -> None:
    """
    Write the Omnigent coordinates the codex-native policy hook needs.

    The ``PreToolUse`` / ``PostToolUse`` command hook runs as a short
    subprocess that must POST to ``/v1/sessions/{id}/policies/evaluate``
    on the Omnigent server. It cannot inherit the long-lived forwarder's
    in-memory client, so the Omnigent base URL and auth headers are persisted
    here and read by :func:`read_policy_hook_config` at hook time.

    :param bridge_dir: Native Codex bridge directory, e.g.
        ``Path("~/.omnigent/codex-native/<hash>")``.
    :param ap_server_url: Omnigent server base URL the hook POSTs to, e.g.
        ``"http://127.0.0.1:8787"``.
    :param ap_auth_headers: Outbound auth headers for Omnigent requests, e.g.
        ``{"Authorization": "Bearer <token>"}``. Empty dict for
        local-server mode with no auth provider.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = bridge_dir / _POLICY_HOOK_FILE
    payload = {"ap_server_url": ap_server_url, "ap_auth_headers": ap_auth_headers}
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_POLICY_HOOK_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def update_policy_hook_auth_headers(
    bridge_dir: Path,
    headers: dict[str, str],
) -> bool:
    """Atomically replace ``ap_auth_headers`` in ``policy_hook.json``.

    Returns ``True`` when the file existed and was updated.
    """
    path = bridge_dir / _POLICY_HOOK_FILE
    if not path.is_file():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    payload["ap_auth_headers"] = dict(headers)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_POLICY_HOOK_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return True


def read_policy_hook_config(bridge_dir: Path) -> dict[str, object] | None:
    """
    Read the Omnigent coordinates for the codex-native policy hook.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Parsed config, e.g.
        ``{"ap_server_url": "http://127.0.0.1:8787",
        "ap_auth_headers": {"Authorization": "Bearer <token>"}}``, or
        ``None`` when no config has been written (no Omnigent server
        configured for this session).
    """
    path = bridge_dir / _POLICY_HOOK_FILE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def socket_path_for_bridge_dir(bridge_dir: Path) -> Path:
    """
    Return the Codex app-server socket path for *bridge_dir*.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Absolute Unix socket path for the app-server.
    """
    return bridge_dir / "app-server.sock"


def codex_home_for_bridge_dir(bridge_dir: Path) -> Path:
    """
    Return the private ``CODEX_HOME`` path for *bridge_dir*.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Absolute per-session ``CODEX_HOME`` directory.
    """
    return bridge_dir / "codex-home"


def write_codex_context_catalog(bridge_dir: Path, catalog: dict[str, object]) -> None:
    """Persist only context-management fields from a Codex model catalog."""
    models = catalog.get("models")
    reduced: list[dict[str, object]] = []
    if isinstance(models, list):
        for entry in models:
            if not isinstance(entry, dict):
                continue
            slug = entry.get("slug")
            if not isinstance(slug, str) or not slug:
                continue
            reduced.append(
                {
                    key: entry.get(key)
                    for key in (
                        "slug",
                        "context_window",
                        "max_context_window",
                        "auto_compact_token_limit",
                        "effective_context_window_percent",
                    )
                }
            )
    if not reduced:
        return
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = bridge_dir / _CONTEXT_CATALOG_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_CONTEXT_CATALOG_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"models": reduced}, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def resolve_codex_auto_compact_token_limit(
    bridge_dir: Path,
    *,
    model: str,
    effective_context_window: int,
) -> int | None:
    """Resolve a total-scope compact point for the current host/model."""
    if effective_context_window <= 0:
        return None
    try:
        catalog = json.loads((bridge_dir / _CONTEXT_CATALOG_FILE).read_text(encoding="utf-8"))
        config = tomllib.loads(
            (codex_home_for_bridge_dir(bridge_dir) / "config.toml").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        return None
    if config.get("model_auto_compact_token_limit_scope", "total") != "total":
        return None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list):
        return None
    entry = next(
        (item for item in models if isinstance(item, dict) and item.get("slug") == model),
        None,
    )
    if entry is None:
        return None
    return codex_auto_compact_token_limit(
        config, entry, effective_context_window=effective_context_window
    )


def codex_auto_compact_token_limit(
    config: Mapping[str, object],
    entry: Mapping[str, object],
    *,
    effective_context_window: int,
) -> int | None:
    """Mirror Codex's total-context threshold, excluding dynamic compaction modes."""
    if (
        effective_context_window <= 0
        or config.get("model_auto_compact_token_limit_scope", "total") != "total"
    ):
        return None
    features = config.get("features")
    if isinstance(features, dict) and any(
        features.get(key) is True
        or (
            isinstance(features.get(key), dict) and features[key].get("enabled", True) is not False
        )
        for key in ("async_compaction", "token_budget")
    ):
        # These modes depend on runtime provider capabilities or a prefix budget.
        return None
    percent = entry.get("effective_context_window_percent")
    if isinstance(percent, bool) or not isinstance(percent, int) or percent <= 0 or percent > 100:
        return None
    configured_window = config.get("model_context_window")
    catalog_window = entry.get("context_window")
    max_window = entry.get("max_context_window")
    raw_window = (
        configured_window
        if isinstance(configured_window, int) and not isinstance(configured_window, bool)
        else catalog_window
    )
    if isinstance(raw_window, bool) or not isinstance(raw_window, int) or raw_window <= 0:
        return None
    if isinstance(max_window, int) and not isinstance(max_window, bool) and max_window > 0:
        raw_window = min(raw_window, max_window)
    # Runtime usage is authoritative. If a provider/model override produced a
    # different effective window, invert the catalog percentage conservatively.
    if raw_window * percent // 100 != effective_context_window:
        raw_window = effective_context_window * 100 // percent
    configured_limit = config.get("model_auto_compact_token_limit")
    catalog_limit = entry.get("auto_compact_token_limit")
    requested = (
        configured_limit
        if isinstance(configured_limit, int) and not isinstance(configured_limit, bool)
        else catalog_limit
    )
    limit = raw_window * 9 // 10
    if isinstance(requested, int) and not isinstance(requested, bool) and requested > 0:
        limit = min(requested, limit)
    post_turn_percent = config.get("model_post_turn_compact_threshold_percent")
    if type(post_turn_percent) is int and 0 < post_turn_percent <= 100:
        limit = min(limit, (effective_context_window * post_turn_percent + 99) // 100)
    return limit


def bridge_dir_for_codex_home(codex_home: Path) -> Path:
    """Invert :func:`codex_home_for_bridge_dir` for a private session home."""
    return codex_home.parent


def write_unmirrored_codex_settings(
    bridge_dir: Path,
    settings: Mapping[str, str],
    *,
    revision: tuple[int, int] | None = None,
) -> None:
    """Record applied settings that ``config.toml`` lacks, against a config revision.

    An empty mapping clears the record. Readers trust it only until another writer,
    such as an in-terminal ``/model``, replaces the config.

    :param revision: The revision the caller's own writes left, or ``None`` for the
        current one.
    """
    path = bridge_dir / _UNMIRRORED_SETTINGS_FILE
    if revision is None:
        revision = codex_config_revision(bridge_dir)
    # Without a readable config there is no revision a later rewrite could change.
    if not settings or revision is None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return
    payload = {"settings": dict(settings), "config_revision": list(revision)}
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{_UNMIRRORED_SETTINGS_FILE}.", dir=str(bridge_dir)
        )
        try:
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except OSError:
                os.close(fd)
                raise
            with handle:
                json.dump(payload, handle, sort_keys=True)
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError:
        _logger.warning(
            "Could not record unmirrored Codex settings in %s", bridge_dir, exc_info=True
        )


def read_unmirrored_codex_settings(bridge_dir: Path) -> dict[str, str]:
    """Return applied settings ``config.toml`` still lacks, or ``{}`` once it was replaced."""
    try:
        payload = json.loads((bridge_dir / _UNMIRRORED_SETTINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    revision = codex_config_revision(bridge_dir)
    settings = payload.get("settings")
    if (
        revision is None
        or payload.get("config_revision") != list(revision)
        or not isinstance(settings, dict)
    ):
        return {}
    return {
        key: value
        for key, value in settings.items()
        if key in ("model", "effort", "service_tier") and isinstance(value, str) and value
    }


def codex_config_revision(bridge_dir: Path) -> tuple[int, int] | None:
    """Return the session ``config.toml``'s inode and mtime, or ``None`` when unreadable.

    Config writers replace the file atomically, so any rewrite changes the revision
    even when it keeps every value.
    """
    try:
        config_stat = (codex_home_for_bridge_dir(bridge_dir) / "config.toml").stat()
    except OSError:
        return None
    return config_stat.st_ino, config_stat.st_mtime_ns


def read_codex_config_model(bridge_dir: Path) -> str | None:
    """
    Read the active model from this session's Codex ``config.toml``.

    The top-level ``model`` key is exactly what an in-TUI ``/model`` writes
    (codex's ``config/batchWrite``), so it is the source of truth for which
    model the user has selected. Reading it from the hook at evaluation time
    is race-free: unlike the forwarder's async ``external_model_change``
    mirror to ``model_override``, the value is read synchronously the instant
    the cost gate needs it, so a ``/model`` switch takes effect on the very
    next tool call.

    Best-effort + fail-safe: a missing / unreadable / unparsable file (or a
    config with no top-level ``model``) returns ``None``, so the caller falls
    back to the server-resolved model rather than crashing.

    Per-session isolation: ``config.toml`` is **copied** (not symlinked)
    into each session's private ``CODEX_HOME`` by
    ``_populate_codex_home_config`` (see ``_CODEX_HOME_COPY_FILES`` in
    ``omnigent.inner.codex_executor``), then seeded with the session's
    launch model by ``_pin_codex_config_model`` in
    ``omnigent.harnesses.codex_native.app_server``. An in-TUI ``/model`` writes
    only to that session's copy, so concurrent sessions do not interfere.

    :param bridge_dir: The session's native-Codex bridge directory.
    :returns: The top-level ``model`` from ``config.toml`` (e.g.
        ``"gpt-5.4"``), or ``None`` when undeterminable.
    """
    return read_codex_home_config_model(codex_home_for_bridge_dir(bridge_dir))


def read_codex_home_config_model(codex_home: Path) -> str | None:
    """
    Read the active model straight from a session's ``CODEX_HOME``.

    Same value and fail-safe behaviour as :func:`read_codex_config_model`,
    for callers that hold the ``CODEX_HOME`` path (e.g. a live bridge
    state) rather than the bridge directory.

    :param codex_home: The session's private ``CODEX_HOME`` directory.
    :returns: The top-level ``model`` from ``config.toml`` (e.g.
        ``"gpt-5.4"``), or ``None`` when undeterminable.
    """
    try:
        data = tomllib.loads((codex_home / "config.toml").read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    model = data.get("model")
    return model if isinstance(model, str) and model else None


def read_codex_config_effort(bridge_dir: Path) -> str | None:
    """
    Read the active reasoning effort from this session's Codex ``config.toml``.

    The top-level ``model_reasoning_effort`` key is what an in-TUI ``/model``
    writes alongside ``model``, so it is the source of truth for the effort the
    terminal is running at. Same fail-safe contract as
    :func:`read_codex_config_model`: a missing / unreadable / unparsable file
    (or a config with no effort key) returns ``None``.

    :param bridge_dir: The session's native-Codex bridge directory.
    :returns: The top-level ``model_reasoning_effort`` from ``config.toml``
        (e.g. ``"high"``), or ``None`` when undeterminable.
    """
    return read_codex_home_config_effort(codex_home_for_bridge_dir(bridge_dir))


def read_codex_home_config_effort(codex_home: Path) -> str | None:
    """
    Read the active reasoning effort straight from a session's ``CODEX_HOME``.

    Same value and fail-safe behaviour as :func:`read_codex_config_effort`,
    for callers that hold the ``CODEX_HOME`` path rather than the bridge
    directory.

    :param codex_home: The session's private ``CODEX_HOME`` directory.
    :returns: The top-level ``model_reasoning_effort`` from ``config.toml``
        (e.g. ``"high"``), or ``None`` when undeterminable.
    """
    try:
        data = tomllib.loads((codex_home / "config.toml").read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    effort = data.get("model_reasoning_effort")
    return effort if isinstance(effort, str) and effort else None


class DeveloperInstructionsReadState(str, Enum):
    """Tri-state result of reading ``developer_instructions`` from ``config.toml``.

    Distinguishes "the config genuinely has no instructions configured"
    (safe to explicitly clear/serialize as ``None``) from "the config
    couldn't be read right now" (must NOT be treated as absence — a
    transient read failure must not wipe out live state a caller is trying
    to preserve across a transition).
    """

    PRESENT = "present"
    ABSENT = "absent"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class DeveloperInstructionsRead:
    """Tri-state ``developer_instructions`` read result.

    :param state: Which of the three states this read landed in.
    :param value: The instructions text when ``state is PRESENT``; ``None``
        otherwise.
    """

    state: DeveloperInstructionsReadState
    value: str | None = None


def read_codex_config_developer_instructions_state(bridge_dir: Path) -> DeveloperInstructionsRead:
    """
    Read the active ``developer_instructions`` from this session's private
    Codex ``config.toml``, distinguishing absence from unreadability.

    The top-level ``developer_instructions`` key is what
    ``_sync_codex_developer_instructions`` (``codex_native_app_server.py``)
    writes/removes; it is the current source of truth for what the running
    app-server actually has configured, the same role
    :func:`read_codex_config_model` plays for the model.

    :param bridge_dir: The session's native-Codex bridge directory.
    :returns: A tri-state read result — see :class:`DeveloperInstructionsReadState`.
    """
    return read_codex_config_developer_instructions_state_from_home(
        codex_home_for_bridge_dir(bridge_dir)
    )


def read_codex_config_developer_instructions_state_from_home(
    codex_home: Path,
) -> DeveloperInstructionsRead:
    """
    Read the active ``developer_instructions`` given a ``CODEX_HOME`` path
    directly, distinguishing absence from unreadability.

    Variant of :func:`read_codex_config_developer_instructions_state` for
    callers that already have the private ``CODEX_HOME`` (e.g.
    ``CodexNativeBridgeState.codex_home``) rather than the bridge directory
    it was derived from.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :returns: A tri-state read result — see :class:`DeveloperInstructionsReadState`.
    """
    config_path = codex_home / "config.toml"
    try:
        data = tomllib.loads(config_path.read_text())
    except (FileNotFoundError, NotADirectoryError):
        # No config file is a DEFINITE absence, not an unreadable value.
        # ``_sync_codex_developer_instructions`` is the only writer of the
        # key, and it writes it into this file or nowhere — so with the file
        # gone there is nothing persisted to preserve, and a caller that
        # sends no instructions overwrites nothing. UNREADABLE is for a value
        # that might be there and cannot be seen; this is not that.
        return DeveloperInstructionsRead(DeveloperInstructionsReadState.ABSENT)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        # The file exists but its contents cannot be established — a
        # permission error, unreadable bytes, or malformed TOML. Whatever it
        # holds is undeterminable, so it stays UNREADABLE.
        return DeveloperInstructionsRead(DeveloperInstructionsReadState.UNREADABLE)
    if "developer_instructions" not in data:
        return DeveloperInstructionsRead(DeveloperInstructionsReadState.ABSENT)
    instructions = data["developer_instructions"]
    if isinstance(instructions, str) and instructions.strip():
        return DeveloperInstructionsRead(DeveloperInstructionsReadState.PRESENT, instructions)
    # The key IS present but not a valid non-empty (non-whitespace) string.
    # The writer
    # (_sync_codex_developer_instructions in codex_native_app_server.py)
    # only ever writes a non-empty string or deletes the key outright — it
    # never writes an empty string or a non-string value — so this shape
    # can only mean external/manual corruption of the config, not a genuine
    # "no instructions configured" state. Treating it as ABSENT would let a
    # plan-mode settings send serialize developer_instructions: null over a
    # malformed-but-present value instead of refusing an undeterminable one.
    return DeveloperInstructionsRead(DeveloperInstructionsReadState.UNREADABLE)


def read_codex_config_developer_instructions(bridge_dir: Path) -> str | None:
    """
    Read the active ``developer_instructions`` from this session's private
    Codex ``config.toml``, collapsing the tri-state read to ``Optional[str]``.

    Convenience wrapper — collapses the tri-state to ``Optional[str]``.
    Production callers use :func:`read_codex_config_developer_instructions_state`
    directly when they need to distinguish ABSENT from UNREADABLE.

    :param bridge_dir: The session's native-Codex bridge directory.
    :returns: The top-level ``developer_instructions`` string, or ``None``
        when undeterminable or genuinely absent.
    """
    result = read_codex_config_developer_instructions_state(bridge_dir)
    return result.value


def read_codex_config_developer_instructions_from_home(codex_home: Path) -> str | None:
    """
    Read the active ``developer_instructions`` given a ``CODEX_HOME`` path
    directly, collapsing the tri-state read to ``Optional[str]``.

    See :func:`read_codex_config_developer_instructions` for why no current
    production caller uses this collapsed form.

    :param codex_home: Private per-session ``CODEX_HOME`` directory.
    :returns: The top-level ``developer_instructions`` string, or ``None``
        when undeterminable or genuinely absent.
    """
    result = read_codex_config_developer_instructions_state_from_home(codex_home)
    return result.value


def write_codex_config_model(bridge_dir: Path, model: str) -> bool:
    """
    Upsert the top-level ``model`` key in this session's Codex ``config.toml``.

    Companion writer to :func:`read_codex_config_model`, used when Omnigent
    itself switches the running thread's model (web picker / intelligent
    routing via ``thread/settings/update``). That RPC changes the live thread
    but does NOT touch ``config.toml`` — while the forwarder's mirror and the
    cost-gate hook both treat ``config.toml`` as the source of truth. Without
    this write, the next ``turn/started`` re-reads the stale launch model and
    mirrors it back to Omnigent as an ``external_model_change``, silently
    reverting the switch. Writing the same top-level key an in-TUI ``/model``
    writes keeps every reader consistent; a later in-TUI switch simply
    overwrites it (last-wins, as for user switches).

    Best-effort: an unreadable/unwritable file returns ``False`` — the live
    thread already runs the new model, so failing the turn over a mirror
    file would be worse than a temporarily stale mirror.

    :param bridge_dir: The session's native-Codex bridge directory.
    :param model: Model id to record, e.g. ``"gpt-5.6-luna"``.
    :returns: ``True`` when the file was updated.
    """
    from omnigent.util.reasoning_effort import clamp_effort_for_model

    def _clamp_stale_effort(document: MutableMapping[str, object]) -> None:
        # The config keeps the launch model's effort (e.g. the user's xhigh
        # default), which the switched-to model may reject (GLM has no xhigh).
        # Clamp it to a value the new model accepts so the next turn does not
        # 400 on reasoning.effort.
        effort = document.get("model_reasoning_effort")
        if isinstance(effort, str):
            clamped = clamp_effort_for_model(effort, model)
            if clamped and clamped != effort:
                document["model_reasoning_effort"] = clamped

    return _upsert_top_level_config_key(
        codex_home_for_bridge_dir(bridge_dir) / "config.toml",
        "model",
        model,
        mutate_document=_clamp_stale_effort,
    )


def write_codex_config_effort(bridge_dir: Path, effort: str) -> bool:
    """
    Upsert the top-level ``model_reasoning_effort`` key in this session's
    Codex ``config.toml``.

    Companion writer to :func:`read_codex_config_effort` and the effort
    counterpart of :func:`write_codex_config_model`, used when Omnigent itself
    changes the running thread's reasoning effort (web composer gear via
    ``thread/settings/update``). That RPC changes the live thread but does NOT
    touch ``config.toml`` — while the forwarder's effort mirror treats
    ``config.toml`` as the source of truth. Without this write, a fresh
    forwarder state (thread resume / reconnect) re-reads the stale launch
    effort and mirrors it back as an ``external_reasoning_effort_change``,
    silently reverting the composer's pick. Writing the same top-level key an
    in-TUI ``/model`` writes keeps every reader consistent; a later in-TUI
    change simply overwrites it (last-wins, as for user switches).

    Best-effort: an unreadable/unwritable file returns ``False`` — the live
    thread already runs the new effort, so failing the turn over a mirror
    file would be worse than a temporarily stale mirror.

    :param bridge_dir: The session's native-Codex bridge directory.
    :param effort: Reasoning effort to record, e.g. ``"high"``.
    :returns: ``True`` when the file was updated.
    """
    return _upsert_top_level_config_key(
        codex_home_for_bridge_dir(bridge_dir) / "config.toml",
        "model_reasoning_effort",
        effort,
    )


class CodexSettingsMirrorError(RuntimeError):
    """A guarded mirror could not retain settings for its original owner."""


def mirror_applied_codex_settings(
    bridge_dir: Path,
    applied: Mapping[str, str],
    *,
    expected_state: CodexNativeBridgeState | None = None,
    before_write: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Write applied Codex settings into ``config.toml``, recording any that fail.

    The model is written first, since that write clamps a stale effort. Settings
    recorded earlier that *applied* does not replace stay recorded.

    :param bridge_dir: The session's native-Codex bridge directory.
    :param applied: Applied values keyed ``model``, ``effort``, or ``service_tier``.
    :param expected_state: When provided, require this same idle bridge snapshot.
    :param before_write: Commit the verified route receipt under the same directory lock.
    :returns: The values whose config write failed.
    :raises CodexSettingsMirrorError: A guarded write lost ownership or its fallback.
    """
    writers = {
        "model": write_codex_config_model,
        "effort": write_codex_config_effort,
        "service_tier": lambda bridge, tier: _upsert_top_level_config_key(
            codex_home_for_bridge_dir(bridge) / "config.toml", "service_tier", tier
        ),
    }
    failed: dict[str, str] = {}
    # The runner, hook, and executor run in separate processes; one must not stamp
    # another's superseded record against the config revision it just wrote.
    with _bridge_state_lock(bridge_dir, _UNMIRRORED_SETTINGS_LOCK_FILE):
        # All bridge updates and owner transfers take the same directory lock.
        # Check here, after the worker handoff, before even writing a pending record.
        if expected_state is not None and (
            expected_state.active_turn_id is not None
            or read_bridge_state(bridge_dir) != expected_state
            or read_bridge_resource_owner(bridge_dir) != expected_state.session_id
        ):
            raise CodexSettingsMirrorError("The Codex thread changed before saving its settings.")
        if before_write is not None:
            before_write()
        expected = codex_config_revision(bridge_dir)
        pending = read_unmirrored_codex_settings(bridge_dir)
        for key, write in writers.items():
            if key in applied:
                pending.pop(key, None)
                if write(bridge_dir, applied[key]):
                    expected = codex_config_revision(bridge_dir)
                else:
                    failed[key] = applied[key]
        # Codex rewrites config.toml without this lock, so stamp the revision our own
        # writes left; any rewrite after them then supersedes the record.
        write_unmirrored_codex_settings(bridge_dir, {**pending, **failed}, revision=expected)
        if expected_state is not None and failed:
            recorded = read_unmirrored_codex_settings(bridge_dir)
            if any(recorded.get(key) != value for key, value in failed.items()):
                raise CodexSettingsMirrorError("Could not retain the applied Codex settings.")
    return failed


@config_writer("config_path", busy=False)
def _upsert_top_level_config_key(
    config_path: Path,
    key: str,
    value: str,
    *,
    mutate_document: Callable[[MutableMapping[str, object]], None] | None = None,
) -> bool:
    """
    Upsert one top-level key in a ``config.toml``, best-effort.

    Shared engine of :func:`write_codex_config_model` /
    :func:`write_codex_config_effort`. The file is parsed with ``tomlkit``
    (style-preserving) rather than scanned line-by-line: hand-rolled scans
    mis-handle valid TOML (multiline arrays whose column-0 continuation lines
    start with ``[``, brackets inside strings/comments, quoted keys), and a
    missed existing key means inserting a duplicate — invalid TOML that every
    reader (``tomllib`` and codex itself) rejects, corrupting the mirror
    rather than staling it. An existing top-level ``key`` (bare or quoted) is
    replaced in place; a missing one is prepended above the existing content,
    so it can never land under a ``[table]`` header.

    :param config_path: The ``config.toml`` to rewrite (created if missing).
    :param key: Top-level key to upsert, e.g. ``"model"``.
    :param value: String value to record, e.g. ``"gpt-5.6-luna"``.
    :param mutate_document: Optional extra mutation of the parsed document,
        applied before serializing; used by the model writer to clamp a stale
        effort. Only top-level keys are visible to it.
    :returns: ``True`` when the file was updated; ``False`` when it could not
        be read, parsed (malformed/undecodable — never made worse), or
        written.
    """
    import tomlkit
    from tomlkit.exceptions import TOMLKitError

    try:
        existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
        document = tomlkit.parse(existing)
        if key in document:
            document[key] = value
            output = tomlkit.dumps(document)
        else:
            # Prepend: the first line is always top-level, never in a table.
            output = f"{key} = {json.dumps(value)}\n{existing}"
            document = tomlkit.parse(output)
        if mutate_document is not None:
            mutate_document(document)
            output = tomlkit.dumps(document)
        config_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic replace, like this file's other writers: codex itself reads
        # this config, and a torn write would hand it malformed TOML.
        fd, tmp_name = tempfile.mkstemp(prefix="config.toml.", dir=str(config_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(output)
            replace_config(tmp_name, config_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except (OSError, UnicodeDecodeError, TOMLKitError):
        return False
    return True


@contextlib.contextmanager
def _bridge_state_lock(bridge_dir: Path, lock_file: str = _STATE_LOCK_FILE) -> Iterator[None]:
    """
    Serialize bridge-state cycles and exclude directory cleanup.

    :param bridge_dir: Native Codex bridge directory.
    :param lock_file: Existing per-cycle process lock file name.
    :returns: Context manager holding the bridge's process lock.
    """
    # Keep the existing state flock inside the stable directory lock.
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:  # pragma: no cover - native Codex is POSIX-only today.
            yield
            return
        fd = os.open(
            bridge_dir / lock_file,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _write_bridge_state_unlocked(bridge_dir: Path, state: CodexNativeBridgeState) -> None:
    """
    Atomically replace bridge state while the caller holds its state lock.

    :param bridge_dir: Native Codex bridge directory.
    :param state: State payload to persist.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = bridge_dir / _STATE_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_STATE_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "session_id": state.session_id,
                    "socket_path": state.socket_path,
                    "thread_id": state.thread_id,
                    "codex_home": state.codex_home,
                    "active_turn_id": state.active_turn_id,
                    "cwd": state.cwd,
                    **({"helper_stop_pending": True} if state.helper_stop_pending else {}),
                    **(
                        {"input_id": state.input_id, "input_turn_id": state.input_turn_id}
                        if state.input_id is not None
                        else {}
                    ),
                    **(
                        {
                            "usage_admission_id": state.usage_admission_id,
                            "usage_turn_id": state.usage_turn_id,
                        }
                        if state.usage_admission_id is not None
                        else {}
                    ),
                    **(
                        {"permission_profile": state.permission_profile}
                        if state.permission_profile is not None
                        else {}
                    ),
                    "pending_shell_command_id": state.pending_shell_command_id,
                    "pending_shell_parent_turn_id": state.pending_shell_parent_turn_id,
                    "active_shell_turn_id": state.active_shell_turn_id,
                    "active_turn_revision": state.active_turn_revision,
                    **(
                        {
                            "last_terminal_turn_id": state.last_terminal_turn_id,
                            "last_terminal_outcome": state.last_terminal_outcome,
                        }
                        if state.last_terminal_turn_id is not None
                        else {}
                    ),
                    **(
                        {"pending_server_request_ids": list(state.pending_server_request_ids)}
                        if state.pending_server_request_ids
                        else {}
                    ),
                },
                handle,
                sort_keys=True,
            )
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def write_bridge_state(bridge_dir: Path, state: CodexNativeBridgeState) -> None:
    """
    Persist shared native Codex state atomically under a process lock.

    :param bridge_dir: Native Codex bridge directory.
    :param state: State payload to persist.
    :returns: None.
    """
    with _bridge_state_lock(bridge_dir):
        previous = read_bridge_state(bridge_dir)
        if previous is not None and previous.helper_stop_pending:
            state = replace(state, helper_stop_pending=True)
        if previous is not None and (previous.session_id, previous.thread_id) == (
            state.session_id,
            state.thread_id,
        ):
            same_incarnation = (previous.socket_path, previous.codex_home) == (
                state.socket_path,
                state.codex_home,
            )
            state = replace(
                state,
                last_terminal_turn_id=previous.last_terminal_turn_id,
                last_terminal_outcome=previous.last_terminal_outcome,
                pending_server_request_ids=(
                    state.pending_server_request_ids or previous.pending_server_request_ids
                    if same_incarnation
                    else state.pending_server_request_ids
                ),
            )
        current = previous
        if current is not None and current.session_id == state.session_id:
            state = replace(
                state,
                active_turn_revision=max(
                    current.active_turn_revision
                    + int(
                        (state.thread_id, state.active_turn_id)
                        != (current.thread_id, current.active_turn_id)
                    ),
                    state.active_turn_revision,
                ),
            )
        elif current is None:
            floor = _read_cleared_turn_revision(bridge_dir, state.session_id)
            state = replace(
                state,
                active_turn_revision=max(state.active_turn_revision, floor.revision),
            )
        _write_bridge_state_unlocked(bridge_dir, state)
    # A new or rotated session's policies were never checked.
    policy_allow_cache.invalidate(bridge_dir)


def add_pending_server_request(
    bridge_dir: Path,
    request_id: str,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
) -> bool:
    """Record an unresolved server-to-client request id on the current bridge state."""
    if not request_id:
        return False
    with _bridge_state_lock(bridge_dir):
        current = read_bridge_state(bridge_dir)
        if (
            current is None
            or (session_id is not None and current.session_id != session_id)
            or (thread_id is not None and current.thread_id != thread_id)
        ):
            return False
        if request_id in current.pending_server_request_ids:
            return True
        updated = replace(
            current,
            pending_server_request_ids=(*current.pending_server_request_ids, request_id),
        )
        _write_bridge_state_unlocked(bridge_dir, updated)
        return True


def remove_pending_server_request(
    bridge_dir: Path,
    request_id: str,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
) -> bool:
    """Remove a resolved server-to-client request id from the current bridge state."""
    if not request_id:
        return False
    with _bridge_state_lock(bridge_dir):
        current = read_bridge_state(bridge_dir)
        if (
            current is None
            or (session_id is not None and current.session_id != session_id)
            or (thread_id is not None and current.thread_id != thread_id)
        ):
            return False
        if request_id not in current.pending_server_request_ids:
            return False
        remaining = tuple(rid for rid in current.pending_server_request_ids if rid != request_id)
        _write_bridge_state_unlocked(
            bridge_dir, replace(current, pending_server_request_ids=remaining)
        )
        return True


def clear_pending_server_requests(
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
) -> bool:
    """Clear all pending server-to-client request ids on the current bridge state."""
    with _bridge_state_lock(bridge_dir):
        current = read_bridge_state(bridge_dir)
        if (
            current is None
            or (session_id is not None and current.session_id != session_id)
            or (thread_id is not None and current.thread_id != thread_id)
        ):
            return False
        if not current.pending_server_request_ids:
            return False
        _write_bridge_state_unlocked(bridge_dir, replace(current, pending_server_request_ids=()))
        return True


def read_bridge_resource_owner(bridge_dir: Path) -> str | None:
    """Read durable pane ownership, falling back to state for older bridges."""
    owner = native_bridge_common.read_bridge_session_id(bridge_dir, filename=_RESOURCE_OWNER_FILE)
    return owner if owner is not None else native_bridge_common.read_bridge_session_id(bridge_dir)


def transfer_bridge_owner(
    bridge_dir: Path, source_session_id: str, target_session_id: str
) -> None:
    """Persist pane ownership independently of the executor's session/thread binding."""
    with _bridge_state_lock(bridge_dir):
        try:
            owner = read_bridge_resource_owner(bridge_dir)
        except (ValueError, RecursionError) as exc:
            raise RuntimeError("The Codex bridge owner could not be verified") from exc
        if owner != source_session_id:
            raise RuntimeError("The Codex bridge is no longer owned by the source session")
        _replace_bridge_record(bridge_dir, _RESOURCE_OWNER_FILE, {"session_id": target_session_id})
    policy_allow_cache.invalidate(bridge_dir)


def _validated_startup_timeout(value: object) -> float | None:
    """Return a bounded configured-command timeout, or ``None`` if invalid."""
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or value <= 0
        or value > CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS
        or not math.isfinite(value)
    ):
        return None
    return float(value)


def write_bridge_startup_timeout(bridge_dir: Path, timeout_seconds: float) -> None:
    """Advertise a bounded configured-command startup wait to the executor.

    This is launch policy, not a completion claim. It remains beside successful
    state or a startup error until :func:`clear_bridge_state` starts the next
    launch, so a retiring forwarder cannot erase a successor's newer marker.
    """
    timeout = _validated_startup_timeout(timeout_seconds)
    if timeout is None:
        raise ValueError(
            "timeout_seconds must be finite, positive, and no greater than "
            f"{CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS:g}"
        )
    with _bridge_state_lock(bridge_dir):
        path = bridge_dir / _STARTUP_TIMEOUT_FILE
        fd, tmp_name = tempfile.mkstemp(prefix=f"{_STARTUP_TIMEOUT_FILE}.", dir=str(bridge_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"timeout_seconds": timeout}, handle, allow_nan=False, sort_keys=True)
                handle.write("\n")
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def read_bridge_startup_timeout(bridge_dir: Path) -> float | None:
    """Read the configured-command startup wait, ignoring malformed input."""
    path = bridge_dir / _STARTUP_TIMEOUT_FILE
    try:
        with path.open("rb") as handle:
            payload = handle.read(_STARTUP_TIMEOUT_MAX_BYTES + 1)
    except OSError:
        return None
    if len(payload) > _STARTUP_TIMEOUT_MAX_BYTES:
        return None
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    return _validated_startup_timeout(raw.get("timeout_seconds"))


@dataclass(frozen=True)
class _ClearedTurnRevision:
    revision: int = 0
    turn_id: str | None = None
    outcome: str | None = None
    terminal_revision: int = 0


def clear_bridge_state(
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    terminal_generation: NativeTerminalGeneration | None = None,
) -> None:
    """
    Remove stale native Codex runtime state for a bridge directory.

    New app-server launches reuse the same bridge directory for a
    conversation id, but the old ``state.json`` may point at a thread
    from a previous app-server process. Clear it before starting the new
    server so web message forwarding waits for the new launch to publish
    its current transport and thread instead of injecting into stale
    state.

    :param bridge_dir: Native Codex bridge directory.
    :param session_id: Session the new launch will own.
    :param terminal_generation: Last terminal accepted by the server for this runner binding.
    :returns: None.
    """
    with _bridge_state_lock(bridge_dir):
        previous = read_bridge_state(bridge_dir)
        if session_id is None and previous is not None:
            session_id = previous.session_id
        if session_id is not None:
            saved = _read_cleared_turn_revision(bridge_dir, session_id)
            floor = saved
            if (
                previous is not None
                and previous.session_id == session_id
                and previous.active_turn_revision >= floor.revision
            ):
                floor = replace(floor, revision=previous.active_turn_revision)
                if previous.last_terminal_turn_id is not None:
                    floor = _ClearedTurnRevision(
                        revision=floor.revision,
                        turn_id=previous.last_terminal_turn_id,
                        outcome=previous.last_terminal_outcome,
                        terminal_revision=previous.active_turn_revision,
                    )
            if terminal_generation is not None:
                turn_id = terminal_generation.turn_id.removeprefix("codex_")
                if terminal_generation.generation >= floor.revision or floor.turn_id in (
                    None,
                    turn_id,
                ):
                    outcome = terminal_generation.turn_outcome
                    if terminal_generation.status == "failed":
                        outcome = "failed"
                    elif terminal_generation.turn_completed:
                        outcome = "completed"
                    # A later local start may raise the floor above the accepted edge.
                    floor = _ClearedTurnRevision(
                        revision=max(floor.revision, terminal_generation.generation),
                        turn_id=turn_id,
                        outcome=outcome,
                        terminal_revision=terminal_generation.generation,
                    )
            if floor != saved:
                _replace_bridge_record(
                    bridge_dir,
                    _CLEARED_TURN_REVISION_FILE,
                    {"session_id": session_id, **asdict(floor)},
                )
        for name in (
            _STATE_FILE,
            _STARTUP_ERROR_FILE,
            _STARTUP_TIMEOUT_FILE,
            _MCP_STARTUP_FILE,
            _EGRESS_CERTIFICATE_FILE,
            _ACTIVE_CHILD_TURNS_FILE,
        ):
            try:
                (bridge_dir / name).unlink()
            except FileNotFoundError:
                continue


def _read_cleared_turn_revision(bridge_dir: Path, session_id: str) -> _ClearedTurnRevision:
    """Read the revision and terminal identity left by the last transport."""
    try:
        record = json.loads((bridge_dir / _CLEARED_TURN_REVISION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _ClearedTurnRevision()
    if (
        not isinstance(record, dict)
        or record.get("session_id") != session_id
        or type(revision := record.get("revision")) is not int
        or revision < 0
    ):
        return _ClearedTurnRevision()
    turn_id, outcome = record.get("turn_id"), record.get("outcome")
    terminal_revision = record.get("terminal_revision")
    return _ClearedTurnRevision(
        revision=revision,
        turn_id=turn_id if isinstance(turn_id, str) and turn_id else None,
        outcome=outcome if outcome in ("completed", "cancelled", "failed") else None,
        terminal_revision=(
            terminal_revision
            if type(terminal_revision) is int and 0 <= terminal_revision <= revision
            else revision
        ),
    )


def write_bridge_startup_error(
    bridge_dir: Path,
    message: str,
    *,
    code: str | None = None,
    title: str | None = None,
    remediation: str | None = None,
) -> None:
    """
    Record why a native Codex app-server has not started its thread (issue #59).

    The record is either a hard failure (the TUI exited, the event stream
    ended) or a still-pending startup (the pane is alive but waiting, e.g.
    on a sign-in prompt). Chat turns read it to fail fast with the cause.

    :param bridge_dir: Native Codex bridge directory.
    :param message: Human-readable failure cause.
    :param code: Semantic failure code the turn error should carry, e.g.
        ``"databricks_sign_in_pending"``. ``None`` leaves the turn's
        generic code in place.
    :param title: Short headline for the error card, e.g. ``"Codex is
        waiting for a sign-in"``.
    :param remediation: Concrete next step, e.g. the sign-in link and code.
    :returns: None.
    """
    record: dict[str, str] = {"message": message}
    if code:
        record["code"] = code
    if title:
        record["title"] = title
    if remediation:
        record["remediation"] = remediation
    _write_bridge_record(bridge_dir, _STARTUP_ERROR_FILE, record)


def _write_bridge_record(bridge_dir: Path, filename: str, record: Mapping[str, object]) -> None:
    """Atomically write one best-effort JSON record into the bridge directory."""
    try:
        _replace_bridge_record(bridge_dir, filename, record)
    except OSError:
        return  # best-effort; the cause is already logged


def _replace_bridge_record(bridge_dir: Path, filename: str, record: Mapping[str, object]) -> None:
    """Atomically replace one JSON record in the bridge directory, raising ``OSError``."""
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = bridge_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f"{filename}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_child_usage_baselines(bridge_dir: Path) -> dict[str, tuple[int, int, int]]:
    """
    Read the usage each Codex child thread inherited from its source.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Inherited ``(input, cached input, output)`` token totals keyed by
        child thread id, e.g. ``{"thread_child": (5000, 4000, 100)}``. Empty when
        nothing was recorded or the file is unreadable.
    """
    try:
        return _load_child_usage_baselines(bridge_dir)
    except OSError:
        return {}


def _load_child_usage_baselines(bridge_dir: Path) -> dict[str, tuple[int, int, int]]:
    """
    Load recorded child usage baselines, treating a missing or malformed file as empty.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Inherited token totals keyed by child thread id.
    :raises OSError: When the baselines file exists but cannot be read.
    """
    try:
        data = (bridge_dir / _CHILD_USAGE_BASELINES_FILE).read_bytes()
    except FileNotFoundError:
        return {}
    try:
        raw = json.loads(data)
    except ValueError:
        return {}
    threads = raw.get("threads") if isinstance(raw, dict) else None
    if not isinstance(threads, dict):
        return {}
    baselines: dict[str, tuple[int, int, int]] = {}
    for thread_id, values in threads.items():
        if (
            isinstance(thread_id, str)
            and thread_id
            and isinstance(values, list)
            and len(values) == 3
            and all(type(value) is int and value >= 0 for value in values)
        ):
            baselines[thread_id] = (values[0], values[1], values[2])
    return baselines


def record_child_usage_baseline(
    bridge_dir: Path, thread_id: str, baseline: tuple[int, int, int]
) -> None:
    """
    Persist the usage one Codex child thread inherited (best-effort).

    A read or write failure is logged and leaves the recorded baselines as they were.

    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: Codex child thread id, e.g. ``"thread_child"``.
    :param baseline: Inherited ``(input, cached input, output)`` token totals.
    :returns: None.
    """
    try:
        with _bridge_state_lock(bridge_dir, _CHILD_USAGE_BASELINES_LOCK_FILE):
            baselines = _load_child_usage_baselines(bridge_dir)
            baselines[thread_id] = baseline
            _replace_bridge_record(
                bridge_dir,
                _CHILD_USAGE_BASELINES_FILE,
                {"threads": {key: list(value) for key, value in baselines.items()}},
            )
    except OSError:
        _logger.warning(
            "Could not record inherited Codex child usage in %s", bridge_dir, exc_info=True
        )


def clear_bridge_startup_error(bridge_dir: Path) -> None:
    """
    Remove a recorded startup-failure message once startup has succeeded.

    A login-gated launch records its failure up front so pending turns fail
    fast; when the user then signs in from the terminal and the thread does
    start, the stale error must not shadow the now-working bridge state.

    :param bridge_dir: Native Codex bridge directory.
    :returns: None.
    """
    with _bridge_state_lock(bridge_dir), contextlib.suppress(FileNotFoundError):
        (bridge_dir / _STARTUP_ERROR_FILE).unlink()


def read_bridge_startup_failure(bridge_dir: Path) -> CodexStartupFailure | None:
    """
    Read the recorded native Codex startup failure, if any.

    :param bridge_dir: Native Codex bridge directory.
    :returns: The recorded failure with its optional semantic code, title
        and remediation, or ``None`` if absent/unreadable.
    """
    path = bridge_dir / _STARTUP_ERROR_FILE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    message = raw.get("message")
    if not isinstance(message, str) or not message:
        return None

    def _optional(key: str) -> str | None:
        value = raw.get(key)
        return value if isinstance(value, str) and value else None

    return CodexStartupFailure(
        message=message,
        code=_optional("code"),
        title=_optional("title"),
        remediation=_optional("remediation"),
    )


def read_bridge_startup_error(bridge_dir: Path) -> str | None:
    """
    Read a recorded native Codex startup-failure message, if any.

    :param bridge_dir: Native Codex bridge directory.
    :returns: The recorded failure cause, or ``None`` if absent/unreadable.
    """
    failure = read_bridge_startup_failure(bridge_dir)
    return failure.message if failure is not None else None


def record_app_server_stopped(bridge_dir: Path) -> None:
    """
    Record that a session's app-server is gone, unless a cause is already recorded.

    A runner-owned Codex pane whose app-server is gone and whose bridge carries a
    startup record is not reusable: the next terminal ensure replaces it with a
    fresh app-server, instead of keeping a pane every turn would fail against.

    :param bridge_dir: Native Codex bridge directory.
    :returns: None.
    """
    if not bridge_dir.is_dir() or read_bridge_startup_error(bridge_dir) is not None:
        return
    failure = CODEX_APP_SERVER_STOPPED
    write_bridge_startup_error(
        bridge_dir,
        failure.message,
        code=failure.code,
        title=failure.title,
        remediation=failure.remediation,
    )


def end_startup_pending(bridge_dir: Path) -> None:
    """
    Replace a still-starting record once the launch behind it has ended.

    A chat turn waits while the record says Codex is still starting. Only the
    thread start clears that record, so a launch that ends without one (its
    pane closed, the session torn down) records that its app-server stopped,
    and the waiting turn fails with that cause instead of waiting on.

    :param bridge_dir: Native Codex bridge directory.
    :returns: None.
    """
    recorded = read_bridge_startup_failure(bridge_dir)
    if recorded is None or recorded.code != CODEX_STARTUP_PENDING_CODE:
        return
    failure = CODEX_APP_SERVER_STOPPED
    write_bridge_startup_error(
        bridge_dir,
        failure.message,
        code=failure.code,
        title=failure.title,
        remediation=failure.remediation,
    )


def record_certificate_failure(bridge_dir: Path, failure: CertificateFailure) -> None:
    """
    Record a TLS certificate failure the app-server's launcher printed to stderr.

    The forwarder reads it when Codex reports a connection retry.

    :param bridge_dir: Native Codex bridge directory.
    :param failure: The failure read off the app-server's stderr.
    :returns: None.
    """
    _write_bridge_record(
        bridge_dir,
        _EGRESS_CERTIFICATE_FILE,
        {"evidence": failure.evidence, "expired": failure.expired},
    )


def read_certificate_failure(bridge_dir: Path) -> CertificateFailure | None:
    """
    Read the recorded launcher TLS certificate failure, if any.

    :param bridge_dir: Native Codex bridge directory.
    :returns: The failure, or ``None`` if absent/unreadable.
    """
    try:
        raw = json.loads((bridge_dir / _EGRESS_CERTIFICATE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    evidence = raw.get("evidence")
    if not isinstance(evidence, str) or not evidence:
        return None
    return CertificateFailure(evidence=evidence, expired=raw.get("expired") is True)


def clear_certificate_failure(bridge_dir: Path) -> None:
    """
    Forget a recorded certificate failure once a turn has reached the model.

    :param bridge_dir: Native Codex bridge directory.
    :returns: None.
    """
    with contextlib.suppress(OSError):
        (bridge_dir / _EGRESS_CERTIFICATE_FILE).unlink()


def read_mcp_startup(bridge_dir: Path) -> dict[str, dict[str, str | None]]:
    """
    Read the recorded per-MCP-server startup state.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Mapping of server name to its latest startup record, e.g.
        ``{"safe": {"status": "starting", "error": None}}``. Empty when
        no state has been recorded or the file is unreadable.
    """
    path = bridge_dir / _MCP_STARTUP_FILE
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    servers = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(servers, dict):
        return {}
    parsed: dict[str, dict[str, str | None]] = {}
    for name, record in servers.items():
        if not (isinstance(name, str) and name and isinstance(record, dict)):
            continue
        status = record.get("status")
        if status not in MCP_STARTUP_STATES:
            continue
        error = record.get("error")
        parsed[name] = {
            "status": status,
            "error": error if isinstance(error, str) and error else None,
        }
    return parsed


def _write_mcp_startup(bridge_dir: Path, servers: dict[str, dict[str, str | None]]) -> None:
    """
    Persist the per-MCP-server startup map atomically (best-effort).

    :param bridge_dir: Native Codex bridge directory.
    :param servers: Full startup map, e.g.
        ``{"safe": {"status": "ready", "error": None}}``.
    :returns: None.
    """
    try:
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = bridge_dir / _MCP_STARTUP_FILE
        fd, tmp_name = tempfile.mkstemp(prefix=f"{_MCP_STARTUP_FILE}.", dir=str(bridge_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"servers": servers}, handle, sort_keys=True)
                handle.write("\n")
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError:
        return  # best-effort; surfacing MCP state must never sink startup


def update_mcp_server_startup(
    bridge_dir: Path,
    name: str,
    status: str,
    error: str | None = None,
) -> dict[str, dict[str, str | None]]:
    """
    Record one Codex MCP-server startup update.

    :param bridge_dir: Native Codex bridge directory.
    :param name: MCP server name, e.g. ``"storage-console"``.
    :param status: One of :data:`MCP_STARTUP_STATES`.
    :param error: Failure detail when ``status == "failed"``, e.g.
        ``"handshaking with MCP server failed"``. ``None`` otherwise.
    :returns: The full startup map after the update.
    """
    servers = read_mcp_startup(bridge_dir)
    servers[name] = {"status": status, "error": error}
    _write_mcp_startup(bridge_dir, servers)
    return servers


def pending_mcp_servers(servers: dict[str, dict[str, str | None]]) -> list[str]:
    """
    Return the MCP servers still reported as ``starting``.

    :param servers: Startup map from :func:`read_mcp_startup`.
    :returns: Sorted server names whose latest status is ``starting``.
    """
    return sorted(
        name for name, record in servers.items() if record.get("status") == MCP_STARTUP_STARTING
    )


def cancel_pending_mcp_startup(bridge_dir: Path) -> list[str]:
    """
    Mark every still-``starting`` MCP server as ``cancelled``.

    Used by the Stop path so the executor's first-turn gate unblocks
    immediately, even when Codex's own ``cancelled`` notifications are
    delayed or lost.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Sorted names of the servers that were flipped, e.g.
        ``["storage-console"]``. Empty when nothing was pending.
    """
    servers = read_mcp_startup(bridge_dir)
    pending = pending_mcp_servers(servers)
    if not pending:
        return []
    for name in pending:
        servers[name] = {"status": MCP_STARTUP_CANCELLED, "error": servers[name].get("error")}
    _write_mcp_startup(bridge_dir, servers)
    return pending


def settle_pending_mcp_startup(bridge_dir: Path) -> tuple[dict[str, dict[str, str | None]], bool]:
    """
    Drop every still-``starting`` MCP server from the recorded map.

    Codex delivers per-server terminal states (ready/failed) only to the
    connection that owns the thread — never to Omnigent's observer
    connection — so when a settle signal arrives (the thread went idle
    after a turn, or the startup window elapsed) the round is known to be
    over but the per-server outcomes are not. Unresolved entries are
    removed rather than guessed; locally-known terminal states
    (``cancelled`` from a Stop) are preserved.

    :param bridge_dir: Native Codex bridge directory.
    :returns: ``(map_after, changed)`` — the settled map and whether any
        entry was dropped.
    """
    # The read→write below is not locked across processes: a runner Stop
    # can flip an entry to ``cancelled`` in between, and this write drops
    # it. Cosmetic only — both outcomes end the round, and the Stop path
    # publishes its cancelled map independently.
    servers = read_mcp_startup(bridge_dir)
    pending = pending_mcp_servers(servers)
    if not pending:
        return servers, False
    for name in pending:
        servers.pop(name, None)
    _write_mcp_startup(bridge_dir, servers)
    return servers, True


def fail_pending_mcp_startup(
    bridge_dir: Path, error: str
) -> tuple[dict[str, dict[str, str | None]], bool]:
    """
    Mark every still-``starting`` MCP server as ``failed``.

    For when the round can no longer finish (the app-server is going away), so
    unlike :func:`settle_pending_mcp_startup` the outcome is known.

    :param bridge_dir: Native Codex bridge directory.
    :param error: Failure detail recorded on each pending server, e.g.
        ``"Codex app-server connection ended before MCP startup finished"``.
    :returns: ``(map_after, changed)`` — the updated map and whether any
        entry was marked failed.
    """
    servers = read_mcp_startup(bridge_dir)
    pending = pending_mcp_servers(servers)
    if not pending:
        return servers, False
    for name in pending:
        servers[name] = {"status": MCP_STARTUP_FAILED, "error": error}
    _write_mcp_startup(bridge_dir, servers)
    return servers, True


def mcp_startup_waiting_detail(servers: dict[str, dict[str, str | None]]) -> str | None:
    """
    Describe the MCP servers a startup wait is still blocked on.

    :param servers: Startup map from :func:`read_mcp_startup`.
    :returns: Text naming the pending servers, e.g.
        ``"MCP startup still waiting on storage-console"``, or ``None``
        when nothing is pending.
    """
    pending = pending_mcp_servers(servers)
    if not pending:
        return None
    return f"MCP startup still waiting on {', '.join(pending)}"


def read_bridge_state(bridge_dir: Path) -> CodexNativeBridgeState | None:
    """
    Read shared native Codex bridge state.

    :param bridge_dir: Native Codex bridge directory.
    :returns: Parsed state, or ``None`` when state is unavailable or malformed.
    """
    return read_bridge_state_result(bridge_dir).state


def read_bridge_state_result(bridge_dir: Path) -> CodexNativeBridgeStateRead:
    """Read state once so failure diagnostics describe the delivery decision."""
    path = bridge_dir / _STATE_FILE
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return CodexNativeBridgeStateRead(None, "not_file")
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        return CodexNativeBridgeStateRead(None, "missing", exc.errno)
    except OSError as exc:
        return CodexNativeBridgeStateRead(None, "unreadable", exc.errno)
    except UnicodeDecodeError:
        return CodexNativeBridgeStateRead(None, "invalid_encoding")
    except json.JSONDecodeError:
        return CodexNativeBridgeStateRead(None, "invalid_json")
    if not isinstance(raw, dict):
        return CodexNativeBridgeStateRead(None, "invalid_state")
    session_id = raw.get("session_id")
    socket_path = raw.get("socket_path")
    thread_id = raw.get("thread_id")
    codex_home = raw.get("codex_home")
    active_turn_id = raw.get("active_turn_id")
    cwd = raw.get("cwd")
    permission_profile = raw.get("permission_profile")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(socket_path, str)
        or not socket_path
        or not isinstance(thread_id, str)
        or not thread_id
        or not isinstance(codex_home, str)
        or not codex_home
    ):
        return CodexNativeBridgeStateRead(None, "invalid_state")
    parsed_active_turn_id = (
        active_turn_id if isinstance(active_turn_id, str) and active_turn_id else None
    )
    return CodexNativeBridgeStateRead(
        CodexNativeBridgeState(
            session_id=session_id,
            socket_path=socket_path,
            thread_id=thread_id,
            codex_home=codex_home,
            active_turn_id=parsed_active_turn_id,
            input_id=raw.get("input_id") if isinstance(raw.get("input_id"), str) else None,
            input_turn_id=raw.get("input_turn_id")
            if isinstance(raw.get("input_turn_id"), str)
            else None,
            cwd=cwd if isinstance(cwd, str) and cwd else None,
            usage_admission_id=raw.get("usage_admission_id")
            if isinstance(raw.get("usage_admission_id"), str)
            else None,
            usage_turn_id=raw.get("usage_turn_id")
            if isinstance(raw.get("usage_turn_id"), str)
            else None,
            permission_profile=permission_profile
            if isinstance(permission_profile, str) and permission_profile
            else None,
            helper_stop_pending=raw.get("helper_stop_pending") is True,
            pending_shell_command_id=(
                value if isinstance(value := raw.get("pending_shell_command_id"), str) else None
            ),
            pending_shell_parent_turn_id=(
                value
                if isinstance(value := raw.get("pending_shell_parent_turn_id"), str)
                else None
            ),
            active_shell_turn_id=(
                value if isinstance(value := raw.get("active_shell_turn_id"), str) else None
            ),
            active_turn_revision=(
                value if isinstance(value := raw.get("active_turn_revision"), int) else 0
            ),
            last_terminal_turn_id=(
                value if isinstance(value := raw.get("last_terminal_turn_id"), str) else None
            ),
            last_terminal_outcome=(
                value
                if isinstance(value := raw.get("last_terminal_outcome"), str)
                and value in {"completed", "cancelled", "failed"}
                else None
            ),
            pending_server_request_ids=(
                tuple(item for item in raw_ids if isinstance(item, str) and item)
                if isinstance(raw_ids := raw.get("pending_server_request_ids"), list)
                else ()
            ),
        ),
        "ready",
    )


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: the app-server thread is bound to *session_id*.

    The runner writes bridge state only after the TUI's thread is known (fresh
    discovery, known-thread resume, or a thread switch that moved the terminal
    to a new session), which is when web turns can be routed into it.

    :param session_id: Omnigent conversation id currently owning the terminal.
    :param instance: The live Codex terminal; its ``CODEX_HOME`` locates the
        bridge directory (see :func:`codex_home_for_bridge_dir`).
    :returns: Whether bridge state names a thread for *session_id*.
    """
    codex_home = instance.env.get("CODEX_HOME")
    if not codex_home:
        return False
    state = read_bridge_state(bridge_dir_for_codex_home(Path(codex_home)))
    return state is not None and state.session_id == session_id


def update_active_turn_id(
    bridge_dir: Path, active_turn_id: str | None, *, input_id: str | None = None
) -> None:
    """
    Update the active Codex turn id in bridge state.

    :param bridge_dir: Native Codex bridge directory.
    :param active_turn_id: Active turn id, e.g. ``"turn_abc123"``,
        or ``None`` when no turn is running.
    :returns: None.
    """
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is not None:
            _replace_active_turn_id_unlocked(bridge_dir, state, active_turn_id, input_id=input_id)


def record_acknowledged_turn_id(
    bridge_dir: Path,
    sent_state: CodexNativeBridgeState,
    turn_id: str,
    *,
    input_id: str | None = None,
) -> bool:
    """
    Record the turn a ``turn/start`` or ``turn/steer`` response acknowledged.

    While the request is in flight the forwarder may record a turn starting or
    ending, and Codex can acknowledge ``turn/start`` on a busy thread with a
    turn id that never starts. The forwarder's newer state wins in each case,
    as does a relaunch, resume or thread rotation, which resets the revision.

    :param bridge_dir: Native Codex bridge directory.
    :param sent_state: Bridge state the request was sent against.
    :param turn_id: Turn id from the response, e.g. ``"turn_abc123"``.
    :returns: ``True`` when bridge state names *turn_id*, ``False`` when it
        was missing or the session, thread, app-server or active turn changed
        after *sent_state*.
    """
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None:
            return False
        if state.active_turn_id == turn_id:
            _replace_active_turn_id_unlocked(bridge_dir, state, turn_id, input_id=input_id)
            return True
        if (
            state.session_id != sent_state.session_id
            or state.thread_id != sent_state.thread_id
            or state.socket_path != sent_state.socket_path
            or state.codex_home != sent_state.codex_home
            or state.active_turn_id != sent_state.active_turn_id
            or state.active_turn_revision != sent_state.active_turn_revision
        ):
            return False
        _replace_active_turn_id_unlocked(bridge_dir, state, turn_id, input_id=input_id)
        return True


def _replace_active_turn_id_unlocked(
    bridge_dir: Path,
    state: CodexNativeBridgeState,
    active_turn_id: str | None,
    *,
    input_id: str | None = None,
) -> None:
    """Set the active turn id while the caller holds the bridge state lock."""
    # An accepted steer often returns the turn already saved here. Rewriting
    # it can fail on a full disk after Codex has accepted the message.
    if (
        (
            input_id is None
            or (state.input_id == input_id and state.input_turn_id == active_turn_id)
        )
        and state.active_turn_id == active_turn_id
        and (active_turn_id is not None or state.active_shell_turn_id is None)
    ):
        return
    _write_bridge_state_unlocked(
        bridge_dir,
        replace(
            state,
            active_turn_id=active_turn_id,
            active_shell_turn_id=(
                active_turn_id if state.active_shell_turn_id == active_turn_id else None
            ),
            input_id=input_id if input_id is not None else state.input_id,
            input_turn_id=active_turn_id if input_id is not None else state.input_turn_id,
            active_turn_revision=state.active_turn_revision + 1,
        ),
    )


def record_usage_admission(
    bridge_dir: Path, admission_id: str, turn_id: str | None = None
) -> None:
    """Persist pre-turn gate correlation even when usage capture is disabled."""
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is not None:
            _write_bridge_state_unlocked(
                bridge_dir, replace(state, usage_admission_id=admission_id, usage_turn_id=turn_id)
            )


def bind_usage_turn(bridge_dir: Path, turn_id: str) -> None:
    """Bind the pending gate admission to the first observed physical turn."""
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is not None and state.usage_admission_id and state.usage_turn_id is None:
            _write_bridge_state_unlocked(bridge_dir, replace(state, usage_turn_id=turn_id))


@contextlib.contextmanager
def _usage_completion_db(bridge_dir: Path) -> Iterator[sqlite3.Connection]:
    """Completion retries share the native bridge's storage and retention."""
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(bridge_dir / "usage-completions.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS completions (session_id TEXT, admission_id TEXT, "
            "PRIMARY KEY (session_id,admission_id))"
        )
        yield db


def queue_usage_completion(bridge_dir: Path, session_id: str, admission_id: str) -> None:
    """Retain a terminal report until the server acknowledges it."""
    with _usage_completion_db(bridge_dir) as db:
        db.execute("INSERT OR IGNORE INTO completions VALUES (?,?)", (session_id, admission_id))


def pending_usage_completions(bridge_dir: Path) -> list[tuple[str, str]]:
    """Read reports across forwarder restarts and thread rotations."""
    with _usage_completion_db(bridge_dir) as db:
        return db.execute("SELECT session_id,admission_id FROM completions").fetchall()


def ack_usage_completion(bridge_dir: Path, session_id: str, admission_id: str) -> None:
    """Remove only the successfully delivered report."""
    with _usage_completion_db(bridge_dir) as db:
        db.execute(
            "DELETE FROM completions WHERE session_id=? AND admission_id=?",
            (session_id, admission_id),
        )


def mark_shell_command_pending(
    bridge_dir: Path, state: CodexNativeBridgeState, request_id: str
) -> bool:
    """Record a shell submission before its empty RPC acknowledgement can arrive."""
    with _bridge_state_lock(bridge_dir):
        current = read_bridge_state(bridge_dir)
        if (
            current is None
            or current.session_id != state.session_id
            or current.thread_id != state.thread_id
            or current.socket_path != state.socket_path
            or current.pending_shell_command_id is not None
        ):
            return False
        _write_bridge_state_unlocked(
            bridge_dir,
            replace(
                current,
                pending_shell_command_id=request_id,
                pending_shell_parent_turn_id=current.active_turn_id,
            ),
        )
        return True


def clear_pending_shell_command(bridge_dir: Path, request_id: str) -> None:
    """Clear only a shell request whose non-delivery has been established."""
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None or state.pending_shell_command_id != request_id:
            return
        _write_bridge_state_unlocked(
            bridge_dir,
            replace(state, pending_shell_command_id=None, pending_shell_parent_turn_id=None),
        )


def reconcile_shell_command_state(
    bridge_dir: Path, observed: CodexNativeBridgeState, active_turn_id: str | None
) -> None:
    """Clear captured shell markers only after Codex's submission queue has drained."""
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if (
            state is None
            or state.session_id != observed.session_id
            or state.thread_id != observed.thread_id
            or state.socket_path != observed.socket_path
        ):
            return
        updated = state
        if (
            observed.pending_shell_command_id is not None
            and state.pending_shell_command_id == observed.pending_shell_command_id
            and (active_turn_id is None or active_turn_id == observed.pending_shell_parent_turn_id)
        ):
            updated = replace(
                state,
                pending_shell_command_id=None,
                pending_shell_parent_turn_id=None,
            )
        # Older bridges persisted an observed standalone shell separately.
        if (
            observed.active_shell_turn_id is not None
            and state.active_shell_turn_id == observed.active_shell_turn_id
            and active_turn_id != observed.active_shell_turn_id
        ):
            updated = replace(
                updated,
                active_shell_turn_id=None,
                active_turn_id=(
                    None
                    if state.active_turn_id == observed.active_shell_turn_id
                    else state.active_turn_id
                ),
            )
        if updated != state:
            _write_bridge_state_unlocked(bridge_dir, updated)


def update_thread_id(bridge_dir: Path, thread_id: str, active_turn_id: str | None = None) -> None:
    """
    Update the Codex thread id in bridge state.

    Used when a native Codex action creates a fresh thread while the
    Omnigent session stays the same.

    :param bridge_dir: Native Codex bridge directory.
    :param thread_id: New Codex thread id, e.g. ``"thread_abc123"``.
    :param active_turn_id: Active turn id for the new thread, e.g.
        ``"turn_abc123"``, or ``None`` when no turn is running yet.
    :returns: None.
    """
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None:
            return
        _write_bridge_state_unlocked(
            bridge_dir,
            replace(
                state,
                thread_id=thread_id,
                active_turn_id=active_turn_id,
                last_terminal_turn_id=(
                    state.last_terminal_turn_id if state.thread_id == thread_id else None
                ),
                last_terminal_outcome=(
                    state.last_terminal_outcome if state.thread_id == thread_id else None
                ),
                cwd=state.cwd,
                active_turn_revision=state.active_turn_revision + 1,
            ),
        )


def clear_active_turn_id_if_matches(
    bridge_dir: Path,
    completed_turn_id: str | None,
    *,
    on_cleared: Callable[[], None] | None = None,
    terminal_outcome: str | None = None,
) -> bool:
    """
    Clear the active Codex turn id if a terminal event matches it.

    Terminal Codex notifications can race with a newer ``turn/started``
    notification under rapid web sends. A stale terminal event must not
    erase the newer active turn id, or later web messages stop steering
    the running native Codex turn.

    A terminal event without a turn id is ambiguous: it cannot be
    correlated to the active turn, so when a turn is live it is ignored
    rather than clearing the turn. Clearing it would post a premature
    ``idle`` to the session and hide the "working" spinner while Codex is
    still mid-turn. (Codex includes a turn id on real terminal events;
    the id-less shape is a legacy/malformed edge case.)

    :param bridge_dir: Native Codex bridge directory.
    :param completed_turn_id: Completed or failed turn id, e.g.
        ``"turn_abc123"``. ``None`` means Codex did not include an id;
        if a turn is live it is left intact (returns ``False``), and if
        no turn is live the call is a no-op (returns ``True``).
    :param on_cleared: Optional callback invoked while the state lock is
        still held, only when the turn is cleared (or no state exists).
        Running it under the lock serializes a dependent side effect (such
        as posting ``idle``) with a concurrent ``turn/started`` update, so a
        turn that starts right after the clear cannot be masked by it. The
        lock is a non-reentrant ``flock``, so the callback must be quick and
        must not call any bridge-state function (doing so self-deadlocks). If it
        raises, the exception is caught and logged: the clear is already
        written, so a retry would not re-run the callback.
    :returns: ``True`` when bridge state was cleared or did not exist,
        ``False`` when a stale or ambiguous terminal event was ignored.
    """

    def _run_on_cleared() -> None:
        if on_cleared is None:
            return
        try:
            on_cleared()
        except Exception:
            _logger.warning(
                "Codex-native cleared-turn callback raised for %s", bridge_dir, exc_info=True
            )

    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None:
            _run_on_cleared()
            return True
        if completed_turn_id is None:
            # No-id terminal mid-turn is ambiguous — ignore (clearing posts a premature idle).
            if state.active_turn_id is not None:
                return False
        elif state.active_turn_id != completed_turn_id and not (
            state.active_turn_id is None and state.active_shell_turn_id == completed_turn_id
        ):
            return False
        _write_bridge_state_unlocked(
            bridge_dir,
            replace(
                state,
                active_turn_id=None,
                active_shell_turn_id=None,
                active_turn_revision=state.active_turn_revision + 1,
                last_terminal_turn_id=completed_turn_id,
                last_terminal_outcome=terminal_outcome,
            ),
        )
        _run_on_cleared()
        return True


def record_failed_turn(
    bridge_dir: Path, turn_id: str, thread_id: str | None
) -> tuple[bool, CodexNativeBridgeState | None]:
    """
    Record a turn Codex failed outside a terminal turn event as the bridge's terminal turn.

    Clears the matching active (or shell) turn and bumps the revision the server's terminal
    fence orders by. A failure of another turn on the bridge's idle thread (a missed start or
    a late error) changes nothing: it may predate a newer recorded terminal.

    :param bridge_dir: Native Codex bridge directory.
    :param turn_id: Failed Codex turn id, e.g. ``"turn_abc123"``.
    :param thread_id: Thread the failure names, e.g. ``"thread_123"``, or ``None``.
    :returns: ``(True, state)`` with the state naming the failed terminal; ``(True, None)``
        when no bridge state exists or the failure belongs to the idle thread unrecorded;
        ``(False, None)`` when another turn is live or the thread differs.
    """
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None:
            return True, None
        if state.active_turn_id == turn_id or (
            state.active_turn_id is None and state.active_shell_turn_id == turn_id
        ):
            updated = replace(
                state,
                active_turn_id=None,
                active_shell_turn_id=None,
                active_turn_revision=state.active_turn_revision + 1,
                last_terminal_turn_id=turn_id,
                last_terminal_outcome="failed",
            )
            _write_bridge_state_unlocked(bridge_dir, updated)
            return True, updated
        if state.active_turn_id is not None or thread_id != state.thread_id:
            return False, None
        if state.last_terminal_turn_id == turn_id and state.last_terminal_outcome == "failed":
            return True, state
        return True, None


def record_resumed_terminal(
    bridge_dir: Path,
    observed: CodexNativeBridgeState,
    turn_ids: list[str],
    outcome: str,
    *,
    on_cold_retry: Callable[[int], None] | None = None,
) -> CodexNativeBridgeState | None:
    """Bind a resume terminal or return the unchanged bridge for a cold retry.

    If supplied, on_cold_retry receives the original terminal revision under the lock.
    """
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is None or state != observed or not turn_ids:
            return None
        turn_id = turn_ids[-1]
        if state.active_turn_id not in {None, turn_id}:
            return None
        if (
            state.active_turn_id is None
            and state.last_terminal_turn_id is not None
            and state.last_terminal_turn_id not in turn_ids
        ):
            return None
        if state.active_turn_id is None and state.last_terminal_turn_id == turn_id:
            return state if state.last_terminal_outcome == outcome else None
        if state.active_turn_id is None and state.last_terminal_turn_id is None:
            floor = _read_cleared_turn_revision(bridge_dir, state.session_id)
            if floor.turn_id == turn_id:
                if floor.outcome != outcome:
                    return None
                if on_cold_retry is not None:
                    on_cold_retry(floor.terminal_revision)
                return state
        updated = replace(
            state,
            active_turn_id=None,
            active_shell_turn_id=None,
            active_turn_revision=state.active_turn_revision + 1,
            last_terminal_turn_id=turn_id,
            last_terminal_outcome=outcome,
        )
        _write_bridge_state_unlocked(bridge_dir, updated)
        return updated


def set_helper_stop_pending(bridge_dir: Path, pending: bool) -> None:
    """Keep revocation outstanding across runner and forwarder reconnects."""
    with _bridge_state_lock(bridge_dir):
        state = read_bridge_state(bridge_dir)
        if state is not None:
            _write_bridge_state_unlocked(bridge_dir, replace(state, helper_stop_pending=pending))


def clear_active_child_turns(bridge_dir: Path) -> None:
    """Retire helper inventory after its backend is released or revocation finishes."""
    with _bridge_state_lock(bridge_dir, _ACTIVE_CHILD_TURNS_LOCK_FILE):
        _write_active_child_turns_unlocked(bridge_dir, {})
    set_helper_stop_pending(bridge_dir, False)


def read_active_child_turns(
    bridge_dir: Path, *, strict: bool = False
) -> dict[str, dict[str, str | None]]:
    """Read active child helper threads and their turn ids from the bridge directory."""
    if bridge_dir == Path():
        return {}
    path = bridge_dir / _ACTIVE_CHILD_TURNS_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        if strict:
            raise
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("Invalid Codex helper inventory")
        return {}
    result: dict[str, dict[str, str | None]] = {}
    for thread_id, info in raw.items():
        if not isinstance(thread_id, str) or not thread_id or not isinstance(info, dict):
            if strict:
                raise ValueError("Invalid Codex helper inventory entry")
            continue
        session_id = info.get("session_id")
        turn_id = info.get("turn_id")
        status = info.get("status")
        result[thread_id] = {
            "session_id": session_id if isinstance(session_id, str) and session_id else None,
            "turn_id": turn_id if isinstance(turn_id, str) and turn_id else None,
            "status": status if isinstance(status, str) and status else None,
        }
    return result


def _write_active_child_turns_unlocked(
    bridge_dir: Path, entries: Mapping[str, dict[str, str | None]]
) -> None:
    """Atomically write ``active_child_turns.json`` under the active-child-turns lock."""
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = bridge_dir / _ACTIVE_CHILD_TURNS_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_ACTIVE_CHILD_TURNS_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(entries), handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def update_active_child_turn(
    bridge_dir: Path,
    thread_id: str,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
    status: str | None = None,
) -> None:
    """Record or update an active child helper thread and turn in the bridge directory."""
    if not thread_id or bridge_dir == Path():
        return
    set_helper_stop_pending(bridge_dir, True)
    with _bridge_state_lock(bridge_dir, _ACTIVE_CHILD_TURNS_LOCK_FILE):
        entries = read_active_child_turns(bridge_dir)
        existing = entries.get(thread_id) or {}
        entries[thread_id] = {
            "session_id": session_id if session_id is not None else existing.get("session_id"),
            "turn_id": turn_id if turn_id is not None else existing.get("turn_id"),
            "status": status if status is not None else (existing.get("status") or "running"),
        }
        _write_active_child_turns_unlocked(bridge_dir, entries)


def clear_active_child_turn(
    bridge_dir: Path,
    thread_id: str,
    completed_turn_id: str | None = None,
) -> bool:
    """Remove a child helper thread from ``active_child_turns.json`` when its turn ends."""
    if not thread_id or bridge_dir == Path():
        return False
    with _bridge_state_lock(bridge_dir, _ACTIVE_CHILD_TURNS_LOCK_FILE):
        entries = read_active_child_turns(bridge_dir)
        existing = entries.get(thread_id)
        if existing is None:
            return False
        current_turn_id = existing.get("turn_id")
        if (
            completed_turn_id is not None
            and current_turn_id is not None
            and current_turn_id != completed_turn_id
        ):
            return False
        entries.pop(thread_id, None)
        _write_active_child_turns_unlocked(bridge_dir, entries)
    if not entries:
        set_helper_stop_pending(bridge_dir, False)
    return True
