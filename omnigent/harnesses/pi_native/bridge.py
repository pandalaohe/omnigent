"""Bridge utilities for native Pi TUI sessions."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.native import native_bridge_common
from omnigent.permission_tiers import PI_BUILTIN_TOOLS, PermissionTier, plan_visible_tool_names
from omnigent.permission_tiers.host import HOST_PERMISSION_STATE_FILE, read_host_permission_state
from omnigent.permission_tiers.pi_tools import pi_permission_control_path
from omnigent.tools.exposure import CORE_TOOLS
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

# Per-process tiebreaker for inbox ordering. The extension delivers inbox
# files in lexicographic filename order, so a high-resolution timestamp alone
# can still tie when two payloads are queued within the same nanosecond; the
# counter disambiguates them in enqueue order.
_ENQUEUE_SEQUENCE = itertools.count()

PI_NATIVE_BRIDGE_DIR_ENV_VAR = "HARNESS_PI_NATIVE_BRIDGE_DIR"
PI_NATIVE_REQUEST_SESSION_ID_ENV_VAR = "HARNESS_PI_NATIVE_REQUEST_SESSION_ID"
PI_NATIVE_CONFIG_ENV_VAR = "OMNIGENT_PI_NATIVE_CONFIG"

#: Env var naming credential variables to strip from the Pi terminal
#: (comma-separated). Pi activates a built-in provider's whole catalog on the
#: mere presence of its credential (any value); managed deployments that export
#: dummy tokens for other harnesses (e.g. ``ANTHROPIC_AUTH_TOKEN`` for
#: claude-code against a gateway) would otherwise see Pi's picker flooded with
#: built-in entries that bypass the managed provider. Pi's own auth rides the
#: managed models.json ``apiKey``, so it needs no credential env. Operator-
#: declared (not a code constant) because the deployment knows which credential
#: vars it projects; unset means no scrubbing.
PI_NATIVE_ENV_UNSET_ENV_VAR = "OMNIGENT_PI_ENV_UNSET"


def pi_native_env_unset(environ: Mapping[str, str]) -> list[str]:
    """Parse the Pi terminal credential-env denylist.

    :param environ: The environment mapping to read
        :data:`PI_NATIVE_ENV_UNSET_ENV_VAR` from (``os.environ`` at call sites,
        a dict in tests).
    :returns: Sorted, deduplicated variable names to pop from the Pi terminal
        env; empty when the var is unset or blank.
    """
    raw = environ.get(PI_NATIVE_ENV_UNSET_ENV_VAR, "")
    return sorted({name.strip() for name in raw.split(",") if name.strip()})


_BRIDGE_ROOT = native_bridge_common.native_bridge_data_dir() / "pi-native"
_CONFIG_FILE = "config.json"
_EXTENSION_FILE = "omnigent_pi_native_extension.js"
_EXTENSION_PACKAGE = "omnigent.resources.pi_native"
_INBOX_DIR = "inbox"
_STEER_ACKS_DIR = "steer_acks"
_STEER_ACK_FILENAME_RE = re.compile(r"^steer_[0-9a-f]{32}\.json$")
STEER_ACK_TIMEOUT_S = 5.0
# Written by the extension once ``session_start`` has armed the inbox poller.
_INPUT_READY_FILE = "input_ready"
_SESSIONS_DIR = "sessions"
PERMISSION_INSTALLATION_FILE = "permission_installation.json"
PERMISSION_EXPECTED_FILE = "permission_expected.json"
PERMISSION_ACK_FILE = "permission_ack.json"
PERMISSION_SWITCH_ACK_TIMEOUT_S = 5.0
PERMISSION_TOOLS_FILE = "permission_tools.json"
TERMINAL_ACCESS_FILE = "terminal_access.json"
PI_PERMISSION_INSTALLATION_FIELDS = frozenset(
    {
        HOST_PERMISSION_STATE_FILE,
        PERMISSION_EXPECTED_FILE,
        PERMISSION_INSTALLATION_FILE,
        "version",
        "installation_id",
        "session_id",
        "harness",
        "extension_sha256",
        "tier",
        "revision",
        "tools_verified",
        "active_tools",
        "extension_path",
        "extension_file_sha256",
    }
)


def bridge_root() -> Path:
    """Return the root directory used for native Pi bridge files."""
    return _BRIDGE_ROOT


def bridge_dir_for_session_id(session_id: str) -> Path:
    """
    Return the bridge directory for a native Pi session.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: Absolute bridge directory under ``~/.omnigent/pi-native``.
    """
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def prepare_bridge_dir(session_id: str) -> Path:
    """
    Create the bridge directory and inbox for *session_id*.

    :param session_id: Omnigent conversation id.
    :returns: Prepared bridge directory.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bridge_dir, 0o700)
        (bridge_dir / _INBOX_DIR).mkdir(mode=0o700, exist_ok=True)
        (bridge_dir / _SESSIONS_DIR).mkdir(mode=0o700, exist_ok=True)
        # Owner-pid marker for the periodic dead-owner prune; refreshed every
        # turn so it always names the current runner. See native_bridge_common.
        native_bridge_common.write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs() -> int:
    """
    Remove pi-native bridge dirs whose owner process is provably dead and whose
    newest file is at least 70 days old.

    Runner death is a normal resume boundary. Keep the native session JSONL
    through restarts so Pi retains provider usage and compaction history.
    Explicit session deletion still removes the bridge immediately.

    :returns: The number of orphaned bridge dirs removed.
    """

    def history_expired(bridge_dir: Path) -> bool:
        sessions = bridge_dir / _SESSIONS_DIR
        try:
            if sessions.is_symlink() or (sessions.exists() and not sessions.is_dir()):
                return False
        except OSError:
            return False
        return native_bridge_common.orphan_retention_expired(bridge_dir)

    return native_bridge_common.prune_orphaned_dirs(bridge_root(), should_prune=history_expired)


def clear_inbox(bridge_dir: Path) -> None:
    """
    Drop leftover inbox payloads from a previous Pi process.

    A freshly launched Pi process has an empty in-memory dedup set, so any
    payload a prior process left undelivered would replay into it. Call on
    terminal (re)launch — mirroring codex-native's ``clear_bridge_state``.
    Best-effort: a concurrent drain removing a file first is benign.

    :param bridge_dir: The session's prepared bridge directory.
    :returns: None.
    """
    inbox = bridge_dir / _INBOX_DIR
    if not inbox.is_symlink() and inbox.is_dir():
        for entry in inbox.iterdir():
            if not entry.is_symlink() and entry.is_file():
                with contextlib.suppress(OSError):
                    entry.unlink()
    if _supports_dir_fd():
        steer_acks_fd = _open_verified_steer_acks_dirfd(bridge_dir)
        if steer_acks_fd is not None:
            try:
                for name in os.listdir(steer_acks_fd):
                    if not _STEER_ACK_FILENAME_RE.fullmatch(name):
                        continue
                    try:
                        st = os.lstat(name, dir_fd=steer_acks_fd)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode):
                        with contextlib.suppress(OSError):
                            os.unlink(name, dir_fd=steer_acks_fd)
            except OSError:
                pass
            finally:
                os.close(steer_acks_fd)
    else:
        steer_acks = _verified_steer_acks_dir(bridge_dir)
        if steer_acks is not None:
            for entry in steer_acks.iterdir():
                if (
                    not entry.is_symlink()
                    and _STEER_ACK_FILENAME_RE.fullmatch(entry.name)
                    and entry.is_file()
                ):
                    with contextlib.suppress(OSError):
                        entry.unlink()


def build_pi_native_spawn_env(conversation_id: str) -> dict[str, str]:
    """
    Build spawn env for the ``pi-native`` harness process.

    :param conversation_id: Omnigent conversation id.
    :returns: Environment variables needed by the Pi-native harness executor.
    """
    return {
        PI_NATIVE_BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_session_id(conversation_id)),
        PI_NATIVE_REQUEST_SESSION_ID_ENV_VAR: conversation_id,
    }


def pi_session_dir(bridge_dir: Path) -> Path:
    """
    Return the Pi session directory under *bridge_dir*.

    :param bridge_dir: Prepared Pi bridge directory.
    :returns: Directory passed to ``pi --session-dir``.
    """
    path = bridge_dir / _SESSIONS_DIR
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def extension_path(bridge_dir: Path) -> Path:
    """Return the generated Pi extension path for *bridge_dir*."""
    return bridge_dir / _EXTENSION_FILE


def config_path(bridge_dir: Path) -> Path:
    """Return the generated Pi extension config path for *bridge_dir*."""
    return bridge_dir / _CONFIG_FILE


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: the extension is polling its inbox.

    :param session_id: Omnigent conversation id (unused; the marker lives in
        the terminal's own bridge directory).
    :param instance: The live Pi terminal; its extension config env var
        locates the bridge directory.
    :returns: Whether this launch's extension wrote the input-ready marker.
    """
    del session_id
    config = instance.env.get(PI_NATIVE_CONFIG_ENV_VAR)
    return bool(config) and (Path(config).parent / _INPUT_READY_FILE).is_file()


def enqueue_user_message(bridge_dir: Path, content: str, *, deliver_as: str | None = None) -> str:
    """
    Queue a web-originated user message for the resident Pi extension.

    The extension polls ``inbox/*.json`` and deletes each file after
    handing it to ``pi.sendUserMessage``. Writing through a temporary file
    plus atomic rename keeps the poller from reading partial JSON.

    :param bridge_dir: Native Pi bridge directory.
    :param content: Plain text user message.
    :param deliver_as: Optional explicit Pi delivery mode (``"steer"`` or
        ``"followUp"``). Omitted lets the extension choose from live turn state.
    :returns: Opaque message id.
    """
    message_id = f"msg_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": message_id,
        "type": "user_message",
        "content": content,
        "created_at": time.time(),
    }
    if deliver_as in ("steer", "followUp"):
        payload["deliverAs"] = deliver_as
    _enqueue_payload(bridge_dir, message_id, payload)
    return message_id


@dataclass(frozen=True)
class PiStrictSteerResult:
    """Outcome of a strict steer round-trip with the resident Pi extension."""

    accepted: bool | None
    reason: str | None = None
    detail: str | None = None


def enqueue_strict_steer_message(
    bridge_dir: Path,
    content: str,
    *,
    expected_turn_id: str | None = None,
) -> tuple[str, Path]:
    """Queue a point-in-time strict steer payload and return ``(message_id, inbox_path)``."""
    message_id = f"steer_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": message_id,
        "type": "user_message",
        "content": content,
        "deliverAs": "steer",
        "strictSteer": True,
        "created_at": time.time(),
    }
    if expected_turn_id:
        payload["expectedTurnId"] = expected_turn_id
    inbox_path = _enqueue_payload(bridge_dir, message_id, payload)
    return message_id, inbox_path


def _supports_dir_fd() -> bool:
    return bool(
        getattr(os, "O_DIRECTORY", 0)
        and getattr(os, "O_NOFOLLOW", 0)
        and os.open in os.supports_dir_fd
    )


def _open_verified_steer_acks_dirfd(bridge_dir: Path) -> int | None:
    """Open ``bridge_dir/steer_acks`` with ``O_DIRECTORY | O_NOFOLLOW`` on POSIX."""
    if not _supports_dir_fd():
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        bridge_fd = os.open(bridge_dir, flags)
    except OSError:
        return None
    try:
        return os.open(_STEER_ACKS_DIR, flags, dir_fd=bridge_fd)
    except OSError:
        return None
    finally:
        os.close(bridge_fd)


def _verified_steer_acks_dir(bridge_dir: Path) -> Path | None:
    """Return ``bridge_dir/steer_acks`` only when it is a verified non-symlink directory."""
    if bridge_dir.is_symlink() or not bridge_dir.is_dir():
        return None
    ack_dir = bridge_dir / _STEER_ACKS_DIR
    try:
        st = os.lstat(ack_dir)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    try:
        if ack_dir.resolve(strict=True).parent != bridge_dir.resolve(strict=True):
            return None
    except OSError:
        return None
    return ack_dir


def _read_steer_ack(bridge_dir: Path, message_id: str) -> PiStrictSteerResult | None:
    filename = f"{message_id}.json"
    if not _STEER_ACK_FILENAME_RE.fullmatch(filename):
        return None
    raw: str
    if _supports_dir_fd():
        dir_fd = _open_verified_steer_acks_dirfd(bridge_dir)
        if dir_fd is None:
            return None
        try:
            open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                file_fd = os.open(filename, open_flags, dir_fd=dir_fd)
            except OSError:
                return None
            try:
                if not stat.S_ISREG(os.fstat(file_fd).st_mode):
                    os.close(file_fd)
                    return None
                with os.fdopen(file_fd, "r", encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError:
                return None
            with contextlib.suppress(OSError):
                os.unlink(filename, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:
        ack_dir = _verified_steer_acks_dir(bridge_dir)
        if ack_dir is None:
            return None
        ack_path = ack_dir / filename
        try:
            st = os.lstat(ack_path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        try:
            if ack_path.resolve(strict=True).parent != ack_dir.resolve(strict=True):
                return None
            raw = ack_path.read_text(encoding="utf-8")
        except OSError:
            return None
        with contextlib.suppress(OSError):
            ack_path.unlink()
    try:
        ack = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(ack, dict) or ack.get("id") != message_id:
        return None
    if ack.get("ok") is True:
        return PiStrictSteerResult(accepted=True)
    reason = ack.get("reason")
    detail = ack.get("detail")
    return PiStrictSteerResult(
        accepted=False,
        reason=reason if isinstance(reason, str) and reason else "steer_rejected",
        detail=detail if isinstance(detail, str) and detail else "Pi refused mid-turn steering.",
    )


async def await_steer_ack(
    bridge_dir: Path,
    message_id: str,
    inbox_path: Path,
    *,
    timeout_s: float | None = None,
) -> PiStrictSteerResult:
    """Wait for the Pi extension's synchronous strict-steer acknowledgement."""
    effective_timeout = STEER_ACK_TIMEOUT_S if timeout_s is None else timeout_s
    clock = asyncio.get_running_loop().time
    deadline = clock() + max(0.0, effective_timeout)
    while True:
        result = _read_steer_ack(bridge_dir, message_id)
        if result is not None:
            return result
        if clock() >= deadline:
            break
        await asyncio.sleep(0.025)
    # Timeout: unlink races atomically against the extension's rename-to-claimed
    # step. Winning unlink proves the extension never claimed or sent the steer;
    # FileNotFoundError means the extension claimed it (wait briefly for its ack).
    try:
        inbox_path.unlink()
    except FileNotFoundError:
        grace_deadline = clock() + 0.25
        while True:
            late = _read_steer_ack(bridge_dir, message_id)
            if late is not None:
                return late
            if clock() >= grace_deadline:
                break
            await asyncio.sleep(0.025)
        return PiStrictSteerResult(
            accepted=None,
            reason="native_input_delivery_uncertain",
            detail="Pi extension consumed the steering message without confirmation.",
        )
    except OSError:
        return PiStrictSteerResult(
            accepted=None,
            reason="native_input_delivery_uncertain",
            detail="Could not verify whether Pi consumed the steering message.",
        )
    return PiStrictSteerResult(
        accepted=False,
        reason="steer_timeout",
        detail="Pi extension did not acknowledge steering before timeout.",
    )


def enqueue_interrupt(bridge_dir: Path) -> str:
    """
    Queue a UI-originated interrupt for the resident Pi extension.

    Pi-native turns run inside the already-open TUI process, so the runner
    cannot cancel them by cancelling its short-lived harness task. The
    extension consumes this inbox payload and calls Pi's active
    ``ExtensionContext.abort()``.

    :param bridge_dir: Native Pi bridge directory.
    :returns: Opaque interrupt id.
    """
    interrupt_id = f"interrupt_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": interrupt_id,
        "type": "interrupt",
        "created_at": time.time(),
    }
    _enqueue_payload(bridge_dir, interrupt_id, payload)
    return interrupt_id


def enqueue_compact(bridge_dir: Path, custom_instructions: str | None = None) -> str:
    """
    Queue a UI-originated ``/compact`` for the resident Pi extension.

    Pi owns its own context window inside the already-open TUI process, so
    explicit compaction must run there rather than as AP-side compaction
    (which would only summarise the transcript mirror and desync the two
    context windows). Mirrors :func:`enqueue_interrupt`: the extension
    consumes this inbox payload in the Pi process and calls Pi's active
    ``ExtensionContext.compact()`` (see ``docs/compaction.md`` / ``ctx.compact``
    in the pi-coding-agent extension API), which summarises older context and
    appends a ``CompactionEntry`` to the Pi session.

    :param bridge_dir: Native Pi bridge directory.
    :param custom_instructions: Optional text passed to Pi's
        ``compact({customInstructions})`` to focus the summary. Empty/blank
        values are dropped so the extension uses Pi's default summarisation.
    :returns: Opaque compact id.
    """
    compact_id = f"compact_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": compact_id,
        "type": "compact",
        "created_at": time.time(),
    }
    if isinstance(custom_instructions, str) and custom_instructions.strip():
        payload["custom_instructions"] = custom_instructions
    _enqueue_payload(bridge_dir, compact_id, payload)
    return compact_id


def enqueue_thinking_level_change(bridge_dir: Path, level: str) -> str:
    """Queue a UI-originated thinking-level switch for the resident Pi extension.

    The extension consumes this inbox payload and calls Pi's
    ``setThinkingLevel``, taking effect immediately without a restart.

    :param bridge_dir: Native Pi bridge directory.
    :param level: Pi thinking level, e.g. ``"high"`` or ``"off"``. Must be in
        Pi vocabulary — translate canonical ``"none"`` to ``"off"`` and
        ``"ultra"`` to ``"max"`` before calling.
    :returns: Opaque change id.
    """
    change_id = f"thinking_level_change_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": change_id,
        "type": "thinking_level_change",
        "thinkingLevel": level,
        "created_at": time.time(),
    }
    _enqueue_payload(bridge_dir, change_id, payload)
    return change_id


def enqueue_model_change(
    bridge_dir: Path, model: str, *, thinking_level: str | None = None
) -> str:
    """
    Queue a UI-originated model switch for the resident Pi extension.

    Pi owns the active model inside the already-open TUI process, so a
    web-picked model must be applied there rather than at the next spawn's
    ``--model`` arg (which would only take effect on relaunch). Mirrors
    :func:`enqueue_compact`: the extension consumes this inbox payload in the
    Pi process, resolves *model* against ``ctx.modelRegistry`` and calls Pi's
    ``setModel`` — taking effect immediately, no ``/reload`` required.

    :param bridge_dir: Native Pi bridge directory.
    :param model: Model id to switch to, e.g.
        ``"databricks-claude-sonnet-4-6"``.
    :param thinking_level: Explicit session effort to apply after the model switch.
    :returns: Opaque model-change id.
    """
    model_change_id = f"model_change_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": model_change_id,
        "type": "model_change",
        "model": model,
        "created_at": time.time(),
    }
    if thinking_level is not None:
        payload["thinkingLevel"] = thinking_level
    _enqueue_payload(bridge_dir, model_change_id, payload)
    return model_change_id


def _enqueue_payload(bridge_dir: Path, item_id: str, payload: _JsonObject) -> Path:
    inbox = bridge_dir / _INBOX_DIR
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Order-preserving filename. The extension polls ``inbox/*.json`` and
    # delivers them in lexicographic order, but ``item_id`` is a random uuid
    # with no time ordering — and an ``interrupt_`` id sorts before a ``msg_``
    # id regardless of which was queued first. Prefix with a zero-padded
    # nanosecond timestamp plus a per-process counter so the on-disk sort
    # matches enqueue order. The payload's ``id`` (used by the extension for
    # dedup) stays ``item_id``; only the filename carries the ordinal.
    ordinal = f"{time.time_ns():020d}_{next(_ENQUEUE_SEQUENCE):08d}"
    file_stem = f"{ordinal}_{item_id}"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{file_stem}.", suffix=".tmp", dir=str(inbox))
    final_path = inbox / f"{file_stem}.json"
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, final_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return final_path


def write_terminal_access_state(bridge_dir: Path, *, allow_terminals: bool) -> None:
    """Atomically write the per-agent terminal access flag for a native Pi session."""
    if not bridge_dir.is_dir():
        return
    _atomic_json(
        bridge_dir / TERMINAL_ACCESS_FILE,
        {"allow_terminals": bool(allow_terminals)},
    )


def sync_terminal_access_state(session_id: str, *, allow_terminals: bool) -> None:
    """Update a live Pi session's bridge terminal-access flag if its bridge dir exists."""
    write_terminal_access_state(
        bridge_dir_for_session_id(session_id),
        allow_terminals=allow_terminals,
    )


_PI_FLAG_TAKES_VALUE = frozenset(
    {
        "--mode",
        "--provider",
        "--model",
        "--api-key",
        "--system-prompt",
        "--append-system-prompt",
        "--name",
        "-n",
        "--session",
        "--session-id",
        "--fork",
        "--session-dir",
        "--agent-dir",
        "--models",
        "--tools",
        "-t",
        "--exclude-tools",
        "-xt",
        "--thinking",
        "--export",
        "--extension",
        "-e",
        "--skill",
        "--prompt-template",
        "--theme",
        "--use-theme",
        "--tui-mode",
    }
)
_PI_FLAG_OPTIONAL_VALUE = frozenset({"--print", "-p", "--list-models"})
_PI_FLAG_BOOLEAN = frozenset(
    {
        "--help",
        "-h",
        "--version",
        "-v",
        "--continue",
        "-c",
        "--resume",
        "-r",
        "--no-session",
        "--no-tools",
        "-nt",
        "--no-builtin-tools",
        "-nbt",
        "--no-extensions",
        "-ne",
        "--no-mcp",
        "--no-skills",
        "-ns",
        "--no-prompt-templates",
        "-np",
        "--no-themes",
        "--no-context-files",
        "-nc",
        "--verbose",
        "--approve",
        "-a",
        "--no-approve",
        "-na",
        "--offline",
    }
)


@dataclass(frozen=True)
class PiToolSearchLaunchPlan:
    """Coordinated Pi launch argv decisions paired with tool-deferral registration."""

    user_args: tuple[str, ...]
    defer_non_core: bool
    add_tool_search_flag: bool
    add_builtin_extension: bool


def plan_pi_tool_search_launch(
    user_args: Sequence[str],
    *,
    deferred_capable: bool,
    has_base_no_tools: bool = False,
) -> PiToolSearchLaunchPlan:
    """Derive argv and deferred-registration state from ONE effective selection.

    Parses Pi CLI flag/value pairs cleanly up to ``--`` so values after
    flags (or positional args) are never misread as ``-e`` / ``-ne`` /
    ``--tools``. Disabling ``tool_search`` via ``--no-tools``/``-nt``,
    ``--exclude-tools``/``-xt``, or ``--tools ...,-tool_search`` falls back
    to the legacy eager path with original argv untouched.
    """
    raw_args = tuple(user_args)
    if not deferred_capable:
        return PiToolSearchLaunchPlan(
            user_args=raw_args,
            defer_non_core=False,
            add_tool_search_flag=False,
            add_builtin_extension=False,
        )

    merged = list(raw_args)
    has_no_extensions = False
    has_no_tools = False
    last_tools_arg_index: int | None = None
    excluded_tools: set[str] = set()
    builtin_ext_pair_indices: list[tuple[int, int]] = []

    index = 0
    tools_flag_count = 0
    no_tools_count = 0
    while index < len(merged):
        arg = merged[index]
        if arg == "--":
            break
        if arg.startswith(
            (
                "--tools=",
                "-t=",
                "--exclude-tools=",
                "-xt=",
                "--extension=",
                "-e=",
                "--no-tools=",
                "-nt=",
                "--no-extensions=",
                "-ne=",
            )
        ):
            return PiToolSearchLaunchPlan(
                user_args=raw_args,
                defer_non_core=False,
                add_tool_search_flag=False,
                add_builtin_extension=False,
            )
        if arg in _PI_FLAG_TAKES_VALUE:
            if index + 1 >= len(merged):
                if arg in ("--extension", "-e", "--tools", "-t", "--exclude-tools", "-xt"):
                    return PiToolSearchLaunchPlan(
                        user_args=raw_args,
                        defer_non_core=False,
                        add_tool_search_flag=False,
                        add_builtin_extension=False,
                    )
                break
            value = merged[index + 1]
            if arg in ("--extension", "-e") and value == "builtin:tool-search":
                builtin_ext_pair_indices.append((index, index + 1))
            elif arg in ("--tools", "-t"):
                tools_flag_count += 1
                if tools_flag_count > 1 or (has_base_no_tools and tools_flag_count >= 1):
                    return PiToolSearchLaunchPlan(
                        user_args=raw_args,
                        defer_non_core=False,
                        add_tool_search_flag=False,
                        add_builtin_extension=False,
                    )
                last_tools_arg_index = index + 1
            elif arg in ("--exclude-tools", "-xt"):
                excluded_tools.update(item.strip() for item in value.split(",") if item.strip())
            index += 2
            continue
        if arg in ("--no-extensions", "-ne"):
            has_no_extensions = True
        elif arg in ("--no-tools", "-nt"):
            has_no_tools = True
            no_tools_count += 1
        elif arg in _PI_FLAG_OPTIONAL_VALUE or (
            arg.startswith("--") and "=" not in arg and arg not in _PI_FLAG_BOOLEAN
        ):
            if (
                index + 1 < len(merged)
                and not merged[index + 1].startswith("-")
                and not merged[index + 1].startswith("@")
            ):
                index += 2
                continue
        index += 1

    del has_no_extensions
    if "tool_search" in excluded_tools:
        return PiToolSearchLaunchPlan(
            user_args=raw_args,
            defer_non_core=False,
            add_tool_search_flag=False,
            add_builtin_extension=False,
        )
    if (has_base_no_tools and no_tools_count > 1) or (not has_base_no_tools and has_no_tools):
        return PiToolSearchLaunchPlan(
            user_args=raw_args,
            defer_non_core=False,
            add_tool_search_flag=False,
            add_builtin_extension=False,
        )

    add_tool_search_flag = False
    if last_tools_arg_index is not None:
        entries = [
            item.strip() for item in merged[last_tools_arg_index].split(",") if item.strip()
        ]
        if not entries:
            return PiToolSearchLaunchPlan(
                user_args=raw_args,
                defer_non_core=False,
                add_tool_search_flag=False,
                add_builtin_extension=False,
            )
        is_modifier_list = any(item.startswith(("+", "-")) for item in entries)
        matching = [item for item in entries if item.lstrip("+-") == "tool_search"]
        if matching and matching[-1].startswith("-"):
            return PiToolSearchLaunchPlan(
                user_args=raw_args,
                defer_non_core=False,
                add_tool_search_flag=False,
                add_builtin_extension=False,
            )
        if not matching:
            entries.append("+tool_search" if is_modifier_list else "tool_search")
            merged[last_tools_arg_index] = ",".join(entries)
    else:
        add_tool_search_flag = not has_base_no_tools

    add_builtin_extension = True
    if builtin_ext_pair_indices:
        drop_indices = {idx for pair in builtin_ext_pair_indices for idx in pair}
        merged = [item for idx, item in enumerate(merged) if idx not in drop_indices]

    return PiToolSearchLaunchPlan(
        user_args=tuple(merged),
        defer_non_core=True,
        add_tool_search_flag=add_tool_search_flag,
        add_builtin_extension=add_builtin_extension,
    )


def pi_has_deferred_tools(tool_names: Iterable[object]) -> bool:
    """Return ``True`` when *tool_names* contains any non-core, non-builtin tool."""
    return any(
        isinstance(name, str)
        and bool(name)
        and name not in CORE_TOOLS
        and name not in PI_BUILTIN_TOOLS
        for name in tool_names
    )


def write_extension_files(
    bridge_dir: Path,
    *,
    session_id: str,
    server_url: str,
    conversation_url: str,
    auth_headers: dict[str, str] | None = None,
    tools: list[_JsonObject] | None = None,
    startup_instructions: str | None = None,
    usage_baseline: dict[str, int | float] | None = None,
    allow_terminals: bool = True,
    deferred_exposure: bool = False,
) -> tuple[Path, Path]:
    """
    Write the Pi extension and config used by a native Pi terminal.

    :param bridge_dir: Prepared bridge directory.
    :param session_id: Omnigent conversation id.
    :param server_url: Omnigent server base URL.
    :param conversation_url: Human-facing web conversation URL.
    :param auth_headers: HTTP headers the extension should use when posting
        terminal-originated events back to Omnigent.
    :param tools: Flat Omnigent tool schemas
        (``[{"name", "description", "parameters"}]``) the extension should
        register via ``pi.registerTool``. Each tool's ``execute`` round-trips
        the call through ``POST /v1/sessions/{id}/mcp`` (the same MCP proxy the
        runner uses), so the Pi agent can invoke Omnigent ``sys_*`` tools with
        centralized server-side policy enforcement. ``None``/empty registers no
        tools (Pi falls back to its own built-in tool surface only).
    :param startup_instructions: Composed session instructions appended to
        Pi's native system prompt at every agent start.
    :param usage_baseline: Server-recorded own-session cumulative usage,
        excluding child sessions; ``None`` retains local-only restoration.
    :param deferred_exposure: Enable ``exposure: "deferred"`` for non-core
        Omnigent tools and add ``tool_search`` to ``planVisibleTools`` when
        any non-core bridged tools are present.
    :returns: ``(extension_path, config_path)``.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tool_names: list[str] = []
    for tool in tools or []:
        raw_name = tool.get("name")
        if isinstance(raw_name, str) and raw_name:
            tool_names.append(raw_name)
    defer_non_core = bool(deferred_exposure and pi_has_deferred_tools(tool_names))
    plan_candidates = [
        "read",
        "grep",
        "find",
        "ls",
        "manage_todo_list",
        *(["tool_search"] if defer_non_core else ()),
        *tool_names,
    ]
    payload: _JsonObject = {
        "sessionId": session_id,
        "serverUrl": server_url.rstrip("/"),
        "conversationUrl": conversation_url,
        "bridgeDir": str(bridge_dir),
        "autoRetryPython": sys.executable,
        "inboxDir": str(bridge_dir / _INBOX_DIR),
        "authHeaders": auth_headers or {},
        "tools": tools or [],
        "allowTerminals": bool(allow_terminals),
        "planVisibleTools": list(
            plan_visible_tool_names(plan_candidates, allow_builtin_tool_search=defer_non_core)
        ),
    }
    if defer_non_core:
        payload["deferNonCoreTools"] = True
        payload["coreTools"] = sorted(CORE_TOOLS)
    if startup_instructions and startup_instructions.strip():
        payload["startupInstructions"] = startup_instructions
    # A failed rotation can outlive its Pi process. Keep the successor identity
    # across relaunches so recovery cannot mint a second replacement.
    try:
        previous = json.loads(config_path(bridge_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if isinstance(previous, dict) and previous.get("sessionId") == session_id:
        source = previous.get("pendingRotationSource")
        successor = previous.get("pendingSuccessorId")
        if isinstance(source, str) and source:
            payload["pendingRotationSource"] = source
            if isinstance(successor, str) and successor:
                payload["pendingSuccessorId"] = successor
    if usage_baseline is not None:
        payload["usageBaseline"] = usage_baseline
    # A marker left by a previous Pi process would report this launch ready early.
    (bridge_dir / _INPUT_READY_FILE).unlink(missing_ok=True)
    source = _extension_source()
    _atomic_text(extension_path(bridge_dir), source)
    payload["permissionInstallationId"] = prepare_permission_installation(
        bridge_dir,
        session_id=session_id,
        harness="pi-native",
        extension=extension_path(bridge_dir),
        allow_builtin_tool_search=defer_non_core,
    )
    _atomic_json(config_path(bridge_dir), payload)
    write_terminal_access_state(bridge_dir, allow_terminals=allow_terminals)
    return extension_path(bridge_dir), config_path(bridge_dir)


def clear_pi_builtin_tool_search_allowance(bridge_dir: Path) -> None:
    """Clear any prior launch's ``allow_builtin_tool_search`` at launch start."""
    expected_path = bridge_dir / PERMISSION_EXPECTED_FILE
    try:
        if expected_path.is_symlink():
            expected_path.unlink(missing_ok=True)
            return
        raw = json.loads(expected_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError, TypeError):
        with contextlib.suppress(OSError):
            expected_path.unlink(missing_ok=True)
        return
    if not isinstance(raw, dict) or not raw.get("installation_id"):
        with contextlib.suppress(OSError):
            expected_path.unlink(missing_ok=True)
        return
    if "allow_builtin_tool_search" not in raw and "tool_search_installation_id" not in raw:
        return
    updated = dict(raw)
    updated["allow_builtin_tool_search"] = False
    updated.pop("tool_search_installation_id", None)
    _atomic_json(expected_path, updated)


def _expected_has_bound_tool_search(
    expected: Mapping[str, object],
    *,
    session_id: str | None = None,
    harness: str | None = None,
    installation_id: str | None = None,
) -> bool:
    """Validate that ``allow_builtin_tool_search`` is bound to a complete launch identity."""
    if expected.get("version") != 1 or expected.get("allow_builtin_tool_search") is not True:
        return False
    expected_id = expected.get("installation_id")
    if not isinstance(expected_id, str) or not expected_id:
        return False
    if expected.get("tool_search_installation_id") != expected_id:
        return False
    if installation_id is not None and expected_id != installation_id:
        return False
    expected_session = expected.get("session_id")
    if not isinstance(expected_session, str) or not expected_session:
        return False
    if session_id is not None and expected_session != session_id:
        return False
    expected_harness = expected.get("harness")
    if expected_harness not in ("pi", "pi-native"):
        return False
    if harness is not None and expected_harness != harness:
        return False
    raw_ext = expected.get("extension_path")
    raw_sha = expected.get("extension_sha256")
    return (
        isinstance(raw_ext, str)
        and bool(raw_ext)
        and isinstance(raw_sha, str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", raw_sha))
    )


def pi_builtin_tool_search_expected(
    bridge_dir: Path,
    *,
    session_id: str | None = None,
    harness: str | None = None,
    installation_id: str | None = None,
) -> bool:
    """Return ``True`` only when bound to this session's current launch identity."""
    expected_path = bridge_dir / PERMISSION_EXPECTED_FILE
    try:
        if expected_path.is_symlink():
            return False
        raw = json.loads(expected_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(raw, dict):
        return False
    if not _expected_has_bound_tool_search(
        raw,
        session_id=session_id,
        harness=harness,
        installation_id=installation_id,
    ):
        return False
    expected_id = str(raw["installation_id"])
    expected_session = str(raw["session_id"])
    expected_harness = str(raw["harness"])
    try:
        extension = Path(str(raw["extension_path"]))
        if not extension.is_file() or extension.is_symlink():
            return False
        if hashlib.sha256(extension.read_bytes()).hexdigest() != raw.get("extension_sha256"):
            return False
        installed_path = pi_permission_control_path(bridge_dir, PERMISSION_INSTALLATION_FILE, raw)
        if installed_path.is_symlink():
            return False
        if installed_path.exists():
            installed = json.loads(installed_path.read_text(encoding="utf-8"))
            if (
                not isinstance(installed, dict)
                or installed.get("installation_id") != expected_id
                or installed.get("session_id") != expected_session
                or installed.get("harness") != expected_harness
            ):
                return False
        if expected_harness == "pi-native":
            cfg_path = config_path(bridge_dir)
            if cfg_path.is_symlink():
                return False
            if cfg_path.exists():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if (
                    not isinstance(cfg, dict)
                    or cfg.get("sessionId") != expected_session
                    or cfg.get("permissionInstallationId") != expected_id
                ):
                    return False
    except (OSError, ValueError, TypeError):
        return False
    return True


def prepare_permission_installation(
    bridge_dir: Path,
    *,
    session_id: str,
    harness: str,
    extension: Path,
    allow_builtin_tool_search: bool = False,
) -> str:
    """Pin the exact extension file this launch must load before any turn."""
    if harness not in ("pi", "pi-native") or not session_id:
        raise ValueError("Invalid Pi permission installation")
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    installation_id = uuid.uuid4().hex
    (bridge_dir / PERMISSION_INSTALLATION_FILE).unlink(missing_ok=True)
    (bridge_dir / PERMISSION_ACK_FILE).unlink(missing_ok=True)
    (bridge_dir / PERMISSION_TOOLS_FILE).unlink(missing_ok=True)
    if harness == "pi":
        for name in (PERMISSION_INSTALLATION_FILE, PERMISSION_ACK_FILE, PERMISSION_TOOLS_FILE):
            Path(f"{extension}.{name}").unlink(missing_ok=True)
    expected: _JsonObject = {
        "version": 1,
        "installation_id": installation_id,
        "session_id": session_id,
        "harness": harness,
        "extension_path": str(extension),
        "extension_sha256": hashlib.sha256(extension.read_bytes()).hexdigest(),
        "tool_registry_version": 1,
        "allow_builtin_tool_search": bool(allow_builtin_tool_search),
        **({"tool_search_installation_id": installation_id} if allow_builtin_tool_search else {}),
    }
    _atomic_json(bridge_dir / PERMISSION_EXPECTED_FILE, expected)
    return installation_id


def verify_pi_permission_installation(bridge_dir: Path, tier: PermissionTier) -> bool:
    """Require a fresh extension hook and active-tool ACK for this launch."""
    return pi_permission_installation_failure(bridge_dir, tier) is None


def pi_permission_installation_failure(bridge_dir: Path, tier: PermissionTier) -> str | None:
    """Return the failed field name without exposing receipt values or paths."""
    try:
        state = read_host_permission_state(bridge_dir / HOST_PERMISSION_STATE_FILE)
    except (OSError, ValueError, TypeError):
        return HOST_PERMISSION_STATE_FILE
    if state.tier != tier:
        return "tier"
    return _pi_permission_installation_failure(
        bridge_dir, tier=tier, revision=state.revision, session_id=state.session_id
    )


def _pi_permission_installation_failure(
    bridge_dir: Path, *, tier: PermissionTier, revision: int, session_id: str
) -> str | None:
    receipts: list[dict[str, object]] = []
    for name in (PERMISSION_EXPECTED_FILE, PERMISSION_INSTALLATION_FILE):
        try:
            path = (
                pi_permission_control_path(bridge_dir, name, receipts[0])
                if receipts
                else bridge_dir / name
            )
            if path.is_symlink():
                return name
            receipt = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(receipt, dict):
                return name
            receipts.append(receipt)
        except (OSError, ValueError, TypeError):
            return name
    expected, installed = receipts
    for field in ("version", "installation_id", "session_id", "harness", "extension_sha256"):
        if installed.get(field) != expected.get(field):
            return field
    if expected.get("version") != 1:
        return "version"
    if expected.get("session_id") != session_id:
        return "session_id"
    if installed.get("tier") != tier:
        return "tier"
    if installed.get("revision") != revision:
        return "revision"
    if installed.get("tools_verified") is not True:
        return "tools_verified"
    active = installed.get("active_tools")
    if not isinstance(active, list) or not all(isinstance(name, str) for name in active):
        return "active_tools"
    allow_builtin_tool_search = _expected_has_bound_tool_search(
        expected,
        session_id=session_id,
        harness=str(expected.get("harness", "")),
        installation_id=str(expected.get("installation_id", "")),
    )
    if tier == "plan" and tuple(active) != plan_visible_tool_names(
        active, allow_builtin_tool_search=allow_builtin_tool_search
    ):
        return "active_tools"
    try:
        extension = Path(str(expected.get("extension_path", "")))
        if not extension.is_file() or extension.is_symlink():
            return "extension_path"
        if hashlib.sha256(extension.read_bytes()).hexdigest() != expected.get("extension_sha256"):
            return "extension_file_sha256"
    except (OSError, ValueError, TypeError, KeyError):
        return "extension_path"
    return None


def enqueue_permission_tier_change(
    bridge_dir: Path, *, target_tier: PermissionTier, expected_revision: int, transaction_id: str
) -> str:
    """Ask the resident Pi extension to update its model-visible tools."""
    change_id = f"permission_tier_change_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": change_id,
        "type": "permission_tier_change",
        "target_tier": target_tier,
        "expected_revision": expected_revision,
        "transaction_id": transaction_id,
    }
    _enqueue_payload(bridge_dir, change_id, payload)
    return change_id


def _pi_permission_ack_matches(
    ack: object,
    *,
    change_id: str,
    session_id: str,
    target_tier: PermissionTier,
    revision: int,
    result_revision: int,
    installation_id: str,
    allow_builtin_tool_search: bool = False,
) -> bool:
    if not isinstance(ack, dict):
        return False
    active = ack.get("active_tools")
    return (
        ack.get("id") == change_id
        and ack.get("ok") is True
        and ack.get("session_id") == session_id
        and ack.get("target_tier") == target_tier
        and ack.get("expected_revision") == revision
        and ack.get("installation_id") == installation_id
        and type(ack.get("revision")) is int
        and ack.get("revision") == result_revision
        and isinstance(active, list)
        and all(isinstance(name, str) for name in active)
        and (
            target_tier != "plan"
            or tuple(active)
            == plan_visible_tool_names(active, allow_builtin_tool_search=allow_builtin_tool_search)
        )
    )


async def apply_pi_permission_tier(
    session_id: str, harness: str, target_tier: PermissionTier
) -> bool:
    """Confirm that the resident extension applied the requested tool visibility."""
    if harness not in ("pi", "pi-native") or not session_id:
        return False
    bridge_dir = bridge_dir_for_session_id(session_id)
    try:
        state = read_host_permission_state(bridge_dir / HOST_PERMISSION_STATE_FILE)
        if (
            state.session_id != session_id
            or state.status != "switching"
            or state.transaction_id is None
        ):
            return False
        expected = json.loads((bridge_dir / PERMISSION_EXPECTED_FILE).read_text(encoding="utf-8"))
        if (
            not isinstance(expected, dict)
            or expected.get("harness") != harness
            or expected.get("session_id") != session_id
            or not isinstance(installation_id := expected.get("installation_id"), str)
            or not installation_id
        ):
            return False
        change_id = enqueue_permission_tier_change(
            bridge_dir,
            target_tier=target_tier,
            expected_revision=state.revision,
            transaction_id=state.transaction_id,
        )
        clock = asyncio.get_running_loop().time
        deadline = clock() + PERMISSION_SWITCH_ACK_TIMEOUT_S
        ack_path = pi_permission_control_path(bridge_dir, PERMISSION_ACK_FILE, expected)
        while clock() < deadline:
            if read_host_permission_state(bridge_dir / HOST_PERMISSION_STATE_FILE) != state:
                return False
            if ack_path.is_symlink():
                return False
            try:
                ack = json.loads(ack_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                ack = None
            if isinstance(ack, dict) and ack.get("id") == change_id:
                return _pi_permission_ack_matches(
                    ack,
                    change_id=change_id,
                    session_id=session_id,
                    target_tier=target_tier,
                    revision=state.revision,
                    result_revision=state.revision + (target_tier != state.tier),
                    installation_id=installation_id,
                    allow_builtin_tool_search=_expected_has_bound_tool_search(
                        expected,
                        session_id=session_id,
                        harness=harness,
                        installation_id=installation_id,
                    ),
                )
            await asyncio.sleep(0.05)
    except (OSError, ValueError, TypeError):
        return False
    return False


def write_agent_instructions(bridge_dir: Path, instructions: str | None) -> Path | None:
    """Atomically replace owner-only startup instructions, or remove stale text."""
    path = bridge_dir / "agent_instructions.md"
    if instructions is None:
        path.unlink(missing_ok=True)
        return None
    _atomic_text(path, instructions)
    return path


def refresh_config_auth_headers(bridge_dir: Path, auth_headers: dict[str, str]) -> bool:
    """
    Merge fresh headers into the ``authHeaders`` of an existing extension config.

    The bearer baked into ``config.json`` at launch dies with the ~1h
    Databricks OAuth lifetime. The resident extension re-reads the config on
    every outbound request (``freshAuthHeaders``), so refreshing this one key
    — e.g. at the start of each turn — keeps its ``/policies/evaluate`` and
    ``/mcp`` POSTs authenticated instead of failing closed mid-session.
    Best-effort and behavior-preserving: it touches only ``authHeaders``,
    leaving ``serverUrl`` / ``tools`` / etc. intact.

    Headers are **merged** (fresh values win on collision) rather than replaced,
    so launch-written headers such as ``X-Omnigent-Runner-Tunnel-Token`` — set
    when the binding token was available in the runner-main process env and
    needed for guest-on-shared-host self-access — survive every bearer rotation.

    :param bridge_dir: Native Pi bridge directory.
    :param auth_headers: Fresh outbound auth headers to merge in, e.g.
        ``{"Authorization": "Bearer <token>"}``.
    :returns: ``True`` when the config was rewritten; ``False`` when
        *auth_headers* is empty (local/unauthenticated), the config is
        missing/unreadable, or the merged result is unchanged.
    """
    if not auth_headers:
        return False
    path = config_path(bridge_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    existing = payload.get("authHeaders") or {}
    # Header names are case-insensitive: a fresh "User-Agent" replaces a stored "user-agent".
    fresh_names = {name.lower() for name in auth_headers}
    merged = {key: value for key, value in existing.items() if key.lower() not in fresh_names}
    merged.update(auth_headers)
    if merged == existing:
        return False
    payload["authHeaders"] = merged
    _atomic_json(path, payload)
    return True


def inject_relay_into_config(bridge_dir: Path, relay_url: str, relay_token: str) -> bool:
    """Write ``relayUrl`` and ``relayToken`` into ``config.json``.

    The pi extension reads these on every policy POST via ``relayCredentials()``
    and routes to the relay instead of the server — eliminating server bearer
    expiry for policy evaluation.

    :returns: ``True`` when the config was updated.
    """
    path = config_path(bridge_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("relayUrl") == relay_url and payload.get("relayToken") == relay_token:
        return False
    payload["relayUrl"] = relay_url
    payload["relayToken"] = relay_token
    _atomic_json(path, payload)
    return True


def _extension_source() -> str:
    """
    Return the packaged Pi extension source.

    Keeping the JavaScript in a resource file makes the extension lintable and
    reviewable without embedding JS syntax in a Python raw string.
    """
    resource = files(_EXTENSION_PACKAGE).joinpath(_EXTENSION_FILE)
    return (
        resource.read_text(encoding="utf-8")
        .replace('require("./permission_tool_registry.cjs")', permission_tool_registry_source())
        .replace('require("./native_support.cjs")', native_support_source())
    )


def native_support_source() -> str:
    """Keep generated native hooks on the same source and semantic classifier."""
    source = files(_EXTENSION_PACKAGE).joinpath("native_support.cjs").read_text()
    client = files(_EXTENSION_PACKAGE).joinpath("scoped_client.cjs").read_text()
    source = source.replace(
        'require("./scoped_client.cjs")',
        "(() => { const module = { exports: {} };\n" + client + "\nreturn module.exports; })()",
    )
    policy = files("omnigent.permission_tiers").joinpath("native_support_rules.json").read_text()
    source = source.replace('require("../../permission_tiers/native_support_rules.json")', policy)
    return "(() => { const module = { exports: {} };\n" + source + "\nreturn module.exports; })()"


def permission_tool_registry_source() -> str:
    """Inline the same registry implementation into both generated Pi bridges."""
    source = files(_EXTENSION_PACKAGE).joinpath("permission_tool_registry.cjs").read_text()
    return "(() => { const module = { exports: {} };\n" + source + "\nreturn module.exports; })()"


def _atomic_json(path: Path, payload: _JsonObject) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _atomic_text(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
