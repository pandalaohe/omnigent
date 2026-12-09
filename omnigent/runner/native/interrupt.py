"""Native-harness interrupt / stop control for the runner app.

The runner receives ``interrupt`` and ``stop_session`` events on
``/v1/sessions/{id}/events`` and must forward them into the resident vendor
TUI/bridge for the session's native harness. The per-harness logic used to be
sixteen closures inside :mod:`omnigent.runner.app`; this module collapses them
onto one :class:`NativeInterruptRunner` so the dispatch is registry-driven.

Mirrors :class:`omnigent.runner.codex.goal.CodexGoalRunner`: app-scope state
(the AP client, resource registry, event publisher, sub-agent wake plumbing) is
injected at construction so the class stays out of the already-large app module
while preserving the exact behavior of the original closures.

The eight uniform interrupt harnesses and seven uniform stop harnesses differ
only by bridge module, control-function name, and error label; they collapse to
two parametrized methods driven by :data:`_UNIFORM_INTERRUPT` /
:data:`_UNIFORM_STOP`. claude interrupt (bridge-id resolution), codex interrupt
(MCP-startup + app-server ``turn/interrupt``), and opencode interrupt (native
``POST /api/session/{id}/interrupt``) keep dedicated methods; claude stop is likewise
special-cased and codex/pi alias stop to their interrupt handler.

Antigravity/OpenCode stop closes the runner-owned terminal instance and
OpenCode's per-session server. Antigravity soft interrupt falls through to
in-process cancellation; OpenCode soft interrupt uses its native abort API.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import httpx
from fastapi.responses import JSONResponse, Response

from omnigent.entities.subagent_terminal import TerminalEnvelope
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runner.native.orchestration import (
    _cancel_auto_forwarder_task,
    _claude_native_bridge_id_for_session,
)
from omnigent.runner.resource_registry import (
    _STATUS_EMITTING_TERMINAL_ROLES,
    SessionResourceRegistry,
)

if TYPE_CHECKING:
    from pathlib import Path

    from omnigent.harness_plugins import NativeCodingAgent
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.runner.session_runtime_lifecycle import SessionRuntimeLock


class SubagentDeliveryAck(Protocol):
    """Result of attempting to deliver a terminal sub-agent payload."""

    @property
    def delivered(self) -> bool:
        raise NotImplementedError

    @property
    def entry(self) -> object | None:
        raise NotImplementedError

    @property
    def reason(self) -> str:
        raise NotImplementedError


class MarkSubagentTerminalAndWake(Protocol):
    """Mark a sub-agent work entry terminal and wake its parent."""

    def __call__(
        self,
        child_session_id: str,
        *,
        status: str,
        output: str | None,
        only_if_work_id: str | None = None,
        terminal: TerminalEnvelope | None = None,
        confirmed_cancellation: bool = False,
    ) -> SubagentDeliveryAck:
        raise NotImplementedError


class ClientSafeErrorDetail(Protocol):
    """Log an exception and return safe client-facing detail."""

    def __call__(self, exc: BaseException, *, context: str) -> str:
        raise NotImplementedError


class SubagentWorkIdForSession(Protocol):
    """Return the ``work_id`` of the dispatch currently registered for a child."""

    def __call__(self, conv_id: str) -> str | None:
        raise NotImplementedError


class CodexBridgeStateForSession(Protocol):
    """Resolve a Codex app-server bridge state and its directory for a session.

    Returns the state (or ``None``) together with the bridge directory it was
    read from, resolved from a single label lookup so a caller that then clears
    the turn or publishes against the directory acts on the same bridge.
    """

    async def __call__(
        self,
        conv_id: str,
        *,
        action: str,
        missing_state_log_level: int = logging.WARNING,
    ) -> tuple[CodexNativeBridgeState | None, Path]:
        raise NotImplementedError


@dataclass(frozen=True)
class _UniformInterrupt:
    """Descriptor for a uniform bridge-inject interrupt handler.

    :param module: The harness bridge module, e.g. ``"omnigent.harnesses.pi_native.bridge"``.
    :param inject_fn: The bridge control function name — ``"inject_interrupt"``
        for the TUI harnesses, ``"enqueue_interrupt"`` for pi.
    :param error_code: The structured error code returned on failure, e.g.
        ``"pi_native_interrupt_failed"``.
    :param context: The ``_client_safe_error_detail`` context label.
    :param error_types: Exception types the inject call may raise that map to a
        503 (pi raises ``OSError``; the TUI harnesses raise ``RuntimeError``).
    :param with_timeout: Whether the inject call takes a ``timeout_s=`` kwarg
        (the TUI harnesses do; pi's ``enqueue_interrupt`` does not).
    :param log_on_error: Whether to log a warning before the 503 — only pi's
        original handler did; the TUI handlers returned without logging.
    """

    module: str
    inject_fn: str
    error_code: str
    context: str
    error_types: tuple[type[BaseException], ...]
    with_timeout: bool
    log_on_error: bool = False


@dataclass(frozen=True)
class _UniformStop:
    """Descriptor for a uniform bridge-kill stop handler.

    :param module: The harness bridge module.
    :param error_code: The structured error code returned on failure.
    :param context: The ``_client_safe_error_detail`` context label.
    :param display_name: Human name for the delivery-not-confirmed warning.
    """

    module: str
    error_code: str
    context: str
    display_name: str


# The eight uniform interrupt harnesses (claude/codex are special-cased). pi uses
# enqueue_interrupt + OSError and no timeout; the rest inject_interrupt +
# RuntimeError + timeout_s.
_UNIFORM_INTERRUPT: dict[str, _UniformInterrupt] = {
    "pi": _UniformInterrupt(
        "omnigent.harnesses.pi_native.bridge",
        "enqueue_interrupt",
        "pi_native_interrupt_failed",
        "pi-native interrupt",
        (OSError,),
        False,
        log_on_error=True,
    ),
    "cursor": _UniformInterrupt(
        "omnigent.harnesses.cursor_native.bridge",
        "inject_interrupt",
        "cursor_native_interrupt_failed",
        "cursor-native interrupt",
        (RuntimeError,),
        True,
    ),
    "goose": _UniformInterrupt(
        "omnigent.harnesses.goose_native.bridge",
        "inject_interrupt",
        "goose_native_interrupt_failed",
        "goose-native interrupt",
        (RuntimeError,),
        True,
    ),
    "kiro": _UniformInterrupt(
        "omnigent.harnesses.kiro_native.bridge",
        "inject_interrupt",
        "kiro_native_interrupt_failed",
        "kiro-native interrupt",
        (RuntimeError,),
        True,
    ),
    "kimi": _UniformInterrupt(
        "omnigent.harnesses.kimi_native.bridge",
        "inject_interrupt",
        "kimi_native_interrupt_failed",
        "kimi-native interrupt",
        (RuntimeError,),
        True,
    ),
    "hermes": _UniformInterrupt(
        "omnigent.harnesses.hermes_native.bridge",
        "inject_interrupt",
        "hermes_native_interrupt_failed",
        "hermes-native interrupt",
        (RuntimeError,),
        True,
    ),
    "qwen": _UniformInterrupt(
        "omnigent.harnesses.qwen_native.bridge",
        "inject_interrupt",
        "qwen_native_interrupt_failed",
        "qwen-native interrupt",
        (RuntimeError,),
        True,
    ),
    "devin": _UniformInterrupt(
        "omnigent.harnesses.devin_native.bridge",
        "inject_interrupt",
        "devin_native_interrupt_failed",
        "devin-native interrupt",
        (RuntimeError,),
        True,
    ),
}

# The seven uniform stop harnesses (claude has a special stop; codex/pi have no
# distinct stop — they route to interrupt, handled in ``stop``).
_UNIFORM_STOP: dict[str, _UniformStop] = {
    "cursor": _UniformStop(
        "omnigent.harnesses.cursor_native.bridge",
        "cursor_native_stop_failed",
        "cursor-native stop",
        "Cursor",
    ),
    "goose": _UniformStop(
        "omnigent.harnesses.goose_native.bridge",
        "goose_native_stop_failed",
        "goose-native stop",
        "Goose",
    ),
    "kiro": _UniformStop(
        "omnigent.harnesses.kiro_native.bridge",
        "kiro_native_stop_failed",
        "kiro-native stop",
        "Kiro",
    ),
    "kimi": _UniformStop(
        "omnigent.harnesses.kimi_native.bridge",
        "kimi_native_stop_failed",
        "kimi-native stop",
        "Kimi",
    ),
    "hermes": _UniformStop(
        "omnigent.harnesses.hermes_native.bridge",
        "hermes_native_stop_failed",
        "hermes-native stop",
        "Hermes",
    ),
    "qwen": _UniformStop(
        "omnigent.harnesses.qwen_native.bridge",
        "qwen_native_stop_failed",
        "qwen-native stop",
        "Qwen",
    ),
    "devin": _UniformStop(
        "omnigent.harnesses.devin_native.bridge",
        "devin_native_stop_failed",
        "devin-native stop",
        "Devin",
    ),
}


def native_agent_for_cancel(wrapper_label: str | None) -> NativeCodingAgent | None:
    """Resolve a native agent from a session wrapper or sub-agent wrapper label.

    :param wrapper_label: ``omnigent.wrapper`` value, e.g. ``"goose-native-ui"``
        or ``"claude-code-native-ui-subagent"``.
    :returns: The matching :class:`~omnigent.harness_plugins.NativeCodingAgent`,
        or ``None`` when the label is missing or not native.
    """
    from omnigent.native.native_coding_agents import (
        NATIVE_CODING_AGENTS,
        native_coding_agent_for_wrapper_label,
    )

    agent = native_coding_agent_for_wrapper_label(wrapper_label)
    if agent is not None:
        return agent
    if not wrapper_label:
        return None
    for candidate in NATIVE_CODING_AGENTS:
        if candidate.subagent_wrapper_label == wrapper_label:
            return candidate
    return None


def is_native_subagent_wrapper_label(wrapper_label: str | None) -> bool:
    """Return whether *wrapper_label* names a harness's own sub-agent mirror."""
    if not wrapper_label:
        return False
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    return any(
        candidate.subagent_wrapper_label == wrapper_label for candidate in NATIVE_CODING_AGENTS
    )


def subagent_mirror_not_stopped_payload(
    task_id: str,
    *,
    status: str,
    wrapper_label: str | None = None,
) -> dict[str, object]:
    """Return an honest not-stopped payload for a pane-less native sub-agent mirror."""
    agent = native_agent_for_cancel(wrapper_label)
    harness_label = agent.harness if agent is not None else "native"
    return {
        "cancelled": False,
        "stopped": False,
        "cancel_requested": True,
        "cancel_confirmed": False,
        "best_effort": True,
        "task_id": task_id,
        "status": status,
        "stop_route": "parent_session_interrupt",
        "message": (
            f"Native sub-agent mirror ({harness_label}) has no independent pane to stop; "
            "interrupt or stop the parent session in its native TUI instead."
        ),
    }


def native_session_has_active_work(pane_status: str | None, has_active_turn: bool) -> bool:
    """Prefer an observed pane state over a possibly-lagging task slot."""
    if pane_status is not None:
        return pane_status in {"running", "waiting"}
    return has_active_turn


def native_cancel_capability(wrapper_label: str | None) -> str:
    """Classify a child's wrapper for parent-side ``sys_cancel_task`` routing.

    Mirrors :meth:`NativeInterruptRunner.stop` instead of comparing one Claude
    wrapper label:

    * ``"stop"`` — dedicated or uniform hard-stop handlers
    * ``"best_effort"`` — remaining native agents (Codex/Pi alias stop to
      interrupt)
    * ``"inprocess"`` — no native agent for this label

    :param wrapper_label: The work entry's ``omnigent.wrapper`` value.
    :returns: One of ``"stop"``, ``"best_effort"``, or ``"inprocess"``.
    """
    agent = native_agent_for_cancel(wrapper_label)
    if agent is None:
        return "inprocess"
    if agent.key in {"claude", "antigravity", "opencode"} or agent.key in _UNIFORM_STOP:
        return "stop"
    return "best_effort"


# How long an unresolved interrupt may wait for the harness's own terminal
# edge before the dispatch is reported ``cancelled`` to the parent anyway.
# An interrupted native agent usually aborts without firing any turn-end
# hook, so this timer is the liveness floor that keeps the parent from
# hanging; a confirmed completion that lands later still corrects the record.
_NATIVE_INTERRUPT_CANCEL_GRACE_S = 20.0
_CODEX_INTERRUPT_TIMEOUT_S = 5.0
_CODEX_INTERRUPT_CLOSE_TIMEOUT_S = 1.0


class NativeInterruptRunner:
    """Forward interrupt / stop events into a session's native harness bridge."""

    def __init__(
        self,
        *,
        server_client: httpx.AsyncClient,
        resource_registry: SessionResourceRegistry,
        publish_event: Callable[[str, dict[str, object]], None],
        mark_subagent_terminal_and_wake: MarkSubagentTerminalAndWake,
        session_sub_agent_names: Mapping[str, str],
        session_has_active_work: Callable[[str], bool],
        codex_bridge_state_for_session: CodexBridgeStateForSession,
        client_safe_error_detail: ClientSafeErrorDetail,
        logger: logging.Logger,
        runtime_lock_for_session: Callable[[str], SessionRuntimeLock],
        cancel_session_turn: Callable[[str], Awaitable[object]],
        subagent_work_id_for_session: SubagentWorkIdForSession | None = None,
    ) -> None:
        self._server_client = server_client
        self._resource_registry = resource_registry
        self._publish_event = publish_event
        self._mark_subagent_terminal_and_wake = mark_subagent_terminal_and_wake
        self._session_sub_agent_names = session_sub_agent_names
        self._session_has_active_work = session_has_active_work
        self._codex_bridge_state_for_session = codex_bridge_state_for_session
        self._client_safe_error_detail = client_safe_error_detail
        self._logger = logger
        self._runtime_lock_for_session = runtime_lock_for_session
        self._cancel_session_turn = cancel_session_turn
        self._subagent_work_id_for_session = subagent_work_id_for_session
        # Sessions whose native interrupt was injected but whose turn outcome is
        # still unknown; resolved by the next terminal edge or the grace timer,
        # whichever lands first. The value is the ``work_id`` of the dispatch the
        # interrupt was raised for, so a delayed cancel never lands on a newer
        # send that reused the same child session.
        self._pending_interrupts: dict[str, str | None] = {}
        self._pending_interrupt_timers: dict[str, asyncio.TimerHandle] = {}
        # Sessions whose latest Codex interrupt stopped MCP startup and then left
        # the rest to the runner (see :meth:`take_codex_startup_stop`).
        self._codex_startup_stops: set[str] = set()

    def take_codex_startup_stop(self, conv_id: str) -> bool:
        """
        Report, once, whether the latest Codex interrupt stopped the session's MCP startup.

        :meth:`interrupt` returns ``None`` for Codex both when there was nothing to
        stop and when only MCP startup was stopped, so the runner may still cancel
        a held message. A Stop that finds no runner turn uses this to answer that
        it took effect rather than that the session was idle.

        :param conv_id: Session the interrupt was for.
        :returns: ``True`` when that interrupt cancelled pending MCP servers.
        """
        if conv_id not in self._codex_startup_stops:
            return False
        self._codex_startup_stops.discard(conv_id)
        return True

    async def interrupt(
        self, harness_name: str | None, conv_id: str, *, prompt_pending: bool = False
    ) -> Response | None:
        """Dispatch an interrupt to the harness's bridge.

        :param harness_name: The session's native harness label.
        :param conv_id: The session (conversation) id.
        :param prompt_pending: Whether a live question waiter proves the pane is
            parked on a user prompt; Claude's stale-Stop idle guard is skipped
            so the interrupt still reaches the dialog. Re-checked after the
            bridge-id lookup, since the question may be answered meanwhile.
        :returns: A response when this harness has an interrupt handler, else
            ``None`` so the caller falls through to the in-process turn cancel
            (antigravity).
        """
        agent = native_coding_agent_for_harness(harness_name)
        if agent is None:
            return None
        key = agent.key
        if key == "claude":
            return await self._claude_interrupt(conv_id, prompt_pending=prompt_pending)
        if key == "codex":
            return await self._codex_interrupt(conv_id)
        if key == "opencode":
            return await self._opencode_interrupt(conv_id)
        if key == "antigravity":
            return await self._antigravity_interrupt(conv_id)
        spec = _UNIFORM_INTERRUPT.get(key)
        if spec is None:
            return None
        return await self._uniform_interrupt(spec, conv_id, terminal_role=agent.harness)

    async def stop(
        self,
        harness_name: str | None,
        conv_id: str,
        *,
        reject_placeholder_if_active: bool = False,
    ) -> Response | None:
        """Dispatch a stop_session to the harness's bridge.

        codex/pi/opencode have no distinct stop — they route to their interrupt
        handler.

        :returns: A response when this harness has a stop handler, else ``None``
            so the caller falls through to the in-process turn cancel.
        """
        agent = native_coding_agent_for_harness(harness_name)
        if agent is None:
            return None
        key = agent.key
        if key == "claude":
            return await self._claude_stop(conv_id)
        if key in {"antigravity", "opencode"}:
            # Turns hold the runtime shared; cancel before waiting for exclusive ownership.
            await self._cancel_session_turn(conv_id)
            async with self._runtime_lock_for_session(conv_id).exclusive():
                return await self._owned_native_stop(
                    agent,
                    conv_id,
                    reject_placeholder_if_active=reject_placeholder_if_active,
                )
        if key in ("codex", "pi"):
            return await self.interrupt(harness_name, conv_id)
        spec = _UNIFORM_STOP.get(key)
        if spec is None:
            return None
        return await self._uniform_stop(spec, conv_id)

    def _defer_parent_wake_after_native_interrupt(self, conv_id: str) -> None:
        """Record the interrupt instead of guessing a terminal status.

        Injecting an Escape does not confirm the agent stopped: it may abort
        mid-task or survive and finish. Reporting ``cancelled`` here locked the
        dispatch and discarded a genuine result that landed afterwards. The
        outcome is decided by whichever arrives first: the harness's terminal
        edge (``external_session_status``) or the grace timer.
        """
        # Capture the dispatch this interrupt is for so a delayed cancel can be
        # bound to it and never lands on a newer send that reused this session.
        work_id = (
            self._subagent_work_id_for_session(conv_id)
            if self._subagent_work_id_for_session is not None
            else None
        )
        # Deduplicate only within the SAME dispatch. A pending record left by an
        # earlier dispatch (e.g. one the launch reaper failed before its timer
        # fired) must not suppress a new dispatch's own record and timer — that
        # would leave the new dispatch with no cancellation fallback while the
        # stale timer rejects itself as superseded. Replace the stale record.
        if conv_id in self._pending_interrupts and self._pending_interrupts[conv_id] == work_id:
            return
        stale_timer = self._pending_interrupt_timers.pop(conv_id, None)
        if stale_timer is not None:
            stale_timer.cancel()
        self._pending_interrupts[conv_id] = work_id
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._pending_interrupt_timers[conv_id] = loop.call_later(
            _NATIVE_INTERRUPT_CANCEL_GRACE_S,
            self._deliver_unconfirmed_interrupt_cancel,
            conv_id,
        )

    async def _owned_native_stop(
        self,
        agent: NativeCodingAgent,
        conv_id: str,
        *,
        reject_placeholder_if_active: bool = False,
    ) -> Response:
        """Close only resources owned by this session, confirming cleanup before idle."""
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.native import orchestration
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

        terminal_registry = self._resource_registry.terminal_registry
        server = (
            orchestration._AUTO_OPENCODE_SERVERS.get(conv_id) if agent.key == "opencode" else None
        )
        forwarder = orchestration._AUTO_FORWARDER_TASKS.get(conv_id)
        work_id = (
            self._subagent_work_id_for_session(conv_id)
            if self._subagent_work_id_for_session is not None
            else None
        )
        try:
            if terminal_registry is None:
                raise RuntimeError("Terminal ownership registry is unavailable")
            if agent.key == "antigravity":
                stopped = await self._antigravity_interrupt(
                    conv_id, reject_placeholder_if_active=reject_placeholder_if_active
                )
                if stopped is not None and stopped.status_code >= 400:
                    return stopped
            # Capture instance identity before yielding; never close a replacement pane.
            entries = terminal_registry.list_for_conversation(conv_id)
            for entry in entries:
                terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
                outcome = await self._resource_registry.close_terminal_detailed(
                    conv_id, terminal_id, expected_instance=entry.instance
                )
                if outcome not in {"closed", "absent"} or await entry.instance.is_alive():
                    raise RuntimeError(f"Terminal stop is unconfirmed: {terminal_id} ({outcome})")
                _publish_terminal_deleted_event(
                    conversation_id=conv_id,
                    terminal_name=entry.terminal_name,
                    session_key=entry.session_key,
                    publish_event=self._publish_event,
                )
            if server is not None:
                # The forwarder suppresses close errors; use the captured owner directly.
                await server.close()
                if orchestration._AUTO_OPENCODE_SERVERS.get(conv_id) is server:
                    orchestration._AUTO_OPENCODE_SERVERS.pop(conv_id)
            if forwarder is not None:
                if orchestration._AUTO_FORWARDER_TASKS.get(conv_id) is forwarder:
                    orchestration._AUTO_FORWARDER_TASKS.pop(conv_id)
                if not forwarder.done():
                    forwarder.cancel()
                    _, pending = await asyncio.wait({forwarder}, timeout=1.0)
                    if pending:
                        raise RuntimeError("Native forwarder did not finish stopping")
        except (RuntimeError, OSError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": f"{agent.key}_native_stop_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context=f"{agent.key}-native stop"
                    ),
                },
            )
        self.clear_pending_interrupt(conv_id)
        self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id, status="cancelled", output=None, only_if_work_id=work_id
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "%s-native stop: sub-agent delivery not confirmed; session=%s reason=%s",
                agent.key,
                conv_id,
                delivery_ack.reason,
            )
        return Response(status_code=204)

    def take_pending_interrupt(self, conv_id: str) -> tuple[bool, str | None]:
        """Consume a recorded-but-unresolved interrupt for *conv_id*.

        :returns: ``(was_pending, work_id)`` — whether an interrupt was pending
            and the ``work_id`` it was raised for (``None`` when unknown). The
            caller now owns resolving that dispatch's terminal status, binding
            any cancel to ``work_id`` so it cannot settle a newer dispatch.
        """
        was_pending = conv_id in self._pending_interrupts
        work_id = self._pending_interrupts.pop(conv_id, None)
        timer = self._pending_interrupt_timers.pop(conv_id, None)
        if timer is not None:
            timer.cancel()
        return was_pending, work_id

    def resolve_pending_interrupt(
        self, conv_id: str, current_work_id: str | None
    ) -> tuple[bool, str | None]:
        """Consume a pending interrupt only when it belongs to the current dispatch.

        A pending interrupt records the ``work_id`` it was raised for. When an
        idle edge arrives for *conv_id*, it resolves that interrupt only if the
        dispatch now registered is the same one; otherwise the pending record is
        stale (its dispatch exited or was superseded by a new send that reused
        the child) and must NOT capture this idle — for a legacy harness that
        idle is the *new* dispatch's completion. The stale record is dropped and
        ``(False, None)`` returned so the caller processes the idle normally.

        :param conv_id: Session/conversation id, e.g. ``"conv_abc123"``.
        :param current_work_id: ``work_id`` of the dispatch now registered for
            *conv_id*, or ``None`` when none is tracked.
        :returns: ``(resolved, work_id)`` — ``resolved`` is ``True`` only when a
            pending interrupt for the current dispatch was consumed.
        """
        if conv_id not in self._pending_interrupts:
            return False, None
        pending_work_id = self._pending_interrupts.get(conv_id)
        if current_work_id is None or pending_work_id != current_work_id:
            # Stale (or unbindable) pending: drop it, but let the idle be
            # handled as the current dispatch's own outcome.
            self.clear_pending_interrupt(conv_id)
            return False, None
        self.take_pending_interrupt(conv_id)
        return True, pending_work_id

    def clear_pending_interrupt(self, conv_id: str) -> None:
        """Drop any recorded interrupt whose outcome another path resolved."""
        self.take_pending_interrupt(conv_id)

    def _deliver_unconfirmed_interrupt_cancel(self, conv_id: str) -> None:
        """Grace-timer fallback: no terminal edge followed the interrupt."""
        was_pending, work_id = self.take_pending_interrupt(conv_id)
        if not was_pending:
            return
        if work_id is None:
            # The interrupt was never bound to a dispatch (no work entry existed
            # when it fired — e.g. a runner restart hadn't recovered it yet).
            # Delivering ``cancelled`` now could settle a *newer* send that has
            # since reused this child session, permanently mislabeling it. Skip:
            # the restart recovery scan owns children with no live work entry.
            self._logger.info(
                "Native interrupt grace timer: no dispatch bound for session=%s; "
                "skipping cancel to avoid settling a reused dispatch",
                conv_id,
            )
            return
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            only_if_work_id=work_id,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "Native interrupt: sub-agent delivery not confirmed; session=%s reason=%s",
                conv_id,
                delivery_ack.reason,
            )

    async def _teardown_session_terminals(self, conv_id: str) -> None:
        from omnigent.entities.session_resources import terminal_resource_id
        from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

        terminal_registry = self._resource_registry.terminal_registry
        if terminal_registry is None:
            return
        terminals = [
            (entry.terminal_name, entry.session_key)
            for entry in terminal_registry.list_for_conversation(conv_id)
        ]
        for terminal_name, session_key in terminals:
            terminal_id = terminal_resource_id(terminal_name, session_key)
            try:
                await self._resource_registry.close_terminal(conv_id, terminal_id)
            except (RuntimeError, OSError):
                self._logger.warning(
                    "Failed to close terminal %s for session %s during stop",
                    terminal_id,
                    conv_id,
                    exc_info=True,
                )
            _publish_terminal_deleted_event(
                conversation_id=conv_id,
                terminal_name=terminal_name,
                session_key=session_key,
                publish_event=self._publish_event,
            )

    async def _uniform_interrupt(
        self, spec: _UniformInterrupt, conv_id: str, *, terminal_role: str | None = None
    ) -> Response:
        module = importlib.import_module(spec.module)
        bridge_dir = module.bridge_dir_for_session_id(conv_id)
        inject = getattr(module, spec.inject_fn)
        try:
            if spec.with_timeout:
                await asyncio.to_thread(inject, bridge_dir, timeout_s=1.0)
            else:
                await asyncio.to_thread(inject, bridge_dir)
        except spec.error_types as exc:
            if spec.log_on_error:
                self._logger.warning(
                    "%s failed for session=%s", spec.context, conv_id, exc_info=True
                )
            return JSONResponse(
                status_code=503,
                content={
                    "error": spec.error_code,
                    "detail": self._client_safe_error_detail(exc, context=spec.context),
                },
            )
        # A harness excluded from PTY-derived status owns its own cancel edge: an
        # interrupt fires no lifecycle hook, so without this the web spins forever.
        # The ones still on the watcher get their idle from pane quiescence, which
        # is why publishing here would double it.
        if terminal_role is not None and terminal_role not in _STATUS_EMITTING_TERMINAL_ROLES:
            self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # Cursor's stop hook owns the outcome; a timer-based cancellation
        # would discard a result that arrives after its grace window.
        if terminal_role != "cursor-native":
            self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def _uniform_stop(self, spec: _UniformStop, conv_id: str) -> Response:
        module = importlib.import_module(spec.module)
        try:
            await asyncio.to_thread(
                module.kill_session, module.bridge_dir_for_session_id(conv_id), timeout_s=1.0
            )
        except RuntimeError as exc:
            # 503 means the kill attempt failed — including a transient tmux
            # error against a still-running pane. This is not proof the pane
            # is already gone. Claude's genuine gone case is
            # ``TmuxSessionNotAdvertised`` and returns 204 from ``_claude_stop``.
            return JSONResponse(
                status_code=503,
                content={
                    "error": spec.error_code,
                    "detail": self._client_safe_error_detail(exc, context=spec.context),
                },
            )
        await self._teardown_session_terminals(conv_id)
        await _cancel_auto_forwarder_task(conv_id)
        self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # The kill is confirmed, so this ``cancelled`` is truthful and settles
        # any interrupt still waiting on its outcome.
        self.clear_pending_interrupt(conv_id)
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            confirmed_cancellation=True,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "%s-native stop succeeded but sub-agent delivery was "
                "not confirmed; session=%s reason=%s",
                spec.display_name,
                conv_id,
                delivery_ack.reason,
            )
        return Response(status_code=204)

    async def _claude_interrupt(self, conv_id: str, *, prompt_pending: bool = False) -> Response:
        """Forward Ctrl+C into Claude's bridge pane unless it is provably idle.

        :param conv_id: The session (conversation) id.
        :param prompt_pending: A live question waiter proves the pane is parked
            on a prompt, not the idle composer, so the idle guard is skipped.
            Re-checked after the bridge-id lookup, since the question may be
            answered meanwhile.
        """
        from omnigent.harnesses.claude_native.bridge import (
            bridge_dir_for_bridge_id,
            has_pending_user_prompt,
            inject_interrupt,
        )

        # A question waiter proves the pane is parked on a prompt, not the idle composer.
        if not prompt_pending and not self._session_has_active_work(conv_id):
            # A delayed Web Stop can arrive after the terminal's authoritative
            # idle edge. Ctrl+C is not a harmless no-op at Claude's composer:
            # two presses exit the interactive CLI. Treat the stale control as
            # already settled instead of injecting into an idle pane.
            self._logger.debug("claude-native interrupt: no active work for %s", conv_id)
            return JSONResponse(
                status_code=200,
                content={"interrupted": False, "reason": "idle"},
            )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=self._server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        if not self._session_has_active_work(conv_id):
            # The bridge-id lookup crosses an async boundary: the question may have been
            # answered meanwhile, so re-check it by the predicate the waiter polls.
            still_pending = prompt_pending and await asyncio.to_thread(
                has_pending_user_prompt, bridge_dir
            )
            if not still_pending:
                self._logger.debug(
                    "claude-native interrupt: work settled during bridge lookup for %s", conv_id
                )
                return JSONResponse(
                    status_code=200,
                    content={"interrupted": False, "reason": "idle"},
                )
        try:
            await asyncio.to_thread(inject_interrupt, bridge_dir, timeout_s=1.0)
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context="claude-native interrupt"
                    ),
                },
            )
        self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    def _is_pane_less_subagent_mirror(
        self, conv_id: str, *, bridge_id: str
    ) -> tuple[bool, str, str | None]:
        """Return whether *conv_id* is a pane-less sub-agent mirror with no tmux session."""
        terminal_registry = self._resource_registry.terminal_registry
        if terminal_registry is not None and terminal_registry.list_for_conversation(conv_id):
            return False, "running", None
        from omnigent.runner import subagent_work as _subagent_work

        entry = _subagent_work.get_subagent_work(conv_id)
        if entry is not None and is_native_subagent_wrapper_label(entry.wrapper_label):
            return True, entry.status, entry.wrapper_label
        if bridge_id == conv_id:
            return True, "running", "claude-code-native-ui-subagent"
        return False, "running", None

    async def _claude_stop(self, conv_id: str) -> Response:
        from omnigent.harnesses.claude_native.bridge import (
            TmuxSessionNotAdvertised,
            bridge_dir_for_bridge_id,
            kill_session,
        )

        bridge_id = await _claude_native_bridge_id_for_session(
            server_client=self._server_client,
            session_id=conv_id,
        )
        bridge_dir = bridge_dir_for_bridge_id(bridge_id)
        try:
            await asyncio.to_thread(kill_session, bridge_dir, timeout_s=1.0)
        except TmuxSessionNotAdvertised:
            self._logger.debug("claude-native stop: no live tmux for %s", conv_id)
            is_mirror, current_status, wrapper_label = self._is_pane_less_subagent_mirror(
                conv_id, bridge_id=bridge_id
            )
            if is_mirror:
                return JSONResponse(
                    status_code=200,
                    content=subagent_mirror_not_stopped_payload(
                        conv_id, status=current_status, wrapper_label=wrapper_label
                    ),
                )
        except RuntimeError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "claude_native_stop_failed",
                    "detail": self._client_safe_error_detail(exc, context="claude-native stop"),
                },
            )
        await self._teardown_session_terminals(conv_id)
        self._publish_event(conv_id, {"type": "session.status", "status": "idle"})
        # The kill is confirmed, so this ``cancelled`` is truthful and settles
        # any interrupt still waiting on its outcome.
        self.clear_pending_interrupt(conv_id)
        delivery_ack = self._mark_subagent_terminal_and_wake(
            conv_id,
            status="cancelled",
            output=None,
            confirmed_cancellation=True,
        )
        if not delivery_ack.delivered and (
            delivery_ack.entry is not None or conv_id in self._session_sub_agent_names
        ):
            self._logger.warning(
                "Claude-native stop succeeded but sub-agent delivery was "
                "not confirmed; session=%s reason=%s",
                conv_id,
                delivery_ack.reason,
            )
        return Response(status_code=204)

    async def _codex_interrupt(self, conv_id: str) -> Response | None:
        """
        Interrupt the session's Codex turn, or hand a turn waiting for Codex to the caller.

        :param conv_id: Session whose turn to interrupt.
        :returns: The interrupt's response, or ``None`` when Codex runs no turn
            (after stopping any MCP startup), so the caller cancels an in-process
            turn still waiting to submit its message, or settles a Stop with no turn.
        """
        from omnigent.harnesses.codex_native.app_server import (
            CodexAppServerResponseError,
            client_for_transport,
            is_no_active_turn_error,
            is_stale_active_turn_error,
        )
        from omnigent.harnesses.codex_native.bridge import (
            cancel_pending_mcp_startup,
            clear_active_child_turn,
            clear_active_turn_id_if_matches,
            read_active_child_turns,
            read_mcp_startup,
        )

        self._codex_startup_stops.discard(conv_id)
        state, bridge_dir = await self._codex_bridge_state_for_session(conv_id, action="interrupt")
        if state is None:
            # A message held for Codex to start lives in the runner's turn, not in Codex.
            return None
        pending_mcp = cancel_pending_mcp_startup(bridge_dir)
        if pending_mcp:
            self._codex_startup_stops.add(conv_id)
        active_child_turns = [
            (child_tid, info.get("turn_id"))
            for child_tid, info in read_active_child_turns(bridge_dir).items()
        ]
        if state.active_turn_id is None and not pending_mcp and not active_child_turns:
            # Nothing to stop in Codex; a message not yet submitted is the runner's to cancel.
            self._logger.info(
                "Codex-native interrupt defers to runner cancellation for %s: "
                "no active turn or MCP startup.",
                conv_id,
            )
            return None
        if pending_mcp:
            self._logger.info(
                "Codex-native interrupt for %s cancels MCP startup: %s",
                conv_id,
                ", ".join(pending_mcp),
            )
            try:
                await self._server_client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_mcp_startup",
                        "data": {"servers": read_mcp_startup(bridge_dir)},
                    },
                    timeout=10.0,
                )
            except Exception:
                self._logger.warning(
                    "Failed to publish cancelled MCP startup for %s", conv_id, exc_info=True
                )

        codex_client = client_for_transport(
            state.socket_path,
            client_name="omnigent-codex-native-runner",
        )
        try:
            async with asyncio.timeout(_CODEX_INTERRUPT_TIMEOUT_S):
                await codex_client.connect()
                if pending_mcp:
                    try:
                        await codex_client.request(
                            "turn/interrupt",
                            {"threadId": state.thread_id, "turnId": ""},
                        )
                    except Exception:
                        self._logger.warning(
                            "Codex-native MCP startup interrupt failed for session=%s thread=%s",
                            conv_id,
                            state.thread_id,
                            exc_info=True,
                        )
                if state.active_turn_id is not None:
                    try:
                        await codex_client.request(
                            "turn/interrupt",
                            {
                                "threadId": state.thread_id,
                                "turnId": state.active_turn_id,
                            },
                        )
                    except CodexAppServerResponseError as exc:
                        if not is_stale_active_turn_error(exc):
                            raise

                        if is_no_active_turn_error(exc):
                            # The turn ended and no idle edge is coming. Clear it only
                            # if still recorded and publish idle under the bridge lock,
                            # so a turn starting mid-interrupt is not masked by this idle.
                            def _publish_idle() -> None:
                                # Runs under the bridge state lock: stay quick, do not
                                # touch bridge state, and never raise (the clear is done).
                                try:
                                    self._publish_event(
                                        conv_id, {"type": "session.status", "status": "idle"}
                                    )
                                    self._resource_registry.note_external_session_status(
                                        conv_id, "idle"
                                    )
                                except Exception:
                                    self._logger.warning(
                                        "Codex-native idle publish failed for session=%s",
                                        conv_id,
                                        exc_info=True,
                                    )

                            cleared = clear_active_turn_id_if_matches(
                                bridge_dir, state.active_turn_id, on_cleared=_publish_idle
                            )
                            self._logger.info(
                                "Codex-native interrupt reconciled an already-ended turn "
                                "for session=%s thread=%s turn=%s cleared=%s: %s",
                                conv_id,
                                state.thread_id,
                                state.active_turn_id,
                                cleared,
                                exc.message,
                            )
                        else:
                            # A newer turn replaced the one we targeted and is still
                            # live, so leave its recorded id in place and publish no
                            # idle; the forwarder owns the newer turn's lifecycle.
                            self._logger.info(
                                "Codex-native interrupt targeted a superseded turn for "
                                "session=%s thread=%s turn=%s; a newer turn is live: %s",
                                conv_id,
                                state.thread_id,
                                state.active_turn_id,
                                exc.message,
                            )
                        # The targeted turn ended or was superseded, so skip the
                        # deferred parent-wake cancel. A dropped sub-agent completion
                        # can still leave its parent waiting; reconciled separately.
                        if not active_child_turns:
                            return Response(status_code=204)
                for child_tid, child_turn_id in active_child_turns:
                    if not child_turn_id:
                        response = await codex_client.request(
                            "thread/read", {"threadId": child_tid, "includeTurns": True}
                        )
                        result = response.get("result")
                        thread = result.get("thread") if isinstance(result, dict) else None
                        turns = thread.get("turns") if isinstance(thread, dict) else None
                        latest = turns[-1] if isinstance(turns, list) and turns else None
                        child_turn_id = latest.get("id") if isinstance(latest, dict) else None
                        if (
                            not isinstance(latest, dict)
                            or not isinstance(child_turn_id, str)
                            or not child_turn_id
                        ):
                            raise RuntimeError("Codex helper turn could not be confirmed")
                        if latest.get("status") in {"completed", "failed", "interrupted"}:
                            clear_active_child_turn(bridge_dir, child_tid, child_turn_id)
                            continue
                    try:
                        await codex_client.request(
                            "turn/interrupt",
                            {"threadId": child_tid, "turnId": child_turn_id},
                        )
                    except CodexAppServerResponseError as exc:
                        if is_no_active_turn_error(exc):
                            clear_active_child_turn(bridge_dir, child_tid, child_turn_id)
                        else:
                            # A superseded id proves a newer helper turn is still live.
                            raise
        except Exception as exc:
            if state.active_turn_id is None and not active_child_turns:
                # The MCP cancel already took effect locally; a held message is still the
                # runner's to cancel even when the app-server cannot be reached yet.
                self._logger.warning(
                    "Codex-native MCP startup interrupt failed for session=%s",
                    conv_id,
                    exc_info=True,
                )
                return None
            self._logger.warning(
                "Codex-native turn/interrupt failed for session=%s thread=%s turn=%s",
                conv_id,
                state.thread_id,
                state.active_turn_id,
                exc_info=True,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "codex_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context="codex-native interrupt"
                    ),
                },
            )
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    codex_client.close(), timeout=_CODEX_INTERRUPT_CLOSE_TIMEOUT_S
                )
        if state.active_turn_id is None:
            # Only MCP startup was stopped; a message not yet submitted is the runner's to cancel.
            return None
        self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def _antigravity_interrupt(
        self, conv_id: str, *, reject_placeholder_if_active: bool = False
    ) -> Response | None:
        """Stop the vendor tree before reporting a confirmed interrupt."""
        from omnigent.harnesses.antigravity_native.bridge import (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            bridge_dir_for_bridge_id,
            is_placeholder_conversation_id,
            read_bridge_state,
        )
        from omnigent.harnesses.antigravity_native.rpc import (
            force_stop_cascade_tree,
            resolve_language_server_port,
        )
        from omnigent.runner.native.orchestration import _session_labels_for_runner_spawn

        try:
            labels = await _session_labels_for_runner_spawn(
                server_client=self._server_client,
                session_id=conv_id,
                required=True,
            )
            bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY) or conv_id
            bridge_dir = bridge_dir_for_bridge_id(bridge_id)
            state = await asyncio.to_thread(read_bridge_state, bridge_dir)
            if state is None or is_placeholder_conversation_id(state.conversation_id):
                if reject_placeholder_if_active or self._session_has_active_work(conv_id):
                    if reject_placeholder_if_active:
                        return JSONResponse(
                            status_code=409,
                            content={
                                "error": "ag_conversation_pending",
                                "detail": (
                                    "Antigravity conversation id is still a placeholder "
                                    "while a turn is active."
                                ),
                            },
                        )
                return None
            if state.session_id != conv_id:
                raise ValueError("Antigravity conversation ownership changed")
            port = await asyncio.to_thread(resolve_language_server_port, state.conversation_id)
            if port is None:
                raise ValueError("Antigravity stop endpoint is unavailable")
            stopped = await asyncio.to_thread(force_stop_cascade_tree, port, state.conversation_id)
            if stopped is None:
                raise ValueError("Antigravity did not confirm stopping the conversation tree")
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "antigravity_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(exc, context="Antigravity stop"),
                },
            )
        self._defer_parent_wake_after_native_interrupt(conv_id)
        return Response(status_code=204)

    async def _opencode_interrupt(self, conv_id: str) -> Response | None:
        from omnigent.harnesses.opencode_native.app_server import client_for_state
        from omnigent.harnesses.opencode_native.bridge import (
            bridge_dir_for_bridge_id,
            read_bridge_state,
        )
        from omnigent.harnesses.opencode_native.client import OpenCodeClientError

        state = read_bridge_state(bridge_dir_for_bridge_id(conv_id))
        if state is None:
            # Bridge state absent (serve still starting, or a half-written file):
            # fall through so the in-process cancel covers the startup turn.
            self._logger.info(
                "OpenCode-native interrupt: no bridge state for %s; falling through.", conv_id
            )
            return None
        client = client_for_state(
            base_url=state.server_base_url,
            auth_secret=state.auth_secret,
            directory=state.workspace,
        )
        try:
            # Record before closing the client: the forwarder publishes the idle edge
            # from session.execution.interrupted, usually within milliseconds.
            await client.interrupt(state.opencode_session_id)
            self._defer_parent_wake_after_native_interrupt(conv_id)
        except (OpenCodeClientError, httpx.HTTPError) as exc:
            self._logger.warning(
                "OpenCode-native interrupt failed for session=%s opencode_session=%s",
                conv_id,
                state.opencode_session_id,
                exc_info=True,
            )
            return JSONResponse(
                status_code=503,
                content={
                    "error": "opencode_native_interrupt_failed",
                    "detail": self._client_safe_error_detail(
                        exc, context="opencode-native interrupt"
                    ),
                },
            )
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()
        return Response(status_code=204)
