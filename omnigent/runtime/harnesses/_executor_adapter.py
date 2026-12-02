"""
Shared :class:`HarnessApp` adapter that drives any inner :class:`Executor`.

The four per-harness wraps (claude-sdk, codex, pi, openai-agents-sdk) all use this adapter —
they differ only in the executor they construct. The adapter handles lazy executor construction,
per-turn message/event translation, tool/elicitation/policy bridging, cancellation propagation,
injection forwarding, and shutdown cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
import traceback
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, Literal

from fastapi import Response
from fastapi.responses import JSONResponse

from omnigent.debug_logging import phase_scope
from omnigent.errors import ElicitationDeclinedError, ErrorPhase
from omnigent.harnesses.codex_native.shell_input import native_shell_authorization
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ExecutorResidentInventory,
    ExecutorThreadInventorySnapshot,
    ExecutorWait,
    InjectionDeliveryAmbiguous,
    LiveMcpHarnessNotRunning,
    LiveMcpServerStatus,
    Message,
    ReasoningChunk,
    SessionAutoTitle,
    SessionModeChanged,
    SessionModelChanged,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnCancelled,
    TurnComplete,
    executor_callback_scope,
    executor_turn_context,
)
from omnigent.inner.tracing import TracingContext, is_tracing_enabled
from omnigent.native.auto_retry import (
    AutoRetryGuard,
    NativeRetryRejected,
    auto_retry_scope,
    get_snapshot,
)
from omnigent.native.input_diagnostics import (
    INPUT_FIELDS,
    input_attributes,
    input_delivery_scope,
    log_input_event,
)
from omnigent.policies.builtins._shell import SHELL_TOOLS
from omnigent.policies.types import FAIL_CLOSED_PHASES  # noqa: F401
from omnigent.runtime.harnesses._scaffold import HarnessApp, PolicyVerdictPayload, TurnContext
from omnigent.runtime.prompt import dedupe_tool_output_images
from omnigent.runtime.tool_output import cap_tool_output
from omnigent.sdk_peer_delivery import PeerOutcome, SDKPeerInput, SDKPeerOutcome
from omnigent.server.ask_user_question import structured_ask_user_question
from omnigent.server.schemas import (
    CreateResponseRequest,
    ElicitationRequestParams,
    ElicitationResolvedEvent,
    ElicitationResult,
    InjectionConsumedEvent,
    InjectionUnconfirmedEvent,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
    ReasoningStartedEvent,
    ReasoningSummaryTextDeltaEvent,
    ReasoningTextDeltaEvent,
    SDKPeerReceiptEvent,
    SessionAcpSessionIdEvent,
    SessionAutoTitleEvent,
    SessionModelEvent,
    SessionPermissionModeEvent,
    StartupProofEvent,
)
from omnigent.startup_evidence import (
    StartupPermissionUnavailable,
    opening_settled,
    startup_evidence_scope,
)
from omnigent.startup_protocol import ContextEvidenceV2, unknown_context_evidence_v2

_logger = logging.getLogger(__name__)

# Observed tool calls use "in_progress" (distinct from "action_required" for server-dispatched).
_OBSERVED_TOOL_CALL_STATUS = "in_progress"
_COMPLETED_TOOL_CALL_STATUS = "completed"


# Prefix for Claude SDK MCP-registered tool names (e.g. ``mcp__omnigent__sys_terminal_launch``).
# Inline observed events are emitted at ToolCallRequest; the ``tool_use_id`` is queued so the
# post-stream dispatch reuses the same ``call_id``, letting BlockStream dedupe the two renders.
_MCP_TOOL_NAME_PREFIX = "mcp__"


# Interrupt and reap use SEPARATE budgets: the short slice keeps a wedged interrupt from
# starving the reap (subprocess-backed executors terminate only in close/close_session).
# _INTERRUPT_SLICE_S must exceed _PiRpcSession.close()'s inner 2.0s process.wait() so the
# slice never fires first and inject a CancelledError that bypasses the SIGKILL fallback.
_INTERRUPT_SLICE_S = 3.0

# How long a harness that keeps its native session may take to end an interrupted turn.
# Stays under the runner's 3s interrupt POST so the clean stop lands before it cancels the turn.
_INTERRUPT_SETTLE_TIMEOUT_S = 2.0

# Interrupting an executor abandoned by an abnormal exit usually fails because the
# harness is already gone -- that absence is what abandoned it. Its socket refuses or
# resets the connection, or the slice expires with nothing left to answer. The reap
# below still tears the subprocess down and reports its own failures, so these are
# teardown facts rather than faults. Any other error keeps ERROR.
_HARNESS_ALREADY_GONE_ERRORS = (TimeoutError, ConnectionError)

# Consecutive orphaned tool callbacks (no active turn context) before forcing a Tier-1 SDK reset.
# Reset to zero at each ``run_turn`` start so a single late straggler never trips it.
_ORPHAN_RESYNC_THRESHOLD = 3


def _strip_mcp_tool_prefix(name: str) -> str:
    """Strip the ``mcp__{server}__`` prefix from a Claude SDK tool name.

    Kept local (not imported from workflow) to avoid a cross-module dependency.
    Only ``mcp__<server>__<tool>`` shapes are stripped; bare names pass through.
    """
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return parts[2]
    return name


# Tool names that load a skill (after MCP-prefix stripping): Claude Code's native
# "Skill" and Omnigent's builtin "load_skill". Coverage gaps: designs/OBSERVABILITY.md §13.
_SKILL_TOOL_NAMES = frozenset({"Skill", "load_skill"})

# Arg keys that carry the skill name, per tool. Native ``Skill`` uses ``skill``
# (``command`` in older Claude Code); ``load_skill`` uses ``name``.
_SKILL_NAME_ARG_KEYS: dict[str, tuple[str, ...]] = {
    "Skill": ("skill", "command"),
    "load_skill": ("name",),
}

# A skill name, optionally plugin-qualified (``plugin:skill``). Values that don't
# match are treated as content and never exported.
_SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][\w.-]{0,63}(?::[A-Za-z0-9][\w.-]{0,63})?", re.ASCII)


def _extract_skill_name(tool_name: str, args: dict[str, Any]) -> str | None:
    """Validated skill name from a skill tool call's name field, else ``None``."""
    if not isinstance(args, dict):
        return None
    for key in _SKILL_NAME_ARG_KEYS.get(tool_name, ()):
        value = args.get(key)
        if isinstance(value, str) and _SKILL_NAME_RE.fullmatch(value.strip()):
            return value.strip()
    return None


# Prefix for local host-tool-bridge calls (``sys_os_*``). An orphaned host-tool callback
# is the deterministic respawn-desync signature, so it triggers a Tier-1 reset on the first
# occurrence rather than waiting for the consecutive-orphan threshold.
_HOST_TOOL_PREFIX = "sys_os_"


def _is_host_tool(tool_name: str) -> bool:
    """Return ``True`` for ``sys_os_*`` host-tool-bridge calls (bare or MCP-prefixed)."""
    return _strip_mcp_tool_prefix(tool_name).startswith(_HOST_TOOL_PREFIX)


def _keep_turn_usage(event: ExecutorEvent, ctx: TurnContext) -> None:
    """
    Keep the usage that an interrupted turn's event reports, for its terminal event.

    An interrupted executor can still end its turn with the usage of the model
    calls it made, such as the Claude CLI's final result. The server counts the
    usage on ``response.cancelled`` too, so the session's cost includes them.

    :param event: An event of the interrupted turn.
    :param ctx: The turn's context, whose ``provider_usage`` the terminal event reads.
    """
    if isinstance(event, (TurnComplete, TurnCancelled, ExecutorError)) and event.usage is not None:
        ctx.provider_usage = event.usage


class InnerExecutorError(RuntimeError):
    """
    An executor-reported failure with a code or explicit delivery evidence.

    Raised by :class:`ExecutorAdapter` when an :class:`ExecutorError` event
    carries a ``code`` or ``undelivered`` flag. Uncoded failures retain their
    RuntimeError classification while carrying delivery evidence to the relay.

    :param message: Human-readable failure text shown to the user.
    :param code: Semantic failure code, or ``None`` for the generic classifier.
    :param title: Short headline for the error card, or ``None``.
    :param remediation: Concrete next step for the user, or ``None``.
    :param undelivered: ``True`` when the harness never received the message.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None,
        title: str | None = None,
        remediation: str | None = None,
        undelivered: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.title = title
        self.remediation = remediation
        self.undelivered = undelivered


class ExecutorAdapter(HarnessApp):
    """
    :class:`HarnessApp` subclass that drives any inner :class:`Executor`.

    Lazily constructs the executor on the first turn, then reuses it for the conversation lifetime.
    Handles per-turn message/event translation, tool/elicitation/policy bridging, cancellation,
    injection forwarding, and tracing. Per-harness wraps differ only in the ``executor_factory``.
    """

    def __init__(
        self,
        executor_factory: Callable[[], Executor],
        session_key: str | None = None,
        harness_label: str = "Claude",
        executor_factory_on_thread: bool = False,
        *,
        startup_source: Literal["codex", "claude-sdk", "native", "acp"] | None = None,
    ) -> None:
        super().__init__()
        self._executor_factory = executor_factory
        self._startup_source = startup_source
        self._executor_factory_on_thread = executor_factory_on_thread
        self._executor_factory_lock = asyncio.Lock()
        self._shutdown_started = False
        self._session_key = session_key or uuid.uuid4().hex
        # Harness label used in elicitation messages, e.g. "Claude wants to call **Bash**".
        self._harness_label = harness_label
        # Lazily-constructed inner executor, reused across turns for the conversation lifetime.
        self._executor: Executor | None = None
        # Stable callbacks and tool-call correlation state belong to one admitted turn.
        self._turn_active = False
        # Per-turn turn context. The stable tool/elicitation/policy bridges read this at call
        # time so MCP handlers that closure-captured the bridge on turn 1 dispatch into the
        # current turn's ctx, not turn 1's dead ctx.
        self._current_ctx: TurnContext | None = None
        self._current_agent: str | None = None
        # FIFO queue of inner-SDK tool-use ids from ToolCallRequest events. Drained by
        # _stable_tool_executor so each dispatch reuses the same call_id as the inline
        # observed event, letting BlockStream dedupe the two renders into one.
        self._pending_mcp_call_ids: deque[str] = deque()
        # Per-session tracing context; created lazily on first turn and reused across turns.
        self._tracing_ctx: TracingContext | None = None
        # Detached bounded background tasks (abnormal-exit _safe_interrupt). Strongly referenced
        # until completion; drained before recovery and on shutdown.
        self._bg_tasks: set[asyncio.Task[bool]] = set()
        self._abandoned_executor_cleanup: asyncio.Task[bool] | None = None
        # Cleanup cannot prove complete coverage of owners left outside the current executor.
        self._resident_inventory_detached = False
        # Set when the latest run_turn has unwound, so an interrupt can confirm the stop.
        self._turn_finished = asyncio.Event()
        self._turn_finished.set()
        # Consecutive orphaned-callback counter and reset guard for the Tier-1 SDK watchdog.
        self._orphan_callback_count = 0
        self._resyncing = False
        # Call ids round-tripped via _stable_tool_executor → dispatch_tool this turn.
        # dispatch_tool emits the function_call_output, so ToolCallComplete for these ids
        # must be suppressed in _translate_event to avoid duplicates.
        self._dispatched_call_ids: set[str] = set()
        # Last ACP vendor session ID emitted to the runner/server for warm resume.
        self._reported_acp_session_id: str | None = None
        # Observed (harness-run) tool calls → (name, arguments) from the inline
        # ToolCallRequest, so the matching ToolCallComplete can re-emit a *completed*
        # function_call. The initial observed emission is status "in_progress", which
        # the turn-persist filter drops (only completed function_calls are durable), so
        # without the re-emission an observed tool card renders live but vanishes on
        # reload. Dispatched calls never reach this — their ToolCallComplete
        # short-circuits — so it is observed-only.
        self._observed_tool_calls: dict[str, tuple[str, str]] = {}
        self._pr_tool_calls: dict[str, tuple[str, dict[str, Any]]] = {}

    async def run_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
        """Drive the inner executor for one turn, translating its events to Omnigent SSE.

        Lazily constructs the executor on the first call; subsequent calls reuse the cached
        instance. Installs stable tool/elicitation/policy bridges once on first use.
        """
        if self._turn_active:
            raise StartupPermissionUnavailable(f"{self._harness_label} query already active")
        self._turn_active = True
        try:
            await self._run_admitted_turn(request, ctx)
        finally:
            self._turn_active = False

    async def _run_admitted_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
        startup_attempt = request.startup_attempt
        startup_required = request.startup_required or startup_attempt is not None
        if startup_required:
            if self._startup_source is None or (
                self._startup_source in ("native", "acp")
                and (
                    (startup_attempt is not None and startup_attempt.mode != "startup_only")
                    or (startup_attempt is None and self._executor is None)
                )
            ):
                raise RuntimeError("startup_proof_unavailable")
            if self._executor is None:
                if startup_attempt is None or not await ctx.claim_startup(
                    startup_attempt, "executor_construct"
                ):
                    raise RuntimeError("Startup permission unavailable")
        executor = await self._ensure_executor_for_turn()
        native_retry_guard = None
        if request.retry_guard is not None and self._startup_source == "native":
            retry = request.retry_guard
            bridge_dir = getattr(executor, "_bridge_dir", None)
            if bridge_dir is None or request.input_admission_deadline is None:
                raise NativeRetryRejected("native_admission_unsupported")
            snapshot = await asyncio.to_thread(
                get_snapshot, bridge_dir, ctx.session_id or self._session_key
            )
            if not snapshot.idle or snapshot.turn_id != retry.expected_turn_id:
                raise NativeRetryRejected("superseded_by_human_input")
            native_retry_guard = AutoRetryGuard(
                session_id=snapshot.session_id,
                chain_id=retry.chain_id,
                input_id=retry.input_id,
                expected_turn_id=retry.expected_turn_id,
                expected_input_generation=retry.expected_input_generation,
                expected_native_generation=snapshot.generation,
                admission_deadline=request.input_admission_deadline,
                attempt=retry.attempt,
                of=retry.of,
            )
        messages = _translate_input_to_messages(
            request.input,
            include_tool_history=executor.replays_tool_history(),
            preserve_content_blocks=executor.preserves_message_content_blocks(),
            preserve_empty_initiating_message=executor.preserves_empty_initiating_message(),
        )
        # Stamp session_key on every message so the inner executor keys its client consistently,
        # matching the key used by enqueue_session_message (steering delivery depends on this).
        for message in messages:
            message["session_id"] = self._session_key
        extra: dict[str, Any] = {}
        if request.reasoning is not None:
            effort = request.reasoning.get("effort")
            if effort:
                extra["reasoning_effort"] = effort
        if request.max_output_tokens is not None:
            extra["max_tokens"] = int(request.max_output_tokens)
        if request.session_mode is not None:
            extra["session_mode"] = request.session_mode
            extra["session_mode_selection"] = request.session_mode_selection
        if request.acp_session_id is not None:
            extra["acp_session_id"] = request.acp_session_id
        if request.permission_tier is not None:
            extra["permission_tier"] = request.permission_tier
        if request.host_permission_full:
            extra["host_permission_full"] = True
        if request.delivery_mode is not None:
            extra["delivery_mode"] = request.delivery_mode
        elif request.strict_native_steer:
            extra["delivery_mode"] = "steer"
            if (
                isinstance(request.expected_native_turn_id, str)
                and request.expected_native_turn_id
            ):
                extra["expected_native_turn_id"] = request.expected_native_turn_id
        from omnigent.runtime.telemetry import current_session_id as _current_session_id

        authoritative_session_id = ctx.session_id or _current_session_id()
        if authoritative_session_id:
            extra["conversation_id"] = authoritative_session_id
        # model_override is the per-request override; takes precedence over the spec default.
        config = ExecutorConfig(
            model=request.model_override,
            permission_mode=request.permission_mode,
            approval_mode=request.approval_mode,
            service_tier=request.service_tier,
            extra=extra,
        )
        if request.pending_input_claim_required:

            async def claim_native_delivery(deadline: float) -> bool:
                return await ctx.claim_input_execution(
                    request, boundary="native_delivery", delivery_deadline=deadline
                )

            config.claim_native_delivery = claim_native_delivery
        tools = _normalize_tool_schemas(request.tools or [])
        system_prompt = request.instructions or ""
        # Install stable bridges once on first use — the SDK closure-captures them from the first
        # turn; per-turn rebinding would leave later tool calls dispatching into a dead ctx.
        if getattr(executor, "_tool_executor", None) is None:
            executor._tool_executor = self._stable_tool_executor  # type: ignore[attr-defined]
        if getattr(executor, "_elicitation_handler", None) is None:
            executor._elicitation_handler = self._stable_elicitation_handler  # type: ignore[attr-defined]
        if (
            hasattr(executor, "_policy_elicitation_handler")
            and executor._policy_elicitation_handler is None  # type: ignore[attr-defined]
        ):
            executor._policy_elicitation_handler = (  # type: ignore[attr-defined]
                self._stable_policy_elicitation_handler
            )
        # ACP-shaped executors also accept a choice bridge, to offer the agent's own
        # permission scopes; the others don't define the attribute at all.
        if (
            hasattr(executor, "_elicitation_choice_handler")
            and executor._elicitation_choice_handler is None  # type: ignore[attr-defined]
        ):
            executor._elicitation_choice_handler = (  # type: ignore[attr-defined]
                self._stable_elicitation_choice_handler
            )
        if (
            hasattr(executor, "_raw_elicitation_handler")
            and executor._raw_elicitation_handler is None  # type: ignore[attr-defined]
        ):
            executor._raw_elicitation_handler = (  # type: ignore[attr-defined]
                self._stable_raw_elicitation_handler
            )
        # PiExecutor parks ``ctx.ui`` dialogs as form elicitations. Decline must
        # not abort the turn (unlike the binary permission card).
        if (
            hasattr(executor, "_form_elicitation_handler")
            and executor._form_elicitation_handler is None  # type: ignore[attr-defined]
        ):
            executor._form_elicitation_handler = (  # type: ignore[attr-defined]
                self._stable_form_elicitation_handler
            )
        # The claude-sdk executor also accepts an AskUserQuestion bridge that
        # renders the question as a clickable form and feeds selections back;
        # other executors don't define the attribute.
        if (
            hasattr(executor, "_ask_question_handler") and executor._ask_question_handler is None  # type: ignore[attr-defined]
        ):
            executor._ask_question_handler = (  # type: ignore[attr-defined]
                self._stable_ask_question_handler
            )
        if getattr(executor, "_policy_evaluator", None) is None:
            executor._policy_evaluator = self._stable_policy_evaluator  # type: ignore[attr-defined]
        self._current_ctx = ctx
        self._current_agent = request.model
        # Clear per-turn state so stale entries from an errored prior turn don't bleed through.
        self._pending_mcp_call_ids.clear()
        # Reset orphan counter: measures only post-bind orphans (no intervening clean turn).
        self._orphan_callback_count = 0
        # Set True before each genuine-completion return so the finally can schedule a
        # bounded interrupt only on abnormal exits (CancelledError, ExecutorError, etc.).
        clean_exit = False
        input_identity = input_attributes(request.model_dump(include=set(INPUT_FIELDS)))
        input_outcome_logged = False
        self._dispatched_call_ids.clear()
        self._observed_tool_calls.clear()
        self._pr_tool_calls.clear()

        tracing = is_tracing_enabled()
        from omnigent.runtime import skill_metrics
        from omnigent.runtime.telemetry import (
            current_session_id,
            reset_active_skill,
            session_scope,
            set_active_skill,
        )

        turn_session_id = ctx.session_id or current_session_id() or self._session_key
        if tracing and self._tracing_ctx is None:
            self._tracing_ctx = TracingContext(session_id=turn_session_id)
        tctx = self._tracing_ctx if tracing else None
        agent_span = None
        # Active tool span for correlating ToolCallRequest → ToolCallComplete.
        _active_tool_span = None
        _active_tool_parent = None
        # Skill telemetry, turn-scoped: one (name, start) per skill call, the most
        # recent last. The first token restores the pre-turn active skill.
        _active_skill_token: Any = None
        _skill_calls: list[tuple[str, float]] = []
        _seen_tool_call_ids: set[str] = set()
        _turn_outcome: str | None = None

        user_message = _extract_last_user_message(request.input)
        initial_peer = (
            SDKPeerInput.from_metadata(request.peer_delivery, user_message)
            if request.peer_delivery is not None
            else None
        )

        def initial_peer_receipt(outcome: PeerOutcome, proof: str) -> None:
            nonlocal initial_peer
            if initial_peer is None:
                return
            ctx.emit(
                SDKPeerReceiptEvent(
                    peer_id=initial_peer.peer_id,
                    attempt_id=initial_peer.attempt_id,
                    outcome=outcome,
                    proof_source=proof,
                )
            )
            initial_peer = None

        async def report_initial_peer(outcome: SDKPeerOutcome) -> None:
            if initial_peer is not None and (
                outcome.peer_id == initial_peer.peer_id
                and outcome.attempt_id == initial_peer.attempt_id
            ):
                initial_peer_receipt(outcome.outcome, outcome.proof_source)

        explicit_initial_receipt = False
        turn_finished = asyncio.Event()
        self._turn_finished = turn_finished
        # Watcher forwards mid-turn steering injections into the in-flight executor session.
        injection_watcher = asyncio.create_task(
            self._watch_injections(ctx, executor),
            name=f"executor-adapter-injection-watch:{ctx.response_id}",
        )
        turn_context_token = executor_turn_context.set(ctx)
        try:
            trace_cm: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            if tctx:
                try:
                    from omnigent.runtime.telemetry import trace_context_for_response

                    trace_cm = trace_context_for_response(response_id=ctx.response_id)
                except Exception:
                    _logger.debug("trace_context_for_response unavailable", exc_info=True)
            with (
                session_scope(turn_session_id),
                phase_scope(ErrorPhase.TURN),
                trace_cm,
                input_delivery_scope(input_identity, response_id=ctx.response_id),
                startup_evidence_scope(
                    startup_attempt,
                    lambda observation: ctx.emit(StartupProofEvent(observation=observation)),
                    getattr(ctx, "claim_startup", None),
                    required=startup_required,
                ),
                auto_retry_scope(
                    native_retry_guard,
                    lambda: ctx.claim_input_execution(request, boundary="native_reserve"),
                    lambda outcome, turn_id, reason, detail: ctx.claim_input_execution(
                        request,
                        boundary="native_accept" if outcome == "accepted" else "native_refuse",
                        native_turn_id=turn_id,
                        native_reason=reason,
                        native_detail=detail,
                    ),
                ),
                native_shell_authorization(request.authorized_native_shell_command),
            ):
                log_input_event(
                    _logger, "native_input_execution_started", session_id=turn_session_id
                )
                if ctx.cancelled.is_set() and executor.resumes_after_interrupt():
                    # Its interrupt arrived before this turn began, so nothing waited for it.
                    log_input_event(
                        _logger,
                        "native_input_execution_finished",
                        session_id=turn_session_id,
                        outcome="cancelled",
                    )
                    input_outcome_logged = True
                    _turn_outcome = "cancelled"
                    clean_exit = True
                    return
                if tctx is not None:
                    agent_span = tctx.start_agent_span(
                        agent_name=request.model or "unknown",
                        user_message=user_message,
                        model=request.model_override or request.model,
                    )

                if initial_peer is not None:
                    explicit_initial_receipt = await executor.prepare_peer_turn(
                        self._session_key, initial_peer, report_initial_peer
                    )
                response_text: str | None = None
                turn_events = executor.run_turn(
                    messages=messages,
                    tools=tools,
                    system_prompt=system_prompt,
                    config=config,
                )
                async for event in turn_events:
                    self._maybe_emit_acp_session_id(executor, ctx, request)
                    if isinstance(
                        event, (TextChunk, ReasoningChunk, ToolCallRequest, TurnComplete)
                    ):
                        if not explicit_initial_receipt:
                            initial_peer_receipt("accepted", "sdk_turn_response")
                    elif isinstance(event, ExecutorError) and event.undelivered:
                        initial_peer_receipt("refused", "sdk_turn_not_started")
                        if native_retry_guard is not None:
                            from omnigent.native.auto_retry import settle_execution

                            await settle_execution(
                                "refused",
                                reason=event.code or "launch_refused",
                                detail=event.message,
                            )
                    if ctx.cancelled.is_set():
                        log_input_event(
                            _logger,
                            "native_input_execution_finished",
                            session_id=turn_session_id,
                            outcome="cancelled",
                        )
                        input_outcome_logged = True
                        if tctx is not None and agent_span is not None:
                            from omnigent.runtime.telemetry import record_cancellation

                            record_cancellation(agent_span)
                            tctx.end_agent_span(agent_span, response=None)
                            agent_span = None
                        # Mark clean_exit AFTER the interrupt completes: if it raises,
                        # the finally's _safe_interrupt fallback still fires.
                        await executor.interrupt_session(self._session_key)
                        _turn_outcome = "cancelled"
                        _keep_turn_usage(event, ctx)
                        clean_exit = (
                            await self._settle_interrupted_turn(event, turn_events, ctx)
                            if executor.resumes_after_interrupt()
                            else True
                        )
                        return
                    # --- Tracing: emit spans per event ---
                    if tctx is not None:
                        if isinstance(event, ToolCallRequest):
                            _active_tool_parent = tctx._current_span
                            _bare_tool_name = _strip_mcp_tool_prefix(event.name)
                            _active_tool_span = tctx.start_tool_span(
                                _bare_tool_name,
                                event.args or {},
                            )
                            if _bare_tool_name in _SKILL_TOOL_NAMES:
                                _skill_name = _extract_skill_name(
                                    _bare_tool_name, event.args or {}
                                )
                                if _skill_name:
                                    tctx.set_skill_name(_active_tool_span, _skill_name)
                                    _token = set_active_skill(_skill_name)
                                    if _active_skill_token is None:
                                        _active_skill_token = _token
                                    _skill_calls.append((_skill_name, time.monotonic()))
                            else:
                                # Codex reports the same call at start and completion.
                                _call_id = _call_id_from_metadata(event.metadata)
                                if not _call_id or _call_id not in _seen_tool_call_ids:
                                    if _skill_calls:
                                        skill_metrics.record_skill_tool_call(
                                            _skill_calls[-1][0], _bare_tool_name
                                        )
                                    if _call_id:
                                        _seen_tool_call_ids.add(_call_id)
                        elif isinstance(event, ToolCallComplete):
                            if _active_tool_span is not None:
                                tctx.end_tool_span(
                                    _active_tool_span,
                                    result=event.result,
                                    error=event.error,
                                    duration_ms=event.duration_ms,
                                    parent_span=_active_tool_parent,
                                )
                                _active_tool_span = None
                                _active_tool_parent = None
                        elif isinstance(event, TurnComplete):
                            response_text = event.response
                            if event.usage is not None and agent_span is not None:
                                from omnigent.runtime.telemetry import record_llm_usage

                                record_llm_usage(agent_span, event.usage)
                    # --- End tracing ---
                    self._translate_event(event, ctx)
                    if isinstance(event, TurnComplete):
                        if self._startup_source == "native":
                            opening_settled()
                        log_input_event(
                            _logger,
                            "native_input_execution_finished",
                            session_id=turn_session_id,
                            outcome="executor_returned",
                        )
                        input_outcome_logged = True
                        if tctx is not None and agent_span is not None:
                            tctx.end_agent_span(agent_span, response=response_text)
                            agent_span = None
                        _turn_outcome = "success"
                        clean_exit = True
                        return
                    if isinstance(event, TurnCancelled):
                        _keep_turn_usage(event, ctx)
                        log_input_event(
                            _logger,
                            "native_input_execution_finished",
                            session_id=turn_session_id,
                            outcome="cancelled",
                        )
                        input_outcome_logged = True
                        ctx.cancelled.set()
                        if tctx is not None and agent_span is not None:
                            from omnigent.runtime.telemetry import record_cancellation

                            record_cancellation(agent_span)
                            tctx.end_agent_span(agent_span, response=None, error="cancelled")
                        # Inner executor wound down cleanly.
                        _turn_outcome = "cancelled"
                        clean_exit = True
                        return
                    if isinstance(event, ExecutorError):
                        _turn_outcome = "error"
                        log_input_event(
                            _logger,
                            "native_input_execution_finished",
                            session_id=turn_session_id,
                            outcome="reported_undelivered" if event.undelivered else "error",
                            error_code=event.code,
                        )
                        input_outcome_logged = True
                        clean_exit = event.preserve_session
                        if tctx is not None and agent_span is not None:
                            tctx.end_agent_span(
                                agent_span,
                                response=None,
                                error=event.message,
                            )
                            agent_span = None
                        # Keep any usage the executor observed before the
                        # failure: the scaffold's terminal-event builder reads
                        # ctx.provider_usage, so the response.failed event still
                        # carries context_tokens and the occupancy meter doesn't
                        # freeze at the previous turn's value.
                        if event.usage is not None:
                            ctx.provider_usage = event.usage
                        # Guard: empty message surfaces as "inner executor error: " with no detail.
                        detail = event.message or "no detail reported (see runner/harness logs)"
                        if event.code or event.undelivered:
                            # Delivery evidence must survive even when the executor
                            # leaves classification to the generic error path.
                            raise InnerExecutorError(
                                detail if event.code else f"inner executor error: {detail}",
                                code=event.code,
                                title=event.title,
                                remediation=event.remediation,
                                undelivered=event.undelivered,
                            )
                        raise RuntimeError(f"inner executor error: {detail}")
                self._maybe_emit_acp_session_id(executor, ctx, request)
                # A kept native session can end its interrupted turn without another event.
                interrupted_turn_ended = (
                    ctx.cancelled.is_set() and executor.resumes_after_interrupt()
                )
                log_input_event(
                    _logger,
                    "native_input_execution_finished",
                    session_id=turn_session_id,
                    outcome="cancelled" if interrupted_turn_ended else "executor_stream_ended",
                )
                input_outcome_logged = True
                if interrupted_turn_ended:
                    _turn_outcome = "cancelled"
                    clean_exit = True
        except ElicitationDeclinedError:
            if input_identity and not input_outcome_logged:
                log_input_event(
                    _logger,
                    "native_input_execution_finished",
                    session_id=turn_session_id,
                    attributes=input_identity,
                    response_id=ctx.response_id,
                    outcome="cancelled",
                    cancellation_reason="elicitation_declined",
                )
                input_outcome_logged = True
            # Fallback for non-SDK executors; SDK-based paths use ctx.cancelled.set() instead.
            _logger.info(
                "elicitation explicitly declined for response %s — aborting turn",
                ctx.response_id,
            )
            _turn_outcome = "cancelled"
            if tctx is not None and agent_span is not None:
                from omnigent.runtime.telemetry import record_cancellation

                record_cancellation(agent_span)
                tctx.end_agent_span(agent_span, response=None)
            ctx.cancelled.set()
            if self._executor is not None:
                await self._executor.interrupt_session(self._session_key)
        except BaseException as exc:
            if isinstance(exc, StartupPermissionUnavailable):
                clean_exit = True
            _turn_outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
            if input_identity and not input_outcome_logged:
                log_input_event(
                    _logger,
                    "native_input_execution_finished",
                    session_id=turn_session_id,
                    attributes=input_identity,
                    response_id=ctx.response_id,
                    outcome="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                    exception_type=type(exc).__name__,
                )
                input_outcome_logged = True
            # Close the span so it doesn't leak on the OTel provider.
            if tctx is not None and agent_span is not None:
                tctx.end_agent_span(agent_span, response=None, error="unhandled exception")
                agent_span = None
            raise
        finally:
            try:
                executor_turn_context.reset(turn_context_token)
                initial_peer_receipt("unknown", "sdk_turn_ended_without_receipt")
                # Cancel the injection watcher so its queue wait ends.
                injection_watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await injection_watcher
                await executor.finish_peer_messages(self._session_key)
                # Record each skill call (count + call-to-turn-end duration), then clear
                # the active skill so it can't leak into the next turn.
                _turn_end = time.monotonic()
                for _skill, _start in _skill_calls:
                    skill_metrics.record_skill_invocation(_skill, _turn_outcome or "unknown")
                    skill_metrics.record_skill_execution_duration(
                        _skill, (_turn_end - _start) * 1000.0
                    )
                if _active_skill_token is not None:
                    with contextlib.suppress(Exception):
                        reset_active_skill(_active_skill_token)
                if tctx is not None:
                    try:
                        from opentelemetry import trace as otel_trace

                        provider = otel_trace.get_tracer_provider()
                        if hasattr(provider, "force_flush"):
                            provider.force_flush(timeout_millis=5000)
                    except Exception:
                        pass
                # Compare-and-clear: only null the slot when it still points at THIS turn's ctx
                # so a late-unwinding finally doesn't clobber a newer turn's binding.
                if self._current_ctx is ctx:
                    self._current_ctx = None
                    self._current_agent = None
            finally:
                if not clean_exit:
                    self._abandon_executor(executor)
                turn_finished.set()

    def _abandon_executor(
        self, executor: Executor, pending_interrupt: asyncio.Task[bool] | None = None
    ) -> None:
        """Detach *executor* and reap it in the background so no later turn can reuse it.

        No-op once *executor* is detached: whoever detached it owns its teardown, and a
        late-ending turn must not reap the executor that replaced it. The reap finishes
        *pending_interrupt* instead of starting another interrupt.
        """
        if self._executor is not executor:
            return
        self._resident_inventory_detached = True
        self._executor = None
        cleanup = asyncio.create_task(
            self._safe_interrupt(executor, self._session_key, pending_interrupt)
        )
        self._abandoned_executor_cleanup = cleanup
        self._bg_tasks.add(cleanup)
        cleanup.add_done_callback(self._bg_tasks.discard)

    async def _settle_interrupted_turn(
        self, event: ExecutorEvent, turn_events: AsyncIterator[ExecutorEvent], ctx: TurnContext
    ) -> bool:
        """Discard an interrupted turn's events, from *event* on, until its harness ends it.

        Keeps the usage that the turn reports as it ends, as its model calls were spent.
        Returns ``False`` when the turn does not end in time or reports a session-ending
        error, so the caller drops the executor instead of resuming its native session.
        """
        try:
            async with asyncio.timeout(_INTERRUPT_SETTLE_TIMEOUT_S):
                while True:
                    _keep_turn_usage(event, ctx)
                    if isinstance(event, ExecutorError) and not event.preserve_session:
                        _logger.warning(
                            "interrupted turn of inner session %s ended with an error: %s",
                            self._session_key,
                            event.message,
                        )
                        return False
                    event = await anext(turn_events)
        except StopAsyncIteration:
            return True
        except Exception:
            _logger.warning(
                "interrupted turn of inner session %s did not end cleanly",
                self._session_key,
                exc_info=True,
            )
            return False

    async def _handle_interrupt_event(self) -> Response:
        """Cancel the turn and stop the inner executor's in-flight generation.

        Extends the base handler to also call ``interrupt_session`` — ensuring the in-flight
        generation stops even when the run loop is blocked awaiting the first token. When the
        executor keeps its native session, waits for the turn to end so the next turn cannot
        reach a session that is still running; an unconfirmed stop drops the executor at once
        and reaps it in the background, so the response stays within the runner's deadline.
        """
        response = await super()._handle_interrupt_event()
        executor = self._executor
        if executor is None:
            return response
        if not executor.resumes_after_interrupt():
            await executor.interrupt_session(self._session_key)
            return response
        turn_finished = self._turn_finished
        # The deadline bounds only this response: cancelling the executor's fallback cleanup
        # could skip its process kill, so a late interrupt keeps running for the reap.
        interrupt = asyncio.create_task(executor.interrupt_session(self._session_key))
        self._bg_tasks.add(interrupt)
        interrupt.add_done_callback(self._bg_tasks.discard)
        try:
            async with asyncio.timeout(_INTERRUPT_SETTLE_TIMEOUT_S):
                await asyncio.shield(interrupt)
                await turn_finished.wait()
        except Exception:
            if interrupt.done() and turn_finished.is_set():
                return response
            _logger.warning(
                "inner session %s did not confirm the interrupt; dropping it",
                self._session_key,
                exc_info=True,
            )
            self._abandon_executor(executor, interrupt)
        return response

    async def _handle_codex_approval_mode_event(self, mode: str) -> Response:
        from omnigent.inner.codex_executor import CodexExecutor
        from omnigent.sdk_permission_modes import CODEX_SDK_APPROVAL_MODES

        if mode not in CODEX_SDK_APPROVAL_MODES:
            return JSONResponse(status_code=400, content={"error": "invalid_approval_mode"})
        executor = self._executor
        if executor is None:
            return JSONResponse(content={"approval_mode": mode, "helpers_stopped": True})
        if not isinstance(executor, CodexExecutor):
            return await super()._handle_codex_approval_mode_event(mode)
        ended = await executor.change_approval_mode(self._session_key, mode)
        return JSONResponse(content={"approval_mode": mode, "helpers_stopped": ended})

    def _resident_inventory_executor(self) -> Executor | None:
        """Detached cleanup leaves coverage unknown even after replacement."""
        if (
            self._executor is None
            or self._resident_inventory_detached
            or self._abandoned_executor_cleanup is not None
            or self._bg_tasks
        ):
            return None
        return self._executor

    def resident_inventory(self) -> ExecutorResidentInventory | None:
        """Read only the current owner; detached cleanup leaves coverage unknown."""
        executor = self._resident_inventory_executor()
        return executor.resident_inventory() if executor is not None else None

    async def prepare_context_inventory_v2(
        self, session_id: str, read_id: str, *, timeout_s: float = 5.0
    ) -> Callable[[], ContextEvidenceV2]:
        executor = self._resident_inventory_executor()

        def current() -> bool:
            return (
                executor is not None
                and self._resident_inventory_executor() is executor
                and not self._shutting_down.is_set()
            )

        def unknown() -> ContextEvidenceV2:
            return unknown_context_evidence_v2(session_id, read_id, "executor_unbound")

        if executor is None or not 0 < timeout_s <= 5.0 or not current():
            return unknown
        reconcile = await executor.prepare_context_inventory_v2(
            session_id, read_id, timeout_s=timeout_s
        )
        return lambda: reconcile() if current() else unknown()

    async def prepare_resident_thread_inventory(
        self, *, timeout_s: float = 5.0
    ) -> Callable[[], ExecutorThreadInventorySnapshot]:
        """Read an existing executor and recheck its ownership after other sources await."""
        executor = self._resident_inventory_executor()

        def current() -> bool:
            return (
                executor is not None
                and self._resident_inventory_executor() is executor
                and not self._shutting_down.is_set()
            )

        if executor is None or not 0 < timeout_s <= 5.0 or not current():
            return lambda: ExecutorThreadInventorySnapshot(None, None)
        reconcile = await executor.prepare_resident_thread_inventory(timeout_s=timeout_s)
        return lambda: reconcile() if current() else ExecutorThreadInventorySnapshot(None, None)

    async def _keep_warm(self, *, attempt_id: str, family: str) -> dict[str, Any]:
        """Answer a keep-warm ping through the inner executor's channel."""
        return await self._ensure_executor().keep_warm(attempt_id=attempt_id, family=family)

    async def _prepare_turn_retry(self) -> bool:
        """Wait for confirmed teardown without cancelling the background reap."""
        cleanup = self._abandoned_executor_cleanup
        return cleanup is not None and await asyncio.shield(cleanup)

    async def _safe_interrupt(
        self,
        executor: Executor | None,
        session_key: str,
        pending_interrupt: asyncio.Task[bool] | None = None,
    ) -> bool:
        """Best-effort bounded interrupt + close of a detached abandoned executor.

        Scheduled from run_turn's finally and awaited before any recovery retry. The interrupt
        gets a short slice; the reap (close_session + close) always runs under its own budget so
        a wedged interrupt can never starve the subprocess reap. A *pending_interrupt* already
        started by the interrupt handler is awaited in place of a new one, and never cancelled.

        An interrupt that only proves the harness is already gone
        (:data:`_HARNESS_ALREADY_GONE_ERRORS`) logs a warning naming the cause; every other
        failure stays at ERROR.
        """
        if executor is None:
            return True
        try:
            await asyncio.wait_for(
                executor.interrupt_session(session_key)
                if pending_interrupt is None
                else asyncio.shield(pending_interrupt),
                timeout=_INTERRUPT_SLICE_S,
            )
        except _HARNESS_ALREADY_GONE_ERRORS as exc:
            _logger.warning(
                "abnormal-exit interrupt of inner session %s found the harness already gone (%s)",
                session_key,
                type(exc).__name__,
                exc_info=True,
            )
        except Exception:  # best-effort: a failed/timed-out interrupt is logged, not raised
            _logger.error(
                "abnormal-exit interrupt of inner session %s failed or timed out",
                session_key,
                exc_info=True,
            )

        async def _reap() -> bool:
            closed = True
            try:
                await executor.close_session(session_key)
            except Exception:
                _logger.exception("abandoned executor close_session failed")
                closed = False
            try:
                await executor.close()
            except Exception:
                _logger.exception("abandoned executor close failed")
                closed = False
            return closed

        try:
            return await asyncio.wait_for(_reap(), timeout=executor.close_timeout())
        except Exception:
            _logger.exception("abandoned executor teardown failed or timed out")
            return False

    async def _maybe_resync_on_orphan(self, *, force: bool = False) -> None:
        """Tier-1 SDK reset after repeated orphan callbacks (or immediately when ``force=True``).

        Drops the cached executor so the next turn rebuilds a fresh client. ``force=True`` is used
        for orphaned ``sys_os_*`` callbacks — the deterministic respawn-desync signature — to reset
        on the first one rather than waiting for the threshold.
        Idempotent: ``_resyncing`` ensures a burst of orphans triggers exactly one reset.
        """
        if not force and self._orphan_callback_count < _ORPHAN_RESYNC_THRESHOLD:
            return
        if self._resyncing:
            return
        self._resyncing = True
        try:
            async with self._lock:
                # Re-check under lock: a concurrent reset may have already zeroed the counter.
                if not force and self._orphan_callback_count < _ORPHAN_RESYNC_THRESHOLD:
                    return
                _logger.error(
                    "runner_turn_context_desync: %d consecutive orphan callbacks; "
                    "forcing Tier-1 SDK reset for session %s",
                    self._orphan_callback_count,
                    self._session_key,
                )
                executor = self._executor
                if executor is not None:
                    self._resident_inventory_detached = True
                self._executor = None
                self._current_ctx = None
                self._current_agent = None
                # Do NOT touch _in_flight or _active_turn_ctx — those are scaffold-owned and
                # back pending tool futures; clearing them would strand or hang dispatches.
                self._orphan_callback_count = 0
            # Close outside the lock — close_session can block on subprocess teardown.
            if executor is not None:

                async def _close(exc: Executor = executor) -> None:
                    with contextlib.suppress(Exception):
                        await exc.close_session(self._session_key)
                    with contextlib.suppress(Exception):
                        await exc.close()

                with contextlib.suppress(Exception):
                    await asyncio.wait_for(_close(), timeout=executor.close_timeout())
        finally:
            self._resyncing = False

    async def _admit_live_injection(
        self, request: CreateResponseRequest, ctx: TurnContext
    ) -> bool:
        if request.peer_delivery is not None:
            return await super()._admit_live_injection(request, ctx)
        # The watcher reserves immediately before handing input to the executor.
        return True

    async def _watch_injections(self, ctx: TurnContext, executor: Executor) -> None:
        """Forward mid-turn steering injections into the in-flight executor session.

        Loops until cancelled by run_turn's finally. Best-effort — a failed or malformed
        injection logs and continues rather than raising.
        """
        while True:
            try:
                injection = await ctx.next_injection(timeout=None)
            except asyncio.CancelledError:
                return
            if injection is None:
                # None signals a sentinel or protocol change; bail to avoid spinning.
                return
            if injection.peer_delivery is not None:
                text = _extract_injection_content(injection.input, preserve_content_blocks=False)
                assert isinstance(text, str)
                delivery = SDKPeerInput.from_metadata(injection.peer_delivery, text)

                async def report_peer(outcome: SDKPeerOutcome) -> None:
                    ctx.emit(
                        SDKPeerReceiptEvent(
                            peer_id=outcome.peer_id,
                            attempt_id=outcome.attempt_id,
                            outcome=outcome.outcome,
                            proof_source=outcome.proof_source,
                        )
                    )

                if ctx.cancelled.is_set() or getattr(ctx, "_pending_human_waits", 0) or not text:
                    await report_peer(SDKPeerOutcome.for_input(delivery, "refused", "input_gate"))
                    continue
                try:
                    await asyncio.wait_for(
                        executor.submit_peer_message(self._session_key, delivery, report_peer),
                        timeout=10.0,
                    )
                except asyncio.CancelledError:
                    await report_peer(
                        SDKPeerOutcome.for_input(delivery, "unknown", "submission_cancelled")
                    )
                    return
                except Exception:
                    await report_peer(
                        SDKPeerOutcome.for_input(delivery, "unknown", "submission_failed")
                    )
                continue
            steer_key = injection.injection_id if injection.delivery_mode == "steer" else None

            def _resolve_steer(
                accepted_val: bool | None,
                reason: str | None = None,
                *,
                _key: str | None = steer_key,
            ) -> None:
                resolver = getattr(ctx, "resolve_steer_result", None)
                if resolver is not None:
                    resolver(_key, accepted_val, reason)

            content = _extract_injection_content(
                injection.input,
                preserve_content_blocks=executor.preserves_message_content_blocks(),
            )
            if not content:
                _logger.warning(
                    "skipping in-band injection with no supported payload: %r",
                    injection.input,
                )
                _resolve_steer(False, "empty_message")
                continue
            if ctx.cancelled.is_set():
                _resolve_steer(False, "no_active_turn")
                return
            if steer_key is not None:
                if not executor.supports_live_message_queue():
                    _resolve_steer(False, "harness_unsupported")
                    continue
                if getattr(ctx, "_pending_human_waits", 0):
                    _resolve_steer(False, "awaiting_approval")
                    continue
            if injection.input_admission_required:
                try:
                    if not await ctx.claim_input_execution(
                        injection, boundary="injection_reserve"
                    ):
                        _resolve_steer(False, "steer_rejected")
                        continue
                except RuntimeError:
                    _logger.warning("in-band injection reservation unresolved", exc_info=True)
                    _resolve_steer(None, "delivery_ambiguous")
                    continue
            try:
                with (
                    input_delivery_scope(
                        injection.model_dump(include=set(INPUT_FIELDS)),
                        response_id=ctx.response_id,
                    ),
                    native_shell_authorization(injection.authorized_native_shell_command),
                ):
                    log_input_event(
                        _logger, "native_input_steering_started", session_id=ctx.session_id
                    )
                    try:
                        strict_fn = (
                            getattr(executor, "enqueue_strict_steer", None)
                            if steer_key is not None
                            else None
                        )
                        if steer_key is not None:
                            ctx.mark_steer_dispatched(steer_key)
                        if strict_fn is not None:
                            accepted = await strict_fn(self._session_key, content)
                        else:
                            accepted = await executor.enqueue_session_message(
                                self._session_key, content
                            )
                        outcome = "executor_accepted" if accepted else "executor_refused"
                    except InjectionDeliveryAmbiguous:
                        # The harness may already hold the message; resending could duplicate it.
                        accepted, outcome = None, "executor_ambiguous"
                    except BaseException as exc:
                        log_input_event(
                            _logger,
                            "native_input_steering_finished",
                            session_id=ctx.session_id,
                            outcome="cancelled"
                            if isinstance(exc, asyncio.CancelledError)
                            else "error",
                            exception_type=type(exc).__name__,
                        )
                        raise
                    log_input_event(
                        _logger,
                        "native_input_steering_finished",
                        session_id=ctx.session_id,
                        outcome=outcome,
                    )
            except asyncio.CancelledError:
                _resolve_steer(False, "no_active_turn")
                if injection.input_admission_required:
                    _emit_injection_unconfirmed(ctx, injection)
                raise
            except Exception:
                _logger.exception(
                    "inner executor.enqueue_session_message failed; in-band injection lost"
                )
                _resolve_steer(False, "steer_rejected")
                if injection.input_admission_required:
                    _emit_injection_unconfirmed(ctx, injection)
                continue
            if accepted is None:
                # Keep the reservation fenced and drop the replay copy without
                # claiming the draft reached the current turn.
                _resolve_steer(None, "delivery_ambiguous")
                _emit_injection_unconfirmed(ctx, injection)
                watcher = asyncio.current_task()
                if watcher is not None and watcher.cancelling():
                    raise asyncio.CancelledError
                if ctx.cancelled.is_set():
                    return
                continue
            try:
                if injection.input_admission_required:
                    await ctx.claim_input_execution(
                        injection, boundary="injection_accept" if accepted else "injection_refuse"
                    )
            except RuntimeError:
                # A lost settlement keeps the durable reservation fenced.
                _logger.warning("in-band injection settlement unresolved", exc_info=True)
            finally:
                # Turn completion or interrupt may cancel settlement after the executor settled.
                if accepted:
                    _emit_injection_consumed(ctx, injection)
                    _resolve_steer(True, None)
                else:
                    _resolve_steer(False, "no_active_turn")
            if not accepted:
                _logger.warning(
                    "inner executor refused in-band injection "
                    "(supports_live_message_queue=False?); LLM will "
                    "not see the steered message until the next turn"
                )
                continue

    async def _stable_tool_executor(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Bridge installed once on the executor; dispatches tool calls into the current turn ctx.

        Reads ``_current_ctx`` at call time. Returns a structured error for orphaned callbacks.
        """
        ctx = self._current_ctx
        agent = self._current_agent
        callback_scope = executor_callback_scope.get()
        if callback_scope is not None and (
            ctx is not callback_scope.turn_context
            or ctx is None
            or ctx.cancelled.is_set()
            or not callback_scope.current()
        ):
            return {"error": "delegating turn is no longer active"}
        if ctx is None or agent is None:
            # Orphaned callback — safe-fail to avoid parking a Future on a dead ctx.
            # Host-tool orphans are the deterministic respawn-desync signature, so force
            # Tier-1 reset immediately (only when the scaffold also has no live turn).
            self._orphan_callback_count += 1
            host_tool = _is_host_tool(tool_name) and self._active_turn_ctx is None
            _logger.error(
                "runner_turn_context_desync: tool callback fired with no active "
                "turn context (tool=%s, host_tool=%s, consecutive_orphans=%d); "
                "returning error",
                tool_name,
                host_tool,
                self._orphan_callback_count,
            )
            await self._maybe_resync_on_orphan(force=host_tool)
            return {
                "error": "no active turn context for tool dispatch",
                "code": "runner_turn_context_desync",
            }
        # Explicit IDs survive callbacks arriving before, or out of order with,
        # stdout observations. SDKs without callback IDs retain FIFO correlation.
        correlated_call_id = callback_scope.call_id if callback_scope is not None else call_id
        if callback_scope is None:
            if call_id:
                with contextlib.suppress(ValueError):
                    self._pending_mcp_call_ids.remove(call_id)
            elif self._pending_mcp_call_ids:
                correlated_call_id = self._pending_mcp_call_ids.popleft()
        # Allocate id here to record in _dispatched_call_ids; matching ToolCallComplete
        # is suppressed in _translate_event (dispatch_tool already emits its output).

        dispatch_call_id = correlated_call_id or f"call_{uuid.uuid4().hex[:12]}"
        self._dispatched_call_ids.add(dispatch_call_id)
        return await _bridge_one_dispatch(
            ctx,
            agent,
            tool_name,
            args,
            call_id=dispatch_call_id,
        )

    async def _stable_elicitation_handler(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        phase: str = "tool_call",
    ) -> bool:
        """Stable bridge for tool-permission elicitation (``can_use_tool``).

        Reads ``_current_ctx`` at call time; denies by default when no turn is active.
        """
        ctx = self._current_ctx
        if ctx is None:
            # No active turn — deny by default (fail safe, never grant unreviewed permission).
            _logger.error(
                "elicitation callback fired with no active turn context "
                "(tool=%s); denying by default",
                tool_name,
            )
            return False

        elicitation_id = f"elicit_{secrets.token_hex(16)}"
        params = self._permission_card(tool_name, tool_input, phase=phase)
        result = await ctx.elicit(elicitation_id, params)
        if result.action == "decline" and self._startup_source != "acp":
            # Signal via ctx.cancelled (the SDK swallows exceptions from control-request tasks).
            ctx.cancelled.set()
        return result.action == "accept"

    async def _stable_policy_elicitation_handler(
        self, tool_name: str, tool_input: dict[str, Any]
    ) -> bool:
        if self._current_ctx is None:
            _logger.warning(
                "policy elicitation callback fired with no active turn context "
                "(tool=%s); allowing per baseline",
                tool_name,
            )
            return True
        return await self._stable_elicitation_handler(tool_name, tool_input, phase="policy_ask")

    def _permission_card(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        requested_schema: dict[str, Any] | None = None,
        ask_user_question: dict[str, Any] | None = None,
        phase: str = "tool_call",
    ) -> ElicitationRequestParams:
        """Build the approval-card params for a tool-permission elicitation.

        With *requested_schema* the card renders one button per choice instead of
        Approve/Reject; with *ask_user_question* it renders that question form;
        without either, the usual binary card.
        """
        # Build a concise preview: truncate long args so the UI widget
        # stays readable. 300 chars matches AP's policy-engine preview.
        try:
            preview = json.dumps(tool_input, ensure_ascii=False)
        except (TypeError, ValueError):
            preview = repr(tool_input)
        preview = preview[:300]

        label = self._harness_label
        question_payload = ask_user_question or (
            structured_ask_user_question(tool_input) if tool_name == "AskUserQuestion" else None
        )
        extras: dict[str, Any] = (
            {"ask_user_question": question_payload} if question_payload else {}
        )
        extras["tool_name"] = tool_name
        acp_permission = self._startup_source == "acp" and phase == "tool_call"
        if acp_permission or _strip_mcp_tool_prefix(tool_name) in SHELL_TOOLS:
            command = tool_input.get("command")
            if isinstance(command, str):
                extras["command"] = command
        return ElicitationRequestParams(
            mode="form",
            message=f"{label} wants to use **{tool_name}**",
            requestedSchema=requested_schema,
            url=None,
            phase="acp_permission" if acp_permission else phase,
            policy_name="acp_permission" if acp_permission else f"{label.lower()}_sdk_permission",
            content_preview=f"{tool_name}({preview})",
            **extras,
        )

    async def _stable_elicitation_choice_handler(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        options: Sequence[str],
        allow_once: str | None = None,
        policy_ask: bool = False,
    ) -> str | None:
        """Stable bridge for a multiple-choice tool-permission elicitation.

        Same gate as :meth:`_stable_elicitation_handler`, but the card offers the
        harness's own permission scopes as buttons and the chosen label comes back,
        so the user can grant the scope the agent already supports instead of
        re-approving the same action every time.

        :returns: The chosen label, or ``None`` when declined, cancelled, or the
            reply carried no readable answer.
        """
        ctx = self._current_ctx
        if ctx is None:
            # No active turn — decline by default, as the binary card does.
            _logger.error(
                "elicitation choice callback fired with no active turn context "
                "(tool=%s); declining by default",
                tool_name,
            )
            return None

        elicitation_id = f"elicit_{secrets.token_hex(16)}"
        # An ``answer`` enum is what the approval card renders as one button per
        # option, and the reply names the chosen label in ``content["answer"]``.
        params = self._permission_card(
            tool_name,
            tool_input,
            phase="policy_ask" if policy_ask else "tool_call",
            requested_schema={
                "type": "object",
                "properties": {"answer": {"type": "string", "enum": list(options)}},
                "required": ["answer"],
            },
        )
        if self._startup_source == "acp" and allow_once is not None:
            params = params.model_copy(update={"acp_allow_once": allow_once})
        result = await ctx.elicit(elicitation_id, params)
        if result.action != "accept":
            if result.action == "decline" and self._startup_source != "acp":
                ctx.cancelled.set()
            return None
        answer = (result.content or {}).get("answer")
        return answer if isinstance(answer, str) else None

    async def _stable_raw_elicitation_handler(
        self, params: ElicitationRequestParams
    ) -> ElicitationResult | None:
        ctx = self._current_ctx
        callback_scope = executor_callback_scope.get()
        if callback_scope is not None and (
            ctx is not callback_scope.turn_context
            or ctx is None
            or ctx.cancelled.is_set()
            or not callback_scope.current()
        ):
            return None
        if ctx is None:
            _logger.error("raw elicitation callback fired with no active turn context; declining")
            return None
        elicitation_id = f"elicit_{secrets.token_hex(16)}"
        try:
            return await ctx.elicit(elicitation_id, params)
        except asyncio.CancelledError:
            ctx.emit(
                ElicitationResolvedEvent(
                    type="response.elicitation_resolved",
                    elicitation_id=elicitation_id,
                    reason="unanswered",
                )
            )
            raise

    async def _stable_form_elicitation_handler(
        self,
        elicitation_id: str,
        params: ElicitationRequestParams,
    ) -> ElicitationResult:
        """Forward a form without treating a decline as turn cancellation."""
        ctx = self._current_ctx
        if ctx is None:
            _logger.error(
                "form elicitation callback fired with no active turn context; cancelling"
            )
            return ElicitationResult(action="cancel")

        try:
            return await ctx.elicit(elicitation_id, params)
        except asyncio.CancelledError:
            ctx.emit(
                ElicitationResolvedEvent(
                    type="response.elicitation_resolved",
                    elicitation_id=elicitation_id,
                    reason="unanswered",
                )
            )
            raise

    async def _stable_ask_question_handler(
        self,
        tool_input: dict[str, Any],
    ) -> dict[str, Any] | str:
        """Stable bridge for a claude-sdk ``AskUserQuestion`` tool call.

        Renders the tool's questions as the clickable ``ask_user_question``
        form. On accept, returns the tool input with the user's selections
        merged under ``answers`` — the shape Claude Code reads to skip its own
        picker and report those selections as the tool result. Otherwise
        returns the reason the model should see for the call being denied.

        Reads ``_current_ctx`` at call time, mirroring
        :meth:`_stable_elicitation_handler`.
        """
        ctx = self._current_ctx
        if ctx is None:
            _logger.error("ask-question callback fired with no active turn context; denying")
            return "AskUserQuestion is unavailable outside an active Omnigent turn."
        ask_payload = structured_ask_user_question(tool_input)
        if ask_payload is None:
            return (
                "AskUserQuestion input had no question with selectable options, so "
                "nothing was shown to the user. Fix the input or ask in plain text."
            )
        elicitation_id = f"elicit_{secrets.token_hex(16)}"
        # Own phase so the REPL's "approve always" cache for tool calls never
        # auto-accepts a question (an accept with no answers).
        params = self._permission_card(
            "AskUserQuestion", tool_input, ask_user_question=ask_payload, phase="pre_tool_use"
        )
        result = await ctx.elicit(elicitation_id, params)
        # ``result.content`` is MCP-shaped (question -> selection), the same
        # shape the claude-native permission hook feeds back as ``answers``.
        if result.action == "accept" and isinstance(result.content, dict) and result.content:
            return {**tool_input, "answers": result.content}
        if result.action == "accept":
            # A client without the question form (e.g. the terminal REPL) can
            # only approve; the user agreed to answer but picked nothing.
            return (
                "The user's client could not show these options and no answer came "
                "back. Ask the question again in plain text."
            )
        # Dismissing a question is an answer, not a cancel: the turn continues.
        return "The user dismissed the question without answering."

    async def _stable_policy_evaluator(
        self,
        phase: str,
        data: dict[str, Any],
    ) -> PolicyVerdictPayload:
        """Stable bridge for policy evaluation; routes through ``ctx.evaluate_policy``.

        Fails closed (DENY) for tool-call phases when no turn context is active.
        """
        ctx = self._current_ctx
        if ctx is None:
            self._orphan_callback_count += 1
            _logger.error(
                "runner_turn_context_desync: policy evaluator fired with no active "
                "turn context (phase=%s, consecutive_orphans=%d); "
                "defaulting to POLICY_ACTION_ALLOW",
                phase,
                self._orphan_callback_count,
            )
            await self._maybe_resync_on_orphan()
            return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW", reason=None)
        evaluation_id = f"poleval_{secrets.token_hex(16)}"
        return await ctx.evaluate_policy(evaluation_id, phase, data)

    def supports_live_mcp_control(self) -> bool:
        """Whether the inner executor reports its MCP connections.

        Before the first turn builds the executor, nothing is connected yet, so
        the harness answers as not running rather than unsupported.
        """
        return self._executor is None or self._executor.supports_live_mcp_control()

    async def live_mcp_statuses(self) -> list[LiveMcpServerStatus] | None:
        """The inner executor's MCP connections for this conversation."""
        if self._executor is None:
            return None
        return await self._executor.live_mcp_statuses(self._session_key)

    async def reconnect_live_mcp_server(self, name: str) -> None:
        """Reconnect one of the inner executor's MCP servers for this conversation."""
        if self._executor is None:
            raise LiveMcpHarnessNotRunning
        await self._executor.reconnect_live_mcp_server(self._session_key, name)

    def _ensure_executor(self) -> Executor:
        """
        Construct the inner executor on first use; return cached
        instance thereafter.

        :returns: The per-conversation inner :class:`Executor`.
        """
        if self._shutdown_started:
            raise RuntimeError("Executor adapter is shutting down")
        if self._executor is None:
            self._executor = self._executor_factory()
        return self._executor

    async def _ensure_executor_for_turn(self) -> Executor:
        if self._shutdown_started:
            raise RuntimeError("Executor adapter is shutting down")
        if not self._executor_factory_on_thread:
            return self._ensure_executor()
        async with self._executor_factory_lock:
            if self._shutdown_started:
                raise RuntimeError("Executor adapter is shutting down")
            if self._executor is not None:
                return self._executor
            build_task = asyncio.create_task(asyncio.to_thread(self._executor_factory))
            try:
                executor = await asyncio.shield(build_task)
            except BaseException:
                # A cancelled turn still owns any proxy and launcher the factory created.
                try:
                    await await_cleanup_task(build_task)
                except BaseException:
                    pass
                else:
                    cleanup_task = asyncio.create_task(build_task.result().close())
                    try:
                        await await_cleanup_task(cleanup_task)
                    except BaseException:
                        _logger.exception("Failed to close executor built for a cancelled turn")
                raise
            if self._shutdown_started:
                cleanup_task = asyncio.create_task(executor.close())
                try:
                    await await_cleanup_task(cleanup_task)
                except BaseException:
                    _logger.exception("Failed to close executor built during shutdown")
                raise RuntimeError("Executor adapter is shutting down")
            self._executor = executor
            return executor

    def _maybe_emit_acp_session_id(
        self,
        executor: Executor,
        ctx: TurnContext,
        request: CreateResponseRequest,
    ) -> None:
        """Emit the executor's active ACP session ID once per bind or change."""
        raw_id = getattr(executor, "acp_session_id", None)
        acp_session_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
        if not acp_session_id or acp_session_id == self._reported_acp_session_id:
            return
        if len(acp_session_id) > 256:
            _logger.debug(
                "skipping ACP session id persistence: length %d exceeds 256-char limit",
                len(acp_session_id),
            )
            self._reported_acp_session_id = acp_session_id
            return
        self._reported_acp_session_id = acp_session_id
        if acp_session_id == request.acp_session_id:
            return
        ctx.emit(
            SessionAcpSessionIdEvent(
                type="session.acp_session_id",
                conversation_id=ctx.session_id or self._session_key,
                acp_session_id=acp_session_id,
            )
        )

    def _translate_event(self, event: ExecutorEvent, ctx: TurnContext) -> None:
        """Translate one inner ExecutorEvent into Omnigent SSE events via ``ctx.emit``."""
        if isinstance(event, ExecutorWait):
            if ctx._hold_idle_watchdog is not None:
                ctx._hold_idle_watchdog()
        elif isinstance(event, SessionModeChanged):
            ctx.emit(
                SessionPermissionModeEvent(
                    type="session.permission_mode",
                    conversation_id=ctx.session_id or self._session_key,
                    permission_mode=event.mode,
                    harness="acp",
                    requested_mode=event.requested_mode,
                    selection_id=event.selection_id,
                )
            )
        elif isinstance(event, SessionModelChanged):
            ctx.emit(
                SessionModelEvent(
                    type="session.model",
                    conversation_id=ctx.session_id or self._session_key,
                    model=event.model,
                    reported=True,
                )
            )
        elif isinstance(event, SessionAutoTitle):
            ctx.emit(
                SessionAutoTitleEvent(
                    type="session.auto_title",
                    conversation_id=ctx.session_id or self._session_key,
                    title=event.title,
                )
            )
        elif isinstance(event, TextChunk):
            ctx.emit(
                OutputTextDeltaEvent(
                    type="response.output_text.delta",
                    delta=event.text,
                )
            )
        elif isinstance(event, ReasoningChunk):
            if event.event_type == "reasoning_started":
                ctx.emit(
                    ReasoningStartedEvent(type="response.reasoning.started"),
                )
            elif event.event_type == "reasoning_summary":
                ctx.emit(
                    ReasoningSummaryTextDeltaEvent(
                        type="response.reasoning_summary_text.delta",
                        delta=event.delta,
                    ),
                )
            else:
                # ``reasoning_text`` and any future flavor land here.
                ctx.emit(
                    ReasoningTextDeltaEvent(
                        type="response.reasoning_text.delta",
                        delta=event.delta,
                    ),
                )
        elif isinstance(event, ToolCallRequest):
            # Emit observed function_call INLINE (interleaved with text). Queue the tool_use_id
            # so the post-stream dispatch reuses the same call_id for deduplication.
            # Emit bare names (strip MCP prefix) to match the Omnigent wire shape.
            tool_use_id = _call_id_from_metadata(event.metadata)
            if tool_use_id in self._dispatched_call_ids:
                # Dispatch already owns this card; a late observation must not
                # downgrade it or queue an ID for a different tool.
                return
            # Observed native tools already ran inside their harness. They must
            # never enter the queue consumed by Omnigent's dispatch bridge.
            if tool_use_id is not None and event.metadata.get("internally_executed") is not True:
                self._pending_mcp_call_ids.append(tool_use_id)
            call_id = tool_use_id or f"call_{uuid.uuid4().hex[:12]}"
            self._pr_tool_calls[call_id] = (event.name, event.args or {})
            bare_name = _strip_mcp_tool_prefix(event.name)
            arguments_json = _serialize_args(event.args)
            if event.metadata.get("observed_call_completed") is True:
                # The executor already emits this call's durable completed form
                # itself (e.g. a codex built-in re-emitted at completion). Emit it
                # completed in one shot and drop any live entry cached from an
                # earlier in_progress emit of the same call, so the ToolCallComplete
                # below does not re-emit a second, duplicate completed card.
                status = _COMPLETED_TOOL_CALL_STATUS
                self._observed_tool_calls.pop(call_id, None)
            else:
                # A live observation. The turn-persist filter drops "in_progress",
                # so remember name/args; the matching ToolCallComplete re-emits it as
                # a durable completed function_call (see that branch) — which is what
                # keeps an observed card from vanishing on reload.
                status = _OBSERVED_TOOL_CALL_STATUS
                self._observed_tool_calls[call_id] = (bare_name, arguments_json)
            ctx.emit(
                OutputItemDoneEvent(
                    type="response.output_item.done",
                    item={
                        "id": f"fc_{uuid.uuid4().hex[:12]}",
                        "type": "function_call",
                        "status": status,
                        "name": bare_name,
                        "arguments": arguments_json,
                        "call_id": call_id,
                        "agent": ctx.response_id,
                    },
                )
            )
        elif isinstance(event, ToolCallComplete):
            # Suppress dispatched ids (dispatch_tool already emitted their output) and empty ids
            # (unpaiable — they'd render a ghost card). Internally-run tools (e.g. antigravity)
            # stamp real ids and are the sole output source; they must not be suppressed.
            call_id = _call_id_from_metadata(getattr(event, "metadata", None)) or ""
            if not call_id:
                return
            if call_id in self._dispatched_call_ids:
                self._observed_tool_calls.pop(call_id, None)
                self._pr_tool_calls.pop(call_id, None)
                return
            # A live observed call cached at ToolCallRequest is re-emitted here as a
            # durable COMPLETED function_call so it survives reload — the in_progress
            # one is dropped by the turn-persist filter. Same call_id → the web dedupes
            # this with the live render into one card. A call already emitted completed
            # (observed_call_completed) was never cached, so it is not re-emitted — that
            # is what prevents a duplicate card. This mirrors how a dispatched call
            # re-emits completed once its dispatch resolves.
            observed = self._observed_tool_calls.pop(call_id, None)
            pr_call = self._pr_tool_calls.pop(call_id, None)
            if pr_call is not None:
                from omnigent.runner.pr_observer import observe_tool_completion

                session_id = ctx.session_id
                if session_id:
                    observe_tool_completion(
                        session_id,
                        tool_name=pr_call[0],
                        arguments=pr_call[1],
                        result=event.result,
                        successful=event.status == "success",
                        call_id=call_id,
                        source="sdk",
                    )
            if observed is not None:
                observed_name, observed_args = observed
                ctx.emit(
                    OutputItemDoneEvent(
                        type="response.output_item.done",
                        item={
                            "id": f"fc_{uuid.uuid4().hex[:12]}",
                            "type": "function_call",
                            "status": _COMPLETED_TOOL_CALL_STATUS,
                            "name": observed_name,
                            "arguments": observed_args,
                            "call_id": call_id,
                            "agent": ctx.response_id,
                        },
                    )
                )
            raw_args = getattr(event, "metadata", {}).get("arguments")
            item: dict[str, Any] = {
                "id": f"fco_{uuid.uuid4().hex[:12]}",
                "type": "function_call_output",
                "call_id": call_id,
                # Cap the mirror; the inner SDK already consumed the full result.
                "output": cap_tool_output(_serialize_tool_result(event)),
            }
            if isinstance(raw_args, dict):
                item["arguments"] = raw_args
            ctx.emit(OutputItemDoneEvent(type="response.output_item.done", item=item))
        elif isinstance(event, TurnComplete):
            if event.response is not None:
                pass
            # Capture provider-reported usage for the response.completed payload.
            if event.usage is not None:
                ctx.provider_usage = event.usage
            if event.input_received:
                ctx.input_received = True
            ctx.native_acceptance = event.native_acceptance
        elif isinstance(event, CompactionStarted):
            from omnigent.server.schemas import CompactionInProgressEvent

            ctx.emit(
                CompactionInProgressEvent(
                    type="response.compaction.in_progress",
                )
            )
        elif isinstance(event, CompactionComplete):
            from omnigent.server.schemas import CompactionCompletedEvent

            ctx.emit(
                CompactionCompletedEvent(
                    type="response.compaction.completed",
                    total_tokens=event.token_count,
                    summary=event.summary or None,
                    summary_model=event.model,
                    compacted_messages=event.compacted_messages,
                )
            )
        elif isinstance(event, SubAgentStarted):
            from omnigent.server.schemas import SubagentStartedEvent

            ctx.emit(
                SubagentStartedEvent(
                    type="subagent.started",
                    child_key=event.child_key,
                    title=event.title,
                    task=event.task,
                )
            )
        elif isinstance(event, SubAgentCompleted):
            from omnigent.server.schemas import SubagentCompletedEvent

            ctx.emit(
                SubagentCompletedEvent(
                    type="subagent.completed",
                    child_key=event.child_key,
                    ok=event.ok,
                    summary=event.summary,
                )
            )
        elif isinstance(event, SubAgentToolCall):
            from omnigent.server.schemas import SubagentToolCallEvent

            ctx.emit(
                SubagentToolCallEvent(
                    type="subagent.tool_call",
                    child_key=event.child_key,
                    call_id=event.call_id,
                    name=event.name,
                    arguments=_serialize_args(event.args),
                )
            )
        # ExecutorError handled by the caller (re-raises so the
        # scaffold can build a response.failed terminal event).

    def _build_error_detail(self, exception: BaseException) -> Any:
        """Map an exception to a semantic code the Omnigent retry allowlist recognizes.

        OmnigentError uses its own ``code``; others go through ``classify_inner_exception``,
        then a text check for a CLI too old for the model. Unknown types fall back to base
        class (``type(exception).__name__``).
        """
        from omnigent.errors import OmnigentError
        from omnigent.inner.model_auth import ProviderAuthRequired
        from omnigent.inner.sandbox import (
            HarnessSandboxPreparationError,
            HarnessSandboxValidationError,
        )
        from omnigent.runner.launch_failure import (
            diagnose_client_update_required,
            diagnose_model_unavailable,
        )
        from omnigent.server.schemas import ErrorDetail

        if isinstance(exception, (HarnessSandboxPreparationError, HarnessSandboxValidationError)):
            # Launcher task frames can retain the entire worker state; omit locals.
            _logger.warning(
                "Harness sandbox setup failed:\n%s", "".join(traceback.format_exception(exception))
            )
            return ErrorDetail(code=type(exception).__name__, message=exception.client_message)
        if isinstance(exception, ProviderAuthRequired):
            return ErrorDetail(
                code=exception.code,
                message=str(exception),
                title=exception.title,
                cause=exception.cause,
                remediation=exception.remediation,
            )
        if isinstance(exception, InnerExecutorError):
            if not exception.code:
                detail = self._build_error_detail(RuntimeError(str(exception)))
                return detail.model_copy(
                    update={"undelivered": True if exception.undelivered else None}
                )
            return ErrorDetail(
                code=exception.code,
                message=str(exception),
                title=exception.title,
                remediation=exception.remediation,
                undelivered=True if exception.undelivered else None,
            )
        if isinstance(exception, OmnigentError):
            return ErrorDetail(code=exception.code, message=str(exception))

        code = classify_inner_exception(exception)
        if code is not None:
            return ErrorDetail(code=code, message=str(exception))

        # An old-CLI model refusal reaches here as a bare RuntimeError; its text names the fix.
        message = str(exception)
        diagnosis = diagnose_client_update_required(message)
        if diagnosis is not None:
            return ErrorDetail(
                code="client_update_required",
                message=message,
                title=diagnosis.title,
                cause=diagnosis.cause,
                remediation=diagnosis.remediation,
            )

        # Preserve the failure metadata; add only the recovery guidance.
        model_diagnosis = diagnose_model_unavailable(message)
        if model_diagnosis is not None:
            detail = super()._build_error_detail(exception)
            return detail.model_copy(update={"remediation": model_diagnosis.remediation})

        return super()._build_error_detail(exception)

    async def on_shutdown(self) -> None:
        """Drain background interrupt tasks, then close the executor session and executor."""
        self._shutdown_started = True

        async def release_owned_resources() -> None:
            first_error: BaseException | None = None
            if self._bg_tasks:
                try:
                    await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
                except BaseException as exc:
                    first_error = exc
                finally:
                    self._bg_tasks.clear()
            async with self._executor_factory_lock:
                executor, self._executor = self._executor, None
            if executor is not None:
                self._resident_inventory_detached = True
                try:
                    await executor.close_session(self._session_key)
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                try:
                    await executor.close()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

        cleanup_task = asyncio.create_task(release_owned_resources())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            try:
                await await_cleanup_task(cleanup_task)
            except BaseException:
                _logger.warning("Executor adapter cleanup failed after cancellation")
            raise


def _classify_openai_exception(exception: BaseException) -> str | None:
    """Map an OpenAI SDK exception to a semantic code. Returns ``None`` when not recognized."""
    try:
        import openai
    except ImportError:
        return None

    if isinstance(exception, openai.RateLimitError):
        return "rate_limit_exceeded"
    if isinstance(exception, openai.APITimeoutError):
        return "timeout"
    if isinstance(exception, openai.APIConnectionError):
        return "connection_error"
    if isinstance(exception, openai.InternalServerError):
        return "server_error"
    from omnigent.llms.errors import is_context_length_exceeded

    if is_context_length_exceeded(exception):
        return "context_length_exceeded"
    return None


def _classify_claude_sdk_exception(exception: BaseException) -> str | None:
    """Map a ``claude_agent_sdk`` exception to a code; only ``CLIConnectionError`` is retryable."""
    try:
        import claude_agent_sdk
    except ImportError:
        return None

    # CLINotFoundError is a CLIConnectionError subclass — match first to keep it non-retryable.
    if isinstance(exception, claude_agent_sdk.CLINotFoundError):
        return None
    if isinstance(exception, claude_agent_sdk.CLIConnectionError):
        return "connection_error"
    return None


def _classify_httpx_exception(exception: BaseException) -> str | None:
    """Map a raw ``httpx`` exception to a semantic code for transports that don't wrap it."""
    try:
        import httpx
    except ImportError:
        return None

    if isinstance(exception, httpx.TimeoutException):
        return "timeout"
    if isinstance(exception, httpx.ConnectError):
        return "connection_error"
    # NetworkError covers ReadError/WriteError/CloseError — peer closed mid-stream, broken pipe.
    if isinstance(exception, httpx.NetworkError):
        return "connection_error"
    # RemoteProtocolError sits under ProtocolError, not NetworkError — the prior branch misses it.
    if isinstance(exception, httpx.RemoteProtocolError):
        return "connection_error"
    return None


def _classify_anthropic_exception(exception: BaseException) -> str | None:
    """Map an Anthropic SDK exception to a semantic code. Returns ``None`` when not recognized."""
    try:
        import anthropic  # type: ignore[import-not-found]
    except ImportError:
        return None

    if isinstance(exception, anthropic.RateLimitError):
        return "rate_limit_exceeded"
    if isinstance(exception, anthropic.APITimeoutError):
        return "timeout"
    if isinstance(exception, anthropic.APIConnectionError):
        return "connection_error"
    if isinstance(exception, anthropic.InternalServerError):
        return "server_error"
    return None


def classify_inner_exception(exception: BaseException) -> str | None:
    """Fan out across per-SDK classifiers; first match wins. Returns ``None`` when unrecognized.

    New classifiers plug in here once. Order matters if SDK hierarchies ever overlap —
    more-specific classifiers should come first.
    """
    for classifier in (
        _classify_openai_exception,
        _classify_anthropic_exception,
        _classify_claude_sdk_exception,
        _classify_httpx_exception,
    ):
        code = classifier(exception)
        if code is not None:
            return code
    from omnigent.llms.errors import is_context_length_exceeded

    if is_context_length_exceeded(exception):
        return "context_length_exceeded"
    return None


def _normalize_tool_schemas(
    schemas: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flatten Chat-Completions ``{"type":"function","function":{...}}`` to inner flat shape.

    Idempotent: schemas with ``"name"`` at top level pass through unchanged.
    """
    flat: list[dict[str, Any]] = []
    for schema in schemas:
        # Flat-form: validate ``name`` is non-empty even on the
        # pass-through branch. The inner SDK's
        # ``_build_mcp_tools`` reads ``schema.get("name")``
        # directly; an entry like ``{"name": ""}`` would slip
        # through and produce the "Tool name cannot be empty"
        # warning + render a phantom MCP tool the LLM can't
        # call. Drop those with the same warning the chat-
        # completions branch uses.
        if "name" in schema:
            name = schema.get("name")
            if not isinstance(name, str) or not name:
                _logger.warning(
                    "skipping flat-form tool schema with empty name: %r",
                    schema,
                )
                continue
            flat.append(schema)
            continue
        function = schema.get("function") or {}
        name = function.get("name")
        if not isinstance(name, str) or not name:
            _logger.warning("skipping tool schema with no name: %r", schema)
            continue
        translated: dict[str, Any] = {"name": name}
        description = function.get("description")
        if isinstance(description, str):
            translated["description"] = description
        parameters = function.get("parameters")
        if isinstance(parameters, dict):
            translated["parameters"] = parameters
        flat.append(translated)
    return flat


async def _bridge_one_dispatch(
    ctx: TurnContext,
    agent: str,
    tool_name: str,
    args: dict[str, Any],
    *,
    call_id: str | None = None,
) -> dict[str, Any]:
    """Round-trip one tool call through ``ctx.dispatch_tool``; returns an MCP-compatible dict.

    When ``call_id`` matches the inline observed event's id, BlockStream dedupes into one render.
    """
    import json

    if call_id is None:
        call_id = f"call_{uuid.uuid4().hex[:12]}"
    try:
        output = await ctx.dispatch_tool(
            call_id=call_id,
            name=tool_name,
            arguments=json.dumps(args),
            agent=agent,
        )
    except Exception as exc:
        _logger.exception("dispatch_tool failed for %s", tool_name)
        return {"error": str(exc)}
    # Parse as JSON if possible; fall back to ``{"result": output}`` for non-JSON payloads.
    try:
        parsed = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return {"result": output}
    if isinstance(parsed, dict):
        return parsed
    return {"result": parsed}


def _extract_last_user_message(
    input_value: str | list[dict[str, Any]],
) -> str:
    """Extract the last user message text for tracing (history shape or single-turn fallback)."""
    if isinstance(input_value, str):
        return input_value
    # Conversation-history shape: find last user message
    last_user_text = ""
    for item in input_value:
        role = item.get("role")
        if role == "user":
            content = item.get("content")
            if isinstance(content, str):
                last_user_text = content
            elif isinstance(content, list):
                parts = []
                for block in content:
                    text = block.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                if parts:
                    last_user_text = "\n".join(parts)
        # Single-turn content-block shape (no role key)
        elif role is None:
            text = item.get("text")
            if isinstance(text, str):
                last_user_text = text
    return last_user_text


def _emit_injection_consumed(ctx: TurnContext, injection: CreateResponseRequest) -> None:
    if injection.injection_id:
        ctx.emit(
            InjectionConsumedEvent(type="injection.consumed", injection_id=injection.injection_id)
        )


def _emit_injection_unconfirmed(ctx: TurnContext, injection: CreateResponseRequest) -> None:
    if injection.injection_id:
        ctx.emit(InjectionUnconfirmedEvent(injection_id=injection.injection_id))


def _extract_injection_content(
    input_value: str | list[dict[str, Any]],
    *,
    preserve_content_blocks: bool,
) -> str | list[dict[str, Any]]:
    """Extract only the newest user input, preserving blocks for capable executors."""
    content: Any = input_value
    if isinstance(input_value, list) and any(_is_role_keyed_message(item) for item in input_value):
        newest_user = next(
            (
                item
                for item in reversed(input_value)
                if _is_role_keyed_message(item) and item.get("role") == "user"
            ),
            None,
        )
        # A textless newest message must never replay an older user request.
        content = newest_user.get("content") if newest_user is not None else None
    if preserve_content_blocks:
        return _normalize_message_content(content, preserve_content_blocks=True)
    if isinstance(content, str):
        return content
    return _join_text_blocks(content) if isinstance(content, list) else ""


def _translate_input_to_messages(
    input_value: str | list[dict[str, Any]],
    *,
    include_tool_history: bool = False,
    preserve_content_blocks: bool = False,
    preserve_empty_initiating_message: bool = False,
) -> list[Message]:
    """Convert a CreateResponseRequest input to inner Message list.

    Accepts conversation-history shape (role-keyed messages, plus tool history when
    *include_tool_history*) and single-turn fallback shape (plain string or content
    blocks, collapsed to one user message).
    """
    if isinstance(input_value, str):
        return [{"role": "user", "content": input_value}]

    history_messages = _extract_role_keyed_messages(
        input_value,
        include_tool_history=include_tool_history,
        preserve_content_blocks=preserve_content_blocks,
        preserve_empty_initiating_message=preserve_empty_initiating_message,
    )
    if history_messages:
        return history_messages

    content = _normalize_message_content(
        input_value, preserve_content_blocks=preserve_content_blocks
    )
    return [{"role": "user", "content": content}]


def _extract_role_keyed_messages(
    input_value: list[dict[str, Any]],
    *,
    include_tool_history: bool,
    preserve_content_blocks: bool,
    preserve_empty_initiating_message: bool,
) -> list[Message]:
    """Extract role-keyed messages from an Omnigent input list.

    With *include_tool_history*, ``function_call`` / ``function_call_output`` items
    become ``tool_call`` / ``tool_result`` messages for an executor that replays them
    into a fresh inner session (a fork or restart). Returns an empty list for
    non-history inputs.
    """
    messages: list[Message] = []
    seen_call_ids: set[str] = set()
    for item in input_value:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if include_tool_history and item_type == "function_call":
            # Live history repeats a call once per status update; keep the first.
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id in seen_call_ids:
                continue
            tool_call = _tool_call_message(item)
            if tool_call is not None:
                messages.append(tool_call)
                if isinstance(call_id, str):
                    seen_call_ids.add(call_id)
            continue
        if include_tool_history and item_type == "function_call_output":
            messages.append(_tool_result_message(item))
            continue
        if not _is_role_keyed_message(item):
            continue
        role = item["role"]
        content = _normalize_message_content(
            item.get("content"), preserve_content_blocks=preserve_content_blocks
        )
        is_initiating_user = role == "user" and item is input_value[-1]
        # Opted-in executors need the empty item's identity and position.
        if not content and not (is_initiating_user and preserve_empty_initiating_message):
            continue
        message: Message = {"role": role, "content": content}
        # Only the final input item can identify this turn. Filtered tool history
        # must not make an older user message look like the initiating item.
        if is_initiating_user:
            message["input_item_id"] = item.get("id")
        messages.append(message)
    return messages


# Per-output budget for replayed tool history: a fresh session gets the gist of
# each result without one large read crowding out the conversation.
_REPLAYED_TOOL_OUTPUT_MAX_BYTES = 16 * 1024


def _tool_call_message(item: dict[str, Any]) -> Message | None:
    """Translate a ``function_call`` input item into a ``tool_call`` history message.

    Returns ``None`` when the item carries no tool name (nothing replayable).
    """
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    args: Any = item.get("arguments")
    if isinstance(args, str):
        with contextlib.suppress(TypeError, json.JSONDecodeError):
            args = json.loads(args)
    if not isinstance(args, dict):
        args = {}
    message: Message = {"role": "tool_call", "content": {"tool": name, "args": args}}
    call_id = item.get("call_id")
    if isinstance(call_id, str) and call_id:
        message["metadata"] = {"call_id": call_id}
    return message


def _tool_result_message(item: dict[str, Any]) -> Message:
    """Translate a ``function_call_output`` input item into a ``tool_result`` message.

    The output is image-stripped and capped: a fresh session replays every one.
    """
    output = item.get("output")
    if not isinstance(output, str):
        output = "" if output is None else json.dumps(output)
    output = cap_tool_output(
        dedupe_tool_output_images(output), max_bytes=_REPLAYED_TOOL_OUTPUT_MAX_BYTES
    )
    message: Message = {"role": "tool_result", "content": output}
    call_id = item.get("call_id")
    if isinstance(call_id, str) and call_id:
        message["metadata"] = {"call_id": call_id}
    return message


_MULTIMODAL_BLOCK_TYPES: frozenset[str] = frozenset({"input_image", "input_file", "input_audio"})


def _normalize_message_content(
    content: Any,
    *,
    preserve_content_blocks: bool = False,
) -> str | list[dict[str, Any]]:
    """Keep blocks for opted-in executors and attachments; otherwise join plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    if preserve_content_blocks:
        return content

    has_multimodal = any(
        isinstance(block, dict) and block.get("type") in _MULTIMODAL_BLOCK_TYPES
        for block in content
    )
    if has_multimodal:
        return content
    return _join_text_blocks(content)


def _is_role_keyed_message(item: Any) -> bool:
    """Whether *item* is a conversation-shaped ``message`` item that carries a ``role``."""
    return isinstance(item, dict) and item.get("type") == "message" and "role" in item


def _join_text_blocks(blocks: list[Any]) -> str:
    """Join the ``text`` of dict content blocks with newlines, skipping non-text blocks."""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        text_value = block.get("text")
        if isinstance(text_value, str):
            parts.append(text_value)
    return "\n".join(parts)


def _serialize_args(args: dict[str, Any]) -> str:
    """JSON-encode a tool-call arguments dict."""
    import json

    encoded: str = json.dumps(args)
    return encoded


_EMPTY_RESULT_OK_TOOLS = frozenset(
    {"manage_task", "update_steps", "enter_plan_mode", "exit_plan_mode"}
)


def _serialize_tool_result(event: ToolCallComplete) -> str:
    """Stringify a ToolCallComplete for function_call_output (result preferred, error fallback)."""
    if event.result is not None:
        return _stringify_tool_payload(event.result)
    if event.error is not None:
        return f"[error] {event.error}"
    if event.status == ToolCallStatus.SUCCESS and event.name in _EMPTY_RESULT_OK_TOOLS:
        _logger.debug(
            "ToolCallComplete for %s completed with empty payload",
            event.name,
        )
        return ""
    _logger.warning(
        "ToolCallComplete for %s had neither result nor error",
        event.name,
    )
    return ""


_ACP_TOOL_CALL_CONTENT_TYPES = frozenset({"content", "diff", "terminal"})


def _stringify_tool_payload(value: Any) -> str:
    """Coerce a result payload to string (str pass-through, content-block join, JSON fallback).

    Handles Anthropic-style flat text blocks and the ACP ``ToolCallContent`` union
    (``content`` wrapper, ``diff``, ``terminal``; agentclientprotocol.com/protocol/tool-calls).
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if any(
            isinstance(block, dict)
            and isinstance(block.get("type"), str)
            and block["type"] in _ACP_TOOL_CALL_CONTENT_TYPES
            for block in value
        ):
            # ACP entries are self-contained summaries; keep each on its own line.
            return "\n".join(_render_acp_tool_call_content(block) for block in value)
        # Anthropic-style content blocks: join text fields; skip non-text (image, tool_use, etc.).
        text_parts = [
            block["text"]
            for block in value
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        if text_parts:
            return "".join(text_parts)
    return _json_or_repr(value)


def _render_acp_tool_call_content(block: Any) -> str:
    """Render one ACP ``ToolCallContent`` entry.

    Non-text ``content`` blocks are named rather than dumped; unknown shapes keep a JSON fallback.
    """
    if isinstance(block, dict):
        block_type = block.get("type")
        if block_type == "content":
            inner = block.get("content")
            inner_blocks = [
                b for b in (inner if isinstance(inner, list) else [inner]) if isinstance(b, dict)
            ]
            texts = [b["text"] for b in inner_blocks if isinstance(b.get("text"), str)]
            # Image, audio and resource blocks can carry large base64 payloads; name them instead.
            kinds = sorted(
                {
                    str(b.get("type", "unknown"))
                    for b in inner_blocks
                    if not isinstance(b.get("text"), str)
                }
            )
            parts = ["".join(texts)] if texts else []
            if kinds:
                parts.append(f"[content: {', '.join(kinds)}]")
            if parts:
                return "\n".join(parts)
        elif block_type == "diff":
            path = block.get("path")
            new_text = block.get("newText")
            line_count = len(new_text.splitlines()) if isinstance(new_text, str) else 0
            count = f"{line_count} line" + ("" if line_count == 1 else "s")
            label = f"diff {path} ({count})" if path else f"diff ({count})"
            return f"{label}\n{new_text}" if isinstance(new_text, str) and new_text else label
        elif block_type == "terminal":
            terminal_id = block.get("terminalId")
            return f"[terminal {terminal_id}]" if terminal_id else "[terminal]"
        # Preserve the text of flat text blocks mixed into an ACP list.
        block_text = block.get("text")
        if isinstance(block_text, str):
            return block_text
    return _json_or_repr(block)


def _json_or_repr(value: Any) -> str:
    """JSON-encode ``value``, falling back to ``repr`` for non-serializable payloads."""
    import json

    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return repr(value)


def _call_id_from_metadata(metadata: dict[str, Any] | None) -> str | None:
    """Extract the ``call_id`` string from a metadata dict, or ``None`` if absent."""
    if not metadata:
        return None
    value = metadata.get("call_id")
    if isinstance(value, str):
        return value
    return None
