"""Server admission fencing tests for subtree cancel (S4)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.entities import Agent, Conversation
from omnigent.entities.subagent_retry import InputExecutionClaim, RetryExecutionGuard
from omnigent.entities.subagent_terminal import TerminalEnvelope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.child_approvals import OfferTicket
from omnigent.server.child_session_recovery import _restorable
from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
from omnigent.server.host_load_queue import HostLoadQueue
from omnigent.server.routes._sessions.helpers import _dispatch_skill_slash_command_to_runner
from omnigent.server.routes._sessions.orchestration import (
    _build_native_terminal_message_event,
    _dispatch_session_event_to_runner_impl,
    _forward_codex_side_chat_turn,
    _post_system_message,
)
from omnigent.server.runner_session_init import RunnerSessionInitializer
from omnigent.server.schemas import SessionEventInput
from omnigent.server.server_config import StartupAdmissionPolicy
from omnigent.server.startup_admission import StartupAdmission
from omnigent.server.subagent_retry_admission import SubagentRetryAdmission
from omnigent.server.subtree_cancel import (
    parse_wake_generation,
    strip_client_cancel_keys,
    strip_http_cancel_stamp,
    subtree_cancel_admission,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_startup_store import StartupSnapshot
from omnigent.stores.subagent_retry_store.sqlalchemy_store import SqlAlchemySubagentRetryStore


def test_f11_parse_wake_generation_and_strip_helpers() -> None:
    """F-11: strict plain non-negative int parsing; client cancel/subtree keys stripped."""
    assert parse_wake_generation(0) == 0
    assert parse_wake_generation(3) == 3
    assert parse_wake_generation(-1) is None
    assert parse_wake_generation(True) is None
    assert parse_wake_generation(False) is None
    assert parse_wake_generation("1") is None
    assert parse_wake_generation(1.0) is None
    assert parse_wake_generation(None) is None

    data: dict[str, object] = {
        "role": "user",
        "cancel_queued": True,
        "cancel_mode": "stop",
        "subtree_cancel": True,
        "_cancel_generation": 9,
        "content": [{"type": "input_text", "text": "hi"}],
    }
    strip_client_cancel_keys(data)
    assert "cancel_queued" not in data
    assert "cancel_mode" not in data
    assert "subtree_cancel" not in data
    assert data["_cancel_generation"] == 9
    strip_http_cancel_stamp(data)
    assert "_cancel_generation" not in data


def test_subtree_cancel_admission_fences_and_returns_generation() -> None:
    """Fenced conversation raises 409; unfenced returns current cancel_generation."""
    unfenced = Conversation(
        id="c1",
        root_conversation_id="c1",
        created_at=1,
        updated_at=1,
        cancel_generation=4,
    )
    assert subtree_cancel_admission(unfenced) == 4

    fenced = Conversation(
        id="c2",
        root_conversation_id="c2",
        created_at=1,
        updated_at=1,
        cancel_generation=4,
        cancel_fenced_generation=4,
    )
    with pytest.raises(OmnigentError) as exc_info:
        subtree_cancel_admission(fenced)
    assert exc_info.value.code == ErrorCode.CONFLICT


def test_r2_1_events_route_rejects_subtree_cancel_type_and_fences_user_work(
    app: FastAPI,
    db_uri: str,
) -> None:
    """R2-1/F-3/F-11: /events refuses subtree_cancel, fences active ops, handles stale wake."""
    store = SqlAlchemyConversationStore(db_uri)
    agent = SqlAlchemyAgentStore(db_uri).create(
        uuid4().hex, name="r2-1-agent", bundle_location="/opt/work/agent"
    )
    conv = store.create_conversation(title="root", agent_id=agent.id)

    with TestClient(app) as client:
        # Install fence after TestClient lifespan boot scan so coordinator doesn't
        # immediately confirm the runner-less session as no_runtime before requests run.
        store.install_subtree_cancel(conv.id)
        # Client cannot post runner-only type subtree_cancel to /events.
        bad_type = client.post(
            f"/v1/sessions/{conv.id}/events",
            json={"type": "subtree_cancel", "data": {"generation": 1}},
        )
        assert bad_type.status_code in (400, 422)

        # F-3: recovery/admit refused while fenced.
        rec = client.post(
            f"/v1/sessions/{conv.id}/recovery/admit",
            params={"recovery_id": "rec-1"},
        )
        assert rec.status_code == 200
        assert rec.json() == {"admitted": False}

        # R2-6 / F-11: stale wake_generation (< 1) answered 200 BEFORE fence check.
        stale_wake = client.post(
            f"/v1/sessions/{conv.id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "[System: old wake]"}],
                    "wake_generation": 0,
                },
            },
        )
        assert stale_wake.status_code in (200, 202)
        assert stale_wake.json() == {"queued": False, "reason": "subtree_cancelled"}

        # F-11: malformed wake_generation ("1", true, -1) ignored without 500 -> hits 409 fence.
        for bad_val in ("1", True, -1):
            resp = client.post(
                f"/v1/sessions/{conv.id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}],
                        "wake_generation": bad_val,
                    },
                },
            )
            assert resp.status_code == 409

        # Child creation under a fenced parent returns 409 via ConversationSubtreeCancelError.
        child_resp = client.post(
            "/v1/sessions",
            json={"parent_session_id": conv.id, "agent_id": agent.id, "title": "blocked"},
        )
        assert child_resp.status_code == 409


@pytest.mark.asyncio
async def test_f11_r2_1_all_forwarders_carry_server_stamp_and_strip_client_keys(
    db_uri: str,
) -> None:
    """R2-1/F-11: ordinary, side-chat, native-terminal, and skill forwards carry server stamp."""
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = uuid4().hex
    parent = store.create_conversation(title="parent", agent_id=agent_id)
    child = store.create_conversation(
        title="side",
        agent_id=agent_id,
        parent_conversation_id=parent.id,
        kind="sub_agent",
        labels={
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thr_side_1",
        },
    )
    # Bump generation to 2 and settle so both are unfenced at generation 2.
    store.install_subtree_cancel(parent.id)
    store.update_subtree_cancel_target(parent.id, 1, parent.id, state="confirmed")
    store.update_subtree_cancel_target(parent.id, 1, child.id, state="confirmed")
    store.settle_subtree_cancel_op(parent.id, 1)
    store.install_subtree_cancel(parent.id)
    store.update_subtree_cancel_target(parent.id, 2, parent.id, state="confirmed")
    store.update_subtree_cancel_target(parent.id, 2, child.id, state="confirmed")
    store.settle_subtree_cancel_op(parent.id, 2)

    parent_fresh = store.get_conversation(parent.id)
    child_fresh = store.get_conversation(child.id)
    assert parent_fresh is not None and parent_fresh.cancel_generation == 2
    assert child_fresh is not None and child_fresh.cancel_generation == 2

    captured: list[tuple[str, dict[str, object]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/skills/resolve"):
            return httpx.Response(200, json={"meta_text": "<skill>Do demo.</skill>"})
        captured.append((request.url.path, json.loads(request.content)))
        return httpx.Response(202, json={"status": "accepted"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as runner_client:
        # 1. Ordinary forward: client cancel_* / subtree_* / type stripped; server stamp = 2.
        body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "type": "subtree_cancel",
                "cancel_queued": True,
                "subtree_op": "fake",
                "content": [{"type": "input_text", "text": "hello"}],
            },
        )
        await _dispatch_session_event_to_runner_impl(
            parent_fresh.id,
            parent_fresh,
            body,
            store,
            runner_client,
            agent_name="test-agent",
            file_store=None,
            artifact_store=None,
        )
        assert captured[-1][0] == f"/v1/sessions/{parent_fresh.id}/events"
        sent = captured[-1][1]
        assert sent["type"] == "message"
        assert sent["_cancel_generation"] == 2
        assert "cancel_queued" not in sent
        assert "subtree_op" not in sent

        # 2. Stale carried stamp (< 2) is dropped cleanly without calling runner.
        before_count = len(captured)
        stale_body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "_cancel_generation": 1,
                "content": [{"type": "input_text", "text": "old"}],
            },
        )
        stale_res = await _dispatch_session_event_to_runner_impl(
            parent_fresh.id,
            parent_fresh,
            stale_body,
            store,
            runner_client,
            agent_name="test-agent",
            file_store=None,
            artifact_store=None,
        )
        assert stale_res.forwarded is False
        assert len(captured) == before_count

        # 3. Codex side-chat forward carries _cancel_generation + codex_side_session_id.
        side_body = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "side msg"}],
            },
        )
        await _forward_codex_side_chat_turn(child_fresh, side_body, runner_client)
        assert captured[-1][0] == f"/v1/sessions/{parent_fresh.id}/events"
        assert captured[-1][1]["_cancel_generation"] == 2
        assert captured[-1][1]["codex_side_session_id"] == child_fresh.id

        # 4. Native terminal message builder carries _cancel_generation.
        native_conv = Conversation(
            id="native-1",
            root_conversation_id="native-1",
            created_at=1,
            updated_at=1,
            agent_id=agent_id,
            cancel_generation=2,
            labels={"omnigent.wrapper": "claude-code-native-ui"},
        )
        native_event = _build_native_terminal_message_event(
            native_conv,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            ),
        )
        assert native_event["_cancel_generation"] == 2

        # 5. Skill slash command forwarder carries _cancel_generation.
        agent = Agent(
            id=agent_id,
            name="test-agent",
            bundle_location="/opt/work/agent",
            created_at=1,
            updated_at=1,
        )
        await _dispatch_skill_slash_command_to_runner(
            parent_fresh.id,
            parent_fresh,
            SessionEventInput(
                type="slash_command",
                data={"name": "demo", "arguments": ""},
            ),
            store,
            runner_client,
            agent=agent,
            has_mcp_servers=False,
            created_by=None,
        )
        assert captured[-1][1]["_cancel_generation"] == 2


@pytest.mark.asyncio
async def test_f7_3_approval_offer_dropped_when_prepared_before_cancel(db_uri: str) -> None:
    """F-7.3: OfferTicket captured at gen 0 is suppressed after root cancel bumps gen to 1."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    child = store.create_conversation(title="child", parent_conversation_id=root.id)
    ticket = OfferTicket(
        session_id=child.id,
        elicitation_id="elicit-1",
        root_session_id=root.id,
        offer_id="offer-1",
        text="[System: approval offered]",
        store=store,
        root_cancel_generation=0,
    )
    store.install_subtree_cancel(root.id)
    store.update_subtree_cancel_target(root.id, 1, root.id, state="confirmed")
    store.update_subtree_cancel_target(root.id, 1, child.id, state="confirmed")
    store.settle_subtree_cancel_op(root.id, 1)

    delivered = await _post_system_message(
        root.id,
        ticket.text,
        conversation_store=store,
        runner_router=None,
        wake_generation=ticket.root_cancel_generation,
    )
    assert delivered is False


def test_f7_5_retry_admission_and_execution_write_refuse_fenced_lineage(db_uri: str) -> None:
    """F-7.5: both SubagentRetryAdmission._check and _execution_write refuse fenced lineage."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    retry_store = SqlAlchemySubagentRetryStore(db_uri)
    parent = conv_store.create_conversation(title="parent")
    child = conv_store.create_conversation(title="child", parent_conversation_id=parent.id)
    assert conv_store.set_runner_id(parent.id, "r1")
    owner = retry_store.claim_owner(parent.id, "r1", expected_epoch=0)
    assert owner is not None
    input_id = uuid4().hex
    control = retry_store.record_input(
        child.id,
        input_id=input_id,
        turn_id="turn_1",
        expected_generation=0,
        payload={"text": "work"},
    )
    assert control is not None
    terminal = TerminalEnvelope.from_data(
        child.id,
        parent_id=parent.id,
        status="failed",
        data={
            "turn_id": "turn_1",
            "input_id": input_id,
            "input_generation": control.generation,
        },
        error={"code": "capacity", "message": "429"},
    )
    opened = retry_store.open_chain(
        terminal,
        owner=owner,
        limit=2,
        observed_at=100.0,
    )
    assert opened is not None and opened.chain is not None
    chain = opened.chain

    # Fence the subtree via install.
    conv_store.install_subtree_cancel(parent.id)

    admission = SubagentRetryAdmission(
        journal=retry_store,
        conversations=conv_store,
        host_store=SimpleNamespace(),  # type: ignore[arg-type]
        host_registry=SimpleNamespace(),  # type: ignore[arg-type]
    )
    check = admission._check(chain)
    assert check.ready is False
    assert check.reason == "child_retired"

    retry_input_id = uuid4().hex
    claim = InputExecutionClaim(
        input_id=retry_input_id,
        turn_id="turn_retry_1",
        admission_deadline=9999999999.0,
        retry=RetryExecutionGuard(
            chain_id=chain.chain_id,
            input_id=retry_input_id,
            owner=owner,
            expected_turn_id=chain.expected_turn_id,
            expected_input_generation=chain.expected_input_generation,
            attempt=1,
            of=2,
        ),
    )
    receipt = retry_store.admit_execution(child.id, claim, runner_id="r1")
    assert receipt.accepted is False
    assert receipt.reason == "child_retired"


@pytest.mark.asyncio
async def test_f7_6_host_load_release_startup_admission_and_recovery_fenced(db_uri: str) -> None:
    """F-7.6 + delayed managed launch + recovery: fenced sessions are skipped/cancelled."""
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    conv = store.create_conversation(
        title="queued",
        host_id=host_id,
        workspace="/opt/work/project",
        agent_id=uuid4().hex,
        labels={HOST_LOAD_LABEL: f"queued@{host_id}@100"},
    )
    store.install_subtree_cancel(conv.id)
    fenced = store.get_conversation(conv.id)
    assert fenced is not None and fenced.cancel_fenced_generation == 1

    # 1. HostLoadQueue.release treats fenced session like closed (cancels inputs, clears label).
    fake_inputs = SimpleNamespace(cancel=AsyncMock(return_value=1))
    queue = HostLoadQueue(conversations=store)
    fake_app = SimpleNamespace(state=SimpleNamespace(host_load_inputs=fake_inputs))
    released = await queue.release(fake_app, conv.id, host_id)
    assert released is False
    fake_inputs.cancel.assert_awaited_once_with(conv.id)
    after = store.get_conversation(conv.id)
    assert after is not None and HOST_LOAD_LABEL not in after.labels

    # 2. StartupAdmission._eligible returns False for fenced session.
    admission = StartupAdmission(
        startups=SimpleNamespace(),  # type: ignore[arg-type]
        conversations=store,
        hosts=SimpleNamespace(get=lambda _h: None),  # type: ignore[arg-type]
        policy=StartupAdmissionPolicy(
            host_resident_limit=4,
            deployment_resident_limit=8,
            startup_limit=2,
            mode="startup_only",
        ),
    )
    snap = StartupSnapshot(
        id="st-1",
        session_id=conv.id,
        host_id="h1",
        input_id=None,
        state="queued",
        reason=None,
        attempt_id="att-1",
        runtime_id=None,
        runtime_generation=0,
        parent_startup_id=None,
        preparation=None,
        owner_user_id="user-1",
        occupied=False,
        resident=False,
        cancel_requested=False,
        cold_claims={},
        host_generation=None,
        input_accepted=False,
        proof_source=None,
        admitted_at=None,
        first_dispatch_at=None,
        admission_mode="startup_only",
        policy_revision=1,
    )
    assert await admission._eligible(snap) is False

    # 3. _restorable returns False for fenced session.
    assert _restorable(fenced) is False

    # 4. RunnerSessionInitializer forces suppress_recovery_turn when fenced & keys on cancel_gen.
    posted_payloads: list[dict[str, object]] = []

    async def init_handler(request: httpx.Request) -> httpx.Response:
        posted_payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "idle"})

    tunnel_conn = SimpleNamespace(generation=1)
    fake_registry = SimpleNamespace(get=lambda _rid: tunnel_conn)
    initializer = RunnerSessionInitializer(
        fake_registry,  # type: ignore[arg-type]
        server_version="test",
    )
    assert store.set_runner_id(conv.id, "r-init")
    fenced_bound = store.get_conversation(conv.id)
    assert fenced_bound is not None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(init_handler), base_url="http://runner"
    ) as client:
        resp = await initializer.initialize(
            fenced_bound,
            client,
            timeout=5.0,
            suppress_recovery_turn=False,
            resume_interrupted_turn=True,
            recovery_id="rec-blocked",
            generation=1,
        )
        assert resp.status_code == 200
    assert len(posted_payloads) == 1
    env = posted_payloads[0]["session_init"]
    assert isinstance(env, dict)
    assert env["suppress_recovery_turn"] is True
    assert env["resume_interrupted_turn"] is False
    assert env["recovery_id"] is None
    assert env["snapshot"]["cancel_generation"] == 1


@pytest.mark.asyncio
async def test_sp2_startup_input_preserves_cancel_generation_and_drops_stale(
    db_uri: str,
) -> None:
    """SP-2a: saved startup input keeps admission cancel_generation and drops after cancel."""
    from starlette.datastructures import Headers

    from omnigent.server.startup_inputs import ManagedStartupInputs

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="startup-gen")
    dispatched: list[SessionEventInput] = []

    async def fake_dispatch(_ctx: Any, _sid: str, event: SessionEventInput) -> dict[str, Any]:
        dispatched.append(event)
        return {"queued": True}

    inputs = ManagedStartupInputs(
        store,
        SimpleNamespace(get=lambda _h: None),  # type: ignore[arg-type]
    )
    inputs.dispatch = fake_dispatch  # type: ignore[assignment]

    ev = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "queued startup"}],
            "_cancel_generation": 0,
        },
    )
    saved_item = await inputs.enqueue(
        conv.id, ev, user_id="user@example.com", headers=Headers({}), first=True
    )

    # Install and settle a subtree cancel (bumping cancel_generation from 0 -> 1).
    op = store.install_subtree_cancel(conv.id, now=100).op
    store.update_subtree_cancel_target(conv.id, op.root_generation, conv.id, state="confirmed")
    store.settle_subtree_cancel_op(conv.id, op.root_generation, now=101)

    # Replaying the pre-cancel saved input after settlement MUST drop it, not dispatch it.
    fake_app = SimpleNamespace(state=SimpleNamespace(startup_admission=None))
    outcome = await inputs._deliver(
        fake_app,  # type: ignore[arg-type]
        conv.id,
        saved_item,
    )
    assert outcome == "not_dispatched"
    assert dispatched == []
    assert store.list_pending_inputs(conv.id) == []


def test_s3_client_codex_side_keys_stripped_at_ingress() -> None:
    """S-3b: strip_client_cancel_keys drops client-supplied codex_side_* routing keys."""
    payload: dict[str, Any] = {
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
        "codex_side_thread_id": "thr_spoof",
        "codex_side_session_id": "victim",
        "codex_side_turn_id": "turn_spoof",
        "cancel_queued": True,
        "subtree_mode": "stop",
    }
    strip_client_cancel_keys(payload)
    assert "codex_side_thread_id" not in payload
    assert "codex_side_session_id" not in payload
    assert "codex_side_turn_id" not in payload
    assert "cancel_queued" not in payload
    assert "subtree_mode" not in payload
    assert payload["role"] == "user"
