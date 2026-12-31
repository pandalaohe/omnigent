"""Per-harness handlers for settings, compaction, and cost-popup events on native sessions.

The runner's ``/events`` route dispatches ``model_change``, ``effort_change``,
``compact`` and similar control events here for native (TUI-backed) harnesses.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import threading
import time
import urllib.parse
import weakref
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from omnigent.codex_approval_modes import CodexPermissionObservation, CodexPermissionPreset
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.harnesses.codex_native.kit_session_home import KitSessionHomeConfig
    from omnigent.inner.terminal import TerminalInstance

import httpx
import psutil
from fastapi.responses import JSONResponse, Response
from websockets.exceptions import WebSocketException

from omnigent.debug_logging import debug_event
from omnigent.errors import OmnigentError
from omnigent.harness_aliases import native_terminal_name
from omnigent.harnesses.codex_native.timeouts import (
    HELPER_STOP_TIMEOUT_SECONDS as _CODEX_HELPER_STOP_TOTAL_TIMEOUT_S,
)
from omnigent.harnesses.codex_native.timeouts import (
    SETTINGS_BRIDGE_READY_TIMEOUT_SECONDS as _CODEX_SETTINGS_READY_TIMEOUT_S,
)
from omnigent.harnesses.codex_native.timeouts import (
    SETTINGS_LAUNCH_TIMEOUT_SECONDS as _CODEX_SETTINGS_LAUNCH_TIMEOUT_S,
)
from omnigent.inner.databricks_executor import DatabricksAuthError
from omnigent.runner.app_support import (
    _client_safe_error_detail,
    _SpecEntry,
)
from omnigent.runner.native import (
    _AUTO_OPENCODE_SERVERS,
    _SESSION_METADATA_PARAMS,
    _auto_create_opencode_terminal,
    _claude_native_bridge_id_for_session,
    _codex_native_model_from_spec,
    _CodexNativeModelOptionsNotReady,
    _opencode_model_options_from_catalog,
    _opencode_model_ref,
    _readvertise_live_claude_tmux_target,
)
from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE, SessionResourceRegistry
from omnigent.runner.session_runtime_lifecycle import SessionRuntimeLifecycle
from omnigent.spec.types import AgentSpec
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    pass

_logger = logging.getLogger("omnigent.runner.app")

_CODEX_APPROVAL_BUSY_DETAIL = (
    "Codex is working on a turn. Change the approval mode after "
    "it finishes, or stop the turn first."
)


# After a stale-pane recreate the TUI reboots with ``--resume``. Poll until
# the input box is usable before typing into it. Only a recreate waits: a live
# pane is left to ``inject_slash_command``'s own composer reclaim. Same pacing
# as the other pane polls above (one tmux capture each). Module-level so tests
# can tighten the budget.
_CLAUDE_PANE_READY_TIMEOUT_S = 30.0


_CLAUDE_PANE_READY_POLL_S = 0.25


# Claude-native model switch confirmation: how long to watch the pane's
# statusLine snapshot for the switched model after typing ``/model``, and how
# often to re-read it. Module-level so tests can patch the pacing.
_CLAUDE_MODEL_CONFIRM_TIMEOUT_S = 10.0


_CLAUDE_MODEL_CONFIRM_POLL_S = 0.25

_CODEX_HELPER_STOP_TIMEOUT_S = 10.0
_CODEX_HELPER_STOP_POLL_S = 0.05
_CODEX_HELPER_CLOSE_TIMEOUT_S = 5.0
_CODEX_HELPER_PROCESS_GRACE_S = 2.0
_CODEX_PERMISSION_READBACK_TIMEOUT_S = 2.0


class _CodexPermissionSwitchRefused(RuntimeError):
    """An expected refusal with fixed, client-safe guidance."""


async def _read_codex_native_permission_observation(
    state: CodexNativeBridgeState,
) -> CodexPermissionObservation | None:
    from omnigent.codex_approval_modes import codex_permission_observation_from_thread_settings
    from omnigent.harnesses.codex_native.app_server import client_for_transport

    client = client_for_transport(state.socket_path, client_name="omnigent-codex-native-runner")
    try:
        async with asyncio.timeout(_CODEX_PERMISSION_READBACK_TIMEOUT_S):
            await client.connect()
            response = await client.request(
                "thread/resume", {"threadId": state.thread_id, "excludeTurns": True}
            )
    except (OSError, RuntimeError, WebSocketException, json.JSONDecodeError) as exc:
        # Codex cannot resume a fresh thread until its first rollout is written.
        _logger.debug("Codex permission readback unavailable (%s)", type(exc).__name__)
        return None
    finally:
        with contextlib.suppress(OSError, RuntimeError, WebSocketException, json.JSONDecodeError):
            await asyncio.wait_for(client.close(), timeout=_CODEX_PERMISSION_READBACK_TIMEOUT_S)
    settings = response.get("result")
    thread = settings.get("thread") if isinstance(settings, dict) else None
    if not isinstance(thread, dict) or thread.get("id") != state.thread_id:
        return None
    return codex_permission_observation_from_thread_settings(settings, origin="resume")


# A session woken for a control may still be booting its TUI, so typing waits for
# the prompt, capped so the rest fits the server's forwarding deadline.
_CLAUDE_CONTROL_PROMPT_WAIT_S = 55.0


# Whole-request budget; the server leaves five seconds for the final reply.
_CLAUDE_CONTROL_BUDGET_S = 60.0


class _ClaudeControlDeadline(threading.Event):
    """A ``cancellable_injection`` flag that sets itself once the control's budget is spent.

    The bridge checks the flag before every tmux key, pane capture and lock
    wait, so no key reaches the terminal after the server has rolled the
    control back.
    """

    def __init__(self) -> None:
        super().__init__()
        self.at = time.monotonic() + _CLAUDE_CONTROL_BUDGET_S

    def remaining_s(self) -> float:
        return max(0.0, self.at - time.monotonic())

    def is_set(self) -> bool:
        return super().is_set() or time.monotonic() >= self.at

    def wait(self, timeout: float | None = None) -> bool:
        budget = self.remaining_s()
        return super().wait(budget if timeout is None else min(timeout, budget)) or self.is_set()


async def _drive_claude_pane(
    deadline: _ClaudeControlDeadline, function: Callable[..., Any], /, *args: Any, **kwargs: Any
) -> Any:
    """Run a pane-driving bridge call that stops sending keys at *deadline*."""
    from omnigent.harnesses.claude_native.bridge import cancellable_injection

    with cancellable_injection(deadline):
        return await asyncio.to_thread(function, *args, **kwargs)


def _claude_waits_on_person(exc: BaseException) -> bool:
    """Whether the switch was refused only because the pane awaits the person's answer."""
    from omnigent.harnesses.claude_native.bridge import (
        ClaudeSignInPending,
        ClaudeTerminalDialog,
        ClaudeUserPromptPending,
    )

    return isinstance(exc, ClaudeSignInPending | ClaudeTerminalDialog | ClaudeUserPromptPending)


def _claude_model_change_blocked_detail(exc: BaseException) -> str | None:
    """
    Return a model-switch next step when the terminal is waiting on the person, else ``None``.

    :param exc: The exception the prompt wait or ``/model`` injection raised.
    :returns: Client-facing detail ending with the pane tail the bridge
        captured, or ``None`` for failures with no person-actionable cause.
    """
    from omnigent.harnesses.claude_native.bridge import (
        ClaudePromptTimeout,
        ClaudeSignInPending,
        ClaudeTerminalDialog,
        ClaudeTerminalExited,
        ClaudeUserPromptPending,
        terminal_failure_tail,
    )

    if isinstance(exc, ClaudeSignInPending):
        # The bridge's remediation targets the chat card's live link, which this reply lacks.
        return f"{exc.title}. Finish the sign-in in the terminal, then switch models again."
    if isinstance(exc, ClaudeUserPromptPending):
        next_step = (
            "Claude is waiting for an answer to a question or prompt. "
            "Answer it, then switch models again."
        )
    elif isinstance(exc, ClaudeTerminalDialog):
        next_step = (
            "Claude Code's terminal is showing a prompt or dialog. Open the terminal, "
            "answer or dismiss it, then switch models again."
        )
    elif isinstance(exc, ClaudeTerminalExited):
        next_step = "The Claude Code terminal has exited. Relaunch it, then switch models again."
    elif isinstance(exc, ClaudePromptTimeout):
        # Also raised for a slow boot or a startup crash, so hint rather than prescribe.
        next_step = (
            "Claude Code's input box never appeared. It may still be starting, or waiting "
            "on a prompt such as a password. Check the terminal, then switch models again."
        )
    else:
        return None
    return next_step + terminal_failure_tail(str(exc))


# How long the detached watcher keeps answering a /model confirm dialog that
# pops after the active turn settles (a mid-turn switch queues in the
# composer), and how often it looks. Long turns are common; the watch is
# cheap (one tmux capture per poll) and never types blind.
_CLAUDE_MODEL_LATE_DIALOG_BUDGET_S = 1200.0


_CLAUDE_MODEL_LATE_DIALOG_POLL_S = 2.0


# Settle delay between keystrokes when driving Codex TUI popups. The
# slash-command menu, the /permissions popup, and the Full Access confirm
# sub-dialog are each drawn asynchronously; without a pause the next key races
# ahead (e.g. Enter arrives before the menu commits, so the command never
# submits).
_CODEX_POPUP_RENDER_S = 0.7


# Budget for confirming an approval switch actually landed. Codex echoes
# "Permissions updated to <label>" once the popup applies; we poll the pane for
# it so a keystroke that didn't apply (e.g. a slow-rendering popup) fails loud
# instead of the label claiming a mode the TUI never entered.
_CODEX_PERMISSION_CONFIRM_BUDGET_S = 4.0


# Budget for the /permissions popup to render its option rows before we read
# them to find the target preset's menu digit. The popup can be slow to draw
# mid-session (a busy TUI, MCP still starting), so give it room; if it still
# can't be read we fall back to the preset's conventional menu position rather
# than failing the switch. Which rows the popup lists is codex-config-dependent
# (Read Only appears only with a read-only permission profile), so the digit is
# read from the live popup when possible rather than hardcoded.
_CODEX_PERMISSION_MENU_BUDGET_S = 5.0
_CODEX_SETTINGS_READY_POLL_S = 0.1
_CODEX_SETTINGS_CONTROL_TIMEOUT_S = 60.0
_CODEX_SETTINGS_CLOSE_TIMEOUT_S = 1.0
# Older servers read any reply as a confirmed result, so outlast their
# 20-second forward instead of reporting an unconfirmed timeout.
_LEGACY_SERVER_UPDATE_TIMEOUT_S = 60.0


class _CodexNativeBridgeStateForSessionFn(Protocol):
    async def __call__(
        self, conv_id: str, *, action: str, missing_state_log_level: int = logging.WARNING
    ) -> CodexNativeBridgeState | None: ...


class _CodexNativeBridgeStateAndDirForSessionFn(Protocol):
    async def __call__(
        self, conv_id: str, *, action: str, missing_state_log_level: int = logging.WARNING
    ) -> tuple[CodexNativeBridgeState | None, Path]: ...


class _EnsureCommentRelayStartedFn(Protocol):
    async def __call__(
        self,
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
    ) -> None: ...


class _LoadHistoryAsInputFn(Protocol):
    async def __call__(
        self, session_id: str, drop_item_id: str | None = None
    ) -> list[_JsonObject]: ...


class _PublishTurnStatusFn(Protocol):
    def __call__(
        self,
        conv_id: str,
        status: str,
        error: Mapping[str, object] | None = None,
        *,
        source_error: Mapping[str, object] | None = None,
        response_id: str | None = None,
    ) -> None: ...


class _HandleClaudeNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleCodexNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleCodexNativePlanModeChangeFn(Protocol):
    async def __call__(self, conv_id: str, *, enabled: bool) -> Response: ...


class _HandleCodexNativeSettingsUpdateFn(Protocol):
    async def __call__(
        self,
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool = False,
        allow_cold_start: bool = False,
        checked_terminal: TerminalInstance | None = None,
    ) -> Response: ...


class _HandleOpencodeNativeBlockedNoticeFn(Protocol):
    async def __call__(
        self, conv_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


class _HandleOpencodeNativeCostPopupFn(Protocol):
    async def __call__(
        self, conv_id: str, elicitation_id: str, message: str, policy_name: str | None = None
    ) -> Response: ...


@dataclasses.dataclass(frozen=True)
class NativeControls:
    """Native-harness control handlers the runner app's event dispatch calls."""

    handle_antigravity_native_permission_mode_change: Callable[
        [str, str | None, _JsonObject], Coroutine[Any, Any, Response]
    ]
    handle_antigravity_native_model_change: Callable[..., Coroutine[Any, Any, Response]]
    handle_antigravity_native_effort_change: Callable[
        [str, str | None], Coroutine[Any, Any, Response]
    ]
    codex_native_model_options: Callable[[str], Coroutine[Any, Any, list[_JsonObject]]]
    handle_claude_native_btw_dismiss: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_native_cost_popup: _HandleClaudeNativeCostPopupFn
    handle_claude_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_claude_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_claude_native_permission_mode_change: Callable[
        [str, str | None], Coroutine[Any, Any, Response]
    ]
    handle_claude_native_slash_command: Callable[..., Coroutine[Any, Any, Response]]
    handle_claude_native_queued_message_edit: Callable[
        [str, str, str, dict[str, str], str | None], Coroutine[Any, Any, Response]
    ]
    handle_claude_sdk_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_claude_sdk_compact: Callable[..., Coroutine[Any, Any, Response]]
    handle_codex_native_approval_mode_change: Callable[[str, str], Coroutine[Any, Any, Response]]
    stop_codex_native_helpers: Callable[..., Coroutine[Any, Any, bool]]
    handle_codex_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_codex_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_codex_native_cost_popup: _HandleCodexNativeCostPopupFn
    handle_codex_native_plan_mode_change: _HandleCodexNativePlanModeChangeFn
    handle_codex_native_settings_update: _HandleCodexNativeSettingsUpdateFn
    handle_codex_native_slash_command: Callable[..., Coroutine[Any, Any, Response]]
    handle_cursor_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_cursor_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_devin_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_devin_native_permission_mode_change: Callable[
        [str, str | None], Coroutine[Any, Any, Response]
    ]
    handle_hermes_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_kiro_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_opencode_native_blocked_notice: _HandleOpencodeNativeBlockedNoticeFn
    handle_opencode_native_clear: Callable[[str], Coroutine[Any, Any, Response]]
    handle_opencode_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_opencode_native_cost_popup: _HandleOpencodeNativeCostPopupFn
    handle_opencode_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_pi_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    handle_pi_native_effort_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_pi_native_model_change: Callable[[str, str | None], Coroutine[Any, Any, Response]]
    handle_qwen_native_compact: Callable[[str], Coroutine[Any, Any, Response]]
    is_sdk_compact_body: Callable[[dict[str, Any]], bool]
    opencode_native_model_options: Callable[[str], Coroutine[Any, Any, list[_JsonObject]]]
    run_idle_clear: Callable[
        [str, str, str, Callable[[], Coroutine[Any, Any, Response]]],
        Coroutine[Any, Any, Response],
    ]
    teardown_session_terminals: Callable[[str], Coroutine[Any, Any, None]]


def build_native_controls(
    *,
    _active_turns: dict[str, asyncio.Task[None] | None],
    _background_tasks: set[asyncio.Task[Any]],
    _begin_turn_slot: Callable[[str], None],
    _claude_model_options_rows: dict[str, tuple[float, list[dict[str, object]]]],
    _codex_native_bridge_state_for_session: _CodexNativeBridgeStateForSessionFn,
    _codex_native_bridge_state_and_dir_for_session: _CodexNativeBridgeStateAndDirForSessionFn,
    _codex_terminal_ensure_locks: dict[str, asyncio.Lock],
    _ensure_comment_relay_started: _EnsureCommentRelayStartedFn,
    _ensure_native_terminal_for_turn: Callable[..., Coroutine[Any, Any, TerminalInstance | None]],
    _fetch_session_model_override: Callable[[str], Coroutine[Any, Any, str | None]],
    _ingest_cond: dict[str, asyncio.Condition],
    _ingest_next_seq: dict[str, int],
    _ingest_now_serving: dict[str, int],
    _load_history_as_input: _LoadHistoryAsInputFn,
    _model_dialog_watchers: set[asyncio.Task[None]],
    _native_cost_popup_config_file: Callable[[str, str], Coroutine[Any, Any, Path]],
    _native_pane_status: dict[str, str],
    _opencode_terminal_ensure_locks: dict[str, asyncio.Lock],
    _publish_event: Callable[[str, Mapping[str, object]], None],
    _publish_turn_status: _PublishTurnStatusFn,
    _release_session_harness: Callable[[str], Coroutine[Any, Any, bool]],
    _resolve_session_agent_spec: Callable[[str], Coroutine[Any, Any, AgentSpec | None]],
    _resolve_session_claude_launch_config: Callable[
        [str], Coroutine[Any, Any, ClaudeNativeUcodeConfig | None]
    ],
    _cli_runtime_lifecycle: SessionRuntimeLifecycle,
    _run_turn_bg: Callable[[_JsonObject, str, str], Coroutine[Any, Any, None]],
    _sdk_compact_inprogress: set[str],
    _session_cursor_model_names: dict[str, dict[str, str]],
    _session_global_instructions: dict[str, str | None],
    _session_harness_name: Callable[[str], str | None],
    _session_histories: dict[str, list[_JsonObject]],
    _session_message_buffers: dict[str, list[dict[str, Any]]],
    _session_reasoning_effort: dict[str, str],
    _session_spec_cache: dict[str, _SpecEntry | None],
    resource_registry: SessionResourceRegistry,
    server_client: httpx.AsyncClient,
    _finish_codex_native_helpers: Callable[..., Coroutine[Any, Any, bool]],
    _cancel_hold: dict[str, tuple[int, list[_JsonObject]]] | None = None,
    _is_stale_for_cancel: Callable[[str, Mapping[str, object] | None], bool] | None = None,
    _record_input_stamp: Callable[[str, Mapping[str, object] | None], int] | None = None,
    _stale_cancel_response: Callable[[], JSONResponse] | None = None,
    kit_session_home_provider: Callable[[str, Path], KitSessionHomeConfig | None] | None = None,
) -> NativeControls:
    """Build the native-harness control handlers over the runner app's session state.

    The keyword arguments are the runner app's shared session state and helpers.
    """
    # Weak values drop idle sessions, so a holder must keep its lock in a local.
    _codex_settings_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
        weakref.WeakValueDictionary()
    )

    async def _handle_codex_native_settings_update(
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool = False,
        allow_cold_start: bool = False,
        checked_terminal: TerminalInstance | None = None,
    ) -> Response:
        if not settings:
            return Response(status_code=204)
        lock = _codex_settings_locks.get(conv_id)
        if lock is None:
            lock = _codex_settings_locks[conv_id] = asyncio.Lock()
        # The lock also covers the public mirror so the server sees efforts in apply order.
        async with lock:
            response, resolved = await _apply_codex_native_settings_update(
                conv_id,
                settings,
                legacy_server=legacy_server,
                allow_cold_start=allow_cold_start,
                checked_terminal=checked_terminal,
            )
            if (
                "effort" in settings
                and "effort" in resolved
                and (
                    response.status_code == 504 or (legacy_server and response.status_code == 503)
                )
            ):
                # The server keeps this selection, so the next turn applies it; a
                # resolved Default must stay explicit, as Codex reads null as unchanged.
                effort = resolved.get("effort", settings["effort"])
                if isinstance(effort, str) and effort:
                    _session_reasoning_effort[conv_id] = effort
                else:
                    _session_reasoning_effort.pop(conv_id, None)
            return response

    def _unmirrored_codex_settings(bridge_dir: Path) -> dict[str, str]:
        """Return applied settings the config still lacks, retrying their writes."""
        from omnigent.harnesses.codex_native.bridge import (
            mirror_applied_codex_settings,
            read_unmirrored_codex_settings,
        )

        # Any later rewrite, such as a terminal switch, makes the config current.
        pending = read_unmirrored_codex_settings(bridge_dir)
        if pending:
            for key in mirror_applied_codex_settings(bridge_dir, pending):
                _logger.warning("Could not mirror pending Codex %s in %s", key, bridge_dir)
        return pending

    async def _wait_for_codex_bridge_for_settings(
        conv_id: str,
    ) -> CodexNativeBridgeState | None:
        """Wait for a created terminal to publish its owned bridge."""
        from omnigent.harnesses.codex_native.bridge import read_bridge_state

        terminal_registry = resource_registry.terminal_registry
        state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
            conv_id, action="settings update", missing_state_log_level=logging.DEBUG
        )
        if state is not None or terminal_registry is None:
            return state
        # Fresh launches publish asynchronously. Poll the resolved directory so
        # waiting never repeats the server label lookup or starts another pane.
        while terminal_registry.get_native(conv_id, "codex", "main") is not None:
            state = read_bridge_state(bridge_dir)
            if state is not None:
                return state if state.session_id == conv_id else None
            await asyncio.sleep(_CODEX_SETTINGS_READY_POLL_S)
        return None

    async def _ready_codex_bridge_for_settings(
        conv_id: str, checked_terminal: TerminalInstance | None = None
    ) -> CodexNativeBridgeState | None:
        """Bound cold terminal creation separately from its thread-discovery wait."""
        from omnigent.entities.session_resources import (
            terminal_resource_id,
            terminal_resource_view,
        )
        from omnigent.runner.native import _is_runner_owned_codex_terminal
        from omnigent.terminals.registry import TerminalListEntry

        terminal_registry = resource_registry.terminal_registry
        if terminal_registry is not None:
            # A picker change is client activity. Serialize with reaping before
            # ensuring so an in-flight reap finishes before we recover its pane.
            lock = _codex_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock())
            async with asyncio.timeout(_CODEX_SETTINGS_READY_TIMEOUT_S), lock:
                terminal = terminal_registry.get(conv_id, "codex", "main")
                if terminal is not None and (
                    resource_registry.terminal_resource_role(
                        conv_id, terminal_resource_id("codex", "main")
                    )
                    == CODEX_NATIVE_TERMINAL_ROLE
                ):
                    terminal.note_client_interaction()
                # The pane can outlive its backend while we wait for settings.
                # Recheck ownership and launch health without probing tmux again.
                reusable = (
                    terminal is not None
                    and terminal is checked_terminal
                    and terminal.running
                    and _is_runner_owned_codex_terminal(
                        resource_registry,
                        terminal_resource_view(
                            conv_id, TerminalListEntry("codex", "main", terminal)
                        ),
                    )
                )
            if not reusable:
                await asyncio.wait_for(
                    _ensure_native_terminal_for_turn(
                        conv_id, "codex-native", lifecycle_locked=checked_terminal is not None
                    ),
                    timeout=_CODEX_SETTINGS_LAUNCH_TIMEOUT_S,
                )
            if terminal_registry.get(conv_id, "codex", "main") is None:
                return None
        return await asyncio.wait_for(
            _wait_for_codex_bridge_for_settings(conv_id),
            timeout=_CODEX_SETTINGS_READY_TIMEOUT_S,
        )

    async def _close_unreachable_owned_codex(
        conv_id: str,
        state: CodexNativeBridgeState,
        bridge_dir: Path,
        failed_backend: CodexNativeAppServer | None,
    ) -> bool:
        """Retire the same stopped, owned launch whose listener refused this connection."""
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.harnesses.codex_native.bridge import read_bridge_state
        from omnigent.runner.native.orchestration import (
            _AUTO_CODEX_APP_SERVERS,
            teardown_codex_native_app_server,
        )

        registry = resource_registry.terminal_registry
        if registry is None:
            return False
        lock = _codex_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock())
        async with lock:
            if (
                resource_registry.terminal_resource_role(
                    conv_id, terminal_resource_id("codex", "main")
                )
                != CODEX_NATIVE_TERMINAL_ROLE
                or read_bridge_state(bridge_dir) != state
            ):
                return False
            backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
            if backend is None or backend is not failed_backend:
                return False
            if backend.bridge_dir != bridge_dir or (
                backend.proc is not None and backend.proc.returncode is None
            ):
                return False
            _logger.info(
                "Recreating unreachable owned Codex backend before settings update for session=%s",
                conv_id,
                extra={"session_id": conv_id},
            )
            await teardown_codex_native_app_server(conv_id)
            await registry.close(conv_id, "codex", "main")
            return True

    async def _apply_codex_native_settings_update(
        conv_id: str,
        settings: _JsonObject,
        *,
        legacy_server: bool,
        allow_cold_start: bool = False,
        ready_deadline: float | None = None,
        retry_unreachable: bool = True,
        checked_terminal: TerminalInstance | None = None,
    ) -> tuple[Response, _JsonObject]:
        """Apply *settings* and return the response with the settings as resolved."""
        from omnigent.harnesses.codex_native.app_server import (
            CodexAppServerResponseError,
            client_for_transport,
            resolve_codex_effort_for_model,
        )
        from omnigent.harnesses.codex_native.bridge import (
            bridge_dir_for_codex_home,
            mirror_applied_codex_settings,
            read_bridge_state,
            read_codex_config_effort,
            read_codex_config_model,
        )
        from omnigent.inner.codex_native_executor import (
            _clear_routed_binding_if_current,
            _clear_uncertain_settings_update_if_matching,
            _record_uncertain_settings_update,
        )
        from omnigent.runner.native.orchestration import _AUTO_CODEX_APP_SERVERS
        from omnigent.util.reasoning_effort import effort_for_model_switch

        if ready_deadline is None:
            # Only an explicit capability promises enough forward time for cold startup.
            # Older rollback-aware servers still have a 40-second total budget.
            ready_deadline = asyncio.get_running_loop().time() + (
                _CODEX_SETTINGS_LAUNCH_TIMEOUT_S
                if allow_cold_start and not legacy_server
                else _CODEX_SETTINGS_READY_TIMEOUT_S
            )
        backend_before_ready = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        process_before_ready = getattr(backend_before_ready, "proc", None)
        resetting = "model" in settings and settings["model"] is None
        reset_binding = None
        directory = None
        try:
            if resetting:
                from omnigent.harnesses.codex_native.local_route_guard import (
                    read_routed_namespace_binding,
                )

                state, directory = await _codex_native_bridge_state_and_dir_for_session(
                    conv_id, action="model reset", missing_state_log_level=logging.DEBUG
                )
                reset_binding = await asyncio.to_thread(read_routed_namespace_binding, directory)
                if reset_binding is None:
                    return Response(status_code=204), {}
                retry_unreachable = False
            else:
                state = await asyncio.wait_for(
                    _ready_codex_bridge_for_settings(conv_id, checked_terminal),
                    timeout=ready_deadline - asyncio.get_running_loop().time(),
                )
        except TimeoutError:
            # A cold relaunch can outlast the budget. The next web turn applies the
            # persisted selection, so report it unconfirmed instead of refusing it.
            _logger.warning(
                "Codex-native runtime was not ready for settings update for session=%s; "
                "the next turn applies it",
                conv_id,
                extra={"session_id": conv_id},
            )
            if set(settings) == {"serviceTier"}:
                return JSONResponse(status_code=202, content={"deferred": True}), settings
            return JSONResponse(
                status_code=504,
                content={
                    "error": "codex_native_settings_update_timeout",
                    "detail": "Codex was still starting; the next turn applies the settings.",
                },
            ), settings
        except RuntimeError:
            _logger.warning(
                "Codex-native recovery failed before settings update for session=%s",
                conv_id,
                extra={"session_id": conv_id},
                exc_info=True,
            )
            state = None
        if state is None:
            if set(settings) == {"serviceTier"}:
                return JSONResponse(status_code=202, content={"deferred": True}), settings
            # No loaded Codex bridge means nothing applied the settings; a
            # silent 204 here would let the caller claim a switch the
            # app-server never saw.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native settings update requires a loaded Codex bridge.",
                },
            ), settings

        backend_after_ready = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        if backend_after_ready is not backend_before_ready or (
            getattr(backend_after_ready, "proc", None) is not process_before_ready
        ):
            # Readiness already launched a replacement; keep one recovery per request.
            retry_unreachable = False

        bridge_dir = bridge_dir_for_codex_home(Path(state.codex_home))
        settings = dict(settings)
        if reset_binding is not None:
            from omnigent.harnesses.codex_native.app_server import (
                fresh_codex_launch_catalog,
                resolve_native_codex_launch,
            )
            from omnigent.harnesses.codex_native.bridge import read_codex_home_config_model
            from omnigent.harnesses.codex_native.local_route_guard import AUTOMATIC_MODEL_NAMESPACE
            from omnigent.inner.codex_executor import _codex_home_config_source_from_env
            from omnigent.models.model_catalog_store import default_row

            spec = await _resolve_session_agent_spec(conv_id)

            def automatic_default() -> str | None:
                launch = resolve_native_codex_launch(model=None, spec=spec)
                default = default_row(fresh_codex_launch_catalog(launch=launch) or [])
                configured = read_codex_home_config_model(_codex_home_config_source_from_env())
                for value in ((default or {}).get("id"), configured):
                    if (
                        isinstance(value, str)
                        and value.startswith(AUTOMATIC_MODEL_NAMESPACE + "/")
                        and value.partition("/")[2]
                    ):
                        return value
                return None

            automatic = await asyncio.to_thread(automatic_default)
            if (
                not automatic
                or bridge_dir != directory
                or reset_binding.thread_id not in (None, state.thread_id)
            ):
                return JSONResponse(
                    status_code=409, content={"error": "codex_automatic_route_unavailable"}
                ), {}
            settings["model"] = automatic
        from omnigent.harnesses.codex_native.kit_session_home import (
            KitSessionHomeConfig,
            KitSessionHomeRefused,
            PendingModelPickRecord,
            cancel_observed_pending_model_pick,
            clear_pending_model_pick,
            has_kit_session_binding_marker,
            kit_session_home_config_from_env,
            legacy_picker_config,
            live_picker_owner,
            pending_pick_is_locked_or_unresolved,
            pending_pick_matches_instance,
            query_kit_thread_route,
            read_kit_session_binding,
            read_pending_model_pick,
            resolve_kit_session_launch,
            stage_pending_model_pick,
            validate_cross_provider_target,
            verify_kit_bridge_instance,
        )

        def _is_virgin_idle_bridge_state(st: CodexNativeBridgeState) -> bool:
            return (
                st.active_turn_id is None
                and st.pending_shell_command_id is None
                and st.active_shell_turn_id is None
                and st.last_terminal_turn_id is None
                and st.input_turn_id is None
                and not st.pending_server_request_ids
            )

        virgin_empty_route_switch = False

        kit_binding = (
            await asyncio.to_thread(read_kit_session_binding, bridge_dir)
            if "model" in settings
            else None
        )
        kit_config = None
        if "model" in settings:
            kit_config = (
                kit_session_home_provider(conv_id, bridge_dir)
                if kit_session_home_provider is not None
                else None
            ) or kit_session_home_config_from_env()
            if kit_binding is None and kit_config is None and "/" in str(settings["model"]):
                kit_config = await asyncio.to_thread(legacy_picker_config, bridge_dir)
            if kit_binding is None and has_kit_session_binding_marker(bridge_dir):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_native_settings_update_failed",
                        "detail": "The original Codex launch binding cannot be verified.",
                    },
                ), settings
        if "model" in settings and (kit_binding is not None or kit_config is not None):
            import uuid as _uuid

            owner = kit_binding or live_picker_owner(bridge_dir, state)
            if (
                owner is None
                or owner.session_id != conv_id
                or owner.thread_id not in (None, state.thread_id)
            ):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_native_settings_update_failed",
                        "detail": "Selection not applied. Cannot verify this Codex thread.",
                    },
                ), settings
            target_model = settings.get("model")
            if not isinstance(target_model, str) or not target_model.strip():
                return JSONResponse(
                    status_code=400,
                    content={"error": "invalid_input", "detail": "Model selection must be text."},
                ), settings
            target_model = target_model.strip()
            unmirrored = await asyncio.to_thread(_unmirrored_codex_settings, bridge_dir)
            previous_model = unmirrored.get("model") or await asyncio.to_thread(
                read_codex_config_model, bridge_dir
            )
            kit_config = kit_config or KitSessionHomeConfig()
            existing_pick = await asyncio.to_thread(read_pending_model_pick, bridge_dir)
            if (
                existing_pick is not None
                and existing_pick.state == "staged"
                and not pending_pick_matches_instance(existing_pick, owner, state)
            ):
                await asyncio.to_thread(
                    clear_pending_model_pick,
                    bridge_dir,
                    pick_id=existing_pick.pick_id,
                    expected_state="staged",
                    expected_input_id=existing_pick.input_id,
                    expected_attempt_id=existing_pick.attempt_id,
                )
                existing_pick = await asyncio.to_thread(read_pending_model_pick, bridge_dir)
            if pending_pick_is_locked_or_unresolved(existing_pick):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_native_model_switch_pending",
                        "detail": (
                            "The previous model switch needs reconciliation "
                            "before selecting another model."
                        ),
                    },
                ), settings
            try:
                source_provider = await query_kit_thread_route(
                    kit_config, state.thread_id, require_row=False
                )
            except KitSessionHomeRefused as exc:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_native_settings_update_failed",
                        "detail": str(exc),
                    },
                ), settings
            if source_provider is None:
                live_state = await asyncio.to_thread(read_bridge_state, bridge_dir)
                if (
                    kit_binding is None
                    or kit_binding.last_completed_turn_id is not None
                    or kit_binding.last_completion_sequence != 0
                    or live_state is None
                    or not _is_virgin_idle_bridge_state(state)
                    or not _is_virgin_idle_bridge_state(live_state)
                ):
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": "Cannot verify the current provider binding.",
                        },
                    ), settings
                probe_client = client_for_transport(
                    state.socket_path,
                    client_name="omnigent-codex-native-runner",
                )
                try:
                    await asyncio.wait_for(
                        probe_client.connect(),
                        timeout=_CODEX_SETTINGS_CONTROL_TIMEOUT_S,
                    )
                    if not verify_kit_bridge_instance(
                        bridge_dir, kit_binding, state, probe_client
                    ):
                        return JSONResponse(
                            status_code=503,
                            content={
                                "error": "codex_native_settings_update_failed",
                                "detail": "Cannot verify the current provider binding.",
                            },
                        ), settings
                    thread_reply = await asyncio.wait_for(
                        probe_client.request(
                            "thread/read",
                            {"threadId": state.thread_id, "includeTurns": True},
                        ),
                        timeout=_CODEX_SETTINGS_CONTROL_TIMEOUT_S,
                    )
                    thread_result = thread_reply.get("result")
                    thread_obj = (
                        thread_result.get("thread") if isinstance(thread_result, dict) else None
                    )
                    thread_turns = (
                        thread_obj.get("turns") if isinstance(thread_obj, dict) else None
                    )
                    if not isinstance(thread_turns, list) or thread_turns:
                        return JSONResponse(
                            status_code=503,
                            content={
                                "error": "codex_native_settings_update_failed",
                                "detail": "Cannot verify the current provider binding.",
                            },
                        ), settings
                except (OSError, RuntimeError, WebSocketException, ValueError):
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": "Cannot verify the current provider binding.",
                        },
                    ), settings
                finally:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            probe_client.close(), timeout=_CODEX_SETTINGS_CLOSE_TIMEOUT_S
                        )
                try:
                    plan = await resolve_kit_session_launch(
                        kit_config,
                        model=target_model,
                        bridge_dir=bridge_dir,
                        thread_id=state.thread_id,
                        saved_binding=kit_binding,
                    )
                except KitSessionHomeRefused as exc:
                    return JSONResponse(
                        status_code=409 if exc.refusal_class == "conflict_or_mismatch" else 503,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": str(exc),
                        },
                    ), settings
                except (OSError, TimeoutError):
                    _logger.warning(
                        "Could not resolve Codex Kit launch for session=%s",
                        conv_id,
                        exc_info=True,
                        extra={"session_id": conv_id},
                    )
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": "Cannot verify the Codex launch.",
                        },
                    ), settings
                if (
                    plan.transition_required
                    or plan.launch_binding_ref != kit_binding.launch_binding_ref
                ):
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": (
                                "Cross-home provider switch requires starting a new session."
                            ),
                        },
                    ), settings
                current_state = await asyncio.to_thread(read_bridge_state, bridge_dir)
                if (
                    current_state is None
                    or (
                        current_state.session_id,
                        current_state.thread_id,
                        current_state.socket_path,
                        current_state.codex_home,
                        current_state.active_turn_revision,
                    )
                    != (
                        state.session_id,
                        state.thread_id,
                        state.socket_path,
                        state.codex_home,
                        state.active_turn_revision,
                    )
                    or not _is_virgin_idle_bridge_state(current_state)
                ):
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": "Selection not applied. The Codex thread is no longer idle.",
                        },
                    ), settings
                try:
                    rechecked_route = await query_kit_thread_route(
                        kit_config, state.thread_id, require_row=False
                    )
                except KitSessionHomeRefused as exc:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": str(exc),
                        },
                    ), settings
                if rechecked_route is not None:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_settings_update_failed",
                            "detail": "Selection not applied. The Codex thread route changed.",
                        },
                    ), settings
                cleared = await asyncio.to_thread(
                    cancel_observed_pending_model_pick,
                    bridge_dir,
                    expected_pick_id=existing_pick.pick_id if existing_pick is not None else None,
                )
                if not cleared:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_model_switch_pending",
                            "detail": (
                                "The previous model switch needs reconciliation "
                                "before selecting another model."
                            ),
                        },
                    ), settings
                virgin_empty_route_switch = True
            elif not isinstance(source_provider, str) or not source_provider:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "codex_native_settings_update_failed",
                        "detail": "Cannot verify the current provider binding.",
                    },
                ), settings
            if source_provider is not None and "/" in target_model:
                from omnigent.harnesses.codex_native.session_switch import matches_saved_alias

                if not isinstance(previous_model, str) or not validate_cross_provider_target(
                    prior_alias_verified=matches_saved_alias(
                        bridge_dir, state.thread_id, previous_model, source_provider
                    ),
                    source_provider=source_provider,
                    previous_model=previous_model,
                    target_model=target_model,
                ):
                    return JSONResponse(
                        status_code=400,
                        content={
                            "error": "invalid_input",
                            "detail": "Select a fully qualified provider and model.",
                        },
                    ), settings
                staged_effort = settings.get("effort")
                record = PendingModelPickRecord(
                    pick_id=_uuid.uuid4().hex,
                    session_id=state.session_id,
                    thread_id=state.thread_id,
                    bridge_key=owner.bridge_key,
                    instance_id=owner.instance_id,
                    launch_binding_ref=owner.launch_binding_ref,
                    session_home_ref=owner.session_home_ref,
                    source_provider=source_provider,
                    previous_model=previous_model,
                    model=target_model,
                    reset_effort="effort" in settings and staged_effort is None,
                    effort=staged_effort
                    if isinstance(staged_effort, str) and staged_effort
                    else None,
                    state="staged",
                )
                staged = await asyncio.to_thread(
                    stage_pending_model_pick,
                    bridge_dir,
                    record,
                    expected_pick_id=existing_pick.pick_id if existing_pick is not None else None,
                )
                if not staged:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_model_switch_pending",
                            "detail": (
                                "The previous model switch needs reconciliation "
                                "before selecting another model."
                            ),
                        },
                    ), settings
                # Only the matching completed turn can confirm the provider.
                return JSONResponse(
                    status_code=202,
                    content={
                        "deferred": True,
                        "state": "deferred",
                        "model": target_model,
                        "previous_model": previous_model,
                        **({"effort": record.effort} if record.effort is not None else {}),
                    },
                ), settings
            if not virgin_empty_route_switch:
                cleared = await asyncio.to_thread(
                    cancel_observed_pending_model_pick,
                    bridge_dir,
                    expected_pick_id=existing_pick.pick_id if existing_pick is not None else None,
                )
                if not cleared:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "codex_native_model_switch_pending",
                            "detail": (
                                "The previous model switch needs reconciliation "
                                "before selecting another model."
                            ),
                        },
                    ), settings
        model = None
        unmirrored: dict[str, str] = {}
        if "model" in settings or "effort" in settings:
            # A failed config write must not make the stale value the next update's base.
            # The record takes a cross-process file lock, so keep it off the event loop.
            unmirrored = await asyncio.to_thread(_unmirrored_codex_settings, bridge_dir)
            model = (
                settings.get("model")
                or unmirrored.get("model")
                or read_codex_config_model(bridge_dir)
            )
        if "effort" in settings and settings["effort"] is None and not isinstance(model, str):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_input",
                    "detail": "Codex effort reset requires a current model",
                },
            ), settings
        if isinstance(settings.get("effort"), str) and not isinstance(model, str):
            _logger.warning(
                "Codex-native effort change without a known model skips validation for session=%s",
                conv_id,
                extra={"session_id": conv_id},
            )
        pre_assessment: Any = None
        prior_binding: Any = None
        prewritten_binding: Any = None
        binding_prewritten = False
        source_home: Path | None = None
        effort = None
        if "model" in settings or "effort" in settings:
            # An omitted effort inherits the current setting. A null selects the route default.
            requested_effort = (
                settings["effort"]
                if "effort" in settings
                else unmirrored.get("effort") or read_codex_config_effort(bridge_dir)
            )
            effort = requested_effort if isinstance(requested_effort, str) else None
        if isinstance(model, str) and "/" in model:
            from omnigent.harnesses.codex_native.app_server import resolve_native_codex_launch
            from omnigent.harnesses.codex_native.local_route_guard import (
                CodexRoutedModelAssessment,
                CodexRoutedModelUnavailableError,
                assess_codex_routed_model_pick,
                read_routed_namespace_binding,
            )
            from omnigent.inner.codex_executor import _codex_home_config_source_from_env

            prior_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
            namespace = model.partition("/")[0]
            binding_required = (
                prior_binding is not None
                and prior_binding.namespace == namespace
                and prior_binding.binding_ref is not None
            )
            try:
                spec = await _resolve_session_agent_spec(conv_id)
                if spec is not None:
                    launch = await asyncio.to_thread(
                        resolve_native_codex_launch, model=None, spec=spec
                    )
                    source_home = _codex_home_config_source_from_env()
                    session_home = Path(state.codex_home)
                    pre_assessment = await asyncio.to_thread(
                        assess_codex_routed_model_pick,
                        model,
                        launch=launch,
                        source_home=source_home,
                        codex_home=(
                            session_home if (session_home / "config.toml").is_file() else None
                        ),
                        bridge_dir=bridge_dir,
                        harness="codex-native",
                        effort=effort,
                        thread_id=state.thread_id,
                        allow_alias_reselect=isinstance(settings.get("model"), str),
                    )
            except Exception:
                _logger.warning(
                    "Could not validate routed model selection for session=%s",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
            if binding_required and (
                pre_assessment is None
                or (not pre_assessment.blocks_launch and pre_assessment.binding_ref is None)
            ):
                pre_assessment = CodexRoutedModelAssessment(
                    status="unavailable",
                    reason="binding_unverified",
                    pick=model,
                    namespace=namespace,
                )
            if pre_assessment is not None and pre_assessment.blocks_launch:
                retry_binding = pre_assessment.reason == "binding_unverified"
                return (
                    JSONResponse(
                        status_code=503 if retry_binding else 409,
                        content={
                            "error": "codex_routed_model_unavailable",
                            "detail": str(CodexRoutedModelUnavailableError(pre_assessment)),
                        },
                    ),
                    {} if retry_binding else settings,
                )
        if reset_binding is not None and (
            prior_binding != reset_binding
            or pre_assessment is None
            or pre_assessment.reason != "auto_route"
        ):
            return JSONResponse(
                status_code=409, content={"error": "codex_automatic_route_unavailable"}
            ), {}
        reset_intent = None
        if reset_binding is not None:
            from omnigent.harnesses.codex_native.bridge import (
                CODEX_APP_SERVER_STOPPED,
                read_bridge_startup_failure,
            )

            # A stopped bridge will be recreated from the saved Default.
            # Connection refusal alone does not establish that its owner exited.
            if (
                _AUTO_CODEX_APP_SERVERS.get(conv_id) is None
                and read_bridge_startup_failure(bridge_dir) == CODEX_APP_SERVER_STOPPED
            ):
                if await asyncio.to_thread(
                    _clear_routed_binding_if_current,
                    bridge_dir,
                    state,
                    expected_binding=reset_binding,
                ):
                    return Response(status_code=204), {}
                return JSONResponse(
                    status_code=409, content={"error": "codex_route_reset_unconfirmed"}
                ), {}

        async def _rollback_prewritten_routed_binding() -> None:
            if prewritten_binding is None:
                return
            from omnigent.harnesses.codex_native.local_route_guard import (
                clear_routed_namespace_binding,
                read_routed_namespace_binding,
                write_routed_namespace_binding,
            )

            current_binding = await asyncio.to_thread(read_routed_namespace_binding, bridge_dir)
            if current_binding != prewritten_binding:
                # A concurrent writer replaced the prewritten binding; leave it alone.
                return
            if prior_binding is not None:
                restored = await asyncio.to_thread(
                    write_routed_namespace_binding,
                    bridge_dir,
                    prior_binding,
                    expected_binding=prewritten_binding,
                )
                if not restored:
                    _logger.warning(
                        "Could not restore prewritten Codex routed namespace binding "
                        "for session=%s",
                        conv_id,
                        extra={"session_id": conv_id},
                    )
            else:
                await asyncio.to_thread(
                    clear_routed_namespace_binding, bridge_dir, expected_binding=prewritten_binding
                )

        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        failed_backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        control_deadline = asyncio.get_running_loop().time() + _CODEX_SETTINGS_CONTROL_TIMEOUT_S
        try:
            try:
                await asyncio.wait_for(
                    codex_client.connect(),
                    timeout=max(0.0, control_deadline - asyncio.get_running_loop().time()),
                )
            except (ConnectionRefusedError, FileNotFoundError):
                if not retry_unreachable:
                    raise
                # No settings request was sent. Recreate this owned launch once,
                # sharing the original readiness budget with cleanup and startup.
                retired = await asyncio.wait_for(
                    _close_unreachable_owned_codex(conv_id, state, bridge_dir, failed_backend),
                    timeout=ready_deadline - asyncio.get_running_loop().time(),
                )
                if not retired:
                    raise
                return await _apply_codex_native_settings_update(
                    conv_id,
                    settings,
                    legacy_server=legacy_server,
                    ready_deadline=ready_deadline,
                    retry_unreachable=False,
                )
            if "model" in settings or "effort" in settings:
                if pre_assessment is not None and pre_assessment.harness is not None:
                    resolved_effort = pre_assessment.resolved_effort
                    if isinstance(effort, str) and resolved_effort != effort:
                        raise ValueError("The router did not confirm the requested Codex effort")
                    if "effort" in settings and resolved_effort is None:
                        raise ValueError("The routed Codex model did not provide a default effort")
                    if resolved_effort is not None:
                        settings["effort"] = resolved_effort
                elif isinstance(model, str):
                    if "model" in settings and "effort" not in settings and effort is None:
                        effort = effort_for_model_switch(None, model)
                    if isinstance(effort, str) or "effort" in settings:
                        settings["effort"] = await resolve_codex_effort_for_model(
                            codex_client, effort, model, transport=state.socket_path
                        )
            if (
                pre_assessment is not None
                and source_home is not None
                and pre_assessment.resolved_target is not None
                and pre_assessment.target_kind is not None
                and pre_assessment.route_home is not None
                and pre_assessment.port is not None
                and pre_assessment.zone is not None
                and pre_assessment.namespace is not None
                and pre_assessment.pick is not None
            ):
                from omnigent.harnesses.codex_native.local_route_guard import (
                    CodexRoutedModelUnavailableError,
                    RoutedNamespaceBinding,
                    write_routed_namespace_binding,
                )

                new_binding = RoutedNamespaceBinding(
                    pick=pre_assessment.pick,
                    namespace=pre_assessment.namespace,
                    kind=pre_assessment.target_kind,
                    target=pre_assessment.resolved_target,
                    route_home=str(pre_assessment.route_home.absolute()),
                    source_home=str(source_home.resolve()),
                    port=pre_assessment.port,
                    zone=pre_assessment.zone,
                    host=pre_assessment.host,
                    harness=pre_assessment.harness or "codex-native",
                    policy_revision=pre_assessment.policy_revision,
                    readiness_generation=pre_assessment.readiness_generation,
                    binding_ref=pre_assessment.binding_ref,
                    snapshot_id=pre_assessment.snapshot_id,
                    thread_id=state.thread_id,
                    requested_effort=effort,
                    resolved_effort=pre_assessment.resolved_effort,
                )
                wrote = await asyncio.to_thread(
                    write_routed_namespace_binding, bridge_dir, new_binding
                )
                if not wrote and (
                    pre_assessment.binding_ref or pre_assessment.target_kind == "alias"
                ):
                    failed_assessment = dataclasses.replace(
                        pre_assessment,
                        status="unavailable",
                        reason="binding_write_failed",
                        launched_model=None,
                    )
                    return (
                        JSONResponse(
                            status_code=503,
                            content={
                                "error": "codex_routed_binding_write_failed",
                                "detail": str(CodexRoutedModelUnavailableError(failed_assessment)),
                            },
                        ),
                        settings,
                    )
                binding_prewritten = bool(wrote)
                if binding_prewritten:
                    prewritten_binding = new_binding
            if reset_binding is not None:
                reset_intent = await asyncio.to_thread(
                    _record_uncertain_settings_update,
                    bridge_dir,
                    state,
                    requested_model=model if isinstance(model, str) else None,
                    requested_effort=None,
                    prior_binding=reset_binding,
                    pending_binding=None,
                    automatic_reset=True,
                )
                if reset_intent is None:
                    raise RuntimeError("Could not record the automatic Codex model change")
            update_pending = False
            try:
                async with asyncio.timeout(
                    min(
                        _LEGACY_SERVER_UPDATE_TIMEOUT_S,
                        max(0.0, control_deadline - asyncio.get_running_loop().time()),
                    )
                ):

                    async def _verify_virgin_empty_thread_still_eligible(
                        client: Any,
                        *,
                        allow_thread_not_found: bool,
                    ) -> JSONResponse | None:
                        current_state = await asyncio.to_thread(read_bridge_state, bridge_dir)
                        if (
                            current_state is None
                            or kit_binding is None
                            or kit_config is None
                            or (
                                current_state.session_id,
                                current_state.thread_id,
                                current_state.socket_path,
                                current_state.codex_home,
                                current_state.active_turn_revision,
                            )
                            != (
                                state.session_id,
                                state.thread_id,
                                state.socket_path,
                                state.codex_home,
                                state.active_turn_revision,
                            )
                            or not _is_virgin_idle_bridge_state(current_state)
                            or not verify_kit_bridge_instance(
                                bridge_dir, kit_binding, current_state, client
                            )
                        ):
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "codex_native_settings_update_failed",
                                    "detail": (
                                        "Selection not applied. "
                                        "The Codex thread is no longer idle."
                                    ),
                                },
                            )
                        try:
                            thread_reply = await client.request(
                                "thread/read",
                                {"threadId": state.thread_id, "includeTurns": True},
                            )
                        except CodexAppServerResponseError as exc:
                            if (
                                allow_thread_not_found
                                and exc.code == -32600
                                and exc.message == f"thread not found: {state.thread_id}"
                            ):
                                raise
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "codex_native_settings_update_failed",
                                    "detail": (
                                        "Selection not applied. Cannot confirm empty thread state."
                                    ),
                                },
                            )
                        thread_result = thread_reply.get("result")
                        thread_obj = (
                            thread_result.get("thread")
                            if isinstance(thread_result, dict)
                            else None
                        )
                        thread_turns = (
                            thread_obj.get("turns") if isinstance(thread_obj, dict) else None
                        )
                        if not isinstance(thread_turns, list) or thread_turns:
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "codex_native_settings_update_failed",
                                    "detail": (
                                        "Selection not applied. "
                                        "The Codex thread already has turns."
                                    ),
                                },
                            )
                        try:
                            rechecked_route = await query_kit_thread_route(
                                kit_config, state.thread_id, require_row=False
                            )
                        except KitSessionHomeRefused as exc:
                            return JSONResponse(
                                status_code=503,
                                content={
                                    "error": "codex_native_settings_update_failed",
                                    "detail": str(exc),
                                },
                            )
                        if rechecked_route is not None:
                            return JSONResponse(
                                status_code=409,
                                content={
                                    "error": "codex_native_settings_update_failed",
                                    "detail": (
                                        "Selection not applied. The Codex thread route changed."
                                    ),
                                },
                            )
                        return None

                    params = {"threadId": state.thread_id, **settings}
                    try:
                        if virgin_empty_route_switch:
                            refusal = await _verify_virgin_empty_thread_still_eligible(
                                codex_client, allow_thread_not_found=True
                            )
                            if refusal is not None:
                                if binding_prewritten:
                                    await _rollback_prewritten_routed_binding()
                                return refusal, settings
                        update_pending = True
                        reply = await codex_client.request("thread/settings/update", params)
                        if resetting:
                            result = reply.get("result")
                            if (
                                reply.get("error") is not None
                                or not isinstance(result, dict)
                                or result.get("model", model) != model
                                or result.get("threadId", state.thread_id) != state.thread_id
                            ):
                                raise RuntimeError("Codex did not confirm the automatic model")
                    except CodexAppServerResponseError as exc:
                        if (
                            resetting
                            or exc.code != -32600
                            or exc.message != f"thread not found: {state.thread_id}"
                        ):
                            raise
                        # This rejection confirms nothing applied. Resume the
                        # saved thread and retry once within the same budget.
                        update_pending = False
                        await codex_client.request(
                            "thread/resume", {"threadId": state.thread_id, "excludeTurns": True}
                        )
                        if virgin_empty_route_switch:
                            refusal = await _verify_virgin_empty_thread_still_eligible(
                                codex_client, allow_thread_not_found=False
                            )
                            if refusal is not None:
                                if binding_prewritten:
                                    await _rollback_prewritten_routed_binding()
                                return refusal, settings
                        update_pending = True
                        await codex_client.request("thread/settings/update", params)
            except TimeoutError:
                if not update_pending:
                    raise
                # Codex may still apply the update, so this is not a refusal.
                _logger.warning(
                    "Codex-native thread/settings/update timed out for session=%s",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return JSONResponse(
                    status_code=504,
                    content={
                        "error": "codex_native_settings_update_timeout",
                        "detail": "Codex did not confirm the settings update in time.",
                    },
                ), settings
        except Exception as exc:
            if reset_intent is not None:
                if not isinstance(exc, CodexAppServerResponseError):
                    return JSONResponse(
                        status_code=504, content={"error": "codex_native_settings_update_timeout"}
                    ), settings
                await asyncio.to_thread(
                    _clear_uncertain_settings_update_if_matching,
                    bridge_dir,
                    state,
                    expected_intent_id=reset_intent,
                )
            if binding_prewritten:
                await _rollback_prewritten_routed_binding()
            _logger.warning(
                "Codex-native thread/settings/update failed for session=%s thread=%s settings=%s",
                conv_id,
                state.thread_id,
                sorted(settings),
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="codex-native settings update"
                    ),
                },
            ), settings
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    codex_client.close(), timeout=_CODEX_SETTINGS_CLOSE_TIMEOUT_S
                )
        applied: dict[str, str] = {}
        model = settings.get("model")
        if isinstance(model, str):
            applied["model"] = model
        effort = settings.get("effort")
        if isinstance(effort, str) and effort:
            _session_reasoning_effort[conv_id] = effort
            applied["effort"] = effort
        tier = settings.get("serviceTier")
        if isinstance(tier, str):
            applied["service_tier"] = tier
        if applied:
            failed = await asyncio.to_thread(mirror_applied_codex_settings, bridge_dir, applied)
            for key in failed:
                _logger.warning("Could not mirror Codex %s for session=%s", key, conv_id)
        if reset_binding is not None:
            if not await asyncio.to_thread(
                _clear_routed_binding_if_current, bridge_dir, state, expected_binding=reset_binding
            ) or not await asyncio.to_thread(
                _clear_uncertain_settings_update_if_matching,
                bridge_dir,
                state,
                expected_intent_id=reset_intent,
            ):
                return JSONResponse(
                    status_code=504, content={"error": "codex_native_settings_update_timeout"}
                ), settings
        elif isinstance(model, str) and (
            not model.strip()
            or "/" not in model
            or (
                pre_assessment is not None
                and (
                    pre_assessment.status == "not_applicable"
                    or pre_assessment.reason == "auto_route"
                )
            )
        ):
            from omnigent.harnesses.codex_native.local_route_guard import (
                clear_routed_namespace_binding,
            )

            await asyncio.to_thread(clear_routed_namespace_binding, bridge_dir)
        if isinstance(effort, str) and effort:
            # Codex emits no settings notification when normalization leaves
            # its effort unchanged, so confirm the applied value explicitly.
            if server_client is not None:
                try:
                    mirrored = await server_client.post(
                        f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}/events",
                        json={
                            "type": "external_reasoning_effort_change",
                            "data": {"reasoning_effort": effort},
                        },
                        timeout=5.0,
                    )
                    if mirrored.status_code >= 400:
                        _logger.warning(
                            "Could not mirror applied Codex effort for session=%s: HTTP %s",
                            conv_id,
                            mirrored.status_code,
                        )
                except (httpx.HTTPError, ConnectionError, DatabricksAuthError):
                    _logger.warning(
                        "Could not mirror applied Codex effort for session=%s",
                        conv_id,
                        exc_info=True,
                    )
        headers = {"X-Omnigent-Model-Applied": "true"} if "model" in applied else None
        return Response(status_code=204, headers=headers), settings

    async def _codex_native_model_and_effort_for_settings_update(
        conv_id: str,
    ) -> tuple[str | None, str | None]:
        model: str | None = None
        effort: str | None = None
        if server_client is not None:
            try:
                resp = await server_client.get(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                    params=_SESSION_METADATA_PARAMS,
                    timeout=10.0,
                )
                if resp.status_code == 200:
                    snapshot = resp.json()
                    if isinstance(snapshot, dict):
                        # ``llm_model`` is the harness's own report — the model
                        # the pane is actually on. ``model_override`` is only a
                        # request and may predate a relaunch or an unconfirmed
                        # switch, so it is the fallback, not the lead: a
                        # plan-mode toggle must re-assert the pane's real
                        # model, never resurrect a stale ask.
                        raw_model = snapshot.get("llm_model") or snapshot.get("model_override")
                        if isinstance(raw_model, str) and raw_model.strip():
                            model = raw_model.strip()
                        raw_effort = snapshot.get("reasoning_effort")
                        if isinstance(raw_effort, str) and raw_effort.strip():
                            effort = raw_effort.strip()
            except (httpx.HTTPError, RuntimeError, ValueError):
                _logger.warning(
                    "Codex-native plan-mode update could not fetch session snapshot for %s",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )

        if model is None:
            model = _codex_native_model_from_spec(_session_spec_cache.get(conv_id))
        return model, effort

    async def _handle_codex_native_plan_mode_change(
        conv_id: str,
        *,
        enabled: bool,
    ) -> Response:
        state = await _codex_native_bridge_state_for_session(conv_id, action="plan-mode update")
        if state is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native plan-mode update requires a loaded Codex bridge.",
                },
            )
        model, effort = await _codex_native_model_and_effort_for_settings_update(conv_id)
        if model is None:
            _logger.warning(
                "Codex-native plan-mode update skipped for %s: current model is unknown",
                conv_id,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_settings_update_failed",
                    "detail": "Codex-native plan-mode update requires a current model.",
                },
            )
        # A non-null developer_instructions here replaces the mode's built-in
        # prompt; the agent's instructions already ride the additive config key.
        return await _handle_codex_native_settings_update(
            conv_id,
            {
                "collaborationMode": {
                    "mode": "plan" if enabled else "default",
                    "settings": {
                        "model": model,
                        "reasoning_effort": effort,
                        "developer_instructions": None,
                    },
                },
            },
        )

    async def _stop_codex_native_helpers(
        conv_id: str,
        reason: str = "tightening",
        discovered: dict[str, dict[str, str | None]] | None = None,
    ) -> bool:
        try:
            async with asyncio.timeout(_CODEX_HELPER_STOP_TOTAL_TIMEOUT_S):
                return await _stop_codex_native_helpers_within_budget(conv_id, reason, discovered)
        except TimeoutError:
            _logger.warning("Codex helper stop deadline expired for %s; stop unconfirmed", conv_id)
            return False

    async def _stop_codex_native_helpers_within_budget(
        conv_id: str,
        reason: str = "tightening",
        discovered: dict[str, dict[str, str | None]] | None = None,
    ) -> bool:
        discovered = discovered or {}
        lock = _codex_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock())
        async with lock:
            from omnigent.harnesses.codex_native.app_server import client_for_transport
            from omnigent.harnesses.codex_native.bridge import (
                clear_active_child_turns,
                read_active_child_turns,
            )
            from omnigent.inner import _proc
            from omnigent.runner.native.orchestration import (
                _AUTO_CODEX_APP_SERVERS,
                teardown_codex_native_app_server,
            )

            backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
            incarnation = getattr(backend, "resident_incarnation_id", None)

            def owns_backend() -> bool:
                current = _AUTO_CODEX_APP_SERVERS.get(conv_id)
                return (current is None or current is backend) and getattr(
                    backend, "resident_incarnation_id", None
                ) == incarnation

            bridge, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                conv_id, action="helper revocation"
            )
            inventory_unknown = reason == "recovery"
            children = dict(discovered)
            try:
                children.update(read_active_child_turns(bridge_dir, strict=True))
            except FileNotFoundError:
                inventory_unknown |= bool(getattr(bridge, "helper_stop_pending", False))
            except (OSError, ValueError):
                inventory_unknown = True
            if not owns_backend():
                return False
            from omnigent.runner.subagent_work import list_active_codex_native_work

            for entry in list_active_codex_native_work(conv_id):
                entry.parent_turn_consumed = True
            if (
                not children
                and not list_active_codex_native_work(conv_id)
                and not getattr(bridge, "helper_stop_pending", False)
                and not inventory_unknown
            ):
                return True
            confirmed = False
            try:
                async with asyncio.timeout(_CODEX_HELPER_STOP_TIMEOUT_S):
                    if not inventory_unknown and not discovered and bridge is not None:
                        client = client_for_transport(
                            bridge.socket_path, client_name="omnigent-codex-native-runner"
                        )
                        try:
                            await client.connect()
                            for tid, info in read_active_child_turns(
                                bridge_dir, strict=True
                            ).items():
                                if not info.get("turn_id"):
                                    break
                                await client.request(
                                    "turn/interrupt", {"threadId": tid, "turnId": info["turn_id"]}
                                )
                            else:
                                while read_active_child_turns(
                                    bridge_dir
                                ) or list_active_codex_native_work(conv_id):
                                    await asyncio.sleep(_CODEX_HELPER_STOP_POLL_S)
                                confirmed = True
                        finally:
                            with contextlib.suppress(Exception):
                                await asyncio.wait_for(
                                    client.close(), timeout=_CODEX_HELPER_STOP_POLL_S
                                )
            except (TimeoutError, OSError, ValueError, RuntimeError):
                pass
            retired = not confirmed
            if retired:
                # Capture before closing: shell commands may own separate process groups.
                identities: dict[int, float] = {}
                try:
                    if (
                        owns_backend()
                        and backend is not None
                        and backend.proc is not None
                        and backend.proc.returncode is None
                    ):
                        identities = await asyncio.to_thread(
                            _proc.snapshot_process_tree,
                            backend.proc.pid,
                            backend.process_start_stamp,
                        )
                except (OSError, RuntimeError, psutil.Error):
                    pass
                if not owns_backend():
                    return False
                try:
                    async with asyncio.timeout(_CODEX_HELPER_CLOSE_TIMEOUT_S):
                        await teardown_codex_native_app_server(conv_id, clear_helpers=False)
                except (TimeoutError, RuntimeError):
                    pass
                await asyncio.to_thread(_proc._signal_identities, identities, force=False)
                await asyncio.sleep(_CODEX_HELPER_PROCESS_GRACE_S)
                await asyncio.to_thread(_proc._signal_identities, identities, force=True)
                await asyncio.sleep(_CODEX_HELPER_PROCESS_GRACE_S)
                survivors = await asyncio.to_thread(_proc.surviving_process_snapshot, identities)
                confirmed = bool(identities) and not survivors
                if backend is not None and confirmed and owns_backend():
                    # Complete the existing close receipt after the snapshotted survivors exit.
                    with contextlib.suppress(TimeoutError, RuntimeError):
                        async with asyncio.timeout(_CODEX_HELPER_CLOSE_TIMEOUT_S):
                            await backend.close()
                if owns_backend():
                    from omnigent.harnesses.codex_native.bridge import (
                        record_app_server_stopped,
                        write_bridge_startup_error,
                    )

                    if confirmed:
                        record_app_server_stopped(bridge_dir)
                    else:
                        write_bridge_startup_error(
                            bridge_dir,
                            "Helper stop is unconfirmed; reconnect the Codex backend.",
                            code="codex_helpers_stop_unconfirmed",
                        )
                if survivors:
                    reason += f"; unconfirmed process PIDs: {sorted(survivors)}"
            try:
                async with asyncio.timeout(_CODEX_HELPER_CLOSE_TIMEOUT_S):
                    confirmed = await _finish_codex_native_helpers(
                        conv_id, bridge_dir, reason, confirmed, children, owns_backend, retired
                    )
            except TimeoutError:
                confirmed = False
            if retired and owns_backend():
                clear_active_child_turns(bridge_dir)
            return confirmed

    async def _current_codex_native_approval_mode(conv_id: str) -> str | None:
        from omnigent.codex_approval_modes import codex_permission_preset_from_thread_settings
        from omnigent.harnesses.codex_native.app_server import client_for_transport
        from omnigent.harnesses.codex_native.bridge import read_active_child_turns

        client = None
        try:
            async with asyncio.timeout(_CODEX_HELPER_STOP_TIMEOUT_S):
                bridge, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
                    conv_id, action="current helper authority"
                )
                from omnigent.runner.subagent_work import list_active_codex_native_work

                if not read_active_child_turns(bridge_dir) and not list_active_codex_native_work(
                    conv_id
                ):
                    return "full-access"
                if bridge is None:
                    return None
                client = client_for_transport(
                    bridge.socket_path, client_name="omnigent-codex-native-runner"
                )
                await client.connect()
                response = await client.request("thread/resume", {"threadId": bridge.thread_id})
                result = response.get("result")
                return codex_permission_preset_from_thread_settings(result)
        except Exception:
            _logger.warning(
                "Current Codex authority could not be confirmed for %s", conv_id, exc_info=True
            )
            return None
        finally:
            if client is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.close(), timeout=_CODEX_HELPER_STOP_POLL_S)

    async def _handle_codex_native_approval_mode_change(
        conv_id: str,
        mode: str,
    ) -> Response:
        # A turn started between popup selection and confirmation can inherit
        # the old workspace sandbox and the new "never" policy. Codex then
        # refuses MCP calls even though the thread reports Full Access.
        return await _run_idle_control(
            conv_id,
            "codex_native_approval_mode_session_gone",
            "codex_native_approval_mode_busy",
            lambda: _switch_codex_native_approval_mode(conv_id, mode),
            busy_detail=_CODEX_APPROVAL_BUSY_DETAIL,
        )

    async def _switch_codex_native_approval_mode(
        conv_id: str,
        mode: str,
    ) -> Response:
        # Codex switches approval stance through its own /permissions popup, not
        # thread/settings/update (that RPC drives model/effort but no-ops for
        # approval). So drive the popup by keystroke into the codex tmux pane —
        # the same channel /compact uses — reading the popup to find the preset's
        # menu digit (row positions vary by codex build/platform, so we discover
        # it rather than hardcode it) and confirming Codex echoed the switch.
        from omnigent.codex_approval_modes import codex_permission_preset

        preset = codex_permission_preset(mode)
        if preset is None:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_input",
                    "detail": f"Unknown codex approval mode {mode!r}",
                },
            )
        registry = resource_registry.terminal_registry
        instance = registry.get_native(conv_id, "codex", "main") if registry is not None else None
        if instance is None or not instance.running:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": "Codex terminal is not running; reconnect first.",
                },
            )
        state = await _codex_native_bridge_state_for_session(
            conv_id, action="approval mode change", missing_state_log_level=logging.DEBUG
        )
        if state is not None and state.active_turn_id is not None:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "codex_native_approval_mode_busy",
                    "detail": _CODEX_APPROVAL_BUSY_DETAIL,
                },
            )
        previous_mode = await _current_codex_native_approval_mode(conv_id)
        if previous_mode is None and preset.value != "full-access":
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_authority_unavailable",
                    "detail": "Current mode could not be read; retry the switch.",
                },
            )
        # Cancelling a request cannot retract keystrokes in a worker thread.
        # Keep the input gate until confirmation and any helper revocation finish.
        switch = asyncio.create_task(
            _apply_codex_permission_preset(conv_id, instance, state, preset, previous_mode)
        )
        try:
            return await asyncio.shield(switch)
        except asyncio.CancelledError:
            # Tunnel teardown can cancel the same dispatch again.
            while not switch.done():
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.shield(switch)
            if not switch.cancelled():
                switch.exception()
            raise

    async def _apply_codex_permission_preset(
        conv_id: str,
        instance: TerminalInstance,
        state: CodexNativeBridgeState | None,
        preset: CodexPermissionPreset,
        previous_mode: str | None,
    ) -> Response:
        try:
            offered = await asyncio.to_thread(
                _inject_codex_permission_mode,
                str(instance.socket_path),
                instance.tmux_target,
                label=preset.label,
                needs_confirm=preset.needs_confirm,
            )
            # Confirm the switch landed before reporting success — the injection
            # is otherwise fire-and-forget, so a slow-rendering popup would leave
            # the label claiming a mode the TUI never entered.
            confirmed = offered and await asyncio.to_thread(
                _codex_permission_mode_confirmed,
                str(instance.socket_path),
                instance.tmux_target,
                preset.label,
            )
        except _CodexPermissionSwitchRefused as exc:
            return JSONResponse(
                status_code=503,
                content={"error": "codex_native_approval_mode_failed", "detail": str(exc)},
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="codex-native approval mode change"
                    ),
                },
            )
        if not offered:
            # The popup was read but had no row for this preset. Codex lists Read
            # Only only when the session runs with a read-only permission profile,
            # so point the user at the reachable path instead of a phantom switch.
            if preset.value == "read-only":
                detail = (
                    "Codex's /permissions popup doesn't offer Read Only on this "
                    "platform — Codex lists it only on Windows or when a permission "
                    "profile is active. To run read-only, start a new session in "
                    "read-only mode."
                )
            else:
                detail = (
                    f"Codex's /permissions popup on this session doesn't offer {preset.label!r}."
                )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_unsupported",
                    "detail": detail,
                },
            )
        if not confirmed:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_approval_mode_failed",
                    "detail": (
                        f"Codex didn't confirm the switch to {preset.label!r} within "
                        f"{_CODEX_PERMISSION_CONFIRM_BUDGET_S:g}s; please try again."
                    ),
                },
            )
        if preset.value in {"ask-for-approval", "approve-for-me"}:
            try:
                bridge = await _codex_native_bridge_state_for_session(
                    conv_id, action="permission profile"
                )
            except Exception:
                _logger.warning("Failed to read Codex permission profile", exc_info=True)
                bridge = None
            if bridge is not None and bridge.permission_profile:
                from omnigent.harnesses.codex_native.app_server import (
                    apply_codex_thread_permissions,
                )

                try:
                    selected = await asyncio.to_thread(
                        _inject_codex_permission_mode,
                        str(instance.socket_path),
                        instance.tmux_target,
                        label="omnigent-workspace",
                        needs_confirm=False,
                    )
                    if not selected:
                        _logger.warning("Codex permissions popup did not list omnigent-workspace")
                except Exception:
                    _logger.warning("Failed to select Codex permission profile row", exc_info=True)
                try:
                    await asyncio.wait_for(
                        apply_codex_thread_permissions(
                            bridge.socket_path, bridge.thread_id, bridge.permission_profile
                        ),
                        timeout=_CODEX_HELPER_STOP_TIMEOUT_S,
                    )
                except Exception:
                    _logger.warning("Failed to apply Codex permission profile", exc_info=True)
        from omnigent.sdk_permission_modes import codex_approval_mode_tightens

        if preset.value != "full-access" and codex_approval_mode_tightens(
            previous_mode, preset.value
        ):
            if not await _stop_codex_native_helpers(conv_id):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": "codex_helper_stop_pending",
                        "detail": (
                            "Mode saved for the next turn; some helper stops are unconfirmed."
                        ),
                    },
                )
        payload: _JsonObject = {"approval_mode": preset.value}
        if state is not None:
            observed = await _read_codex_native_permission_observation(state)
            if observed is not None and observed.mode == preset.value:
                payload["permission_observation"] = observed.to_payload()
        return JSONResponse(status_code=200, content=payload)

    async def _codex_native_model_options(
        conv_id: str, *, retry_unreachable: bool = True
    ) -> list[_JsonObject]:
        from omnigent.harnesses.codex_native.app_server import (
            _codex_current_route_identity,
            client_for_transport,
            codex_catalog_is_packaged,
            list_codex_model_options,
            mark_launch_default,
        )
        from omnigent.harnesses.codex_native.bridge import (
            bridge_dir_for_codex_home,
            read_codex_home_config_model,
        )
        from omnigent.harnesses.codex_native.local_route_guard import (
            is_local_codex_router_url,
            read_codex_home_provider_identity,
        )
        from omnigent.runner.native.orchestration import _AUTO_CODEX_APP_SERVERS

        state, bridge_dir = await _codex_native_bridge_state_and_dir_for_session(
            conv_id,
            action="model options",
            missing_state_log_level=logging.DEBUG,
        )
        if state is None:
            raise _CodexNativeModelOptionsNotReady("Codex-native model options are not ready yet.")
        codex_home = Path(state.codex_home)
        active_bridge_dir = (
            bridge_dir if bridge_dir is not None else bridge_dir_for_codex_home(codex_home)
        )
        unmirrored = await asyncio.to_thread(_unmirrored_codex_settings, active_bridge_dir)
        active_model = unmirrored.get("model") or await asyncio.to_thread(
            read_codex_home_config_model,
            codex_home,
        )
        pre_route_identity = (await asyncio.to_thread(_codex_current_route_identity)) or "none"
        pre_session_provider, pre_session_url, pre_session_ok = await asyncio.to_thread(
            read_codex_home_provider_identity, codex_home
        )
        # A running session's provider can differ from the current launch defaults.
        # Only probe Kit when the existing home points at the local Codex router.
        if pre_session_ok and is_local_codex_router_url(pre_session_url):
            try:
                from omnigent.harnesses.codex_native.app_server import (
                    NativeCodexLaunch,
                    _kit_catalog_needs_relay_fallback_refresh,
                    resolve_native_codex_launch,
                )
                from omnigent.harnesses.codex_native.kit_cx_catalog import (
                    fetch_kit_cx_catalog,
                    kit_cx_capabilities,
                )
                from omnigent.harnesses.codex_native.local_route_guard import (
                    resolve_local_router_context,
                )
                from omnigent.inner.codex_executor import _codex_home_config_source_from_env

                spec = await _resolve_session_agent_spec(conv_id)
                try:
                    launch = await asyncio.to_thread(
                        resolve_native_codex_launch, model=None, spec=spec
                    )
                except Exception:
                    if spec is not None:
                        raise
                    launch = NativeCodexLaunch([], None, None)
                router_ctx = await asyncio.to_thread(
                    resolve_local_router_context,
                    launch,
                    source_home=_codex_home_config_source_from_env(),
                    codex_home=codex_home,
                )
                if router_ctx is not None:
                    caps = await asyncio.to_thread(kit_cx_capabilities)
                    if caps.catalog:
                        kit_result = await asyncio.to_thread(
                            fetch_kit_cx_catalog,
                            router_ctx[0],
                            harness="codex-native",
                            refresh=None,
                            command=caps.command,
                        )
                        if kit_result is not None and _kit_catalog_needs_relay_fallback_refresh(
                            getattr(kit_result, "raw", None)
                        ):
                            refreshed = await asyncio.to_thread(
                                fetch_kit_cx_catalog,
                                router_ctx[0],
                                harness="codex-native",
                                refresh="force",
                                command=caps.command,
                            )
                            if refreshed is not None:
                                kit_result = refreshed
                        if kit_result is not None:
                            return mark_launch_default(kit_result.rows, active_model)
                        raise _CodexNativeModelOptionsNotReady(
                            "Codex-native Kit model catalog is unavailable."
                        )
            except _CodexNativeModelOptionsNotReady:
                raise
            except Exception as exc:
                raise _CodexNativeModelOptionsNotReady(
                    "Codex-native Kit model catalog is unavailable."
                ) from exc

        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        failed_backend = _AUTO_CODEX_APP_SERVERS.get(conv_id)
        try:
            try:
                await codex_client.connect()
            except (ConnectionRefusedError, FileNotFoundError):
                if not retry_unreachable:
                    raise
                # Only retire the same stopped, owned launch. Its replacement and
                # the one catalog retry share a single recovery budget.
                async with asyncio.timeout(_CODEX_SETTINGS_READY_TIMEOUT_S):
                    if not await _close_unreachable_owned_codex(
                        conv_id, state, bridge_dir, failed_backend
                    ):
                        raise
                    if await _ready_codex_bridge_for_settings(conv_id) is None:
                        raise _CodexNativeModelOptionsNotReady(
                            "Codex-native model options are not ready yet."
                        ) from None
                    return await _codex_native_model_options(conv_id, retry_unreachable=False)
            rows = await list_codex_model_options(codex_client)
            try:
                # Leave time for the runner response within the server's
                # five-second model-options request budget.
                async with asyncio.timeout(2):
                    packaged_only = await codex_catalog_is_packaged(
                        rows, codex_home=codex_home, live_client=codex_client
                    )
            except TimeoutError as exc:
                raise _CodexNativeModelOptionsNotReady(
                    "Codex model catalog could not be verified yet."
                ) from exc
            if packaged_only:
                # A resumed session may use a different provider from the
                # host's current default, so its launch catalog is ambiguous.
                raise _CodexNativeModelOptionsNotReady("Codex model catalog is unavailable.")
        finally:
            with contextlib.suppress(Exception):
                await codex_client.close()
        marked = mark_launch_default(rows, active_model)
        # Write the live account rows back to the shared catalog store so the
        # pre-launch picker converges to account truth after the first
        # session — keeping the SHAPE's stored default (a session's own pin
        # must not become the host-wide default).
        asyncio.get_running_loop().create_task(
            _write_back_codex_catalog(
                conv_id,
                [dict(row) for row in rows],
                codex_home,
                pre_route_identity=pre_route_identity,
                pre_session_provider=pre_session_provider,
                pre_session_url=pre_session_url,
                pre_session_ok=pre_session_ok,
            )
        )
        return marked

    async def _write_back_codex_catalog(
        session_id: str,
        rows: list[_JsonObject],
        codex_home: Path,
        *,
        pre_route_identity: str | None = None,
        pre_session_provider: str | None = None,
        pre_session_url: str | None = None,
        pre_session_ok: bool = True,
    ) -> None:
        try:
            from omnigent.harnesses.codex_native.app_server import (
                _catalog_fingerprint_and_stored,
                _codex_current_route_identity,
                mark_launch_default,
                resolve_native_codex_launch,
            )
            from omnigent.harnesses.codex_native.local_route_guard import (
                is_local_codex_router_launch,
                is_local_codex_router_url,
                read_codex_home_provider_identity,
                resolve_effective_codex_provider_identity,
            )
            from omnigent.inner.codex_executor import (
                _CODEX_HOME_ROUTE_RECORD,
                _codex_home_config_source_from_env,
            )
            from omnigent.models import model_catalog_store

            spec = await _resolve_session_agent_spec(session_id)
            if spec is None:
                return
            launch = await asyncio.to_thread(resolve_native_codex_launch, model=None, spec=spec)
            current_route = (await asyncio.to_thread(_codex_current_route_identity)) or "none"
            if pre_route_identity is not None and pre_route_identity != current_route:
                return

            def _read_route_record() -> str:
                try:
                    return (codex_home / _CODEX_HOME_ROUTE_RECORD).read_text(encoding="utf-8")
                except FileNotFoundError:
                    return "none"

            route_identity = await asyncio.to_thread(_read_route_record)
            if route_identity != current_route:
                return
            session_provider, session_url, session_ok = await asyncio.to_thread(
                read_codex_home_provider_identity, codex_home
            )
            if not pre_session_ok or not session_ok:
                return
            if is_local_codex_router_url(pre_session_url) or is_local_codex_router_url(
                session_url
            ):
                return
            if (pre_session_provider, (pre_session_url or "").rstrip("/")) != (
                session_provider,
                (session_url or "").rstrip("/"),
            ):
                return
            if launch.profile is None:
                source_home = _codex_home_config_source_from_env()
                if await asyncio.to_thread(
                    is_local_codex_router_launch, launch, source_home=source_home
                ):
                    return
                launch_provider, launch_url = await asyncio.to_thread(
                    resolve_effective_codex_provider_identity,
                    launch,
                    source_home=source_home,
                )
                if (session_provider, (session_url or "").rstrip("/")) != (
                    launch_provider,
                    (launch_url or "").rstrip("/"),
                ):
                    return
            fingerprint, stored = await asyncio.to_thread(
                _catalog_fingerprint_and_stored, launch, codex_path=None
            )
            stored_default = next(
                (row.get("id") for row in stored or [] if row.get("isDefault") is True),
                None,
            )
            shaped = mark_launch_default(
                rows, stored_default if isinstance(stored_default, str) else None
            )
            await asyncio.to_thread(
                model_catalog_store.write_catalog, "codex-native", fingerprint, shaped
            )
        except Exception:
            _logger.debug(
                "codex model-catalog write-back skipped",
                exc_info=True,
                extra={"session_id": session_id},
            )

    async def _handle_pi_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.pi_native.bridge import (
            bridge_dir_for_session_id,
            enqueue_thinking_level_change,
        )
        from omnigent.util.reasoning_effort import to_pi_thinking_level

        if effort is None or not effort.strip():
            return Response(status_code=204)
        thinking = to_pi_thinking_level(effort)
        try:
            await asyncio.to_thread(
                enqueue_thinking_level_change,
                bridge_dir_for_session_id(conv_id),
                thinking,
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native effort change failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_effort_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native effort change"),
                },
            )
        return Response(status_code=204)

    async def _handle_pi_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.pi_native.bridge import (
            bridge_dir_for_session_id,
            enqueue_model_change,
        )
        from omnigent.util.reasoning_effort import to_pi_thinking_level

        if model is None or not model.strip():
            return Response(status_code=204)
        effort = _session_reasoning_effort.get(conv_id)
        try:
            await asyncio.to_thread(
                enqueue_model_change,
                bridge_dir_for_session_id(conv_id),
                model.strip(),
                thinking_level=to_pi_thinking_level(effort) if effort else None,
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native model change failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native model change"),
                },
            )
        return Response(status_code=204)

    async def _teardown_session_terminals(conv_id: str) -> None:
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

        terminal_registry = resource_registry.terminal_registry
        if terminal_registry is None:
            return
        terminals = [
            (entry.terminal_name, entry.session_key)
            for entry in terminal_registry.list_for_conversation(conv_id)
        ]
        for terminal_name, session_key in terminals:
            terminal_id = terminal_resource_id(terminal_name, session_key)
            try:
                await resource_registry.close_terminal(conv_id, terminal_id)
            except (RuntimeError, OSError):
                _logger.warning(
                    "Failed to close terminal %s for session %s during stop",
                    terminal_id,
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
            _publish_terminal_deleted_event(
                conversation_id=conv_id,
                terminal_name=terminal_name,
                session_key=session_key,
                publish_event=_publish_event,
            )

    async def _handle_claude_native_permission_mode_change(
        conv_id: str,
        mode: str | None,
    ) -> Response:
        """
        Switch a live claude-native session's permission mode.

        Claude Code can only set the mode at launch (``--permission-mode``)
        or from its own shift+tab cycle, so the bridge drives that cycle
        and verifies the pane landed on *mode*. A 200 carries the mode now
        rendered, which the Omnigent server persists as the session's
        current mode.
        """
        from omnigent.harnesses.claude_native.bridge import (
            ClaudePermissionModeSwitchError,
            bridge_dir_for_bridge_id,
            set_permission_mode,
        )

        if mode is None or not mode.strip():
            return Response(status_code=204)
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        try:
            settled = await asyncio.to_thread(
                set_permission_mode,
                bridge_dir,
                mode=mode.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            detail = _client_safe_error_detail(exc, context="claude-native permission mode change")
            if isinstance(exc, ClaudePermissionModeSwitchError):
                detail = exc.client_detail
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_permission_mode_failed",
                    "detail": detail,
                },
            )
        return JSONResponse(status_code=200, content={"permission_mode": settled})

    async def _handle_claude_native_btw_dismiss(conv_id: str) -> Response:
        """
        Close a live claude-native session's ``/btw`` overlay from the web UI.

        The reader dismissed the transient side-chat overlay in the web view;
        mirror that to the terminal by sending Escape to the pane — but only
        when the ``/btw`` overlay is actually on screen (the bridge guards on
        this), because a blind Escape on the bare composer would cancel an
        in-flight turn. Best-effort: the overlay also auto-dismisses on the
        next injected message, so a miss is harmless.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            dismiss_btw_overlay,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(dismiss_btw_overlay, bridge_dir)
        except (RuntimeError, ValueError):
            # Nothing to recover: the pane overlay closes on the next inject.
            return Response(status_code=204)
        return Response(status_code=200)

    async def _handle_claude_native_queued_message_edit(
        conv_id: str,
        original: str,
        replacement: str,
        recoverable: dict[str, str],
        attempt_id: str | None,
    ) -> Response:
        """
        Replace a message waiting in a claude-native pane's queue with edited text.

        :returns: 200 once the pane queued the edit, 409 when the message is no
            longer queued or several queued messages have its text, or 503 when
            the pane could not be driven. A 503
            ``claude_native_queued_message_edit_incomplete`` means Up emptied the
            queue and some prompts did not go back; any other 503 left it untouched.
        """
        from omnigent.harnesses.claude_native.bridge import (
            ClaudeInputBoxOccupied,
            ClaudeQueuedEditIncomplete,
            ClaudeQueuedMessageAmbiguous,
            ClaudeQueuedMessageMissing,
            ClaudeUserPromptPending,
            bridge_dir_for_bridge_id,
            edit_queued_user_message,
            write_queued_edit_result,
        )
        from omnigent.runtime.pending_inputs import queue_prompt_fingerprint

        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await _drive_claude_pane(
                deadline,
                edit_queued_user_message,
                bridge_dir,
                original=original,
                replacement=replacement,
                recoverable=recoverable,
                deadline=deadline.at,
            )
        except ClaudeQueuedMessageMissing:
            return JSONResponse(status_code=409, content={"error": "queued_message_missing"})
        except ClaudeQueuedMessageAmbiguous:
            return JSONResponse(status_code=409, content={"error": "queued_message_ambiguous"})
        except (ClaudeInputBoxOccupied, ClaudeUserPromptPending) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_queued_message_edit_not_started",
                    "detail": str(exc),
                },
            )
        except ClaudeQueuedEditIncomplete as exc:
            count = len(exc.unsent) + int(exc.uncertain is not None)
            _logger.warning(
                "claude-native queued message edit has %d unconfirmed prompt(s) for session=%s",
                count,
                conv_id,
            )
            if attempt_id is not None and count:
                await asyncio.to_thread(
                    write_queued_edit_result,
                    bridge_dir,
                    attempt_id,
                    {
                        "attempt_id": attempt_id,
                        "unsent": [queue_prompt_fingerprint(text) for text in exc.unsent],
                        "uncertain": (
                            queue_prompt_fingerprint(exc.uncertain)
                            if exc.uncertain is not None
                            else None
                        ),
                        "confirmed_edit": exc.confirmed_edit,
                    },
                )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_queued_message_edit_incomplete",
                    "detail": (
                        f"Claude Code couldn't confirm {count} queued message(s). "
                        "Check the terminal and conversation before resending."
                        if count
                        else str(exc)
                    ),
                },
            )
        except (RuntimeError, ValueError, OSError) as exc:
            detail = (
                str(exc)
                if _claude_waits_on_person(exc)
                else _client_safe_error_detail(exc, context="claude-native queued message edit")
            )
            return JSONResponse(
                status_code=503,
                content={"error": "claude_native_queued_message_edit_failed", "detail": detail},
            )
        return Response(status_code=200)

    async def _prepare_claude_native_pane_for_injection(
        conv_id: str,
        bridge_dir: Path,
        *,
        lifecycle_locked: bool = False,
    ) -> None:
        """Heal a dead-but-registered Claude pane before typing into it.

        Registry membership is not liveness: a pane whose tmux server died
        without ``close()`` stays registered advertising a socket that is
        gone, so anything typed into it fails: tmux cannot connect, or the pane
        never renders. ``_ensure_native_terminal_for_turn`` already probes and
        recreates such an entry, so it is reused rather than growing a second
        recovery path.

        Only a recreate waits for :func:`claude_pane_ready`, because only a
        recreate reboots the TUI (via ``--resume``) with no input box yet.
        That is what the ``is_alive()`` probe distinguishes. On a LIVE pane the
        one thing that reports "not ready" is a surface occupying the composer
        (shell mode, the ctrl+r search, a hand-opened picker), which this poll
        has no way to clear: ``inject_slash_command`` reclaims the composer
        itself in ``_restore_occupied_input``. Waiting here would stall the
        case inject already handles for the whole budget, then inject anyway.
        A live pane that is still booting (a session woken just before the
        change) is likewise left to the prompt wait inside the injection.

        No terminal registry means there is nothing to heal; a failed recreate
        (the ensure step raises) and a recreate that produced no pane are not
        waited on either (inject keeps its own short advertisement timeout in
        those cases).
        """
        from omnigent.harnesses.claude_native.bridge import claude_pane_ready

        terminal_registry = resource_registry.terminal_registry if resource_registry else None
        if terminal_registry is None:
            return
        terminal_name = native_terminal_name("claude-native")
        if terminal_name is None:
            return
        # This probe duplicates the ensure path's own detection on purpose: its
        # only job is to decide whether the readiness poll below runs at all.
        instance = terminal_registry.get_native(conv_id, terminal_name, "main")
        if instance is not None and await instance.is_alive():
            # A live pane can still lack its tmux advertisement or hold a stale
            # one; restore it so the inject below does not time out.
            await asyncio.to_thread(
                _readvertise_live_claude_tmux_target,
                bridge_dir,
                instance,
                terminal_registry=terminal_registry,
                session_id=conv_id,
            )
            return
        try:
            await _ensure_native_terminal_for_turn(
                conv_id, "claude-native", lifecycle_locked=lifecycle_locked
            )
        except Exception as exc:  # noqa: BLE001 — a failed heal must not become a 500
            # The ensure raises on a failed recreate; inject answers its own 503.
            _logger.warning(
                "claude-native pane heal failed for session=%s: %s",
                conv_id,
                exc,
                extra={"session_id": conv_id},
            )
            return
        if terminal_registry.get_native(conv_id, terminal_name, "main") is None:
            # Nothing was registered, so waiting for the pane cannot help.
            return
        deadline = time.monotonic() + _CLAUDE_PANE_READY_TIMEOUT_S
        while True:
            if await asyncio.to_thread(claude_pane_ready, bridge_dir):
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(_CLAUDE_PANE_READY_POLL_S)
        # Let the injection report its own failure, as it did before this heal
        # existed. Logged, else a pane that recreates but never boots is
        # indistinguishable from a plain slow request.
        _logger.warning(
            "claude-native pane not ready %ss after re-create for session=%s; injecting anyway",
            _CLAUDE_PANE_READY_TIMEOUT_S,
            conv_id,
            extra={"session_id": conv_id},
        )

    async def _handle_claude_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            EFFORT_DIALOG_HINT,
            bridge_dir_for_bridge_id,
            inject_slash_command,
        )
        from omnigent.util.reasoning_effort import CLAUDE_EFFORTS

        if effort is None or effort not in CLAUDE_EFFORTS:
            return Response(status_code=204)
        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        command = f"/effort {effort}"
        try:
            # An effort switch invalidates the prompt cache on a session with
            # history, so Claude Code asks to confirm; the chat UI cannot render
            # that TUI dialog, so answer it by its own title.
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                ready_timeout_s=min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s()),
                auto_confirm=True,
                confirm_hint=EFFORT_DIALOG_HINT,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_effort_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="claude-native effort change"
                    ),
                },
            )
        return Response(status_code=204)

    async def _watch_late_model_dialog(
        conv_id: str,
        bridge_dir: Path,
        expected: set[str],
    ) -> None:
        """Answer a ``/model`` confirm dialog that pops after the active turn.

        A mid-turn switch queues in Claude's composer; the confirm dialog
        renders only when the turn settles — potentially minutes after the
        injection's own watch and the request's confirm window. This watcher
        presses Enter ONLY when the model dialog is verifiably on screen
        (never blind), stops as soon as the statusLine reports one of the
        expected spellings, and gives up quietly after its budget — the
        persisted request and the forwarder's verbatim report remain the
        authoritative record either way.
        """
        from omnigent.harnesses.claude_native.bridge import (
            SWITCH_MODEL_DIALOG_HINT,
            confirm_dialog_if_open,
            read_claude_status_model,
        )

        deadline = time.monotonic() + _CLAUDE_MODEL_LATE_DIALOG_BUDGET_S
        while time.monotonic() < deadline:
            try:
                current = await asyncio.to_thread(read_claude_status_model, bridge_dir)
                if current and current in expected:
                    return
                await asyncio.to_thread(
                    confirm_dialog_if_open, bridge_dir, hint=SWITCH_MODEL_DIALOG_HINT
                )
            except Exception:
                _logger.debug(
                    "late model-dialog watch errored for session=%s",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
                return
            await asyncio.sleep(_CLAUDE_MODEL_LATE_DIALOG_POLL_S)
        _logger.info(
            "late model-dialog watch for session=%s ended without a confirmed switch",
            conv_id,
            extra={"session_id": conv_id},
        )

    async def _handle_claude_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            SWITCH_MODEL_DIALOG_HINT,
            ClaudeInjectionCancelled,
            ClaudePromptTimeout,
            bridge_dir_for_bridge_id,
            confirm_dialog_if_open,
            inject_slash_command,
            model_switch_acknowledged,
            read_claude_status_model,
            read_model_env,
            read_model_picker_values,
            wait_for_input_ready,
        )
        from omnigent.harnesses.claude_native.main import (
            resolve_claude_native_model_selection,
            stored_claude_catalog_rows,
            stored_claude_picker_values,
        )
        from omnigent.inference_config import (
            binding_for_harness,
            load_runtime_inference_config,
            resolve_bound_model,
        )
        from omnigent.models.claude_model_vocabulary import (
            alias_pins,
            canonical_claude_id,
            claude_model_command_arg,
            normalized_model_id,
            picker_command_values,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        # The server rolls the pick back after its forward timeout, so no key may
        # reach the terminal past this deadline.
        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        await _prepare_claude_native_pane_for_injection(conv_id, bridge_dir)
        selected_model = model.strip()
        claude_config = await _resolve_session_claude_launch_config(conv_id)
        resolved_model = (
            resolve_claude_native_model_selection(selected_model, claude_config) or selected_model
        )
        # Translate through the pane's picker values, aliases, and custom slot.
        # An unknown spelling must fail before any command reaches the terminal.
        env = read_model_env(bridge_dir) or None
        cached_options = _claude_model_options_rows.get(conv_id)
        if cached_options is not None:
            picker_values = picker_command_values(cached_options[1])
        else:
            stored_rows = stored_claude_catalog_rows(claude_config)
            if stored_rows is not None and not stored_rows:
                # Discovery stored an authoritative empty catalog (every
                # picker entry disabled): launch-recorded bridge values are
                # stale vocabulary, so nothing is switchable.
                picker_values: list[str] = []
            else:
                picker_values = read_model_picker_values(bridge_dir)
                if not picker_values:
                    picker_values = stored_claude_picker_values(claude_config, stored_rows)
        model_arg = claude_model_command_arg(resolved_model, env, picker_values=picker_values)
        inference_config = load_runtime_inference_config()
        bound_model = binding_for_harness(inference_config, "claude-native") is not None
        if bound_model:
            resolved_model = resolve_bound_model(inference_config, "claude-native", selected_model)
            model_arg = resolved_model
        if model_arg is None:
            _logger.warning(
                "claude-native model change: %r has no spelling session=%s accepts "
                "(pins=%s, picker=%s)",
                resolved_model,
                conv_id,
                sorted(env or ()),
                picker_values,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_model_unsupported",
                    "detail": (
                        f"This Claude terminal cannot switch to {resolved_model}: "
                        "its /model picker has no spelling for that model."
                    ),
                },
            )
        command = f"/model {model_arg}"

        def _model_failed(exc: BaseException) -> JSONResponse:
            # Always log the full cause; the reply carries it only when actionable.
            safe_detail = _client_safe_error_detail(exc, context="claude-native model change")
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_model_failed",
                    "detail": _claude_model_change_blocked_detail(exc) or safe_detail,
                    **({"waiting_on_person": True} if _claude_waits_on_person(exc) else {}),
                },
            )

        # A session woken for this change may still be booting its TUI, which drops
        # typed keys. Wait for the prompt first, so the baseline below is the booted
        # pane's model rather than an empty or leftover snapshot.
        prompt_budget_s = min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s())
        wait_started = time.monotonic()
        wait_error: Exception | None = None
        try:
            await _drive_claude_pane(
                deadline,
                wait_for_input_ready,
                bridge_dir,
                ready_timeout_s=prompt_budget_s,
                timeout_s=1.0,
            )
        except (RuntimeError, OSError) as exc:
            wait_error = exc
        waited_s = time.monotonic() - wait_started
        _logger.info(
            "claude-native model change for session=%s waited %.1fs for the Claude prompt: %s",
            conv_id,
            waited_s,
            "ready" if wait_error is None else type(wait_error).__name__,
            extra=debug_event(
                "claude_native_model_change_prompt_wait",
                session_id=conv_id,
                waited_ms=round(waited_s * 1000),
                budget_ms=round(prompt_budget_s * 1000),
                timed_out=isinstance(wait_error, ClaudePromptTimeout),
                error_type=None if wait_error is None else type(wait_error).__name__,
            ),
        )
        if wait_error is not None:
            return _model_failed(wait_error)
        baseline = await asyncio.to_thread(read_claude_status_model, bridge_dir)
        # Verify against the statusLine snapshot the forwarder already polls:
        # Claude rewrites it on every render, including right after ``/model``.
        # Expected spellings come from this session's own catalog rows (every
        # row's ``model`` is the harness's own resolution), plus the typed arg
        # and its selection mapping. Success replies only after the pane
        # actually switched; the swallowed-dialog case answers non-2xx so the
        # server surfaces it instead of the row silently claiming the pick.
        expected = {value for value in (resolved_model, model_arg) if value}
        cached_rows = _claude_model_options_rows.get(conv_id)
        for row in cached_rows[1] if cached_rows is not None else []:
            if row.get("id") in (selected_model, resolved_model) or row.get("model") in (
                selected_model,
                resolved_model,
            ):
                row_model = row.get("model")
                if isinstance(row_model, str) and row_model:
                    expected.add(row_model)
        # Claude Code's statusLine names a 1M model without its ``[1m]`` marker,
        # so once the marker reached the pane, the unmarked name confirms it.
        unmarked_expected: set[str] = set()
        if not bound_model:
            # A repeated alias pick keeps the same model; its launch pin proves
            # the exact generation even when the options cache is cold.
            long_context_requested = any(
                value.lower().endswith("[1m]")
                for value in (selected_model, resolved_model or "", model_arg)
            )
            pinned = alias_pins(env or {}).get(model_arg.lower().removesuffix("[1m]"))
            # A translation that dropped the marker leaves the pane on the plain
            # model, which must not confirm a 1M pick.
            marker_sent = any(
                value.lower().endswith("[1m]") for value in (model_arg, pinned or "")
            )
            if pinned:
                if long_context_requested and not pinned.lower().endswith("[1m]"):
                    pinned += "[1m]"
                expected.add(pinned)
            if long_context_requested:
                expected = {value for value in expected if value.lower().endswith("[1m]")}
            if marker_sent:
                unmarked_expected = {normalized_model_id(value) for value in expected}
            expected.update(
                canonical for value in tuple(expected) if (canonical := canonical_claude_id(value))
            )
        elif model_arg.lower().endswith("[1m]"):
            # A bound 1M pick is typed with its marker too, and the statusLine
            # names the model without it; the unmarked name confirms the pick.
            unmarked_expected = {normalized_model_id(value) for value in expected}

        def _switched(current: str | None) -> bool:
            comparable = current if bound_model or not current else canonical_claude_id(current)
            return bool(
                current
                and (
                    current in expected
                    or comparable in expected
                    or (
                        not current.lower().endswith("[1m]")
                        and normalized_model_id(current) in unmarked_expected
                    )
                    or (baseline and current != baseline)
                )
            )

        try:
            # Accepted trade-off: ``/model <id>`` also saves the pick as the
            # person's global default in ``~/.claude/settings.json``. Driving
            # the interactive picker instead avoided that write but needed
            # ~35s of fragile tmux automation, so the write stands.
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                # A boot that used the prompt budget still leaves the injection a
                # short wait for a torn capture right after the prompt rendered.
                ready_timeout_s=min(deadline.remaining_s(), max(1.0, prompt_budget_s - waited_s)),
                auto_confirm=True,
                confirm_hint=SWITCH_MODEL_DIALOG_HINT,
            )
        except ClaudeInjectionCancelled as exc:
            # The budget can lapse in the dialog watch after ``/model`` was submitted;
            # a pane that already switched must not be rolled back. Read only, no keys.
            if _switched(await asyncio.to_thread(read_claude_status_model, bridge_dir)):
                return Response(status_code=204, headers={"X-Omnigent-Model-Applied": "true"})
            return _model_failed(exc)
        except (RuntimeError, ValueError, OSError) as exc:
            return _model_failed(exc)
        # The prompt wait comes out of this window, keeping the whole request
        # inside the server's forward timeout.
        confirm_window_s = min(_CLAUDE_MODEL_CONFIRM_TIMEOUT_S, deadline.remaining_s())
        confirm_deadline = time.monotonic() + confirm_window_s
        # A switch typed into a busy pane is queued; its turn may settle before the deadline.
        was_busy = _native_pane_status.get(conv_id) in ("running", "waiting")
        while True:
            current = await asyncio.to_thread(read_claude_status_model, bridge_dir)
            if _switched(current):
                # The pane switched. When it landed somewhere other than the
                # expected spelling, the forwarder's verbatim report is the
                # truth the UI will settle on — the command still took effect.
                return Response(status_code=204, headers={"X-Omnigent-Model-Applied": "true"})
            if await asyncio.to_thread(model_switch_acknowledged, bridge_dir, command=command):
                # Claude Code acknowledged the command on the pane while the
                # statusLine snapshot still reads otherwise; the forwarder's
                # report settles the row on what the pane actually runs.
                _logger.info(
                    "claude-native model change for session=%s confirmed by Claude Code's "
                    "acknowledgement; statusLine still reports %r",
                    conv_id,
                    current,
                    extra={"session_id": conv_id},
                )
                return Response(status_code=204, headers={"X-Omnigent-Model-Applied": "true"})
            if baseline is None and current is None:
                # No statusLine snapshot on either side of the injection: a
                # live wrapper-managed pane writes one on every render, so
                # this is a shape without the wrapper — the switch is
                # unverifiable, not failed. Report success and leave the
                # forwarder to reconcile the row.
                _logger.warning(
                    "claude-native model change for session=%s could not be verified: "
                    "no statusLine snapshot",
                    conv_id,
                    extra={"session_id": conv_id},
                )
                return Response(status_code=204)
            # The dialog can render after the injection's short watch; answer it
            # inside the window. A lapsed budget ends the window like a timeout.
            if deadline.is_set():
                break
            await _drive_claude_pane(
                deadline, confirm_dialog_if_open, bridge_dir, hint=SWITCH_MODEL_DIALOG_HINT
            )
            if _native_pane_status.get(conv_id) in ("running", "waiting"):
                was_busy = True
            if time.monotonic() >= confirm_deadline:
                break
            await asyncio.sleep(_CLAUDE_MODEL_CONFIRM_POLL_S)
        if was_busy:
            # Mid-turn switch: Claude queues the typed command and applies it
            # when the turn settles — its confirm dialog can pop minutes from
            # now. Not a failure: answer success, keep a detached watcher on
            # the late dialog, and let the forwarder's report settle the
            # picker when the switch actually lands.
            watcher = asyncio.create_task(
                _watch_late_model_dialog(conv_id, bridge_dir, expected),
                name=f"claude-model-dialog-{conv_id}",
            )
            _model_dialog_watchers.add(watcher)
            watcher.add_done_callback(_model_dialog_watchers.discard)
            _logger.info(
                "claude-native model change for session=%s is queued behind an active "
                "turn; watching for the late confirm dialog",
                conv_id,
                extra={"session_id": conv_id},
            )
            return Response(status_code=204)
        return JSONResponse(
            status_code=503,
            content={
                "error": "claude_native_model_unconfirmed",
                "detail": (
                    f"the terminal did not confirm the switch to {model_arg} within "
                    f"{confirm_window_s:.0f}s — a dialog may be open in the pane"
                ),
            },
        )

    async def _handle_cursor_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.cursor_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        selected_model = model.strip()
        expected_display_name = _session_cursor_model_names.get(conv_id, {}).get(selected_model)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=selected_model,
                expected_display_name=expected_display_name,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "cursor_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="cursor-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_kiro_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.kiro_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )

        if model is None or not model.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=model.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "kiro_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="kiro-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_antigravity_native_permission_mode_change(
        conv_id: str,
        mode: str | None,
        control: _JsonObject,
    ) -> Response:
        from omnigent.harnesses.antigravity_native.bridge import (
            AGY_PERMISSION_TIERS,
            AGY_SWITCH_STEP_TIMEOUT_S,
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            agy_supports_auto_mode,
            apply_agy_permission_tier,
            bridge_dir_for_bridge_id,
            read_tmux_info,
            resolve_agy_permission_tier,
            switch_agy_permission_tier,
        )
        from omnigent.harnesses.antigravity_native.launch import agy_binary_path
        from omnigent.runner.native.orchestration import _session_payload_for_host_spawn_check
        from omnigent.server.permission_tiers import (
            LIVE_PERMISSION_SWITCH_PREFIX,
            PERMISSION_CAPABILITY_VALUE,
            read_permission_state,
        )

        if mode not in AGY_PERMISSION_TIERS:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_input", "detail": f"Unsupported AG mode: {mode!r}"},
            )
        snapshot = await _session_payload_for_host_spawn_check(server_client, conv_id)
        if snapshot is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "Could not fetch Antigravity session settings"},
            )
        raw_labels = snapshot.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        transaction_id = control.get("transaction_id")
        revision = control.get("revision")
        if transaction_id is not None:
            state = read_permission_state(labels, harness="antigravity-native")
            if (
                not isinstance(transaction_id, str)
                or not transaction_id.startswith(LIVE_PERMISSION_SWITCH_PREFIX)
                or type(control.get("expected_revision")) is not int
                or type(revision) is not int
                or state.status != "switching"
                or state.transaction_id != transaction_id
                or state.revision != control["expected_revision"]
                or revision != state.revision + 1
            ):
                return JSONResponse(status_code=409, content={"error": "permission_tier_stale"})
        raw_args = snapshot.get("terminal_launch_args")
        launch_args = raw_args if isinstance(raw_args, list) else []
        previous = resolve_agy_permission_tier(labels, launch_args)
        raw_bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY)
        bridge_id = raw_bridge_id if isinstance(raw_bridge_id, str) and raw_bridge_id else conv_id
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            if await asyncio.to_thread(read_tmux_info, bridge_dir) is not None:
                observed = await asyncio.to_thread(
                    switch_agy_permission_tier,
                    bridge_dir,
                    tier=mode,
                    previous=previous,
                    timeout_s=AGY_SWITCH_STEP_TIMEOUT_S,
                )
                if transaction_id is not None and observed != mode:
                    return JSONResponse(
                        status_code=503, content={"error": "permission_mode_unconfirmed"}
                    )
            elif transaction_id is not None:
                return JSONResponse(status_code=409, content={"error": "session_cold"})
            else:
                if mode == "auto":
                    agy_cmd: str | None = None
                    with contextlib.suppress(RuntimeError):
                        agy_cmd = agy_binary_path()
                    supports_auto = await asyncio.to_thread(
                        agy_supports_auto_mode, agy_cmd if agy_cmd is not None else ""
                    )
                    await asyncio.to_thread(
                        apply_agy_permission_tier, bridge_dir, mode, supports_auto=supports_auto
                    )
                else:
                    await asyncio.to_thread(apply_agy_permission_tier, bridge_dir, mode)
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": _client_safe_error_detail(
                        exc, context="antigravity-native permission change"
                    )
                },
            )
        if transaction_id is None:
            return JSONResponse(content={"permission_mode": mode})
        return JSONResponse(
            content={
                "committed": True,
                "transaction_id": transaction_id,
                "permission_tier": mode,
                "tier_revision": revision,
                "permission_tiers_capability": PERMISSION_CAPABILITY_VALUE,
            }
        )

    async def _handle_antigravity_native_model_change(
        conv_id: str,
        model: str | None,
        *,
        effort: str | None = None,
        effort_set: bool = False,
    ) -> Response:
        from omnigent.harnesses.antigravity_native.bridge import (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
            run_agy_slash_command,
            split_agy_effort_suffix,
        )
        from omnigent.runner.native.orchestration import _session_payload_for_host_spawn_check
        from omnigent.usage.ag_router import (
            AgSessionChangeRefused,
            binding_model,
            require_ag_session_change_allowed,
            session_binding,
        )
        from omnigent.util.reasoning_effort import EFFORT_ALIASES, clamp_antigravity_effort

        if not model or not model.strip():
            return JSONResponse(
                status_code=503,
                content={"detail": "Antigravity cannot confirm a default model reset"},
            )
        snapshot = await _session_payload_for_host_spawn_check(server_client, conv_id)
        if snapshot is None:
            return JSONResponse(
                status_code=503, content={"detail": "Could not fetch Antigravity model settings"}
            )
        raw_labels = snapshot.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        raw_bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY)
        bridge_id = raw_bridge_id if isinstance(raw_bridge_id, str) and raw_bridge_id else conv_id
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        raw_options = snapshot.get("model_options")
        catalog_models = raw_options if isinstance(raw_options, list) else None
        if not effort_set:
            raw_effort = _session_reasoning_effort.get(conv_id) or snapshot.get("reasoning_effort")
            effort = raw_effort if isinstance(raw_effort, str) else None
        base_model, suffix_effort = split_agy_effort_suffix(model.strip())
        binding = session_binding(labels)
        if binding:
            current_model = snapshot.get("model_override")
            if not isinstance(current_model, str) or not current_model.strip():
                current_model = snapshot.get("llm_model")
            if not isinstance(current_model, str) or not current_model.strip():
                current_model = binding_model(binding)
            same_model = (
                isinstance(current_model, str)
                and bool(current_model.strip())
                and split_agy_effort_suffix(current_model.strip())[0] == base_model
            )
            if not same_model:
                try:
                    await asyncio.to_thread(require_ag_session_change_allowed)
                except AgSessionChangeRefused as exc:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "antigravity_native_new_session_required",
                            "detail": str(exc),
                        },
                    )
                except RuntimeError as exc:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "antigravity_native_session_policy_unverified",
                            "detail": _client_safe_error_detail(
                                exc, context="antigravity-native session policy"
                            ),
                        },
                    )
        requested_effort = effort or suffix_effort
        applied_effort = clamp_antigravity_effort(
            requested_effort, base_model, catalog_models=catalog_models
        )
        xhigh_requested = (
            requested_effort is not None
            and EFFORT_ALIASES.get(requested_effort, requested_effort) == "xhigh"
        )
        selected = (
            f"{base_model}-{applied_effort}"
            if effort or applied_effort != requested_effort
            else model.strip()
        )
        try:
            await asyncio.to_thread(
                run_agy_slash_command,
                bridge_dir,
                f"/model {selected}",
                expect="Model set to",
                timeout_s=3.0,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_model_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="antigravity-native model change"
                    ),
                },
            )
        if xhigh_requested and applied_effort:
            _session_reasoning_effort[conv_id] = applied_effort
        elif effort_set:
            if effort:
                _session_reasoning_effort[conv_id] = effort
            else:
                _session_reasoning_effort.pop(conv_id, None)
        reply: dict[str, object] = {"model": selected}
        if xhigh_requested:
            reply["effort"] = applied_effort
        return JSONResponse(status_code=200, content=reply)

    class _AntigravityEffortUnsupportedError(Exception):
        """Raised inside slash-command validation when the pane model rejects xhigh."""

    async def _handle_antigravity_native_effort_change(
        conv_id: str, effort: str | None
    ) -> Response:
        from omnigent.harnesses.antigravity_native.bridge import (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
            parse_agy_footer_model,
            run_agy_slash_command,
        )
        from omnigent.runner.native.orchestration import _session_payload_for_host_spawn_check
        from omnigent.util.reasoning_effort import EFFORT_ALIASES, clamp_antigravity_effort

        if not effort:
            return JSONResponse(
                status_code=503,
                content={"detail": "Antigravity cannot confirm a default effort reset"},
            )
        snapshot = await _session_payload_for_host_spawn_check(server_client, conv_id)
        if snapshot is None:
            return JSONResponse(
                status_code=503, content={"detail": "Could not fetch Antigravity effort settings"}
            )
        raw_labels = snapshot.get("labels")
        labels = raw_labels if isinstance(raw_labels, dict) else {}
        raw_bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY)
        bridge_id = raw_bridge_id if isinstance(raw_bridge_id, str) and raw_bridge_id else conv_id
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        effort = EFFORT_ALIASES.get(effort, effort)
        validate_baseline: Callable[[str], None] | None = None
        if effort == "xhigh":
            raw_options = snapshot.get("model_options")
            catalog_models = raw_options if isinstance(raw_options, list) else None

            def _require_xhigh_model(pane: str) -> None:
                confirmed_model = parse_agy_footer_model(pane)
                if (
                    clamp_antigravity_effort(
                        effort, confirmed_model, catalog_models=catalog_models
                    )
                    != effort
                ):
                    target = confirmed_model or "unconfirmed Antigravity model"
                    raise _AntigravityEffortUnsupportedError(
                        f"Effort {effort!r} is not supported by {target}"
                    )

            validate_baseline = _require_xhigh_model
        try:
            if validate_baseline is not None:
                await asyncio.to_thread(
                    run_agy_slash_command,
                    bridge_dir,
                    f"/effort {effort}",
                    expect=f"Effort set to {effort}",
                    timeout_s=3.0,
                    validate_baseline=validate_baseline,
                )
            else:
                await asyncio.to_thread(
                    run_agy_slash_command,
                    bridge_dir,
                    f"/effort {effort}",
                    expect=f"Effort set to {effort}",
                    timeout_s=3.0,
                )
        except _AntigravityEffortUnsupportedError as exc:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "antigravity_native_effort_unsupported",
                    "detail": str(exc),
                },
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_effort_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="antigravity-native effort change"
                    ),
                },
            )
        _session_reasoning_effort[conv_id] = effort
        return JSONResponse(status_code=200, content={"effort": effort})

    async def _handle_devin_native_model_change(
        conv_id: str,
        model: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )
        from omnigent.harnesses.devin_native.main import resolve_devin_launch_model

        if model is None or not model.strip():
            return Response(status_code=204)
        # Devin has no separate effort flag — effort is a suffix on the model id.
        # Compose the picked family with the session's remembered effort so a
        # New-Chat (model, effort) pick lands on the same variant the launch path
        # composes (compose is idempotent for an already-composed id).
        composed = await asyncio.to_thread(
            resolve_devin_launch_model,
            model.strip(),
            _session_reasoning_effort.get(conv_id),
        )
        if not composed:
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=composed,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_model_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native model change"),
                },
            )
        return Response(status_code=204)

    async def _handle_devin_native_permission_mode_change(
        conv_id: str,
        mode: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_permission_mode,
        )

        if mode is None or not mode.strip():
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            settled = await asyncio.to_thread(
                inject_permission_mode,
                bridge_dir,
                mode=mode.strip(),
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_permission_mode_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="devin-native permission mode change"
                    ),
                },
            )
        return JSONResponse(status_code=200, content={"permission_mode": settled})

    async def _handle_devin_native_effort_change(
        conv_id: str,
        effort: str | None,
    ) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_model_command,
        )
        from omnigent.harnesses.devin_native.main import resolve_devin_launch_model

        # Devin has no `/effort`: effort is a suffix on the model id, so an effort
        # switch is a `/model <family+effort>` re-inject. Re-compose the session's
        # pinned model with the new effort. With no pinned model there is nothing
        # to re-inject now — the executor still composes it on the next turn.
        model = await _fetch_session_model_override(conv_id)
        if not model or not model.strip():
            return Response(status_code=204)
        composed = await asyncio.to_thread(resolve_devin_launch_model, model.strip(), effort)
        if not composed:
            return Response(status_code=204)
        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_model_command,
                bridge_dir,
                model=composed,
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_effort_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native effort change"),
                },
            )
        return Response(status_code=204)

    async def _handle_devin_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.devin_native.bridge import (
            bridge_dir_for_session_id,
            inject_slash_command,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(
                inject_slash_command,
                bridge_dir,
                command="/compact",
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "devin_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="devin-native compact"),
                },
            )
        return Response(status_code=200)

    async def _handle_claude_native_slash_command(
        conv_id: str,
        command: str,
        *,
        error_code: str,
        context: str,
        lifecycle_locked: bool = False,
    ) -> Response:
        """Type one slash command into a live claude-native pane."""
        from omnigent.harnesses.claude_native.bridge import (
            ClaudePaneBusy,
            ClaudeRotationUnconfirmed,
            bridge_dir_for_bridge_id,
            inject_slash_command,
        )

        # A busy pane under the rotation lock typed nothing; the rotation may run later.
        busy = JSONResponse(status_code=409, content={"rotation_busy": True})
        deadline = _ClaudeControlDeadline()
        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        if lifecycle_locked and _native_pane_status.get(conv_id) in ("running", "waiting"):
            return busy
        await _prepare_claude_native_pane_for_injection(
            conv_id, bridge_dir, lifecycle_locked=lifecycle_locked
        )
        if lifecycle_locked and _native_pane_status.get(conv_id) in ("running", "waiting"):
            return busy
        injection_options = {"require_idle": True} if lifecycle_locked else {}
        try:
            await _drive_claude_pane(
                deadline,
                inject_slash_command,
                bridge_dir,
                command=command,
                timeout_s=1.0,
                ready_timeout_s=min(_CLAUDE_CONTROL_PROMPT_WAIT_S, deadline.remaining_s()),
                **injection_options,
            )
        except ClaudeRotationUnconfirmed as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "rotation_unconfirmed": True,
                    "draft_may_remain": exc.draft_may_remain,
                    "detail": str(exc),
                },
            )
        except ClaudePaneBusy:
            return busy
        except (RuntimeError, ValueError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": error_code,
                    "detail": _client_safe_error_detail(exc, context=context),
                },
            )
        return Response(status_code=200)

    async def _handle_claude_native_compact(conv_id: str) -> Response:
        return await _handle_claude_native_slash_command(
            conv_id,
            "/compact",
            error_code="claude_native_compact_failed",
            context="claude-native compact",
        )

    async def _handle_claude_native_clear(conv_id: str) -> Response:
        return await _handle_claude_native_slash_command(
            conv_id,
            "/clear",
            error_code="claude_native_clear_failed",
            context="claude-native clear",
        )

    async def _handle_codex_native_slash_command(
        conv_id: str,
        command: str,
        *,
        error_code: str,
        context: str,
        terminal_name: str = "codex",
    ) -> Response:
        """Type one slash command into a live native pane."""
        registry = resource_registry.terminal_registry
        instance = (
            registry.get_native(conv_id, terminal_name, "main") if registry is not None else None
        )
        if instance is None or not instance.running:
            return JSONResponse(
                status_code=503,
                content={
                    "error": error_code,
                    "detail": f"{terminal_name.title()} terminal is not running; reconnect first.",
                },
            )

        socket_path = str(instance.socket_path)
        target = instance.tmux_target

        try:
            await asyncio.to_thread(_inject_codex_slash_command, socket_path, target, command)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": error_code,
                    "detail": _client_safe_error_detail(exc, context=context),
                },
            )
        return Response(status_code=200)

    async def _handle_codex_native_compact(conv_id: str) -> Response:
        return await _handle_codex_native_slash_command(
            conv_id,
            "/compact",
            error_code="codex_native_compact_failed",
            context="codex-native compact",
        )

    async def _handle_codex_native_clear(conv_id: str) -> Response:
        return await _handle_codex_native_slash_command(
            conv_id,
            "/clear",
            error_code="codex_native_clear_failed",
            context="codex-native clear",
        )

    async def _handle_opencode_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError

        server = _AUTO_OPENCODE_SERVERS.get(conv_id)
        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if server is None or state is None or not state.opencode_session_id:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_compact_failed",
                    "detail": "OpenCode session is not active; reconnect first.",
                },
            )
        client = server.client()
        try:
            await client.compact(state.opencode_session_id)
        except (httpx.HTTPError, OpenCodeClientError, RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native compact"),
                },
            )
        finally:
            await client.aclose()
        return Response(status_code=200)

    async def _opencode_native_model_options(conv_id: str) -> list[_JsonObject]:
        from omnigent.harnesses.opencode_native import app_server as opencode_app_server
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )

        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if state is None or not state.server_base_url:
            raise _CodexNativeModelOptionsNotReady("OpenCode-native app-server is not ready yet.")
        client = opencode_app_server.client_for_state(
            base_url=state.server_base_url,
            auth_secret=state.auth_secret,
            directory=state.workspace,
        )
        try:
            models = await client.list_models()
        finally:
            await client.aclose()
        return _opencode_model_options_from_catalog(models)

    async def _handle_opencode_native_model_change(conv_id: str, model: str | None) -> Response:
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
            update_last_applied_model,
            update_model_override,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError
        from omnigent.inference_config import (
            binding_for_harness,
            load_runtime_inference_config,
            resolve_bound_model,
        )

        inference_config = load_runtime_inference_config()
        if binding_for_harness(inference_config, "opencode-native") is not None:
            selected = resolve_bound_model(inference_config, "opencode-native", model)
            model = f"omnigent/{selected}" if selected is not None else None
        bridge_dir = bridge_dir_for_bridge_id(conv_id)
        updated = await asyncio.to_thread(update_model_override, bridge_dir, model)
        model_ref = _opencode_model_ref(model)
        server = _AUTO_OPENCODE_SERVERS.get(conv_id)
        state = (
            await asyncio.to_thread(read_bridge_state, bridge_dir) if server is not None else None
        )
        live_applied = False
        if model_ref is not None and server is not None and state is not None:
            # The TUI and the next turn pick the model up from the session.
            client = server.client()
            try:
                await client.set_model(
                    state.opencode_session_id,
                    provider_id=model_ref["providerID"],
                    model_id=model_ref["id"],
                    variant=model_ref.get("variant"),
                )
            except (httpx.HTTPError, OpenCodeClientError):
                _logger.warning(
                    "OpenCode set_model failed for %s; the next prompt retries it",
                    conv_id,
                    exc_info=True,
                    extra={"session_id": conv_id},
                )
            else:
                live_applied = True
                await asyncio.to_thread(update_last_applied_model, bridge_dir, model)
            finally:
                await client.aclose()
        headers = {"X-Omnigent-Model-Applied": "true"} if live_applied else None
        return Response(status_code=200 if updated else 204, headers=headers)

    async def _handle_opencode_native_clear(conv_id: str) -> Response:
        if _session_harness_name(conv_id) != "opencode-native":
            return Response(status_code=204)
        if server_client is not None:
            with contextlib.suppress(httpx.HTTPError):
                await server_client.patch(
                    f"/v1/sessions/{urllib.parse.quote(conv_id, safe='')}",
                    json={"external_session_id": None},
                    params={"include_usage": "false"},
                    timeout=10.0,
                )
        try:
            spec = await _resolve_session_agent_spec(conv_id)
        except OmnigentError:
            spec = None
        try:
            # The idle pane reaper holds this lock while it releases the relay this reuses.
            async with _opencode_terminal_ensure_locks.setdefault(conv_id, asyncio.Lock()):
                await _auto_create_opencode_terminal(
                    conv_id,
                    resource_registry,
                    _publish_event,
                    agent_spec=spec,
                    server_client=server_client,
                    ensure_comment_relay=_ensure_comment_relay_started,
                    global_instructions=_session_global_instructions.get(conv_id),
                    fresh=True,
                )
        except Exception as exc:  # noqa: BLE001 - report relaunch failure to caller.
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_clear_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native clear"),
                },
            )
        return Response(status_code=200)

    async def _handle_cursor_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.cursor_native.bridge import (
            bridge_dir_for_session_id,
            inject_user_message,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        _publish_event(conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id})
        try:
            await asyncio.to_thread(
                inject_user_message,
                bridge_dir,
                content="/summarize",
                timeout_s=1.0,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
            return JSONResponse(
                status_code=503,
                content={
                    "error": "cursor_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="cursor-native compact"),
                },
            )
        return Response(status_code=200)

    async def _handle_pi_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.pi_native.bridge import bridge_dir_for_session_id, enqueue_compact

        try:
            await asyncio.to_thread(
                enqueue_compact,
                bridge_dir_for_session_id(conv_id),
            )
        except OSError as exc:
            _logger.warning(
                "Pi-native compact failed for session=%s",
                conv_id,
                exc_info=True,
                extra={"session_id": conv_id},
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "pi_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="pi-native compact"),
                },
            )
        return Response(status_code=200)

    def _inject_codex_slash_command(socket_path: str, target: str, command: str) -> None:
        # Typing a slash command opens Codex's slash-command popup, which draws
        # asynchronously: an Enter sent back-to-back is swallowed by the
        # still-opening popup and the command never submits, so settle first.
        from omnigent.harnesses.claude_native.bridge import _run_tmux

        _run_tmux(socket_path, "send-keys", "-t", target, "C-u")
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, command)
        time.sleep(_CODEX_POPUP_RENDER_S)
        _run_tmux(socket_path, "send-keys", "-t", target, "Enter")

    def _inject_codex_permission_mode(
        socket_path: str,
        target: str,
        *,
        label: str,
        needs_confirm: bool,
    ) -> bool:
        # Drive Codex's /permissions popup: open it, read its rows to find the
        # digit that selects *label*, then press it. Which rows the popup lists
        # depends on the session's codex config (Read Only shows only with a
        # read-only permission profile) and their order can vary, so the digit is
        # read from the live popup. Unread popups cannot supply a safe digit.
        # Returns False only when a readable popup has no row for this label.
        from rich.console import Console
        from rich.text import Text

        from omnigent.codex_approval_modes import (
            CODEX_NATIVE_PERMISSION_PRESETS,
            codex_permissions_menu,
        )
        from omnigent.harnesses.claude_native.bridge import _capture_pane, _run_tmux
        from omnigent.harnesses.codex_native.bridge import _codex_composer_interactive

        styled_pane = Text.from_ansi(_capture_pane(socket_path, target, preserve_styles=True))
        pane = styled_pane.plain
        footer = pane.splitlines()[-3:]
        # At an idle composer, Escape can enter transcript browsing; there,
        # /permissions becomes a search. Leave overlays to the terminal user.
        if not _codex_composer_interactive(pane) or any(
            row.strip().startswith(("Browsing transcript", "Find:")) for row in footer
        ):
            raise _CodexPermissionSwitchRefused(
                "Return to Codex's message input in the Terminal view, closing any "
                "open menu or transcript search, then change the permission mode again."
            )
        # Styled capture distinguishes a dim placeholder from an identical draft.
        # A draft can also start with an empty first line.
        rows = styled_pane.split("\n")
        composer_index = next(
            index
            for index in range(len(rows) - 1, -1, -1)
            if rows[index].plain.lstrip().startswith("›")
        )
        composer = rows[composer_index].copy()
        for continuation in rows[composer_index + 1 :]:
            if not continuation.plain.strip() or not continuation.plain.startswith("  "):
                break
            composer.append("\n").append(continuation)
        console = Console()
        start = composer.plain.index("›")
        text_offsets = [
            offset
            for offset in range(start + 1, len(composer))
            if not composer.plain[offset].isspace()
        ]
        if composer.get_style_at_offset(console, start).dim or not all(
            composer.get_style_at_offset(console, offset).dim for offset in text_offsets
        ):
            raise _CodexPermissionSwitchRefused(
                "Send or clear any unsent draft and close open menus in Codex's Terminal view "
                "before changing the permission mode. Your input has not been changed."
            )
        _run_tmux(socket_path, "send-keys", "-t", target, "C-u")
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, "/permissions")
        time.sleep(_CODEX_POPUP_RENDER_S)
        _run_tmux(socket_path, "send-keys", "-t", target, "Enter")

        # Wait for the popup to draw. Anchor on seeing at least two known preset
        # rows (every popup variant lists Ask for approval and Full Access)
        # rather than any numbered line, so a numbered list still visible in the
        # transcript above can't be mistaken for the rendered popup.
        known_labels = {preset.label for preset in CODEX_NATIVE_PERMISSION_PRESETS}

        def _read_menu() -> dict[str, str]:
            pane = _capture_pane(socket_path, target)
            menu = codex_permissions_menu(pane)
            if label == "omnigent-workspace":
                rows = [
                    row
                    for line in pane.splitlines()
                    for row in codex_permissions_menu(line).items()
                ]
                matches = [digit for name, digit in rows if name == label]
                if len(matches) != 1 or any(
                    name != label and digit == matches[0] for name, digit in rows
                ):
                    menu.pop(label, None)
            return menu

        deadline = time.monotonic() + _CODEX_PERMISSION_MENU_BUDGET_S
        options: dict[str, str] = {}
        while True:
            time.sleep(_CODEX_POPUP_RENDER_S)
            options = _read_menu()
            if len(options.keys() & known_labels) >= 2:
                break
            if time.monotonic() >= deadline:
                options = {}
                break

        if options:
            # The live popup was read: trust it. A missing row means this
            # session's codex genuinely doesn't offer the preset (e.g. Read Only
            # without a read-only permission profile). Re-read once to tolerate a
            # partially-drawn popup before concluding the row is absent.
            digit = options.get(label)
            if digit is None:
                time.sleep(_CODEX_POPUP_RENDER_S)
                digit = _read_menu().get(label)
            if digit is None:
                # Close the popup so the TUI isn't stranded in it.
                _run_tmux(socket_path, "send-keys", "-t", target, "Escape")
                return False
        else:
            raise _CodexPermissionSwitchRefused(
                "Codex's permission popup could not be read. No option was selected; "
                "check the Terminal view before trying again."
            )
        _run_tmux(socket_path, "send-keys", "-l", "-t", target, digit)
        if needs_confirm:
            time.sleep(_CODEX_POPUP_RENDER_S)
            _run_tmux(socket_path, "send-keys", "-l", "-t", target, "1")
        return True

    def _codex_permission_mode_confirmed(socket_path: str, target: str, label: str) -> bool:
        from omnigent.codex_approval_modes import codex_permission_switch_confirmed
        from omnigent.harnesses.claude_native.bridge import _capture_pane

        deadline = time.monotonic() + _CODEX_PERMISSION_CONFIRM_BUDGET_S
        while True:
            if codex_permission_switch_confirmed(_capture_pane(socket_path, target), label):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(_CODEX_POPUP_RENDER_S)

    async def _handle_hermes_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.hermes_native.bridge import (
            bridge_dir_for_session_id,
            inject_compress_command,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        try:
            await asyncio.to_thread(inject_compress_command, bridge_dir, timeout_s=1.0)
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "hermes_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="hermes-native compact"),
                },
            )
        return Response(status_code=200)

    async def _handle_qwen_native_compact(conv_id: str) -> Response:
        from omnigent.harnesses.qwen_native.bridge import (
            bridge_dir_for_session_id,
            submit_user_message,
        )

        bridge_dir = bridge_dir_for_session_id(conv_id)
        _publish_event(conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id})
        try:
            await asyncio.to_thread(submit_user_message, bridge_dir, content="/compress")
        except (RuntimeError, OSError) as exc:
            _publish_event(conv_id, {"type": "response.compaction.failed", "task_id": conv_id})
            return JSONResponse(
                status_code=503,
                content={
                    "error": "qwen_native_compact_failed",
                    "detail": _client_safe_error_detail(exc, context="qwen-native compact"),
                },
            )
        return Response(status_code=200)

    def _is_sdk_compact_body(body: dict[str, Any]) -> bool:
        """Return whether a buffered body is the synthesized claude-sdk ``/compact``.

        The compact control is dispatched as a resumed turn whose sole content is
        the literal ``/compact`` slash command. The continuation drain uses this
        to dispatch a buffered ``/compact`` as its OWN turn (never coalesced
        behind a later message), so the SDK still sees it as the turn prompt and
        runs native compaction.
        """
        content = body.get("content")
        if not isinstance(content, list) or len(content) != 1:
            return False
        part = content[0]
        return (
            isinstance(part, dict)
            and part.get("type") == "input_text"
            and part.get("text") == "/compact"
        )

    async def _handle_claude_sdk_compact(
        conv_id: str, *, cancel_generation: int | None = None
    ) -> Response:
        """Compact a claude-sdk session by sending it the ``/compact`` command.

        The Claude SDK owns its own context window in the harness subprocess,
        so Omnigent-side transcript compaction is ineffective for it. The
        effective path is to send the literal ``/compact`` slash command to
        the live client, which runs native compaction — the same PreCompact
        path auto-compaction uses, whose ``response.compaction.completed`` the
        executor already emits. We do that by dispatching a resumed
        ``/compact`` turn: buffered behind an in-flight turn (the harness has a
        single client), started immediately otherwise. Returns 200 so the
        Omnigent server treats the control as handled and skips its own
        (transcript-only) compaction.
        """
        compact_body: _JsonObject = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "/compact"}],
            "conversation_id": conv_id,
        }
        if cancel_generation is not None:
            compact_body["_cancel_generation"] = cancel_generation

        def _compact_cancelled() -> Response | None:
            if (_cancel_hold is not None and conv_id in _cancel_hold) or (
                _is_stale_for_cancel is not None and _is_stale_for_cancel(conv_id, compact_body)
            ):
                if _stale_cancel_response is not None:
                    return _stale_cancel_response()
                return JSONResponse(status_code=409, content={"error": "subtree_cancelled"})
            return None

        # Serialize the active-turn check + slot bind through the same ingest
        # gate the message path uses. Without it, the idle branch's check and
        # its `_active_turns` bind straddle an `await` (history load), so a
        # message arriving in that window also sees the session idle and binds
        # the slot — the two turns then clobber each other's `_active_turns`
        # entry and race the single live SDK client. Under the gate one reaches
        # its bind before the other's check, so the loser buffers instead.
        _seq = _ingest_next_seq.get(conv_id, 0)
        _ingest_next_seq[conv_id] = _seq + 1
        _cond = _ingest_cond.get(conv_id)
        if _cond is None:
            _cond = asyncio.Condition()
            _ingest_cond[conv_id] = _cond
        async with _cond:
            while _ingest_now_serving.get(conv_id, 0) != _seq:
                await _cond.wait()
        try:
            if (cancelled_resp := _compact_cancelled()) is not None:
                return cancelled_resp
            # A turn is already running: buffer so /compact runs as the next turn
            # rather than racing the live one; the buffer drains via
            # _check_and_start_next_turn once the active turn ends. The buffered
            # compact's own in_progress comes from the executor when it later runs
            # — publishing an up-front spinner here would show "Compacting…" while
            # the prior turn is still working, so only the idle path does that.
            if conv_id in _active_turns:
                if _record_input_stamp is not None:
                    _record_input_stamp(conv_id, compact_body)
                _session_message_buffers.setdefault(conv_id, []).append(compact_body)
                return Response(status_code=200)

            try:
                new_item: _JsonObject = {
                    "type": "message",
                    "role": "user",
                    "content": compact_body["content"],
                }
                loaded_history: list[_JsonObject] | None = None
                if conv_id not in _session_histories:
                    loaded_history = await _load_history_as_input(conv_id)
                if (cancelled_resp := _compact_cancelled()) is not None:
                    return cancelled_resp
                if _record_input_stamp is not None:
                    _record_input_stamp(conv_id, compact_body)
                if loaded_history is not None:
                    loaded_history.append(new_item)
                    _session_histories[conv_id] = loaded_history
                else:
                    _session_histories[conv_id].append(new_item)

                # Publish the compaction spinner up front so the UI shows "Compacting
                # conversation…" immediately, like the native handlers — the executor's
                # own in_progress fires only once the SDK PreCompact hook hits (mid-turn),
                # by which point the generic running status has shown "Working…". The
                # relay swallows the executor's later duplicate; `completed` (or the
                # turn-end `failed` fallback in _on_proxy_stream_end) clears the spinner.
                _publish_event(
                    conv_id, {"type": "response.compaction.in_progress", "task_id": conv_id}
                )
                _sdk_compact_inprogress.add(conv_id)
                _begin_turn_slot(conv_id)
                _publish_turn_status(conv_id, "running")
                _turn_task = asyncio.create_task(
                    _run_turn_bg(
                        compact_body,
                        conv_id,
                        _cli_runtime_lifecycle.turn_token(conv_id),
                    ),
                    name=f"compact-{conv_id}",
                )
                _active_turns[conv_id] = _turn_task
                _turn_task.add_done_callback(_background_tasks.discard)
                _background_tasks.add(_turn_task)
            except Exception:
                # Never strand the spinner if the turn fails to start.
                if conv_id in _sdk_compact_inprogress:
                    _sdk_compact_inprogress.discard(conv_id)
                    _publish_event(
                        conv_id, {"type": "response.compaction.failed", "task_id": conv_id}
                    )
                raise
            return Response(status_code=200)
        finally:
            async with _cond:
                _ingest_now_serving[conv_id] = _seq + 1
                _cond.notify_all()

    def _retire_ingest_ticket(conv_id: str, seq: int, cond: asyncio.Condition) -> None:
        """Advance the ingest gate past an abandoned ticket once its turn comes."""

        async def retire() -> None:
            async with cond:
                while _ingest_now_serving.get(conv_id, 0) < seq:
                    if _ingest_cond.get(conv_id) is not cond:
                        return  # The session's gate was torn down meanwhile.
                    await cond.wait()
                if _ingest_now_serving.get(conv_id, 0) == seq:
                    _ingest_now_serving[conv_id] = seq + 1
                    cond.notify_all()

        task = asyncio.create_task(retire(), name=f"retire-ingest-{conv_id}")
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

    async def _run_idle_control(
        conv_id: str,
        gone_error: str,
        busy_error: str,
        on_idle: Callable[[], Coroutine[Any, Any, Response]],
        *,
        busy_detail: str = "A turn is running; stop it before /clear.",
    ) -> Response:
        """Keep new input behind the control until it finishes on the idle session."""
        _seq = _ingest_next_seq.get(conv_id, 0)
        _ingest_next_seq[conv_id] = _seq + 1
        _cond = _ingest_cond.setdefault(conv_id, asyncio.Condition())
        try:
            async with _cond:
                while _ingest_now_serving.get(conv_id, 0) != _seq:
                    if _ingest_cond.get(conv_id) is not _cond:
                        # The session was deleted while this waited: its gate
                        # is gone, so answer without recreating it.
                        return JSONResponse(
                            status_code=410,
                            content={
                                "error": gone_error,
                                "detail": "The session was deleted.",
                            },
                        )
                    await _cond.wait()
        except asyncio.CancelledError:
            # Give up the place in line without jumping the input ahead of it,
            # or later input for the session would wait on it forever.
            _retire_ingest_ticket(conv_id, _seq, _cond)
            raise
        try:
            if conv_id in _active_turns or _session_message_buffers.get(conv_id):
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": busy_error,
                        "detail": busy_detail,
                    },
                )
            return await on_idle()
        finally:
            async with _cond:
                if _ingest_cond.get(conv_id) is _cond:
                    _ingest_now_serving[conv_id] = _seq + 1
                    _cond.notify_all()

    async def _handle_claude_sdk_clear(conv_id: str) -> Response:
        """Drop a claude-sdk session's live client and history before ``/clear``.

        Called only for a ``clear`` marked ``continue_in_new_session``: the
        server then continues the work in a fresh session, so this one ends
        here; a later message rebuilds its client from the transcript.
        Refused with 409 while a turn runs or messages wait for one, through
        the same ingest gate the message path uses.
        """

        async def _clear() -> Response:
            _session_histories.pop(conv_id, None)
            await _release_session_harness(conv_id)
            return Response(status_code=200)

        return await _run_idle_control(
            conv_id,
            "claude_sdk_clear_session_gone",
            "claude_sdk_clear_busy",
            _clear,
        )

    async def _handle_claude_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            display_cost_approval_popup,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        config_file = await _native_cost_popup_config_file(conv_id, "claude-native")
        try:
            await asyncio.to_thread(
                display_cost_approval_popup,
                bridge_dir,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
                timeout_s=1.0,
                config_file=config_file,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="claude-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_codex_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_cost_popup

        registry = resource_registry.terminal_registry
        instance = registry.get_native(conv_id, "codex", "main") if registry is not None else None
        if instance is None or not instance.running:
            return Response(status_code=204)
        config_file = await _native_cost_popup_config_file(conv_id, "codex-native")
        try:
            await asyncio.to_thread(
                launch_cost_popup,
                str(instance.socket_path),
                instance.tmux_target,
                config_file,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="codex-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_opencode_native_cost_popup(
        conv_id: str,
        elicitation_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_cost_popup

        registry = resource_registry.terminal_registry
        instance = (
            registry.get_native(conv_id, "opencode", "main") if registry is not None else None
        )
        if instance is None or not instance.running:
            return Response(status_code=204)
        config_file = await _native_cost_popup_config_file(conv_id, "opencode-native")
        try:
            await asyncio.to_thread(
                launch_cost_popup,
                str(instance.socket_path),
                instance.tmux_target,
                config_file,
                session_id=conv_id,
                elicitation_id=elicitation_id,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_cost_popup_failed",
                    "detail": _client_safe_error_detail(exc, context="opencode-native cost popup"),
                },
            )
        return Response(status_code=204)

    async def _handle_opencode_native_blocked_notice(
        conv_id: str,
        message: str,
        policy_name: str | None = None,
    ) -> Response:
        from omnigent.native.native_cost_popup import launch_blocked_notice

        registry = resource_registry.terminal_registry
        instance = (
            registry.get_native(conv_id, "opencode", "main") if registry is not None else None
        )
        if instance is None or not instance.running:
            return Response(status_code=204)
        try:
            await asyncio.to_thread(
                launch_blocked_notice,
                str(instance.socket_path),
                instance.tmux_target,
                message=message,
                policy_name=policy_name,
            )
        except (RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_blocked_notice_failed",
                    "detail": _client_safe_error_detail(
                        exc, context="opencode-native blocked notice"
                    ),
                },
            )
        return Response(status_code=204)

    return NativeControls(
        handle_antigravity_native_permission_mode_change=_handle_antigravity_native_permission_mode_change,
        handle_antigravity_native_model_change=_handle_antigravity_native_model_change,
        handle_antigravity_native_effort_change=_handle_antigravity_native_effort_change,
        codex_native_model_options=_codex_native_model_options,
        handle_claude_native_btw_dismiss=_handle_claude_native_btw_dismiss,
        handle_claude_native_clear=_handle_claude_native_clear,
        handle_claude_native_compact=_handle_claude_native_compact,
        handle_claude_native_cost_popup=_handle_claude_native_cost_popup,
        handle_claude_native_effort_change=_handle_claude_native_effort_change,
        handle_claude_native_model_change=_handle_claude_native_model_change,
        handle_claude_native_permission_mode_change=_handle_claude_native_permission_mode_change,
        handle_claude_native_slash_command=_handle_claude_native_slash_command,
        handle_claude_native_queued_message_edit=_handle_claude_native_queued_message_edit,
        handle_claude_sdk_clear=_handle_claude_sdk_clear,
        handle_claude_sdk_compact=_handle_claude_sdk_compact,
        handle_codex_native_approval_mode_change=_handle_codex_native_approval_mode_change,
        stop_codex_native_helpers=_stop_codex_native_helpers,
        handle_codex_native_clear=_handle_codex_native_clear,
        handle_codex_native_compact=_handle_codex_native_compact,
        handle_codex_native_cost_popup=_handle_codex_native_cost_popup,
        handle_codex_native_plan_mode_change=_handle_codex_native_plan_mode_change,
        handle_codex_native_settings_update=_handle_codex_native_settings_update,
        handle_codex_native_slash_command=_handle_codex_native_slash_command,
        handle_cursor_native_compact=_handle_cursor_native_compact,
        handle_cursor_native_model_change=_handle_cursor_native_model_change,
        handle_devin_native_compact=_handle_devin_native_compact,
        handle_devin_native_effort_change=_handle_devin_native_effort_change,
        handle_devin_native_model_change=_handle_devin_native_model_change,
        handle_devin_native_permission_mode_change=_handle_devin_native_permission_mode_change,
        handle_hermes_native_compact=_handle_hermes_native_compact,
        handle_kiro_native_model_change=_handle_kiro_native_model_change,
        handle_opencode_native_blocked_notice=_handle_opencode_native_blocked_notice,
        handle_opencode_native_clear=_handle_opencode_native_clear,
        handle_opencode_native_compact=_handle_opencode_native_compact,
        handle_opencode_native_cost_popup=_handle_opencode_native_cost_popup,
        handle_opencode_native_model_change=_handle_opencode_native_model_change,
        handle_pi_native_compact=_handle_pi_native_compact,
        handle_pi_native_effort_change=_handle_pi_native_effort_change,
        handle_pi_native_model_change=_handle_pi_native_model_change,
        handle_qwen_native_compact=_handle_qwen_native_compact,
        is_sdk_compact_body=_is_sdk_compact_body,
        opencode_native_model_options=_opencode_native_model_options,
        run_idle_clear=_run_idle_control,
        teardown_session_terminals=_teardown_session_terminals,
    )
