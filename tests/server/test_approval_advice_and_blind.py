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
from omnigent.server.standing_approval import StandingApprovalService
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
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
        conversation_id=f"conv_{uuid.uuid4().hex}",
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(root, "grant", ["answer-child-approvals"], source="test")
    child = store.create_conversation(
        conversation_id=f"conv_{uuid.uuid4().hex}",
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
        conversation_id=f"conv_{uuid.uuid4().hex}",
        title="Mother",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(root, "grant", ["answer-child-approvals"], source="test")
    child = store.create_conversation(
        conversation_id=f"conv_{uuid.uuid4().hex}",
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
