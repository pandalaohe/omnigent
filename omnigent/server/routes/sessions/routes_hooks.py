"""Hook routes: permission requests, policy evaluation, elicitation hooks."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import secrets
import time
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any, Literal, NamedTuple

from cachetools import LRUCache
from fastapi import (
    APIRouter,
    Depends,
    Request,
    status,
)
from fastapi.responses import Response
from starlette.datastructures import State

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import add_audit_attrs
from omnigent.entities import Agent, Conversation
from omnigent.entities.session_journal import (
    InvalidJournalEntryError,
    is_cleared_plan,
    normalize_step_id,
)
from omnigent.errors import ElicitationDeclinedError, ErrorCode, OmnigentError
from omnigent.harness_plugins import harness_display_name
from omnigent.harnesses.codex_native.elicitation import codex_elicitation_id
from omnigent.native.input_diagnostics import (
    log_native_input_timing,
    native_input_timing_start,
    prompt_policy_timing_id,
)
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
    native_coding_agent_for_wrapper_label,
)
from omnigent.native.policy_allow_cache import ALLOW_CACHE_FIELD, MAX_ALLOW_CACHE_SECONDS
from omnigent.pi_extension_ui import timeout_seconds, to_elicitation_params, to_ui_response
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import (
    get_agent_cache,
    get_caps,
    get_policy_store,
    pending_inputs,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.c2_recoverability import C2ExecutionBinding, is_file_removal_approval
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.runtime.policies.builder import (
    any_policies_apply,
    build_policy_engine,
    policy_specs_cache_age,
)
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server import c2_recoverability as server_c2
from omnigent.server import decline_guidance
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.approval_advice import (
    AdvicePlan,
    build_self_advice_prompt,
    prepare_card_advice_for_decision,
    start_advice_background_task,
)
from omnigent.server.approval_card_policy import (
    USER_ONLY_TOOLS,
    ApprovalClass,
    ResolvedClassDecision,
    classify_approval_class,
    effective_timeout_action_for_card,
    format_expiry_window,
    resolve_class_decision,
    resolve_session_approval_policy,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    AuthProvider,
)
from omnigent.server.browser_approval import (
    BROWSER_APPROVAL_UNAVAILABLE_REASON,
    browser_approval_unavailable_for_tool,
)
from omnigent.server.json_labels import decode_json_labels, encode_json_labels
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._auth_helpers import (
    SessionAccess,
)
from omnigent.server.routes._auth_helpers import (
    get_session_owner_id as _get_session_owner_id,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._codex_elicitation import (
    CodexElicitationRequest,
    parse_codex_elicitation_request,
)
from omnigent.server.routes._content_type import (
    require_json_content_type,
)
from omnigent.server.routes._sessions.approval_grants import (
    approval_grants,
    claude_grant_key,
    codex_command_grant_key,
    opencode_grant_key,
)
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_EDIT_TOOLS,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    _EVALUATE_HOOK_ELICITATION_ID_RE,
    _TURN_ACTOR_LABEL,
    _detached_elicitation_tasks,
    _llm_response_denied_turns,
    _logger,
    _mcp_policy_refusals,
    _McpPolicyApproval,
    _pending_policy_ask_writes,
    _runner_relay_tasks,
    _session_active_response_cache,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _allow_all_edits_eligible,
    _allow_auto_mode_eligible,
    _allow_remember_eligible,
    _build_actor,
    _build_evaluation_context,
    _claude_native_permission_directories,
    _claude_native_remember_host,
    _client_supplied_hook_elicitation_id,
    _emit_server_routing_decision,
    _forward_session_change_to_runner,
    _get_runner_client,
    _is_codex_native_subagent,
    _native_ask_gate_lock,
    _publish_policy_denied,
    _resolve_harness,
    _structured_ask_user_question,
)
from omnigent.server.routes._sessions.orchestration import (
    HarnessTimeoutPolicy,
    _answer_delivery_notice_id,
    _CardAnswerWake,
    _CardDeliveryOptions,
    _CardDeliveryRetryOptions,
    _deliver_with_retry,
    _hold_native_ask_gate,
    _native_ask_timeout_reasons,
    _persist_answer_delivery_notice,
    _persist_approval_timeout_notice,
    _publish_and_wait_for_harness_elicitation,
    _question_card_attachment_blocks,
    _question_card_image_ids,
    _spawn_gateway_backed,
    _spawn_native_blocked_notice_forward,
    start_detached_elicitation,
)
from omnigent.server.schemas import (
    ElicitationRequestParams,
    ElicitationResult,
)
from omnigent.server.session_journal import append_user_card_dispatch
from omnigent.server.session_journal import open_store as open_journal_store
from omnigent.server.user_preferences_store import (
    ApprovalTimeout,
    SqlAlchemyUserPreferencesStore,
)
from omnigent.spec.types import (
    Phase,
    PolicyAction,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import DetachedCard, LabelGroupChange
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.policy_store import PolicyStore

#: Policy-name vendor for a native agent key, where the two differ. Mirrors
#: ``POLICY_NAME_VENDORS`` in ``web/src/lib/nativeCodingAgents.ts``, which resolves
#: a card's glyph and name from the ``<vendor>_native_`` prefix.
_NATIVE_POLICY_VENDORS: dict[str, str] = {"antigravity": "agy"}

# Workspace-scoped single-settlement state for AG native elicitation hooks (D11).
# Active settlements are keyed by (session_id, elicitation_id) matching the shared
# elicitation registry so concurrent retries join atomically before any await and
# conflicting requests can never clobber an active card Future.
_AgyInflightKey = tuple[str, str]
_AgySettledKey = tuple[str, str, str]
_AGY_SETTLED_VERDICTS_MAX = 2048


class _AgySettlementSnapshot(NamedTuple):
    host_id: str
    tier_id: str
    base_tier: str
    tier_revision: int
    recipe_digest: str
    args_digest: str
    request_fingerprint: str


_agy_inflight_settlements: WorkspaceScopedCache[
    _AgyInflightKey,
    tuple[Any, asyncio.Task[tuple[ElicitationResult | None, bool]], str],
] = WorkspaceScopedCache()
_agy_settled_verdicts: WorkspaceScopedCache[
    _AgySettledKey, tuple[ElicitationResult, bool, _AgySettlementSnapshot]
] = WorkspaceScopedCache(lambda: LRUCache(maxsize=_AGY_SETTLED_VERDICTS_MAX))


def clear_agy_review_settlements() -> None:
    """Clear in-memory AG native reviewer settlement caches (for tests)."""
    _agy_inflight_settlements.clear()
    _agy_settled_verdicts.clear()


def _agy_review_arguments_from_params(
    params: ElicitationRequestParams,
) -> dict[str, object] | None:
    """Extract normalized command review arguments from AG permission params, or None."""
    extra = params.model_extra or {}
    spec = extra.get("permission_spec")
    if not isinstance(spec, dict):
        return None
    resource = spec.get("resource")
    if not isinstance(resource, dict) or resource.get("action") != "command":
        return None
    command = resource.get("target")
    if not isinstance(command, str) or not command.strip():
        return None
    review_args: dict[str, object] = {"command": command}
    raw_description = spec.get("actionDescription")
    if isinstance(raw_description, str) and raw_description:
        review_args["action_description"] = raw_description
    return review_args


def _agy_policy_allows_reviewer(
    *,
    session_id: str,
    params: ElicitationRequestParams,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    auth_provider: Any = None,
    prefs_store: Any,
    project_store: Any = None,
    review_arguments: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when class degree is 'auto'; undecided/unavailable routes to mother or human."""
    raw_cls = (
        classify_approval_class(params, tool_name="run_command", tool_input=review_arguments)
        or "C2"
    )
    policy, session_mode, _owner = resolve_session_approval_policy(
        session_id,
        conversation_store=conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
        user_preferences_store=prefs_store,
        project_store=project_store,
    )
    decision = resolve_class_decision(policy, raw_cls, session_mode=session_mode)
    return decision.degree == "auto"


def _agy_recheck_state_before_allow(
    *,
    session_id: str,
    params: ElicitationRequestParams,
    snapshot: _AgySettlementSnapshot,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    auth_provider: Any = None,
    prefs_store: Any,
    project_store: Any = None,
    review_arguments: Mapping[str, Any] | None = None,
) -> Literal["ok", "stale"]:
    """Re-verify live session state, host, revision, controls readability, and owner access."""
    from omnigent.agent_controls import answer_native_permission
    from omnigent.server.permission_tiers import permission_execution_host_id
    from omnigent.server.session_collab import collab_owner_for

    fresh = conversation_store.get_conversation(session_id)
    if fresh is None:
        return "stale"
    fresh_host = (
        permission_execution_host_id(host_id=fresh.host_id, runner_id=fresh.runner_id)
        if (fresh.host_id or fresh.runner_id)
        else "local"
    )
    if fresh_host != snapshot.host_id:
        return "stale"
    owner_now = collab_owner_for(fresh, conversation_store, permission_store)
    if (
        permission_store is not None
        and owner_now
        and owner_now != RESERVED_USER_LOCAL
        and not check_session_access(
            owner_now,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            fresh,
        )
    ):
        return "stale"
    owner_doc_now: dict[str, Any] | None = None
    if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
        owner_doc_now, unreadable = prefs_store.read_agent_controls(owner_now)
        if unreadable:
            return "stale"
    fresh_verdict = answer_native_permission(fresh, owner_doc_now, params)
    fresh_ask = fresh_verdict.severe_floor_ask
    if (
        fresh_verdict.decision != "ask_severe_floor"
        or fresh_ask is None
        or fresh_ask.tier_id != snapshot.tier_id
        or fresh_ask.base_tier != snapshot.base_tier
        or fresh_ask.recipe_digest != snapshot.recipe_digest
        or fresh_ask.tier_revision != snapshot.tier_revision
        or fresh_ask.concept != "omni-automatic"
    ):
        return "stale"
    if not _agy_policy_allows_reviewer(
        session_id=session_id,
        params=params,
        conversation_store=conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
        prefs_store=prefs_store,
        project_store=project_store,
        review_arguments=review_arguments,
    ):
        return "stale"
    return "ok"


async def _settle_agy_elicitation_request(
    *,
    request: Request,
    session_id: str,
    elicitation_id: str,
    params: ElicitationRequestParams,
    hook_started: float,
    hook_timeout_s: float,
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    timeout_policy: HarnessTimeoutPolicy | None = None,
    interrupt_on_timeout: bool = False,
) -> ElicitationResult | None:
    """Atomically claim or join one AG elicitation settlement with strict end-to-end deadline."""
    from omnigent.agent_controls import answer_native_permission
    from omnigent.server.permission_gate import _JoinedRequestGroup
    from omnigent.server.permission_reviewer import (
        REVIEWER_CALLER_RESERVE_S,
        REVIEWER_MAX_BUDGET_S,
        ReviewAsk,
        ReviewBinding,
        ReviewerSettings,
        _arguments_fingerprint,
        answer_with_reviewer,
        format_reviewer_card_reason,
        get_default_breaker,
        read_owner_reviewer_settings,
    )
    from omnigent.server.permission_tiers import permission_execution_host_id
    from omnigent.server.routes._antigravity_elicitation import (
        extract_echoed_waiting_step_id,
        is_safe_reviewer_elicitation_id,
        opaque_review_elicitation_id,
        opaque_review_step_id,
        requires_manual_card,
        reviewer_elicitation_result,
    )
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
    )
    from omnigent.server.session_collab import collab_owner_for

    effective_deadline = hook_started + hook_timeout_s
    if time.monotonic() >= effective_deadline:
        return None

    request_fingerprint = _harness_elicitation_request_fingerprint(params)
    inflight_key: _AgyInflightKey = (session_id, elicitation_id)

    async def _finalize_for_caller(result: ElicitationResult | None) -> ElicitationResult | None:
        if result is None or time.monotonic() >= effective_deadline:
            return None
        if result.action == "accept":
            remaining_access = effective_deadline - time.monotonic()
            if remaining_access <= 0:
                return None
            try:
                async with asyncio.timeout(remaining_access):
                    await _require_access(
                        user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
                    )
            except TimeoutError:
                return None
        if time.monotonic() >= effective_deadline:
            return None
        return result

    # Synchronous check-or-claim before any await: prevents concurrent retries from racing
    # across preference reads and replacing the active card Future in the shared registry.
    existing_entry = _agy_inflight_settlements.get(inflight_key)
    if existing_entry is not None:
        existing_group, existing_task, existing_fp = existing_entry
        if existing_fp != request_fingerprint:
            raise OmnigentError(
                "Conflicting Antigravity elicitation request for an active elicitation_id.",
                code=ErrorCode.CONFLICT,
            )
        if existing_group is not None:
            existing_group.add(request)
        remaining_join = effective_deadline - time.monotonic()
        if remaining_join <= 0:
            return None
        try:
            async with asyncio.timeout(remaining_join):
                settled_result, _is_reviewer = await asyncio.shield(existing_task)
        except TimeoutError:
            return None
        return await _finalize_for_caller(settled_result)

    req_group = _JoinedRequestGroup(request)
    auth_provider = getattr(request.app.state, "auth_provider", None)
    prefs_store = getattr(request.app.state, "user_preferences_store", None)
    project_store = getattr(request.app.state, "project_store", None)
    hosts = getattr(request.app.state, "host_registry", None)

    async def _open_manual_card(
        *,
        reviewer_reason: str | None = None,
        cache_key: _AgySettledKey | None = None,
        cache_snapshot: _AgySettlementSnapshot | None = None,
    ) -> tuple[ElicitationResult | None, bool]:
        remaining_card = effective_deadline - time.monotonic()
        if remaining_card <= 0:
            return None, False
        card_params = (
            params.model_copy(update={"reviewer_reason": reviewer_reason})
            if reviewer_reason
            else params.model_copy()
        )
        effective_timeout_policy = timeout_policy
        effective_stop_on_timeout = interrupt_on_timeout
        if timeout_policy is not None:

            def _reload_agy_decision() -> ResolvedClassDecision:
                raw_cls = timeout_policy.approval_class
                if raw_cls in ("C1", "C2", "C3", "C4", "C5"):
                    agy_cls: ApprovalClass = raw_cls
                else:
                    agy_cls = (
                        classify_approval_class(
                            card_params,
                            tool_name="run_command",
                            tool_input=_agy_review_arguments_from_params(card_params),
                        )
                        or "C2"
                    )
                pol, s_mode, _owner = resolve_session_approval_policy(
                    session_id,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    auth_provider=auth_provider,
                    user_preferences_store=prefs_store,
                    project_store=project_store,
                )
                dec = resolve_class_decision(
                    pol,
                    agy_cls,
                    session_mode=s_mode,
                    params=card_params.model_dump(mode="json"),
                    tool_name="run_command",
                    tool_input=_agy_review_arguments_from_params(card_params),
                )
                prepare_card_advice_for_decision(
                    card_params,
                    session_id=session_id,
                    decision=dec,
                    conversation_store=conversation_store,
                    is_async=False,
                )
                return dec

            try:
                fresh_dec = await asyncio.to_thread(_reload_agy_decision)
            except Exception:
                fresh_dec = None
            if fresh_dec is not None:
                from omnigent.server.routes import sessions as _sf
                from omnigent.server.user_preferences_store import (
                    read_approval_timeout as _real_read_approval_timeout,
                )

                legacy_override = _sf.read_approval_timeout is not _real_read_approval_timeout
                reloaded_timeout_s = (
                    timeout_policy.timeout_s if legacy_override else fresh_dec.timeout_s
                )
                effective_stop_on_timeout = bool(fresh_dec.stop_turn)
                effective_timeout_policy = HarnessTimeoutPolicy(
                    timeout_s=reloaded_timeout_s,
                    timeout_action=fresh_dec.timeout_action,
                    approval_class=fresh_dec.approval_class,
                    window_label=format_expiry_window(reloaded_timeout_s),
                )
        bounded_remaining = remaining_card - 1.0 if remaining_card > 2.0 else remaining_card
        card_timeout_s = min(
            hook_timeout_s,
            effective_timeout_policy.timeout_s
            if effective_timeout_policy is not None
            else hook_timeout_s,
            bounded_remaining,
        )
        # Let _publish_and_wait_for_harness_elicitation enforce card_timeout_s
        # internally so its finally block always runs deferred resolution cleanup;
        # the outer caller timeout still bounds the HTTP response to effective_deadline.
        card_result = await _publish_and_wait_for_harness_elicitation(
            req_group,  # type: ignore[arg-type]
            session_id=session_id,
            params=card_params,
            timeout_s=card_timeout_s,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            timeout_policy=effective_timeout_policy,
            user_preferences_store=prefs_store,
        )
        if card_result is None:
            return None, False
        is_timeout_verdict = bool((card_result.meta or {}).get("omnigent_timeout"))
        # Only the server stamps this actor. Its audit reason stays on the server.
        actor = (card_result.meta or {}).get("omnigent_answered_by")
        guided_decline = isinstance(actor, Mapping) and actor.get("decline_guidance") == "post"
        if actor is not None:
            meta = dict(card_result.meta or {})
            meta.pop("omnigent_answered_by")
            card_result = card_result.model_copy(update={"meta": meta or None})
        if not is_timeout_verdict:
            get_default_breaker().card_answered(session_id)
        # A parent decline rejects this step and posts guidance independently.
        # A session-wide interrupt could cancel the continuation already in flight.
        if card_result.action == "decline" and (
            effective_stop_on_timeout if is_timeout_verdict else not guided_decline
        ):
            remaining_post = effective_deadline - time.monotonic()
            if remaining_post <= 0:
                if is_timeout_verdict:
                    return card_result, False
                return None, False
            try:
                async with asyncio.timeout(remaining_post):
                    await _forward_session_change_to_runner(
                        session_id,
                        get_server_runner_router(),
                        {"type": "interrupt"},
                    )
            except TimeoutError:
                if is_timeout_verdict:
                    return card_result, False
                return None, False
        if not is_timeout_verdict and time.monotonic() >= effective_deadline:
            return None, False
        if not is_timeout_verdict and cache_key is not None and cache_snapshot is not None:
            _agy_settled_verdicts[cache_key] = (card_result, False, cache_snapshot)
        return card_result, False

    async def _settle() -> tuple[ElicitationResult | None, bool]:
        try:
            if requires_manual_card(params):
                return await _open_manual_card()

            remaining_conv = effective_deadline - time.monotonic()
            if remaining_conv <= 0:
                return None, False
            try:
                async with asyncio.timeout(remaining_conv):
                    conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            except TimeoutError:
                return None, False

            if conv is None:
                return await _open_manual_card()

            echoed_step_id = (
                extract_echoed_waiting_step_id(params)
                if is_safe_reviewer_elicitation_id(elicitation_id)
                else None
            )
            resolved_host = (
                permission_execution_host_id(host_id=conv.host_id, runner_id=conv.runner_id)
                if (conv.host_id or conv.runner_id)
                else "local"
            )
            review_args_from_params = _agy_review_arguments_from_params(params)

            # Check retained step-bound settlement before re-classifying so a retry after
            # settlement replays cleanly, and a stale cached allow routes directly to the
            # shared manual card rather than restarting automated review.
            if echoed_step_id is not None and review_args_from_params is not None:
                settled_key: _AgySettledKey = (session_id, elicitation_id, echoed_step_id)
                prior = _agy_settled_verdicts.get(settled_key)
                if prior is not None:
                    prior_result, prior_is_reviewer, prior_snapshot = prior
                    args_digest = _arguments_fingerprint(review_args_from_params)
                    if (
                        prior_snapshot.args_digest,
                        prior_snapshot.request_fingerprint,
                    ) == (args_digest, request_fingerprint):
                        if prior_is_reviewer:
                            remaining_recheck = effective_deadline - time.monotonic()
                            if remaining_recheck <= 0:
                                return None, False
                            try:
                                async with asyncio.timeout(remaining_recheck):
                                    recheck = await asyncio.to_thread(
                                        _agy_recheck_state_before_allow,
                                        session_id=session_id,
                                        params=params,
                                        snapshot=prior_snapshot,
                                        conversation_store=conversation_store,
                                        permission_store=permission_store,
                                        auth_provider=auth_provider,
                                        prefs_store=prefs_store,
                                        project_store=project_store,
                                        review_arguments=review_args_from_params,
                                    )
                            except (TimeoutError, Exception):
                                recheck = "stale"
                            if recheck == "ok" and time.monotonic() < effective_deadline:
                                return prior_result, True
                            _agy_settled_verdicts.pop(settled_key, None)
                            return await _open_manual_card(
                                reviewer_reason=(
                                    "Permission state changed during auto review; "
                                    "manual approval required."
                                ),
                                cache_key=settled_key,
                                cache_snapshot=prior_snapshot,
                            )
                        if prior_snapshot.host_id == resolved_host:
                            if time.monotonic() >= effective_deadline:
                                return None, False
                            return prior_result, prior_is_reviewer

            owner_doc: dict[str, Any] | None = None
            controls_loaded = True
            if prefs_store is not None:
                remaining_controls = effective_deadline - time.monotonic()
                if remaining_controls <= 0:
                    return None, False
                try:

                    def _load_controls() -> tuple[dict[str, Any] | None, bool]:
                        owner_id = collab_owner_for(conv, conversation_store, permission_store)
                        return prefs_store.read_agent_controls(
                            owner_id or user_id or RESERVED_USER_LOCAL
                        )

                    async with asyncio.timeout(remaining_controls):
                        owner_doc, unreadable = await asyncio.to_thread(_load_controls)
                    if unreadable:
                        controls_loaded = False
                except TimeoutError:
                    return None, False
                except Exception:
                    _logger.warning(
                        "Failed to load agent controls for AG session=%s; falling back to card",
                        session_id,
                        exc_info=True,
                    )
                    controls_loaded = False

            if not controls_loaded:
                return await _open_manual_card()

            try:
                verdict = answer_native_permission(conv, owner_doc, params)
            except Exception:
                _logger.warning(
                    "AG native permission evaluator failed for session=%s; falling back to card",
                    session_id,
                    exc_info=True,
                )
                return await _open_manual_card()
            if verdict.decision == "allow_once":
                if time.monotonic() >= effective_deadline:
                    return None, False
                return ElicitationResult(action="accept"), False

            if (
                verdict.decision == "ask_severe_floor"
                and verdict.severe_floor_ask is not None
                and echoed_step_id is not None
            ):
                severe_ask = verdict.severe_floor_ask
                review_arguments: dict[str, object] = {"command": severe_ask.command}
                if severe_ask.action_description:
                    review_arguments["action_description"] = severe_ask.action_description
                args_digest = _arguments_fingerprint(review_arguments)
                settled_key = (session_id, elicitation_id, echoed_step_id)
                snapshot = _AgySettlementSnapshot(
                    host_id=resolved_host,
                    tier_id=severe_ask.tier_id,
                    base_tier=severe_ask.base_tier,
                    tier_revision=severe_ask.tier_revision,
                    recipe_digest=severe_ask.recipe_digest,
                    args_digest=args_digest,
                    request_fingerprint=request_fingerprint,
                )

                reviewer_card_reason: str | None = None
                review_started = time.monotonic()
                review_budget = min(
                    REVIEWER_MAX_BUDGET_S,
                    (effective_deadline - review_started) - REVIEWER_CALLER_RESERVE_S,
                )
                review_deadline = review_started + max(0.0, review_budget)
                reviewer_settings = ReviewerSettings()
                reviewer_allowed_by_policy = False
                if review_budget > 0:

                    def _load_review_gate() -> tuple[bool, ReviewerSettings]:
                        allowed = _agy_policy_allows_reviewer(
                            session_id=session_id,
                            params=params,
                            conversation_store=conversation_store,
                            permission_store=permission_store,
                            auth_provider=auth_provider,
                            prefs_store=prefs_store,
                            project_store=project_store,
                            review_arguments=review_arguments,
                        )
                        if not allowed:
                            return False, ReviewerSettings()
                        owner_id = collab_owner_for(conv, conversation_store, permission_store)
                        return True, read_owner_reviewer_settings(prefs_store, owner_id)

                    remaining_load = review_deadline - time.monotonic()
                    if remaining_load > 0:
                        try:
                            async with asyncio.timeout(remaining_load):
                                (
                                    reviewer_allowed_by_policy,
                                    reviewer_settings,
                                ) = await asyncio.to_thread(_load_review_gate)
                        except (TimeoutError, Exception):
                            _logger.warning(
                                "Failed to load auto reviewer settings for AG session=%s; "
                                "falling back to card",
                                session_id,
                                exc_info=True,
                            )
                            reviewer_allowed_by_policy = False
                            reviewer_settings = ReviewerSettings()

                if (
                    reviewer_allowed_by_policy
                    and reviewer_settings.enabled
                    and review_deadline > time.monotonic()
                ):
                    ask = ReviewAsk(
                        source="agy_native",
                        binding=ReviewBinding(
                            call_id=None,
                            tier_revision=severe_ask.tier_revision,
                            elicitation_id=opaque_review_elicitation_id(elicitation_id),
                            step_id=opaque_review_step_id(echoed_step_id),
                            host_id=resolved_host,
                        ),
                        tool="run_command",
                        arguments=review_arguments,
                        cwd=conv.worktree or conv.workspace,
                        turn_id="",
                        caller_deadline=min(
                            effective_deadline, review_deadline + REVIEWER_CALLER_RESERVE_S
                        ),
                    )
                    outcome = await answer_with_reviewer(
                        conv,
                        ask,
                        conversation_store=conversation_store,
                        user_preferences_store=prefs_store,
                        permission_store=permission_store,
                        host_registry=hosts,
                        settings_override=reviewer_settings,
                    )
                    if outcome.decision == "allow":
                        remaining_recheck = review_deadline - time.monotonic()
                        if remaining_recheck <= 0:
                            recheck: Literal["ok", "stale"] = "stale"
                        else:
                            try:
                                async with asyncio.timeout(remaining_recheck):
                                    recheck = await asyncio.to_thread(
                                        _agy_recheck_state_before_allow,
                                        session_id=session_id,
                                        params=params,
                                        snapshot=snapshot,
                                        conversation_store=conversation_store,
                                        permission_store=permission_store,
                                        auth_provider=auth_provider,
                                        prefs_store=prefs_store,
                                        project_store=project_store,
                                        review_arguments=review_arguments,
                                    )
                            except (TimeoutError, Exception):
                                _logger.warning(
                                    "Auto reviewer allow re-check failed for AG session=%s; "
                                    "falling back to card",
                                    session_id,
                                    exc_info=True,
                                )
                                recheck = "stale"
                        if recheck == "ok" and time.monotonic() <= review_deadline:
                            if time.monotonic() >= effective_deadline:
                                return None, False
                            allow_res = reviewer_elicitation_result(
                                "accept", step_id=echoed_step_id
                            )
                            _agy_settled_verdicts[settled_key] = (allow_res, True, snapshot)
                            return allow_res, True
                        reviewer_card_reason = (
                            "Permission state changed during auto review; "
                            "manual approval required."
                        )
                    elif outcome.decision == "block":
                        if time.monotonic() >= effective_deadline:
                            return None, False
                        # One-step native rejection: never interrupt the harness.
                        block_res = reviewer_elicitation_result("decline", step_id=echoed_step_id)
                        _agy_settled_verdicts[settled_key] = (block_res, True, snapshot)
                        return block_res, True
                    else:
                        reviewer_card_reason = format_reviewer_card_reason(
                            outcome, forbidden_arguments=review_arguments
                        )

                return await _open_manual_card(
                    reviewer_reason=reviewer_card_reason,
                    cache_key=settled_key,
                    cache_snapshot=snapshot,
                )

            return await _open_manual_card()
        finally:
            req_group.close()
            current_entry = _agy_inflight_settlements.get(inflight_key)
            if current_entry is not None and current_entry[1] is asyncio.current_task():
                _agy_inflight_settlements.pop(inflight_key, None)

    task = asyncio.create_task(_settle())
    _agy_inflight_settlements[inflight_key] = (req_group, task, request_fingerprint)
    remaining_wait = effective_deadline - time.monotonic()
    if remaining_wait <= 0:
        return None
    try:
        async with asyncio.timeout(remaining_wait):
            settled_result, _is_reviewer = await asyncio.shield(task)
    except TimeoutError:
        return None
    return await _finalize_for_caller(settled_result)


def _normalize_async_question_options(
    options_raw: Any,
    index: int,
) -> list[dict[str, Any]]:
    """
    Validate + normalize one async question's options.

    :param options_raw: The ``options`` field from the request body, or
        ``None`` for a free-text question.
    :param index: Question index, used to name the offending field.
    :returns: Normalized options, each ``{label, description?}``.
    :raises OmnigentError: 400 when an option is not an object with a
        non-empty string ``label``.
    """
    if options_raw is None:
        return []
    if not isinstance(options_raw, list):
        raise OmnigentError(
            f"questions[{index}].options must be an array when present.",
            code=ErrorCode.INVALID_INPUT,
        )
    options: list[dict[str, Any]] = []
    for option_index, option_raw in enumerate(options_raw):
        if not isinstance(option_raw, dict):
            raise OmnigentError(
                f"questions[{index}].options[{option_index}] must be an object.",
                code=ErrorCode.INVALID_INPUT,
            )
        label = option_raw.get("label")
        if not isinstance(label, str) or not label:
            raise OmnigentError(
                f"questions[{index}].options[{option_index}].label must be a non-empty string.",
                code=ErrorCode.INVALID_INPUT,
            )
        option: dict[str, Any] = {"label": label}
        description = option_raw.get("description")
        if description is not None and not isinstance(description, str):
            raise OmnigentError(
                f"questions[{index}].options[{option_index}].description must "
                "be a string when present.",
                code=ErrorCode.INVALID_INPUT,
            )
        if description:
            option["description"] = description
        options.append(option)
    return options


def _format_async_question_answers(
    questions: list[dict[str, Any]],
    content: dict[str, Any] | None,
    qid: str,
) -> str:
    """
    Render the ``[System: …]`` answer message for one accepted card.

    :param questions: Normalized questions the card asked.
    :param content: MCP ``ElicitResult.content`` from the web form, keyed
        by question text; ``None`` when the verdict carried none.
    :param qid: The card's short correlation id, e.g. ``"q1a2b3c"``.
    :returns: The header line plus one ``<question> → <answer>`` line per
        question; multi-select answers are joined by ``"; "``.
    """
    lines = [f"[System: answers to your question card #{qid}]"]
    answers = content or {}
    for question in questions:
        text = question["question"]
        key = question.get("id")
        answer = answers.get(key, answers.get(text)) if isinstance(key, str) else answers.get(text)
        if isinstance(answer, list):
            rendered = "; ".join(str(item) for item in answer)
        elif answer is None:
            rendered = ""
        else:
            rendered = str(answer)
        lines.append(f"{text} → {rendered}")
    return "\n".join(lines)


def _approval_timeout_owner(
    session_id: str,
    *,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> str | None:
    """
    Resolve whose approval-timeout setting governs a session.

    Mirrors the ``/v1/me`` preferences rule: with no auth provider the
    reserved local user owns everything; otherwise the session's owner
    grant decides. ``None`` (no owner grant) makes the reader fall back
    to defaults — never the hook caller's identity, which may belong to
    a different user or the host itself.

    :param session_id: Session whose owner is wanted, e.g.
        ``"conv_abc123"``.
    :param auth_provider: Active auth provider, or ``None`` in local
        single-user mode.
    :param permission_store: Permission store for the owner lookup, or
        ``None`` when permission checks are disabled.
    :returns: The owner's user id, or ``None`` when unresolvable.
    """
    if auth_provider is None:
        return RESERVED_USER_LOCAL
    return _get_session_owner_id(session_id, permission_store)


async def _claude_timeout_stop() -> ElicitationResult:
    """
    The Claude route's stop verdict at the deadline.

    Claude reads ``decision.interrupt`` from the PermissionRequest
    response, so a cancel carrying the interrupt marker closes its TUI
    dialog and ends the turn — the same output the manual
    ``Cancel & interrupt`` control produces.
    """
    return ElicitationResult(
        action="cancel",
        _meta={"interrupt": True, "omnigent_timeout": True},
    )


async def _forward_codex_elicitation_interrupt(
    session_id: str,
    *,
    codex_params: dict[str, Any] | None = None,
    conversation_store: ConversationStore | None = None,
) -> Any:
    """Forward a Codex elicitation interrupt, targeting a child helper's thread on its parent runner when needed."""
    target_session_id = session_id
    payload: dict[str, Any] = {"type": "interrupt"}
    param_thread = codex_params.get("threadId") if isinstance(codex_params, dict) else None
    param_turn = codex_params.get("turnId") if isinstance(codex_params, dict) else None
    owning_thread = (
        codex_params.get("omnigentParentThreadId") if isinstance(codex_params, dict) else None
    )
    # The runner validates ownership against its bridge and native thread source.
    # A child mirror is optional, so the request's thread also works on the parent hook.
    if (
        isinstance(owning_thread, str)
        and owning_thread
        and isinstance(param_thread, str)
        and param_thread.strip() != owning_thread
    ):
        payload["codex_side_thread_id"] = param_thread.strip()
        payload["codex_elicitation_interrupt"] = True
        if isinstance(param_turn, str) and param_turn.strip():
            payload["codex_side_turn_id"] = param_turn.strip()
    if conversation_store is not None:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if (
            conv is not None
            and conv.kind == "sub_agent"
            and _is_codex_native_subagent(conv)
            and conv.parent_conversation_id
        ):
            child_thread_id = (
                param_thread.strip()
                if isinstance(param_thread, str) and param_thread.strip()
                else (conv.labels or {})
                .get(_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY, "")
                .strip()
            )
            response_id = _session_active_response_cache.get(session_id)
            cached_turn_id = (
                response_id.removeprefix("codex_")
                if isinstance(response_id, str)
                and response_id.startswith("codex_")
                and response_id not in ("codex_", "codex_native")
                else ""
            )
            child_turn_id = (
                param_turn.strip()
                if isinstance(param_turn, str) and param_turn.strip()
                else cached_turn_id
            )
            if child_thread_id:
                target_session_id = conv.parent_conversation_id
                payload["codex_side_thread_id"] = child_thread_id
                payload["codex_elicitation_interrupt"] = True
                if child_turn_id:
                    payload["codex_side_turn_id"] = child_turn_id
    return await _forward_session_change_to_runner(
        target_session_id,
        get_server_runner_router(),
        payload,
    )


def _codex_timeout_stop(
    session_id: str,
    *,
    codex_params: dict[str, Any] | None = None,
    conversation_store: ConversationStore | None = None,
) -> Callable[[], Awaitable[ElicitationResult | None]]:
    """
    Build the Codex route's stop callback for one session.

    Codex has no deny-with-interrupt response, so the stop is delivered
    as a runner interrupt and only then reported as a decline. A forward
    that does not land (no runner, transport error, non-2xx — the runner
    answers 503 when ``turn/interrupt`` fails) returns ``None`` so the
    wait falls back to the native timeout path rather than claiming a
    stop that never happened.

    :param session_id: Session whose runner receives the interrupt.
    :returns: The async stop callback.
    """

    async def _stop() -> ElicitationResult | None:
        forward = await _forward_codex_elicitation_interrupt(
            session_id,
            codex_params=codex_params,
            conversation_store=conversation_store,
        )
        if forward is None or not 200 <= forward.status_code < 300:
            return None
        return ElicitationResult(action="decline", _meta={"omnigent_timeout": True})

    return _stop


# Serializes same-session policy-engine builds: each build seeds declared label initial
# values with a read-then-write that can overwrite a value an evaluation already updated.
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_policy_engine_build_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _policy_engine_build_lock(session_id: str) -> asyncio.Lock:
    """
    Return the lock serializing policy-engine builds for one session.

    Get-or-create is race-free because there is no ``await`` between the
    lookup and the insert (single event loop). Entries disappear once no
    caller holds the lock.

    :param session_id: Omnigent conversation id being evaluated, e.g. ``"conv_abc123"``.
    :returns: The :class:`asyncio.Lock` shared by concurrent builds for ``session_id``.
    """
    lock = _policy_engine_build_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _policy_engine_build_locks[session_id] = lock
    return lock


async def _build_policy_engine_serialized(
    session_id: str,
    build: Callable[..., PolicyEngine],
    *args: Any,
) -> PolicyEngine:
    """
    Run ``build`` on a worker thread while holding the session's build lock.

    The locked build runs in its own task behind :func:`asyncio.shield`, so a
    cancelled request keeps the lock until its worker thread finishes instead of
    letting the next same-session build overlap it.

    :param session_id: Omnigent conversation id being evaluated, e.g. ``"conv_abc123"``.
    :param build: Synchronous engine factory, e.g. the handler's ``_build_engine``.
    :param args: Positional arguments for ``build``.
    :returns: The built :class:`PolicyEngine`.
    """

    async def locked_build() -> PolicyEngine:
        async with _policy_engine_build_lock(session_id):
            return await asyncio.to_thread(build, *args)

    task = asyncio.ensure_future(locked_build())
    # Retrieve the outcome even if the caller was cancelled, so a failure isn't reported as
    # an unretrieved task exception.
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(task)


def _no_policy_allow_body(
    caps: RuntimeCaps,
    session_id: str,
    policy_store: PolicyStore | None,
    root_session_id: str | None = None,
    *,
    runtime_checks_apply: bool = True,
) -> dict[str, object]:
    """Build the ALLOW body for an evaluation where no policies apply.

    A reusable window also requires no mandatory runtime checks. When the
    operator enables the allow cache, the body says how long the
    session's native hooks may reuse this answer instead of asking again: the
    configured window, capped, minus the age of the policy lists behind the
    answer. A policy change therefore reaches native hooks within the window.

    :param caps: The server's runtime caps.
    :param session_id: The evaluated session, e.g. ``"conv_abc123"``.
    :param policy_store: The policy store the no-policy answer read.
    :param runtime_checks_apply: Keep native calls on the server while tier,
        session-restriction or required approval gates may apply.
    :param root_session_id: The session's tree root, e.g. ``"conv_root"``,
        whose inherited policy list the answer also read.
    :returns: The response body, e.g.
        ``{"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 42.5}``.
    """
    body: dict[str, object] = {"result": "POLICY_ACTION_ALLOW"}
    # Empty optional policies do not exempt mandatory tier/restriction/grant gates.
    if runtime_checks_apply:
        return body
    resolver = caps.native_hook_allow_cache_seconds
    if resolver is None:
        return body
    try:
        seconds = float(resolver())
    except Exception:  # A broken resolver must not fail the gate.
        _logger.warning("native hook allow-cache resolver failed; not caching", exc_info=True)
        return body
    if not math.isfinite(seconds):
        _logger.warning("native hook allow-cache window %r is not finite; not caching", seconds)
        return body
    seconds = min(seconds, MAX_ALLOW_CACHE_SECONDS)
    seconds -= policy_specs_cache_age(session_id, policy_store, root_session_id)
    if seconds > 0:
        body[ALLOW_CACHE_FIELD] = seconds
    return body


def _create_route_decision_id(
    session_id: str,
    conversation_store: ConversationStore,
) -> str | None:
    """Return the decision id of a session's create-time routing card.

    The create emits the card but leaves the route-once label unclaimed,
    because the prompt the user finally submits may not be the one it routed.
    When it IS the same prompt, the first-prompt hook claims this decision
    rather than making a second one.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store exposing ``list_items``.
    :returns: The applied ``"session"``-scope decision id, or ``None`` when
        the session has none.
    """
    try:
        page = conversation_store.list_items(session_id, type="routing_decision", order="asc")
    except (OSError, ValueError):
        _logger.warning(
            "route-turn: could not read session=%s routing decisions", session_id, exc_info=True
        )
        return None
    for item in page.data:
        data = item.data
        if getattr(data, "scope", None) == "session" and getattr(data, "applied", False):
            decision_id = getattr(data, "decision_id", None)
            if isinstance(decision_id, str) and decision_id:
                return decision_id
    return None


#: Codex app-server methods whose command approval may be deferred.
#: File-change / apply-patch / permissions requests carry no content a
#: re-issue can be matched on, so they stay blocking.
_CODEX_DEFERRABLE_APPROVAL_METHODS: frozenset[str] = frozenset(
    {
        "item/commandExecution/requestApproval",
        "execCommandApproval",
    }
)

#: Tools that never defer: AskUserQuestion and ExitPlanMode need
#: ``updatedInput`` on the verdict and are questions / reviews, not actions.
_DEFERRED_APPROVAL_EXCLUDED_TOOLS: frozenset[str] = frozenset({"AskUserQuestion", "ExitPlanMode"})

#: Lifetime of the one-shot grant a deferred approval's accept writes.
_APPROVAL_GRANT_TTL_S = 86400.0

#: Deny reason Claude / Codex see while a deferred card waits for a verdict.
_APPROVAL_PENDING_TEXT = (
    "Approval pending (#{aid}): {action} has NOT run — it waits for the user's "
    "approval. This is not a refusal. Continue with work that does not depend on "
    'it, or end your turn. You will receive "[System: approval #{aid} ...]" when '
    "the user decides; if approved, re-run the exact same call and it will run "
    "without another prompt. Provenance: {provenance}"
)

#: System message posted once the user approves a deferred card.
_APPROVAL_GRANTED_TEXT = (
    "[System: approval #{aid} granted: re-run {action} exactly as before; "
    "it will run without another prompt.]"
)

#: System message posted once the user denies a deferred card. The card's
#: stop control is not offered for deferred cards, so a cancel lands here too.
_APPROVAL_DENIED_TEXT = (
    "[System: approval #{aid} denied by the user: do not run {action}.{feedback}]"
)

#: System message posted when an unanswered deferred approval expires and is denied.
_APPROVAL_EXPIRED_DENIED_TEXT = (
    "[System: approval #{aid} expired after {window} without an answer "
    "and was automatically denied: do not run {action}.]"
)

#: System message posted when an unanswered deferred approval is approved at expiry.
_APPROVAL_EXPIRED_APPROVED_TEXT = (
    "[System: approval #{aid} timed out after {window} and was auto-approved by timeout policy: "
    "re-run {action} exactly as before; it will run without another prompt.]"
)


def _bounded_approval_value(value: Any, limit: int = 16384) -> Any:
    """Preserve normal inputs and label oversized diagnostic values explicitly."""
    serialized = json.dumps(value, ensure_ascii=False)
    if len(serialized) <= limit:
        return value
    return {"truncated": True, "preview": serialized[:limit]}


def _approval_action_label(tool_name: str, preview: str) -> str:
    """
    Format the ``<tool>(<preview>)`` clause shared by the deferred texts.

    :param tool_name: Display tool, e.g. ``"Bash"`` or ``"shell"``.
    :param preview: Preview text; capped at 200 chars.
    :returns: The formatted action, e.g. ``'Bash({"command":"ls"})'``.
    """
    return f"{tool_name}({preview[:200]})"


def _approval_feedback_clause(result: ElicitationResult) -> str:
    """
    Render the denied text's ``Feedback: …`` clause from the verdict.

    :param result: The decline / cancel verdict from the web card.
    :returns: ``" Feedback: <text>"`` when the card carried feedback,
        else an empty string.
    """
    content = result.content
    if isinstance(content, dict):
        feedback = content.get("feedback")
        if isinstance(feedback, str) and feedback.strip():
            return f" Feedback: {feedback}"
    return ""


#: Lifetime of an unanswered detached card (the park's own wait budget).
_DETACHED_CARD_TTL_S = 86400.0

#: Bound on waiting for restored cards to publish at server start.
_RESTORE_PUBLISH_TIMEOUT_S = 30.0
_CARD_RETRY_INTERVAL_S = 120.0

# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-minted globally unique elicitation IDs
_pending_delivery_tasks: dict[str, asyncio.Task[bool | None]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- keyed by server-minted globally unique elicitation IDs
_grant_delivery_tasks: dict[str, asyncio.Task[None]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- server-minted globally unique elicitation IDs
_card_deliveries: set[tuple[str, str]] = set()
# custom-lint: disable-next=workspace-scoped-cache -- server-minted globally unique elicitation IDs
_resolving_answers: dict[str, tuple[DetachedCard, int, int]] = {}
_last_answer_stamp = 0


class QuestionVerdictCommit(NamedTuple):
    interaction_id: str
    saved: asyncio.Future[bool]


_question_verdict_commits: WorkspaceScopedCache[tuple[str, str], QuestionVerdictCommit] = (
    WorkspaceScopedCache()
)


def question_verdict_commit(session_id: str, elicitation_id: str) -> QuestionVerdictCommit | None:
    return _question_verdict_commits.get((session_id, elicitation_id))


def detached_question_interaction_id(card: DetachedCard) -> str:
    """Only the succession engine may give a card its predecessor's interaction id."""
    carried = card.params.get("interaction_id")
    if isinstance(card.payload.get("succession_receipt_id"), str) and isinstance(carried, str):
        return carried
    return card.elicitation_id


def _observe_card_answer(card: DetachedCard, result: ElicitationResult | None) -> None:
    global _last_answer_stamp
    if result is None:
        _resolving_answers.pop(card.elicitation_id, None)
        return
    _last_answer_stamp = max(_last_answer_stamp + 1, time.time_ns())
    raw_timeout = card.payload.get("timeout_s") if card.kind == "approval" else None
    grant_ttl_s = (
        min(_APPROVAL_GRANT_TTL_S, max(1.0, float(raw_timeout)))
        if isinstance(raw_timeout, (int, float)) and raw_timeout > 0
        else _APPROVAL_GRANT_TTL_S
    )
    _resolving_answers[card.elicitation_id] = (
        card,
        _last_answer_stamp,
        int(time.time() + grant_ttl_s),
    )


def _expired_approval_text(card: DetachedCard) -> str:
    return (
        f"[System: approval #{card.payload['aid']} expired before delivery; "
        "the command is not approved for re-run.]"
    )


def _render_card_verdict(
    kind: str,
    payload: dict[str, Any],
    result: ElicitationResult,
    *,
    continuation_guidance: str | None = None,
    blind: bool = False,
) -> str:
    """
    Render the ``[System: …]`` message one detached card's verdict owes.

    :param kind: ``"approval"``, ``"question"``, or ``"discussion_ask"``.
    :param payload: The card's record payload: ``{aid, action}`` for an
        approval, ``{questions, qid}`` for a question card.
    :param result: The web verdict.
    :returns: The message for the asking session, or ``""`` for
        coordinator-consumed cards.
    """
    if kind == "discussion_ask":
        return ""
    if kind == "question":
        qid = payload["qid"]
        if result.action == "accept":
            return _format_async_question_answers(payload["questions"], result.content, qid)
        return f"[System: the user dismissed question card #{qid} without answering.]"
    meta = result.meta or {}
    if meta.get("omnigent_timeout_approved"):
        return _APPROVAL_EXPIRED_APPROVED_TEXT.format(
            aid=payload["aid"],
            window=payload.get("window_label", "1h"),
            action=payload["action"],
        )
    if result.action == "accept":
        text = _APPROVAL_GRANTED_TEXT.format(aid=payload["aid"], action=payload["action"])
        if meta.get("omnigent_answered_by") is not None:
            text = text.replace("granted:", "granted by the parent session:")
        return text
    if meta.get("omnigent_timeout"):
        return _APPROVAL_EXPIRED_DENIED_TEXT.format(
            aid=payload["aid"],
            window=payload.get("window_label", "1h"),
            action=payload["action"],
        )
    if blind:
        return f"[System: approval #{payload['aid']} was denied. Do not retry this operation.]"
    text = _APPROVAL_DENIED_TEXT.format(
        aid=payload["aid"],
        action=payload["action"],
        feedback=_approval_feedback_clause(result),
    )
    from_parent = meta.get("omnigent_answered_by") is not None
    if from_parent:
        text = text.replace("denied by the user", "denied by the parent session")
    if from_parent or continuation_guidance is not None:
        from omnigent.server.parent_approval_preference import (
            DEFAULT_DECLINE_CONTINUATION_GUIDANCE,
            format_guidance_instructions_block,
        )

        block = format_guidance_instructions_block(
            continuation_guidance, default=DEFAULT_DECLINE_CONTINUATION_GUIDANCE
        )
        if block:
            text += block
    return text


async def _write_card_record(write: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
    """
    Run one detached-card record write off the loop.

    Failed writes are logged; callers decide whether to retry or fail closed.

    :param write: Bound store method, e.g. ``store.delete_detached_card``.
    :returns: Whether the write completed.
    """
    try:
        await asyncio.to_thread(write, *args, **kwargs)
    except Exception:
        _logger.warning("Detached card record write failed (%s)", write.__name__, exc_info=True)
        return False
    return True


async def _write_expired_verdict(
    store: ConversationStore, card: DetachedCard, **fields: Any
) -> bool:
    """An expiry cannot overwrite the verdict selected at the end of the wait."""
    if card.params.get(decline_guidance.CAP_DECLINE_GUIDANCE) is not True:
        return await _write_card_record(store.update_detached_card, card.elicitation_id, **fields)
    try:
        return await asyncio.to_thread(
            store.update_detached_card, card.elicitation_id, expected_state="pending", **fields
        )
    except Exception:
        _logger.warning("Expired detached approval write failed", exc_info=True)
        return False


def _has_terminal_answer_notice(
    card: DetachedCard, text: str, conversation_store: ConversationStore
) -> bool:
    return any(
        conversation_store.get_item(card.session_id, _answer_delivery_notice_id(text, status))
        is not None
        for status in ("delivered", "delivery_uncertain")
    )


async def _deliver_card_verdict(
    card: DetachedCard,
    text: str,
    *,
    granted: bool,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    result: ElicitationResult | None = None,
    wake_app_state: State | None = None,
    app_state: State | None = None,
) -> None:
    """
    Deliver an answered card's message, then drop what is no longer owed.

    An offline runner can outlast one delivery window. Keep the answered
    record until delivery succeeds, its lifetime ends, or its grant is used.

    :param card: The answered card's record.
    :param text: The ``[System: …]`` message.
    :param granted: Whether the verdict armed a grant.
    :param conversation_store: Store for the delivery and the record.
    :param runner_router: Router used to reach the runner.
    :param wake_app_state: Host recovery context for a saved question answer.
    :param app_state: Live approval policy context when restoring a detached card.
    :returns: None.
    """
    if result is None and card.verdict is not None:
        result = ElicitationResult.model_validate(card.verdict)
    image_ids = _question_card_image_ids(result) if result is not None else []
    delivery_options: _CardDeliveryRetryOptions = {}
    if image_ids:
        delivery_options["image_ids"] = image_ids
    receipt_visible = True
    if (
        card.kind == "approval"
        and result is not None
        and result.action == "decline"
        and not (result.meta or {}).get("omnigent_timeout")
    ):
        decline = result

        async def refresh_decline_text() -> tuple[str | None, bool]:
            nonlocal text, receipt_visible
            try:
                current = await asyncio.to_thread(
                    conversation_store.get_detached_card, card.elicitation_id
                )
                if (
                    current is None
                    or current.state != "answered"
                    or current.verdict != card.verdict
                ):
                    return None, False
                if receipt_visible:
                    receipt_visible = not await asyncio.to_thread(
                        decline_guidance.detached_decline_is_blind,
                        current,
                        conversation_store,
                        app_state=app_state or wake_app_state,
                    )
                if not receipt_visible:
                    text = _render_card_verdict(card.kind, card.payload, decline, blind=True)
                    if (
                        current.payload.get("approval_blind") is not True
                        or current.delivery_text != text
                    ):
                        if not await asyncio.to_thread(
                            conversation_store.update_detached_card,
                            current.elicitation_id,
                            expected_state="answered",
                            expected_verdict=current.verdict,
                            payload={**current.payload, "approval_blind": True},
                            delivery_text=text,
                        ):
                            return None, False
            except Exception:
                _logger.warning("Could not refresh an owed approval decline", exc_info=True)
                return None, False
            return text, receipt_visible

        delivery_options["refresh_text"] = refresh_decline_text

    async def can_show_receipt() -> bool:
        refresh = delivery_options.get("refresh_text")
        if refresh is None:
            return True
        _, visible = await refresh()
        return visible

    delivery_key = (card.session_id, card.elicitation_id)
    accepted_question = (
        card.kind == "question" and result is not None and result.action == "accept"
    )
    if delivery_key in _card_deliveries:
        return
    _card_deliveries.add(delivery_key)
    if accepted_question:
        delivery_options["card_answer_wake"] = _CardAnswerWake(wake_app_state, card.elicitation_id)
    elif card.kind == "approval":
        # Share the durable forward fence, never move a grant to a successor.
        delivery_options["card_answer_wake"] = _CardAnswerWake(
            None, card.elicitation_id, approval=True
        )
    task = asyncio.current_task()
    lapsed = card.kind == "approval" and card.grant_key is None and card.verdict is not None
    if granted and task is not None:
        _grant_delivery_tasks[card.elicitation_id] = task
    try:
        while True:
            try:
                current = await asyncio.to_thread(
                    conversation_store.get_detached_card, card.elicitation_id
                )
                if current is None or current.state not in {"answered", "settled"}:
                    return
                recorded = accepted_question and await asyncio.to_thread(
                    _has_terminal_answer_notice, current, text, conversation_store
                )
            except Exception:
                _logger.warning("Could not read an owed detached card", exc_info=True)
                await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                continue
            if recorded or (accepted_question and current.state == "settled"):
                if not recorded:
                    await _persist_answer_delivery_notice(
                        card.session_id, text, conversation_store, status="delivery_uncertain"
                    )
                while not await _write_card_record(
                    conversation_store.delete_detached_card, card.elicitation_id
                ):
                    await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                return
            if current.state != "answered":
                return
            remaining = current.expires_at - time.time()
            if remaining <= 0:
                if granted:
                    # An old approval must never tell a returning runner to
                    # re-run a command whose one-shot grant has lapsed.
                    text = _expired_approval_text(card)
                    updated = await _write_card_record(
                        conversation_store.update_detached_card,
                        card.elicitation_id,
                        grant_key=None,
                        delivery_text=text,
                        expires_at=int(time.time() + _APPROVAL_GRANT_TTL_S),
                    )
                    if not updated:
                        await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                    else:
                        assert card.grant_key is not None
                        approval_grants.discard_if_source(
                            card.session_id, tuple(card.grant_key), card.elicitation_id
                        )
                        approval_grants.note_expired(
                            card.session_id,
                            tuple(card.grant_key),
                            str(card.payload.get("aid", "")),
                        )
                        await _persist_answer_delivery_notice(
                            card.session_id, text, conversation_store, status="expired"
                        )
                        granted = False
                        lapsed = True
                    continue
                if await can_show_receipt():
                    await _persist_answer_delivery_notice(
                        card.session_id, text, conversation_store, status="undelivered"
                    )
                while not await _write_card_record(
                    conversation_store.delete_detached_card, card.elicitation_id
                ):
                    await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                return
            try:
                delivered = await asyncio.wait_for(
                    _deliver_with_retry(
                        card.session_id,
                        text,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        persist_failure=False,
                        **delivery_options,
                    ),
                    timeout=remaining,
                )
            except TimeoutError:
                continue
            if delivered is None:
                if granted:
                    # The notice may have arrived. A restart must restore the
                    # unused one-shot grant without replaying the instruction.
                    while not await _write_card_record(
                        conversation_store.update_detached_card,
                        card.elicitation_id,
                        state="settled",
                    ):
                        await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                    return
                while not await _write_card_record(
                    conversation_store.delete_detached_card, card.elicitation_id
                ):
                    await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
                return
            if not delivered:
                if await can_show_receipt():
                    await _persist_answer_delivery_notice(
                        card.session_id, text, conversation_store, status="waiting"
                    )
                await asyncio.sleep(min(_CARD_RETRY_INTERVAL_S, max(remaining, 0)))
                continue
            if accepted_question:
                await _persist_answer_delivery_notice(
                    card.session_id, text, conversation_store, status="delivered"
                )
            if result is not None:
                comment_ids = (result.meta or {}).get("omnigent_comment_ids")
                if isinstance(comment_ids, list):
                    from omnigent.runtime import get_comment_store

                    comment_store = get_comment_store()
                    if comment_store is not None:
                        for comment_id in comment_ids:
                            try:
                                await asyncio.to_thread(
                                    comment_store.update_comment,
                                    comment_id,
                                    card.session_id,
                                    status="addressed",
                                )
                            except Exception:
                                # The answer has already reached the runner. A status
                                # failure must not resend it during recovery.
                                _logger.warning(
                                    "Question comment status update failed: session=%s comment=%s",
                                    card.session_id,
                                    comment_id,
                                    exc_info=True,
                                )
            if granted:
                write = conversation_store.update_detached_card
                args = (card.elicitation_id,)
                fields = {"state": "settled"}
            else:
                write = conversation_store.delete_detached_card
                args = (card.elicitation_id,)
                fields = {}
            while not await _write_card_record(write, *args, **fields):
                await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
            if (
                not lapsed
                and not accepted_question
                and (
                    "refresh_text" not in delivery_options
                    or (
                        receipt_visible
                        and not await asyncio.to_thread(
                            decline_guidance.detached_decline_is_blind,
                            card,
                            conversation_store,
                            app_state=app_state or wake_app_state,
                        )
                    )
                )
            ):
                await _persist_answer_delivery_notice(
                    card.session_id, text, conversation_store, status="delivered"
                )
            return
    finally:
        _card_deliveries.discard(delivery_key)
        if task is not None and _grant_delivery_tasks.get(card.elicitation_id) is task:
            _grant_delivery_tasks.pop(card.elicitation_id, None)


def _detached_card_callback(
    card: DetachedCard,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    wake_app_state: State | None,
    commit: QuestionVerdictCommit | None = None,
) -> Callable[[ElicitationResult | None], Awaitable[None]]:
    """
    Build the verdict handler for one detached card.

    An accept on an approval stores the one-shot grant BEFORE the message
    is delivered, so a lost or retried delivery never loses the approval;
    the verdict and its message are recorded before delivery starts, so a
    restart mid-delivery delivers it again. ``None`` (expiry) owes nothing.

    :param card: The card's record.
    :param conversation_store: Store for the delivery and the record.
    :param runner_router: Router used to reach the runner.
    :returns: The ``on_result`` coroutine for the detached park.
    """

    async def _on_result(result: ElicitationResult | None) -> None:
        """
        Deliver the card's verdict to the session.

        :param result: Web verdict, or ``None`` on expiry.
        :returns: None.
        """
        answer = _resolving_answers.get(card.elicitation_id)
        try:
            if result is not None and answer is None:
                _observe_card_answer(card, result)
                answer = _resolving_answers[card.elicitation_id]
            pending_task = _pending_delivery_tasks.pop(card.elicitation_id, None)
            if pending_task is not None:
                pending_task.cancel()
                await asyncio.gather(pending_task, return_exceptions=True)
            if card.kind == "discussion_ask":
                from omnigent.server.discussions.asks import consume_discussion_ask_card_result

                await consume_discussion_ask_card_result(
                    card,
                    result,
                    conversation_store=conversation_store,
                    wake_app_state=wake_app_state,
                )
                return
            guarded = card.params.get(decline_guidance.CAP_DECLINE_GUIDANCE) is True
            if result is None and guarded:
                await decline_guidance.retire_pending_notice(card, runner_router)
                # Do not tear down a decision another resolver already committed.
                await _write_card_record(
                    conversation_store.delete_detached_card,
                    card.elicitation_id,
                    expected_state="pending",
                )
                return
            if result is None:
                if card.kind == "approval":
                    aid = str(card.payload.get("aid", ""))
                    action_label = str(card.payload.get("action", "requested operation"))
                    window_label = str(card.payload.get("window_label") or "1h")
                    expired_text = _APPROVAL_EXPIRED_DENIED_TEXT.format(
                        aid=aid, window=window_label, action=action_label
                    )
                    if card.grant_key is not None:
                        approval_grants.note_expired(card.session_id, tuple(card.grant_key), aid)
                    await _persist_approval_timeout_notice(
                        card.session_id,
                        card.elicitation_id,
                        conversation_store,
                        outcome="denied",
                        window_label=window_label,
                    )
                    _start_background_delivery(
                        card.session_id,
                        expired_text,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        elicitation_id=card.elicitation_id,
                    )
                await _write_card_record(
                    conversation_store.delete_detached_card, card.elicitation_id
                )
                return
            fresh_card = None
            try:
                fresh_card = await asyncio.to_thread(
                    conversation_store.get_detached_card, card.elicitation_id
                )
            except Exception:
                fresh_card = None
            if guarded and not decline_guidance.has_intent(fresh_card or card):
                await decline_guidance.retire_pending_notice(card, runner_router)
            card_blind = decline_guidance.detached_card_is_blind(fresh_card or card)
            card_decline_guidance: str | None = None
            if (
                card.kind == "approval"
                and result.action != "accept"
                and not (result.meta or {}).get("omnigent_timeout")
                and not card_blind
            ):
                from omnigent.server.parent_approval_preference import (
                    read_effective_parent_guidance,
                )
                from omnigent.server.routes._sessions.orchestration import (
                    _get_relay_auto_rotation_app_state,
                )

                app_state = _get_relay_auto_rotation_app_state(conversation_store)
                if app_state is not None:
                    owner_id: str | None = None
                    try:
                        from omnigent.server.auth import RESERVED_USER_LOCAL
                        from omnigent.server.routes._sessions.common import (
                            get_server_auth_provider,
                        )

                        if get_server_auth_provider() is None:
                            owner_id = RESERVED_USER_LOCAL
                        else:
                            conv = await asyncio.to_thread(
                                conversation_store.get_conversation, card.session_id
                            )
                            if conv is not None:
                                from omnigent.server.routes.sessions.routes_peer import (
                                    effective_owner_id,
                                )

                                owner_id = await asyncio.to_thread(
                                    effective_owner_id,
                                    conv,
                                    conversation_store,
                                    getattr(app_state, "permission_store", None),
                                )
                    except Exception:
                        owner_id = None
                    _, card_decline_guidance = await asyncio.to_thread(
                        read_effective_parent_guidance,
                        getattr(app_state, "user_preferences_store", None),
                        owner_id,
                    )
            text = _render_card_verdict(
                card.kind,
                card.payload,
                result,
                continuation_guidance=card_decline_guidance,
                blind=card_blind,
            )
            granted = card.grant_key is not None and result.action == "accept"
            assert answer is not None
            _, answered_at, expires_at = answer
            verdict = {**result.model_dump(mode="json"), "answer_stamp": answered_at}
            superseded_ids = (
                [
                    source_id
                    for source_id, (other, stamp, _) in _resolving_answers.items()
                    if other.session_id == card.session_id
                    and other.grant_key == card.grant_key
                    and stamp < answered_at
                ]
                if card.grant_key is not None
                else []
            )
            while not await _write_card_record(
                conversation_store.update_detached_card,
                card.elicitation_id,
                state="answered",
                verdict=verdict,
                delivery_text=text,
                expires_at=expires_at,
                superseded_ids=superseded_ids,
                **({"expected_state": "pending"} if guarded else {}),
            ):
                await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
            while True:
                try:
                    stored = await asyncio.to_thread(
                        conversation_store.get_detached_card, card.elicitation_id
                    )
                    break
                except Exception:
                    _logger.warning("Could not read an answered detached card", exc_info=True)
                    await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
            if stored is None or stored.state != "answered":
                return
            if guarded and stored.verdict is not None and decline_guidance.has_intent(stored):
                if card.grant_key is not None:
                    approval_grants.discard_older(
                        card.session_id, tuple(card.grant_key), stored.verdict["answer_stamp"]
                    )
                await decline_guidance.deliver(stored, conversation_store, runner_router)
                return
            if stored.expires_at <= time.time():
                return
            if commit is not None:
                saved = stored.session_id == card.session_id and stored.verdict == verdict
                if not commit.saved.done():
                    commit.saved.set_result(saved)
                if not saved:
                    return
            if guarded and stored.verdict is not None:
                answered_at = stored.verdict["answer_stamp"]
                # The record is authoritative even when a local timeout raced
                # a committed verdict on another resolver.
                result = ElicitationResult.model_validate(stored.verdict)
                granted = card.grant_key is not None and result.action == "accept"
                text = stored.delivery_text or _render_card_verdict(
                    card.kind, card.payload, result, blind=card_blind
                )
            if granted and _is_delegated_c2_file_removal_verdict(
                card.params, card.payload.get("approval_class"), stored.verdict
            ):
                supported = await asyncio.to_thread(
                    server_c2.adapter_supports_execution_binding_for_session,
                    conversation_store,
                    card.session_id,
                    card.params,
                    runner_router,
                )
                if not supported or server_c2.is_grant_invalidated(
                    card.session_id, card.elicitation_id
                ):
                    await _discard_stale_c2_grant(
                        conversation_store,
                        card.session_id,
                        tuple(card.grant_key) if card.grant_key is not None else (),
                        card.elicitation_id,
                        stored.verdict or {},
                    )
                    return
            # Armed only once its record is answered: a consume racing the write
            # would otherwise find no record to drop, and a restart would re-arm it.
            if granted:
                assert card.grant_key is not None
                approval_grants.put(
                    card.session_id,
                    tuple(card.grant_key),
                    result,
                    stored.expires_at - time.time(),
                    source_id=card.elicitation_id,
                    answered_at=answered_at,
                )
            elif card.grant_key is not None:
                # The durable supersession committed before changing the cache.
                approval_grants.discard_older(card.session_id, tuple(card.grant_key), answered_at)
                if (result.meta or {}).get("omnigent_timeout"):
                    approval_grants.note_expired(
                        card.session_id,
                        tuple(card.grant_key),
                        str(card.payload.get("aid", "")),
                    )
            await _deliver_card_verdict(
                stored,
                text,
                granted=granted,
                conversation_store=conversation_store,
                runner_router=runner_router,
                result=result,
                wake_app_state=wake_app_state,
            )
        finally:
            if commit is not None:
                key = (card.session_id, card.elicitation_id)
                if _question_verdict_commits.get(key) is commit:
                    _question_verdict_commits.pop(key)
                if not commit.saved.done():
                    commit.saved.set_result(False)
            server_c2.forget_binding(card.session_id, card.elicitation_id)

    return _on_result


def _park_detached_card(
    card: DetachedCard,
    *,
    timeout_s: float,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    published: asyncio.Event | None = None,
    wake_app_state: State | None = None,
    restored: bool = False,
    live_params: ElicitationRequestParams | None = None,
) -> None:
    """
    Park one recorded card under its own id.

    :param card: The card's record.
    :param timeout_s: Seconds left before the card expires.
    :param conversation_store: Store for the ancestor mirror and record.
    :param runner_router: Router used to deliver the verdict.
    :param published: Set once the card is published, mirrors included.
    :param restored: Whether the card is being re-parked on server startup.
    :param live_params: Optional RAM-only params carrying verified ``full_command``.
    :returns: None.
    """
    key = (card.session_id, card.elicitation_id)
    if key in _question_verdict_commits:
        # Startup restoration and unfinished succession replay can both find this row.
        if published is not None:
            published.set()
        return
    params = live_params.model_dump(mode="json") if live_params is not None else dict(card.params)
    if restored and live_params is None:
        from omnigent.server.approval_command_review import rehydrate_restored_safe_command

        params = rehydrate_restored_safe_command(params)
    commit = None
    if card.kind == "question":
        interaction_id = detached_question_interaction_id(card)
        params.pop("interaction_id", None)
        if interaction_id != card.elicitation_id:
            params["interaction_id"] = interaction_id
        commit = QuestionVerdictCommit(interaction_id, asyncio.get_running_loop().create_future())

    def observe_result(result: ElicitationResult | None) -> None:
        _observe_card_answer(card, result)
        if result is None and commit is not None:
            if _question_verdict_commits.get(key) is commit:
                _question_verdict_commits.pop(key)
            if not commit.saved.done():
                commit.saved.set_result(False)

    payload_advice = card.payload.get("approval_advice")
    if isinstance(payload_advice, dict):
        params["approval_advice"] = dict(payload_advice)
    advice = params.get("approval_advice")
    if (
        restored
        and card.kind == "approval"
        and isinstance(advice, dict)
        and advice.get("source") == "mother"
        and advice.get("status") == "loading"
    ):
        # A restart does not reissue the parent offer, so its loading state is stale.
        params["approval_advice"] = {**advice, "status": "unavailable"}
    triage = card.payload.get("triage")
    if isinstance(triage, dict):
        if restored and triage.get("state") == "offered":
            triage = {**triage, "state": "unanswered"}
        params["triage"] = triage
    elif restored and card.kind == "approval":
        params["triage"] = {"state": "unanswered"}
    timeout_policy: HarnessTimeoutPolicy | None = None
    if card.kind == "approval":
        raw_action = card.payload.get("timeout_action")
        raw_class = card.payload.get("approval_class")
        effective_action = effective_timeout_action_for_card(
            raw_action if raw_action in {"deny", "keep_waiting", "approve"} else "deny",
            raw_class if isinstance(raw_class, str) else None,
            card.params,
        )
        raw_window = card.payload.get("window_label")
        window_label = (
            raw_window
            if isinstance(raw_window, str) and raw_window
            else format_expiry_window(timeout_s)
        )
        timeout_policy = HarnessTimeoutPolicy(
            timeout_s=timeout_s,
            timeout_action=effective_action,
            approval_class=raw_class if isinstance(raw_class, str) else None,
            window_label=window_label,
        )
    validated = ElicitationRequestParams.model_validate(params)
    start_detached_elicitation(
        card.session_id,
        validated,
        conversation_store=conversation_store if card.mirror else None,
        on_result=_detached_card_callback(
            card,
            conversation_store=conversation_store,
            runner_router=runner_router,
            wake_app_state=wake_app_state,
            commit=commit,
        ),
        on_resolved=observe_result,
        timeout_s=timeout_s,
        timeout_policy=timeout_policy,
        elicitation_id=card.elicitation_id,
        created_at=card.created_at,
        published=published,
    )
    if commit is not None:
        _question_verdict_commits[key] = commit
    advice_block = params.get("approval_advice")
    if (
        restored
        and card.kind == "approval"
        and isinstance(advice_block, dict)
        and advice_block.get("status") == "awaiting_self"
    ):
        cls_raw = card.payload.get("approval_class")
        start_advice_background_task(
            session_id=card.session_id,
            elicitation_id=card.elicitation_id,
            mode="self_fallback_timer",
            params=params,
            conversation_store=conversation_store,
            approval_class=cls_raw if isinstance(cls_raw, str) else None,
            c4_redacted=bool(advice_block.get("c4_redacted")),
            published=published,
        )


async def _open_detached_card(
    session_id: str,
    params: ElicitationRequestParams,
    *,
    elicitation_id: str,
    kind: str,
    payload: dict[str, Any],
    grant_key: tuple[str, ...] | None,
    mirror: bool,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    wake_app_state: State | None = None,
    timeout_s: float | None = None,
    timeout_action: str = "deny",
    approval_class: str | None = None,
    live_params: ElicitationRequestParams | None = None,
    ttl_s: float | None = None,
    published: asyncio.Event | None = None,
) -> None:
    """
    Record a new detached card durably, then park it.

    The record is written before the park starts so the park's own result
    can never race ahead of it.

    :param session_id: Session the card belongs to.
    :param params: Params to publish.
    :param elicitation_id: The card's id, already stamped into ``params``.
    :param kind: ``"approval"``, ``"question"``, or ``"discussion_ask"``.
    :param payload: What renders the verdict text later.
    :param grant_key: Re-issued call's match key (approvals), else ``None``.
    :param mirror: Whether ancestors mirror the card.
    :param conversation_store: Store for the record and the mirror.
    :param runner_router: Router used to deliver the verdict.
    :returns: None.
    """
    now = int(time.time())
    card_payload = dict(payload)
    if kind == "approval":
        ttl = float(timeout_s) if timeout_s is not None else _DETACHED_CARD_TTL_S
        clamped_action = effective_timeout_action_for_card(
            timeout_action,
            approval_class,
            params.model_dump(mode="json"),
        )
        if clamped_action == "approve":
            effective_timeout_action = "approve"
        elif clamped_action == "keep_waiting":
            effective_timeout_action = "keep_waiting"
        else:
            effective_timeout_action = "deny"
        card_payload["timeout_action"] = effective_timeout_action
        if approval_class is not None:
            card_payload["approval_class"] = approval_class
        card_payload["timeout_s"] = ttl
        card_payload["window_label"] = format_expiry_window(ttl)
    else:
        ttl = _DETACHED_CARD_TTL_S if ttl_s is None else float(ttl_s)
    card = DetachedCard(
        elicitation_id=elicitation_id,
        session_id=session_id,
        kind=kind,
        state="pending",
        mirror=mirror,
        params=params.model_dump(mode="json"),
        payload=card_payload,
        grant_key=list(grant_key) if grant_key is not None else None,
        verdict=None,
        delivery_text=None,
        created_at=now,
        expires_at=now + max(1, math.ceil(ttl)),
    )
    if not await _write_card_record(conversation_store.add_detached_card, card):
        existing = await asyncio.to_thread(conversation_store.get_detached_card, elicitation_id)
        if existing is not None and existing.session_id == session_id:
            return
        raise RuntimeError("Could not persist detached card")
    published_evt = published if published is not None else asyncio.Event()
    _park_detached_card(
        card,
        timeout_s=ttl,
        conversation_store=conversation_store,
        runner_router=runner_router,
        published=published_evt,
        wake_app_state=wake_app_state,
        live_params=live_params,
    )
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(published_evt.wait(), timeout=2.0)


def _prepare_hook_card_advice(
    params: ElicitationRequestParams,
    *,
    session_id: str,
    decision: ResolvedClassDecision,
    conversation_store: ConversationStore,
    is_async: bool,
    tool_input: dict[str, Any] | None = None,
) -> AdvicePlan:
    return prepare_card_advice_for_decision(
        params,
        session_id=session_id,
        decision=decision,
        conversation_store=conversation_store,
        is_async=is_async,
        tool_input=tool_input,
    )


def _strip_c2_recoverability(params: ElicitationRequestParams) -> ElicitationRequestParams:
    raw = params.model_dump(mode="json")
    if "c2_recoverability" not in raw:
        return params
    raw.pop("c2_recoverability", None)
    return ElicitationRequestParams.model_validate(raw)


def _is_c2_file_removal_params(params: Mapping[str, Any], approval_class: Any) -> bool:
    return approval_class == "C2" and is_file_removal_approval(
        {**params, "approval_class": {"code": "C2"}}
    )


def _is_invalidated_c2_verdict(verdict: Mapping[str, Any] | None) -> bool:
    if not isinstance(verdict, Mapping):
        return False
    meta = verdict.get("_meta")
    return isinstance(meta, Mapping) and meta.get("omnigent_c2_invalidated") is True


def _is_delegated_c2_file_removal_verdict(
    params: Mapping[str, Any], approval_class: Any, verdict: Mapping[str, Any] | None
) -> bool:
    if not isinstance(verdict, Mapping) or verdict.get("action") != "accept":
        return False
    meta = verdict.get("_meta")
    if not isinstance(meta, Mapping):
        return False
    if meta.get("omnigent_c2_execution_binding") is not None:
        return True
    if not _is_c2_file_removal_params(params, approval_class):
        return False
    return (
        isinstance(meta.get("omnigent_answered_by"), Mapping)
        or meta.get("omnigent_timeout_approved") is True
    )


async def _discard_stale_c2_grant(
    conversation_store: ConversationStore,
    session_id: str,
    grant_key: tuple[str, ...],
    source_id: str | None,
    expected_verdict: Mapping[str, Any],
) -> bool:
    if source_id is None:
        return False
    server_c2.mark_grant_invalidated(session_id, source_id)
    if grant_key:
        approval_grants.discard_if_source(session_id, grant_key, source_id)
    server_c2.forget_binding(session_id, source_id)
    verdict_dict = dict(expected_verdict)
    try:
        deleted = await asyncio.to_thread(
            conversation_store.delete_detached_card,
            source_id,
            expected_verdict=verdict_dict,
        )
        if deleted:
            return True
        current = await asyncio.to_thread(conversation_store.get_detached_card, source_id)
        if current is None:
            return True
        if current.verdict == verdict_dict:
            if await asyncio.to_thread(conversation_store.delete_detached_card, source_id):
                return True
            raw_meta = verdict_dict.get("_meta")
            invalidated_meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
            invalidated_meta["omnigent_c2_invalidated"] = True
            return bool(
                await asyncio.to_thread(
                    conversation_store.update_detached_card,
                    source_id,
                    state="settled",
                    grant_key=None,
                    verdict={**verdict_dict, "action": "decline", "_meta": invalidated_meta},
                    expected_verdict=verdict_dict,
                )
            )
        return False
    except Exception:
        _logger.warning("Could not discard stale C2 grant record", exc_info=True)
        return False


async def _consume_grant_with_expiry(
    session_id: str,
    grant_key: tuple[str, ...],
    conversation_store: ConversationStore,
    *,
    runner_router: RunnerRouter | None = None,
    request_params: Mapping[str, Any] | None = None,
    supports_execution_binding: bool = False,
) -> tuple[ElicitationResult, float] | None:
    """
    Consume a live grant for a re-issued call, durably, returning its deadline.

    The record is dropped before the allow is returned, so a restart can
    never re-arm a grant that was already used; when that fails the call is
    asked again (the record keeps its single use for after a restart).
    The committed deletion is the cutoff; later answers govern the next call.

    :param session_id: Session the incoming call belongs to.
    :param grant_key: Match key of the incoming call.
    :param conversation_store: Store holding the grant's record.
    :returns: ``(verdict, expires_at)``, or ``None`` when no grant matches.
    """
    grant = approval_grants.consume_with_source(session_id, grant_key)
    if grant is None:
        return None
    granted, source_id = grant
    if source_id is not None and server_c2.is_grant_invalidated(session_id, source_id):
        try:
            stale = await asyncio.to_thread(conversation_store.get_detached_card, source_id)
        except Exception:
            stale = None
        if stale is not None and stale.verdict is not None:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, stale.verdict
            )
        return None
    try:
        records = await asyncio.to_thread(conversation_store.list_detached_cards)
    except Exception:
        _logger.warning("Could not verify a consumed grant's record", exc_info=True)
        return None
    record = next((row for row in records if row.elicitation_id == source_id), None)
    same_session = False
    if record is not None:
        if record.session_id == session_id:
            same_session = True
        else:
            try:
                from omnigent.util.uuid import uuid_to_bytes

                same_session = uuid_to_bytes(record.session_id) == uuid_to_bytes(session_id)
            except Exception:
                same_session = False
    if (
        source_id is None
        or record is None
        or not same_session
        or record.state not in {"answered", "settled"}
        or record.grant_key != list(grant_key)
        or record.verdict is None
        or record.verdict.get("action") != "accept"
    ):
        return None
    needs_c2_binding = _is_delegated_c2_file_removal_verdict(
        record.params, record.payload.get("approval_class"), record.verdict
    )
    if _is_invalidated_c2_verdict(record.verdict) or record.expires_at <= time.time():
        if needs_c2_binding:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
        return None
    if needs_c2_binding:
        if not supports_execution_binding:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
            return None
        verdict_meta = (
            record.verdict.get("_meta") if isinstance(record.verdict.get("_meta"), Mapping) else {}
        )
        raw_c2_binding = verdict_meta.get("omnigent_c2_execution_binding")
        expected_binding = C2ExecutionBinding.from_dict(
            raw_c2_binding
            if raw_c2_binding is not None
            else record.payload.get("c2_recoverability_binding")
        )
        if expected_binding is None or runner_router is None:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
            return None
        binding_ok, _mismatch = await server_c2.revalidate_binding(
            session_id,
            request_params if request_params is not None else record.params,
            expected_binding,
            conversation_store,
            runner_router,
        )
        if not binding_ok:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
            return None
        if record.expires_at <= time.time() or server_c2.is_grant_invalidated(
            session_id, source_id
        ):
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
            return None
    # A durable decision is observed after it commits, so the same card's
    # in-memory timestamp can be newer than its own stored grant.
    if any(
        other.elicitation_id != source_id
        and (
            other.session_id == session_id
            or (record is not None and other.session_id == record.session_id)
        )
        and other.grant_key == list(grant_key)
        and stamp > record.verdict.get("answer_stamp", 0)
        for other, stamp, _ in _resolving_answers.values()
    ):
        return None
    delivery_task = _grant_delivery_tasks.get(source_id) if source_id is not None else None
    if delivery_task is not None:
        delivery_task.cancel()
        await asyncio.gather(delivery_task, return_exceptions=True)
    if record.expires_at <= time.time() or (
        needs_c2_binding and server_c2.is_grant_invalidated(session_id, source_id)
    ):
        if needs_c2_binding:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
        return None
    try:
        deleted = await asyncio.to_thread(
            conversation_store.delete_detached_card,
            source_id,
            expected_verdict=record.verdict,
        )
    except Exception:
        # An allowance fails closed: the call is asked again instead.
        _logger.warning("Could not drop a consumed grant's record", exc_info=True)
        if needs_c2_binding:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
        return None
    if not deleted:
        if needs_c2_binding:
            await _discard_stale_c2_grant(
                conversation_store, session_id, grant_key, source_id, record.verdict
            )
        return None
    if record.expires_at <= time.time():
        if needs_c2_binding:
            server_c2.mark_grant_invalidated(session_id, source_id)
        return None
    server_c2.forget_binding(session_id, source_id)
    return granted, float(record.expires_at)


async def _consume_grant(
    session_id: str,
    grant_key: tuple[str, ...],
    conversation_store: ConversationStore,
    *,
    runner_router: RunnerRouter | None = None,
    request_params: Mapping[str, Any] | None = None,
    supports_execution_binding: bool = False,
) -> ElicitationResult | None:
    """Consume a live grant for a re-issued call, returning only its verdict."""
    consumed = await _consume_grant_with_expiry(
        session_id,
        grant_key,
        conversation_store,
        runner_router=runner_router,
        request_params=request_params,
        supports_execution_binding=supports_execution_binding,
    )
    return consumed[0] if consumed is not None else None


async def restore_detached_cards(
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    app_state: State | None = None,
) -> None:
    """
    Reopen what the previous server process owed for its detached cards.

    Server start: a pending card is parked again under its own id for its
    remaining lifetime, an answered verdict is delivered again, and an
    accepted grant is re-armed. An undelivered expired approval becomes a
    lapse notice; other expired records and missing sessions are dropped.
    Covers the active workspace. Returns once every
    re-parked card is published, so observers installed afterwards never
    see a restored card as new.

    :param conversation_store: Store holding the records.
    :param runner_router: Router used to deliver verdicts.
    :param app_state: Host recovery context for restored question cards.
    :returns: None.
    """
    global _last_answer_stamp
    decline_guidance.attach_app_state(app_state)
    cards = await asyncio.to_thread(conversation_store.list_detached_cards)
    _last_answer_stamp = max(
        _last_answer_stamp, *((card.verdict or {}).get("answer_stamp", 0) for card in cards), 0
    )
    published: list[asyncio.Event] = []
    latest: dict[tuple[str, tuple[str, ...]], DetachedCard] = {}
    for card in sorted(
        cards, key=lambda card: ((card.verdict or {}).get("answer_stamp", 0), card.expires_at)
    ):
        if card.grant_key is not None and card.verdict is not None:
            latest[(card.session_id, tuple(card.grant_key))] = card
    legacy_counts = Counter(
        (card.session_id, tuple(card.grant_key), card.expires_at)
        for card in cards
        if card.grant_key is not None
        and card.verdict is not None
        and not card.verdict.get("answer_stamp")
    )
    ambiguous = {
        key
        for key, card in latest.items()
        if not (card.verdict or {}).get("answer_stamp")
        and legacy_counts[(*key, card.expires_at)] > 1
    }
    for session_id, key in ambiguous:
        # Drop the entire ambiguous group atomically; a partial deletion
        # must not turn its last unknown-order survivor into a usable grant.
        while not await _write_card_record(
            conversation_store.delete_detached_grants, session_id, list(key)
        ):
            await asyncio.sleep(_CARD_RETRY_INTERVAL_S)
    for card in cards:
        if decline_guidance.has_intent(card):
            task = asyncio.create_task(
                decline_guidance.deliver(card, conversation_store, runner_router)
            )
            _detached_elicitation_tasks.add(task)
            task.add_done_callback(_detached_elicitation_tasks.discard)
            continue
        if (
            card.grant_key is not None
            and card.verdict is not None
            and (card.session_id, tuple(card.grant_key)) in ambiguous
        ):
            continue
        if (
            card.grant_key is not None
            and card.verdict is not None
            and latest[(card.session_id, tuple(card.grant_key))] != card
        ):
            await _write_card_record(conversation_store.delete_detached_card, card.elicitation_id)
            continue
        remaining = card.expires_at - time.time()
        conv = await asyncio.to_thread(conversation_store.get_conversation, card.session_id)
        if card.kind == "question" and card.state == "pending" and conv is not None:
            from omnigent.server.session_succession import question_was_carried

            if await asyncio.to_thread(
                question_was_carried, conversation_store, conv, card.elicitation_id
            ):
                # The unfinished receipt owns removing the predecessor row.
                continue
            receipt_id = card.payload.get("succession_receipt_id")
            if isinstance(receipt_id, str):
                receipt = await asyncio.to_thread(
                    conversation_store.get_succession_by_id, receipt_id
                )
                if receipt is None or receipt.phase == "void":
                    await _write_card_record(
                        conversation_store.delete_detached_card, card.elicitation_id
                    )
                    continue
                if receipt.phase not in {"cards_closed", "archived", "done"}:
                    continue  # Succession publishes after closing the predecessor.
        if card.kind == "discussion_ask":
            if conv is None or card.state != "pending" or remaining <= 0:
                await _write_card_record(
                    conversation_store.delete_detached_card, card.elicitation_id
                )
                continue
            from omnigent.server.discussions.asks import register_restored_discussion_ask_card

            register_restored_discussion_ask_card(card.elicitation_id, app_state)
            published.append(asyncio.Event())
            _park_detached_card(
                card,
                timeout_s=remaining,
                conversation_store=conversation_store,
                runner_router=runner_router,
                published=published[-1],
                wake_app_state=app_state,
                restored=True,
            )
            continue
        verdict = (
            ElicitationResult.model_validate(card.verdict) if card.verdict is not None else None
        )
        granted = card.grant_key is not None and verdict is not None and verdict.action == "accept"
        recover_question = (
            card.kind == "question"
            and verdict is not None
            and verdict.action == "accept"
            and card.state in {"answered", "settled"}
            and card.delivery_text is not None
        )
        expired_owed_grant = remaining <= 0 and card.state == "answered" and granted
        if (
            remaining <= 0
            and card.state == "answered"
            and not granted
            and not recover_question
            and card.delivery_text
        ):
            blind_decline = (
                card.kind == "approval"
                and verdict is not None
                and verdict.action == "decline"
                and not (verdict.meta or {}).get("omnigent_timeout")
                and await asyncio.to_thread(
                    decline_guidance.detached_decline_is_blind,
                    card,
                    conversation_store,
                    app_state=app_state,
                )
            )
            if not blind_decline:
                await _persist_answer_delivery_notice(
                    card.session_id, card.delivery_text, conversation_store, status="undelivered"
                )
        if (
            conv is not None
            and card.state == "pending"
            and card.kind == "approval"
            and remaining <= 0
        ):
            aid = str(card.payload.get("aid", ""))
            action_label = str(card.payload.get("action", "requested operation"))
            raw_timeout = card.payload.get("timeout_s")
            card_timeout_s = (
                float(raw_timeout) if isinstance(raw_timeout, (int, float)) else 3600.0
            )
            raw_window = card.payload.get("window_label")
            window_label = (
                raw_window
                if isinstance(raw_window, str) and raw_window
                else format_expiry_window(card_timeout_s)
            )
            raw_action = card.payload.get("timeout_action")
            raw_class = card.payload.get("approval_class")
            if (
                raw_action == "approve"
                and raw_class in {"C1", "C2", "C3"}
                and effective_timeout_action_for_card(raw_action, raw_class, card.params)
                == "approve"
                and card.grant_key is not None
            ):
                accept_verdict = ElicitationResult(
                    action="accept",
                    content={"reason": f"Auto-approved on expiry after {window_label}."},
                    _meta={
                        "omnigent_timeout": True,
                        "omnigent_timeout_approved": True,
                        "omnigent_timeout_action": "approve",
                    },
                )
                approved_text = _render_card_verdict("approval", card.payload, accept_verdict)
                grant_ttl_s = min(_APPROVAL_GRANT_TTL_S, max(1.0, card_timeout_s))
                answered_stamp = time.time_ns()
                verdict_payload = {
                    **accept_verdict.model_dump(mode="json"),
                    "answer_stamp": answered_stamp,
                }
                await _persist_approval_timeout_notice(
                    card.session_id,
                    card.elicitation_id,
                    conversation_store,
                    outcome="approved",
                    window_label=window_label,
                )
                if await _write_expired_verdict(
                    conversation_store,
                    card,
                    state="answered",
                    verdict=verdict_payload,
                    delivery_text=approved_text,
                    expires_at=int(time.time() + grant_ttl_s),
                ):
                    approval_grants.put(
                        card.session_id,
                        tuple(card.grant_key),
                        accept_verdict,
                        grant_ttl_s,
                        source_id=card.elicitation_id,
                        answered_at=answered_stamp,
                    )
                    task = asyncio.create_task(
                        _deliver_card_verdict(
                            card,
                            approved_text,
                            granted=True,
                            conversation_store=conversation_store,
                            runner_router=runner_router,
                            wake_app_state=app_state if conv.host_id is not None else None,
                        )
                    )
                    _detached_elicitation_tasks.add(task)
                    task.add_done_callback(_detached_elicitation_tasks.discard)
                continue
            expired_text = _APPROVAL_EXPIRED_DENIED_TEXT.format(
                aid=aid, window=window_label, action=action_label
            )
            await _persist_approval_timeout_notice(
                card.session_id,
                card.elicitation_id,
                conversation_store,
                outcome="denied",
                window_label=window_label,
            )
            if await _write_expired_verdict(
                conversation_store,
                card,
                state="answered",
                grant_key=None,
                verdict={
                    "action": "decline",
                    "content": {"reason": expired_text},
                    "_meta": {"omnigent_timeout": True},
                },
                delivery_text=expired_text,
                expires_at=int(time.time() + _APPROVAL_GRANT_TTL_S),
            ):
                task = asyncio.create_task(
                    _deliver_card_verdict(
                        card,
                        expired_text,
                        granted=False,
                        conversation_store=conversation_store,
                        runner_router=runner_router,
                        wake_app_state=app_state if conv.host_id is not None else None,
                    )
                )
                _detached_elicitation_tasks.add(task)
                task.add_done_callback(_detached_elicitation_tasks.discard)
            continue
        if (
            conv is None
            or (remaining <= 0 and not expired_owed_grant and not recover_question)
            or (card.state == "settled" and not granted and not recover_question)
        ):
            await _write_card_record(conversation_store.delete_detached_card, card.elicitation_id)
            continue
        wake_app_state = app_state if conv.host_id is not None else None
        if _is_invalidated_c2_verdict(card.verdict) or (
            granted
            and _is_delegated_c2_file_removal_verdict(
                card.params, card.payload.get("approval_class"), card.verdict
            )
        ):
            # Invalidate delegated C2 removal grants across restart; never re-arm.
            server_c2.mark_grant_invalidated(card.session_id, card.elicitation_id)
            server_c2.forget_binding(card.session_id, card.elicitation_id)
            await _write_card_record(conversation_store.delete_detached_card, card.elicitation_id)
            continue
        if card.state == "pending":
            if _is_c2_file_removal_params(card.params, card.payload.get("approval_class")):
                server_c2.forget_binding(card.session_id, card.elicitation_id)
            published.append(asyncio.Event())
            _park_detached_card(
                card,
                timeout_s=remaining,
                conversation_store=conversation_store,
                runner_router=runner_router,
                published=published[-1],
                wake_app_state=wake_app_state,
                restored=True,
            )
            continue
        if granted and remaining > 0:
            assert card.grant_key is not None and verdict is not None
            approval_grants.put(
                card.session_id,
                tuple(card.grant_key),
                verdict,
                remaining,
                source_id=card.elicitation_id,
                answered_at=(card.verdict or {}).get("answer_stamp", 0),
            )
        if (card.state == "answered" or recover_question) and card.delivery_text is not None:
            task = asyncio.create_task(
                _deliver_card_verdict(
                    card,
                    card.delivery_text,
                    granted=granted,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    wake_app_state=wake_app_state,
                    app_state=app_state,
                )
            )
            _detached_elicitation_tasks.add(task)
            task.add_done_callback(_detached_elicitation_tasks.discard)
    if published:
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in published)),
            timeout=_RESTORE_PUBLISH_TIMEOUT_S,
        )


def _start_background_delivery(
    session_id: str,
    text: str,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    elicitation_id: str | None = None,
    pending_notice_id: str | None = None,
) -> None:
    """
    Post one system message after the current response, off its path.

    Used by the Codex hook, whose forwarder must relay the JSON-RPC
    result before the pending text steers the model. The task joins the
    detached-elicitation set: it can't be garbage-collected mid-retry,
    and lifespan teardown cancels it.

    :param session_id: Session to deliver into.
    :param text: The ``[System: …]`` message.
    :param conversation_store: Store used to resolve the runner.
    :param runner_router: Router used to resolve the runner.
    :returns: None.
    """
    options: _CardDeliveryOptions = {}
    if pending_notice_id is not None:
        options["pending_notice_id"] = pending_notice_id
    task = asyncio.create_task(
        _deliver_with_retry(
            session_id,
            text,
            conversation_store=conversation_store,
            runner_router=runner_router,
            persist_failure=False,
            **options,
        )
    )
    _detached_elicitation_tasks.add(task)
    task.add_done_callback(_detached_elicitation_tasks.discard)
    if elicitation_id is not None:
        _pending_delivery_tasks[elicitation_id] = task

        def _forget_pending(done: asyncio.Task[bool | None]) -> None:
            if _pending_delivery_tasks.get(elicitation_id) is done:
                _pending_delivery_tasks.pop(elicitation_id, None)

        task.add_done_callback(_forget_pending)


def _permission_decision(
    result: ElicitationResult,
    *,
    is_claude: bool,
    tool_name: str,
    tool_input: Any,
    permission_mode: str | None,
    permission_directories: list[str] | None = None,
    continuation_guidance: str | None = None,
    blind: bool = False,
) -> dict[str, Any]:
    """
    Build Claude Code's PermissionRequest ``decision`` from a web verdict.

    Shared by the blocking path and by a one-shot grant hit, so the
    stored verdict's remember / allow-all-edits / auto-mode choices apply
    identically on a re-issued call. Every updatedInput / updatedPermissions
    branch re-derives eligibility server-side.

    :param result: Web verdict (or the verdict a grant stored).
    :param is_claude: Whether the caller is the Claude-native hook;
        the Kimi / Devin bridges skip Claude's input / permission updates.
    :param tool_name: Gated tool from the payload.
    :param tool_input: Gated tool input from the payload.
    :param permission_mode: Claude's permission mode, or ``None``.
    :returns: The ``hookSpecificOutput.decision`` mapping.
    """
    behavior = "allow" if result.action == "accept" else "deny"
    decision: dict[str, Any] = {"behavior": behavior}
    meta = result.meta or {}
    if is_claude and result.action == "cancel" and meta.get("interrupt") is True:
        decision["interrupt"] = True
    if behavior == "deny":
        raw_content = result.content if isinstance(result.content, dict) else {}
        raw_feedback = raw_content.get("feedback") or raw_content.get("reason")
        feedback = raw_feedback if isinstance(raw_feedback, str) and raw_feedback.strip() else None
        if meta.get("omnigent_timeout") is True:
            if feedback is not None:
                decision["message"] = feedback.strip()
        elif result.action == "cancel":
            if feedback is not None:
                decision["message"] = feedback
        elif meta.get("omnigent_answered_by") is not None or (
            is_claude
            and not blind
            and tool_name != "ExitPlanMode"
            and isinstance(continuation_guidance, str)
            and continuation_guidance.strip()
        ):
            decision["message"] = decline_guidance.format_blocking_denial_message(
                result,
                blind=blind,
                continuation_guidance=continuation_guidance,
            )
        elif feedback is not None and not blind:
            decision["message"] = feedback
    if not is_claude:
        # These bridges consume the verdict without Claude's input/permission updates.
        return decision
    # When the gated tool is AskUserQuestion AND the user accepted
    # with selections, propagate those selections back to Claude
    # via ``decision.updatedInput``. Claude reads
    # ``tool_input.answers`` and skips its TUI picker, returning
    # the supplied selections as the tool result the LLM sees.
    #
    # ``result.content`` is MCP-shaped (a flat ``{[field]: value}``
    # map) — exactly the shape ``tool_input.answers`` expects on
    # AskUserQuestion. Single-select values are strings,
    # multi-select are ``list[str]``; both ride through verbatim.
    if (
        behavior == "allow"
        and tool_name == "AskUserQuestion"
        and isinstance(tool_input, dict)
        and isinstance(result.content, dict)
        and result.content
    ):
        decision["updatedInput"] = {**tool_input, "answers": result.content}
    # ExitPlanMode is a requiresUserInteraction tool: Claude Code coerces a
    # bare PermissionRequest allow back to an interactive prompt unless the
    # decision also carries ``updatedInput``. The plan needs no change, so
    # echo the model's own input verbatim — its presence, not its content,
    # is what lets a web-UI approval proceed without a TUI keystroke.
    if (
        behavior == "allow"
        and tool_name == "ExitPlanMode"
        and isinstance(tool_input, dict)
        and tool_input
    ):
        decision["updatedInput"] = tool_input
    if permission_directories:
        if (
            behavior == "allow"
            and isinstance(result.content, dict)
            and result.content.get("allow_directories") is True
        ):
            decision["updatedPermissions"] = [
                {
                    "type": "addDirectories",
                    "directories": permission_directories,
                    "destination": "session",
                }
            ]
    elif (
        behavior == "allow"
        and isinstance(result.content, dict)
        and result.content.get("allow_auto_mode") is True
        and _allow_auto_mode_eligible(tool_name, permission_mode)
    ):
        decision["updatedPermissions"] = [
            {"type": "setMode", "mode": "auto", "destination": "session"}
        ]
    # "Accept & allow all edits" — the user approved this edit AND
    # asked to auto-accept future edits. Echo a ``setMode`` permission
    # update so Claude Code switches this session into ``acceptEdits``
    # mode, exactly as the native shift+tab toggle does. The
    # ``updatedPermissions`` shape matches the Agent SDK's
    # ``PermissionUpdate`` union (``{type, mode, destination}`` for
    # ``setMode``); ``destination: "session"`` scopes it to this
    # session, so it resets on the next one.
    #
    # Re-check eligibility server-side rather than trusting the
    # client's ``content.allow_all_edits`` flag alone: the flag is
    # only meaningful for the edit-tool / prompting-mode prompts the
    # affordance was offered for. Without this, a client could send
    # the flag on e.g. a Bash prompt and flip the session into
    # ``acceptEdits`` — a mode switch it was never offered.
    elif (
        behavior == "allow"
        and isinstance(result.content, dict)
        and result.content.get("allow_all_edits") is True
        and _allow_all_edits_eligible(tool_name, permission_mode)
    ):
        decision["updatedPermissions"] = [
            {
                "type": "setMode",
                # The plan card's "Yes, and use auto mode" switches the
                # session into Claude's ``auto`` mode; the edit-tool
                # "Accept & allow all edits" keeps the narrower
                # ``acceptEdits`` (auto-approve edits only).
                "mode": "auto" if tool_name == "ExitPlanMode" else "acceptEdits",
                "destination": "session",
            }
        ]
    elif behavior == "allow" and tool_name == "ExitPlanMode":
        # Plan approved WITHOUT auto mode — the card's "Yes,
        # manually approve edits". Pin the session to the prompting
        # ``default`` mode instead of trusting whatever mode
        # Claude's plan-exit restores, so every subsequent edit
        # prompts exactly as the button promised. De-escalation
        # only (most restrictive prompting mode), so no eligibility
        # gate is needed.
        decision["updatedPermissions"] = [
            {"type": "setMode", "mode": "default", "destination": "session"}
        ]
    # "Approve & don't ask again" — the user approved this non-edit
    # tool AND asked to stop prompting for the same scope. Echo an
    # ``addRules`` permission update so Claude Code installs a
    # session-scoped allow rule, exactly as the native TUI's "don't
    # ask again" option does. The shape matches the Agent SDK's
    # ``PermissionUpdate`` union (``addRules``): ``rules`` is a list
    # of ``{toolName, ruleContent?}`` — ``ruleContent`` omitted means
    # the whole tool; ``destination: "session"`` scopes it to this
    # session so it resets on the next one. The claude-native hook
    # forwards this decision verbatim to Claude Code.
    #
    # The host is re-derived server-side from the gated tool's input
    # rather than trusting any client-supplied rule, and gated by the
    # same ``_allow_remember_eligible`` predicate the button was
    # offered under — so a forged ``remember`` flag on an ineligible
    # tool (e.g. an edit tool, which takes the setMode path) can't
    # smuggle in an allow rule.
    elif (
        behavior == "allow"
        and isinstance(result.content, dict)
        and result.content.get("remember") is True
        and _allow_remember_eligible(tool_name, permission_mode)
    ):
        rule: dict[str, Any] = {"toolName": tool_name}
        remember_host = _claude_native_remember_host(tool_name, tool_input)
        if remember_host is not None:
            rule["ruleContent"] = f"domain:{remember_host}"
        decision["updatedPermissions"] = [
            {
                "type": "addRules",
                "rules": [rule],
                "behavior": "allow",
                "destination": "session",
            }
        ]
    return decision


def _permission_hook_response(decision: dict[str, Any], *, is_claude: bool) -> Response:
    """
    Wrap a PermissionRequest ``decision`` in its hook response envelope.

    Claude's contract requires ``hookEventName``; the Kimi / Devin bridges
    consume the verdict without it.

    :param decision: The ``decision`` mapping to return.
    :param is_claude: Whether the caller is the Claude-native hook.
    :returns: The JSON hook response.
    """
    hook_specific_output: dict[str, Any] = {"decision": decision}
    if is_claude:
        hook_specific_output = {
            "hookEventName": "PermissionRequest",
            "decision": decision,
        }
    return Response(
        content=json.dumps({"hookSpecificOutput": hook_specific_output}),
        media_type="application/json",
    )


async def _defer_codex_command_approval(
    codex_request: CodexElicitationRequest,
    *,
    session_id: str,
    cwd: str | None,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    timeout_s: float | None = None,
    timeout_action: str = "deny",
    approval_class: str | None = None,
    card_decision: ResolvedClassDecision | None = None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
    owner_id: str | None = None,
    app_state: State | None = None,
) -> Response:
    """
    Park a Codex command approval detached and decline the request now.

    The immediate response is Codex's usual decline — its model sees the
    fixed "rejected by user". The pending notice is posted in a
    background task after the response so the forwarder relays the
    JSON-RPC result first. The park mints its own id, independent of the
    Codex request id, so the forwarder's native-resolution tracking can
    never resolve it; the web verdict arrives via the detached callback.

    :param codex_request: Parsed command approval request.
    :param session_id: Session the request belongs to.
    :param cwd: Request cwd, or ``None``.
    :param conversation_store: Store used for the ancestor mirror.
    :param runner_router: Router used to deliver the pending notice.
    :returns: The decline response.
    """
    elicitation_id = f"elicit_{secrets.token_hex(16)}"
    aid = "a" + elicitation_id.removeprefix("elicit_")[:6]
    command = getattr(codex_request.params, "command", "")
    if not isinstance(command, str):
        command = ""
    action = _approval_action_label("shell", command)
    grant_key = codex_command_grant_key(codex_request.codex_params.get("command"), cwd)
    lapsed_aid = approval_grants.peek_recently_expired(session_id, grant_key)
    provenance = {
        "origin": "codex-command-approval",
        "tool_name": "shell",
        "tool_input": _bounded_approval_value(codex_request.codex_params),
        "cwd": cwd,
    }
    params = ElicitationRequestParams.model_validate(
        {
            **codex_request.params.model_dump(),
            "async_kind": "approval",
            "approval_ref": aid,
            **provenance,
        }
    )
    advice_plan: AdvicePlan | None = None
    if card_decision is not None:
        advice_plan = await asyncio.to_thread(
            _prepare_hook_card_advice,
            params,
            session_id=session_id,
            decision=card_decision,
            conversation_store=conversation_store,
            is_async=True,
            tool_input=dict(codex_request.codex_params),
        )
    payload = {"aid": aid, "action": action, **provenance}
    params = _strip_c2_recoverability(params)
    if (
        approval_class == "C2"
        and is_file_removal_approval(
            {**params.model_dump(mode="json"), "approval_class": {"code": approval_class}}
        )
        and params.approval_blind is not True
        and (card_decision is None or card_decision.degree != "blind")
    ):
        c2_summary, c2_binding = await server_c2.evaluate_card(
            session_id,
            {**params.model_dump(mode="json"), "approval_class": {"code": approval_class}},
            conversation_store,
            runner_router,
            elicitation_id=elicitation_id,
            ttl_s=float(timeout_s) if timeout_s is not None else _DETACHED_CARD_TTL_S,
        )
        params = params.model_copy(update={"c2_recoverability": c2_summary})
        if c2_binding is not None:
            payload["c2_recoverability_binding"] = c2_binding.to_dict()
    binding = await asyncio.to_thread(
        decline_guidance.prepare_binding,
        session_id,
        params,
        approval_class,
        conversation_store,
        runner_router,
        app_state,
    )
    if binding is not None:
        decline_guidance.attach_app_state(app_state)
        payload["decline_guidance_binding"] = binding
        params = params.model_copy(
            update={
                decline_guidance.CAP_DECLINE_GUIDANCE: True,
                decline_guidance.CAP_DECLINE_GUIDANCE_STRUCTURED: True,
                "decline_guidance_fingerprint": binding["request_fingerprint"],
            }
        )
    await _open_detached_card(
        session_id,
        params,
        elicitation_id=elicitation_id,
        kind="approval",
        payload=payload,
        grant_key=grant_key,
        mirror=True,
        conversation_store=conversation_store,
        runner_router=runner_router,
        timeout_s=timeout_s,
        timeout_action=timeout_action,
        approval_class=approval_class,
    )
    if advice_plan is not None and advice_plan.start_bg_mode != "none":
        start_advice_background_task(
            session_id=session_id,
            elicitation_id=elicitation_id,
            mode=advice_plan.start_bg_mode,
            params=params.model_dump(mode="json"),
            conversation_store=conversation_store,
            prefs_store=user_preferences_store,
            owner_id=owner_id,
            approval_class=approval_class,
            c4_redacted=advice_plan.c4_redacted,
        )
    pending_text = _APPROVAL_PENDING_TEXT.format(
        aid=aid, action=action, provenance=json.dumps(provenance, ensure_ascii=False)
    )
    if lapsed_aid:
        pending_text += f" (Note: prior grant #{lapsed_aid} expired before re-issue.)"
    if (
        advice_plan is not None
        and advice_plan.append_self_prompt
        and (card_decision is None or card_decision.degree != "blind")
    ):
        pending_text += build_self_advice_prompt(
            session_id,
            elicitation_id,
            approval_class=approval_class,
        )
    _start_background_delivery(
        session_id,
        pending_text,
        conversation_store=conversation_store,
        runner_router=runner_router,
        elicitation_id=elicitation_id,
        # Older guidance runners accept background notices but cannot join a
        # pending delivery. Do not add notice-wait capability to their binding.
        pending_notice_id=(binding.get("notice_id") or secrets.token_hex(16)) if binding else None,
    )
    body = codex_request.build_response(ElicitationResult(action="decline"))
    return Response(
        content=json.dumps(body),
        media_type="application/json",
    )


def _legacy_pi_mcp_approval(
    request: Request, conv: Conversation, user_id: str | None, data: dict[str, Any]
) -> _McpPolicyApproval | None:
    """Find the original MCP card for an older Pi bridge's policy hook."""
    call_id = data.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None

    from omnigent.server.mcp_identity import mcp_policy_actor

    actor = mcp_policy_actor(request, conv, user_id) or {}
    identity = (conv.id, data.get("name"), actor.get("run_as"), user_id)
    for pending in (*_pending_policy_ask_writes.values(), *_mcp_policy_refusals.values()):
        approval = pending.mcp_approval
        if (
            approval is None
            or approval.legacy_pi_wait is None
            or approval.permission_call_id != call_id
            or pending.mcp_call_identity != identity
            or pending.reviewed_arguments != data.get("arguments")
        ):
            continue
        return approval
    return None


async def _wait_for_legacy_pi_mcp_verdict(approval: _McpPolicyApproval) -> Response:
    assert approval.legacy_pi_wait is not None
    deadline, ready = approval.legacy_pi_wait
    remaining = deadline - time.monotonic()
    if not ready.is_set() and remaining > 0:
        try:
            # Bound each HTTP hold so an abandoned hook cannot park for the whole deadline.
            await asyncio.wait_for(ready.wait(), timeout=min(remaining, 45))
        except TimeoutError:
            if time.monotonic() < deadline:
                return Response(
                    content=json.dumps({"result": "POLICY_ACTION_ASK"}),
                    media_type="application/json",
                    status_code=503,
                )
    accepted = approval.verdict is not None and approval.verdict.action == "accept"
    return Response(
        content=json.dumps(
            {"result": "POLICY_ACTION_ALLOW" if accepted else "POLICY_ACTION_DENY"}
        ),
        media_type="application/json",
    )


def register_hooks_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
    project_store: Any | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
) -> None:
    """Register the hooks routes on router."""

    async def _approval_timeout_for_session(session_id: str) -> ApprovalTimeout:
        """
        Read the session owner's approval-timeout setting off the loop.

        :param session_id: Session whose owner's setting applies.
        :returns: The owner's resolved setting, or the defaults when the
            owner or the preferences store is unavailable.
        """
        from omnigent.server.routes import sessions as _sf

        owner = await asyncio.to_thread(
            _approval_timeout_owner,
            session_id,
            auth_provider=auth_provider,
            permission_store=permission_store,
        )
        return await asyncio.to_thread(
            _sf.read_approval_timeout,
            user_preferences_store,
            owner,
        )

    async def _resolve_hook_card_decision(
        session_id: str,
        approval_class: ApprovalClass | None,
        *,
        prefs_store: SqlAlchemyUserPreferencesStore | None = None,
        params: Mapping[str, Any] | None = None,
        tool_name: str | None = None,
        tool_input: Mapping[str, Any] | None = None,
    ) -> tuple[ResolvedClassDecision | None, ApprovalTimeout]:
        """Resolve effective approval card policy + legacy test monkeypatch compatibility."""
        from omnigent.server.routes import sessions as _sf
        from omnigent.server.user_preferences_store import (
            read_approval_timeout as _real_read_approval_timeout,
        )

        effective_prefs = prefs_store if prefs_store is not None else user_preferences_store
        legacy_override = _sf.read_approval_timeout is not _real_read_approval_timeout
        if approval_class is None:
            legacy = await _approval_timeout_for_session(session_id)
            return None, legacy

        def _load() -> tuple[ResolvedClassDecision, ApprovalTimeout]:
            policy, session_mode, owner_id = resolve_session_approval_policy(
                session_id,
                conversation_store=conversation_store,
                permission_store=permission_store,
                auth_provider=auth_provider,
                user_preferences_store=effective_prefs,
                project_store=project_store,
            )
            decision = resolve_class_decision(
                policy,
                approval_class,
                session_mode=session_mode,
                params=params,
                tool_name=tool_name,
                tool_input=tool_input,
            )
            clamped_timeout = effective_timeout_action_for_card(
                decision.timeout_action,
                decision.approval_class,
                params,
                tool_name=tool_name,
                tool_input=tool_input,
            )
            if clamped_timeout != decision.timeout_action and clamped_timeout in {
                "deny",
                "keep_waiting",
                "approve",
            }:
                decision = replace(decision, timeout_action=clamped_timeout)  # type: ignore[arg-type]
            if legacy_override:
                legacy_owner = (
                    _approval_timeout_owner(
                        session_id,
                        auth_provider=auth_provider,
                        permission_store=permission_store,
                    )
                    or owner_id
                )
                patched = _sf.read_approval_timeout(effective_prefs, legacy_owner)
                decision = replace(
                    decision,
                    timeout_s=float(patched.timeout_s),
                    stop_turn=bool(patched.stop_turn),
                    async_approvals=bool(patched.async_approvals),
                )
            rounded_s = round(decision.timeout_s)
            legacy_view = ApprovalTimeout(
                timeout_s=rounded_s if not legacy_override else (rounded_s or 1),
                stop_turn=decision.stop_turn,
                async_approvals=decision.async_approvals,
            )
            return decision, legacy_view

        return await asyncio.to_thread(_load)

    # ── POST /sessions/{session_id}/async-questions ─

    @router.post(
        "/sessions/{session_id}/async-questions",
        # Runner tool → server route — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def post_async_questions(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Post a non-blocking question card to a session's own stream.

        The ``ask_user_async`` runner tool POSTs here. The card is
        published on ``session_id`` only (never mirrored to ancestors),
        validated shape-only — a non-empty ``questions`` list, each with a
        non-empty string ``question`` and well-formed optional fields — and
        parked with no HTTP request attached, so the caller returns at once
        and the user's answer arrives later as a system user message.

        :param request: FastAPI request carrying ``{questions, context?}``.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: ``200`` with ``{elicitation_id, qid}``.
        :raises OmnigentError: 400 on a shape violation, 404 if the
            session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in async-questions body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "async-questions body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        questions_raw = payload.get("questions")
        if not isinstance(questions_raw, list) or not questions_raw:
            raise OmnigentError(
                "async-questions body requires a non-empty 'questions' list.",
                code=ErrorCode.INVALID_INPUT,
            )
        questions: list[dict[str, Any]] = []
        for index, entry in enumerate(questions_raw):
            if not isinstance(entry, dict):
                raise OmnigentError(
                    f"questions[{index}] must be an object.",
                    code=ErrorCode.INVALID_INPUT,
                )
            question_text = entry.get("question")
            if not isinstance(question_text, str) or not question_text:
                raise OmnigentError(
                    f"questions[{index}].question must be a non-empty string.",
                    code=ErrorCode.INVALID_INPUT,
                )
            header = entry.get("header")
            if header is not None and not isinstance(header, str):
                raise OmnigentError(
                    f"questions[{index}].header must be a string when present.",
                    code=ErrorCode.INVALID_INPUT,
                )
            multi_select = entry.get("multiSelect")
            if multi_select is not None and not isinstance(multi_select, bool):
                raise OmnigentError(
                    f"questions[{index}].multiSelect must be a boolean when present.",
                    code=ErrorCode.INVALID_INPUT,
                )
            questions.append(
                {
                    "question": question_text,
                    "header": header or "",
                    "options": _normalize_async_question_options(entry.get("options"), index),
                    "multiSelect": multi_select is True,
                }
            )
        context = payload.get("context")
        if context is not None and not isinstance(context, str):
            raise OmnigentError(
                "async-questions 'context' must be a string when present.",
                code=ErrorCode.INVALID_INPUT,
            )
        raw_plan_step = payload.get("plan_step")
        norm_step: str | None = None
        if raw_plan_step is not None:
            if not isinstance(raw_plan_step, str):
                raise OmnigentError(
                    "async-questions 'plan_step' must be a string when present.",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                norm_step = normalize_step_id(raw_plan_step)
            except InvalidJournalEntryError as exc:
                raise OmnigentError(f"invalid_entry: {exc}", code=ErrorCode.INVALID_INPUT) from exc
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        canonical_session_id = conv.id
        if norm_step is not None:
            journal_store = open_journal_store(conversation_store)
            if journal_store is None:
                raise OmnigentError(
                    "invalid_entry: session journals are unavailable",
                    code=ErrorCode.INVALID_INPUT,
                )
            current_plan = await asyncio.to_thread(
                journal_store.current_plan, canonical_session_id
            )
            if current_plan is None or is_cleared_plan(current_plan.content):
                raise OmnigentError(
                    "invalid_entry: the session has no plan; write one first",
                    code=ErrorCode.INVALID_INPUT,
                )
            if not any(
                item.get("id") == norm_step for item in current_plan.content.get("steps", [])
            ):
                raise OmnigentError(
                    f"invalid_entry: step {norm_step!r} isn't in the current plan",
                    code=ErrorCode.INVALID_INPUT,
                )
        raw_idempotency_key = request.headers.get("Idempotency-Key")
        existing_card: DetachedCard | None = None
        idem_prefix = "omnigent.aq_idem"
        idem_stale_s = 30
        idem_label_key: str | None = None
        idem_pending_raw: str | None = None
        idem_done_raw: str | None = None
        reserved_here = False
        should_open_card = True

        if raw_idempotency_key is not None:
            idempotency_key = raw_idempotency_key.strip()
            if not 1 <= len(idempotency_key) <= 128:
                raise OmnigentError(
                    "Idempotency-Key header must be 1 to 128 characters.",
                    code=ErrorCode.INVALID_INPUT,
                )
            digest = hashlib.sha256(
                f"{canonical_session_id}:{idempotency_key}".encode()
            ).hexdigest()
            idem_slot = digest[:16]
            idem_label_key = f"{idem_prefix}.{idem_slot}"
            elicitation_id = f"elicit_{digest[:32]}"
            qid = "q" + digest[:6]
            req_hash = hashlib.sha256(
                json.dumps(
                    {
                        "questions": questions,
                        "context": context or None,
                        "plan_step": norm_step,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()[:32]
            idem_done_raw = json.dumps(
                {
                    "e": elicitation_id,
                    "q": qid,
                    "h": req_hash,
                    "s": norm_step,
                    "ok": 1,
                    "at": int(time.time()),
                },
                separators=(",", ":"),
            )
            for attempt in range(2):
                # Include a per-attempt nonce so same-second concurrent callers cannot match.
                idem_pending_raw = json.dumps(
                    {
                        "e": elicitation_id,
                        "q": qid,
                        "h": req_hash,
                        "s": norm_step,
                        "ok": 0,
                        "at": int(time.time()),
                        "r": secrets.token_hex(8),
                    },
                    separators=(",", ":"),
                )
                stored_raw = await asyncio.to_thread(
                    conversation_store.insert_label_if_absent,
                    canonical_session_id,
                    idem_label_key,
                    idem_pending_raw,
                )
                if stored_raw == idem_pending_raw:
                    reserved_here = True
                    existing_card = await asyncio.to_thread(
                        conversation_store.get_detached_card, elicitation_id
                    )
                    if (
                        existing_card is not None
                        and existing_card.session_id != canonical_session_id
                    ):
                        await asyncio.to_thread(
                            conversation_store.compare_and_set_label,
                            canonical_session_id,
                            idem_label_key,
                            idem_pending_raw,
                            None,
                        )
                        raise OmnigentError(
                            "Idempotency-Key is already used by another session.",
                            code=ErrorCode.CONFLICT,
                        )
                    should_open_card = existing_card is None
                    break
                try:
                    existing_rec = json.loads(stored_raw)
                except (ValueError, TypeError):
                    existing_rec = {}
                if (
                    not isinstance(existing_rec, dict)
                    or existing_rec.get("h") != req_hash
                    or existing_rec.get("s") != norm_step
                ):
                    raise OmnigentError(
                        "Idempotency-Key was already used with a different payload or plan_step.",
                        code=ErrorCode.CONFLICT,
                    )
                stored_eid = existing_rec.get("e")
                stored_qid = existing_rec.get("q")
                if isinstance(stored_eid, str) and stored_eid:
                    elicitation_id = stored_eid
                if isinstance(stored_qid, str) and stored_qid:
                    qid = stored_qid
                idem_done_raw = json.dumps(
                    {
                        "e": elicitation_id,
                        "q": qid,
                        "h": req_hash,
                        "s": norm_step,
                        "ok": 1,
                        "at": (
                            existing_rec["at"]
                            if type(existing_rec.get("at")) is int
                            else int(time.time())
                        ),
                    },
                    separators=(",", ":"),
                )
                if existing_rec.get("ok") == 1:
                    should_open_card = False
                    break
                latest_raw = stored_raw
                latest_rec = existing_rec
                confirmed = False
                retry_reserve = False
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    refreshed_conv = await asyncio.to_thread(
                        conversation_store.get_conversation, canonical_session_id
                    )
                    cur_raw = (
                        refreshed_conv.labels.get(idem_label_key)
                        if refreshed_conv is not None
                        else None
                    )
                    if cur_raw is None:
                        retry_reserve = attempt == 0
                        break
                    latest_raw = cur_raw
                    try:
                        parsed = json.loads(cur_raw)
                    except (ValueError, TypeError):
                        parsed = {}
                    if isinstance(parsed, dict):
                        latest_rec = parsed
                        if parsed.get("ok") == 1:
                            confirmed = True
                            break
                    card_now = await asyncio.to_thread(
                        conversation_store.get_detached_card, elicitation_id
                    )
                    if card_now is not None and card_now.session_id == canonical_session_id:
                        await asyncio.to_thread(
                            conversation_store.compare_and_set_label,
                            canonical_session_id,
                            idem_label_key,
                            cur_raw,
                            idem_done_raw,
                        )
                        confirmed = True
                        break
                if retry_reserve:
                    continue
                if confirmed:
                    should_open_card = False
                    break
                # Check once more before refusing or taking over a stale reservation.
                card_now = await asyncio.to_thread(
                    conversation_store.get_detached_card, elicitation_id
                )
                if card_now is not None and card_now.session_id == canonical_session_id:
                    await asyncio.to_thread(
                        conversation_store.compare_and_set_label,
                        canonical_session_id,
                        idem_label_key,
                        latest_raw,
                        idem_done_raw,
                    )
                    should_open_card = False
                    break
                if card_now is not None:
                    raise OmnigentError(
                        "Idempotency-Key is already used by another session.",
                        code=ErrorCode.CONFLICT,
                    )
                reserved_at = latest_rec.get("at") if isinstance(latest_rec, dict) else None
                if type(reserved_at) is int and int(time.time()) - reserved_at >= idem_stale_s:
                    fresh_pending_raw = json.dumps(
                        {
                            "e": elicitation_id,
                            "q": qid,
                            "h": req_hash,
                            "s": norm_step,
                            "ok": 0,
                            "at": int(time.time()),
                            "r": secrets.token_hex(8),
                        },
                        separators=(",", ":"),
                    )
                    if await asyncio.to_thread(
                        conversation_store.compare_and_set_label,
                        canonical_session_id,
                        idem_label_key,
                        latest_raw,
                        fresh_pending_raw,
                    ):
                        idem_pending_raw = fresh_pending_raw
                        reserved_here = True
                        should_open_card = True
                        break
                raise OmnigentError(
                    "Idempotent async question request is still in progress; retry shortly.",
                    code=ErrorCode.CONFLICT,
                )
            else:
                raise OmnigentError(
                    "Idempotent async question request is still in progress; retry shortly.",
                    code=ErrorCode.CONFLICT,
                )
        else:
            elicitation_id = f"elicit_{secrets.token_hex(16)}"
            qid = "q" + elicitation_id.removeprefix("elicit_")[:6]
        if should_open_card:
            harness = await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
            )
            native_agent = native_coding_agent_for_harness(harness) or (
                native_coding_agent_for_wrapper_label(conv.labels.get("omnigent.wrapper"))
            )
            asking_name = (
                native_agent.display_name
                if native_agent is not None
                else harness_display_name(harness) or "Agent"
            )
            vendor = (
                _NATIVE_POLICY_VENDORS.get(native_agent.key, native_agent.key)
                if native_agent is not None
                else "omnigent"
            )
            extras: dict[str, Any] = {
                "ask_user_question": {"questions": questions},
                "async_kind": "question",
            }
            if context:
                extras["context"] = context
            if norm_step is not None:
                extras["journal_step"] = norm_step
            params = ElicitationRequestParams(
                mode="form",
                message=f"{asking_name} has questions",
                requestedSchema=None,
                url=None,
                phase="async_question",
                policy_name=f"{vendor}_async_question",
                **extras,
            )
            # Question cards stay in their own session: no ancestor mirror.
            try:
                await _open_detached_card(
                    canonical_session_id,
                    params,
                    elicitation_id=elicitation_id,
                    kind="question",
                    payload={"questions": questions, "qid": qid},
                    grant_key=None,
                    mirror=False,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    wake_app_state=request.app.state if conv.host_id is not None else None,
                )
            except Exception:
                if (
                    idem_label_key is not None
                    and idem_pending_raw is not None
                    and await asyncio.to_thread(
                        conversation_store.get_detached_card, elicitation_id
                    )
                    is None
                ):
                    await asyncio.to_thread(
                        conversation_store.compare_and_set_label,
                        canonical_session_id,
                        idem_label_key,
                        idem_pending_raw,
                        None,
                    )
                raise
        if (
            idem_label_key is not None
            and idem_pending_raw is not None
            and idem_done_raw is not None
            and reserved_here
        ):
            await asyncio.to_thread(
                conversation_store.compare_and_set_label,
                canonical_session_id,
                idem_label_key,
                idem_pending_raw,
                idem_done_raw,
            )
        response_body: dict[str, Any] = {"elicitation_id": elicitation_id, "qid": qid}
        if norm_step is not None:
            try:
                await append_user_card_dispatch(
                    conversation_store,
                    conv,
                    step=norm_step,
                    elicitation_id=elicitation_id,
                    qid=qid,
                    user_id=user_id,
                )
            except Exception as exc:
                _logger.warning(
                    "Could not link async question %s to plan step %s in %s",
                    elicitation_id,
                    norm_step,
                    canonical_session_id,
                    exc_info=True,
                )
                response_body["plan_step_linked"] = False
                response_body["plan_step_link_warning"] = str(exc)
            else:
                response_body["plan_step_linked"] = True
        return Response(
            content=json.dumps(response_body),
            media_type="application/json",
        )

    @router.post(
        "/sessions/{session_id}/hooks/permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def claude_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Claude Code ``PermissionRequest`` HTTP hook endpoint, also used by Kimi and Devin.

        Kimi and Devin identify callbacks with namespaced elicitation ids. Reject a
        callback targeting a different known native harness before publishing
        a card; legacy sessions without native metadata retain compatibility.

        Receives Claude Code's PermissionRequest hook payload (tool
        name + input the user would otherwise see a TUI prompt for).
        With the owner's async-approvals setting off, it publishes a
        ``response.elicitation_request`` SSE event on the session stream
        so the web UI's :file:`ApprovalCard` renders inline and
        long-polls until the verdict arrives via the session ``approval``
        event path. With it on, an eligible Claude-native call is parked
        detached and answered at once with a deny and the pending notice:
        the model re-issues the call later, and a one-shot grant approves
        it without a second card. A live grant short-circuits both.

        Response shape follows Claude Code's PermissionRequest hook
        contract: ``hookSpecificOutput.decision.behavior`` is
        ``"allow"`` or ``"deny"``. On timeout the endpoint returns
        ``200`` with an empty body — Claude Code treats that as
        "defer to the TUI prompt", which matches the wrapper's
        fail-ask contract (UI unreachable / unattended → fall back
        to terminal-side approval).

        Auth: standard session ACL — the wrapper's outbound headers
        (``ap_auth_headers`` in :func:`build_hook_settings`) carry
        the same Bearer token used for every other Omnigent request. For
        local-server mode (no auth provider), unauth'd calls are
        allowed.

        :param request: FastAPI request — body is Claude Code's
            PermissionRequest payload as JSON.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: Claude PermissionRequest hookSpecificOutput JSON,
            or ``200`` with empty body on timeout (fail-ask).
        :raises OmnigentError: 404 if the session doesn't exist,
            400 if the body fails JSON parse or is missing ``tool_name``,
            409 if the callback targets a different native harness.
        """
        from omnigent.server.routes import sessions as _sf

        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in PermissionRequest hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "PermissionRequest hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        tool_name = payload.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name:
            raise OmnigentError(
                "PermissionRequest hook body must include a non-empty 'tool_name' string.",
                code=ErrorCode.INVALID_INPUT,
            )
        tool_input = payload.get("tool_input")
        if tool_input is not None and not isinstance(tool_input, dict):
            raise OmnigentError(
                "PermissionRequest hook body 'tool_input' must be an object when present.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Claude Code's PermissionRequest payload carries no
        # ``tool_use_id`` (verified against a real payload — the field
        # is absent, not merely unstable; the id is only minted when the
        # tool call is emitted, AFTER this permission check). And newer
        # builds can write the transcript ``function_call`` (tool_use)
        # before this hook returns — so neither can correlate/resolve the
        # parked request. The parked wait ends on one of three signals: an
        # explicit web verdict, hook disconnect, or the mirrored
        # ``function_call_output`` (tool_result) for this gated tool,
        # which — unlike the tool_use — is written only AFTER the
        # prompt was answered in the TUI. We pass ``tool_name`` /
        # ``tool_input`` below so that result can be correlated back to
        # THIS prompt (see _signal_terminal_resolved_harness_elicitation).
        cwd = payload.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            cwd = None
        permission_mode = payload.get("permission_mode")
        if permission_mode is not None and not isinstance(permission_mode, str):
            permission_mode = None
        permission_suggestions = payload.get("permission_suggestions")
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
        )
        native_agent = native_coding_agent_for_harness(harness) or (
            native_coding_agent_for_wrapper_label(conv.labels.get("omnigent.wrapper"))
        )
        # The vendor decides whether the timeout-setting read below applies,
        # and it is legible from the raw client id without claiming ownership.
        # The claim itself must yield nothing before the wait registers it,
        # or two concurrent hooks can both pass the ownership check (see the
        # concurrency test): read the raw id here, claim it just before the
        # wait, and let the checked helper reject malformed/foreign ids there.
        raw_elicitation_id = payload.get("_omnigent_elicitation_id")
        hook_vendor = "claude"
        if isinstance(raw_elicitation_id, str):
            for vendor in ("kimi", "devin"):
                if raw_elicitation_id.startswith(f"elicit_{vendor}_"):
                    hook_vendor = vendor
                    break
        elif native_agent is not None and native_agent.key == "devin":
            # Older Devin hooks send no id; retain their session-derived identity.
            hook_vendor = "devin"
        hook_harness = f"{hook_vendor}-native"
        hook_label = hook_vendor.capitalize()
        is_claude = hook_vendor == "claude"
        # Legacy sessions may lack native metadata; a known native session must match.
        if native_agent is not None and native_agent.harness != hook_harness:
            raise OmnigentError(
                f"{hook_label} permission hook does not match the session's "
                f"{native_agent.display_name} harness.",
                code=ErrorCode.CONFLICT,
            )
        if browser_approval_unavailable_for_tool(auth_provider, tool_name, tool_input):
            return _permission_hook_response(
                {"behavior": "deny", "message": BROWSER_APPROVAL_UNAVAILABLE_REASON},
                is_claude=is_claude,
            )
        # Deferral applies to the Claude-native hook only: Kimi / Devin
        # drop the deny message, so those bridges keep blocking.
        prelim_approval_class = classify_approval_class(
            {
                "phase": "pre_tool_use",
                "policy_name": f"{hook_vendor}_native_permission",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "cwd": cwd,
            },
            tool_name=tool_name,
            tool_input=tool_input if isinstance(tool_input, dict) else None,
            cwd=cwd,
        )
        card_decision: ResolvedClassDecision | None = None
        approval_timeout: ApprovalTimeout | None = None
        if is_claude or prelim_approval_class is not None:
            card_decision, approval_timeout = await _resolve_hook_card_decision(
                session_id,
                prelim_approval_class,
                params={
                    "phase": "pre_tool_use",
                    "policy_name": f"{hook_vendor}_native_permission",
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                    "cwd": cwd,
                },
                tool_name=tool_name,
                tool_input=tool_input if isinstance(tool_input, Mapping) else None,
            )
        # Validate early before grant consumption; registration enforces ownership atomically.
        elicitation_id = _client_supplied_hook_elicitation_id(payload, session_id)
        # A re-issued call the user already granted runs without a second
        # card; consume before anything is built or published. The decision
        # comes from the stored verdict, so remember / allow-all-edits /
        # auto-mode chosen on the deferred card still apply.
        permission_directories = (
            _claude_native_permission_directories(payload.get("permission_suggestions"))
            if is_claude
            else None
        )
        grant_key = claude_grant_key(tool_name, tool_input, cwd)
        if permission_directories:
            grant_key += ("permission_directories", json.dumps(permission_directories))
        # No await before registration unless a grant hits (then nothing registers).
        granted = await _consume_grant(session_id, grant_key, conversation_store)
        if granted is not None:
            decision = _permission_decision(
                granted,
                is_claude=is_claude,
                tool_name=tool_name,
                tool_input=tool_input,
                permission_mode=permission_mode,
                permission_directories=permission_directories,
            )
            return _permission_hook_response(decision, is_claude=is_claude)
        # Deferred approval: eligible when the setting is on and the tool is
        # an action. AskUserQuestion / ExitPlanMode need ``updatedInput`` on
        # the verdict and user-only C5 tools must stay blocking.
        deferrable = (
            is_claude
            and approval_timeout is not None
            and approval_timeout.async_approvals
            and tool_name not in _DEFERRED_APPROVAL_EXCLUDED_TOOLS
            and tool_name.removeprefix("mcp__omnigent__") not in USER_ONLY_TOOLS
        )
        deferred_elicitation_id: str | None = None
        deferred_aid: str | None = None
        if deferrable:
            deferred_elicitation_id = f"elicit_{secrets.token_hex(16)}"
            deferred_aid = "a" + deferred_elicitation_id.removeprefix("elicit_")[:6]

        try:
            preview_str = json.dumps(tool_input or {}, ensure_ascii=False)
        except (TypeError, ValueError):
            preview_str = repr(tool_input)
        preview_str = preview_str[:1024]

        # ``extra="allow"`` on ElicitationRequestParams permits
        # extra keyword arguments to ride alongside the MCP
        # standard fields. Use it for Claude-native display and
        # correlation hints rather than minting AP-specific fields
        # on the model; strict MCP clients can ignore unknown fields
        # while AP's UI consumes them.
        # ``tool_name`` rides along so the UI can render the
        # permission card with the gated tool name and distinguish
        # simultaneous prompts from different tools.
        extras: dict[str, Any] = {"tool_name": tool_name}
        # Only Claude's PermissionRequest contract can end the turn from the
        # deny itself (``decision.interrupt``); the web offers its abort
        # control only where this is stamped. A deferred card never offers
        # it: the deny is the deferral itself, not a turn stop.
        if is_claude and not deferrable:
            extras["interruptible"] = True
        if permission_directories:
            extras["permission_directories"] = permission_directories
        if cwd is not None:
            extras["cwd"] = cwd
        if permission_mode is not None:
            extras["permission_mode"] = permission_mode
        if (
            is_claude
            and not permission_directories
            and _allow_auto_mode_eligible(tool_name, permission_mode)
        ):
            extras["allow_auto_mode"] = True
        # Edit tools → "Accept & allow all edits" (switches the session to
        # acceptEdits via setMode). Stamped only for edit-tool prompts
        # under a still-prompting mode — see _allow_all_edits_eligible.
        # The verdict site re-checks the same predicate before honoring it.
        if (
            is_claude
            and not permission_directories
            and _allow_all_edits_eligible(tool_name, permission_mode)
        ):
            extras["allow_all_edits"] = True
        # Non-edit eligible tools → "don't ask again" (installs a
        # session-scoped allow rule via addRules). Stamped only when the
        # affordance applies — see _allow_remember_eligible.
        # ``remember_scope`` carries the gated tool and, for WebFetch, the
        # request host so the UI can label the button ("… for github.com"
        # vs "… for WebFetch"); the verdict site re-derives the same scope
        # before honoring the flag, never trusting a client-supplied rule.
        if (
            is_claude
            and not permission_directories
            and _allow_remember_eligible(tool_name, permission_mode)
        ):
            remember_scope: dict[str, Any] = {"tool": tool_name}
            remember_host = _claude_native_remember_host(tool_name, tool_input)
            if remember_host is not None:
                remember_scope["host"] = remember_host
            extras["remember_scope"] = remember_scope
        # When Claude's built-in AskUserQuestion tool is the one
        # needing permission, the PermissionRequest payload
        # already carries the full questions + options structure
        # in ``tool_input``. Surface it as a structured extra so
        # the UI can render an interactive form WITHOUT having to
        # parse the (truncated) ``content_preview`` JSON blob.
        # ``content_preview`` keeps its 1024-char cap for the
        # binary-card fallback; the structured field is the
        # authoritative source the UI consumes when present.
        if is_claude and tool_name == "AskUserQuestion":
            ask_payload = _structured_ask_user_question(tool_input)
            if ask_payload is not None:
                extras["ask_user_question"] = ask_payload
        # When the gated tool is ExitPlanMode, ride the full
        # ``tool_input`` through verbatim so the UI can render a
        # dedicated plan-review card. ``content_preview`` is
        # hard-capped at 1024 chars — real plans blow well past it —
        # and the input's shape varies across Claude Code builds
        # (``plan`` markdown, ``allowedPrompts``, ...), so no field
        # filtering: every field the hook carried natively reaches
        # the UI. An empty/absent input stamps nothing, leaving the
        # binary-card fallback.
        if (
            is_claude
            and tool_name == "ExitPlanMode"
            and isinstance(tool_input, dict)
            and tool_input
        ):
            extras["exit_plan_mode"] = tool_input
        # The full Bash command rides along so the parent's wake notice can
        # name the exact action instead of the truncated content_preview.
        # Codex already stamps the same ``command`` extra on its cards.
        if tool_name == "Bash" and isinstance(tool_input, dict):
            command = tool_input.get("command")
            if isinstance(command, str) and command:
                extras["command"] = command
        deferred_action = ""
        provenance: dict[str, Any] = {}
        if deferrable:
            assert deferred_aid is not None
            extras["async_kind"] = "approval"
            extras["approval_ref"] = deferred_aid
            deferred_action = _approval_action_label(tool_name, preview_str)
            provenance = {
                "origin": (
                    "omnigent-policy-unavailable"
                    if payload.get("_omnigent_approval_origin") == "omnigent-policy-unavailable"
                    else "claude-permission-prompt"
                ),
                "permission_mode": permission_mode,
                "permission_suggestions": _bounded_approval_value(permission_suggestions, 4096),
                "tool_name": tool_name,
                "tool_input": _bounded_approval_value(tool_input),
                "cwd": cwd,
            }
            extras.update(provenance)
        # The full input lets the UI show an edit as a diff; content_preview is truncated.
        if (
            is_claude
            and tool_name in _CLAUDE_NATIVE_EDIT_TOOLS
            and isinstance(tool_input, dict)
            and tool_input
        ):
            extras["file_edit"] = {"tool_name": tool_name, "tool_input": tool_input}
        asking_name = native_agent.display_name if native_agent is not None else hook_label
        asking_vendor = (
            _NATIVE_POLICY_VENDORS.get(native_agent.key, native_agent.key)
            if native_agent is not None
            else hook_vendor
        )
        params = ElicitationRequestParams(
            mode="form",
            message=f"{asking_name} wants to call **{tool_name}**",
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name=f"{asking_vendor}_native_permission",
            content_preview=f"{tool_name}({preview_str})",
            **extras,
        )
        if deferrable:
            assert deferred_elicitation_id is not None and deferred_aid is not None
            advice_plan: AdvicePlan | None = None
            if card_decision is not None:
                advice_plan = await asyncio.to_thread(
                    _prepare_hook_card_advice,
                    params,
                    session_id=session_id,
                    decision=card_decision,
                    conversation_store=conversation_store,
                    is_async=True,
                    tool_input=tool_input if isinstance(tool_input, dict) else None,
                )
            lapsed_aid = approval_grants.peek_recently_expired(session_id, grant_key)
            # Mirrored to ancestors so a parent page can answer the child's
            # approval; ``tool_name`` / ``tool_input`` stay unset because the
            # tool never ran, so no terminal result can resolve the park.
            await _open_detached_card(
                session_id,
                params,
                elicitation_id=deferred_elicitation_id,
                kind="approval",
                payload={"aid": deferred_aid, "action": deferred_action, **provenance},
                grant_key=grant_key,
                mirror=True,
                conversation_store=conversation_store,
                runner_router=runner_router,
                timeout_s=(
                    card_decision.timeout_s
                    if card_decision is not None
                    else float(approval_timeout.timeout_s)
                    if approval_timeout is not None
                    else None
                ),
                timeout_action=(
                    card_decision.timeout_action if card_decision is not None else "deny"
                ),
                approval_class=(
                    card_decision.approval_class
                    if card_decision is not None
                    else prelim_approval_class
                ),
            )
            if advice_plan is not None and advice_plan.start_bg_mode != "none":
                start_advice_background_task(
                    session_id=session_id,
                    elicitation_id=deferred_elicitation_id,
                    mode=advice_plan.start_bg_mode,
                    params=params.model_dump(mode="json"),
                    conversation_store=conversation_store,
                    prefs_store=user_preferences_store,
                    owner_id=await asyncio.to_thread(
                        _approval_timeout_owner,
                        session_id,
                        auth_provider=auth_provider,
                        permission_store=permission_store,
                    ),
                    approval_class=(
                        card_decision.approval_class
                        if card_decision is not None
                        else prelim_approval_class
                    ),
                    c4_redacted=advice_plan.c4_redacted,
                )
            pending_msg = _APPROVAL_PENDING_TEXT.format(
                aid=deferred_aid,
                action=deferred_action,
                provenance=json.dumps(provenance, ensure_ascii=False),
            )
            if lapsed_aid:
                pending_msg += f" (Note: prior grant #{lapsed_aid} expired before re-issue.)"
            if (
                advice_plan is not None
                and advice_plan.append_self_prompt
                and (card_decision is None or card_decision.degree != "blind")
            ):
                pending_msg += build_self_advice_prompt(
                    session_id,
                    deferred_elicitation_id,
                    approval_class=(
                        card_decision.approval_class
                        if card_decision is not None
                        else prelim_approval_class
                    ),
                )
            return _permission_hook_response(
                {
                    "behavior": "deny",
                    "message": pending_msg,
                },
                is_claude=is_claude,
            )
        timeout_policy: HarnessTimeoutPolicy | None = None
        if card_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                params,
                session_id=session_id,
                decision=card_decision,
                conversation_store=conversation_store,
                is_async=False,
                tool_input=tool_input if isinstance(tool_input, dict) else None,
            )
            effective_timeout_s = min(
                card_decision.timeout_s, _sf._CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S
            )
            timeout_policy = HarnessTimeoutPolicy(
                timeout_s=effective_timeout_s,
                stop=(_claude_timeout_stop if (is_claude and card_decision.stop_turn) else None),
                timeout_action=card_decision.timeout_action,
                approval_class=card_decision.approval_class,
                window_label=format_expiry_window(effective_timeout_s),
            )
        elif is_claude:
            assert approval_timeout is not None
            timeout_policy = HarnessTimeoutPolicy(
                timeout_s=float(approval_timeout.timeout_s),
                stop=_claude_timeout_stop if approval_timeout.stop_turn else None,
                timeout_action=None,
            )
        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=(
                timeout_policy.timeout_s
                if timeout_policy is not None
                else (
                    _sf._CLAUDE_NATIVE_ASK_USER_QUESTION_HOOK_TIMEOUT_S
                    if tool_name == "AskUserQuestion"
                    else _sf._CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S
                )
            ),
            conversation_store=conversation_store,
            # Client-minted stable id so a retry re-parks the same elicitation.
            elicitation_id=elicitation_id,
            # Tool identity lets a mirrored tool result for this gated
            # tool resolve the prompt promptly when the user answers in
            # Claude's TUI instead of the web UI (terminal-resolved
            # fast path). ``tool_input`` is the dict from the payload
            # (or None when absent).
            tool_name=tool_name,
            tool_input=tool_input if isinstance(tool_input, dict) else None,
            timeout_policy=timeout_policy,
        )
        if result is None:
            # Disconnect or timeout. Either way Claude is no
            # longer waiting on this response; empty 2xx → Claude
            # defers to its built-in TUI prompt (fail-ask).
            return Response(status_code=status.HTTP_200_OK)

        from omnigent.server import child_approvals as _child_approvals

        blocking_blind = bool(params.approval_blind) or (
            elicitation_id is not None
            and _child_approvals.was_narrowed_blind(session_id, elicitation_id)
        )
        blocking_decline_guidance: str | None = None
        if (
            result.action == "decline"
            and not (result.meta or {}).get("omnigent_timeout")
            and not blocking_blind
            and (is_claude or (result.meta or {}).get("omnigent_answered_by") is not None)
        ):
            from omnigent.server.parent_approval_preference import read_effective_parent_guidance

            blocking_owner = await asyncio.to_thread(
                _approval_timeout_owner,
                session_id,
                auth_provider=auth_provider,
                permission_store=permission_store,
            )
            _, blocking_decline_guidance = await asyncio.to_thread(
                read_effective_parent_guidance,
                user_preferences_store
                or getattr(request.app.state, "user_preferences_store", None),
                blocking_owner,
            )
        decision = _permission_decision(
            result,
            is_claude=is_claude,
            tool_name=tool_name,
            tool_input=tool_input,
            permission_mode=permission_mode,
            permission_directories=permission_directories,
            continuation_guidance=blocking_decline_guidance,
            blind=blocking_blind,
        )
        return _permission_hook_response(decision, is_claude=is_claude)

    # ── Proto event-type → validation schema, as ONE total mapping ────
    #
    # This used to be three independent structures: which wire types are
    # accepted, which phases require an object payload, and which phases
    # need a tool name and where it may come from. The docstring on each
    # said "one schema per phase" while the code let you add a wire type to
    # the first table alone — the new phase was then accepted, validated as
    # permissively as possible (``dict | str``), and got no tool-name rule
    # at all, because the other two tables simply had no entry for it and
    # every lookup against them used a permissive default (``in a
    # frozenset`` / ``.get(phase, ())``).
    #
    # A NamedTuple with no defaults on either field makes that impossible:
    # you cannot add a wire type without also deciding, right there, both
    # whether its payload must be an object and where its tool name (if any)
    # comes from. There is deliberately no fallback path for a phase this
    # dict doesn't recognize — the "Unknown event type" branch below is the
    # only way to reach past it, and it 400s rather than silently allowing.
    #
    # ``data`` shape: tool and LLM phases carry a structured payload, so a
    # string there is a malformed call. REQUEST carries prompt text and is
    # the only phase where a bare string is a legitimate wire form.
    #
    # Tool name containers are listed in precedence order because two
    # first-party producers spell it differently: claude-native and the
    # in-process tool dispatch send ``request_data.name``, while the OpenCode
    # plugin sends the tool in ``event.target``. Both are established wire
    # shapes; requiring one spelling 400s the other, and that producer treats
    # any non-2xx as ALLOW — so a stricter guard silently disabled its
    # policies instead of tightening them.
    class _PhaseSchema(NamedTuple):
        phase: Phase
        data_must_be_object: bool
        tool_name_sources: tuple[tuple[str, str], ...]

    _PHASE_SCHEMA_BY_WIRE_TYPE: dict[str, _PhaseSchema] = {
        "PHASE_TOOL_CALL": _PhaseSchema(
            phase=Phase.TOOL_CALL,
            data_must_be_object=True,
            tool_name_sources=(("data", "event.data.name"),),
        ),
        "PHASE_TOOL_RESULT": _PhaseSchema(
            phase=Phase.TOOL_RESULT,
            data_must_be_object=True,
            tool_name_sources=(
                ("request_data", "event.request_data.name"),
                ("target", "event.target"),
            ),
        ),
        "PHASE_LLM_REQUEST": _PhaseSchema(
            phase=Phase.LLM_REQUEST,
            data_must_be_object=True,
            tool_name_sources=(),
        ),
        "PHASE_LLM_RESPONSE": _PhaseSchema(
            phase=Phase.LLM_RESPONSE,
            data_must_be_object=True,
            tool_name_sources=(),
        ),
        # A native session's UserPromptSubmit hook posts the request phase
        # here (the server-level _evaluate_input_policy skips native message
        # events). The prompt text rides in ``event.data.text``, and this is
        # the only phase where ``data`` as a bare string is legitimate.
        "PHASE_REQUEST": _PhaseSchema(
            phase=Phase.REQUEST,
            data_must_be_object=False,
            tool_name_sources=(),
        ),
    }
    _PHASE_TO_PROTO_ACTION: dict[PolicyAction, str] = {
        PolicyAction.ALLOW: "POLICY_ACTION_ALLOW",
        PolicyAction.DENY: "POLICY_ACTION_DENY",
        PolicyAction.ASK: "POLICY_ACTION_ASK",
    }

    # ── POST /sessions/{session_id}/policies/evaluate ─────────────

    @router.post(
        "/sessions/{session_id}/policies/evaluate",
        # Returns EvaluationResponse JSON; no Pydantic model since the
        # proto-style schema is validated manually.
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def evaluate_policy(
        request: Request,
        session_id: str,
    ) -> Response:
        timing_started_ns = native_input_timing_start()
        result: Response | None = None
        try:
            result = await _evaluate_policy_impl(
                request, session_id, record_timing=timing_started_ns is not None
            )
        finally:
            if timing_started_ns is not None:
                log_native_input_timing(
                    _logger,
                    "native_prompt_policy",
                    session_id,
                    getattr(request.state, "prompt_policy_timing_id", None),
                    timing_started_ns,
                    "server_finished",
                    status_code=result.status_code if result is not None else None,
                )
        admission = getattr(request.state, "usage_admission", None)
        if admission is not None and result.body:
            payload = json.loads(bytes(result.body))
            if payload.get("result") in {"POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"}:
                payload.update(admission_id=admission["admission_id"], usage_admission=admission)
                return Response(
                    content=json.dumps(payload),
                    media_type="application/json",
                    status_code=result.status_code,
                )
            if getattr(request.state, "usage_admission_new", False):
                from omnigent.usage_export.cutover import UsageCutoverStore

                await asyncio.to_thread(
                    UsageCutoverStore(conversation_store.storage_location).end_admission,
                    request.state.usage_admission_owner,
                    admission["admission_id"],
                )
        return result

    async def _evaluate_policy_impl(
        request: Request,
        session_id: str,
        *,
        record_timing: bool = False,
    ) -> Response:
        """
        Generic policy evaluation endpoint (proto-compatible).

        Accepts an ``EvaluationRequest`` JSON body whose ``event``
        field carries the phase (``PHASE_TOOL_CALL``,
        ``PHASE_TOOL_RESULT``, ``PHASE_LLM_REQUEST``,
        ``PHASE_LLM_RESPONSE``), the event data, and optional
        context. Returns an ``EvaluationResponse`` with the policy
        verdict (``result``), an optional ``reason``, and optional
        ``data`` for content-rewriting policies.

        Used by Claude Code's ``PreToolUse`` and ``PostToolUse``
        command hooks (via ``omnigent.harnesses.claude_native.hook``) to
        evaluate admin policies on native tool calls. Also usable
        by any client that speaks the proto-compatible JSON schema.

        :param request: FastAPI request — body is the
            ``EvaluationRequest`` JSON envelope.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: ``EvaluationResponse`` JSON with ``result``,
            ``reason``, and optional ``data``.
        :raises OmnigentError: 404 if the session doesn't exist,
            400 if the body is malformed.
        """
        from omnigent.permission_tiers import (
            Verdict,
            format_denial_reason,
            format_tier_denial,
        )
        from omnigent.server.permission_gate import (
            authorize_permission_call,
            finish_permission_call,
            inspect_permission_call,
        )
        from omnigent.server.permission_reviewer import (
            DEFAULT_CARD_WAIT_S,
            PI_NATIVE_PARK_WAIT_S,
        )
        from omnigent.server.permission_tiers import TIER_HARNESSES, read_permission_state
        from omnigent.server.routes import sessions as _sf

        request_started = time.monotonic()
        user_id = _sf._get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache, agent=agent
        )

        async def independent_policy() -> Response:
            return await _evaluate_independent_policy(
                request, session_id, preloaded=(access, user_id, conv, agent)
            )

        try:
            payload = await request.json()
        except json.JSONDecodeError:
            return await independent_policy()
        if record_timing:
            request.state.prompt_policy_timing_id = prompt_policy_timing_id(payload)
        event = payload.get("event") if isinstance(payload, dict) else None
        if isinstance(event, dict) and event.get("type") == "PHASE_TOOL_CALL":
            data = event.get("data")
            if isinstance(data, dict):
                from omnigent.server.session_collab import require_session_tool_allowed

                try:
                    await asyncio.to_thread(
                        require_session_tool_allowed,
                        conv,
                        data.get("name"),
                        data.get("arguments"),
                        conversation_store,
                        permission_store,
                        getattr(request.app.state, "user_preferences_store", None),
                    )
                except OmnigentError as exc:
                    return Response(
                        content=json.dumps(
                            {"result": "POLICY_ACTION_DENY", "reason": exc.message}
                        ),
                        media_type="application/json",
                    )

        if harness is None or harness not in TIER_HARNESSES:
            return await independent_policy()
        session_tier = read_permission_state(conv.labels, harness=harness).tier
        payload = await request.json()
        event = payload.get("event") if isinstance(payload, dict) else None
        if not isinstance(event, dict) or event.get("type") != "PHASE_TOOL_CALL":
            return await independent_policy()
        data = event.get("data")
        data = data if isinstance(data, dict) else {}
        name, arguments = data.get("name"), data.get("arguments")
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            _logger.warning(
                "Policy evaluate received malformed tool call for session=%s; allowing",
                session_id,
            )
            return await independent_policy()
        origin_receipt = payload.get("pi_origin_receipt")
        registry_tool = False
        if (
            isinstance(origin_receipt, str)
            and "__" in name
            and getattr(request.app.state, "mcp_registry", None) is not None
        ):
            from omnigent.server.registry_gateway import resolve_selected_registry_tool

            spec = await asyncio.to_thread(_sf._load_agent_spec_for_session, conv, agent_store)
            registry_tool = resolve_selected_registry_tool(request, spec, name) is not None
        inspection = await inspect_permission_call(
            conv,
            harness=harness,
            name=name,
            arguments=arguments,
            call_id=data.get("call_id"),
            runner_router=runner_router,
            origin_receipt=origin_receipt,
            registry_tool=registry_tool,
        )

        def tier_response(reason: str) -> Response:
            return Response(
                content=json.dumps({"result": "POLICY_ACTION_DENY", "reason": reason}),
                media_type="application/json",
            )

        if inspection.decision.action == Verdict.DENY:
            return tier_response(format_tier_denial(inspection.decision, tier=session_tier))
        # Old Pi sends an evaluate hook while waiting on an MCP ASK. Only an
        # editable session and the original reviewed call can share that verdict.
        legacy_hook_id = payload.get("_omnigent_elicitation_id")
        can_approve: bool | None = None
        independent = None
        legacy_approval = None
        if isinstance(legacy_hook_id, str) and _EVALUATE_HOOK_ELICITATION_ID_RE.fullmatch(
            legacy_hook_id
        ):
            legacy_approval = _legacy_pi_mcp_approval(request, conv, user_id, data)
        if legacy_approval is not None:
            can_approve = permission_store is None or await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                conv,
            )
            if can_approve:
                independent = await _wait_for_legacy_pi_mcp_verdict(legacy_approval)
        if independent is None:
            independent = await independent_policy()
        try:
            verdict = json.loads(bytes(independent.body))
        except (TypeError, ValueError):
            _logger.warning(
                "Independent policy returned non-JSON for session=%s; allowing", session_id
            )
            verdict = {"result": "POLICY_ACTION_ALLOW"}
        if independent.status_code >= 400 or verdict.get("result") not in (
            "POLICY_ACTION_ALLOW",
            "POLICY_ACTION_UNSPECIFIED",
        ):
            if (
                independent.status_code < 400
                and isinstance(verdict, dict)
                and verdict.get("result") == "POLICY_ACTION_DENY"
            ):
                policy_name = verdict.get("deciding_policy")
                raw_reason = verdict.get("reason")
                verdict = {
                    **verdict,
                    "reason": format_denial_reason(
                        "policy",
                        raw_reason if isinstance(raw_reason, str) else "",
                        detail=(
                            policy_name if isinstance(policy_name, str) and policy_name else None
                        ),
                    ),
                }
                return Response(
                    content=json.dumps(verdict),
                    status_code=independent.status_code,
                    media_type="application/json",
                )
            return independent
        if can_approve is None:
            can_approve = permission_store is None or await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                conv,
            )
        caller_wait_s = PI_NATIVE_PARK_WAIT_S if harness == "pi-native" else DEFAULT_CARD_WAIT_S
        decision = await authorize_permission_call(
            inspection,
            request=request,
            harness=harness,
            arguments=arguments,
            conversation_store=conversation_store,
            runner_router=runner_router,
            can_approve=can_approve,
            conversation=conv,
            permission_store=permission_store,
            user_preferences_store=getattr(request.app.state, "user_preferences_store", None),
            user_id=user_id,
            caller_deadline=request_started + caller_wait_s,
            host_registry=getattr(request.app.state, "host_registry", None),
        )
        if decision.action != Verdict.ALLOW:
            if decision.rule_id == "deferred_approval" and decision.reason:
                return Response(
                    content=json.dumps(
                        {
                            "result": "POLICY_ACTION_DENY",
                            "reason": decision.reason,
                            "deferred": True,
                        }
                    ),
                    media_type="application/json",
                )
            return tier_response(format_tier_denial(decision, tier=session_tier))
        return independent

    async def _evaluate_independent_policy(
        request: Request,
        session_id: str,
        *,
        preloaded: tuple[SessionAccess, str | None, Conversation, Agent | None] | None = None,
    ) -> Response:
        """
        Generic policy evaluation endpoint (proto-compatible).

        Accepts an ``EvaluationRequest`` JSON body whose ``event``
        field carries the phase (``PHASE_TOOL_CALL``,
        ``PHASE_TOOL_RESULT``, ``PHASE_LLM_REQUEST``,
        ``PHASE_LLM_RESPONSE``), the event data, and optional
        context. Returns an ``EvaluationResponse`` with the policy
        verdict (``result``), an optional ``reason``, and optional
        ``data`` for content-rewriting policies.

        Used by Claude Code's ``PreToolUse`` and ``PostToolUse``
        command hooks (via ``omnigent.harnesses.claude_native.hook``) to
        evaluate admin policies on native tool calls. Also usable
        by any client that speaks the proto-compatible JSON schema.

        :param request: FastAPI request — body is the
            ``EvaluationRequest`` JSON envelope.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: ``EvaluationResponse`` JSON with ``result``,
            ``reason``, and optional ``data``.
        :raises OmnigentError: 404 if the session doesn't exist,
            400 if the body is malformed.
        """
        from omnigent.server.routes import sessions as _sf

        if preloaded is None:
            user_id = _sf._get_user_id(request, auth_provider)
            access = await _require_access_and_level(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
        else:
            access, user_id, _conv, _agent = preloaded
        is_read_only = permission_store is not None and (
            access.level is None or access.level < LEVEL_EDIT
        )
        if (
            permission_store is not None
            and access.conversation is not None
            and access.conversation.parent_conversation_id is not None
        ):
            # Child display levels do not describe the parent's mutation authority.
            is_read_only = not await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                access.conversation,
            )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in policy evaluate body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Policy evaluate body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        event = payload.get("event")
        if not isinstance(event, dict):
            raise OmnigentError(
                "Policy evaluate body must include an 'event' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        event_type = event.get("type")
        if event_type is not None and not isinstance(event_type, str):
            # An unhashable type (list / dict) would raise inside the phase
            # lookup below and surface as a 500 instead of a client error.
            raise OmnigentError(
                f"Policy evaluate 'event.type' must be a string; got {type(event_type).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
        schema = _PHASE_SCHEMA_BY_WIRE_TYPE.get(event_type or "")
        if schema is None:
            raise OmnigentError(
                f"Unknown event type: {event_type!r}. "
                f"Expected one of {list(_PHASE_SCHEMA_BY_WIRE_TYPE)}.",
                code=ErrorCode.INVALID_INPUT,
            )
        phase = schema.phase
        # Optional stable re-attach id for hook retries. Validated but not
        # required — absent on non-retrying callers (old hooks, direct API use).
        raw_elicitation_id = payload.get("_omnigent_elicitation_id")
        hook_elicitation_id: str | None = None
        if raw_elicitation_id is not None:
            if not isinstance(raw_elicitation_id, str) or not (
                _EVALUATE_HOOK_ELICITATION_ID_RE.fullmatch(raw_elicitation_id)
            ):
                raise OmnigentError(
                    "Policy evaluate '_omnigent_elicitation_id' must match "
                    "'elicit_evaluate_' + 32 hex chars.",
                    code=ErrorCode.INVALID_INPUT,
                )
            hook_elicitation_id = raw_elicitation_id
        # Validation is driven from the per-phase schema above rather than
        # from a chain of conditionals: rules that live in branches get
        # applied to whichever phase happens to reach that branch. The three
        # rules below are independent and all of them run for every phase.
        #
        # Everything is checked BEFORE normalizing. ``or {}`` turns null,
        # false, 0, "" and [] into an empty object, and a tool phase
        # evaluating with no name gates with ``tool_name=None``, which skips
        # every tool-scoped policy — on a hook that blocks, that fails open.
        raw_data = event.get("data")
        if schema.data_must_be_object:
            # An absent payload is as malformed as a wrongly typed one here:
            # ``None`` normalized to ``{}`` and evaluated as an empty call,
            # which was the original defect's headline vector.
            if not isinstance(raw_data, dict):
                raise OmnigentError(
                    f"Policy evaluate 'event.data' must be an object for "
                    f"{event_type!r}; got {type(raw_data).__name__}.",
                    code=ErrorCode.INVALID_INPUT,
                )
        elif not isinstance(raw_data, (dict, str)):
            # Absent is malformed here too: every first-party producer of this
            # phase sends the prompt text, and ``None`` normalized to ``{}``
            # gates on an empty prompt.
            raise OmnigentError(
                f"Policy evaluate 'event.data' must be an object or string for "
                f"{event_type!r}; got {type(raw_data).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A tool-scoped gate cannot run without a tool name, and allowing by
        # default is the wrong direction on a blocking hook. Producers spell
        # the name in different places, so any declared source satisfies the
        # rule; the resolved name is written back to the container the engine
        # reads, so the guard and the gate agree on it.
        name_sources = schema.tool_name_sources
        if name_sources:
            resolved_name: str | None = None
            for container_key, _field_path in name_sources:
                if container_key == "data":
                    candidate = raw_data.get("name") if isinstance(raw_data, dict) else None
                elif container_key == "target":
                    candidate = event.get("target")
                else:
                    container = event.get(container_key)
                    candidate = container.get("name") if isinstance(container, dict) else None
                if isinstance(candidate, str) and candidate:
                    resolved_name = candidate
                    break
            if resolved_name is None:
                paths = " or ".join(repr(path) for _key, path in name_sources)
                raise OmnigentError(
                    f"Policy evaluate requires a non-empty tool name in {paths} "
                    f"for {event_type!r}.",
                    code=ErrorCode.INVALID_INPUT,
                )
            primary_key = name_sources[0][0]
            if primary_key != "data":
                # Normalize onto the container the engine reads, so a producer
                # that names the tool elsewhere gets tool-scoped policies too
                # instead of merely passing validation.
                primary = event.get(primary_key)
                event[primary_key] = (
                    {**primary, "name": resolved_name}
                    if isinstance(primary, dict)
                    else {"name": resolved_name}
                )
        data = raw_data or {}
        raw_event_context = event.get("context")
        if raw_event_context is not None and not isinstance(raw_event_context, dict):
            raise OmnigentError(
                f"Policy evaluate 'event.context' must be an object; got "
                f"{type(raw_event_context).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )

        # Reuse the row the ACL check already fetched — same point in the
        # request, so no less fresh than reading it again here, one query
        # fewer on the blocking PreToolUse path. Absent for admin callers
        # (who bypass the conversation lookup) and when permissions are
        # disabled, which fall back to their own read.
        conv = preloaded[2] if preloaded is not None else access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise OmnigentError(
                f"Session {session_id!r} not found.",
                code=ErrorCode.NOT_FOUND,
            )
        if phase == Phase.REQUEST and not is_read_only:
            from omnigent.server.session_choice_runtime import stopped_line

            if await asyncio.to_thread(stopped_line, request.app, conv) is not None:
                return Response(
                    content=json.dumps(
                        {"result": "POLICY_ACTION_DENY", "reason": "quota_stopped"}
                    ),
                    media_type="application/json",
                )
        if phase == Phase.REQUEST and conv.host_id and not is_read_only:
            from omnigent.server.routes.usage import _resolve_session_harness
            from omnigent.server.usage_cutover import admit_turn
            from omnigent.usage_export.cutover import UsageCutoverStore

            location = getattr(conversation_store, "storage_location", None)
            if isinstance(location, str):
                authority = await asyncio.to_thread(
                    conversation_store.get_session_owner_authority,
                    conv.root_conversation_id or conv.id,
                    owner_only=True,
                )
                owner = authority.user_id if authority else "local"
                usage_store = UsageCutoverStore(location)
                admission_id = pending_inputs.oldest_admission_id(session_id)
                admission = (
                    await asyncio.to_thread(usage_store.admission_snapshot, owner, admission_id)
                    if admission_id
                    else None
                )
                if admission is None:
                    try:
                        admission_id = await asyncio.to_thread(
                            admit_turn,
                            location,
                            conv,
                            source="native",
                            resolve_harness=_resolve_session_harness,
                            owner_id=owner,
                        )
                    except OmnigentError as exc:
                        if exc.code != ErrorCode.USAGE_CUTOVER_HOLD:
                            raise
                        return Response(
                            content=json.dumps(
                                {"result": "POLICY_ACTION_DENY", "reason": "usage_cutover_hold"}
                            ),
                            media_type="application/json",
                        )
                    if admission_id is not None:
                        request.state.usage_admission_new = True
                        request.state.usage_admission_owner = owner
                        admission = await asyncio.to_thread(
                            usage_store.admission_snapshot, owner, admission_id
                        )
                request.state.usage_admission = admission
        # Dedup the native request-phase gate. A native session's
        # ``UserPromptSubmit`` hook posts ``PHASE_REQUEST`` here for *every*
        # prompt, but a web-UI prompt was already gated server-side by
        # ``_evaluate_input_policy`` at POST /events (before injection, so no
        # TUI freeze). Re-gating it here would double-prompt the human. A
        # web-UI prompt in flight has a ``pending_inputs`` entry (recorded at
        # dispatch, drained when the forwarder mirrors it back); a prompt
        # typed directly in the TUI has none and never hit POST /events, so it
        # is gated here — the hook is its only request-phase gate. The signal
        # is "is a current web prompt in flight", not text correlation (the
        # native transcript gives no reliable id channel — see
        # ``pending_inputs``). A retained claim past the text-match window is
        # kept only for its original attempt evidence and is not current here.
        if phase == Phase.REQUEST and pending_inputs.has_request_phase_pending(session_id):
            return Response(
                content=json.dumps({"result": "POLICY_ACTION_ALLOW"}),
                media_type="application/json",
            )
        agent = (
            preloaded[3]
            if preloaded is not None
            else (
                await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
            )
        )
        if agent is None:
            # No agent — no policies. Return unspecified (pass-through).
            return Response(
                content=json.dumps({"result": "POLICY_ACTION_UNSPECIFIED"}),
                media_type="application/json",
            )

        loaded = await asyncio.to_thread(
            _sf.get_agent_cache().load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )

        _caps = _sf.get_caps()

        # Fast path: if no policies would fire (no agent guardrails, no
        # session policies, no server-wide defaults), skip the engine build
        # entirely. This avoids conversation-store reads for labels/state/usage
        # on every tool call for the common no-policy case. Session policies are
        # LRU-cached and mutations invalidate the caches, so a newly added policy
        # applies on the next call (or once a native hook's allow window expires;
        # caches expire every 30 s). Preserve threaded storage reads and per-call
        # mandatory server gates.
        policy_store = get_policy_store()
        if not await asyncio.to_thread(
            any_policies_apply,
            spec=loaded.spec,
            conversation_id=session_id,
            default_policies=_caps.default_policies,
            policy_store=policy_store,
            phase=phase,
            tool_name=data.get("name") if isinstance(data, dict) else None,
            # A sub-agent conversation's own guardrails live on the CHILD
            # spec inside this bundle; without the row the check would
            # fast-path skip a bundle whose only policies are child-declared.
            conversation=conv,
        ):
            return Response(
                content=json.dumps(
                    _no_policy_allow_body(
                        _caps, session_id, policy_store, conv.root_conversation_id
                    )
                ),
                media_type="application/json",
            )

        _host_conn = (
            _caps.policy_llm_connection_factory() if _caps.policy_llm_connection_factory else None
        )

        def _build_engine(preloaded_conv: Conversation | None = None) -> PolicyEngine:
            """
            Build a policy engine for this session from the loaded spec.

            Re-reads persisted ``session_state`` / usage from the store on
            every call: the engine snapshots that state at construction and
            does not re-query it during ``evaluate``, so a fresh build is the
            only way to observe a concurrent sibling's just-recorded approval.

            :param preloaded_conv: The conversation row this handler already
                loaded, passed on the FIRST build only to skip the builder's
                re-read. Rebuilds that must observe concurrent writes (the
                ASK-gate re-evaluation) pass ``None`` for a fresh read.
            :returns: A :class:`PolicyEngine` seeded with the latest
                persisted state for ``session_id``.
            """
            return build_policy_engine(
                spec=loaded.spec,
                conversation_id=session_id,
                conversation_store=conversation_store,
                conversation=preloaded_conv,
                # ``agent`` below was resolved from conv.agent_id; the builder
                # re-reads the row and fails closed if it was rebound since.
                expected_agent_id=agent.id,
                default_policies=_caps.default_policies,
                policy_store=get_policy_store(),
                server_llm=_caps.llm,
                host_connection=_host_conn,
            )

        # The build makes several synchronous store reads.
        engine = await _build_policy_engine_serialized(session_id, _build_engine, conv)
        # Use the turn-initiating human's identity (persisted at forward time)
        # so per-user policies gate on the correct actor even when the HTTP
        # caller is the runner's service-account credential.  Falls back to
        # user_id for direct API callers and native-terminal sessions (whose
        # turns go via _dispatch_session_event_to_runner, which does not write
        # this label).
        # Read the actor from the engine's label snapshot, not from the row
        # fetched at the top of this handler: the engine's labels come from a
        # read taken after the agent/spec load, so a turn-actor label written
        # in that window still gates on the right principal. (``agent_id``
        # cannot be treated the same way — it selects the spec the engine is
        # built from, so it is necessarily read first.)
        turn_actor = engine.labels.get(_TURN_ACTOR_LABEL)
        ctx = _build_evaluation_context(
            phase, data, event, actor=_build_actor(turn_actor or user_id)
        )
        result = await engine.evaluate(ctx, read_only=is_read_only)

        if (
            result.action == PolicyAction.ASK
            and phase == Phase.TOOL_CALL
            and isinstance(data, dict)
            and browser_approval_unavailable_for_tool(
                auth_provider, data.get("name"), data.get("arguments")
            )
        ):
            result = replace(
                result,
                action=PolicyAction.DENY,
                reason=BROWSER_APPROVAL_UNAVAILABLE_REASON,
                set_labels=None,
                data=None,
                state_updates=None,
            )

        # URL-based elicitation for blocking phases: on a TOOL_CALL or
        # LLM_REQUEST ASK, hold the gate server-side rather than
        # returning ASK. Returning ASK makes the native hook emit
        # ``defer``, which a permissive ``permission_mode``
        # (acceptEdits / bypassPermissions) auto-approves — bypassing
        # the human. Instead we publish the approval elicitation, park
        # until the human resolves it via the resolve URL, and collapse
        # to a hard ALLOW / DENY so the caller never sees ASK.
        # TOOL_CALL, LLM_REQUEST, and REQUEST are the phases that can block
        # before the action proceeds (tool dispatch / LLM call / a native
        # session's user prompt via the UserPromptSubmit hook — which has no
        # ASK primitive of its own, so the server resolves ASK here).
        if result.action == PolicyAction.ASK and phase in (
            Phase.TOOL_CALL,
            Phase.LLM_REQUEST,
            Phase.REQUEST,
        ):
            if is_read_only:
                # Read-only callers must not enter the ASK gate — parking
                # creates an elicitation (a server-side mutation). Return
                # the ASK verdict directly so the caller sees the policy
                # decision without mutating the session.
                pass
            else:
                # Serialize concurrent native ASK gates for this (session, policy)
                # so parallel tool calls that all trip the same checkpoint prompt
                # the human once. The first ASK to win the lock parks; on approve
                # it records a checkpoint. Siblings then rebuild the engine and
                # re-evaluate UNDER the lock against that freshly persisted state —
                # an ALLOW (or now-hard DENY) collapses the ASK and falls through
                # without a second prompt. Held across the human wait by design;
                # a declined ASK records nothing, so siblings legitimately re-ask.
                deciding_policy = result.deciding_policy
                assert deciding_policy is not None
                eval_tool_name = str(data.get("name") or "") if isinstance(data, dict) else ""
                raw_eval_args = data.get("arguments") if isinstance(data, dict) else None
                eval_tool_args = raw_eval_args if isinstance(raw_eval_args, dict) else None
                event_ctx_harness = (
                    raw_event_context.get("harness")
                    if isinstance(raw_event_context, dict)
                    and isinstance(raw_event_context.get("harness"), str)
                    else None
                )
                eval_harness = event_ctx_harness or await asyncio.to_thread(
                    _resolve_harness,
                    conv,
                    agent_store=agent_store,
                    agent_cache=agent_cache,
                    agent=agent,
                )
                async with _native_ask_gate_lock(session_id, deciding_policy):
                    # The build lock is taken after the gate lock and never held
                    # while waiting for it, so the two can't deadlock.
                    engine = await _build_policy_engine_serialized(session_id, _build_engine)
                    result = await engine.evaluate(ctx, read_only=is_read_only)
                    if result.action == PolicyAction.ASK and phase in (
                        Phase.TOOL_CALL,
                        Phase.LLM_REQUEST,
                        Phase.REQUEST,
                    ):
                        if (
                            phase == Phase.TOOL_CALL
                            and eval_harness == "opencode-native"
                            and not result.set_labels
                            and not result.state_updates
                            and eval_tool_name not in _DEFERRED_APPROVAL_EXCLUDED_TOOLS
                            and eval_tool_name.removeprefix("mcp__omnigent__")
                            not in USER_ONLY_TOOLS
                        ):
                            opencode_policy_name = (
                                getattr(result.deciding_policy, "name", None)
                                or (
                                    str(result.deciding_policy)
                                    if result.deciding_policy is not None
                                    else None
                                )
                                or "opencode_native_policy"
                            )
                            opencode_class = classify_approval_class(
                                {
                                    "phase": phase.value,
                                    "policy_name": opencode_policy_name,
                                    "tool_name": eval_tool_name,
                                    "tool_input": eval_tool_args or {},
                                },
                                tool_name=eval_tool_name,
                                tool_input=eval_tool_args,
                            )
                            opencode_decision, _ = await _resolve_hook_card_decision(
                                session_id,
                                opencode_class,
                                params={
                                    "phase": "opencode_permission",
                                    "tool_name": eval_tool_name,
                                    "tool_input": eval_tool_args or {},
                                },
                                tool_name=eval_tool_name,
                                tool_input=eval_tool_args
                                if isinstance(eval_tool_args, Mapping)
                                else None,
                            )
                            if opencode_decision is not None and opencode_decision.async_approvals:
                                oc_raw_cwd = (
                                    eval_tool_args.get("cwd")
                                    if isinstance(eval_tool_args, dict)
                                    else None
                                )
                                oc_cwd = (
                                    oc_raw_cwd
                                    if isinstance(oc_raw_cwd, str) and oc_raw_cwd.strip()
                                    else (conv.worktree or conv.workspace)
                                )
                                oc_grant_key = opencode_grant_key(
                                    eval_tool_name, eval_tool_args, oc_cwd
                                )
                                if (
                                    await _consume_grant(
                                        session_id, oc_grant_key, conversation_store
                                    )
                                    is not None
                                ):
                                    add_audit_attrs(
                                        policy_verdict="POLICY_ACTION_ALLOW",
                                        policy_phase=phase.value,
                                        policy_gate="grant",
                                        policy_workspace_id=result.deciding_policy_workspace_id,
                                    )
                                    return Response(
                                        content=json.dumps({"result": "POLICY_ACTION_ALLOW"}),
                                        media_type="application/json",
                                    )
                                oc_eid = f"elicit_{secrets.token_hex(16)}"
                                oc_aid = "a" + oc_eid.removeprefix("elicit_")[:6]
                                oc_preview = json.dumps(eval_tool_args or {}, ensure_ascii=False)[
                                    :1024
                                ]
                                oc_action = _approval_action_label(eval_tool_name, oc_preview)
                                oc_provenance = {
                                    "origin": "opencode-policy-prompt",
                                    "tool_name": eval_tool_name,
                                    "tool_input": _bounded_approval_value(eval_tool_args),
                                    "cwd": oc_cwd,
                                }
                                oc_params = ElicitationRequestParams(
                                    mode="form",
                                    message=result.reason
                                    or f"OpenCode wants to call **{eval_tool_name}**",
                                    requestedSchema=None,
                                    url=None,
                                    phase=phase.value,
                                    policy_name=opencode_policy_name,
                                    content_preview=oc_action,
                                    async_kind="approval",
                                    approval_ref=oc_aid,
                                    **oc_provenance,
                                )
                                lapsed_aid = approval_grants.peek_recently_expired(
                                    session_id, oc_grant_key
                                )
                                oc_advice_plan = await asyncio.to_thread(
                                    _prepare_hook_card_advice,
                                    oc_params,
                                    session_id=session_id,
                                    decision=opencode_decision,
                                    conversation_store=conversation_store,
                                    is_async=True,
                                    tool_input=eval_tool_args
                                    if isinstance(eval_tool_args, dict)
                                    else None,
                                )
                                await _open_detached_card(
                                    session_id,
                                    oc_params,
                                    elicitation_id=oc_eid,
                                    kind="approval",
                                    payload={"aid": oc_aid, "action": oc_action, **oc_provenance},
                                    grant_key=oc_grant_key,
                                    mirror=True,
                                    conversation_store=conversation_store,
                                    runner_router=runner_router,
                                    timeout_s=opencode_decision.timeout_s,
                                    timeout_action=opencode_decision.timeout_action,
                                    approval_class=opencode_decision.approval_class,
                                )
                                if oc_advice_plan.start_bg_mode != "none":
                                    start_advice_background_task(
                                        session_id=session_id,
                                        elicitation_id=oc_eid,
                                        mode=oc_advice_plan.start_bg_mode,
                                        params=oc_params.model_dump(mode="json"),
                                        conversation_store=conversation_store,
                                        prefs_store=user_preferences_store,
                                        owner_id=await asyncio.to_thread(
                                            _approval_timeout_owner,
                                            session_id,
                                            auth_provider=auth_provider,
                                            permission_store=permission_store,
                                        ),
                                        approval_class=opencode_decision.approval_class,
                                        c4_redacted=oc_advice_plan.c4_redacted,
                                    )
                                oc_pending_msg = _APPROVAL_PENDING_TEXT.format(
                                    aid=oc_aid,
                                    action=oc_action,
                                    provenance=json.dumps(oc_provenance, ensure_ascii=False),
                                )
                                if lapsed_aid:
                                    oc_pending_msg += f" (Note: prior grant #{lapsed_aid} expired before re-issue.)"
                                if (
                                    oc_advice_plan.append_self_prompt
                                    and opencode_decision.degree != "blind"
                                ):
                                    oc_pending_msg += build_self_advice_prompt(
                                        session_id,
                                        oc_eid,
                                        approval_class=opencode_decision.approval_class,
                                    )
                                add_audit_attrs(
                                    policy_verdict="POLICY_ACTION_DENY",
                                    policy_phase=phase.value,
                                    policy_gate="deferred",
                                    policy_reason=oc_pending_msg,
                                    policy_workspace_id=result.deciding_policy_workspace_id,
                                )
                                return Response(
                                    content=json.dumps(
                                        {
                                            "result": "POLICY_ACTION_DENY",
                                            "reason": oc_pending_msg,
                                            "deferred": True,
                                        }
                                    ),
                                    media_type="application/json",
                                )
                        try:
                            approved = await _hold_native_ask_gate(
                                request,
                                session_id=session_id,
                                phase=phase,
                                data=data,
                                engine=engine,
                                result=result,
                                conversation_store=conversation_store,
                                elicitation_id=hook_elicitation_id,
                            )
                        except ElicitationDeclinedError as exc:
                            # Explicit user decline: interrupt the native
                            # harness BEFORE returning the hook deny so the
                            # Escape key reaches Claude Code's tmux pane first.
                            # By the time the DENY response reaches the hook
                            # subprocess, the abort signal is already queued.
                            # Best-effort: forwarding failures are swallowed.
                            await _forward_session_change_to_runner(
                                session_id,
                                get_server_runner_router(),
                                {"type": "interrupt"},
                            )
                            decline_body: dict[str, Any] = {
                                "result": "POLICY_ACTION_DENY",
                                "reason": exc.args[0] or "Approval was declined.",
                            }
                            if result.deciding_policy is not None:
                                decline_body["deciding_policy"] = getattr(
                                    result.deciding_policy, "name", None
                                ) or str(result.deciding_policy)
                            add_audit_attrs(
                                policy_verdict="POLICY_ACTION_DENY",
                                policy_phase=phase.value,
                                policy_reason=decline_body["reason"],
                                policy_gate="declined",
                                policy_workspace_id=result.deciding_policy_workspace_id,
                            )
                            return Response(
                                content=json.dumps(decline_body),
                                media_type="application/json",
                            )
                        timeout_denial_reason = _native_ask_timeout_reasons.pop(id(result), None)
                        approval_body: dict[str, Any] = (
                            {"result": "POLICY_ACTION_ALLOW"}
                            if approved
                            else {
                                "result": "POLICY_ACTION_DENY",
                                "reason": (
                                    timeout_denial_reason
                                    or result.reason
                                    or "Approval was not granted."
                                ),
                                **(
                                    {
                                        "deciding_policy": getattr(
                                            result.deciding_policy, "name", None
                                        )
                                        or str(result.deciding_policy)
                                    }
                                    if result.deciding_policy is not None
                                    else {}
                                ),
                            }
                        )
                        add_audit_attrs(
                            policy_verdict=approval_body["result"],
                            policy_phase=phase.value,
                            policy_gate="ask",
                            policy_workspace_id=result.deciding_policy_workspace_id,
                        )
                        if approval_body.get("reason"):
                            add_audit_attrs(policy_reason=approval_body["reason"])
                        return Response(
                            content=json.dumps(approval_body),
                            media_type="application/json",
                        )
                # Re-evaluation collapsed the ASK (a sibling's approval recorded
                # the checkpoint) — fall through to the generic ALLOW/DENY handling
                # below with the rebuilt engine and updated result.

        if result.set_labels and not is_read_only:
            await asyncio.to_thread(engine.apply_label_writes, result.set_labels)

        resp_body: dict[str, Any] = {
            "result": _PHASE_TO_PROTO_ACTION.get(result.action, "POLICY_ACTION_UNSPECIFIED"),
        }
        if result.reason:
            resp_body["reason"] = result.reason
        if result.action == PolicyAction.DENY and result.deciding_policy is not None:
            resp_body["deciding_policy"] = getattr(result.deciding_policy, "name", None) or str(
                result.deciding_policy
            )
        if result.data is not None:
            resp_body["data"] = result.data
        # Tag the audit envelope with the decision so a DENY/ASK is debuggable
        # (a deny returns HTTP 200, so status alone can't tell you the verdict).
        add_audit_attrs(
            policy_verdict=resp_body["result"],
            policy_phase=phase.value,
            policy_workspace_id=result.deciding_policy_workspace_id,
        )
        if result.reason:
            add_audit_attrs(policy_reason=result.reason)
        # Emit a structured log for non-ALLOW verdicts so operators can diagnose
        # policy evaluation failures without needing audit-log access. The
        # workspace id is the deciding policy's owning workspace (None for a
        # YAML / agent-spec policy that is not a workspace-scoped row).
        if result.action in (PolicyAction.DENY, PolicyAction.ASK):
            _logger.info(
                "policy_eval_verdict: session=%s policy_workspace=%s phase=%s "
                "action=%s policy=%s reason=%r tool=%s",
                session_id,
                result.deciding_policy_workspace_id,
                phase.value,
                result.action.value,
                result.deciding_policy,
                result.reason,
                (data.get("name") if isinstance(data, dict) else None),
                extra={"session_id": session_id},
            )
        _policy_tool = data.get("name") if isinstance(data, dict) else None
        if _policy_tool:
            add_audit_attrs(policy_tool=_policy_tool)
        if result.deciding_policy is not None:
            add_audit_attrs(
                policy=getattr(result.deciding_policy, "name", None) or str(result.deciding_policy)
            )
        # A request-phase HARD DENY (no approve option) — surface the reason as a
        # dismissable tmux popup on the native pane. opencode hard-blocks the
        # prompt by its plugin throwing (rendered as a generic error), so this is
        # the clean explanation; the runner dispatch only pops for opencode
        # (claude/codex already show a clean UserPromptSubmit block). Best-effort.
        if result.action == PolicyAction.DENY and phase == Phase.REQUEST and not is_read_only:
            _spawn_native_blocked_notice_forward(
                session_id, result.reason or "Blocked by policy.", result.deciding_policy
            )
        # A tool-call DENY is decided synchronously here, so nothing else on the
        # stream reflects that the native tool was blocked. Publish a positive
        # signal so observers (web UI, capability bench) see the decision rather
        # than infer it from the blocked tool's absence. Observational, so it is
        # not gated on write access.
        if result.action == PolicyAction.DENY and phase == Phase.TOOL_CALL:
            _publish_policy_denied(session_id, result.reason or "Blocked by policy.", phase.value)
        # An LLM_RESPONSE DENY reaches the harness only after the assistant
        # text already streamed through the runner relay, whose terminal
        # flush would persist it as a normal assistant message. Mark the
        # session so the relay substitutes the deny sentinel for the
        # buffered text instead (see the relay's terminal-flush handling).
        # Gated on write access: a read-only viewer's evaluate call must not
        # be able to poison the owner's in-flight turn. Also gated on an
        # active relay for this session — the marker only means something to
        # a relay flush, and skipping the write otherwise keeps background /
        # non-relayed evaluations from growing the unbounded marker dict
        # (its cleanup rides the relay's teardown).
        if result.action == PolicyAction.DENY and phase == Phase.LLM_RESPONSE and not is_read_only:
            _relay = _runner_relay_tasks.get(session_id)
            if _relay is not None and not _relay.task.done():
                _llm_response_denied_turns[session_id] = result.reason or "Denied by policy"
        return Response(
            content=json.dumps(resp_body),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/codex-elicitation-request ─

    @router.post(
        "/sessions/{session_id}/hooks/codex-elicitation-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def codex_elicitation_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Codex app-server elicitation request endpoint.

        Receives server-to-client JSON-RPC request envelopes forwarded
        by ``omnigent codex`` (for example
        ``mcpServer/elicitation/request`` and
        ``item/tool/requestUserInput``), publishes the standard
        ``response.elicitation_request`` session event for the web UI,
        then waits for the session-scoped ``approval`` reply. This uses
        the same registry / publish / cleanup path as the Claude-native
        ``PermissionRequest`` hook so pending badges and disconnect
        handling stay consistent across native harnesses.

        With the owner's async-approvals setting on, an eligible command
        approval is parked detached and answered at once with Codex's
        decline (no interrupt); the pending notice steers the model after
        the response, and a one-shot grant approves the re-issued command
        without a second card. A live grant short-circuits both.

        :param request: FastAPI request carrying the Codex JSON-RPC
            request envelope.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: Codex JSON-RPC ``result`` payload for the forwarded
            request, or ``200`` with empty body on timeout/disconnect.
        :raises OmnigentError: 404 if the session does not exist,
            400 if the request envelope is malformed or unsupported.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in Codex elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Codex elicitation hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        codex_request = parse_codex_elicitation_request(payload)
        from omnigent.server.routes import sessions as _sf

        raw_cwd = codex_request.codex_params.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) else None
        is_command_approval = codex_request.method in _CODEX_DEFERRABLE_APPROVAL_METHODS
        # A re-issued command the user already granted runs without a
        # second card. The key keeps the raw protocol command (argv
        # boundaries included), never the space-joined display preview.
        if is_command_approval:
            granted = await _consume_grant(
                session_id,
                codex_command_grant_key(codex_request.codex_params.get("command"), cwd),
                conversation_store,
                runner_router=runner_router,
                request_params=codex_request.params.model_dump(mode="json"),
                supports_execution_binding=False,
            )
            if granted is not None:
                try:
                    body = codex_request.build_response(granted)
                except OmnigentError:
                    # The retry no longer offers the stored execpolicy
                    # amendment; a plain accept still honors the grant.
                    body = codex_request.build_response(ElicitationResult(action="accept"))
                return Response(
                    content=json.dumps(body),
                    media_type="application/json",
                )
        # Async questions are answered outside the turn that asked them
        # (out-of-turn contract), so they keep the day-long budget and never stop.
        is_async_question = codex_request.is_nonblocking_question
        if is_async_question:
            timeout_policy: HarnessTimeoutPolicy | None = None
            timeout_s = float(_sf._CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S)
            async_approvals = False
            codex_decision: ResolvedClassDecision | None = None
            codex_class: ApprovalClass | None = None
        else:
            codex_class = classify_approval_class(codex_request.params, cwd=cwd)
            effective_prefs = user_preferences_store or getattr(
                request.app.state, "user_preferences_store", None
            )
            codex_decision, timeout_setting = await _resolve_hook_card_decision(
                session_id,
                codex_class,
                prefs_store=effective_prefs,
                params=codex_request.params.model_dump(mode="json"),
                tool_input=dict(codex_request.codex_params),
            )
            stop_fn = (
                _codex_timeout_stop(
                    session_id,
                    codex_params=codex_request.codex_params,
                    conversation_store=conversation_store,
                )
                if timeout_setting.stop_turn
                else None
            )
            if codex_decision is not None:
                effective_timeout_action = effective_timeout_action_for_card(
                    codex_decision.timeout_action,
                    codex_decision.approval_class,
                    codex_request.params.model_dump(mode="json"),
                )
                timeout_policy = HarnessTimeoutPolicy(
                    timeout_s=codex_decision.timeout_s,
                    stop=stop_fn,
                    timeout_action=effective_timeout_action,
                    approval_class=codex_decision.approval_class,
                    window_label=format_expiry_window(codex_decision.timeout_s),
                )
                timeout_s = codex_decision.timeout_s
                async_approvals = codex_decision.async_approvals
            else:
                timeout_policy = HarnessTimeoutPolicy(
                    timeout_s=float(timeout_setting.timeout_s),
                    stop=stop_fn,
                    timeout_action=None,
                )
                timeout_s = timeout_policy.timeout_s
                async_approvals = timeout_setting.async_approvals
        if is_command_approval and async_approvals:
            return await _defer_codex_command_approval(
                codex_request,
                session_id=session_id,
                cwd=cwd,
                conversation_store=conversation_store,
                runner_router=runner_router,
                timeout_s=timeout_s,
                timeout_action=(
                    "deny"
                    if codex_decision is None
                    else (
                        effective_timeout_action_for_card(
                            codex_decision.timeout_action,
                            codex_decision.approval_class,
                            codex_request.params.model_dump(mode="json"),
                        )
                        or "deny"
                    )
                ),
                approval_class=codex_class,
                card_decision=codex_decision,
                user_preferences_store=user_preferences_store
                or getattr(request.app.state, "user_preferences_store", None),
                app_state=request.app.state,
                owner_id=await asyncio.to_thread(
                    _approval_timeout_owner,
                    session_id,
                    auth_provider=auth_provider,
                    permission_store=permission_store,
                ),
            )
        publish_params = _strip_c2_recoverability(codex_request.params)
        sync_eid = codex_elicitation_id(
            session_id,
            codex_request.method,
            codex_request.request_id,
        )
        if codex_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                publish_params,
                session_id=session_id,
                decision=codex_decision,
                conversation_store=conversation_store,
                is_async=False,
                tool_input=dict(codex_request.codex_params),
            )
        has_sync_c2 = False
        if (
            is_command_approval
            and codex_class == "C2"
            and is_file_removal_approval(
                {**publish_params.model_dump(mode="json"), "approval_class": {"code": codex_class}}
            )
            and publish_params.approval_blind is not True
            and (codex_decision is None or codex_decision.degree != "blind")
        ):
            c2_summary, _c2_binding = await server_c2.evaluate_card(
                session_id,
                {
                    **publish_params.model_dump(mode="json"),
                    "approval_class": {"code": codex_class},
                },
                conversation_store,
                runner_router,
                elicitation_id=sync_eid,
                ttl_s=timeout_s,
            )
            publish_params = publish_params.model_copy(update={"c2_recoverability": c2_summary})
            has_sync_c2 = True
        try:
            result = await _publish_and_wait_for_harness_elicitation(
                request,
                session_id=session_id,
                params=publish_params,
                timeout_s=timeout_s,
                # Async cards stay in their own session: no ancestor mirror.
                conversation_store=None if is_async_question else conversation_store,
                elicitation_id=sync_eid,
                timeout_policy=timeout_policy,
            )
        finally:
            if has_sync_c2:
                server_c2.forget_binding(session_id, sync_eid)
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        if result.action == "decline":
            # Async questions are answered outside the turn that asked them:
            # closing their card is not a verdict on whatever Codex is doing
            # now, so the interrupt a regular declined request sends would
            # abort an unrelated turn. A timeout stop already interrupted on
            # its way here, so its replay must not interrupt a second time.
            if not is_async_question and not (result.meta or {}).get("omnigent_timeout"):
                # Explicit user decline. Codex's response has no deny-with-
                # interrupt (unlike Claude's ``decision.interrupt``), so the
                # stop is a runner interrupt awaited before the decline result
                # reaches the model; a plain decline would let the turn go on.
                await _forward_codex_elicitation_interrupt(
                    session_id,
                    codex_params=codex_request.codex_params,
                    conversation_store=conversation_store,
                )
        if (
            is_command_approval
            and codex_class == "C2"
            and _is_delegated_c2_file_removal_verdict(
                publish_params.model_dump(mode="json"),
                codex_class,
                result.model_dump(mode="json"),
            )
        ):
            # Refuse plain accept for delegated C2 removals; Codex cannot enforce binding.
            _logger.warning("Refused delegated plain accept for C2 removal in %s", session_id)
            result = ElicitationResult(action="decline")
        body = codex_request.build_response(result)
        meta = body.get("_meta")
        raw_question_files = (
            meta.get("omnigent_question_images")
            if is_async_question and isinstance(meta, dict)
            else None
        )
        if isinstance(raw_question_files, dict) and raw_question_files:
            from omnigent.runtime import get_file_store

            file_store = get_file_store()
            if file_store is not None:
                assert isinstance(meta, dict)
                meta["omnigent_question_attachments"] = await asyncio.to_thread(
                    lambda: {
                        qid: _question_card_attachment_blocks(
                            ids, session_id=session_id, file_store=file_store
                        )
                        for qid, ids in raw_question_files.items()
                        if isinstance(qid, str) and isinstance(ids, list)
                    }
                )
        from omnigent.harnesses.codex_native.forwarder import (
            _PLAN_IMPLEMENTATION_NO,
            _is_plan_implementation_request_user_input,
            _selected_plan_implementation_answer,
        )

        if _is_plan_implementation_request_user_input(
            codex_request.codex_params
        ) and _selected_plan_implementation_answer(body) not in {None, _PLAN_IMPLEMENTATION_NO}:
            from omnigent.server.routes.usage import _resolve_session_harness
            from omnigent.server.usage_cutover import admit_turn
            from omnigent.usage_export.cutover import UsageCutoverStore

            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            authority = await asyncio.to_thread(
                conversation_store.get_session_owner_authority, session_id, owner_only=True
            )
            owner = authority.user_id if authority else "local"
            if conv is not None:
                try:
                    admission_id = await asyncio.to_thread(
                        admit_turn,
                        conversation_store.storage_location,
                        conv,
                        source="plan",
                        resolve_harness=_resolve_session_harness,
                        owner_id=owner,
                    )
                except OmnigentError as exc:
                    if exc.code != ErrorCode.USAGE_CUTOVER_HOLD:
                        raise
                    body = {"answers": {}}
                else:
                    if admission_id is not None:
                        body["admission_id"] = admission_id
                        body["usage_admission"] = await asyncio.to_thread(
                            UsageCutoverStore(
                                conversation_store.storage_location
                            ).admission_snapshot,
                            owner,
                            admission_id,
                        )
        return Response(
            content=json.dumps(body),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/antigravity-elicitation-request ──

    @router.post(
        "/sessions/{session_id}/hooks/antigravity-elicitation-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def antigravity_elicitation_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Antigravity (agy) elicitation request endpoint.

        Receives ``{"elicitation_id": <str>, "params": <ElicitationRequestParams>}``
        from the interaction bridge (Task 8), which POSTs here when it
        surfaces an agy WAITING interaction for the web UI. Parks the call
        on the shared harness elicitation registry, emits the standard
        ``response.elicitation_request`` SSE event, waits for the session
        ``approval`` verdict, then returns the raw
        :class:`~omnigent.server.schemas.ElicitationResult` so the bridge
        can forward it to agy via ``HandleCascadeUserInteraction``.

        This is intentionally simpler than the Codex hook: the bridge
        (not the endpoint) builds the agy interaction payload via
        ``to_interaction_payload``, so this endpoint only passes back
        the verdict as-is.  The body shape is minimal and symmetric:
        ``elicitation_id`` from the bridge's deterministic id function
        (``agy_elicitation_id``), ``params`` as an
        :class:`~omnigent.server.schemas.ElicitationRequestParams` dict.

        :param request: FastAPI request carrying the agy elicitation body.
        :param session_id: Omnigent conversation id from the URL path.
        :returns: ``ElicitationResult`` JSON on user verdict; ``200`` with
            empty body on timeout/disconnect (bridge interprets as ``None``).
        :raises OmnigentError: 404 if the session does not exist, 400 if
            the request body is malformed.
        """
        hook_started = time.monotonic()
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in antigravity elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Antigravity elicitation hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise OmnigentError(
                "Antigravity elicitation hook body must include a non-empty"
                " 'elicitation_id' string.",
                code=ErrorCode.INVALID_INPUT,
            )
        raw_params = payload.get("params")
        if not isinstance(raw_params, dict):
            raise OmnigentError(
                "Antigravity elicitation hook body must include a 'params' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            params = ElicitationRequestParams.model_validate(
                {key: value for key, value in raw_params.items() if key != "interaction_id"}
            )
        except Exception as exc:
            raise OmnigentError(
                f"Invalid 'params' in antigravity elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        from omnigent.server.routes import sessions as _sf

        agy_class = classify_approval_class(params)
        agy_decision, _ = await _resolve_hook_card_decision(
            session_id, agy_class, params=params.model_dump(mode="json")
        )
        agy_timeout_policy: HarnessTimeoutPolicy | None = None
        if agy_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                params,
                session_id=session_id,
                decision=agy_decision,
                conversation_store=conversation_store,
                is_async=False,
            )
            agy_timeout_s = min(
                agy_decision.timeout_s,
                float(_sf._ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S),
            )
            agy_timeout_policy = HarnessTimeoutPolicy(
                timeout_s=agy_timeout_s,
                timeout_action=agy_decision.timeout_action,
                approval_class=agy_decision.approval_class,
                window_label=format_expiry_window(agy_timeout_s),
            )

        settled = await _settle_agy_elicitation_request(
            request=request,
            session_id=session_id,
            elicitation_id=elicitation_id,
            params=params,
            hook_started=hook_started,
            hook_timeout_s=_sf._ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S,
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
            timeout_policy=agy_timeout_policy,
            interrupt_on_timeout=bool(agy_decision.stop_turn) if agy_decision else False,
        )
        if settled is None:
            return Response(status_code=status.HTTP_200_OK)
        return Response(
            content=settled.model_dump_json(),
            media_type="application/json",
        )

    def _require_bound_runner_or_local_owner(
        request: Request,
        conv: Conversation,
        caller_user_id: str | None,
    ) -> None:
        from omnigent.server.routes.sessions.routes_peer import _runner_authorized_for_sender

        if _runner_authorized_for_sender(request, conv, runner_tunnel_tokens):
            return
        if auth_provider is None and runner_tunnel_tokens is None:
            return
        raise OmnigentError(
            "Only the session's bound runner may report permission launch status.",
            code=ErrorCode.FORBIDDEN,
        )

    @router.post(
        "/sessions/{session_id}/hooks/agent-control-launch-confirm",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def agent_control_launch_confirm_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """Confirm Antigravity native's launched permission tier as ready on the server."""
        from omnigent.permission_tiers import normalize_permission_tier
        from omnigent.server.permission_tiers import (
            PERMISSION_CAPABILITY_LABEL_KEY,
            PERMISSION_CAPABILITY_VALUE,
            ConfirmedPermissionState,
            publish_permission_tier_state,
            read_permission_state,
            tier_label_key,
        )
        from omnigent.server.routes._errors import session_not_found as _session_not_found

        user_id = _get_user_id(request, auth_provider)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        _require_bound_runner_or_local_owner(request, conv, user_id)
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in agent-control launch-confirm body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("tier"), str):
            raise OmnigentError(
                "agent-control launch-confirm requires a 'tier' string.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            tier = normalize_permission_tier(
                payload["tier"], harness="antigravity-native", legacy=True
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        from omnigent.server.permission_tiers import PERMISSION_STATE_LABEL_KEY

        confirmed = ConfirmedPermissionState(tier, 1, "ready")
        # Only confirm initial unconfirmed launch; never overwrite a live switch or newer revision.
        inserted = await asyncio.to_thread(
            conversation_store.insert_label_if_absent,
            session_id,
            PERMISSION_STATE_LABEL_KEY,
            confirmed.state_label(),
        )
        if inserted != confirmed.state_label():
            return Response(
                content=json.dumps(
                    {"confirmed": False, "reason": "already_confirmed_or_switching"}
                ),
                media_type="application/json",
            )
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {
                tier_label_key("antigravity-native"): tier,
                PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
            },
        )
        from omnigent.agent_controls import (
            PERMISSION_ENTRY_LABEL_KEY,
            decode_permission_entry_label,
        )

        binding = decode_permission_entry_label(conv.labels.get(PERMISSION_ENTRY_LABEL_KEY))
        publish_permission_tier_state(
            session_id,
            confirmed,
            permission_entry=binding["tier"] if binding is not None else "",
        )
        return Response(
            content=json.dumps({"confirmed": True, "tier": tier, "revision": confirmed.revision}),
            media_type="application/json",
        )

    @router.post(
        "/sessions/{session_id}/hooks/agent-control-fallback",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def agent_control_fallback_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """Record a customised permission launch failure from the bound runner and notify."""
        from omnigent.agent_controls import (
            AGY_STAMPED_SETTING_LABEL_KEY,
            PERMISSION_ENTRY_LABEL_KEY,
            decode_launch_fallback_plan,
        )
        from omnigent.permission_tiers import AGY_PERMISSION_TIER_LABEL_KEY
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes._errors import session_not_found as _session_not_found
        from omnigent.server.routes._sessions.orchestration import (
            _persist_external_conversation_item,
        )
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.session_collab import collab_owner_for

        user_id = _get_user_id(request, auth_provider)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        _require_bound_runner_or_local_owner(request, conv, user_id)
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in agent-control fallback hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "agent-control fallback hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Derive harness, entry, and recovery strategy strictly from the session's stamped plan.
        stamped_plan = decode_launch_fallback_plan(conv.labels)
        if stamped_plan is None:
            raise OmnigentError(
                "Session has no stamped custom permission fallback plan.",
                code=ErrorCode.INVALID_INPUT,
            )
        harness = str(stamped_plan.get("harness") or "")
        entry_id = str(stamped_plan.get("entry") or "")
        strategy = str(stamped_plan.get("strategy") or "default_stance")
        if not harness or not entry_id:
            raise OmnigentError(
                "Stamped permission fallback plan is incomplete.",
                code=ErrorCode.INVALID_INPUT,
            )
        host = str(payload.get("host") or "host")[:128]
        message = str(
            payload.get("message") or "Agent rejected the customised permission setting."
        )[:512]
        retry_succeeded = payload.get("retry_succeeded") is not False

        # Deduplicate repeated fallback reports for the same session launch.
        dedup_key = "omnigent.permission.fallback_reported"
        dedup_val = f"{harness}:{entry_id}"
        existing_dedup = await asyncio.to_thread(
            conversation_store.insert_label_if_absent,
            session_id,
            dedup_key,
            dedup_val,
        )
        if existing_dedup != dedup_val or conv.labels.get(dedup_key) == dedup_val:
            return Response(
                content=json.dumps({"recorded": False, "deduplicated": True}),
                media_type="application/json",
            )

        prefs_store = user_preferences_store or getattr(
            request.app.state, "user_preferences_store", None
        )
        if prefs_store is not None:
            owner_id = await asyncio.to_thread(
                collab_owner_for, conv, conversation_store, permission_store
            )
            await asyncio.to_thread(
                prefs_store.record_agent_control_failure,
                owner_id or RESERVED_USER_LOCAL,
                harness=harness,
                entry_id=entry_id,
                host=host,
                message=message,
            )

        # Persist recovered setting on the session when the fallback retry succeeded.
        if retry_succeeded and harness == "antigravity-native":
            fallback_tier = str(stamped_plan.get("fallback_tier") or "ask")
            label_updates: dict[str, str] = {
                AGY_PERMISSION_TIER_LABEL_KEY: fallback_tier,
                AGY_STAMPED_SETTING_LABEL_KEY: "",
            }
            if PERMISSION_ENTRY_LABEL_KEY in (conv.labels or {}):
                label_updates[PERMISSION_ENTRY_LABEL_KEY] = ""
            await asyncio.to_thread(conversation_store.set_labels, session_id, label_updates)

        if retry_succeeded:
            fallback_note = (
                "restarted with the built-in setting"
                if strategy == "builtin"
                else "restarted with the agent's default stance (asks for approval)"
            )
            notice_text = (
                f"Custom permission setting {entry_id!r} failed on {host}: {message} "
                f"Omnigent {fallback_note}."
            )
        else:
            notice_text = (
                f"Custom permission setting {entry_id!r} failed on {host}: {message} "
                "The fallback retry also failed."
            )
        await _persist_external_conversation_item(
            session_id,
            conv,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "error",
                    "item_data": {
                        "source": "execution",
                        "code": "agent_control_fallback",
                        "message": notice_text,
                        "level": "warning",
                    },
                },
            ),
            conversation_store,
        )
        return Response(
            content=json.dumps({"recorded": True, "notice": notice_text}),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/cursor-permission-request ─

    @router.post(
        "/sessions/{session_id}/hooks/cursor-permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def cursor_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Cursor-native tool-approval hook (TUI → web elicitation).

        Receives a tool-approval prompt detected on the ``cursor-agent`` TUI
        pane by the runner-side mirror
        (:mod:`omnigent.harnesses.cursor_native.permissions`), publishes the standard
        ``response.elicitation_request`` event for the web UI, then parks for
        the session ``approval`` verdict — the same registry / publish /
        cleanup path as the Codex- and Claude-native hooks, so pending badges
        and disconnect handling stay consistent across native harnesses. An
        empty ``200`` (no web verdict — the prompt was answered in the TUI, or
        the wait timed out) leaves cursor's native prompt authoritative.

        :param request: FastAPI request carrying the detected prompt
            (``elicitation_id`` plus the ``message`` / ``content_preview`` /
            ``operation_type`` to render).
        :param session_id: Omnigent conversation id from the URL path.
        :returns: An ``ElicitationResult`` (``{"action": …}``) on a web
            verdict, or ``200`` with empty body on TUI-resolution / timeout /
            disconnect.
        :raises OmnigentError: 404 if the session does not exist, 400 if the
            body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in cursor permission hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Cursor permission hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise OmnigentError(
                "Cursor permission hook body must include 'elicitation_id'.",
                code=ErrorCode.INVALID_INPUT,
            )
        message = payload.get("message")
        if not isinstance(message, str) or not message:
            message = "Cursor wants approval to run a tool"
        content_preview = payload.get("content_preview")
        if not isinstance(content_preview, str):
            content_preview = None
        operation_type = payload.get("operation_type")
        if not isinstance(operation_type, str) or not operation_type:
            operation_type = "tool"
        # Structured AskQuestion payload (cursor's multiple-choice tool): when
        # present, stamp it as the ``ask_user_question`` extra so the web UI
        # renders the interactive form from it directly. ``content_preview`` is
        # hard-capped at 1024 chars, which truncates a multi-question payload and
        # breaks the preview-parse fallback — the structured field has no such
        # cap and is the authoritative source the UI consumes when present.
        extras: dict[str, Any] = {}
        ask_user_question = payload.get("ask_user_question")
        if isinstance(ask_user_question, dict) and isinstance(
            ask_user_question.get("questions"), list
        ):
            extras["ask_user_question"] = ask_user_question
        params = ElicitationRequestParams(
            mode="form",
            message=message,
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name="cursor_native_permission",
            content_preview=content_preview,
            **extras,
        )
        from omnigent.server.routes import sessions as _sf

        cursor_class = classify_approval_class(params)
        cursor_decision, _ = await _resolve_hook_card_decision(
            session_id, cursor_class, params=params.model_dump(mode="json")
        )
        if cursor_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                params,
                session_id=session_id,
                decision=cursor_decision,
                conversation_store=conversation_store,
                is_async=False,
            )
        cursor_timeout_s = (
            min(cursor_decision.timeout_s, float(_sf._CURSOR_NATIVE_PERMISSION_HOOK_TIMEOUT_S))
            if cursor_decision is not None
            else float(_sf._CURSOR_NATIVE_PERMISSION_HOOK_TIMEOUT_S)
        )
        cursor_timeout_policy = (
            HarnessTimeoutPolicy(
                timeout_s=cursor_timeout_s,
                timeout_action=cursor_decision.timeout_action,
                approval_class=cursor_decision.approval_class,
                window_label=format_expiry_window(cursor_timeout_s),
            )
            if cursor_decision is not None
            else None
        )

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=cursor_timeout_s,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name=f"Cursor({operation_type})",
            timeout_policy=cursor_timeout_policy,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        is_timeout_verdict = bool((result.meta or {}).get("omnigent_timeout"))
        if result.action == "decline" and (
            not is_timeout_verdict or (cursor_decision is not None and cursor_decision.stop_turn)
        ):
            # Explicit user decline: interrupt the native harness before
            # returning the decline so the abort signal arrives first.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        return Response(
            content=json.dumps(result.model_dump(exclude_none=True)),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/native-permission-request ─

    @router.post(
        "/sessions/{session_id}/hooks/native-permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def native_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Generic native-TUI tool-approval hook (TUI → web elicitation).

        The vendor-agnostic counterpart of
        :func:`cursor_permission_request_hook`, used by the hermes- and
        goose-native approval mirrors. The runner-side mirror detects the
        vendor's in-terminal approval prompt, POSTs it here, and the server
        publishes ``response.elicitation_request`` and parks for the web verdict
        — the same registry/publish/cleanup path as the cursor/codex/claude
        hooks. An empty ``200`` (TUI answered, or timeout) leaves the vendor's
        native prompt authoritative.

        Unlike the cursor hook, the card label / policy name come from the
        payload (``agent`` / ``policy_name``) so a Hermes or Goose approval is
        labelled as such, not "Cursor".

        :param request: FastAPI request carrying the detected prompt
            (``elicitation_id``, ``message``, ``content_preview``,
            ``operation_type``, optional ``agent`` / ``policy_name``).
        :param session_id: Omnigent conversation id from the URL path.
        :returns: An ``ElicitationResult`` (``{"action": …}``) on a web verdict,
            or ``200`` with empty body on TUI-resolution / timeout / disconnect.
        :raises OmnigentError: 404 if the session does not exist, 400 if the
            body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in native permission hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Native permission hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise OmnigentError(
                "Native permission hook body must include 'elicitation_id'.",
                code=ErrorCode.INVALID_INPUT,
            )
        agent = payload.get("agent")
        if not isinstance(agent, str) or not agent:
            agent = "Agent"
        message = payload.get("message")
        if not isinstance(message, str) or not message:
            message = f"{agent} wants approval to run a tool"
        content_preview = payload.get("content_preview")
        if not isinstance(content_preview, str):
            content_preview = None
        operation_type = payload.get("operation_type")
        if not isinstance(operation_type, str) or not operation_type:
            operation_type = "tool"
        policy_name = payload.get("policy_name")
        if not isinstance(policy_name, str) or not policy_name:
            policy_name = "native_permission"
        extras: dict[str, Any] = {}
        native_delivery = payload.get("native_delivery")
        if native_delivery is not None:
            if (
                policy_name != "kiro_native_permission"
                or not isinstance(native_delivery, dict)
                or native_delivery.get("state") not in ("ready", "unconfirmed")
                or not isinstance(native_delivery.get("attempt"), str)
                or not native_delivery["attempt"]
                or (
                    native_delivery["state"] == "unconfirmed"
                    and native_delivery.get("action") not in ("accept", "decline", "cancel")
                )
            ):
                raise OmnigentError(
                    "Invalid native delivery attempt.", code=ErrorCode.INVALID_INPUT
                )
            extras["native_delivery"] = native_delivery
        ask_user_question = payload.get("ask_user_question")
        if isinstance(ask_user_question, dict) and isinstance(
            ask_user_question.get("questions"), list
        ):
            extras["ask_user_question"] = ask_user_question
        params = ElicitationRequestParams(
            mode="form",
            message=message,
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name=policy_name,
            content_preview=content_preview,
            **extras,
        )
        from omnigent.server.routes import sessions as _sf

        native_class = classify_approval_class(params)
        native_decision, _ = await _resolve_hook_card_decision(
            session_id, native_class, params=params.model_dump(mode="json")
        )
        if native_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                params,
                session_id=session_id,
                decision=native_decision,
                conversation_store=conversation_store,
                is_async=False,
            )
        native_timeout_s = (
            min(native_decision.timeout_s, float(_sf._NATIVE_PERMISSION_HOOK_TIMEOUT_S))
            if native_decision is not None
            else float(_sf._NATIVE_PERMISSION_HOOK_TIMEOUT_S)
        )
        native_timeout_policy = (
            HarnessTimeoutPolicy(
                timeout_s=native_timeout_s,
                timeout_action=native_decision.timeout_action,
                approval_class=native_decision.approval_class,
                window_label=format_expiry_window(native_timeout_s),
            )
            if native_decision is not None
            else None
        )

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=native_timeout_s,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name=f"{agent}({operation_type})",
            timeout_policy=native_timeout_policy,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        is_timeout_verdict = bool((result.meta or {}).get("omnigent_timeout"))
        if (
            result.action == "decline"
            and native_delivery is None
            and (
                not is_timeout_verdict
                or (native_decision is not None and native_decision.stop_turn)
            )
        ):
            # Explicit user decline: interrupt the native harness before
            # returning the decline so the abort signal arrives first.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        result_payload = result.model_dump(exclude_none=True)
        if native_delivery is not None:
            result_payload["native_delivery_attempt"] = native_delivery["attempt"]
        return Response(
            content=json.dumps(result_payload),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/pi-extension-ui ─

    @router.post(
        "/sessions/{session_id}/hooks/pi-extension-ui",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def pi_extension_ui_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """Pi-native extension UI hook (TUI wrap → web elicitation)."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in Pi extension UI hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "Pi extension UI hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id.startswith("elicit_pi_"):
            raise OmnigentError(
                "Pi extension UI hook 'elicitation_id' must start with 'elicit_pi_'.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = _client_supplied_hook_elicitation_id(
            {"_omnigent_elicitation_id": elicitation_id}, session_id
        )
        raw_request = payload.get("request")
        if not isinstance(raw_request, dict):
            raise OmnigentError(
                "Pi extension UI hook body must include a 'request' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            params = to_elicitation_params(raw_request)
        except ValueError as exc:
            raise OmnigentError(
                str(exc),
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        from omnigent.server.routes import sessions as _sf

        pi_ui_class = classify_approval_class(params)
        pi_ui_decision, _ = await _resolve_hook_card_decision(
            session_id, pi_ui_class, params=params.model_dump(mode="json")
        )
        if pi_ui_decision is not None:
            await asyncio.to_thread(
                _prepare_hook_card_advice,
                params,
                session_id=session_id,
                decision=pi_ui_decision,
                conversation_store=conversation_store,
                is_async=False,
                tool_input=raw_request,
            )
        raw_pi_ui_timeout = timeout_seconds(raw_request) or _sf._PI_EXTENSION_UI_HOOK_TIMEOUT_S
        pi_ui_timeout_s = min(
            raw_pi_ui_timeout,
            float(_sf._PI_EXTENSION_UI_HOOK_TIMEOUT_S),
            pi_ui_decision.timeout_s
            if pi_ui_decision is not None
            else float(_sf._PI_EXTENSION_UI_HOOK_TIMEOUT_S),
        )
        pi_ui_timeout_policy = (
            HarnessTimeoutPolicy(
                timeout_s=pi_ui_timeout_s,
                timeout_action=pi_ui_decision.timeout_action,
                approval_class=pi_ui_decision.approval_class,
                window_label=format_expiry_window(pi_ui_timeout_s),
            )
            if pi_ui_decision is not None
            else None
        )

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=pi_ui_timeout_s,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name="Pi(extension_ui)",
            tool_input=raw_request,
            timeout_policy=pi_ui_timeout_policy,
        )
        return Response(
            content=json.dumps(to_ui_response(raw_request, result)),
            media_type="application/json",
        )

    async def _route_subagent_catalog(session_id: str) -> dict[str, list[str]] | None:
        """
        Fetch the session's live model catalog for subagent routing.

        :param session_id: Parent session/conversation id.
        :returns: Worker → servable model ids, or ``None`` when the runner
            is unreachable (callers fall back to the static table).
        """
        from omnigent.server.smart_routing import fetch_runner_models

        try:
            runner_client = await _get_runner_client(
                session_id, runner_router or get_server_runner_router()
            )
            if runner_client is None:
                return None
            return await fetch_runner_models(session_id, runner_client)
        except Exception:
            _logger.debug(
                "route-subagent: live catalog unavailable for session=%s",
                session_id,
                exc_info=True,
            )
            return None

    @router.post(
        "/sessions/{session_id}/hooks/route-subagent",
        # Internal runner relay — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def route_subagent_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Decide the model/harness a native subagent spawn may use.

        The runner's loopback router (advertised to harness
        ``PreToolUse`` hooks via ``subagent_router.json``) relays here
        because ``RuntimeCaps.routing_client`` only lives in the server
        process. Request and response follow the frozen route-subagent
        contract; every routed verdict also lands as a
        ``routing_decision`` transcript item.

        The session's subagent-routing switch is two-state and re-read on
        every call (it is togglable mid-session): only an explicit ``"on"``
        routes, and every other session gets its spawn allowed unchanged
        without calling the router. Sessions that start on Smart Routing
        are stamped ``"on"`` at create, so nothing is inherited here.
        Candidate models stay inside the session's own harness family
        unless the session started in auto-harness mode.

        :param request: FastAPI request — body is the route-subagent
            request JSON.
        :param session_id: Parent session/conversation id from the path.
        :returns: The route-subagent decision as JSON.
        :raises OmnigentError: 400 when the body is not a JSON object or
            omits ``harness``.
        """
        from omnigent.runner.subagent_routing import (
            SubagentRouteDecision,
            SubagentRouteRequest,
            auto_harness_session,
            resolve_subagent_route,
            store_persister,
            subagent_routing_enabled,
        )
        from omnigent.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

        user_id = _get_user_id(request, auth_provider)
        # LEVEL_EDIT, like POST /events: a routed verdict mutates the session
        # (a persisted ``routing_decision`` item, and on the sibling route-turn
        # relay a ``model_override`` pin). A read-only viewer must not be able
        # to steer somebody else's spawns.
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in route-subagent body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "route-subagent body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            route_request = SubagentRouteRequest.from_payload(payload)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        # A relayed spawn is evidence the harness ran its routing hook, but it
        # is deliberately NOT turned into a clear here: the same warning code
        # also carries the spawn-audit verdict ("started on a model the router
        # never approved"), which a relay does not disprove — and every spawn
        # that produces such a verdict is itself relayed, so clearing here
        # wiped exactly the warnings the publisher had just raised (it only
        # re-posts on a transition, so the wipe was permanent). The publisher
        # owns the clear: its next check sees the canary and posts the repair.

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        parent = None
        if conv is not None and conv.parent_conversation_id is not None:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, conv.parent_conversation_id
            )
        if conv is None or not subagent_routing_enabled(conv.subagent_routing_override):
            # Allowed unchanged, and deliberately not persisted: an
            # unrouted spawn is not a decision worth a transcript item.
            _logger.info(
                "route-subagent: subagent routing disabled for session=%s harness=%s",
                session_id,
                route_request.harness,
            )
            unrouted = SubagentRouteDecision(
                action="allow",
                rationale="subagent routing disabled for this session",
            )
            return Response(
                content=json.dumps(unrouted.to_payload()),
                media_type="application/json",
            )

        # Only a session started in auto-harness mode may be moved across
        # harness families; everyone else is offered their own family, so a
        # Claude Code session never gets a Codex suggestion.
        cross_harness = auto_harness_session(conv, parent)
        # Which families the spawn may land on decides which router can serve it:
        # off the Unity Gateway the built-in judge answers, from the live catalog
        # alone (the static table's databricks-* ids are unreachable there).
        gateway_backed = await _spawn_gateway_backed(
            request,
            conv,
            (AUTO_NATIVE_ROUTING_HARNESSES if cross_harness else (route_request.harness,)),
        )
        # Offer the live catalog: the static table lags model generations, and
        # a pick the workspace serves must not look unservable and get
        # substituted down a tier.
        catalog = await _route_subagent_catalog(session_id)
        decision = await resolve_subagent_route(
            session_id,
            route_request,
            caps=get_caps(),
            catalog=catalog,
            cross_harness=cross_harness,
            gateway_backed=gateway_backed,
            allow_static_fallback=gateway_backed,
            persist=store_persister(session_id, conversation_store),
        )
        return Response(
            content=json.dumps(decision.to_payload()),
            media_type="application/json",
        )

    @router.post(
        "/sessions/{session_id}/hooks/route-turn",
        # Internal runner relay — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def route_turn_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Decide the model a session's first real prompt should run on.

        The in-harness sibling of ``route-subagent``: a harness
        ``UserPromptSubmit`` hook relays here (through the runner's
        loopback endpoint, advertised as ``turn_router.json``) because
        ``RuntimeCaps.routing_client`` only lives in the server process.
        It closes the bare-launch gap — a session started with no prompt,
        whose first message is typed straight into the TUI and so is
        invisible to the composer turn gate. Everything else about routing
        is unchanged: same decision seam, same chip, same
        ``model_override`` pin, and that pin is what stops a session from
        ever routing twice.

        :param request: FastAPI request — body is the route-turn request
            JSON.
        :param session_id: Session/conversation id from the path.
        :returns: The route-turn decision as JSON.
        :raises OmnigentError: 400 when the body is not a JSON object or
            omits ``harness`` / ``prompt``.
        """
        from omnigent.runner.turn_routing import (
            TurnRouteRequest,
            decision_scope,
            resolve_turn_route,
        )
        from omnigent.server.routes._sessions.helpers import _resolve_harness_async
        from omnigent.server.routes._sessions.orchestration import (
            _native_turn_catalog,
            _publish_routed_model,
            _stamp_routing_decision_label,
            _unavailable_routing_card,
        )
        from omnigent.server.smart_routing import route_turn as _route_turn_seam

        user_id = _get_user_id(request, auth_provider)
        # LEVEL_EDIT, like POST /events: this route writes ``model_override``
        # for the rest of the session and persists a decision item. LEVEL_READ
        # let a read-only viewer repin somebody else's model.
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise OmnigentError(
                f"Invalid JSON in route-turn body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise OmnigentError(
                "route-turn body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            route_request = TurnRouteRequest.from_payload(payload)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        parent = None
        if conv is not None and conv.parent_conversation_id is not None:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, conv.parent_conversation_id
            )
        runner_client = None
        catalog = None
        if conv is not None:
            try:
                runner_client = await _get_runner_client(
                    session_id, runner_router or get_server_runner_router()
                )
                catalog = await _native_turn_catalog(session_id, conv, runner_client)
            except Exception:
                _logger.debug(
                    "route-turn: live catalog unavailable for session=%s",
                    session_id,
                    exc_info=True,
                )

        # This pane's own family decides which router can serve its first turn.
        # A create off the Unity Gateway now succeeds (the built-in judge answers),
        # so this hook must make the same choice the composer path does.
        turn_gateway_backed = (
            await _spawn_gateway_backed(request, conv, (route_request.harness,))
            if conv is not None
            else True
        )

        async def _route(
            harness: str | None, prompt: str
        ) -> tuple[str | None, dict[str, Any] | None]:
            return await _route_turn_seam(
                harness,
                prompt,
                session_id=session_id,
                runner_client=runner_client,
                catalog=catalog,
                gateway_backed=turn_gateway_backed,
                allow_static_fallback=turn_gateway_backed,
            )

        async def _pin(model: str) -> bool:
            try:
                await asyncio.to_thread(
                    conversation_store.update_conversation,
                    session_id,
                    model_override=model,
                )
            except (OSError, ValueError):
                _logger.warning(
                    "route-turn: could not pin model_override for session=%s",
                    session_id,
                    exc_info=True,
                )
                return False
            _publish_routed_model(session_id, model)
            return True

        async def _persist(model: str, verdict: dict[str, Any]) -> None:
            decision_id = await _emit_server_routing_decision(
                session_id,
                conversation_store,
                model,
                verdict,
                scope=decision_scope(),
                harness=route_request.harness,
            )
            await _stamp_routing_decision_label(session_id, conversation_store, decision_id)

        async def _record_decline(cause: str) -> None:
            """Persist the declined chip for a failed routing call.

            The card, not the label: a failure must stay visible without
            claiming the route-once gate, or one outage would make this the
            session's routing decision forever.
            """
            model, verdict = _unavailable_routing_card(cause)
            await _emit_server_routing_decision(
                session_id,
                conversation_store,
                model,
                verdict,
                scope=decision_scope(),
                harness=route_request.harness,
            )

        async def _reuse_create_route() -> bool:
            """Claim the create-time decision as this session's routing decision.

            No second chip: the create's own row already says what was picked,
            and the pane launched on it. Claiming the route-once label is what
            makes this the session's decision, so a later prompt does not ask
            again.

            :returns: ``True`` when the create's decision was claimed.
            """
            decision_id = await asyncio.to_thread(
                _create_route_decision_id, session_id, conversation_store
            )
            if decision_id is None:
                return False
            await _stamp_routing_decision_label(session_id, conversation_store, decision_id)
            return True

        parent_harness = await _resolve_harness_async(parent) if parent is not None else None
        decision = await resolve_turn_route(
            session_id,
            route_request,
            conv=conv,
            parent=parent,
            # A pinned routed parent confines its spawns to its own family, so
            # the pane's own family is not the only one that matters.
            parent_harness=parent_harness,
            route_turn=_route,
            reuse_create_route=_reuse_create_route,
            pin=_pin,
            persist=_persist,
            record_decline=_record_decline,
        )
        _logger.info(
            "route-turn: session=%s harness=%s live_model=%s pinned=%s action=%s model=%s",
            session_id,
            route_request.harness,
            route_request.model,
            conv.model_override if conv is not None else None,
            decision.action,
            decision.model,
        )
        # The rationale paraphrases the user's prompt, so it stays off INFO —
        # the same invariant ``omnigent.server.smart_routing`` keeps at each of
        # its own three log sites.
        _logger.debug("route-turn: session=%s rationale=%s", session_id, decision.rationale)
        return Response(
            content=json.dumps(decision.to_payload()),
            media_type="application/json",
        )
