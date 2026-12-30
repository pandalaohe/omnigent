"""Server tests for approval expiry outcomes, C1-C5 hard locks, and async parity."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
from omnigent.permission_tiers import Verdict
from omnigent.runtime import pending_elicitations
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server import permission_gate as gate
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.permission_tiers import (
    PERMISSION_CAPABILITY_LABEL_KEY,
    PERMISSION_CAPABILITY_VALUE,
    BoundToolCall,
    ConfirmedPermissionState,
)
from omnigent.server.routes import sessions as sessions_route
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.approval_grants import approval_grants
from omnigent.server.routes.sessions import routes_hooks as hooks_routes
from omnigent.server.schemas import ElicitationRequestParams
from omnigent.server.user_preferences_store import (
    ApprovalTimeout,
    SqlAlchemyUserPreferencesStore,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from tests.budgets import budget
from tests.server.helpers import create_session_for_agent, create_test_agent

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_grants() -> None:
    approval_grants.clear()
    yield
    approval_grants.clear()


def _patch_timeout(
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeout_s: float = 0.08,
    stop_turn: bool = False,
    async_approvals: bool = False,
) -> None:
    monkeypatch.setattr(
        sessions_route,
        "read_approval_timeout",
        lambda *_args, **_kwargs: ApprovalTimeout(
            timeout_s=timeout_s,
            stop_turn=stop_turn,
            async_approvals=async_approvals,
        ),
    )


def _set_advanced_policy(
    app: FastAPI,
    approval_class: str,
    *,
    timeout_minutes: int = 30,
    timeout_action: str = "deny",
    async_approvals: bool = False,
) -> None:
    prefs_store: SqlAlchemyUserPreferencesStore = app.state.user_preferences_store
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "mode": "advanced",
            "timeout_minutes": timeout_minutes,
            "async_approvals": async_approvals,
            "classes": {
                approval_class: {
                    "degree": "advise",
                    "advice_source": "inherit",
                    "timeout_action": timeout_action,
                }
            },
        },
    )


async def test_blocking_hooks_deny_on_expiry_with_clear_reason(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude, Codex command/fileChange, Cursor, Native, and Pi UI all deny on expiry."""
    _patch_timeout(monkeypatch, timeout_s=0.06, stop_turn=False, async_approvals=False)
    monkeypatch.setattr(sessions_route, "_HARNESS_ELICITATION_REPARK_GRACE_S", 0.02)

    interrupts: list[str] = []

    async def _fake_forward(session_id: str, *_args: Any, **_kwargs: Any) -> Any:
        interrupts.append(session_id)
        return None

    monkeypatch.setattr(hooks_routes, "_forward_session_change_to_runner", _fake_forward)
    monkeypatch.setattr(hooks_routes, "_forward_codex_elicitation_interrupt", _fake_forward)

    agent = await create_test_agent(client, "test-blocking-expiry-deny")

    # 1. Claude PermissionRequest
    claude_sid = await create_session_for_agent(client, agent["id"])
    claude_resp = await client.post(
        f"/v1/sessions/{claude_sid}/hooks/permission-request",
        json={
            "session_id": "claude-1",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        },
    )
    assert claude_resp.status_code == 200
    claude_decision = claude_resp.json()["hookSpecificOutput"]["decision"]
    assert claude_decision["behavior"] == "deny"
    assert "expired" in claude_decision["message"].lower()

    # 2. Codex blocking command + fileChange
    codex_sid = await create_session_for_agent(client, agent["id"])
    codex_resp = await client.post(
        f"/v1/sessions/{codex_sid}/hooks/codex-elicitation-request",
        json={
            "id": 101,
            "method": "item/commandExecution/requestApproval",
            "params": {"command": "ls -la", "cwd": "/opt/work/project"},
        },
    )
    assert codex_resp.status_code == 200
    assert codex_resp.json() == {"decision": "decline"}

    # 3. Cursor permission request (timeout decline without runner interrupt when stop_turn=False)
    cursor_sid = await create_session_for_agent(client, agent["id"])
    cursor_resp = await client.post(
        f"/v1/sessions/{cursor_sid}/hooks/cursor-permission-request",
        json={
            "elicitation_id": f"elicit_cursor_{uuid.uuid4().hex}",
            "operation_type": "shell",
            "message": "Cursor wants approval to run echo ok",
            "content_preview": "echo ok",
        },
    )
    assert cursor_resp.status_code == 200
    cursor_json = cursor_resp.json()
    assert cursor_json["action"] == "decline"
    assert "expired" in cursor_json["content"]["reason"].lower()

    # 4. Native permission request (timeout decline without runner interrupt)
    native_sid = await create_session_for_agent(client, agent["id"])
    native_resp = await client.post(
        f"/v1/sessions/{native_sid}/hooks/native-permission-request",
        json={
            "elicitation_id": f"elicit_native_{uuid.uuid4().hex}",
            "agent": "goose",
            "operation_type": "shell",
            "message": "Run echo ok",
        },
    )
    assert native_resp.status_code == 200
    native_json = native_resp.json()
    assert native_json["action"] == "decline"
    assert "expired" in native_json["content"]["reason"].lower()

    # 5. Pi Extension UI confirm
    pi_sid = await create_session_for_agent(client, agent["id"])
    pi_resp = await client.post(
        f"/v1/sessions/{pi_sid}/hooks/pi-extension-ui",
        json={
            "elicitation_id": f"elicit_pi_{uuid.uuid4().hex}",
            "request": {
                "id": "pi-ui-1",
                "method": "confirm",
                "title": "Run tool?",
                "message": "Confirm Bash tool execution",
            },
        },
    )
    assert pi_resp.status_code == 200
    assert pi_resp.json() == {"type": "extension_ui_response", "id": "pi-ui-1", "confirmed": False}
    assert interrupts == []


async def test_antigravity_blocking_policy_expiry_denies(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Antigravity WAITING elicitation denies cleanly when user policy budget expires."""
    _patch_timeout(monkeypatch, timeout_s=0.06, stop_turn=False, async_approvals=False)
    agent = await create_test_agent(client, "test-agy-policy-expiry")
    session_id = await create_session_for_agent(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/antigravity-elicitation-request",
        json={
            "elicitation_id": "elicit_agy_00000000000000000000000000000123",
            "params": {
                "mode": "form",
                "message": "Approve command execution: echo hello",
            },
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["action"] == "decline"
    assert "expired" in body["content"]["reason"].lower()


async def test_scaffold_evaluate_policy_allows_precard_and_elicit_declines_on_timeout() -> None:
    """TurnContext.evaluate_policy keeps pre-card allow-and-log; TurnContext.elicit declines."""
    queue: asyncio.Queue[Any] = asyncio.Queue()
    cancelled = asyncio.Event()
    ctx = TurnContext("resp_1", queue, cancelled, session_id="conv_1")

    elicit_res = await ctx.elicit(
        "elicit_timeout_1",
        ElicitationRequestParams(mode="form", message="Approve tool", requestedSchema=None),
        timeout_s=0.01,
    )
    assert elicit_res.action == "decline"
    assert "expired" in (elicit_res.content or {}).get("reason", "").lower()

    # Wait briefly via asyncio.wait_for monkeypatched TimeoutError in evaluate_policy.
    real_wait_for = asyncio.wait_for

    async def _raise_timeout(aw: Any, *_args: Any, **_kwargs: Any) -> Any:
        coro_task = asyncio.ensure_future(aw)
        coro_task.cancel()
        await asyncio.gather(coro_task, return_exceptions=True)
        raise TimeoutError()

    import omnigent.runtime.harnesses._scaffold as scaffold_mod

    orig_wait_for = scaffold_mod.asyncio.wait_for
    scaffold_mod.asyncio.wait_for = _raise_timeout  # type: ignore[assignment]
    try:
        verdict = await ctx.evaluate_policy("poleval_1", "TOOL_CALL", {"name": "Bash"})
    finally:
        scaffold_mod.asyncio.wait_for = orig_wait_for  # type: ignore[assignment]
        _ = real_wait_for
    assert verdict.action == "POLICY_ACTION_ALLOW"
    assert verdict.reason is None


async def test_advanced_timeout_approve_for_c1_c3_and_hard_lock_for_c4_c5(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Advanced timeout_action='approve' works on C1-C3 with audit notice; C4/C5 stay deny."""
    from dataclasses import replace as dc_replace

    from omnigent.server import approval_card_policy, user_preferences_store

    monkeypatch.setattr(sessions_route, "_HARNESS_ELICITATION_REPARK_GRACE_S", 0.02)
    orig_resolve = approval_card_policy.resolve_class_decision

    def _fast_decision(*args: Any, **kwargs: Any) -> Any:
        return dc_replace(orig_resolve(*args, **kwargs), timeout_s=0.06)

    monkeypatch.setattr(hooks_routes, "resolve_class_decision", _fast_decision)

    agent = await create_test_agent(client, "test-adv-timeout-actions")

    # C1 auto-approve on timeout
    monkeypatch.setattr(
        user_preferences_store,
        "read_approval_timeout_raw",
        lambda *_a, **_kw: {
            "timeoutMinutes": 30,
            "stopTurn": False,
            "asyncApprovals": False,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 30,
                "async_approvals": False,
                "classes": {
                    "C1": {
                        "degree": "advise",
                        "advice_source": "inherit",
                        "timeout_action": "approve",
                    },
                },
            },
        },
    )
    c1_sid = await create_session_for_agent(client, agent["id"])
    c1_resp = await client.post(
        f"/v1/sessions/{c1_sid}/hooks/permission-request",
        json={
            "session_id": "claude-c1",
            "tool_name": "Bash",
            "tool_input": {"command": "echo c1"},
        },
    )
    assert c1_resp.status_code == 200
    assert c1_resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    c1_items = (await client.get(f"/v1/sessions/{c1_sid}/items")).json()["data"]
    assert any(item.get("code") == "approval_timed_out_approved" for item in c1_items)

    # C4 hard lock even if tampered raw namespace sets timeout_action='approve'
    monkeypatch.setattr(
        user_preferences_store,
        "read_approval_timeout_raw",
        lambda *_a, **_kw: {
            "timeoutMinutes": 30,
            "stopTurn": False,
            "asyncApprovals": False,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 30,
                "async_approvals": False,
                "classes": {
                    "C4": {
                        "degree": "advise",
                        "advice_source": "inherit",
                        "timeout_action": "approve",
                    },
                    "C5": {
                        "degree": "advise",
                        "advice_source": "inherit",
                        "timeout_action": "approve",
                    },
                },
            },
        },
    )

    c4_sid = await create_session_for_agent(client, agent["id"])
    c4_resp = await client.post(
        f"/v1/sessions/{c4_sid}/hooks/permission-request",
        json={
            "session_id": "claude-c4",
            "tool_name": "Read",
            "tool_input": {"file_path": "/opt/work/project/.env"},
        },
    )
    assert c4_resp.status_code == 200
    assert c4_resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # C5 hard lock on sys_host_restart
    c5_sid = await create_session_for_agent(client, agent["id"])
    c5_resp = await client.post(
        f"/v1/sessions/{c5_sid}/hooks/permission-request",
        json={
            "session_id": "claude-c5",
            "tool_name": "mcp__omnigent__sys_host_restart",
            "tool_input": {},
        },
    )
    assert c5_resp.status_code == 200
    assert c5_resp.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    _ = db_uri


async def test_detached_async_expiry_delivers_denial_and_hints_on_rerequest(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Async detached card expiry notifies the session, records notice, and hints on retry."""
    _patch_timeout(monkeypatch, timeout_s=0.06, stop_turn=False, async_approvals=True)
    delivered: list[tuple[str, str]] = []

    async def _fake_deliver(session_id: str, text: str, **_kwargs: Any) -> bool:
        delivered.append((session_id, text))
        return True

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", _fake_deliver)

    agent = await create_test_agent(client, "test-detached-expiry")
    session_id = await create_session_for_agent(client, agent["id"])
    payload = {
        "session_id": "claude-async",
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf /tmp/nonexistent-test"},
        "cwd": "/opt/work/project",
    }

    first = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert first.status_code == 200
    assert first.json()["hookSpecificOutput"]["decision"]["behavior"] == "deny"

    # Delivery starts before the asynchronous card deletion. Observe both
    # effects within the same deadline before reissuing the request.
    deadline = time.monotonic() + budget(8.0)
    store = SqlAlchemyConversationStore(db_uri)
    while time.monotonic() < deadline:
        if delivered and not any(
            c.session_id == session_id for c in await asyncio.to_thread(store.list_detached_cards)
        ):
            break
        await asyncio.sleep(0.02)

    assert delivered
    assert "expired after" in delivered[0][1]
    assert "automatically denied" in delivered[0][1]

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert any(item.get("code") == "approval_timed_out" for item in items)

    assert [c for c in store.list_detached_cards() if c.session_id == session_id] == []

    # Re-issue after expiry notes the lapsed/expired prior ref.
    second = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json=payload,
    )
    assert second.status_code == 200
    second_msg = second.json()["hookSpecificOutput"]["decision"]["message"]
    assert "expired before re-issue" in second_msg

    # Clean up second detached task
    await orchestration.cancel_detached_elicitation_tasks()


async def test_restore_detached_cards_fails_closed_on_expired_pending_approval(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold restart with an expired pending approval card denies instead of resurrecting."""
    from omnigent.stores.conversation_store import DetachedCard

    delivered: list[tuple[str, str]] = []

    async def _fake_deliver(session_id: str, text: str, **_kwargs: Any) -> bool:
        delivered.append((session_id, text))
        return True

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", _fake_deliver)

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(
        conversation_id=f"conv_{uuid.uuid4().hex}",
        title="Restart test",
    )
    now = int(time.time())
    card = DetachedCard(
        elicitation_id="elicit_expired_restart_1",
        session_id=conv.id,
        kind="approval",
        state="pending",
        mirror=True,
        params=ElicitationRequestParams(
            mode="form",
            message="Approve Bash?",
            phase="pre_tool_use",
            tool_name="Bash",
        ).model_dump(mode="json"),
        payload={
            "aid": "aexpire1",
            "action": "Bash(echo hi)",
            "timeout_action": "approve",
            "window_label": "30m",
        },
        grant_key=["claude", "Bash", "echo hi"],
        verdict=None,
        delivery_text=None,
        created_at=now - 2000,
        expires_at=now - 10,
    )
    store.add_detached_card(card)

    await hooks_routes.restore_detached_cards(store, runner_router=None)
    deadline = time.monotonic() + budget(8.0)
    while not delivered and time.monotonic() < deadline:
        await asyncio.sleep(0.02)

    assert delivered and "automatically denied" in delivered[0][1]
    remaining = [c for c in store.list_detached_cards() if c.elicitation_id == card.elicitation_id]
    assert remaining == []


async def test_pi_native_async_defer_grant_and_tier_revision_invalidation(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi native /policies/evaluate defers async, grants once, and invalidates on tier_revision."""
    pending_elicitations.reset_for_tests()
    store = SqlAlchemyConversationStore(db_uri)
    state_v2 = ConfirmedPermissionState("ask", 2, "ready")
    conv = store.create_conversation(
        conversation_id=f"conv_{uuid.uuid4().hex}",
        title="Pi native session",
        host_id=None,
        workspace="/opt/work/project",
        labels={
            **state_v2.labels("pi-native"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )

    monkeypatch.setattr(
        sessions_route,
        "read_approval_timeout",
        lambda *_a, **_kw: ApprovalTimeout(timeout_s=1800, stop_turn=False, async_approvals=True),
    )

    async def _fake_deliver(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", _fake_deliver)

    arguments = {"path": "/opt/work/project/app.py", "content": "print(1)"}
    binding_v2 = BoundToolCall.bind(
        session_id=conv.id,
        host_id="local",
        tier_revision=2,
        name="write",
        arguments=arguments,
        call_id="call_1",
    )
    inspection_v2 = gate.InspectedPermissionCall(
        binding=binding_v2,
        decision=gate.TierDecision(Verdict.ASK, "Approve write once", rule_id=None),
    )

    # First call defers asynchronously and returns DENY with deferred_approval rule_id
    first_decision = await gate.authorize_permission_call(
        inspection_v2,
        request=None,
        harness="pi-native",
        arguments=arguments,
        conversation_store=store,
        runner_router=None,
        can_approve=True,
    )
    assert first_decision.action == Verdict.DENY
    assert first_decision.rule_id == "deferred_approval"
    assert "Approval pending" in first_decision.reason

    # Approve the detached card -> arms one-shot grant for tier_revision=2
    cards = store.list_detached_cards()
    assert len(cards) == 1
    eid = cards[0].elicitation_id
    await orchestration._resolve_elicitation_locked(
        conv.id,
        {"elicitation_id": eid, "action": "accept"},
        runner_router=None,
        conversation_store=store,
        file_store=None,
    )
    deadline = time.monotonic() + budget(8.0)
    while (
        not any(entry[2] == eid for entry in approval_grants._grants.values())
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(0.02)
    assert any(entry[2] == eid for entry in approval_grants._grants.values())

    # Bump conversation tier_revision to 3 -> stale rev=2 grant must NOT allow!
    state_v3 = ConfirmedPermissionState("ask", 3, "ready")
    store.set_labels(conv.id, {**conv.labels, **state_v3.labels("pi-native")})
    binding_v3 = BoundToolCall.bind(
        session_id=conv.id,
        host_id="local",
        tier_revision=3,
        name="write",
        arguments=arguments,
        call_id="call_2",
    )
    inspection_v3 = gate.InspectedPermissionCall(
        binding=binding_v3,
        decision=gate.TierDecision(Verdict.ASK, "Approve write once", rule_id=None),
    )
    rev3_decision = await gate.authorize_permission_call(
        inspection_v3,
        request=None,
        harness="pi-native",
        arguments=arguments,
        conversation_store=store,
        runner_router=None,
        can_approve=True,
    )
    assert rev3_decision.action == Verdict.DENY
    assert rev3_decision.rule_id == "deferred_approval"

    # Now approve rev=3 card and re-run at rev=3 -> allowed once!
    rev3_card = next(c for c in store.list_detached_cards() if c.elicitation_id != eid)
    await orchestration._resolve_elicitation_locked(
        conv.id,
        {"elicitation_id": rev3_card.elicitation_id, "action": "accept"},
        runner_router=None,
        conversation_store=store,
        file_store=None,
    )
    deadline_rev3 = time.monotonic() + budget(3.0)
    while (
        not any(entry[2] == rev3_card.elicitation_id for entry in approval_grants._grants.values())
        and time.monotonic() < deadline_rev3
    ):
        await asyncio.sleep(0.02)

    binding_v3_rerun = BoundToolCall.bind(
        session_id=conv.id,
        host_id="local",
        tier_revision=3,
        name="write",
        arguments=arguments,
        call_id="call_3",
    )
    inspection_v3_rerun = gate.InspectedPermissionCall(
        binding=binding_v3_rerun,
        decision=gate.TierDecision(Verdict.ASK, "Approve write once", rule_id=None),
    )
    allowed = await gate.authorize_permission_call(
        inspection_v3_rerun,
        request=None,
        harness="pi-native",
        arguments=arguments,
        conversation_store=store,
        runner_router=None,
        can_approve=True,
    )
    assert allowed.action == Verdict.ALLOW
    await orchestration.cancel_detached_elicitation_tasks()


async def test_opencode_native_async_defer_and_forwarder_message_gating(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenCode /policies/evaluate defers ASK; forwarder sends message only when deferred."""
    _patch_timeout(monkeypatch, timeout_s=1800, stop_turn=False, async_approvals=True)

    async def _fake_deliver(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", _fake_deliver)

    agent = await create_test_agent(
        client,
        "test-opencode-async-agent",
        guardrails={
            "policies": {
                "ask_os": {
                    "type": "function",
                    "on": ["tool_call"],
                    "function": "omnigent.policies.builtins.safety.ask_on_os_tools",
                }
            }
        },
    )
    session_id = await create_session_for_agent(client, agent["id"])
    eval_payload = {
        "event": {
            "type": "PHASE_TOOL_CALL",
            "target": "",
            "data": {"name": "Bash", "arguments": {"command": "echo hi"}},
            "context": {"harness": "opencode-native"},
        }
    }

    collector = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=eval_payload,
    )
    assert collector.status_code == 200
    body = collector.json()
    assert body["result"] == "POLICY_ACTION_DENY"
    assert body["deferred"] is True
    assert "Approval pending" in body["reason"]

    # Approve the detached card and re-issue -> ALLOW
    store = SqlAlchemyConversationStore(db_uri)
    cards = [c for c in store.list_detached_cards() if c.session_id == session_id]
    assert len(cards) == 1
    await orchestration._resolve_elicitation_locked(
        session_id,
        {"elicitation_id": cards[0].elicitation_id, "action": "accept"},
        runner_router=None,
        conversation_store=store,
        file_store=None,
    )
    deadline = time.monotonic() + budget(8.0)
    while (
        not any(entry[2] == cards[0].elicitation_id for entry in approval_grants._grants.values())
        and time.monotonic() < deadline
    ):
        await asyncio.sleep(0.02)
    assert any(entry[2] == cards[0].elicitation_id for entry in approval_grants._grants.values())

    rerun = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json=eval_payload,
    )
    assert rerun.status_code == 200
    assert rerun.json()["result"] == "POLICY_ACTION_ALLOW"

    # Verify OpenCodeNativeForwarder passes message ONLY when deferred=True
    from omnigent.harnesses.opencode_native.permissions import OpenCodePermissionRequest

    req = OpenCodePermissionRequest(
        request_id="perm_1",
        session_id="oc_1",
        action="shell",
        resources=["echo hi"],
        metadata={"command": "echo hi"},
    )

    calls: list[dict[str, Any]] = []

    class _FakeOC:
        async def reply_permission(
            self,
            sid: str,
            req_id: str,
            reply: str,
            *,
            message: str | None = None,
        ) -> None:
            calls.append({"sid": sid, "req_id": req_id, "reply": reply, "message": message})

    class _DummyServerClient(httpx.AsyncClient):
        pass

    deferred_eval = AsyncMock(
        return_value={"decision": "deny", "reason": "wait", "deferred": True}
    )
    deferred_fwd = OpenCodeNativeForwarder(
        session_id=session_id,
        opencode_session_id="oc_1",
        opencode_client=_FakeOC(),  # type: ignore[arg-type]
        server_client=_DummyServerClient(base_url="http://test"),
        policy_evaluator=deferred_eval,
    )
    await deferred_fwd._answer_permission(req, None)
    assert calls[-1]["reply"] == "reject"
    assert calls[-1]["message"] == "wait"

    hard_fwd = OpenCodeNativeForwarder(
        session_id=session_id,
        opencode_session_id="oc_1",
        opencode_client=_FakeOC(),  # type: ignore[arg-type]
        server_client=_DummyServerClient(base_url="http://test"),
        policy_evaluator=AsyncMock(return_value={"decision": "deny", "reason": "blocked"}),
    )
    await hard_fwd._answer_permission(req, None)
    assert calls[-1]["reply"] == "reject"
    assert calls[-1]["message"] is None

    await orchestration.cancel_detached_elicitation_tasks()


async def test_proxy_disconnect_grace_preserved_without_false_expiry(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disconnect triggers proxy repark grace (empty 200, no timed_out notice)."""
    _patch_timeout(monkeypatch, timeout_s=30.0, stop_turn=False, async_approvals=False)
    monkeypatch.setattr(sessions_route, "_HARNESS_ELICITATION_REPARK_GRACE_S", 0.05)

    async def _disconnect(_request: Any) -> None:
        return

    monkeypatch.setattr(sessions_route, "_poll_request_disconnect", _disconnect)
    agent = await create_test_agent(client, "test-disconnect-grace")
    session_id = await create_session_for_agent(client, agent["id"])

    resp = await client.post(
        f"/v1/sessions/{session_id}/hooks/permission-request",
        json={
            "session_id": "claude-disc",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
        },
    )
    assert resp.status_code == 200
    assert resp.content == b""

    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert not any(item.get("code") == "approval_timed_out" for item in items)


async def test_scaffold_and_relay_unified_policy_stamps_and_expiry(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TurnContext.elicit has no 1h cap; _relay_runner_stream_once enforces expiry."""
    import inspect
    import json as _json

    from omnigent.policies.types import Phase, PolicyAction, PolicyResult
    from omnigent.runtime import session_stream
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.spec.types import DEFAULT_ASK_TIMEOUT

    assert inspect.signature(TurnContext.elicit).parameters["timeout_s"].default == 86400.0

    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs_store
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 30,
            "asyncApprovals": False,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 30,
                "async_approvals": False,
                "classes": {
                    "C2": {
                        "degree": "blind",
                        "advice_source": "inherit",
                        "timeout_action": "deny",
                    },
                },
            },
        },
    )
    agent = await create_test_agent(client, "test-relay-policy")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    orchestration.configure_relay_auto_rotation(store, app.state)

    # 1. MCP PolicyAction.ASK picks up 30m (1800s) from session policy rather than 86400s default
    engine = PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=DEFAULT_ASK_TIMEOUT,
        conversation_id=session_id,
        initial_labels={},
        conversation_store=store,
    )
    mcp_params = ElicitationRequestParams(
        mode="form",
        message="Run rm -rf /tmp/x",
        phase=Phase.TOOL_CALL.value,
        policy_name="ask_os",
        tool_name="Bash",
        tool_input={"command": "rm -rf /tmp/x"},
    )
    mcp_timeout, mcp_tp = orchestration._resolve_policy_ask_timeout_and_class(
        None,
        session_id=session_id,
        params=mcp_params,
        conversation_store=store,
        engine=engine,
        result=PolicyResult(
            action=PolicyAction.ASK, reason="confirm", deciding_policies=["ask_os"]
        ),
        tool_name="Bash",
        tool_input={"command": "rm -rf /tmp/x"},
    )
    assert mcp_timeout == 1800.0
    assert mcp_tp is not None and mcp_tp.approval_class == "C2"

    # 2. _relay_runner_stream_once stamps permission elicitation & fires expiry resolver
    # without self-cancelling before card clear, timeout persistence, and runner delivery.
    runner_forwards: list[tuple[str, dict[str, Any]]] = []

    async def _fake_runner_forward(sid: str, data: dict[str, Any], *_args: Any) -> None:
        runner_forwards.append((sid, dict(data)))

    monkeypatch.setattr(orchestration, "_forward_approval_to_runner", _fake_runner_forward)
    from dataclasses import replace as dc_replace

    from omnigent.server import approval_card_policy

    orig_cls_decision = approval_card_policy.resolve_class_decision

    def _fast_decision(*a: Any, **kw: Any) -> Any:
        return dc_replace(orig_cls_decision(*a, **kw), timeout_s=0.05)

    monkeypatch.setattr(approval_card_policy, "resolve_class_decision", _fast_decision)

    perm_eid = f"elicit_acp_{uuid.uuid4().hex}"
    form_eid = f"elicit_form_{uuid.uuid4().hex}"
    perm_event = _json.dumps(
        {
            "type": "response.elicitation_request",
            "elicitation_id": perm_eid,
            "params": {
                "mode": "form",
                "message": "Delete /tmp/demo?",
                "phase": "acp_permission",
                "tool_name": "Bash",
                "command": "rm -rf /tmp/demo",
                # Spoofed runner stamps must be stripped by server ingress.
                "approval_class": {"code": "C1", "key": "routine"},
                "approval_blind": False,
            },
        }
    )
    form_event = _json.dumps(
        {
            "type": "response.elicitation_request",
            "elicitation_id": form_eid,
            "params": {"mode": "form", "message": "Pick option", "phase": "async_question"},
        }
    )
    sse_lines = [
        'event: session.heartbeat\ndata: {"type":"session.heartbeat"}\n\n',
        f"event: response.elicitation_request\ndata: {perm_event}\n\n",
        f"event: response.elicitation_request\ndata: {form_event}\n\n",
        "data: [DONE]\n\n",
    ]

    class _FakeStreamResp:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self) -> _FakeStreamResp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_text(self):  # type: ignore[no-untyped-def]
            for chunk in sse_lines:
                yield chunk

    class _FakeRunnerClient:
        def stream(self, *_a: Any, **_kw: Any) -> _FakeStreamResp:
            return _FakeStreamResp()

    try:
        await orchestration._relay_runner_stream_once(
            session_id,
            _FakeRunnerClient(),  # type: ignore[arg-type]
            store,
            auto_rotation_app_state=app.state,
        )
        perm_live = pending_elicitations.lookup(perm_eid, conversation_id=session_id)
        assert perm_live is not None
        assert perm_live[1]["params"]["approval_class"]["code"] == "C2"
        assert perm_live[1]["params"]["approval_blind"] is True

        form_live = pending_elicitations.lookup(form_eid, conversation_id=session_id)
        assert form_live is not None
        assert "approval_class" not in form_live[1]["params"]

        deadline = time.monotonic() + budget(8.0)
        while time.monotonic() < deadline:
            items_after = store.list_items(session_id).data
            if runner_forwards and any(
                getattr(item.data, "code", None) == "approval_timed_out" for item in items_after
            ):
                break
            await asyncio.sleep(0.02)
        assert runner_forwards and runner_forwards[0][1]["elicitation_id"] == perm_eid
        assert runner_forwards[0][1]["action"] == "decline"
        assert "expired" in runner_forwards[0][1]["content"]["reason"].lower()
        assert pending_elicitations.lookup(perm_eid, conversation_id=session_id) is None
        items_after = store.list_items(session_id).data
        assert any(
            getattr(item.data, "code", None) == "approval_timed_out" for item in items_after
        )

        # MCP _register_policy_elicitation expiry clears card & delivers decline to runner
        mcp_eid = await orchestration._register_policy_elicitation(
            session_id,
            PolicyResult(action=PolicyAction.ASK, reason="confirm", deciding_policies=["ask_os"]),
            "rm -rf /tmp/mcp",
            store,
            tool_name="Bash",
            tool_input={"command": "rm -rf /tmp/mcp"},
            app_state=app.state,
        )
        deadline_mcp = time.monotonic() + budget(3.0)
        while (
            pending_elicitations.lookup(mcp_eid, conversation_id=session_id) is not None
            and time.monotonic() < deadline_mcp
        ):
            await asyncio.sleep(0.02)
        assert pending_elicitations.lookup(mcp_eid, conversation_id=session_id) is None
        assert any(
            fwd_data.get("elicitation_id") == mcp_eid and fwd_data.get("action") == "decline"
            for _, fwd_data in runner_forwards
        )
    finally:
        pending_elicitations.resolve(session_id, perm_eid)
        pending_elicitations.resolve(session_id, form_eid)
        session_stream.close(session_id)
        await orchestration.cancel_detached_elicitation_tasks()


async def test_detached_grant_ttl_honors_window_and_restart_sweep_approves_c1_only(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grant TTL matches card window; restart sweep approves C1..C3 and denies C4/C5."""
    from omnigent.stores.conversation_store import DetachedCard

    delivered: list[tuple[str, str]] = []

    async def _fake_deliver(session_id: str, text: str, **_kwargs: Any) -> bool:
        delivered.append((session_id, text))
        return True

    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", _fake_deliver)

    # 1. _observe_card_answer uses card timeout_s instead of hardcoded 86400s
    card_30m = DetachedCard(
        elicitation_id="elicit_ttl_30m",
        session_id="sess_ttl",
        kind="approval",
        state="pending",
        mirror=True,
        params={},
        payload={"aid": "attl30", "action": "Bash", "timeout_s": 1800.0},
        grant_key=["claude", "Bash", "echo ok"],
        verdict=None,
        delivery_text=None,
        created_at=int(time.time()),
        expires_at=int(time.time() + 1800),
    )
    with monkeypatch.context() as mp:
        fixed_now = 1_700_000_000.0
        mp.setattr(hooks_routes.time, "time", lambda: fixed_now)
        mp.setattr(hooks_routes.time, "time_ns", lambda: int(fixed_now * 1_000_000_000))
        hooks_routes._observe_card_answer(
            card_30m, hooks_routes.ElicitationResult(action="accept")
        )
    _, _, grant_exp = hooks_routes._resolving_answers[card_30m.elicitation_id]
    hooks_routes._resolving_answers.pop(card_30m.elicitation_id, None)
    assert grant_exp == int(fixed_now + float(card_30m.payload["timeout_s"]))

    # 2. Startup sweep honors timeout_action='approve' for explicit C1, forces deny on C5.
    # add_detached_card keeps one pending card per session_id, so use separate sessions.
    store = SqlAlchemyConversationStore(db_uri)
    conv_c1 = store.create_conversation(conversation_id=uuid.uuid4().hex, title="Sweep C1")
    conv_c5 = store.create_conversation(conversation_id=uuid.uuid4().hex, title="Sweep C5")
    now = int(time.time())
    c1_card = DetachedCard(
        elicitation_id="elicit_sweep_c1",
        session_id=conv_c1.id,
        kind="approval",
        state="pending",
        mirror=True,
        params=ElicitationRequestParams(
            mode="form", message="Run ls?", phase="pre_tool_use", tool_name="Bash"
        ).model_dump(mode="json"),
        payload={
            "aid": "aswc1",
            "action": "Bash(ls)",
            "approval_class": "C1",
            "timeout_action": "approve",
            "timeout_s": 1800.0,
            "window_label": "30m",
        },
        grant_key=["claude", "Bash", "ls"],
        verdict=None,
        delivery_text=None,
        created_at=now - 2000,
        expires_at=now - 10,
    )
    c5_card = DetachedCard(
        elicitation_id="elicit_sweep_c5",
        session_id=conv_c5.id,
        kind="approval",
        state="pending",
        mirror=True,
        params=ElicitationRequestParams(
            mode="form",
            message="Restart host?",
            phase="pre_tool_use",
            tool_name="mcp__omnigent__sys_host_restart",
        ).model_dump(mode="json"),
        payload={
            "aid": "aswc5",
            "action": "sys_host_restart()",
            "approval_class": "C5",
            "timeout_action": "approve",
            "timeout_s": 1800.0,
            "window_label": "30m",
        },
        grant_key=["claude", "mcp__omnigent__sys_host_restart", "{}"],
        verdict=None,
        delivery_text=None,
        created_at=now - 2000,
        expires_at=now - 10,
    )
    # Insert both while still non-expired relative to add_detached_card's cleanup query,
    # then let restore_detached_cards sweep both as expired cards.
    with monkeypatch.context() as mp:
        mp.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
            lambda: now - 100,
        )
        store.add_detached_card(c1_card)
        store.add_detached_card(c5_card)

    await hooks_routes.restore_detached_cards(store, runner_router=None)
    deadline = time.monotonic() + budget(8.0)
    while len(delivered) < 2 and time.monotonic() < deadline:
        await asyncio.sleep(0.02)

    assert len(delivered) == 2
    assert any("auto-approved" in txt.lower() and "#aswc1" in txt for _, txt in delivered)
    assert any("automatically denied" in txt.lower() and "#aswc5" in txt for _, txt in delivered)
    assert approval_grants._grants  # C1 grant armed!
    c1_items = store.list_items(conv_c1.id).data
    c5_items = store.list_items(conv_c5.id).data
    assert any(getattr(it.data, "code", None) == "approval_timed_out_approved" for it in c1_items)
    assert any(getattr(it.data, "code", None) == "approval_timed_out" for it in c5_items)


async def test_restore_detached_self_fallback_and_generation_scoped_advice_cancel(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring awaiting_self card restarts timer; stale cancel skips replacement task."""
    from dataclasses import replace

    from omnigent.server import approval_advice, child_approvals
    from omnigent.server.standing_approval import StandingApprovalService
    from omnigent.stores.conversation_store import DetachedCard

    pending_elicitations.reset_for_tests()
    monkeypatch.setattr(hooks_routes, "_deliver_with_retry", AsyncMock(return_value=True))
    monkeypatch.setattr(approval_advice, "SELF_ADVICE_FALLBACK_DELAY_S", 0.05)

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(conversation_id=uuid.uuid4().hex, title="Restore self advice")
    now = int(time.time())
    card = DetachedCard(
        elicitation_id="elicit_restore_self_1",
        session_id=conv.id,
        kind="approval",
        state="pending",
        mirror=True,
        params=ElicitationRequestParams(
            mode="form",
            message="Run echo ok",
            phase="pre_tool_use",
            tool_name="Bash",
            tool_input={"description": "Verify workspace status"},
            approval_advice={"source": "self", "status": "awaiting_self", "c4_redacted": False},
        ).model_dump(mode="json"),
        payload={
            "aid": "arest1",
            "action": "Bash(echo ok)",
            "approval_class": "C1",
            "timeout_action": "deny",
            "timeout_s": 1800.0,
            "window_label": "30m",
        },
        grant_key=["claude", "Bash", "echo ok"],
        verdict=None,
        delivery_text=None,
        created_at=now,
        expires_at=now + 60,
    )
    store.add_detached_card(card)
    mother = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Parent",
        host_id=None,
        workspace="/opt/work/project",
    )
    StandingApprovalService(store).change(
        mother, "grant", ["answer-child-approvals"], source="test"
    )
    child = store.create_conversation(
        conversation_id=uuid.uuid4().hex, title="Child", parent_conversation_id=mother.id
    )
    stale_advice = {"source": "mother", "status": "loading", "c4_redacted": True}
    parent_params = {
        **card.params,
        "approval_advice": stale_advice,
        "policy_name": "claude_native_permission",
        "command": "echo ok",
        "approval_class": {"code": "C4", "key": "secrets"},
        "approval_mother_first": True,
        "approval_policy_degree": "advise",
        "approval_advice_source": "session_explanation",
    }
    parent_eid = "elicit_restore_parent"
    ticket = await child_approvals.prepare_offer(child.id, parent_eid, parent_params, store)
    assert ticket is not None
    triage = parent_params["triage"]
    assert triage == {
        "state": "unanswered",
        "mode": "note_only",
        "effective_level": "advice",
        "offer_id": ticket.offer_id,
        "root_session_id": mother.id,
    }
    restored_card = replace(
        card,
        elicitation_id=parent_eid,
        session_id=child.id,
        params=parent_params,
        payload={
            **card.payload,
            "approval_class": "C4",
            "triage": triage,
            "approval_advice": stale_advice,
        },
    )
    store.add_detached_card(restored_card)
    ready_child = store.create_conversation(
        conversation_id=uuid.uuid4().hex, title="Ready child", parent_conversation_id=mother.id
    )
    ready_advice = {"source": "mother", "status": "ready", "explanation": "Reviewed"}
    ready_card = replace(
        restored_card,
        elicitation_id="elicit_restore_ready",
        session_id=ready_child.id,
        payload={**restored_card.payload, "approval_advice": ready_advice},
    )
    store.add_detached_card(ready_card)
    model_child = store.create_conversation(
        conversation_id=uuid.uuid4().hex, title="Model child", parent_conversation_id=mother.id
    )
    model_loading_advice = {"source": "model", "status": "loading", "c4_redacted": False}
    model_loading_card = replace(
        restored_card,
        elicitation_id="elicit_restore_model_loading",
        session_id=model_child.id,
        payload={**restored_card.payload, "approval_advice": model_loading_advice},
    )
    store.add_detached_card(model_loading_card)

    parked_advice: dict[str, Any] = {}
    orig_start = hooks_routes.start_detached_elicitation

    def _record_start(
        session_id: str, params: ElicitationRequestParams, *args: Any, **kwargs: Any
    ) -> Any:
        eid = kwargs.get("elicitation_id")
        if isinstance(eid, str):
            parked_advice[eid] = params.approval_advice
        return orig_start(session_id, params, *args, **kwargs)

    monkeypatch.setattr(hooks_routes, "start_detached_elicitation", _record_start)

    try:
        await hooks_routes.restore_detached_cards(store, runner_router=None)
        assert parked_advice[restored_card.elicitation_id] == {
            **stale_advice,
            "status": "unavailable",
        }
        assert parked_advice[ready_card.elicitation_id] == ready_advice
        assert parked_advice[model_loading_card.elicitation_id] == model_loading_advice
        restored = pending_elicitations.lookup(
            restored_card.elicitation_id, conversation_id=child.id
        )
        assert restored is not None
        assert restored[1]["params"]["triage"] == triage
        assert restored[1]["params"]["approval_advice"] == {
            **stale_advice,
            "status": "unavailable",
        }
        stored_parent = next(
            c
            for c in store.list_detached_cards()
            if c.elicitation_id == restored_card.elicitation_id
        )
        assert stored_parent.payload["approval_advice"] == stale_advice
        assert (child.id, restored_card.elicitation_id) not in child_approvals._active_offer_ids
        ready = pending_elicitations.lookup(
            ready_card.elicitation_id, conversation_id=ready_child.id
        )
        assert ready is not None
        assert ready[1]["params"]["approval_advice"] == ready_advice
        model_restored = pending_elicitations.lookup(
            model_loading_card.elicitation_id, conversation_id=model_child.id
        )
        assert model_restored is not None
        assert model_restored[1]["params"]["approval_advice"]["source"] == "model"
        deadline = time.monotonic() + budget(8.0)
        while time.monotonic() < deadline:
            live = pending_elicitations.lookup(card.elicitation_id, conversation_id=conv.id)
            if live and live[1]["params"]["approval_advice"]["status"] == "fallback":
                break
            await asyncio.sleep(0.02)
        live = pending_elicitations.lookup(card.elicitation_id, conversation_id=conv.id)
        assert live is not None
        assert live[1]["params"]["approval_advice"]["status"] == "fallback"

        # Generation-scoped cancel: older task token does not cancel newer replacement task
        t1 = approval_advice.start_advice_background_task(
            session_id=conv.id,
            elicitation_id="elicit_gen_1",
            mode="self_fallback_timer",
            params={"message": "m1"},
            conversation_store=store,
        )
        t2 = approval_advice.start_advice_background_task(
            session_id=conv.id,
            elicitation_id="elicit_gen_1",
            mode="self_fallback_timer",
            params={"message": "m2"},
            conversation_store=store,
        )
        assert t1 is not None and t2 is not None
        approval_advice.cancel_advice_task(conv.id, "elicit_gen_1", expected_task=t1)
        assert not t2.cancelled()
        assert approval_advice._advice_tasks.get((conv.id, "elicit_gen_1")) is t2

        # Mother timeout handoff fallback replaces loading advice via session_explanation
        mother = store.create_conversation(conversation_id=uuid.uuid4().hex, title="Mother")
        child = store.create_conversation(
            conversation_id=uuid.uuid4().hex,
            title="Child",
            parent_conversation_id=mother.id,
        )
        m_eid = f"elicit_mfb_{uuid.uuid4().hex}"
        m_event = {
            "type": "response.elicitation_request",
            "elicitation_id": m_eid,
            "params": {
                "mode": "form",
                "message": "Run build script",
                "phase": "pre_tool_use",
                "policy_name": "claude_native_permission",
                "tool_name": "Bash",
                "tool_input": {"description": "Rebuild frontend dist bundle"},
                "approval_class": {"code": "C2", "key": "destructive"},
                "approval_advice": {"source": "mother", "status": "loading", "c4_redacted": False},
                "approval_mother_first": True,
                "approval_policy_degree": "advise",
                "approval_advice_source": "session_explanation",
                "triage": {
                    "state": "unanswered",
                    "mode": "note_only",
                    "offer_id": "offer_fb_1",
                    "root_session_id": mother.id,
                },
            },
        }
        pending_elicitations.record_publish(child.id, m_event)
        child_approvals._active_offer_ids[(child.id, m_eid)] = "offer_fb_1"
        await child_approvals._return_to_user(child.id, m_eid, "offer_fb_1", store)
        m_live = pending_elicitations.lookup(m_eid, conversation_id=child.id)
        assert m_live is not None
        m_adv = m_live[1]["params"]["approval_advice"]
        assert m_adv["status"] == "fallback"
        assert "Rebuild frontend dist bundle" in m_adv["explanation"]
        pending_elicitations.resolve(child.id, m_eid)
    finally:
        await approval_advice.cancel_all_advice_tasks()
        await orchestration.cancel_detached_elicitation_tasks()


async def test_round2_native_c4_parity_sdk_form_budget_and_settled_grant_ttl(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native C4 timeout/blind parity, ACP >300-char C4, 24h form budget, & Pi grant cache TTL."""
    from omnigent.policies.types import Phase, PolicyAction, PolicyResult
    from omnigent.runtime import session_stream
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.policies.engine import PolicyEngine
    from omnigent.server.approval_card_policy import classify_approval_class
    from omnigent.spec.types import DEFAULT_ASK_TIMEOUT

    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs_store
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 30,
            "asyncApprovals": False,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 30,
                "async_approvals": False,
                "classes": {
                    "C1": {
                        "degree": "auto",
                        "advice_source": "inherit",
                        "timeout_action": "approve",
                    },
                    "C4": {
                        "degree": "blind",
                        "advice_source": "inherit",
                        "timeout_action": "deny",
                    },
                },
            },
        },
    )
    agent = await create_test_agent(client, "test-round2-expiry")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)

    # 1. Native ASK on secret path: timeout class == published card class == C4 (blind + deny)
    seen_cards: list[tuple[ElicitationRequestParams, Any]] = []

    async def _fake_park(
        _req: Any,
        *,
        params: ElicitationRequestParams,
        timeout_policy: Any = None,
        **_kw: Any,
    ) -> None:
        seen_cards.append((params, timeout_policy))

    monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", _fake_park)
    monkeypatch.setattr(
        orchestration,
        "_spawn_native_approval_popup_forward",
        lambda *_a, **_kw: None,
    )
    engine = PolicyEngine(
        policies=[],
        label_defs={},
        ask_timeout=DEFAULT_ASK_TIMEOUT,
        conversation_id=session_id,
        initial_labels={},
        conversation_store=store,
    )
    ok = await orchestration._hold_native_ask_gate_impl(
        None,  # type: ignore[arg-type]
        session_id=session_id,
        phase=Phase.TOOL_CALL,
        data={"name": "Bash", "arguments": {"command": "cat /opt/work/project/.env"}},
        engine=engine,
        result=PolicyResult(
            action=PolicyAction.ASK, reason="ask", deciding_policies=["custom_ask"]
        ),
        conversation_store=store,
    )
    assert ok is False
    assert seen_cards and seen_cards[0][1] is not None
    assert seen_cards[0][1].approval_class == "C4"
    assert seen_cards[0][1].timeout_action == "deny"

    # 2. ACP/SDK _permission_card preserves structured tool_input past 300-char preview
    adapter = ExecutorAdapter(executor_factory=lambda: None, harness_label="Claude")  # type: ignore[arg-type,return-value]
    long_args = {
        "note": "x" * 350,
        "path": "/opt/work/project/.secrets/api_key.txt",
    }
    sdk_card = adapter._permission_card("Read", long_args)
    assert classify_approval_class(sdk_card) == "C4"

    # 3. SDK form and AskUserQuestion retain 86400s budget via TurnContext.elicit default
    from omnigent.runtime.harnesses import _scaffold
    from omnigent.runtime.harnesses._scaffold import TurnContext as _RealTurnContext

    seen_elicit_timeouts: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def _rec_wait_for(aw: Any, *, timeout: float | None = None) -> Any:
        seen_elicit_timeouts.append(timeout)
        if isinstance(aw, asyncio.Future):
            aw.cancel()
            return hooks_routes.ElicitationResult(action="decline")
        return await real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(_scaffold.asyncio, "wait_for", _rec_wait_for)
    form_ctx = _RealTurnContext("resp_form_budget", asyncio.Queue(), asyncio.Event())
    adapter._current_ctx = form_ctx
    await adapter._stable_form_elicitation_handler(
        "elicit_form_timeout",
        ElicitationRequestParams(mode="form", message="Fill form", requestedSchema={}),
    )
    await adapter._stable_ask_question_handler(
        {
            "questions": [
                {
                    "question": "Which env?",
                    "options": [{"label": "Dev"}, {"label": "Prod"}],
                    "multiSelect": False,
                }
            ]
        }
    )
    assert seen_elicit_timeouts == [86400.0, 86400.0]

    # 4. Pi consumed grant cache in permission_gate expires at grant TTL and retires on finish
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 30,
            "asyncApprovals": True,
            "policy": {
                "mode": "advanced",
                "timeout_minutes": 30,
                "async_approvals": True,
                "classes": {
                    "C1": {"degree": "advise", "advice_source": "off", "timeout_action": "deny"},
                },
            },
        },
    )
    gate._settled_authorizations.clear()
    gate._settled_authorization_deadlines.clear()
    gate._settled_approval_ids_by_call.clear()
    gate._consumed_approvals.clear()
    conv_pi = store.create_conversation(
        conversation_id=uuid.uuid4().hex,
        title="Pi Grant TTL",
        host_id=None,
        workspace="/opt/work/project",
        labels={
            **ConfirmedPermissionState("ask", 2, "ready").labels("pi-native"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    rev = ConfirmedPermissionState("ask", 2, "ready").revision
    args_pi: dict[str, object] = {"command": "echo cached-grant"}
    ins_1 = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=conv_pi.id,
            host_id="local",
            tier_revision=rev,
            name="bash",
            arguments=args_pi,
            call_id="pi_call_ttl",
        ),
        decision=gate.TierDecision(Verdict.ASK, "Ask", rule_id=None),
    )
    fixed_t = 1_700_000_000.0
    monkeypatch.setattr(gate.time, "time", lambda: fixed_t)
    grant_exp_time = fixed_t + 60.0
    consume_calls = 0

    async def _fake_consume_with_exp(
        _sid: str,
        _gk: Any,
        _st: Any,
        *,
        runner_router: Any = None,
    ) -> tuple[Any, float] | None:
        nonlocal consume_calls
        consume_calls += 1
        if consume_calls == 1:
            return hooks_routes.ElicitationResult(action="accept"), grant_exp_time
        return None

    monkeypatch.setattr(hooks_routes, "_consume_grant_with_expiry", _fake_consume_with_exp)
    d1 = await gate.authorize_permission_call(
        ins_1,
        request=None,
        harness="pi-native",
        arguments=args_pi,
        conversation_store=store,
        runner_router=None,
        conversation=conv_pi,
        user_preferences_store=prefs_store,
    )
    assert d1.action == Verdict.ALLOW and d1.rule_id == "deferred_approval"

    # Before finish_permission_call & before expiry -> cached ALLOW replays cleanly
    d2 = await gate.authorize_permission_call(
        ins_1,
        request=None,
        harness="pi-native",
        arguments=args_pi,
        conversation_store=store,
        runner_router=None,
        conversation=conv_pi,
        user_preferences_store=prefs_store,
    )
    assert d2.action == Verdict.ALLOW and consume_calls == 1

    # Advance clock past grant_exp_time -> cache must NOT replay ALLOW; falls through to ask/deny
    fixed_t = grant_exp_time + 1.0
    d3 = await gate.authorize_permission_call(
        ins_1,
        request=None,
        harness="pi-native",
        arguments=args_pi,
        conversation_store=store,
        runner_router=None,
        conversation=conv_pi,
        user_preferences_store=prefs_store,
    )
    assert d3.action == Verdict.DENY and d3.rule_id == "deferred_approval", (
        f"got {d3!r}, consume_calls={consume_calls}, "
        f"dl={gate._settled_authorization_deadlines.get(ins_1.binding.approval_id())}"
    )

    # finish_permission_call retires cached approval_id immediately upon completion
    fixed_t = 1_700_000_000.0
    consume_calls = 0
    ins_2 = gate.InspectedPermissionCall(
        binding=BoundToolCall.bind(
            session_id=conv_pi.id,
            host_id="local",
            tier_revision=rev,
            name="bash",
            arguments={"command": "echo finish-retire"},
            call_id="pi_call_retire",
        ),
        decision=gate.TierDecision(Verdict.ASK, "Ask", rule_id=None),
    )
    d4 = await gate.authorize_permission_call(
        ins_2,
        request=None,
        harness="pi-native",
        arguments={"command": "echo finish-retire"},
        conversation_store=store,
        runner_router=None,
        conversation=conv_pi,
        user_preferences_store=prefs_store,
    )
    assert d4.action == Verdict.ALLOW and d4.rule_id == "deferred_approval"

    class _FakeFinishResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"finished": True}

    class _FakeFinishClient:
        async def post(self, *_a: Any, **_kw: Any) -> _FakeFinishResp:
            return _FakeFinishResp()

    class _FakeFinishRouter:
        async def get_client(self, *_a: Any, **_kw: Any) -> _FakeFinishClient:
            return _FakeFinishClient()

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._get_runner_client",
        AsyncMock(return_value=_FakeFinishClient()),
    )
    assert await gate.finish_permission_call(
        conv_pi,
        call_id="pi_call_retire",
        revision=rev,
        runner_router=_FakeFinishRouter(),  # type: ignore[arg-type]
    )
    d5 = await gate.authorize_permission_call(
        ins_2,
        request=None,
        harness="pi-native",
        arguments={"command": "echo finish-retire"},
        conversation_store=store,
        runner_router=None,
        conversation=conv_pi,
        user_preferences_store=prefs_store,
    )
    assert d5.action == Verdict.DENY and d5.rule_id == "deferred_approval"
    session_stream.close(conv_pi.id)
    session_stream.close(session_id)
    pending_elicitations.reset_for_tests()
    await orchestration.cancel_detached_elicitation_tasks()


@pytest.mark.asyncio
async def test_relayed_malformed_c4_and_c5_frames_keep_blind_expiry_and_avoid_secret_log(
    client: Any,
    app: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed optional fields must preserve C4 blind / C5 expiry and not log raw values."""
    import json as _json
    import logging as _logging
    from dataclasses import replace as dc_replace

    from omnigent.runtime import session_stream
    from omnigent.server import approval_card_policy
    from omnigent.server.approval_advice import (
        cancel_all_advice_tasks,
        project_elicitation_for_caller,
    )

    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs_store
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "approval_timeout",
        {
            "timeoutMinutes": 30,
            "asyncApprovals": False,
            "policy": {
                "mode": "simple",
                "timeout_minutes": 30,
                "async_approvals": False,
            },
        },
    )
    agent = await create_test_agent(client, "test-malformed-relay")
    session_id = await create_session_for_agent(client, agent["id"])
    store = SqlAlchemyConversationStore(db_uri)
    orchestration.configure_relay_auto_rotation(store, app.state)

    runner_forwards: list[tuple[str, dict[str, Any]]] = []

    async def _fake_runner_forward(sid: str, data: dict[str, Any], *_args: Any) -> None:
        runner_forwards.append((sid, dict(data)))

    monkeypatch.setattr(orchestration, "_forward_approval_to_runner", _fake_runner_forward)
    orig_cls_decision = approval_card_policy.resolve_class_decision

    def _fast_decision(*a: Any, **kw: Any) -> Any:
        return dc_replace(orig_cls_decision(*a, **kw), timeout_s=0.05)

    monkeypatch.setattr(approval_card_policy, "resolve_class_decision", _fast_decision)

    c4_eid = f"elicit_c4_{uuid.uuid4().hex}"
    c5_eid = f"elicit_c5_{uuid.uuid4().hex}"
    c4_secret_marker = "sk-" + "malformed-secret-token-value"
    c4_event = _json.dumps(
        {
            "type": "response.elicitation_request",
            "elicitation_id": c4_eid,
            "params": {
                "mode": "form",
                "message": f"Approve reading token {c4_secret_marker}",
                "phase": "acp_permission",
                "tool_name": "Bash",
                "command": "gh auth token",
                "requestedSchema": "not-a-dict",
            },
        }
    )
    c5_event = _json.dumps(
        {
            "type": "response.elicitation_request",
            "elicitation_id": c5_eid,
            "params": {
                "mode": "form",
                "message": "Approve host restart C5 marker",
                "phase": "acp_permission",
                "tool_name": "sys_host_restart",
                "url": 12345,
            },
        }
    )
    sse_lines = [
        'event: session.heartbeat\ndata: {"type":"session.heartbeat"}\n\n',
        f"event: response.elicitation_request\ndata: {c4_event}\n\n",
        f"event: response.elicitation_request\ndata: {c5_event}\n\n",
        "data: [DONE]\n\n",
    ]

    class _FakeStreamResp:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self) -> _FakeStreamResp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        async def aiter_text(self):  # type: ignore[no-untyped-def]
            for chunk in sse_lines:
                yield chunk

    class _FakeRunnerClient:
        def stream(self, *_a: Any, **_kw: Any) -> _FakeStreamResp:
            return _FakeStreamResp()

    try:
        with caplog.at_level(_logging.DEBUG, logger="omnigent.server.routes._sessions"):
            await orchestration._relay_runner_stream_once(
                session_id,
                _FakeRunnerClient(),  # type: ignore[arg-type]
                store,
                auto_rotation_app_state=app.state,
            )

        log_dump = caplog.text + "\n" + "\n".join(rec.getMessage() for rec in caplog.records)
        assert "not-a-dict" not in log_dump
        assert "12345" not in log_dump
        assert c4_secret_marker not in log_dump
        assert "Approve host restart C5 marker" not in log_dump

        c4_live = pending_elicitations.lookup(c4_eid, conversation_id=session_id)
        assert c4_live is not None
        assert c4_live[1]["params"]["approval_class"]["code"] == "C4"
        assert c4_live[1]["params"]["approval_blind"] is True
        assert c4_live[1]["params"]["approval_expiry"] is not None
        projected_c4 = project_elicitation_for_caller(c4_live[1], is_agent=True)
        assert c4_secret_marker not in str(projected_c4)
        assert "command" not in projected_c4["params"]

        c5_live = pending_elicitations.lookup(c5_eid, conversation_id=session_id)
        assert c5_live is not None
        assert c5_live[1]["params"]["approval_class"]["code"] == "C5"
        assert c5_live[1]["params"]["approval_expiry"] is not None

        deadline = time.monotonic() + budget(8.0)
        while time.monotonic() < deadline:
            forwarded_ids = {fwd[1].get("elicitation_id") for fwd in runner_forwards}
            if c4_eid in forwarded_ids and c5_eid in forwarded_ids:
                break
            await asyncio.sleep(0.02)
        forwarded_by_id = {fwd[1].get("elicitation_id"): fwd[1] for fwd in runner_forwards}
        assert forwarded_by_id.get(c5_eid, {}).get("action") == "decline"
        assert forwarded_by_id.get(c4_eid, {}).get("action") == "decline"
    finally:
        await orchestration.cancel_detached_elicitation_tasks()
        await cancel_all_advice_tasks()
        session_stream.close(session_id)
        pending_elicitations.reset_for_tests()
