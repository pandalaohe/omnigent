"""Server tests for K1 card stamps, advice sources, C4 redaction, and 4-channel blind mode."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx
import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.subagent_block_notifier import _format_block_notice
from omnigent.server import (
    approval_advice,
    child_approvals,
    permission_reviewer,
    user_preferences_store,
)
from omnigent.server.approval_advice import (
    cancel_all_advice_tasks,
    extract_call_fallback_explanation,
    redact_for_c4_advice,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.child_approvals import ApprovalAnswer
from omnigent.server.model_connections import ResolvedConnection
from omnigent.server.permission_reviewer import ReviewerSettings
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import routes_hooks as hooks_routes
from omnigent.server.schemas import ElicitationRequestParams
from omnigent.server.standing_approval import STANDING_APPROVAL_LABEL_KEY, StandingApprovalService
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    read_collab_settings,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.budgets import budget
from tests.server.helpers import create_session_for_agent, create_test_agent

pytestmark = pytest.mark.asyncio


def _patch_approval_prefs(
    monkeypatch: pytest.MonkeyPatch,
    policy: dict[str, Any],
) -> None:
    minutes = int(policy.get("timeout_minutes", 60))
    async_on = bool(policy.get("async_approvals", True))
    raw = {
        "timeoutMinutes": minutes,
        "stopTurn": False,
        "asyncApprovals": async_on,
        "policy": policy,
    }
    monkeypatch.setattr(
        user_preferences_store,
        "read_approval_timeout_raw",
        lambda *_a, **_kw: raw,
    )


async def test_k1_class_and_expiry_stamped_when_advice_off_or_blind(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every permission card carries K1 approval_class and approval_expiry even if off/blind."""
    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(
        hooks_routes,
        "_deliver_with_retry",
        AsyncMockReturn(True),
    )
    _patch_approval_prefs(
        monkeypatch,
        {
            "mode": "simple",
            "timeout_minutes": 45,
            "advice_source": "off",
            "async_approvals": True,
            "c4_redacted_advice": False,
        },
    )
    agent = await create_test_agent(client, "advice-off-blind-agent")
    session_id = await create_session_for_agent(client, agent["id"])

    # C1 local read with advice_source=off
    c1_resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json={
            "session_id": session_id,
            "tool_name": "Bash",
            "tool_input": {"command": "ls -la"},
            "cwd": "/opt/work/project",
        },
    )
    assert c1_resp.status_code == 200
    assert c1_resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # C4 secret path -> blind by default
    c4_resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json={
            "session_id": session_id,
            "tool_name": "Bash",
            "tool_input": {"command": "cat /opt/work/project/.env"},
            "cwd": "/opt/work/project",
        },
    )
    assert c4_resp.status_code == 200
    c4_msg = c4_resp.json()["hookSpecificOutput"]["decision"]["message"]
    assert "sys_approval_answer" not in c4_msg

    snaps = pending_elicitations.snapshot_for(session_id)
    assert len(snaps) == 2
    by_tool = {s["params"]["approval_class"]["code"]: s["params"] for s in snaps}
    assert by_tool["C1"]["approval_class"]["code"] == "C1"
    assert by_tool["C1"]["approval_expiry"]["timeout_s"] == 2700
    assert by_tool["C1"]["approval_blind"] is False
    assert by_tool["C1"]["approval_advice"] == {"source": "off", "status": "off"}

    assert by_tool["C4"]["approval_class"]["code"] == "C4"
    assert by_tool["C4"]["approval_expiry"]["timeout_s"] == 2700
    assert by_tool["C4"]["approval_blind"] is True
    assert by_tool["C4"]["approval_advice"] == {"source": "blind", "status": "blind"}

    await cancel_all_advice_tasks()
    await orchestration.cancel_detached_elicitation_tasks()


async def test_async_self_advice_live_update_and_self_decision_refusal(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Own session explains itself via pass_to_user and updates the card; self approve fails."""
    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", AsyncMockReturn(True))
    monkeypatch.setattr(approval_advice, "SELF_ADVICE_FALLBACK_DELAY_S", 10.0)

    _patch_approval_prefs(
        monkeypatch,
        {
            "mode": "simple",
            "timeout_minutes": 60,
            "advice_source": "session_explanation",
            "async_approvals": True,
        },
    )
    agent = await create_test_agent(client, "self-advice-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    self_conv = store.get_conversation(session_id)
    assert self_conv is not None

    published_events: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def _capture_publish(sid: str, ev: dict[str, Any]) -> None:
        if sid == session_id:
            published_events.append(ev)
        real_publish(sid, ev)

    monkeypatch.setattr(session_stream, "publish", _capture_publish)
    try:
        resp = await client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={
                "session_id": session_id,
                "tool_name": "Bash",
                "tool_input": {"command": "pytest tests/unit"},
                "cwd": "/opt/work/project",
            },
        )
        assert resp.status_code == 200
        pending_msg = resp.json()["hookSpecificOutput"]["decision"]["message"]
        assert "sys_approval_answer" in pending_msg
        assert "decision='pass_to_user'" in pending_msg

        snap = pending_elicitations.snapshot_for(session_id)
        assert len(snap) == 1
        eid = snap[0]["elicitation_id"]
        assert snap[0]["params"]["approval_advice"] == {
            "source": "self",
            "status": "awaiting_self",
            "c4_redacted": False,
        }

        # Session must never approve or decline its own card
        bad = await child_approvals.answer(
            self_conv,
            session_id,
            eid,
            ApprovalAnswer(decision="approve", reason="I want it"),
            store,
        )
        assert bad == {"status": "refused", "code": "not_answerer"}

        # Session attaches self-explanation via pass_to_user
        ok = await child_approvals.answer(
            self_conv,
            session_id,
            eid,
            ApprovalAnswer(
                decision="pass_to_user",
                reason="self-explanation",
                note="Need to verify unit tests pass before finishing.",
                recommend="approve",
            ),
            store,
        )
        assert ok == {"status": "advised"}

        live = pending_elicitations.lookup(eid, conversation_id=session_id)
        assert live is not None
        live_advice = live[1]["params"]["approval_advice"]
        assert live_advice["source"] == "self"
        assert live_advice["status"] == "ready"
        assert live_advice["recommendation"] == "approve"
        assert live_advice["explanation"] == "Need to verify unit tests pass before finishing."

        # Verify SSE broadcast carried advice_update=True
        assert any(
            ev.get("advice_update") is True and ev.get("elicitation_id") == eid
            for ev in published_events
        )

        # Verify persisted in DetachedCard payload
        cards = await asyncio.to_thread(store.list_detached_cards)
        matching = [c for c in cards if c.elicitation_id == eid]
        assert matching and matching[0].payload["approval_advice"]["status"] == "ready"
    finally:
        await cancel_all_advice_tasks()
        await orchestration.cancel_detached_elicitation_tasks()


async def test_soft_fallback_timer_and_blocking_fallback(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async card falls back after 20s timeout; late self-advice upgrades fallback to ready."""
    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", AsyncMockReturn(True))
    monkeypatch.setattr(approval_advice, "SELF_ADVICE_FALLBACK_DELAY_S", 0.05)

    _patch_approval_prefs(
        monkeypatch,
        {
            "mode": "simple",
            "advice_source": "session_explanation",
            "async_approvals": True,
        },
    )
    agent = await create_test_agent(client, "fallback-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_fallback_1",
                data=MessageData(
                    role="assistant",
                    agent="fallback-agent",
                    content=[{"type": "output_text", "text": "Checking build artifacts next."}],
                ),
            )
        ],
    )

    # Also verify immediate blocking fallback extraction without waiting for a timer
    blocking_fb = extract_call_fallback_explanation(
        {"message": "Run cmd"},
        store,
        session_id,
        tool_input={"justification": "Inspect artifacts"},
        redact=False,
    )
    assert blocking_fb is not None
    assert "Inspect artifacts" in blocking_fb
    assert "Checking build artifacts next." in blocking_fb

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json={
            "session_id": session_id,
            "tool_name": "Bash",
            "tool_input": {
                "command": "ls /opt/work/project/dist",
                "description": "Inspect output bundle",
            },
            "cwd": "/opt/work/project",
        },
    )
    assert resp.status_code == 200
    eid = pending_elicitations.snapshot_for(session_id)[0]["elicitation_id"]

    deadline = time.monotonic() + budget(3.0)
    while time.monotonic() < deadline:
        live = pending_elicitations.lookup(eid, conversation_id=session_id)
        if live is not None and live[1]["params"]["approval_advice"]["status"] == "fallback":
            break
        await asyncio.sleep(0.02)

    live = pending_elicitations.lookup(eid, conversation_id=session_id)
    assert live is not None
    fb = live[1]["params"]["approval_advice"]
    assert fb["status"] == "fallback"
    assert "Inspect output bundle" in fb["explanation"]
    assert "Checking build artifacts next." in fb["explanation"]

    # Late self-advice still upgrades fallback -> ready
    self_conv = store.get_conversation(session_id)
    assert self_conv is not None
    upgraded = await child_approvals.answer(
        self_conv,
        session_id,
        eid,
        ApprovalAnswer(
            decision="pass_to_user",
            reason="self-explanation",
            note="Bundle inspection confirms build completed.",
            recommend="approve",
        ),
        store,
    )
    assert upgraded == {"status": "advised"}
    live_after = pending_elicitations.lookup(eid, conversation_id=session_id)
    assert live_after is not None
    assert live_after[1]["params"]["approval_advice"]["status"] == "ready"

    await cancel_all_advice_tasks()
    await orchestration.cancel_detached_elicitation_tasks()


async def test_model_advisor_success_empty_rejected_and_unconfigured(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model advisor loads async, rejects bare verdicts, and handles unconfigured state."""
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)

    # 1. Unconfigured connection -> explicit unavailable
    unconf = await permission_reviewer.advise_with_model(
        prefs_store=prefs_store,
        owner_id=RESERVED_USER_LOCAL,
        params={"message": "Run script", "content_preview": "ls"},
        approval_class="C1",
    )
    assert unconf["status"] == "unavailable"
    assert "No advice model" in unconf["reason"]

    # 2. Valid JSON response -> ready with explanation
    conn = ResolvedConnection(
        base_url="http://gateway.invalid",
        api_key="test-placeholder",
        wire_api="responses",
    )
    monkeypatch.setattr(permission_reviewer, "_load_model_connections", lambda: {"proxy": {}})
    monkeypatch.setattr(
        permission_reviewer,
        "resolve_reviewer_models",
        lambda *_a, **_kw: ("row1", "advisor-small-model", None, None),
    )
    monkeypatch.setattr(permission_reviewer, "resolve_connection", lambda *_a, **_kw: conn)

    async def _good_post(*_a: Any, **_kw: Any) -> str:
        return json.dumps(
            {
                "recommendation": "decline",
                "explanation": "Modifies shared repository remote history.",
            }
        )

    monkeypatch.setattr(permission_reviewer, "_post_gateway_text", _good_post)
    ready = await permission_reviewer.advise_with_model(
        prefs_store=prefs_store,
        owner_id=RESERVED_USER_LOCAL,
        params={"message": "Push force", "content_preview": "git push --force"},
        approval_class="C2",
        settings_override=ReviewerSettings(
            connection="proxy", row="row1", model="advisor-small-model"
        ),
    )
    assert ready["source"] == "model"
    assert ready["status"] == "ready"
    assert ready["recommendation"] == "decline"
    assert ready["explanation"] == "Modifies shared repository remote history."

    # 3. Bare verdict without explanation -> rejected cleanly to unavailable
    async def _empty_explanation_post(*_a: Any, **_kw: Any) -> str:
        return json.dumps({"recommendation": "approve", "explanation": "   "})

    monkeypatch.setattr(permission_reviewer, "_post_gateway_text", _empty_explanation_post)
    rejected = await permission_reviewer.advise_with_model(
        prefs_store=prefs_store,
        owner_id=RESERVED_USER_LOCAL,
        params={"message": "Run script", "content_preview": "ls"},
        approval_class="C1",
        settings_override=ReviewerSettings(
            connection="proxy", row="row1", model="advisor-small-model"
        ),
    )
    assert rejected["status"] == "unavailable"
    assert "bad_response" in rejected["reason"]


async def test_mother_first_note_only_delivery_and_disable_toggle(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """note_only offers deliver live notices via OfferTicket._pending and clear on timeout."""
    pending_elicitations.reset_for_tests()
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(root, "grant", ["answer-child-approvals"], source="test")
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=root.id,
    )

    notices_sent: list[str] = []

    async def _fake_post_sys(session_id: str, text: str, **_kwargs: Any) -> bool:
        notices_sent.append(f"{session_id}:{text}")
        return True

    monkeypatch.setattr(orchestration, "_post_system_message", _fake_post_sys)

    # Child C2 (advise degree -> mode=note_only)
    c2_eid = f"elicit_{uuid.uuid4().hex}"
    c2_event = {
        "type": "response.elicitation_request",
        "elicitation_id": c2_eid,
        "params": {
            "mode": "form",
            "message": "Child wants to call Bash",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "tool_name": "Bash",
            "command": "rm -rf /tmp/build",
            "approval_class": {"code": "C2", "key": "destructive"},
            "approval_advice": {"source": "mother", "status": "loading", "c4_redacted": False},
            "approval_mother_first": True,
            "approval_policy_degree": "advise",
            "approval_advice_source": "session_explanation",
            "approval_blind": False,
        },
    }
    assert child_approvals.will_offer_to_mother(child.id, c2_event["params"], store) == "note_only"
    async with child_approvals.card_lock(child.id, c2_eid):
        ticket = await child_approvals.publish_request_locked(child.id, c2_event, store)
    # OfferTicket._pending must see note_only state='unanswered' so offer delivers to mother
    if ticket is not None:
        assert ticket._pending() is not None

    deadline = time.monotonic() + budget(3.0)
    while not notices_sent and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert notices_sent and c2_eid in notices_sent[0]

    # Mother cannot approve a C2 note_only card
    refused = await child_approvals.answer(
        root,
        child.id,
        c2_eid,
        ApprovalAnswer(decision="approve", reason="try"),
        store,
    )
    assert refused == {"status": "refused", "code": "user_only"}

    # Mother passes note -> updates approval_advice to source=mother, status=ready
    passed = await child_approvals.answer(
        root,
        child.id,
        c2_eid,
        ApprovalAnswer(
            decision="pass_to_user",
            reason="advising",
            note="Safe cleanup inside tmp directory only.",
            recommend="approve",
        ),
        store,
    )
    assert passed == {"status": "passed"}
    updated = pending_elicitations.lookup(c2_eid, conversation_id=child.id)
    assert updated is not None
    assert updated[1]["params"]["approval_advice"]["source"] == "mother"
    assert updated[1]["params"]["approval_advice"]["status"] == "ready"
    assert updated[1]["params"]["approval_advice"]["recommendation"] == "approve"

    # Toggle mother_first=False -> never offered to mother
    disabled_params = {**c2_event["params"], "approval_mother_first": False}
    disabled_params.pop("triage", None)
    assert child_approvals.will_offer_to_mother(child.id, disabled_params, store) is None

    # Test _return_to_user clears loading advice on an unanswered note_only card
    c5_eid = f"elicit_{uuid.uuid4().hex}"
    c5_event = {
        "type": "response.elicitation_request",
        "elicitation_id": c5_eid,
        "params": {
            "mode": "form",
            "message": "Grant standing approval?",
            "phase": "tool_call",
            "policy_name": "ask_on_standing_approval_grant",
            "approval_class": {"code": "C5", "key": "governance"},
            "approval_advice": {"source": "mother", "status": "loading", "c4_redacted": False},
            "approval_mother_first": True,
            "approval_policy_degree": "advise",
            "approval_advice_source": "session_explanation",
            "approval_blind": False,
        },
    }
    async with child_approvals.card_lock(child.id, c5_eid):
        await child_approvals.publish_request_locked(child.id, c5_event, store)
    c5_live = pending_elicitations.lookup(c5_eid, conversation_id=child.id)
    assert c5_live is not None
    c5_offer_id = c5_live[1]["params"]["triage"]["offer_id"]
    await child_approvals._return_to_user(child.id, c5_eid, c5_offer_id, store)
    after_return = pending_elicitations.lookup(c5_eid, conversation_id=child.id)
    assert after_return is not None
    assert after_return[1]["params"]["approval_advice"]["status"] == "unavailable"
    child_approvals.cancel_deadline(child.id, c2_eid)
    child_approvals.cancel_deadline(child.id, c5_eid)
    pending_elicitations.resolve(child.id, c2_eid)
    pending_elicitations.resolve(child.id, c5_eid)


async def test_c4_redaction_and_all_four_blind_channels(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """C4 redaction scrubs secrets; blind cards stay hidden across all 4 agent channels."""
    pending_elicitations.reset_for_tests()
    secret_val = "synthetic_" + "secret_token_value_9988"
    bearer_val = "Bearer " + "synthetic_bearer_jwt_9988"
    raw_cmd = f"curl -H '{bearer_val}' https://example.test --token {secret_val}"
    scrubbed = redact_for_c4_advice(raw_cmd)
    assert secret_val not in scrubbed
    assert "synthetic_bearer_jwt_9988" not in scrubbed
    assert "[REDACTED]" in scrubbed

    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(root, "grant", ["answer-child-approvals"], source="test")
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=root.id,
    )

    # C4 redacted fallback extraction
    fb = extract_call_fallback_explanation(
        {},
        None,
        child.id,
        tool_input={"description": f"Use API_KEY={secret_val} against .env"},
        redact=True,
    )
    assert fb is not None and secret_val not in fb

    # Blind card on child session -> verify ALL 4 agent channels redact while browser UI still sees
    agent = await create_test_agent(client, "blind-agent")
    api_session_id = await create_session_for_agent(client, agent["id"])
    blind_eid = f"elicit_{uuid.uuid4().hex}"
    blind_event = {
        "type": "response.elicitation_request",
        "elicitation_id": blind_eid,
        "params": {
            "mode": "form",
            "message": f"Secret op PASSWORD={secret_val}",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "tool_name": "Bash",
            "command": f"cat .env # API_KEY={secret_val}",
            "content_preview": f"PASSWORD={secret_val}",
            "approval_class": {"code": "C4", "key": "secrets"},
            "approval_expiry": {
                "expires_at": int(time.time() + 1800),
                "timeout_s": 1800,
                "timeout_action": "deny",
                "window_label": "30 min",
            },
            "approval_advice": {"source": "blind", "status": "blind"},
            "approval_blind": True,
            "approval_policy_degree": "blind",
            "approval_mother_first": True,
            "approval_advice_source": "session_explanation",
        },
    }

    # Channel 1: child_approvals.prepare_offer returns None; answer refuses with code='blind'
    offer = await child_approvals.prepare_offer(
        child.id, blind_eid, dict(blind_event["params"]), store
    )
    assert offer is None
    session_stream.publish(child.id, blind_event)
    refused = await child_approvals.answer(
        root,
        child.id,
        blind_eid,
        ApprovalAnswer(decision="approve", reason="try"),
        store,
    )
    assert refused == {"status": "refused", "code": "blind"}

    # Channel 2: pending_elicitations.project_for_peek redacts details
    peek_item = pending_elicitations.project_for_peek(blind_event)
    assert peek_item["blind"] is True
    assert secret_val not in peek_item["prompt"]
    assert "fields" not in peek_item

    # Channel 3: subagent_block_notifier._format_block_notice omits _block_reason
    notice = _format_block_notice(child, blind_event)
    assert secret_val not in notice
    assert "hidden from agents" in notice

    # Channel 4: GET /sessions/{id} and GET /sessions/{id}/elicitations/{eid}
    session_stream.publish(api_session_id, blind_event)
    try:
        # With runner header (agent caller) -> redacted
        agent_headers = {RUNNER_TUNNEL_TOKEN_HEADER: "tok_test_runner"}
        agent_snap = await client.get(f"/v1/sessions/{api_session_id}", headers=agent_headers)
        assert agent_snap.status_code == 200
        snap_pending = agent_snap.json()["pending_elicitations"][0]
        assert secret_val not in snap_pending["params"]["message"]
        assert snap_pending["params"]["approval_blind"] is True
        assert "content_preview" not in snap_pending["params"]

        agent_card = await client.get(
            f"/v1/sessions/{api_session_id}/elicitations/{blind_eid}",
            headers=agent_headers,
        )
        assert agent_card.status_code == 200
        assert secret_val not in agent_card.json()["message"]
        assert agent_card.json()["content_preview"] == ""
        assert agent_card.json()["approval_class"]["code"] == "C4"

        # Without runner header (human browser UI) -> full details preserved
        human_card = await client.get(f"/v1/sessions/{api_session_id}/elicitations/{blind_eid}")
        assert human_card.status_code == 200
        assert secret_val in human_card.json()["message"]
        assert secret_val in human_card.json()["content_preview"]
        assert human_card.json()["approval_blind"] is True

        # Cross-runner / agent callers cannot tighten or loosen approval card mode
        mode_denied = await client.patch(
            f"/v1/sessions/{api_session_id}/approval-card-mode",
            headers=agent_headers,
            json={"mode": "advise_only"},
        )
        assert mode_denied.status_code == 403
    finally:
        pending_elicitations.resolve(api_session_id, blind_eid)
        pending_elicitations.resolve(child.id, blind_eid)


def AsyncMockReturn(value: Any) -> Any:
    async def _fn(*_args: Any, **_kwargs: Any) -> Any:
        return value

    return _fn


async def test_sse_advice_update_preserves_top_level_marker(
    client: httpx.AsyncClient,
) -> None:
    """SSE validator and live stream preserve advice_update=True only when present."""
    from contextlib import aclosing
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.common import _SERVER_STREAM_EVENT_ADAPTER
    from omnigent.server.routes._sessions.helpers import _stream_live_events

    agent = await create_test_agent(client, "sse-advice-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    update_event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_sse_1",
        "advice_update": True,
        "params": {
            "mode": "form",
            "message": "Run tests",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "approval_advice": {
                "source": "self",
                "status": "ready",
                "recommendation": "approve",
                "explanation": "Verify unit suite.",
            },
        },
    }
    plain_event = {
        "type": "response.elicitation_request",
        "elicitation_id": "elicit_sse_2",
        "params": {
            "mode": "form",
            "message": "Run tests",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
        },
    }
    validated = _SERVER_STREAM_EVENT_ADAPTER.validate_python(update_event)
    assert validated.model_dump().get("advice_update") is True

    class _ConnectedReq:
        headers: dict[str, str] = {}
        state = SimpleNamespace()

        async def is_disconnected(self) -> bool:
            return False

    pending_elicitations.reset_for_tests()
    async with aclosing(_stream_live_events(_ConnectedReq(), session_id)) as events:  # type: ignore[arg-type]
        heartbeat = await anext(events)
        assert heartbeat.startswith("event: session.heartbeat\n")
        session_stream.publish(session_id, update_event)
        frame1 = await anext(events)
        data1 = next(ln for ln in frame1.splitlines() if ln.startswith("data: "))
        payload1 = json.loads(data1.removeprefix("data: "))
        assert payload1.get("advice_update") is True
        assert payload1["params"]["approval_advice"]["status"] == "ready"
        session_stream.publish(session_id, plain_event)
        frame2 = await anext(events)
        data2 = next(ln for ln in frame2.splitlines() if ln.startswith("data: "))
        payload2 = json.loads(data2.removeprefix("data: "))
        assert "advice_update" not in payload2


async def test_mandatory_governance_policies_force_c5_even_with_c1_timeout_approve(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All mandatory __ask_on_* policies classify as C5 and cannot timeout-approve under C1."""
    from fastapi import Request

    from omnigent.policies.types import Phase, PolicyAction, PolicyResult
    from omnigent.runtime.policies.builder import MANDATORY_GOVERNANCE_POLICY_NAMES
    from omnigent.server.approval_card_policy import classify_approval_class
    from omnigent.server.schemas import ElicitationRequestParams

    _patch_approval_prefs(
        monkeypatch,
        {
            "mode": "advanced",
            "timeout_minutes": 30,
            "classes": {
                "C1": {"degree": "auto", "advice_source": "inherit", "timeout_action": "approve"},
                "C5": {"degree": "advise", "advice_source": "inherit", "timeout_action": "deny"},
            },
        },
    )
    agent = await create_test_agent(client, "mandatory-c5-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)

    for policy_name in sorted(MANDATORY_GOVERNANCE_POLICY_NAMES):
        params = ElicitationRequestParams(
            mode="form",
            message=f"Approve governance change ({policy_name})?",
            requestedSchema={},
            phase=Phase.TOOL_CALL.value,
            policy_name=policy_name,
            content_preview="{}",
        )
        assert classify_approval_class(params) == "C5", policy_name
        dummy_req = Request({"type": "http", "headers": [], "app": client._transport.app})  # type: ignore[attr-defined]
        timeout_s, timeout_policy = orchestration._resolve_policy_ask_timeout_and_class(
            dummy_req,
            session_id=session_id,
            params=params,
            conversation_store=store,
            engine=None,
            result=PolicyResult(
                action=PolicyAction.ASK,
                reason="governance",
                deciding_policies=[policy_name],
            ),
        )
        assert timeout_s == 1800.0
        assert timeout_policy is not None
        assert timeout_policy.approval_class == "C5"
        assert timeout_policy.timeout_action == "deny"


async def test_agent_http_boundaries_block_mode_mutation_generic_resolve_and_blind_c4_leaks(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agent/runner credentials cannot mutate mode, resolve generic cards, or read blind/C4 raw."""
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.approval_card_policy import APPROVAL_CARD_MODE_LABEL_KEY
    from omnigent.server.routes._sessions.helpers import _stream_live_events

    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", AsyncMockReturn(True))

    agent = await create_test_agent(client, "boundary-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(root, "grant", ["answer-child-approvals"], source="test")
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=root.id,
    )

    secret_val = "synthetic_token_xyz_7788"
    c4_eid = f"elicit_{uuid.uuid4().hex}"
    c4_event = {
        "type": "response.elicitation_request",
        "elicitation_id": c4_eid,
        "params": {
            "mode": "form",
            "message": f"Run curl --token {secret_val}",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "content_preview": f"API_KEY={secret_val}",
            "approval_class": {"code": "C4", "key": "secrets"},
            "approval_advice": {
                "source": "self",
                "status": "awaiting_self",
                "c4_redacted": True,
            },
            "approval_blind": False,
        },
    }
    session_stream.publish(session_id, c4_event)
    blind_eid = f"elicit_{uuid.uuid4().hex}"
    blind_child_event = {
        "type": "response.elicitation_request",
        "elicitation_id": blind_eid,
        "params": {
            "mode": "form",
            "message": f"Secret child PASSWORD={secret_val}",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "content_preview": f"PASSWORD={secret_val}",
            "approval_class": {"code": "C4", "key": "secrets"},
            "approval_advice": {"source": "blind", "status": "blind"},
            "approval_blind": True,
        },
    }

    try:
        # 1. Generic PATCH /sessions/{id} cannot set or clear omnigent.approval_card_mode
        reserved_patch = await client.patch(
            f"/v1/sessions/{session_id}",
            json={"labels": {APPROVAL_CARD_MODE_LABEL_KEY: "inherit"}},
        )
        assert reserved_patch.status_code == 400

        # 2. ORCHESTRATION_SOURCE_HEADER blocked on /approval-card-mode, /resolve, /events approval
        orch_headers = {ORCHESTRATION_SOURCE_HEADER: root.id}
        mode_orch = await client.patch(
            f"/v1/sessions/{session_id}/approval-card-mode",
            headers=orch_headers,
            json={"mode": "advise_only"},
        )
        assert mode_orch.status_code == 403

        resolve_orch = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{c4_eid}/resolve",
            headers=orch_headers,
            json={"action": "accept"},
        )
        assert resolve_orch.status_code == 403

        event_orch = await client.post(
            f"/v1/sessions/{session_id}/events",
            headers=orch_headers,
            json={"type": "approval", "elicitation_id": c4_eid, "action": "accept"},
        )
        assert event_orch.status_code == 403

        resolve_tunnel = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{c4_eid}/resolve",
            headers={RUNNER_TUNNEL_TOKEN_HEADER: "tok_runner"},
            json={"action": "accept"},
        )
        assert resolve_tunnel.status_code == 403

        # 3. C4 raw secret stays redacted for agent callers across REST and project_for_peek
        agent_c4_get = await client.get(
            f"/v1/sessions/{session_id}/elicitations/{c4_eid}",
            headers=orch_headers,
        )
        assert agent_c4_get.status_code == 200
        assert secret_val not in agent_c4_get.json()["message"]
        assert secret_val not in agent_c4_get.json()["content_preview"]

        agent_c4_snap = await client.get(f"/v1/sessions/{session_id}", headers=orch_headers)
        assert agent_c4_snap.status_code == 200
        snap_c4 = agent_c4_snap.json()["pending_elicitations"][0]["params"]
        assert secret_val not in snap_c4["message"]
        assert secret_val not in snap_c4["content_preview"]

        c4_peek = pending_elicitations.project_for_peek(c4_event)
        assert secret_val not in (c4_peek["prompt"] or "")

        # 4. Self-explanation refuses non-'self-explanation' reason
        session_conv = store.get_conversation(session_id)
        assert session_conv is not None
        wrong_reason = await child_approvals.answer(
            session_conv,
            session_id,
            c4_eid,
            ApprovalAnswer(
                decision="pass_to_user",
                reason="custom-bypass-reason",
                note="Need check.",
                recommend="approve",
            ),
            store,
        )
        assert wrong_reason == {"status": "refused", "code": "invalid_reason"}

        # 5. Agent SSE stream redacts mirrored child blind card while human stream keeps details
        from contextlib import aclosing
        from types import SimpleNamespace

        class _RunnerReq:
            headers: dict[str, str] = {}
            state = SimpleNamespace(auth_purpose="runner")

            async def is_disconnected(self) -> bool:
                return False

        async with aclosing(_stream_live_events(_RunnerReq(), root.id)) as agent_events:  # type: ignore[arg-type]
            hb = await anext(agent_events)
            assert hb.startswith("event: session.heartbeat\n")
            pending_elicitations.record_publish(child.id, blind_child_event)
            await child_approvals._mirror_to_ancestors(
                store,
                child.id,
                blind_child_event,
            )
            async with asyncio.timeout(budget(3.0)):
                frame = await anext(agent_events)
            data_line = next(ln for ln in frame.splitlines() if ln.startswith("data: "))
            payload = json.loads(data_line.removeprefix("data: "))
            assert secret_val not in payload["params"]["message"]
            assert payload["params"].get("content_preview") is None
            assert payload["params"]["approval_blind"] is True
    finally:
        pending_elicitations.resolve(session_id, c4_eid)
        pending_elicitations.resolve(child.id, blind_eid)
        pending_elicitations.resolve(root.id, blind_eid)


async def test_pi_and_ag_policy_and_mother_first_gate_before_reviewer(
    tmp_path: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Respect blind/advice ceilings and settle explicit auto decisions before parent offers."""
    from omnigent.permission_tiers import Verdict
    from omnigent.server import permission_gate as gate
    from omnigent.server.app import create_app
    from omnigent.server.approval_card_policy import APPROVAL_CARD_MODE_LABEL_KEY
    from omnigent.server.permission_reviewer import (
        ReviewerSettings,
        ReviewOutcome,
        clear_review_state,
    )
    from omnigent.server.permission_tiers import (
        PERMISSION_CAPABILITY_LABEL_KEY,
        PERMISSION_CAPABILITY_VALUE,
        BoundToolCall,
        ConfirmedPermissionState,
    )
    from omnigent.server.routes._antigravity_elicitation import to_elicitation_params
    from omnigent.server.routes.sessions import routes_hooks
    from omnigent.server.schemas import ElicitationResult
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    clear_review_state()
    routes_hooks.clear_agy_review_settlements()
    gate._active_approvals.clear()
    gate._consumed_approvals.clear()
    gate._settled_authorizations.clear()
    pending_elicitations.reset_for_tests()

    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    prefs_store.write_permission_reviewer(
        RESERVED_USER_LOCAL,
        ReviewerSettings(
            enabled=True,
            connection="litellm",
            row="primary",
            model="test-reviewer-model",
        ).model_dump(mode="json"),
    )
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 60,
            "asyncApprovals": False,
            "policy": {
                "mode": "simple",
                "timeout_minutes": 60,
                "async_approvals": False,
                "mother_first_for_children": True,
            },
        },
    )

    reviewer_calls: list[str] = []

    async def _fake_reviewer(_conv: Any, ask: Any, **_kw: Any) -> ReviewOutcome:
        reviewer_calls.append(ask.source)
        return ReviewOutcome(
            decision="allow",
            reason="Routine check",
            model="test-reviewer-model",
            latency_ms=1,
            prompt_digest="d1",
        )

    import omnigent.agent_controls as agent_controls_mod
    from omnigent.server import permission_reviewer as pr_mod

    monkeypatch.setattr(pr_mod, "answer_with_reviewer", _fake_reviewer)
    monkeypatch.setattr(
        orchestration,
        "_publish_and_wait_for_harness_elicitation",
        AsyncMockReturn(ElicitationResult(action="decline")),
    )
    monkeypatch.setattr(
        routes_hooks,
        "_publish_and_wait_for_harness_elicitation",
        AsyncMockReturn(ElicitationResult(action="decline")),
    )

    # 1. Pi C4 (gh auth token) + Simple C2 (rm -rf) + advise_only + blind_all all skip reviewer
    pi_state = ConfirmedPermissionState("auto", 2, "ready")
    pi_conv = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Pi auto",
        host_id=None,
        workspace="/opt/work/project",
        labels={
            **pi_state.labels("pi"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    monkeypatch.setattr(
        agent_controls_mod,
        "effective_permission_concept",
        lambda *_a, **_kw: "omni-automatic",
    )
    monkeypatch.setattr(
        pr_mod,
        "read_owner_reviewer_settings",
        lambda *_a, **_kw: ReviewerSettings(
            enabled=True, connection="litellm", row="primary", model="test-reviewer-model"
        ),
    )

    c4_args: dict[str, object] = {"command": "gh auth token"}
    c4_ins = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=pi_conv.id,
            host_id="local",
            tier_revision=2,
            name="bash",
            arguments=c4_args,
            call_id="c4_1",
        ),
        decision=gate.TierDecision(Verdict.ASK, "C4 ask", rule_id=None),
    )
    res_c4 = await gate.authorize_permission_call(
        c4_ins,
        request=None,
        harness="pi",
        arguments=c4_args,
        conversation_store=store,
        runner_router=None,
        conversation=pi_conv,
        user_preferences_store=prefs_store,
        turn_id="t1",
    )
    assert res_c4.action == Verdict.DENY
    assert reviewer_calls == []

    # C1 under blind_all must NOT invoke reviewer; cached C1 allow must invalidate on tighten
    c1_args: dict[str, object] = {"command": "git status"}
    c1_ins = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=pi_conv.id,
            host_id="local",
            tier_revision=2,
            name="bash",
            arguments=c1_args,
            call_id="c1_cache",
        ),
        decision=gate.TierDecision(Verdict.ASK, "C1 ask", rule_id=None),
    )
    allowed_first = await gate.authorize_permission_call(
        c1_ins,
        request=None,
        harness="pi",
        arguments=c1_args,
        conversation_store=store,
        runner_router=None,
        conversation=pi_conv,
        user_preferences_store=prefs_store,
        turn_id="t1",
    )
    assert allowed_first.action == Verdict.ALLOW
    assert reviewer_calls == ["pi_tier"]

    store.set_labels(pi_conv.id, {**pi_conv.labels, APPROVAL_CARD_MODE_LABEL_KEY: "blind_all"})
    replayed_after_blind = await gate.authorize_permission_call(
        c1_ins,
        request=None,
        harness="pi",
        arguments=c1_args,
        conversation_store=store,
        runner_router=None,
        conversation=pi_conv,  # Deliberately stale caller after the live restriction.
        user_preferences_store=prefs_store,
        turn_id="t1",
    )
    assert replayed_after_blind.action == Verdict.DENY
    assert reviewer_calls == ["pi_tier"]

    # 2. AG severe floor with advise_only mode skips answer_with_reviewer
    from omnigent.runtime.agent_cache import AgentCache

    reviewer_calls.clear()
    ag_artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    ag_app = create_app(
        conversation_store=store,
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=ag_artifact_store,
        agent_cache=AgentCache(artifact_store=ag_artifact_store, cache_dir=tmp_path / "cache"),
        user_preferences_store=prefs_store,
    )
    ag_state = ConfirmedPermissionState("omni-auto", 1, "ready")
    ag_conv = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="AG auto",
        host_id=None,
        workspace="/opt/work/project",
        labels={
            **ag_state.labels("antigravity-native"),
            APPROVAL_CARD_MODE_LABEL_KEY: "advise_only",
        },
    )
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_controls_mod,
        "answer_native_permission",
        lambda *_a, **_kw: SimpleNamespace(
            decision="ask_severe_floor",
            severe_floor_ask=SimpleNamespace(
                command="ls /opt/work/project",
                action_description="List project",
                tier_id="omni-auto",
                base_tier="omni-auto",
                tier_revision=1,
                recipe_digest="r1",
                concept="omni-automatic",
            ),
        ),
    )
    ag_params = to_elicitation_params(
        {
            "kind": "permission",
            "trajectory_id": "11111111-2222-3333-4444-555555555555",
            "step_index": 1,
            "spec": {
                "resource": {"action": "command", "target": "ls /opt/work/project"},
                "actionDescription": "List project",
            },
        },
        echo_waiting_step_id=True,
    )
    async with (
        ag_app.router.lifespan_context(ag_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ag_app), base_url="http://test"
        ) as ag_client,
    ):
        ag_resp = await ag_client.post(
            f"/v1/sessions/{ag_conv.id}/hooks/antigravity-elicitation-request",
            json={
                "elicitation_id": "elicit_agy_" + "b" * 32,
                "params": ag_params.model_dump(mode="json"),
            },
        )
        assert ag_resp.status_code == 200
        assert reviewer_calls == []

    # 3. An eligible parent never overrides the selected child reviewer.
    reviewer_calls.clear()
    mother = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(
        mother, "grant", ["answer-child-approvals"], source="test"
    )
    monkeypatch.setattr(child_approvals, "_active_root", lambda _r: True)
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=mother.id,
        labels={
            **pi_state.labels("pi"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    child_c1_args: dict[str, object] = {"command": "echo hi"}
    child_ins = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=child.id,
            host_id="local",
            tier_revision=2,
            name="bash",
            arguments=child_c1_args,
            call_id="child_c1",
        ),
        decision=gate.TierDecision(Verdict.ASK, "C1 child", rule_id=None),
    )

    async def authorize_child():
        return await gate.authorize_permission_call(
            child_ins,
            request=None,
            harness="pi",
            arguments=child_c1_args,
            conversation_store=store,
            runner_router=None,
            conversation=child,
            user_preferences_store=prefs_store,
            turn_id="t1",
        )

    # An explicit refusal is final even if a replay supplies the old conversation.
    async def block_child(_conv: Any, ask: Any, **_kw: Any) -> ReviewOutcome:
        reviewer_calls.append(ask.source)
        return ReviewOutcome("block", "Restricted operation", None, 1, "child-block")

    monkeypatch.setattr(pr_mod, "answer_with_reviewer", block_child)
    res_child = await authorize_child()
    assert res_child.action == Verdict.DENY
    assert res_child.rule_id == "auto_reviewer"
    assert reviewer_calls == ["pi_tier"]
    reviewer_calls.clear()
    store.set_labels(child.id, {**child.labels, APPROVAL_CARD_MODE_LABEL_KEY: "blind_all"})
    monkeypatch.setattr(pr_mod, "answer_with_reviewer", _fake_reviewer)
    replay = await authorize_child()
    assert replay.action == Verdict.DENY
    assert "Restricted operation" not in replay.reason
    assert reviewer_calls == []
    await cancel_all_advice_tasks()
    await orchestration.cancel_detached_elicitation_tasks()


async def test_round2_agent_session_header_nested_c4_blind_answer_and_error_tightening(
    client: httpx.AsyncClient,
    app: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AGENT_SESSION_HEADER blocked; C4 redaction & blind answer safe; store error tightened."""
    from types import SimpleNamespace

    from omnigent.permission_tiers import Verdict
    from omnigent.server import permission_gate as gate
    from omnigent.server.permission_tiers import (
        PERMISSION_CAPABILITY_LABEL_KEY,
        PERMISSION_CAPABILITY_VALUE,
        BoundToolCall,
        ConfirmedPermissionState,
    )
    from omnigent.server.session_collab import AGENT_SESSION_HEADER
    from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", AsyncMockReturn(True))

    # 1. X-Omnigent-Agent-Session is recognized as agent caller across write/read routes
    agent = await create_test_agent(client, "r2-agent-header")
    session_id = await create_session_for_agent(client, agent["id"])
    nested_secret = "tok_secret_value_nested_99887766"
    blind_eid = f"elicit_r2_hdr_{uuid.uuid4().hex}"
    c4_eid = f"elicit_r2_c4_{uuid.uuid4().hex}"
    session_stream.publish(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": blind_eid,
            "params": {
                "mode": "form",
                "message": "Read secret token?",
                "phase": "pre_tool_use",
                "approval_class": {"code": "C4", "key": "secrets"},
                "approval_blind": True,
            },
        },
    )
    session_stream.publish(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": c4_eid,
            "params": {
                "mode": "form",
                "message": f"Run curl -H 'Authorization: Bearer {nested_secret}'",
                "phase": "pre_tool_use",
                "approval_class": {"code": "C4", "key": "secrets"},
                "approval_blind": False,
                "approval_advice": {"source": "model", "status": "ready", "c4_redacted": True},
                "tool_input": {
                    "nested": {"headers": [f"API_KEY={nested_secret}"]},
                },
                "requestedSchema": {
                    "type": "object",
                    "properties": {
                        "secretField": {"title": f"token={nested_secret}"},
                    },
                },
                "unallowlisted_extra": nested_secret,
            },
        },
    )
    agent_hdr = {AGENT_SESSION_HEADER: "sess_caller_other"}
    assert (
        await client.patch(
            f"/v1/sessions/{session_id}/approval-card-mode",
            headers=agent_hdr,
            json={"mode": "advise_only"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/v1/sessions/{session_id}/elicitations/{blind_eid}/resolve",
            headers=agent_hdr,
            json={"action": "accept"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/v1/sessions/{session_id}/events",
            headers=agent_hdr,
            json={"type": "approval", "elicitation_id": blind_eid, "action": "accept"},
        )
    ).status_code == 403

    # 2. C4 allowlisted recursive projection hides nested strings, schema, & unallowlisted extras
    c4_read = await client.get(
        f"/v1/sessions/{session_id}/elicitations/{c4_eid}",
        headers=agent_hdr,
    )
    assert c4_read.status_code == 200
    c4_body = c4_read.json()
    assert nested_secret not in json.dumps(c4_body)
    assert "unallowlisted_extra" not in c4_body

    # 3. _persist_elicitation_answer hides blind card prompt & answer content from agent history
    blind_answer_params = {
        "mode": "form",
        "message": f"Secret prompt {nested_secret}",
        "approval_blind": True,
        "requestedSchema": {"properties": {"choice": {"title": f"Pick {nested_secret}"}}},
    }
    store_inst = app.state.conversation_store
    await orchestration._persist_elicitation_answer(
        session_id,
        blind_eid,
        blind_answer_params,
        hooks_routes.ElicitationResult(
            action="accept", content={"choice": f"val={nested_secret}"}
        ),
        store_inst,
    )
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    rendered_all = json.dumps(items)
    assert nested_secret not in rendered_all
    assert "hidden" in rendered_all.lower()
    pending_elicitations.resolve(session_id, blind_eid)
    pending_elicitations.resolve(session_id, c4_eid)

    # 4. Validate standing permissions before review without materializing defaults.
    store = SqlAlchemyConversationStore(db_uri)
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 60,
            "asyncApprovals": False,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 60,
                "async_approvals": False,
                "mother_first_for_children": True,
                "classes": {
                    "C2": {"degree": "auto", "advice_source": "off", "timeout_action": "deny"}
                },
            },
        },
    )
    monkeypatch.setattr(
        permission_reviewer,
        "read_owner_reviewer_settings",
        lambda *_a, **_kw: ReviewerSettings(enabled=True, model="fake-reviewer"),
    )
    pi_state = ConfirmedPermissionState("ask", 2, "ready")
    mother = store.create_conversation(
        conversation_id=uuid.uuid4().hex, title="Mother", host_id=None
    )
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="ChildErr",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=mother.id,
        labels={
            **pi_state.labels("pi"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    reviewer_calls: list[str] = []

    async def _boom_or_allow(*_a: Any, **_kw: Any) -> permission_reviewer.ReviewOutcome:
        reviewer_calls.append("called")
        return permission_reviewer.ReviewOutcome(
            decision="allow", reason="ok", model=None, latency_ms=1, prompt_digest="d"
        )

    monkeypatch.setattr(permission_reviewer, "answer_with_reviewer", _boom_or_allow)

    async def review_child(call_id: str) -> gate.TierDecision:
        args = {"command": "rm -rf /tmp/r2"}
        inspection = gate.InspectedPermissionCall(
            binding=BoundToolCall.bind(
                session_id=child.id,
                host_id="local",
                tier_revision=2,
                name="bash",
                arguments=args,
                call_id=call_id,
            ),
            decision=gate.TierDecision(Verdict.ASK, "C2 ask", rule_id=None),
        )
        return await gate.authorize_permission_call(
            inspection,
            request=None,
            harness="pi",
            arguments=args,
            conversation_store=store,
            runner_router=None,
            conversation=child,
            user_preferences_store=prefs_store,
        )

    published_fallback: list[ElicitationRequestParams] = []

    async def _cap_fallback(
        _req: Any, *, params: ElicitationRequestParams, **_kw: Any
    ) -> hooks_routes.ElicitationResult:
        published_fallback.append(params)
        return hooks_routes.ElicitationResult(action="decline")

    monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", _cap_fallback)
    original_labels = dict(store.get_conversation(mother.id).labels)
    assert STANDING_APPROVAL_LABEL_KEY not in original_labels
    assert (await review_child("absent")).action == Verdict.ALLOW
    assert reviewer_calls == ["called"] and not published_fallback
    assert store.get_conversation(mother.id).labels == original_labels
    reviewer_calls.clear()

    empty_record = json.dumps({"kinds": [], "exceptions": [], "events": [], "since": 1})
    store.set_labels(mother.id, {STANDING_APPROVAL_LABEL_KEY: empty_record})
    assert (await review_child("empty")).action == Verdict.ALLOW
    assert reviewer_calls == ["called"] and not published_fallback
    assert store.get_conversation(mother.id).labels == {
        **original_labels,
        STANDING_APPROVAL_LABEL_KEY: empty_record,
    }
    reviewer_calls.clear()
    # A valid snapshot does not make unreadable live project policy safe.
    malformed_project = SimpleNamespace(config={"orchestration": False})
    state = SimpleNamespace(
        project_store=SimpleNamespace(get=lambda *_a, **_kw: malformed_project)
    )
    store.set_labels(child.id, {PROJECT_LABEL_KEY: uuid.uuid4().hex})
    try:
        with monkeypatch.context() as project:
            project.setattr(orchestration, "_get_relay_auto_rotation_app_state", lambda _: state)
            assert (await review_child("invalid-project")).action == Verdict.DENY
        assert reviewer_calls == []
        assert len(published_fallback) == 1
        assert published_fallback.pop().approval_blind is True
    finally:
        store.delete_label(child.id, PROJECT_LABEL_KEY)
    for malformed in ("not-json", '{"chunks":2}'):
        broken = {**original_labels, STANDING_APPROVAL_LABEL_KEY: malformed}
        store.set_labels(mother.id, broken)
        assert (await review_child(uuid.uuid4().hex)).action == Verdict.DENY
        assert store.get_conversation(mother.id).labels == broken
        assert reviewer_calls == []
        assert len(published_fallback) == 1
        assert published_fallback.pop().approval_blind is True
    store.delete_label(mother.id, STANDING_APPROVAL_LABEL_KEY)
    # Missing defaults and an explicit empty list are valid. Both field
    # spellings must reject corruption before anything reaches the reviewer.
    envelope = prefs_store.get(RESERVED_USER_LOCAL)
    assert envelope is not None
    for defaults, valid in (
        ({"standingPassDefault": []}, True),
        ({"standingApprovalDefault": []}, True),
        ({"standingPassDefault": False}, False),
        ({"standingApprovalDefault": {}}, False),
        ({"standingPassDefault": ["install", None]}, False),
    ):
        scoped = {**envelope, "settings": {**envelope["settings"], "session_collab": defaults}}
        with monkeypatch.context() as account:
            account.setattr(prefs_store, "get", lambda _owner, row=scoped: row)
            # Peer reach reads its own constraints strictly, independently of grants.
            read_collab_settings(prefs_store, RESERVED_USER_LOCAL, strict=True)
            outcome = await review_child(uuid.uuid4().hex)
        if valid:
            assert outcome.action == Verdict.ALLOW
            assert reviewer_calls == ["called"] and not published_fallback
            reviewer_calls.clear()
        else:
            assert outcome.action == Verdict.DENY
            assert reviewer_calls == [] and len(published_fallback) == 1
            assert published_fallback.pop().approval_blind is True
        assert store.get_conversation(mother.id).labels == original_labels

    get_conversation = store.get_conversation

    def broken_read(sid: str):
        if sid == mother.id:
            raise RuntimeError("sensitive-fixture-db-detail")
        return get_conversation(sid)

    with monkeypatch.context() as failed_read:
        failed_read.setattr(store, "get_conversation", broken_read)
        denied_on_error = await review_child("r2_err_1")
    assert denied_on_error.action == Verdict.DENY
    assert "sensitive-fixture-db-detail" not in caplog.text
    assert reviewer_calls == []
    assert published_fallback
    assert len(published_fallback) == 1
    assert published_fallback[0].approval_blind is True
    assert published_fallback[0].approval_mother_first is False

    # 5. Mid-review tightening to blind_all rejects reviewer ALLOW & marks fallback card blind
    published_fallback.clear()
    top = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="TopTight",
        host_id=None,
        workspace="/opt/work/project",
        labels={
            **pi_state.labels("pi"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )

    async def _tighten_during_review(*_a: Any, **_kw: Any) -> permission_reviewer.ReviewOutcome:
        reviewer_calls.append("tighten")
        store.set_labels(top.id, {"omnigent.approval_card_mode": "blind_all"})
        return permission_reviewer.ReviewOutcome(
            decision="allow", reason="ok", model=None, latency_ms=1, prompt_digest="d"
        )

    monkeypatch.setattr(permission_reviewer, "answer_with_reviewer", _tighten_during_review)
    ins_tight = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=top.id,
            host_id="local",
            tier_revision=2,
            name="bash",
            arguments={"command": "rm -rf /tmp/tight"},
            call_id="r2_tight_1",
        ),
        decision=gate.TierDecision(Verdict.ASK, "C2 ask", rule_id=None),
    )
    res_tight = await gate.authorize_permission_call(
        ins_tight,
        request=None,
        harness="pi",
        arguments={"command": "rm -rf /tmp/tight"},
        conversation_store=store,
        runner_router=None,
        conversation=top,
        user_preferences_store=prefs_store,
    )
    assert res_tight.action == Verdict.DENY
    assert reviewer_calls == ["tighten"]
    assert published_fallback and published_fallback[0].approval_blind is True

    # 6. Note-free parent pass_to_user triggers fallback instead of stuck loading
    StandingApprovalService(store).change(
        mother, "grant", ["answer-child-approvals"], source="test"
    )
    child_pass = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="ChildPass",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=mother.id,
    )
    pass_eid = f"elicit_pass_{uuid.uuid4().hex}"
    session_stream.publish(
        child_pass.id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": pass_eid,
            "params": {
                "mode": "form",
                "message": "Run script?",
                "phase": "pre_tool_use",
                "policy_name": "claude_native_permission",
                "tool_name": "Bash",
                "command": "echo hi",
                "tool_input": {
                    "command": "echo hi",
                    "description": "Fallback after empty parent pass",
                },
                "approval_class": {"code": "C2", "key": "destructive"},
                "approval_advice": {"source": "mother", "status": "loading", "c4_redacted": False},
                "approval_mother_first": True,
                "approval_policy_degree": "advise",
                "approval_advice_source": "session_explanation",
                "triage": {
                    "state": "unanswered",
                    "mode": "note_only",
                    "offer_id": "offer_pass_empty",
                    "root_session_id": mother.id,
                },
            },
        },
    )
    child_approvals._active_offer_ids[(child_pass.id, pass_eid)] = "offer_pass_empty"
    pass_res = await child_approvals.answer(
        mother,
        child_pass.id,
        pass_eid,
        ApprovalAnswer.model_construct(
            decision="pass_to_user",
            reason="handoff",
            note=None,
            recommend=None,
        ),
        store,
    )
    assert pass_res == {"status": "passed"}
    pass_live = pending_elicitations.lookup(pass_eid, conversation_id=child_pass.id)
    assert pass_live is not None
    assert pass_live[1]["params"]["approval_advice"]["status"] == "fallback"
    pending_elicitations.resolve(child_pass.id, pass_eid)
    session_stream.close(child_pass.id)
    session_stream.close(child.id)
    session_stream.close(top.id)
    await cancel_all_advice_tasks()
    await orchestration.cancel_detached_elicitation_tasks()


async def test_model_advisor_long_safe_command_c4_redaction_and_incomplete_refusal(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Model advisor gets complete <=16384 commands, scrubs C4 past 2000, refuses incomplete."""
    from omnigent.server.approval_command_review import command_sha256

    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    conn = ResolvedConnection(
        base_url="http://gateway.invalid",
        api_key="test-placeholder",
        wire_api="responses",
    )
    monkeypatch.setattr(permission_reviewer, "_load_model_connections", lambda: {"proxy": {}})
    monkeypatch.setattr(
        permission_reviewer,
        "resolve_reviewer_models",
        lambda *_a, **_kw: ("row1", "advisor-small-model", None, None),
    )
    monkeypatch.setattr(permission_reviewer, "resolve_connection", lambda *_a, **_kw: conn)

    seen_prompts: list[str] = []

    async def _capture_post(_client, _conn, *, user_prompt: str, **_kw: Any) -> str:
        seen_prompts.append(user_prompt)
        return json.dumps(
            {"recommendation": "approve", "explanation": "Inspected complete command."}
        )

    monkeypatch.setattr(permission_reviewer, "_post_gateway_text", _capture_post)
    settings = ReviewerSettings(connection="proxy", row="row1", model="advisor-small-model")

    # Complete >1024 and >4096 safe commands pass full command with command_complete=True.
    for pad, marker in ((1200, "TAIL_1024"), (4500, "TAIL_4096")):
        cmd = "echo '准备启动另一个程序'\n" + ("a" * pad) + f"\necho {marker}"
        res = await permission_reviewer.advise_with_model(
            prefs_store=prefs_store,
            owner_id=RESERVED_USER_LOCAL,
            params={
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "content_preview": json.dumps({"command": cmd})[:1024],
                "full_command": cmd,
                "command_sha256": command_sha256(cmd),
            },
            approval_class="C1",
            settings_override=settings,
        )
        assert res["status"] == "ready"
        parsed_prompt = json.loads(seen_prompts[-1])
        assert parsed_prompt["command_complete"] is True
        assert parsed_prompt["command"] == cmd
        assert marker in parsed_prompt["command"]

    # C4 secret past char 2000 is scrubbed before dispatch.
    fake_secret = "sk" + "_test_" + "abcdef1234567890"
    c4_cmd = "echo " + ("z" * 2100) + f" API_KEY={fake_secret}"
    c4_res = await permission_reviewer.advise_with_model(
        prefs_store=prefs_store,
        owner_id=RESERVED_USER_LOCAL,
        params={
            "phase": "permission_tier",
            "policy_name": "permission_tier_once",
            "tool_name": "sys_os_shell",
            "content_preview": json.dumps({"command": c4_cmd})[:1024],
            "full_command": c4_cmd,
            "command_sha256": command_sha256(c4_cmd),
        },
        approval_class="C4",
        c4_redacted=True,
        settings_override=settings,
    )
    assert c4_res["status"] == "ready"
    assert fake_secret not in seen_prompts[-1]
    assert "[REDACTED]" in seen_prompts[-1]

    # Incomplete, >16384, missing shell command, truncated JSON, and blind refuse without LLM call.
    calls_before = len(seen_prompts)
    refused_cases = [
        (
            {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "content_preview": json.dumps({"command": "echo " + ("q" * 1200)})[:1024],
            },
            False,
        ),
        (
            {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "command_incomplete": True,
                "content_preview": json.dumps({"command": "echo ok"}),
            },
            False,
        ),
        (
            {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "full_command": "echo " + ("m" * 16500),
                "command_sha256": command_sha256("echo " + ("m" * 16500)),
                "content_preview": "",
            },
            False,
        ),
        (
            {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "content_preview": "",
            },
            False,
        ),
        (
            {
                "phase": "tool_call",
                "tool_name": "write_to_file",
                "tool_input": {"truncated": True, "preview": '{"content": "abc'},
                "content_preview": '{"content": "abc',
            },
            False,
        ),
        (
            {
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "approval_blind": True,
                "full_command": "echo hidden",
                "command_sha256": command_sha256("echo hidden"),
            },
            False,
        ),
    ]
    for params, c4_flag in refused_cases:
        out = await permission_reviewer.advise_with_model(
            prefs_store=prefs_store,
            owner_id=RESERVED_USER_LOCAL,
            params=params,
            approval_class="C1",
            c4_redacted=c4_flag,
            settings_override=settings,
        )
        assert out["status"] == "unavailable", params
    assert len(seen_prompts) == calls_before


async def test_get_elicitation_exposes_safe_command_fields_and_respects_privacy(
    client: httpx.AsyncClient,
) -> None:
    """Human GET receives safe command fields; blind and C4 agent GETs redact/strip them."""
    from omnigent.server.approval_command_review import command_sha256

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "get-elicitation-cmd-agent")
    sid = await create_session_for_agent(client, agent["id"])
    agent_headers = {RUNNER_TUNNEL_TOKEN_HEADER: "tok_test_runner"}

    safe_cmd = "echo '准备启动另一个程序'\n" + ("a" * 1200) + "\necho SAFE_TAIL"
    safe_eid = f"elicit_{uuid.uuid4().hex}"
    session_stream.publish(
        sid,
        {
            "type": "response.elicitation_request",
            "elicitation_id": safe_eid,
            "params": {
                "mode": "form",
                "message": "Run safe command",
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "cwd": "/opt/work/project",
                "content_preview": json.dumps({"command": safe_cmd})[:1024],
                "full_command": safe_cmd,
                "command_sha256": command_sha256(safe_cmd),
                "approval_class": {"code": "C1", "key": "routine"},
            },
        },
    )

    blind_eid = f"elicit_{uuid.uuid4().hex}"
    session_stream.publish(
        sid,
        {
            "type": "response.elicitation_request",
            "elicitation_id": blind_eid,
            "params": {
                "mode": "form",
                "message": "Blind op",
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "cwd": "/opt/work/project",
                "content_preview": "secret",
                "full_command": "echo secret",
                "command_sha256": command_sha256("echo secret"),
                "approval_blind": True,
                "approval_class": {"code": "C4", "key": "secrets"},
            },
        },
    )

    secret_val = "sk" + "_test_" + "9876543210fedcba"
    c4_eid = f"elicit_{uuid.uuid4().hex}"
    session_stream.publish(
        sid,
        {
            "type": "response.elicitation_request",
            "elicitation_id": c4_eid,
            "params": {
                "mode": "form",
                "message": f"C4 op API_KEY={secret_val}",
                "phase": "permission_tier",
                "policy_name": "permission_tier_once",
                "tool_name": "sys_os_shell",
                "cwd": "/opt/work/project",
                "command": f"echo API_KEY={secret_val}",
                "full_command": f"echo API_KEY={secret_val}",
                "command_sha256": command_sha256(f"echo API_KEY={secret_val}"),
                "content_preview": f"echo API_KEY={secret_val}",
                "approval_class": {"code": "C4", "key": "secrets"},
                "approval_advice": {"source": "self", "status": "fallback", "c4_redacted": True},
            },
        },
    )
    try:
        human_safe = await client.get(f"/v1/sessions/{sid}/elicitations/{safe_eid}")
        assert human_safe.status_code == 200
        body = human_safe.json()
        assert body["full_command"] == safe_cmd
        assert body["command_sha256"] == command_sha256(safe_cmd)
        assert body["tool_name"] == "sys_os_shell"
        assert body["cwd"] == "/opt/work/project"

        agent_blind = await client.get(
            f"/v1/sessions/{sid}/elicitations/{blind_eid}",
            headers=agent_headers,
        )
        assert agent_blind.status_code == 200
        blind_body = agent_blind.json()
        assert blind_body["content_preview"] == ""
        assert "full_command" not in blind_body
        assert "command_sha256" not in blind_body
        assert "cwd" not in blind_body

        agent_c4 = await client.get(
            f"/v1/sessions/{sid}/elicitations/{c4_eid}",
            headers=agent_headers,
        )
        assert agent_c4.status_code == 200
        c4_body = agent_c4.json()
        assert secret_val not in json.dumps(c4_body)
        assert "full_command" not in c4_body
        assert "command_sha256" not in c4_body
        assert c4_body["cwd"] == "[redacted-path]"
    finally:
        pending_elicitations.resolve(sid, safe_eid)
        pending_elicitations.resolve(sid, blind_eid)
        pending_elicitations.resolve(sid, c4_eid)


async def test_advice_only_blind_offered_redacted_across_advice_routes_and_notifier(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Advice-only blind+offered cards resist overwrite and redact on advice, HTTP, notifier."""
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    pending_elicitations.reset_for_tests()
    agent = await create_test_agent(client, "advice-only-blind-agent")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=root.id,
    )
    secret_val = "example_advice_blind_secret_9012"
    cases = (
        ("elicit_adv_src", {"source": "blind", "explanation": secret_val}),
        ("elicit_adv_sts", {"status": "blind"}),
    )
    control_eid = "elicit_adv_control"
    events: list[dict[str, Any]] = []
    for eid, advice_payload in cases:
        ev = {
            "type": "response.elicitation_request",
            "elicitation_id": eid,
            "created_at": 1700000000.0,
            "extra_meta": secret_val,
            "params": {
                "mode": "form",
                "message": f"Secret op TOKEN={secret_val}",
                "content_preview": f"curl --token {secret_val}",
                "command": f"echo {secret_val}",
                "file_edit": {"path": f"/opt/work/{secret_val}.txt"},
                "permission_directories": [f"/opt/work/{secret_val}"],
                "requestedSchema": {"properties": {secret_val: {"type": "string"}}},
                "cwd": f"/opt/work/{secret_val}",
                "phase": "pre_tool_use",
                "policy_name": "claude_native_permission",
                "approval_class": {"code": "C4", "key": "secrets"},
                "approval_advice": advice_payload,
                "triage": {
                    "offer_id": f"off-{eid}",
                    "root_session_id": root.id,
                    "mode": "answer",
                    "state": "offered",
                },
            },
        }
        events.append(ev)
        pending_elicitations.record_publish(session_id, ev)

    control_event = {
        "type": "response.elicitation_request",
        "elicitation_id": control_eid,
        "params": {
            "mode": "form",
            "message": "Plain approval",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "approval_advice": {"source": "self", "status": "awaiting_self"},
        },
    }
    pending_elicitations.record_publish(session_id, control_event)

    try:
        # 1. publish_advice_update refuses to overwrite advice-only blind cards; control updates.
        for eid, original_advice in cases:
            updated = await approval_advice.publish_advice_update(
                session_id,
                eid,
                {"source": "self", "status": "ready", "explanation": "overwrite"},
                conversation_store=store,
            )
            assert updated is False
            stored = pending_elicitations.lookup(eid, conversation_id=session_id)
            assert stored is not None
            assert stored[1]["params"]["approval_advice"] == original_advice

        control_updated = await approval_advice.publish_advice_update(
            session_id,
            control_eid,
            {"source": "self", "status": "ready", "explanation": "safe update"},
            conversation_store=store,
        )
        assert control_updated is True

        # 2. Redaction helpers and block notifier hide all details from agents.
        for ev in events:
            for projected in (
                approval_advice.redact_blind_elicitation_event(ev),
                approval_advice.project_elicitation_for_caller(ev, is_agent=True),
            ):
                assert secret_val not in json.dumps(projected)
                assert "created_at" not in projected
                assert "extra_meta" not in projected
                params = projected["params"]
                assert params["approval_blind"] is True
                assert params["approval_advice"] == {"source": "blind", "status": "blind"}
                for hidden_key in (
                    "content_preview",
                    "command",
                    "file_edit",
                    "requestedSchema",
                    "cwd",
                    "triage",
                ):
                    assert hidden_key not in params

            notice = _format_block_notice(child, ev)
            assert "hidden from agents" in notice
            assert secret_val not in notice
            assert "/opt/work/project" not in notice

        # 3. HTTP elicitation GET & session snapshot redact for agent callers, keep human details.
        agent_header_sets = (
            {RUNNER_TUNNEL_TOKEN_HEADER: "tok_test_runner"},
            {ORCHESTRATION_SOURCE_HEADER: root.id},
        )
        for eid, _ in cases:
            for agent_headers in agent_header_sets:
                agent_card = await client.get(
                    f"/v1/sessions/{session_id}/elicitations/{eid}",
                    headers=agent_headers,
                )
                assert agent_card.status_code == 200
                body = agent_card.json()
                assert body["status"] == "pending"
                assert body["policy_name"] == ""
                assert body["content_preview"] == ""
                assert body["approval_blind"] is True
                assert secret_val not in json.dumps(body)
                for hidden_key in (
                    "created_at",
                    "approval_advice",
                    "file_edit",
                    "permission_directories",
                ):
                    assert hidden_key not in body

            human_card = await client.get(f"/v1/sessions/{session_id}/elicitations/{eid}")
            assert human_card.status_code == 200
            assert secret_val in human_card.json()["message"]

        for agent_headers in agent_header_sets:
            snap = await client.get(f"/v1/sessions/{session_id}", headers=agent_headers)
            assert snap.status_code == 200
            blind_items = [
                item
                for item in snap.json()["pending_elicitations"]
                if item["elicitation_id"] in {cases[0][0], cases[1][0]}
            ]
            assert len(blind_items) == 2
            assert secret_val not in json.dumps(blind_items)
            for item in blind_items:
                assert "created_at" not in item
                assert "extra_meta" not in item
    finally:
        for eid, _ in cases:
            pending_elicitations.resolve(session_id, eid)
        pending_elicitations.resolve(session_id, control_eid)
        await cancel_all_advice_tasks()
        await orchestration.cancel_detached_elicitation_tasks()


async def test_source_and_status_only_blind_redaction_in_child_approvals_and_orchestration(
    db_uri: str,
) -> None:
    """Source/status-only blind cards stay non-offered and redacted in child_approvals & orch."""
    from dataclasses import replace

    from omnigent.server.schemas import ElicitationResult

    pending_elicitations.reset_for_tests()
    store = SqlAlchemyConversationStore(db_uri)
    mother = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(
        mother, "grant", ["answer-child-approvals"], source="test"
    )
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Child",
        host_id=None,
        workspace="/opt/work/project",
        parent_conversation_id=mother.id,
    )
    secret_val = "example_partial_blind_secret_5678"
    cases = (
        ("src", {"source": "blind"}),
        ("sts", {"status": "blind"}),
    )
    control_advice = {"source": "self", "status": "ready"}
    control_eid = "elicit_ctrl_nonblind"
    eids_to_clean: list[str] = [control_eid]

    def _base_params(advice_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "mode": "form",
            "message": f"Sensitive op {secret_val}",
            "phase": "pre_tool_use",
            "policy_name": "claude_native_permission",
            "tool_name": "Bash",
            "command": f"echo {secret_val}",
            "approval_advice": dict(advice_payload),
        }

    def _acp_params(advice_payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "mode": "form",
            "message": f"ACP op {secret_val}",
            "phase": "acp_permission",
            "policy_name": "acp_permission",
            "approval_advice": dict(advice_payload),
        }

    try:
        ctrl_params = _base_params(control_advice)
        assert child_approvals._effective_offer_mode(ctrl_params) == "answer"
        assert child_approvals.will_offer_to_mother(child.id, ctrl_params, store) == "answer"
        assert child_approvals._supports_inline_decline_feedback(ctrl_params) is True
        assert (
            child_approvals._supports_post_decline_continuation(_acp_params(control_advice))
            is True
        )

        ctrl_ev = {
            "type": "response.elicitation_request",
            "elicitation_id": control_eid,
            "params": ctrl_params,
        }
        pending_elicitations.record_publish(child.id, ctrl_ev)
        assert child_approvals.was_narrowed_blind(child.id, control_eid) is False
        await orchestration._persist_elicitation_answer(
            child.id,
            control_eid,
            ctrl_ev["params"],
            ElicitationResult(action="accept", content={"answer": "control_visible"}),
            store,
        )
        ctrl_items = json.dumps(
            [item.data.model_dump() for item in store.list_items(child.id).data]
        )
        assert "control_visible" in ctrl_items
        assert secret_val in ctrl_items
        ctrl_notice = _format_block_notice(child, ctrl_ev)
        assert "/opt/work/project" in ctrl_notice
        child_with_wt = replace(
            child,
            worktree="/opt/work/secret-wt",
            workspace="/opt/work/project",
        )

        for tag, advice_payload in cases:
            eid = f"elicit_partial_blind_{tag}"
            eid_prep = f"elicit_partial_prep_{tag}"
            eids_to_clean.extend([eid, eid_prep])

            base_params = _base_params(advice_payload)
            assert child_approvals._effective_offer_mode(base_params) is None
            assert child_approvals.will_offer_to_mother(child.id, base_params, store) is None
            assert child_approvals._supports_inline_decline_feedback(base_params) is False
            assert (
                child_approvals._supports_post_decline_continuation(_acp_params(advice_payload))
                is False
            )

            prep_params = {
                **base_params,
                "triage": {
                    "offer_id": f"off-prep-{tag}",
                    "root_session_id": mother.id,
                    "mode": "answer",
                    "state": "offered",
                },
                "c2_recoverability": {"status": "verified"},
            }
            assert (
                await child_approvals.prepare_offer(child.id, eid_prep, prep_params, store) is None
            )
            assert "triage" not in prep_params
            assert "c2_recoverability" not in prep_params

            child_isolated = store.create_conversation(
                conversation_id=uuid.uuid4().hex,
                title=f"Child-{tag}",
                host_id=None,
                workspace="/opt/work/project",
                parent_conversation_id=mother.id,
            )
            ev = {
                "type": "response.elicitation_request",
                "elicitation_id": eid,
                "params": {
                    **base_params,
                    "triage": {
                        "offer_id": f"off-{tag}",
                        "root_session_id": mother.id,
                        "mode": "answer",
                        "state": "offered",
                    },
                },
            }
            pending_elicitations.record_publish(child_isolated.id, ev)
            try:
                assert child_approvals.was_narrowed_blind(child_isolated.id, eid) is True
                blind_notice = _format_block_notice(
                    child_with_wt,
                    {**ev, "params": {**ev["params"], "cwd": f"/opt/work/{secret_val}"}},
                )
                assert "hidden from agents" in blind_notice
                assert secret_val not in blind_notice
                assert "/opt/work/secret-wt" not in blind_notice
                assert "/opt/work/project" not in blind_notice
                ans_res = await child_approvals.answer(
                    mother,
                    child_isolated.id,
                    eid,
                    ApprovalAnswer.model_construct(decision="approve", reason="try"),
                    store,
                )
                assert ans_res == {"status": "refused", "code": "blind"}

                await orchestration._persist_elicitation_answer(
                    child_isolated.id,
                    eid,
                    ev["params"],
                    ElicitationResult(action="accept", content={"answer": secret_val}),
                    store,
                )
                persisted_blob = json.dumps(
                    [item.data.model_dump() for item in store.list_items(child_isolated.id).data]
                )
                assert "Approval request (hidden from agent)." in persisted_blob
                assert "[hidden]" in persisted_blob
                assert secret_val not in persisted_blob

                decline_data: dict[str, Any] = {
                    "elicitation_id": eid,
                    "action": "decline",
                    "content": {"reason": secret_val, "feedback": secret_val},
                }
                await orchestration._resolve_elicitation_locked(
                    child_isolated.id,
                    decline_data,
                    None,
                    store,
                    answered_by={"session_id": mother.id, "reason": "mother_note"},
                )
                assert "reason" not in decline_data["content"]
                assert "feedback" not in decline_data["content"]
                assert "omnigent_answered_by" not in (decline_data.get("_meta") or {})
                assert child_approvals.was_narrowed_blind(child_isolated.id, eid) is True
            finally:
                pending_elicitations.resolve(child_isolated.id, eid)
    finally:
        for eid in eids_to_clean:
            pending_elicitations.resolve(child.id, eid)
        await cancel_all_advice_tasks()
        await orchestration.cancel_detached_elicitation_tasks()
