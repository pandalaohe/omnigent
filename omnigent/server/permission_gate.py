"""Mandatory tier checks outside the user-editable policy engine."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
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
        return isinstance(body, dict) and body.get("finished") is True
    except Exception:  # noqa: BLE001 - retain the fence when completion is unconfirmed
        return False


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
    del runner_router
    decision, binding = inspection.decision, inspection.binding
    if decision.action != Verdict.ASK:
        return decision
    if binding is None:
        _logger.warning("ASK decision lacked call binding; allowing")
        return TierDecision(Verdict.ALLOW, "unclassified:missing-binding")
    if not can_approve:
        return TierDecision(Verdict.DENY, "Session edit permission is required to approve tools")

    from omnigent.agent_controls import effective_permission_concept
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

    prior_settled = _settled_authorizations.get(approval_id)
    if prior_settled is not None:
        if prior_settled.action == Verdict.ALLOW:
            # Verify revision hasn't drifted before replaying a retained allow.
            def _revision_still_matches() -> bool:
                fresh = conversation_store.get_conversation(binding.session_id)
                if fresh is None or harness is None or harness not in TIER_HARNESSES:
                    return fresh is not None
                return read_permission_state(fresh.labels, harness=harness).revision == (
                    binding.tier_revision
                )

            try:
                rev_ok = await asyncio.to_thread(_revision_still_matches)
            except Exception:  # noqa: BLE001 - fail closed on store read error
                rev_ok = False
            if rev_ok:
                return await _enforce_caller_access(prior_settled)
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

    async def _settle() -> TierDecision:
        reviewer_card_reason: str | None = None
        gate_started = time.monotonic()
        try:
            if harness is not None and harness in TIER_HARNESSES:
                review_budget = min(
                    REVIEWER_MAX_BUDGET_S,
                    (effective_deadline - gate_started) - REVIEWER_CALLER_RESERVE_S,
                )
                review_deadline = gate_started + max(0.0, review_budget)

                def _load_review_inputs() -> tuple[
                    Conversation | None, str | None, ReviewerSettings
                ]:
                    conv_row = conversation or conversation_store.get_conversation(
                        binding.session_id
                    )
                    if conv_row is None:
                        return None, None, ReviewerSettings()
                    owner_id = (
                        collab_owner_for(conv_row, conversation_store, perm_store)
                        or RESERVED_USER_LOCAL
                    )
                    controls_doc: dict[str, Any] | None = None
                    if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
                        controls_doc, _ = prefs_store.read_agent_controls(owner_id)
                    state_now = read_permission_state(conv_row.labels, harness=harness)
                    concept = effective_permission_concept(harness, state_now.tier, controls_doc)
                    if concept != "omni-automatic":
                        return conv_row, concept, ReviewerSettings()
                    return conv_row, concept, read_owner_reviewer_settings(prefs_store, owner_id)

                conv_row: Conversation | None = None
                concept: str | None = None
                reviewer_settings = ReviewerSettings()
                if review_budget > 0:
                    try:
                        async with asyncio.timeout(max(0.05, review_deadline - time.monotonic())):
                            conv_row, concept, reviewer_settings = await asyncio.to_thread(
                                _load_review_inputs
                            )
                    except (TimeoutError, Exception):
                        _logger.warning(
                            "Failed to load auto reviewer inputs for session=%s; "
                            "falling back to card",
                            binding.session_id,
                            exc_info=True,
                        )
                        conv_row, concept, reviewer_settings = None, None, ReviewerSettings()

                if (
                    conv_row is not None
                    and concept == "omni-automatic"
                    and reviewer_settings.enabled
                ):
                    raw_cwd = arguments.get("cwd")
                    ask_cwd = (
                        raw_cwd
                        if isinstance(raw_cwd, str) and raw_cwd.strip()
                        else (conv_row.worktree or conv_row.workspace)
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
                        conv_row,
                        ask,
                        conversation_store=conversation_store,
                        user_preferences_store=prefs_store,
                        permission_store=perm_store,
                        host_registry=hosts,
                        http_client=reviewer_client,
                        settings_override=reviewer_settings,
                    )
                    if outcome.decision == "allow":
                        # Re-check revision and concept inside the remaining budget (D7/D11).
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

            card_timeout_s = max(
                0.0, min(DEFAULT_CARD_WAIT_S, effective_deadline - time.monotonic())
            )
            _active_approvals.add(approval_id)
            try:
                result = await _publish_and_wait_for_harness_elicitation(
                    req_group,  # type: ignore[arg-type]
                    session_id=binding.session_id,
                    elicitation_id=approval_id,
                    params=ElicitationRequestParams(
                        mode="form",
                        message=decision.reason or "Approve this tool call once?",
                        requestedSchema=None,
                        url=None,
                        phase="permission_tier",
                        policy_name="permission_tier_once",
                        tool_name=binding.name,
                        content_preview=json.dumps(arguments, ensure_ascii=False)[:4096],
                        permission_tier_revision=binding.tier_revision,
                        reviewer_reason=reviewer_card_reason,
                    ),
                    timeout_s=card_timeout_s,
                    conversation_store=conversation_store,
                )
                if result is None:
                    _logger.warning(
                        "Approval wait for %s produced no verdict (timeout/disconnect); allowing",
                        binding.name,
                    )
                    return TierDecision(Verdict.ALLOW, "approval-wait:no-verdict")
                get_default_breaker().card_answered(binding.session_id)
                if result.action != "accept":
                    deny_decision = TierDecision(Verdict.DENY, "This tool call was not approved")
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

    task = asyncio.create_task(_settle())
    _inflight_authorizations[approval_id] = (req_group, task)
    settled_decision = await asyncio.shield(task)
    return await _enforce_caller_access(settled_decision)
