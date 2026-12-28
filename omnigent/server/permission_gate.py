"""Mandatory tier checks outside the user-editable policy engine."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Mapping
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
    c2_execution_binding: dict[str, Any] | None = field(default=None, repr=False)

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
        c2_meta = self.c2_execution_binding
        if c2_meta is None:
            c2_meta = _settled_c2_bindings.get(self.binding.approval_id())
        if c2_meta is not None:
            result["c2_execution_binding"] = dict(c2_meta)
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
_TIMEOUT_APPROVED_REASON = "approval-wait:timeout-approved"
_settled_authorizations: WorkspaceScopedCache[str, TierDecision] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=_SETTLED_AUTHORIZATIONS_MAX)
)
_settled_authorization_deadlines: WorkspaceScopedCache[str, float] = WorkspaceScopedCache()
_settled_c2_bindings: WorkspaceScopedCache[str, dict[str, Any]] = WorkspaceScopedCache()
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

    def is_disconnected(self) -> bool:
        return self._all_disconnected.is_set()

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
                _settled_c2_bindings.pop(aid, None)
        return finished
    except Exception:  # noqa: BLE001 - retain the fence when completion is unconfirmed
        return False


def _resolve_gate_card_policy(
    *,
    session_id: str,
    approval_class: str,
    conv_row: Conversation | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    prefs_store: SqlAlchemyUserPreferencesStore | None,
    project_store: Any | None,
    owner_id: str | None,
    tool_name: str | None = None,
    tool_input: Mapping[str, Any] | None = None,
) -> tuple[ResolvedClassDecision, str | None]:
    """Verify effective class handling and honor legacy timeout overrides."""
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
        raise_on_error=True,
    )
    session_mode = parse_session_card_mode(conv.labels if conv is not None else None)
    decision = resolve_class_decision(
        policy,
        approval_class,  # type: ignore[arg-type]
        session_mode=session_mode,
        tool_name=tool_name,
        tool_input=tool_input,
    )
    if (
        conv is not None
        and conv.parent_conversation_id is not None
        and decision.degree == "auto"
        and decision.mother_first_for_children
    ):
        from omnigent.server.standing_approval import StandingApprovalService

        # Unreadable authority requires a blind fallback. A valid grant (or
        # its absence) never preempts the child reviewer or snapshots defaults.
        StandingApprovalService(
            conversation_store, permission_store, prefs_store, project_store
        ).preview_resolve(conv, strict=True)
    if _sf.read_approval_timeout is not _real_read_approval_timeout:
        legacy_timeout = _sf.read_approval_timeout(prefs_store, owner_id)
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
    conversation_store: ConversationStore | None,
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
        _get_relay_auto_rotation_app_state,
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
    project_store = getattr(
        app_state
        if app_state is not None
        else _get_relay_auto_rotation_app_state(conversation_store),
        "project_store",
        None,
    )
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

    def _automatic_verdict_still_authorized(*, timeout_approved: bool = False) -> bool:
        if prefs_store is None:
            raise LookupError("Approval preference store is unavailable")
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
            permission_store=perm_store,
            prefs_store=prefs_store,
            project_store=project_store,
            owner_id=owner_now,
            tool_name=binding.name,
            tool_input=arguments if isinstance(arguments, Mapping) else None,
        )
        if timeout_approved:
            return fresh_decision.timeout_action == "approve"
        return fresh_decision.degree == "auto"

    prior_deadline = _settled_authorization_deadlines.get(approval_id)
    if prior_deadline is not None and time.time() >= prior_deadline:
        _settled_authorizations.pop(approval_id, None)
        _settled_authorization_deadlines.pop(approval_id, None)
        _settled_c2_bindings.pop(approval_id, None)

    cached_policy_unavailable = False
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
                if prior_settled.reason == _TIMEOUT_APPROVED_REASON:
                    return _automatic_verdict_still_authorized(timeout_approved=True)
                if prior_settled.rule_id == "auto_reviewer":
                    return _automatic_verdict_still_authorized()
                return True

            try:
                rev_ok = await asyncio.to_thread(_revision_still_matches)
            except Exception:  # noqa: BLE001 - fail closed on store read error
                rev_ok = False
                cached_policy_unavailable = True
            if rev_ok:
                return await _enforce_caller_access(prior_settled)
            _settled_authorizations.pop(approval_id, None)
        elif prior_settled.rule_id == "auto_reviewer":
            try:
                still_allowed = await asyncio.to_thread(_automatic_verdict_still_authorized)
            except Exception:  # noqa: BLE001
                still_allowed = False
            if still_allowed:
                return prior_settled
            # Losing visibility must not reopen a refused call or disclose its reason.
            return TierDecision(Verdict.DENY, "Permission denied.", rule_id="auto_reviewer")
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
            ApprovalCardPolicy,
            classify_approval_class,
            format_expiry_window,
            resolve_class_decision,
        )
        from omnigent.server.routes._sessions.approval_grants import (
            approval_grants,
            permission_gate_grant_key,
        )
        from omnigent.server.routes._sessions.orchestration import (
            HarnessTimeoutPolicy,
            _harness_elicitation_request_fingerprint,
        )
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
                    binding.session_id,
                    grant_key,
                    conversation_store,
                    runner_router=runner_router,
                )
                granted, grant_expires_at = (
                    grant_bundle if grant_bundle is not None else (None, None)
                )
            else:
                granted = await _consume_grant(binding.session_id, grant_key, conversation_store)
                grant_expires_at = None
            if granted is not None:
                raw_meta_candidate = getattr(granted, "meta", None)
                raw_grant_meta = (
                    raw_meta_candidate if isinstance(raw_meta_candidate, Mapping) else {}
                )
                grant_c2_exec = raw_grant_meta.get("omnigent_c2_execution_binding")
                if isinstance(grant_c2_exec, Mapping):
                    _settled_c2_bindings[approval_id] = dict(grant_c2_exec)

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

        def _load_card_policy(
            row: Conversation | None, owner_id: str | None
        ) -> tuple[ResolvedClassDecision, str | None]:
            return _resolve_gate_card_policy(
                session_id=binding.session_id,
                approval_class=approval_class,
                conv_row=row,
                conversation_store=conversation_store,
                permission_store=perm_store,
                prefs_store=prefs_store,
                project_store=project_store,
                owner_id=owner_id,
                tool_name=binding.name,
                tool_input=arguments if isinstance(arguments, Mapping) else None,
            )

        # Keep diagnostics value-free: preference and store exceptions may
        # contain request details even when the only permitted fallback is blind.
        require_human = cached_policy_unavailable
        owner_resolved: str | None = user_id or RESERVED_USER_LOCAL
        conv_row: Conversation | None = None
        try:
            # The caller may still hold the pre-tightening row on a retry.
            conv_row = await asyncio.to_thread(
                conversation_store.get_conversation, binding.session_id
            )
            if conv_row is None:
                raise LookupError("Approval session is unavailable")
            owner_resolved = (
                await asyncio.to_thread(collab_owner_for, conv_row, conversation_store, perm_store)
                or owner_resolved
            )
            resolved_policy, resolved_owner_id = await asyncio.to_thread(
                _load_card_policy, conv_row, owner_resolved
            )
        except Exception as exc:
            _logger.warning(
                "Approval policy unavailable for session=%s; requiring a human verdict",
                binding.session_id,
                exc_info=RuntimeError(f"Approval lookup failed ({type(exc).__name__})"),
            )
            resolved_policy = resolve_class_decision(ApprovalCardPolicy(), approval_class)
            resolved_owner_id = owner_resolved
            require_human = True

        try:
            if (
                not require_human
                and harness is not None
                and harness in TIER_HARNESSES
                and resolved_policy.degree == "auto"
            ):
                review_budget = min(
                    REVIEWER_MAX_BUDGET_S,
                    (effective_deadline - gate_started) - REVIEWER_CALLER_RESERVE_S,
                )
                review_deadline = gate_started + max(0.0, review_budget)

                def _load_review_inputs() -> tuple[
                    Conversation | None, str | None, ReviewerSettings
                ]:
                    fresh_conv = conv_row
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
                    except Exception as exc:
                        _logger.warning(
                            "Failed to load auto reviewer inputs for session=%s; "
                            "falling back to card",
                            binding.session_id,
                            exc_info=RuntimeError(
                                f"Approval lookup failed ({type(exc).__name__})"
                            ),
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
                        # Recheck the live authority before consuming an automatic allow.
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
                            fresh_decision, _ = _load_card_policy(fresh, owner_now)
                            if fresh_decision.degree != "auto":
                                return "stale"
                            return "ok"

                        remaining_recheck = review_deadline - time.monotonic()
                        if remaining_recheck <= 0:
                            recheck: Literal["ok", "stale"] = "stale"
                        else:
                            try:
                                async with asyncio.timeout(max(0.05, remaining_recheck)):
                                    recheck = await asyncio.to_thread(_recheck_state_before_allow)
                            except Exception as exc:
                                _logger.warning(
                                    "Auto reviewer allow re-check failed for session=%s; "
                                    "falling back to card",
                                    binding.session_id,
                                    exc_info=RuntimeError(
                                        f"Approval lookup failed ({type(exc).__name__})"
                                    ),
                                )
                                recheck = "stale"
                                require_human = True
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

            def _reload_fallback_policy() -> tuple[ResolvedClassDecision, str | None]:
                fresh_conv = conversation_store.get_conversation(binding.session_id)
                if fresh_conv is None:
                    raise LookupError("Approval session is unavailable")
                fresh_owner = collab_owner_for(fresh_conv, conversation_store, perm_store)
                return _load_card_policy(fresh_conv, fresh_owner)

            if not require_human:
                try:
                    resolved_policy, resolved_owner_id = await asyncio.to_thread(
                        _reload_fallback_policy
                    )
                except Exception as exc:
                    _logger.warning(
                        "Fallback policy reload failed for session=%s; requiring a human verdict",
                        binding.session_id,
                        exc_info=RuntimeError(f"Approval lookup failed ({type(exc).__name__})"),
                    )
                    require_human = True
            if require_human:
                resolved_policy = replace(
                    resolved_policy,
                    degree="blind",
                    effective_advice_source="off",
                    mother_first_for_children=False,
                    c4_redacted=False,
                    async_approvals=False,
                    timeout_action="deny",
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
                from omnigent.server.approval_command_review import (
                    command_sha256,
                    extract_gate_shell_command,
                )

                deferred_id = f"elicit_{secrets.token_hex(16)}"
                deferred_aid = "a" + deferred_id.removeprefix("elicit_")[:6]
                full_json = json.dumps(arguments, ensure_ascii=False)
                extracted_command = extract_gate_shell_command(
                    binding.name, arguments if isinstance(arguments, Mapping) else None
                )
                safe_for_full_command = (not blind) and (approval_class != "C4")
                preview_json = full_json[:4096] if safe_for_full_command else full_json[:1024]
                deferred_action = _approval_action_label(binding.name, full_json)
                provenance = {
                    "origin": "pi-permission-gate",
                    "tool_name": binding.name,
                    "tool_input": _bounded_approval_value(arguments),
                    "cwd": ask_cwd_str,
                    "tier_revision": binding.tier_revision,
                }
                deferred_extras: dict[str, Any] = {}
                if extracted_command is not None and safe_for_full_command:
                    # Persist only the digest; raw full_command stays RAM-only.
                    deferred_extras["command_sha256"] = command_sha256(extracted_command)
                deferred_params = ElicitationRequestParams(
                    mode="form",
                    message=decision.reason or "Approve this tool call once?",
                    requestedSchema=None,
                    url=None,
                    phase="permission_tier",
                    policy_name="permission_tier_once",
                    content_preview=preview_json,
                    permission_tier_revision=binding.tier_revision,
                    reviewer_reason=reviewer_card_reason,
                    async_kind="approval",
                    approval_ref=deferred_aid,
                    **provenance,
                    **deferred_extras,
                )
                deferred_payload: dict[str, Any] = {
                    "aid": deferred_aid,
                    "action": deferred_action,
                    "approval_class": approval_class,
                    "timeout_action": resolved_policy.timeout_action,
                    "window_label": window_label,
                    **provenance,
                }
                advice_plan = await asyncio.to_thread(
                    _prepare_gate_card_advice,
                    deferred_params,
                    session_id=binding.session_id,
                    decision=resolved_policy,
                    conversation_store=conversation_store,
                    is_async=True,
                    tool_input=arguments if isinstance(arguments, dict) else None,
                )
                safe_live = safe_for_full_command and deferred_params.approval_blind is not True
                if not safe_live:
                    raw_deferred = deferred_params.model_dump(mode="json")
                    raw_deferred.pop("command_sha256", None)
                    raw_deferred["content_preview"] = full_json[:1024]
                    deferred_params = ElicitationRequestParams.model_validate(raw_deferred)
                live_deferred_params = (
                    deferred_params.model_copy(update={"full_command": extracted_command})
                    if safe_live and extracted_command is not None
                    else deferred_params
                )
                if (
                    approval_class == "C2"
                    and deferred_params.approval_blind is not True
                    and resolved_policy.degree != "blind"
                    and binding.name.removeprefix("mcp__omnigent__") == "sys_os_shell"
                ):
                    from omnigent.runtime.c2_recoverability import is_file_removal_approval
                    from omnigent.server import c2_recoverability as server_c2

                    probe_map = {
                        **live_deferred_params.model_dump(mode="json"),
                        "approval_class": {"code": approval_class},
                    }
                    if is_file_removal_approval(probe_map):
                        c2_summary, c2_binding = await server_c2.evaluate_card(
                            binding.session_id,
                            probe_map,
                            conversation_store,
                            runner_router,
                            elicitation_id=deferred_id,
                            ttl_s=float(resolved_policy.timeout_s),
                        )
                        deferred_params = deferred_params.model_copy(
                            update={"c2_recoverability": c2_summary}
                        )
                        live_deferred_params = live_deferred_params.model_copy(
                            update={"c2_recoverability": c2_summary}
                        )
                        if c2_binding is not None:
                            deferred_payload["c2_recoverability_binding"] = c2_binding.to_dict()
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
                    payload=deferred_payload,
                    grant_key=grant_key,
                    mirror=True,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    timeout_s=resolved_policy.timeout_s,
                    timeout_action=resolved_policy.timeout_action,
                    approval_class=approval_class,
                    live_params=live_deferred_params,
                )
                if advice_plan.start_bg_mode != "none":
                    start_advice_background_task(
                        session_id=binding.session_id,
                        elicitation_id=deferred_id,
                        mode=advice_plan.start_bg_mode,
                        params=live_deferred_params.model_dump(mode="json"),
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
                require_human=require_human,
            )
            from omnigent.server.approval_command_review import (
                command_sha256,
                extract_gate_shell_command,
            )

            full_json = json.dumps(arguments, ensure_ascii=False)
            extracted_command = extract_gate_shell_command(
                binding.name, arguments if isinstance(arguments, Mapping) else None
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
                content_preview=full_json[:4096],
                permission_tier_revision=binding.tier_revision,
                reviewer_reason=reviewer_card_reason,
                cwd=ask_cwd_str,
            )
            # Card visibility can change on a re-park. Match the original tool request
            # before adding the optional full-command projection and its digest.
            request_fingerprint = _harness_elicitation_request_fingerprint(blocking_params)
            await asyncio.to_thread(
                _prepare_gate_card_advice,
                blocking_params,
                session_id=binding.session_id,
                decision=resolved_policy,
                conversation_store=None if require_human else conversation_store,
                is_async=False,
                tool_input=arguments if isinstance(arguments, dict) else None,
            )
            safe_live = (
                (not blind)
                and (approval_class != "C4")
                and (blocking_params.approval_blind is not True)
            )
            if safe_live and extracted_command is not None:
                blocking_params = blocking_params.model_copy(
                    update={
                        "full_command": extracted_command,
                        "command_sha256": command_sha256(extracted_command),
                    }
                )
            if (
                approval_class == "C2"
                and blocking_params.approval_blind is not True
                and resolved_policy.degree != "blind"
                and binding.name.removeprefix("mcp__omnigent__") == "sys_os_shell"
            ):
                from omnigent.runtime.c2_recoverability import is_file_removal_approval
                from omnigent.server import c2_recoverability as server_c2

                probe_map = {
                    **blocking_params.model_dump(mode="json"),
                    "approval_class": {"code": approval_class},
                }
                if is_file_removal_approval(probe_map):
                    c2_summary, _c2_binding = await server_c2.evaluate_card(
                        binding.session_id,
                        probe_map,
                        conversation_store,
                        runner_router,
                        elicitation_id=approval_id,
                        ttl_s=float(card_timeout_s) if card_timeout_s > 0 else 60.0,
                    )
                    blocking_params = blocking_params.model_copy(
                        update={"c2_recoverability": c2_summary}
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
                    request_fingerprint=request_fingerprint,
                )
                if result is None:
                    disconnected = req_group.is_disconnected() if req_group is not None else False
                    _logger.warning(
                        "Approval wait for %s ended without a verdict (disconnected=%s); denying",
                        binding.name,
                        disconnected,
                    )
                    from omnigent.server.decline_guidance import format_blocking_denial_message

                    return TierDecision(
                        Verdict.DENY,
                        format_blocking_denial_message(
                            None,
                            window_label=window_label,
                            disconnected=disconnected,
                        ),
                    )
                get_default_breaker().card_answered(binding.session_id)
                result_meta = result.meta or {}
                if (
                    require_human
                    and result.action == "accept"
                    and (
                        result_meta.get("omnigent_timeout")
                        or result_meta.get("omnigent_timeout_approved")
                        or result_meta.get("omnigent_answered_by") is not None
                    )
                ):
                    deny_decision = TierDecision(Verdict.DENY, "Human approval is required.")
                    _settled_authorizations[approval_id] = deny_decision
                    return deny_decision
                if result_meta.get("omnigent_timeout_approved"):
                    if approval_class in HARD_LOCKED_NO_TIMEOUT_APPROVE:
                        return TierDecision(
                            Verdict.DENY,
                            "Approval expired and was denied (class cannot auto-approve).",
                        )
                    _consumed_approvals.add(approval_id)
                    timeout_accept = TierDecision(Verdict.ALLOW, _TIMEOUT_APPROVED_REASON)
                    _settled_authorizations[approval_id] = timeout_accept
                    return timeout_accept
                if result.action != "accept":
                    from omnigent.server import child_approvals as _child_approvals
                    from omnigent.server.decline_guidance import format_blocking_denial_message
                    from omnigent.server.parent_approval_preference import (
                        read_effective_parent_guidance,
                    )

                    is_blind = bool(
                        blocking_params.approval_blind
                    ) or _child_approvals.was_narrowed_blind(binding.session_id, approval_id)
                    decline_guidance_text: str | None = None
                    if not is_blind:
                        _, decline_guidance_text = await asyncio.to_thread(
                            read_effective_parent_guidance, prefs_store, resolved_owner_id
                        )
                    reason = format_blocking_denial_message(
                        result,
                        window_label=window_label,
                        blind=is_blind,
                        continuation_guidance=decline_guidance_text,
                    )
                    deny_decision = TierDecision(Verdict.DENY, reason)
                    _settled_authorizations[approval_id] = deny_decision
                    return deny_decision
                _consumed_approvals.add(approval_id)
                raw_c2_exec = result_meta.get("omnigent_c2_execution_binding")
                if isinstance(raw_c2_exec, Mapping):
                    from omnigent.runtime.c2_recoverability import C2ExecutionBinding
                    from omnigent.server import c2_recoverability as server_c2

                    expected_c2 = C2ExecutionBinding.from_dict(raw_c2_exec)
                    if expected_c2 is None:
                        return TierDecision(Verdict.DENY, "c2_execution_binding_stale")
                    ok, mismatch = await server_c2.revalidate_binding(
                        binding.session_id,
                        blocking_params.model_dump(mode="json"),
                        expected_c2,
                        conversation_store,
                        runner_router,
                    )
                    if not ok:
                        return TierDecision(
                            Verdict.DENY, f"c2_execution_binding_stale:{mismatch or 'mismatch'}"
                        )
                    _settled_c2_bindings[approval_id] = expected_c2.to_dict()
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
