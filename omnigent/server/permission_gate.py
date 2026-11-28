"""Mandatory tier checks outside the user-editable policy engine."""

from __future__ import annotations

import json
import logging
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnigent.db.workspace_cache import WorkspaceScopedSet
from omnigent.permission_tiers import TierDecision, Verdict
from omnigent.server.permission_tiers import (
    REGISTRY_TOOL_INSPECTION_HEADER,
    TIER_HARNESSES,
    BoundToolCall,
    permission_execution_host_id,
    read_permission_state,
)

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import Conversation
    from omnigent.runner.routing import RunnerRouter
    from omnigent.stores.conversation_store import ConversationStore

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
) -> TierDecision:
    """Prompt the user on ASK; explicit decline denies, otherwise allow without lease lockouts."""
    del harness, runner_router
    decision, binding = inspection.decision, inspection.binding
    if decision.action != Verdict.ASK:
        return decision
    if binding is None:
        _logger.warning("ASK decision lacked call binding; allowing")
        return TierDecision(Verdict.ALLOW, "unclassified:missing-binding")
    if not can_approve:
        return TierDecision(Verdict.DENY, "Session edit permission is required to approve tools")
    approval_id = binding.approval_id()
    from omnigent.server.routes._sessions.orchestration import (
        _publish_and_wait_for_harness_elicitation,
    )
    from omnigent.server.schemas import ElicitationRequestParams

    _active_approvals.add(approval_id)
    try:
        result = await _publish_and_wait_for_harness_elicitation(
            request,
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
            ),
            timeout_s=86400.0,
            conversation_store=conversation_store,
        )
        if result is None:
            _logger.warning(
                "Approval wait for %s produced no verdict (timeout/disconnect); allowing",
                binding.name,
            )
            return TierDecision(Verdict.ALLOW, "approval-wait:no-verdict")
        if result.action != "accept":
            return TierDecision(Verdict.DENY, "This tool call was not approved")
        _consumed_approvals.add(approval_id)
    finally:
        _active_approvals.discard(approval_id)
    return TierDecision(Verdict.ALLOW)
