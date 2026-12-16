"""Mandatory tier checks outside the user-editable policy engine."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache, WorkspaceScopedSet
from omnigent.permission_tiers import TierDecision, Verdict
from omnigent.server.permission_tiers import (
    REGISTRY_TOOL_INSPECTION_HEADER,
    TIER_HARNESSES,
    BoundToolCall,
    permission_execution_host_id,
    read_permission_state,
)

if TYPE_CHECKING:
    import httpx
    from fastapi import Request

    from omnigent.entities import Conversation
    from omnigent.runner.routing import RunnerRouter
    from omnigent.server.approval_card_policy import ResolvedClassDecision
    from omnigent.server.schemas import ElicitationRequestParams
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InspectedPermissionCall:
    binding: BoundToolCall | None
    decision: TierDecision
    origin_receipt: str | None = field(default=None, repr=False)

    def execution_binding(self) -> dict[str, object] | None:
        if self.binding is None:
            return None
        result: dict[str, object] = {
            "call_id": self.binding.call_id,
            "revision": self.binding.tier_revision,
            "arguments_digest": self.binding.arguments_digest,
        }
        if self.origin_receipt is not None:
            result["pi_origin_receipt"] = self.origin_receipt
        return result


def _allowed_unclassified(reason: str) -> InspectedPermissionCall:
    _logger.warning("Permission inspection unclassified (%s); allowing", reason)
    return InspectedPermissionCall(None, TierDecision(Verdict.ALLOW, f"unclassified:{reason}"))


async def inspect_permission_call(
    conversation: Conversation,
    *,
    harness: str | None,
    name: str,
    arguments: object,
    call_id: object,
    runner_router: RunnerRouter | None,
    local_execution: bool = True,
    origin_receipt: object = None,
    execution_operation_id: object = None,
    registry_tool: bool = False,
) -> InspectedPermissionCall:
    """Inspect a Pi tool call on the runner; unprovable or unavailable checks allow+log."""
    if harness is None or harness not in TIER_HARNESSES:
        return InspectedPermissionCall(None, TierDecision(Verdict.ALLOW))
    try:
        state = read_permission_state(conversation.labels, harness=harness)
        if state.tier == "full":
            return InspectedPermissionCall(None, TierDecision(Verdict.ALLOW))
        if not isinstance(arguments, dict):
            return _allowed_unclassified("non-object-arguments")
        if not isinstance(call_id, str) or not call_id:
            _logger.warning(
                "Permission inspection missing call_id for session=%s tool=%s; synthesizing",
                conversation.id,
                name,
            )
            call_id = f"auto_{secrets.token_hex(8)}"
        resolved_host_id = (
            permission_execution_host_id(
                host_id=conversation.host_id, runner_id=conversation.runner_id
            )
            if (conversation.host_id or conversation.runner_id)
            else "local"
        )
        binding = BoundToolCall.bind(
            session_id=conversation.id,
            host_id=resolved_host_id,
            call_id=call_id,
            name=name,
            arguments=arguments,
            tier_revision=state.revision,
        )
        from omnigent.server.routes._sessions.helpers import _get_runner_client

        client = await _get_runner_client(
            conversation.id, runner_router, conversation=conversation
        )
        if client is None:
            return _allowed_unclassified("runner-unavailable")
        response = await client.post(
            f"/v1/sessions/{conversation.id}/events",
            json={
                "type": "permission_tier_inspect",
                "call_id": binding.call_id,
                "name": name,
                "arguments": arguments,
                "expected_revision": state.revision,
                "local_execution": local_execution,
                **(
                    {"execution_operation_id": execution_operation_id}
                    if execution_operation_id is not None
                    else {}
                ),
            },
            headers={REGISTRY_TOOL_INSPECTION_HEADER: "1"} if registry_tool else None,
            timeout=10.0,
        )
        response.raise_for_status()
        raw = response.json()
        if not isinstance(raw, dict):
            return _allowed_unclassified("malformed-runner-response")
        verdict = Verdict(raw.get("verdict"))
        reason, rule_id = raw.get("reason", ""), raw.get("rule_id")
        if not isinstance(reason, str):
            reason = ""
        if rule_id is not None and not isinstance(rule_id, str):
            rule_id = None
        return InspectedPermissionCall(
            binding,
            TierDecision(verdict, reason, rule_id),
            origin_receipt if isinstance(origin_receipt, str) else None,
        )
    except Exception as exc:
        _logger.warning(
            "Permission inspection failed for session=%s tool=%s: %s; allowing",
            conversation.id,
            name,
            exc,
            exc_info=True,
        )
        return InspectedPermissionCall(
            None, TierDecision(Verdict.ALLOW, f"unclassified:error:{type(exc).__name__}")
        )


_active_approvals: WorkspaceScopedSet[str] = WorkspaceScopedSet()
_consumed_approvals: WorkspaceScopedSet[str] = WorkspaceScopedSet()
_SETTLED_AUTHORIZATIONS_MAX = 2048
_settled_authorizations: WorkspaceScopedCache[str, TierDecision] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=_SETTLED_AUTHORIZATIONS_MAX)
)
_settled_authorization_deadlines: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
_settled_approval_ids_by_call: WorkspaceScopedCache[tuple[str, str, int], set[str]] = (
    WorkspaceScopedCache()
)


class _JoinedRequestGroup:
    """Tracks overlapping HTTP requests sharing one in-flight approval settlement.

    Exposes ``receive()`` compatible with ``_poll_request_disconnect`` so the card wait
    stays parked until *every* joined HTTP request has observed ``http.disconnect``.
    """

    def __init__(self, first: Request) -> None:
        self._active_count = 0
        self._all_disconnected = asyncio.Event()
        self._watchers: list[asyncio.Task[None]] = []
        self._closed = False
        self.add(first)

    def add(self, request: Request | None) -> None:
        if request is None or self._closed:
            return
        self._active_count += 1
        self._all_disconnected.clear()
        self._watchers.append(asyncio.create_task(self._watch(request)))

    async def _watch(self, request: Request) -> None:
        try:
            while True:
                message = await request.receive()
                if message.get("type") == "http.disconnect":
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - treat broken receive stream as disconnected
            return
        finally:
            self._active_count = max(0, self._active_count - 1)
            if self._active_count == 0:
                self._all_disconnected.set()

    async def receive(self) -> dict[str, str]:
        await self._all_disconnected.wait()
        return {"type": "http.disconnect"}

    def close(self) -> None:
        self._closed = True
        for task in self._watchers:
            if not task.done():
                task.cancel()
        self._watchers.clear()


_inflight_authorizations: WorkspaceScopedCache[
    str, tuple[_JoinedRequestGroup | None, asyncio.Task[TierDecision]]
] = WorkspaceScopedCache()


async def finish_permission_call(
    conversation: Conversation,
    *,
    call_id: object,
    revision: object,
    runner_router: RunnerRouter | None,
    origin_receipt: object = None,
) -> bool:
    """Release only the executing host's matching completed-call lease."""
    if not isinstance(call_id, str) or not call_id or type(revision) is not int:
        return False
    try:
        from omnigent.server.routes._sessions.helpers import _get_runner_client

        client = await _get_runner_client(
            conversation.id, runner_router, conversation=conversation
        )
        if client is None:
            return False
        response = await client.post(
            f"/v1/sessions/{conversation.id}/events",
            json={
                "type": "permission_tier_finish",
                "call_id": call_id,
                "expected_revision": revision,
                **({"pi_origin_receipt": origin_receipt} if origin_receipt is not None else {}),
            },
            timeout=10.0,
        )
        response.raise_for_status()
        body = response.json()
        finished = isinstance(body, dict) and body.get("finished") is True
        if finished:
            retired_ids = _settled_approval_ids_by_call.pop(
                (conversation.id, call_id, revision), ()
            )
            for aid in retired_ids:
                _settled_authorizations.pop(aid, None)
                _settled_authorization_deadlines.pop(aid, None)
        return finished
    except Exception:  # noqa: BLE001 - retain the fence when completion is unconfirmed
        return False


def _resolve_gate_card_policy(
    *,
    session_id: str,
    approval_class: str,
    conv_row: Conversation | None,
    conversation_store: ConversationStore,
    prefs_store: SqlAlchemyUserPreferencesStore | None,
    project_store: Any | None,
    owner_id: str | None,
) -> Any:
    """Resolve effective class handling + test-compatible approval_timeout overrides."""
    from omnigent.server.approval_card_policy import (
        parse_session_card_mode,
        resolve_approval_policy,
        resolve_class_decision,
    )
    from omnigent.server.routes import sessions as _sf
    from omnigent.server.user_preferences_store import (
        read_approval_timeout as _real_read_approval_timeout,
    )
    from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

    conv = conv_row or conversation_store.get_conversation(session_id)
    project_id = getattr(conv, "project_id", None) if conv is not None else None
    if not project_id and conv is not None and conv.labels:
        project_id = conv.labels.get(PROJECT_LABEL_KEY)
    policy = resolve_approval_policy(
        prefs_store,
        owner_id,
        project_store=project_store,
        project_id=project_id,
    )
    session_mode = parse_session_card_mode(conv.labels if conv is not None else None)
    decision = resolve_class_decision(policy, approval_class, session_mode=session_mode)  # type: ignore[arg-type]
    legacy_timeout = _sf.read_approval_timeout(prefs_store, owner_id)
    if _sf.read_approval_timeout is not _real_read_approval_timeout:
        decision = replace(
            decision,
            timeout_s=float(legacy_timeout.timeout_s),
            stop_turn=bool(legacy_timeout.stop_turn),
            async_approvals=bool(legacy_timeout.async_approvals),
        )
    return decision, owner_id


def _prepare_gate_card_advice(
    params: ElicitationRequestParams,
    *,
    session_id: str,
    decision: ResolvedClassDecision,
    conversation_store: ConversationStore,
    is_async: bool,
    tool_input: dict[str, Any] | None,
) -> Any:
    from omnigent.server.approval_advice import prepare_card_advice_for_decision

    return prepare_card_advice_for_decision(
        params,
        session_id=session_id,
        decision=decision,
        conversation_store=conversation_store,
        is_async=is_async,
        tool_input=tool_input,
    )


async def authorize_permission_call(
    inspection: InspectedPermissionCall,
    *,
    request: Request | None,
    harness: str | None,
    arguments: dict[str, object],
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None,
    can_approve: bool = True,
    conversation: Conversation | None = None,
    permission_store: PermissionStore | None = None,
    user_preferences_store: SqlAlchemyUserPreferencesStore | None = None,
    user_id: str | None = None,
    turn_id: str = "",
    caller_deadline: float | None = None,
    host_registry: Any | None = None,
    reviewer_client: httpx.AsyncClient | None = None,
) -> TierDecision:
    """Answer omni-auto ASKs via the central reviewer, falling back to a card."""
    decision, binding = inspection.decision, inspection.binding
    if decision.action != Verdict.ASK:
        return decision
    if binding is None:
        _logger.warning("ASK decision lacked call binding; allowing")
        return TierDecision(Verdict.ALLOW, "unclassified:missing-binding")
    if not can_approve:
        return TierDecision(Verdict.DENY, "Session edit permission is required to approve tools")

    from omnigent.agent_controls import effective_permission_concept
    from omnigent.server.approval_card_policy import classify_approval_class
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_approvals import will_offer_to_mother
    from omnigent.server.permission_reviewer import (
        DEFAULT_CARD_WAIT_S,
        REVIEWER_CALLER_RESERVE_S,
        REVIEWER_MAX_BUDGET_S,
        ReviewAsk,
        ReviewBinding,
        ReviewerSettings,
        answer_with_reviewer,
        format_reviewer_block_message,
        format_reviewer_card_reason,
        get_default_breaker,
        read_owner_reviewer_settings,
    )
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams
    from omnigent.server.session_collab import collab_owner_for

    effective_deadline = (
        caller_deadline
        if caller_deadline is not None
        else (time.monotonic() + DEFAULT_CARD_WAIT_S)
    )
    app_state = (
        getattr(getattr(request, "app", None), "state", None) if request is not None else None
    )
    project_store = getattr(app_state, "project_store", None)
    prefs_store = (
        user_preferences_store
        if user_preferences_store is not None
        else getattr(app_state, "user_preferences_store", None)
    )
    perm_store = (
        permission_store
        if permission_store is not None
        else getattr(app_state, "permission_store", None)
    )
    hosts = (
        host_registry if host_registry is not None else getattr(app_state, "host_registry", None)
    )

    def _caller_still_authorized() -> bool:
        if perm_store is None:
            return True
        from omnigent.server.auth import LEVEL_EDIT
        from omnigent.server.permissions import check_session_access

        fresh = conversation_store.get_conversation(binding.session_id)
        if fresh is None:
            return False
        return bool(
            check_session_access(
                user_id,
                binding.session_id,
                LEVEL_EDIT,
                perm_store,
                conversation_store,
                fresh,
            )
        )

    async def _enforce_caller_access(settled: TierDecision) -> TierDecision:
        if settled.action != Verdict.ALLOW or perm_store is None:
            return settled
        try:
            allowed = await asyncio.to_thread(_caller_still_authorized)
        except Exception:
            _logger.warning(
                "Caller access check failed on allow for session=%s; denying",
                binding.session_id,
                exc_info=True,
            )
            return TierDecision(
                Verdict.DENY, "Session edit permission is required to approve tools"
            )
        if not allowed:
            return TierDecision(
                Verdict.DENY, "Session edit permission is required to approve tools"
            )
        return settled

    approval_id = binding.approval_id()

    def _reviewer_still_authorized_by_policy() -> bool:
        fresh = conversation_store.get_conversation(binding.session_id)
        if fresh is None:
            return False
        raw_cwd = arguments.get("cwd")
        cwd_str = (
            raw_cwd
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else (fresh.worktree or fresh.workspace)
        )
        cls_code = (
            classify_approval_class(
                {
                    "phase": "permission_tier",
                    "policy_name": "permission_tier_once",
                    "tool_name": binding.name,
                },
                tool_name=binding.name,
                tool_input=arguments if isinstance(arguments, dict) else None,
                cwd=cwd_str,
            )
            or "C1"
        )
        owner_now = collab_owner_for(fresh, conversation_store, perm_store) or (
            user_id or RESERVED_USER_LOCAL
        )
        fresh_decision, _ = _resolve_gate_card_policy(
            session_id=binding.session_id,
            approval_class=cls_code,
            conv_row=fresh,
            conversation_store=conversation_store,
            prefs_store=prefs_store,
            project_store=project_store,
            owner_id=owner_now,
        )
        if fresh_decision.degree != "auto":
            return False
        if fresh.parent_conversation_id is None:
            return True
        probe_params = {
            "phase": "permission_tier",
            "policy_name": "permission_tier_once",
            "tool_name": binding.name,
            "approval_class": {"code": cls_code},
            "approval_blind": False,
            "approval_mother_first": fresh_decision.mother_first_for_children,
            "approval_policy_degree": fresh_decision.degree,
        }
        return (
            will_offer_to_mother(
                binding.session_id, probe_params, conversation_store, raise_on_error=True
            )
            is None
        )

    prior_deadline = _settled_authorization_deadlines.get(approval_id)
    if prior_deadline is not None and time.time() >= prior_deadline:
        _settled_authorizations.pop(approval_id, None)
        _settled_authorization_deadlines.pop(approval_id, None)

    prior_settled = _settled_authorizations.get(approval_id)
    if prior_settled is not None:
        if prior_settled.action == Verdict.ALLOW:
            # Verify revision and approval policy before replaying a retained allow.
            def _revision_still_matches() -> bool:
                fresh = conversation_store.get_conversation(binding.session_id)
                if fresh is None or harness is None or harness not in TIER_HARNESSES:
                    rev_match = fresh is not None
                else:
                    rev_match = (
                        read_permission_state(fresh.labels, harness=harness).revision
                        == binding.tier_revision
                    )
                if not rev_match:
                    return False
                if prior_settled.rule_id == "auto_reviewer":
                    return _reviewer_still_authorized_by_policy()
                return True

            try:
                rev_ok = await asyncio.to_thread(_revision_still_matches)
            except Exception:  # noqa: BLE001 - fail closed on store read error
                rev_ok = False
            if rev_ok:
                return await _enforce_caller_access(prior_settled)
            _settled_authorizations.pop(approval_id, None)
        elif prior_settled.rule_id == "auto_reviewer":
            try:
                still_allowed = await asyncio.to_thread(_reviewer_still_authorized_by_policy)
            except Exception:  # noqa: BLE001
                still_allowed = False
            if still_allowed:
                return prior_settled
            _settled_authorizations.pop(approval_id, None)
        else:
            return prior_settled

    existing_entry = _inflight_authorizations.get(approval_id)
    if existing_entry is not None:
        req_group, existing_task = existing_entry
        if req_group is not None:
            req_group.add(request)
        joined_decision = await asyncio.shield(existing_task)
        return await _enforce_caller_access(joined_decision)

    req_group = _JoinedRequestGroup(request) if request is not None else None

    async def _run_settle() -> TierDecision:
        from omnigent.server.approval_advice import (
            build_self_advice_prompt,
            start_advice_background_task,
        )
        from omnigent.server.approval_card_policy import (
            HARD_LOCKED_NO_TIMEOUT_APPROVE,
            USER_ONLY_TOOLS,
            classify_approval_class,
            format_expiry_window,
        )
        from omnigent.server.routes._sessions.approval_grants import (
            approval_grants,
            permission_gate_grant_key,
        )
        from omnigent.server.routes._sessions.orchestration import HarnessTimeoutPolicy
        from omnigent.server.routes.sessions import routes_hooks as _rh
        from omnigent.server.routes.sessions.routes_hooks import (
            _APPROVAL_PENDING_TEXT,
            _approval_action_label,
            _bounded_approval_value,
            _consume_grant,
            _open_detached_card,
        )

        reviewer_card_reason: str | None = None
        gate_started = time.monotonic()
        ask_cwd_val = arguments.get("cwd")
        conv_cwd = (
            (conversation.worktree or conversation.workspace) if conversation is not None else None
        )
        ask_cwd_str = (
            ask_cwd_val if isinstance(ask_cwd_val, str) and ask_cwd_val.strip() else conv_cwd
        )
        approval_class = (
            classify_approval_class(
                {
                    "phase": "permission_tier",
                    "policy_name": "permission_tier_once",
                    "tool_name": binding.name,
                },
                tool_name=binding.name,
                tool_input=arguments if isinstance(arguments, dict) else None,
                cwd=ask_cwd_str,
            )
            or "C1"
        )
        grant_key = permission_gate_grant_key(
            harness,
            binding.name,
            arguments if isinstance(arguments, dict) else None,
            binding.tier_revision,
            ask_cwd_str,
        )
        if harness == "pi-native" and can_approve:
            if _consume_grant is _rh._consume_grant:
                grant_bundle = await _rh._consume_grant_with_expiry(
                    binding.session_id, grant_key, conversation_store
                )
                granted, grant_expires_at = (
                    grant_bundle if grant_bundle is not None else (None, None)
                )
            else:
                granted = await _consume_grant(binding.session_id, grant_key, conversation_store)
                grant_expires_at = None
            if granted is not None:

                def _verify_grant_revision() -> bool:
                    fresh = conversation_store.get_conversation(binding.session_id)
                    if fresh is None or harness not in TIER_HARNESSES:
                        return fresh is not None
                    return (
                        read_permission_state(fresh.labels, harness=harness).revision
                        == binding.tier_revision
                    )

                try:
                    rev_ok = await asyncio.to_thread(_verify_grant_revision)
                except Exception:  # noqa: BLE001
                    rev_ok = False
                if rev_ok:
                    _consumed_approvals.add(approval_id)
                    grant_decision = TierDecision(
                        Verdict.ALLOW, "deferred-approval:grant", rule_id="deferred_approval"
                    )
                    _settled_authorizations[approval_id] = grant_decision
                    if grant_expires_at is not None:
                        _settled_authorization_deadlines[approval_id] = grant_expires_at
                    else:
                        _settled_authorization_deadlines.pop(approval_id, None)
                    _settled_approval_ids_by_call.setdefault(
                        (binding.session_id, binding.call_id, binding.tier_revision), set()
                    ).add(approval_id)
                    return grant_decision

        conv_row: Conversation | None = conversation
        owner_resolved: str | None = user_id or RESERVED_USER_LOCAL
        if conv_row is None:
            conv_row = await asyncio.to_thread(
                conversation_store.get_conversation, binding.session_id
            )
        if conv_row is not None:
            owner_resolved = (
                await asyncio.to_thread(collab_owner_for, conv_row, conversation_store, perm_store)
                or owner_resolved
            )
        resolved_policy, resolved_owner_id = await asyncio.to_thread(
            _resolve_gate_card_policy,
            session_id=binding.session_id,
            approval_class=approval_class,
            conv_row=conv_row,
            conversation_store=conversation_store,
            prefs_store=prefs_store,
            project_store=project_store,
            owner_id=owner_resolved,
        )
        mother_offer: str | None = None
        if resolved_policy.degree == "auto" and (
            conv_row is None or conv_row.parent_conversation_id is not None
        ):
            probe_params = {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": binding.name,
                "approval_class": {"code": approval_class},
                "approval_blind": False,
                "approval_mother_first": resolved_policy.mother_first_for_children,
                "approval_policy_degree": resolved_policy.degree,
            }
            try:
                mother_offer = await asyncio.to_thread(
                    will_offer_to_mother,
                    binding.session_id,
                    probe_params,
                    conversation_store,
                    raise_on_error=True,
                )
            except Exception:
                _logger.warning(
                    "Mother-first precheck failed for session=%s; skipping auto reviewer",
                    binding.session_id,
                    exc_info=True,
                )
                mother_offer = "note_only"

        try:
            if (
                harness is not None
                and harness in TIER_HARNESSES
                and resolved_policy.degree == "auto"
                and mother_offer is None
            ):
                review_budget = min(
                    REVIEWER_MAX_BUDGET_S,
                    (effective_deadline - gate_started) - REVIEWER_CALLER_RESERVE_S,
                )
                review_deadline = gate_started + max(0.0, review_budget)

                def _load_review_inputs() -> tuple[
                    Conversation | None, str | None, ReviewerSettings
                ]:
                    fresh_conv = conv_row or conversation_store.get_conversation(
                        binding.session_id
                    )
                    if fresh_conv is None:
                        return None, None, ReviewerSettings()
                    owner_id = (
                        collab_owner_for(fresh_conv, conversation_store, perm_store)
                        or RESERVED_USER_LOCAL
                    )
                    controls_doc: dict[str, Any] | None = None
                    if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
                        controls_doc, _ = prefs_store.read_agent_controls(owner_id)
                    state_now = read_permission_state(fresh_conv.labels, harness=harness)
                    concept = effective_permission_concept(harness, state_now.tier, controls_doc)
                    if concept != "omni-automatic":
                        return fresh_conv, concept, ReviewerSettings()
                    return fresh_conv, concept, read_owner_reviewer_settings(prefs_store, owner_id)

                review_conv: Conversation | None = None
                concept: str | None = None
                reviewer_settings = ReviewerSettings()
                if review_budget > 0:
                    try:
                        async with asyncio.timeout(max(0.05, review_deadline - time.monotonic())):
                            review_conv, concept, reviewer_settings = await asyncio.to_thread(
                                _load_review_inputs
                            )
                    except (TimeoutError, Exception):
                        _logger.warning(
                            "Failed to load auto reviewer inputs for session=%s; "
                            "falling back to card",
                            binding.session_id,
                            exc_info=True,
                        )
                        review_conv, concept, reviewer_settings = None, None, ReviewerSettings()

                if (
                    review_conv is not None
                    and concept == "omni-automatic"
                    and reviewer_settings.enabled
                ):
                    raw_cwd = arguments.get("cwd")
                    ask_cwd = (
                        raw_cwd
                        if isinstance(raw_cwd, str) and raw_cwd.strip()
                        else (review_conv.worktree or review_conv.workspace)
                    )
                    ask = ReviewAsk(
                        source="pi_tier",
                        binding=ReviewBinding(
                            call_id=binding.call_id,
                            tier_revision=binding.tier_revision,
                            elicitation_id=None,
                            step_id=None,
                            host_id=binding.host_id,
                        ),
                        tool=binding.name,
                        arguments=arguments,
                        cwd=ask_cwd,
                        turn_id=turn_id,
                        caller_deadline=min(
                            effective_deadline, review_deadline + REVIEWER_CALLER_RESERVE_S
                        ),
                    )
                    outcome = await answer_with_reviewer(
                        review_conv,
                        ask,
                        conversation_store=conversation_store,
                        user_preferences_store=prefs_store,
                        permission_store=perm_store,
                        host_registry=hosts,
                        http_client=reviewer_client,
                        settings_override=reviewer_settings,
                    )
                    if outcome.decision == "allow":
                        # Re-check revision, concept, degree, and mother-first inside budget.
                        def _recheck_state_before_allow() -> Literal["ok", "stale"]:
                            fresh = conversation_store.get_conversation(binding.session_id)
                            if fresh is None:
                                return "stale"
                            fresh_state = read_permission_state(fresh.labels, harness=harness)
                            if fresh_state.revision != binding.tier_revision:
                                return "stale"
                            owner_now = (
                                collab_owner_for(fresh, conversation_store, perm_store)
                                or RESERVED_USER_LOCAL
                            )
                            controls_now: dict[str, Any] | None = None
                            if prefs_store is not None and hasattr(
                                prefs_store, "read_agent_controls"
                            ):
                                controls_now, _ = prefs_store.read_agent_controls(owner_now)
                            if (
                                effective_permission_concept(
                                    harness, fresh_state.tier, controls_now
                                )
                                != "omni-automatic"
                            ):
                                return "stale"
                            fresh_decision, _ = _resolve_gate_card_policy(
                                session_id=binding.session_id,
                                approval_class=approval_class,
                                conv_row=fresh,
                                conversation_store=conversation_store,
                                prefs_store=prefs_store,
                                project_store=project_store,
                                owner_id=owner_now,
                            )
                            if fresh_decision.degree != "auto":
                                return "stale"
                            if fresh.parent_conversation_id is not None:
                                fresh_probe = {
                                    "phase": "permission_tier",
                                    "policy_name": "permission_tier_once",
                                    "tool_name": binding.name,
                                    "approval_class": {"code": approval_class},
                                    "approval_blind": False,
                                    "approval_mother_first": (
                                        fresh_decision.mother_first_for_children
                                    ),
                                    "approval_policy_degree": fresh_decision.degree,
                                }
                                if (
                                    will_offer_to_mother(
                                        binding.session_id,
                                        fresh_probe,
                                        conversation_store,
                                        raise_on_error=True,
                                    )
                                    is not None
                                ):
                                    return "stale"
                            return "ok"

                        remaining_recheck = review_deadline - time.monotonic()
                        if remaining_recheck <= 0:
                            recheck: Literal["ok", "stale"] = "stale"
                        else:
                            try:
                                async with asyncio.timeout(max(0.05, remaining_recheck)):
                                    recheck = await asyncio.to_thread(_recheck_state_before_allow)
                            except (TimeoutError, Exception):
                                _logger.warning(
                                    "Auto reviewer allow re-check failed for session=%s; "
                                    "falling back to card",
                                    binding.session_id,
                                    exc_info=True,
                                )
                                recheck = "stale"
                        if recheck == "ok":
                            _consumed_approvals.add(approval_id)
                            allow_decision = TierDecision(
                                Verdict.ALLOW, "auto-reviewer:allow", rule_id="auto_reviewer"
                            )
                            _settled_authorizations[approval_id] = allow_decision
                            return allow_decision
                        reviewer_card_reason = (
                            "Permission state changed during auto review; "
                            "manual approval required."
                        )
                    elif outcome.decision == "block":
                        block_decision = TierDecision(
                            Verdict.DENY,
                            format_reviewer_block_message(
                                outcome.reason, forbidden_arguments=arguments
                            ),
                            rule_id="auto_reviewer",
                        )
                        _settled_authorizations[approval_id] = block_decision
                        return block_decision
                    else:
                        reviewer_card_reason = format_reviewer_card_reason(
                            outcome, forbidden_arguments=arguments
                        )

            def _reload_fallback_policy() -> Any:
                fresh_conv = conversation_store.get_conversation(binding.session_id) or conv_row
                fresh_owner = (
                    collab_owner_for(fresh_conv, conversation_store, perm_store)
                    if fresh_conv is not None
                    else None
                ) or owner_resolved
                return _resolve_gate_card_policy(
                    session_id=binding.session_id,
                    approval_class=approval_class,
                    conv_row=fresh_conv,
                    conversation_store=conversation_store,
                    prefs_store=prefs_store,
                    project_store=project_store,
                    owner_id=fresh_owner,
                )

            try:
                resolved_policy, resolved_owner_id = await asyncio.to_thread(
                    _reload_fallback_policy
                )
            except Exception:
                _logger.warning(
                    "Fallback policy reload failed for session=%s; keeping initial policy",
                    binding.session_id,
                    exc_info=True,
                )
            window_label = format_expiry_window(resolved_policy.timeout_s)
            blind = resolved_policy.degree == "blind"
            base_tool = binding.name.removeprefix("mcp__omnigent__")
            can_defer_async = (
                harness == "pi-native"
                and resolved_policy.async_approvals
                and can_approve
                and base_tool not in USER_ONLY_TOOLS
                and approval_class != "C5"
            )
            if can_defer_async:
                deferred_id = f"elicit_{secrets.token_hex(16)}"
                deferred_aid = "a" + deferred_id.removeprefix("elicit_")[:6]
                preview_json = json.dumps(arguments, ensure_ascii=False)[:1024]
                deferred_action = _approval_action_label(binding.name, preview_json)
                provenance = {
                    "origin": "pi-permission-gate",
                    "tool_name": binding.name,
                    "tool_input": _bounded_approval_value(arguments),
                    "cwd": ask_cwd_str,
                    "tier_revision": binding.tier_revision,
                }
                deferred_params = ElicitationRequestParams(
                    mode="form",
                    message=decision.reason or "Approve this tool call once?",
                    requestedSchema=None,
                    url=None,
                    phase="permission_tier",
                    policy_name="permission_tier_once",
                    content_preview=preview_json[:4096],
                    permission_tier_revision=binding.tier_revision,
                    reviewer_reason=reviewer_card_reason,
                    async_kind="approval",
                    approval_ref=deferred_aid,
                    **provenance,
                )
                advice_plan = await asyncio.to_thread(
                    _prepare_gate_card_advice,
                    deferred_params,
                    session_id=binding.session_id,
                    decision=resolved_policy,
                    conversation_store=conversation_store,
                    is_async=True,
                    tool_input=arguments if isinstance(arguments, dict) else None,
                )
                expired_prior_aid = (
                    None
                    if blind
                    else approval_grants.peek_recently_expired(binding.session_id, grant_key)
                )
                await _open_detached_card(
                    binding.session_id,
                    deferred_params,
                    elicitation_id=deferred_id,
                    kind="approval",
                    payload={
                        "aid": deferred_aid,
                        "action": deferred_action,
                        "approval_class": approval_class,
                        "timeout_action": resolved_policy.timeout_action,
                        "window_label": window_label,
                        **provenance,
                    },
                    grant_key=grant_key,
                    mirror=True,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    timeout_s=resolved_policy.timeout_s,
                    timeout_action=resolved_policy.timeout_action,
                    approval_class=approval_class,
                )
                if advice_plan.start_bg_mode != "none":
                    start_advice_background_task(
                        session_id=binding.session_id,
                        elicitation_id=deferred_id,
                        mode=advice_plan.start_bg_mode,
                        params=deferred_params.model_dump(mode="json"),
                        conversation_store=conversation_store,
                        prefs_store=prefs_store,
                        owner_id=resolved_owner_id,
                        approval_class=approval_class,
                        c4_redacted=advice_plan.c4_redacted,
                    )
                pending_reason = _APPROVAL_PENDING_TEXT.format(
                    aid=deferred_aid,
                    action=deferred_action,
                    provenance=json.dumps(provenance, ensure_ascii=False),
                )
                if expired_prior_aid is not None:
                    pending_reason = (
                        f"Previous grant #{expired_prior_aid} expired before re-run; "
                        f"requesting fresh approval. {pending_reason}"
                    )
                if advice_plan.append_self_prompt and not blind:
                    pending_reason += build_self_advice_prompt(
                        binding.session_id,
                        deferred_id,
                        approval_class=approval_class,
                    )
                return TierDecision(Verdict.DENY, pending_reason, rule_id="deferred_approval")

            card_timeout_s = max(
                0.0,
                min(resolved_policy.timeout_s, effective_deadline - time.monotonic()),
            )
            timeout_policy = HarnessTimeoutPolicy(
                timeout_s=card_timeout_s,
                stop=None,
                timeout_action=resolved_policy.timeout_action,
                approval_class=approval_class,
                window_label=window_label,
            )
            blocking_params = ElicitationRequestParams(
                mode="form",
                message=decision.reason or "Approve this tool call once?",
                requestedSchema=None,
                url=None,
                phase="permission_tier",
                policy_name="permission_tier_once",
                tool_name=binding.name,
                tool_input=arguments if isinstance(arguments, dict) else None,
                content_preview=json.dumps(arguments, ensure_ascii=False)[:4096],
                permission_tier_revision=binding.tier_revision,
                reviewer_reason=reviewer_card_reason,
            )
            await asyncio.to_thread(
                _prepare_gate_card_advice,
                blocking_params,
                session_id=binding.session_id,
                decision=resolved_policy,
                conversation_store=conversation_store,
                is_async=False,
                tool_input=arguments if isinstance(arguments, dict) else None,
            )
            _active_approvals.add(approval_id)
            try:
                result = await _publish_and_wait_for_harness_elicitation(
                    req_group,  # type: ignore[arg-type]
                    session_id=binding.session_id,
                    elicitation_id=approval_id,
                    params=blocking_params,
                    timeout_s=card_timeout_s,
                    conversation_store=conversation_store,
                    timeout_policy=timeout_policy,
                    user_preferences_store=prefs_store,
                    advice_owner_id=resolved_owner_id,
                )
                if result is None:
                    _logger.warning(
                        "Approval wait for %s ended without a verdict "
                        "(timeout/disconnect); denying",
                        binding.name,
                    )
                    return TierDecision(
                        Verdict.DENY,
                        f"Approval expired or disconnected after {window_label} without an answer "
                        "and was denied.",
                    )
                get_default_breaker().card_answered(binding.session_id)
                if (result.meta or {}).get("omnigent_timeout_approved"):
                    if approval_class in HARD_LOCKED_NO_TIMEOUT_APPROVE:
                        return TierDecision(
                            Verdict.DENY,
                            "Approval expired and was denied (class cannot auto-approve).",
                        )
                    _consumed_approvals.add(approval_id)
                    timeout_accept = TierDecision(Verdict.ALLOW, "approval-wait:timeout-approved")
                    _settled_authorizations[approval_id] = timeout_accept
                    return timeout_accept
                if result.action != "accept":
                    reason = (
                        result.content.get("reason")
                        if isinstance(result.content, dict)
                        and isinstance(result.content.get("reason"), str)
                        and result.content.get("reason")
                        else "This tool call was not approved"
                    )
                    deny_decision = TierDecision(Verdict.DENY, reason)
                    _settled_authorizations[approval_id] = deny_decision
                    return deny_decision
                _consumed_approvals.add(approval_id)
            finally:
                _active_approvals.discard(approval_id)
            accept_decision = TierDecision(Verdict.ALLOW)
            _settled_authorizations[approval_id] = accept_decision
            return accept_decision
        finally:
            if req_group is not None:
                req_group.close()
            current = _inflight_authorizations.get(approval_id)
            if current is not None and current[1] is asyncio.current_task():
                _inflight_authorizations.pop(approval_id, None)

    async def _settle() -> TierDecision:
        try:
            return await _run_settle()
        finally:
            if req_group is not None:
                req_group.close()
            current = _inflight_authorizations.get(approval_id)
            if current is not None and current[1] is asyncio.current_task():
                _inflight_authorizations.pop(approval_id, None)

    task = asyncio.create_task(_settle())
    _inflight_authorizations[approval_id] = (req_group, task)
    settled_decision = await asyncio.shield(task)
    return await _enforce_caller_access(settled_decision)
