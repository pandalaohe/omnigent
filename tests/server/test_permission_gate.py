"""Permission gate tests for Pi inspection and one-shot approval prompts."""

from __future__ import annotations

import json
from dataclasses import dataclass

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.permission_tiers import Verdict
from omnigent.server import permission_gate as gate
from omnigent.server.permission_tiers import (
    PERMISSION_CAPABILITY_LABEL_KEY,
    PERMISSION_CAPABILITY_VALUE,
    BoundToolCall,
    ConfirmedPermissionState,
)
from omnigent.server.routes import sessions
from omnigent.server.schemas import ElicitationResult


@dataclass
class Store:
    conversation: Conversation

    def get_conversation(self, session_id):
        assert session_id == self.conversation.id
        return self.conversation


@pytest.fixture
def store():
    state = ConfirmedPermissionState("ask", 2, "ready")
    return Store(
        Conversation(
            id="session",
            created_at=1,
            updated_at=1,
            root_conversation_id="session",
            host_id="host",
            workspace="/opt/work/project",
            labels={
                **state.labels("pi"),
                PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
            },
        )
    )


@pytest.fixture
def arguments():
    return {"path": "/opt/work/project/a.py", "content": "value"}


def response_body(arguments, **changes):
    binding = BoundToolCall.bind(
        session_id="session",
        host_id="host",
        call_id="call",
        name="write",
        arguments=arguments,
        tier_revision=2,
    )
    return {
        "session_id": "session",
        "host_id": "host",
        "call_id": "call",
        "name": "write",
        "arguments_digest": binding.arguments_digest,
        "tier_revision": 2,
        "permission_tiers_capability": PERMISSION_CAPABILITY_VALUE,
        "verdict": "ASK",
        "reason": "Approve this write once",
        "authorized": True,
        **changes,
    }


@pytest.mark.asyncio
async def test_inspect_allows_and_logs_on_malformed_or_unavailable_runner(
    store, arguments, monkeypatch, caplog
):
    """Unprovable or malformed runner inspection responses allow and log; explicit DENY blocks."""
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=response_body(arguments, verdict="unknown"))
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        with caplog.at_level("WARNING"):
            result = await gate.inspect_permission_call(
                store.conversation,
                harness="pi",
                name="write",
                arguments=arguments,
                call_id="call",
                runner_router=None,
            )
        assert result.decision.action == Verdict.ALLOW
        assert "Malformed" in caplog.text or "allowing" in caplog.text

    async def no_client(*_, **__):
        return None

    monkeypatch.setattr(sessions, "_get_runner_client", no_client)
    caplog.clear()
    with caplog.at_level("WARNING"):
        unavailable = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id=None,
            runner_router=None,
        )
    assert unavailable.decision.action == Verdict.ALLOW
    assert "unavailable" in caplog.text

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=response_body(arguments, verdict="DENY", reason="Plan mode denies writes"),
            )
        ),
    ) as deny_client:

        async def get_deny_client(*_, **__):
            return deny_client

        monkeypatch.setattr(sessions, "_get_runner_client", get_deny_client)
        denied = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id="call",
            runner_router=None,
        )
        assert denied.decision.action == Verdict.DENY
        assert denied.decision.reason == "Plan mode denies writes"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accept", "decline", "no-verdict", "read-only"])
async def test_authorize_prompts_on_ask_and_honors_user_verdict(
    store, arguments, monkeypatch, outcome
):
    from omnigent.server.routes._sessions import orchestration

    requests, cards = [], []
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda req: (
                requests.append(json.loads(req.content))
                or httpx.Response(200, json=response_body(arguments))
            )
        ),
    ) as client:

        async def get_client(*_, **__):
            return client

        monkeypatch.setattr(sessions, "_get_runner_client", get_client)
        inspection = await gate.inspect_permission_call(
            store.conversation,
            harness="pi",
            name="write",
            arguments=arguments,
            call_id="call",
            runner_router=None,
        )
        gate._active_approvals.clear()
        gate._consumed_approvals.clear()
        gate._settled_authorizations.clear()

        async def approve(*_, **kwargs):
            cards.append(kwargs)
            if outcome == "no-verdict":
                return None
            return ElicitationResult(action="decline" if outcome == "decline" else "accept")

        monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", approve)
        decision = await gate.authorize_permission_call(
            inspection,
            request=None,
            harness="pi",
            arguments=arguments,
            conversation_store=store,
            runner_router=None,
            can_approve=outcome != "read-only",
        )
        assert decision.action == (
            Verdict.ALLOW if outcome in ("accept", "no-verdict") else Verdict.DENY
        )
        if outcome == "accept":
            assert len(cards) == 1
            assert cards[0]["elicitation_id"] == inspection.binding.approval_id()
            assert cards[0]["params"].phase == "permission_tier"
            # No extra runner lease authorization roundtrip.
            assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "switching", "ready"])
async def test_full_tier_allows_without_blocked_lockout(store, arguments, status):
    store.conversation.labels.update(
        ConfirmedPermissionState("full", 2, status, "tx").labels("pi")
    )
    result = await gate.inspect_permission_call(
        store.conversation,
        harness="pi",
        name="write",
        arguments=arguments,
        call_id="call",
        runner_router=None,
    )
    assert result.decision.action == Verdict.ALLOW


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", [None, "antigravity-native", "codex-native", "claude-native"])
async def test_non_pi_harnesses_are_not_gated_by_permission_gate(store, arguments, harness):
    result = await gate.inspect_permission_call(
        store.conversation,
        harness=harness,
        name="write",
        arguments=arguments,
        call_id="call",
        runner_router=None,
    )
    assert result.decision.action == Verdict.ALLOW
