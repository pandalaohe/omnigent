"""Server subtree-cancel coordinator, cleanup, and route tests (S3 + S5)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.entities import SessionPeerMessage
from omnigent.entities.subagent_terminal import TerminalEnvelope
from omnigent.host.frames import CAP_SUBTREE_CANCEL
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.subagent_work import (
    SUBAGENT_DELIVERED_ID_LABEL_KEY,
    SUBAGENT_DISPATCH_ID_LABEL_KEY,
)
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.child_checkin import CHECKIN_LABEL_PREFIX, FOLLOWUP_PREFIX
from omnigent.server.child_idle import CHILD_IDLE_LABEL, CHILD_RESUME_LABEL
from omnigent.server.permissions import LEVEL_MANAGE, LEVEL_OWNER
from omnigent.server.routes._sessions.common import _SUBAGENT_TERMINAL_STATUS_LABEL_KEY
from omnigent.server.routes._sessions.helpers import _publish_status
from omnigent.server.session_collab import AGENT_SESSION_HEADER
from omnigent.server.subtree_cancel import SubtreeCancelCoordinator
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.subagent_retry_store.sqlalchemy_store import SqlAlchemySubagentRetryStore


class _FakeRunnerRouter:
    """Minimal runner router returning per-runner httpx.AsyncClient instances."""

    def __init__(
        self,
        clients_by_runner: dict[str, httpx.AsyncClient],
        store: SqlAlchemyConversationStore | None = None,
    ) -> None:
        self._clients = clients_by_runner
        self._store = store
        self._tunnel_registry = None

    def _resolve(self, session_id: str, *, conversation: object | None = None) -> SimpleNamespace:
        runner_id = getattr(conversation, "runner_id", None) if conversation is not None else None
        if runner_id is None and self._store is not None:
            row = self._store.get_conversation(session_id)
            runner_id = row.runner_id if row is not None else None
        client = self._clients.get(runner_id) if isinstance(runner_id, str) else None
        if client is None:
            raise LookupError(f"No runner for session {session_id}")
        return SimpleNamespace(client=client, runner_id=runner_id)

    def client_for_session_control(
        self, session_id: str, *, conversation: object | None = None
    ) -> SimpleNamespace:
        return self._resolve(session_id, conversation=conversation)

    def client_for_session_resources(
        self, session_id: str, *, conversation: object | None = None
    ) -> SimpleNamespace:
        return self._resolve(session_id, conversation=conversation)


def _tunnel_registry_with_caps(caps_by_runner: dict[str, tuple[str, ...]]) -> SimpleNamespace:
    def _get(runner_id: str) -> SimpleNamespace | None:
        caps = caps_by_runner.get(runner_id)
        if caps is None:
            return None
        return SimpleNamespace(hello=SimpleNamespace(capabilities=caps))

    return SimpleNamespace(get=_get)


@pytest.mark.asyncio
async def test_r1_3_ordinary_interrupt_does_not_suppress_subtree_cancel(db_uri: str) -> None:
    """R1-3: subtree cancel still sends subtree_cancel with target generation and settles."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    child = store.create_conversation(
        title="child", parent_conversation_id=root.id, kind="sub_agent"
    )
    assert store.set_runner_id(root.id, "r1")
    assert store.set_runner_id(child.id, "r1")

    seen: list[tuple[str, dict[str, object]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        return httpx.Response(
            200,
            json={
                "confirmed": True,
                "confirmed_generation": body["generation"],
                "discarded": [],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r1": client}),
            tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        result = await coord.request_cancel(root.id)

    assert result["state"] == "completed"
    assert result["generation"] == 1
    assert result["targets"] == {"confirmed": 2}
    assert result["unconfirmed"] == []
    assert result["legacy"] is False
    assert {p for p, _ in seen} == {
        f"/v1/sessions/{root.id}/events",
        f"/v1/sessions/{child.id}/events",
    }
    for _, body in seen:
        assert body["type"] == "subtree_cancel"
        assert body["generation"] == 1


@pytest.mark.asyncio
async def test_r1_6_r2_8_mirror_owner_resolved_vs_not_stoppable(db_uri: str) -> None:
    """R1-6/R2-8: mirror under owner -> owner_resolved; mirror as root -> not_stoppable."""
    store = SqlAlchemyConversationStore(db_uri)
    owner = store.create_conversation(title="claude-owner")
    mirror = store.create_conversation(
        title="claude-mirror",
        parent_conversation_id=owner.id,
        kind="sub_agent",
        labels={"omnigent.wrapper": "claude-code-native-ui-subagent"},
    )
    assert store.set_runner_id(owner.id, "r1")

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == f"/v1/sessions/{owner.id}/events"
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r1": client}),
            tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        # Case 1: mirror is root (owner outside S) -> not_stoppable with parent_session_interrupt.
        res_mirror = await coord.request_cancel(mirror.id)
        assert res_mirror["state"] == "partial"
        assert res_mirror["not_stoppable"] == [mirror.id]
        assert res_mirror["not_stoppable_details"] == [
            {
                "session_id": mirror.id,
                "owner_id": owner.id,
                "stop_route": "parent_session_interrupt",
            }
        ]

        # Case 2: owner is root -> owner confirmed, mirror owner_resolved -> completed.
        res_owner = await coord.request_cancel(owner.id)
        assert res_owner["state"] == "completed"
        assert res_owner["targets"] == {"confirmed": 1, "owner_resolved": 1}


@pytest.mark.asyncio
async def test_r2_3_restart_resume_and_stale_claim_takeover(db_uri: str) -> None:
    """R2-3: crash after install leaves active op; fresh coordinator resumes and settles."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    child = store.create_conversation(title="child", parent_conversation_id=root.id)
    assert store.set_runner_id(root.id, "r1")
    assert store.set_runner_id(child.id, "r1")

    installed = store.install_subtree_cancel(root.id)
    assert installed.op.state == "active"
    # Simulate a dead replica holding a stale lease (>120s old).
    first_claim = store.claim_subtree_cancel_op(
        root.id, 1, "dead-replica", claimed_at=100, stale_before=0
    )
    assert first_claim == "claimed"

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r1": client}),
            tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        # Fresh coordinator sees active op, takes over stale claim, drives controls, settles.
        await coord._execute_operation(0, root.id, 1)

    settled = store.get_subtree_cancel_op(root.id, 1)
    assert settled is not None
    assert settled.state == "completed"
    assert all(t.state == "confirmed" for t in settled.targets)


@pytest.mark.asyncio
async def test_r2_7_five_rejections_settle_partial_with_release_then_retry_succeeds(
    db_uri: str,
) -> None:
    """R2-7: 5x 409 settles partial + sends subtree_cancel_release; retry installs gen 2."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    child = store.create_conversation(title="child", parent_conversation_id=root.id)
    assert store.set_runner_id(root.id, "r1")
    assert store.set_runner_id(child.id, "r1")

    reject_child = True
    releases: list[tuple[str, dict[str, object]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "subtree_cancel_release":
            releases.append((request.url.path, body))
            return httpx.Response(200, json={"released": True, "discarded": ["pi_rel"]})
        if request.url.path == f"/v1/sessions/{child.id}/events" and reject_child:
            return httpx.Response(409, json={"error": "ag_conversation_pending"})
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r1": client}),
            tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        # Attempt 1 through 5 (resetting next_attempt_at between runs so no sleep needed).
        res = await coord.request_cancel(root.id)
        assert res["state"] == "active"
        for _ in range(4):
            store.update_subtree_cancel_target(
                root.id, 1, child.id, state="rejected", next_attempt_at=0
            )
            await coord._execute_operation(0, root.id, 1)

        op1 = store.get_subtree_cancel_op(root.id, 1)
        assert op1 is not None
        assert op1.state == "partial"
        by_id = {t.target_id: t for t in op1.targets}
        assert by_id[root.id].state == "confirmed"
        assert by_id[child.id].state == "unconfirmed"
        assert releases == [
            (
                f"/v1/sessions/{child.id}/events",
                {"type": "subtree_cancel_release", "generation": 1},
            )
        ]

        # Now child resolves; retry installs gen 2 and completes cleanly.
        reject_child = False
        res2 = await coord.request_cancel(root.id)
        assert res2["state"] == "completed"
        assert res2["generation"] == 2
        assert res2["targets"] == {"confirmed": 2}


@pytest.mark.asyncio
async def test_f1_f2_observe_idle_and_offline_runner_reconciliation(db_uri: str) -> None:
    """F-1/F-2: wait for observed idle after control; offline dead runner reconciles & confirms."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    orphan = store.create_conversation(title="orphan", parent_conversation_id=root.id)
    assert store.set_runner_id(root.id, "r1")
    assert store.set_runner_id(orphan.id, "r_dead")
    # Make r_dead stale (> RUNNER_LIVENESS_TTL_S ago) and orphan running.
    store.touch_runner_liveness(["r_dead"], 1)
    store.set_session_live_status(orphan.id, "running")
    _publish_status(orphan.id, "running", background_task_count=0)

    # Root is running initially, transitions to idle after control.
    store.set_session_live_status(root.id, "running")
    _publish_status(root.id, "running", background_task_count=0)

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        store.set_session_live_status(root.id, "idle")
        _publish_status(root.id, "idle", background_task_count=0)
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r1": client}),
            tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=1.0,
            observe_idle_poll_seconds=0.02,
        )
        res = await coord.request_cancel(root.id)

    assert res["state"] == "completed"
    assert res["targets"] == {"confirmed": 2}
    orphan_after = store.get_conversation(orphan.id)
    assert orphan_after is not None
    assert orphan_after.live_status != "running"


@pytest.mark.asyncio
async def test_f7_4_step3_cleanups_and_step5_target_settlement(db_uri: str) -> None:
    """F-7.4: step 3 cancels queues/peers/timers/retries/markers; step 5 settles UI/labels/item."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    peer_store = SqlAlchemyPeerMessageStore(db_uri)
    sched_store = SqlAlchemyScheduledTaskStore(db_uri)
    retry_store = SqlAlchemySubagentRetryStore(db_uri)

    outsider = conv_store.create_conversation(title="outsider")
    root = conv_store.create_conversation(title="root")
    child = conv_store.create_conversation(
        title="child",
        parent_conversation_id=root.id,
        kind="sub_agent",
        labels={
            SUBAGENT_DISPATCH_ID_LABEL_KEY: "disp_1",
            "omnigent.last_task_error_code": "rate_limit",
            "omnigent.last_task_error_message": "429",
            CHILD_RESUME_LABEL: "1",
            f"{CHECKIN_LABEL_PREFIX}{FOLLOWUP_PREFIX}f1": "check me",
        },
    )
    assert conv_store.set_runner_id(root.id, "r1")
    assert conv_store.set_runner_id(child.id, "r1")

    now = int(time.time())
    m_outside = peer_store.create(
        SessionPeerMessage(
            id=uuid4().hex,
            sender_session_id=outsider.id,
            receiver_session_id=child.id,
            ref="ref-out",
            text="hi from outside",
            state="queued",
            created_at=now,
            expires_at=now + 3600,
        )
    )
    m_inside = peer_store.create(
        SessionPeerMessage(
            id=uuid4().hex,
            sender_session_id=root.id,
            receiver_session_id=child.id,
            ref="ref-in",
            text="hi from parent",
            state="held",
            created_at=now,
            expires_at=now + 3600,
        )
    )
    m_delivering = peer_store.create(
        SessionPeerMessage(
            id=uuid4().hex,
            sender_session_id=outsider.id,
            receiver_session_id=root.id,
            ref="ref-deliv",
            text="delivering",
            state="delivering",
            created_at=now,
            expires_at=now + 3600,
        )
    )

    sched_agent_id = uuid4().hex
    timer_task = sched_store.create(
        uuid4().hex,
        "wait-5m",
        "timer fired",
        "FREQ=DAILY;COUNT=1",
        None,
        sched_agent_id,
        "UTC",
        kind="timer",
        session_mode="continue",
        session_id=child.id,
        first_run_at=now + 60,
    )
    auto_task = sched_store.create(
        uuid4().hex,
        "nightly",
        "run report",
        "FREQ=DAILY;BYHOUR=9",
        None,
        sched_agent_id,
        "UTC",
        kind="automation",
        session_mode="continue",
        session_id=child.id,
    )

    owner = retry_store.claim_owner(root.id, "r1", expected_epoch=0)
    assert owner is not None
    inp_id = uuid4().hex
    ctrl = retry_store.record_input(
        child.id,
        input_id=inp_id,
        turn_id="t1",
        expected_generation=0,
        payload={"text": "work"},
    )
    assert ctrl is not None
    term = TerminalEnvelope.from_data(
        child.id,
        parent_id=root.id,
        status="failed",
        data={"turn_id": "t1", "input_id": inp_id, "input_generation": ctrl.generation},
        error={"code": "capacity", "message": "429"},
    )
    opened = retry_store.open_chain(term, owner=owner, limit=2, observed_at=100.0)
    assert opened is not None and opened.chain is not None

    pending_id = pending_inputs.record(
        child.id, [{"type": "input_text", "text": "queued ui prompt"}]
    )
    pending_elicitations.record_publish(
        child.id,
        {
            "type": "elicitation_request",
            "elicitation_id": "elicit_cancel_1",
            "message": "Confirm?",
            "requested_schema": {"type": "object"},
        },
    )

    startup_inputs = SimpleNamespace(cancel=AsyncMock(return_value=0))
    host_load_inputs = SimpleNamespace(cancel=AsyncMock(return_value=0))
    recoverer = SimpleNamespace(stop_recovery=AsyncMock(return_value=None))

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("type") == "elicitation_response":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(
            200,
            json={
                "confirmed": True,
                "confirmed_generation": body["generation"],
                "discarded": ["pi_runner_1"],
            },
        )

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://runner"
        ) as client:
            coord = SubtreeCancelCoordinator(
                conversation_store=conv_store,
                runner_router=_FakeRunnerRouter({"r1": client}),
                peer_message_store=peer_store,
                scheduled_task_store=sched_store,
                subagent_retry_admission=SimpleNamespace(journal=retry_store),
                startup_inputs=startup_inputs,
                host_load_inputs=host_load_inputs,
                host_session_recoverer=recoverer,
                tunnel_registry=_tunnel_registry_with_caps({"r1": (CAP_SUBTREE_CANCEL,)}),
                observe_idle_timeout_seconds=0.2,
                observe_idle_poll_seconds=0.02,
            )
            res = await coord.request_cancel(root.id)
    finally:
        pending_inputs.resolve(child.id, pending_id)
        pending_elicitations.resolve(child.id, "elicit_cancel_1")

    assert res["state"] == "completed"
    assert startup_inputs.cancel.await_count == 2
    assert host_load_inputs.cancel.await_count == 2

    m_out_after = peer_store.get(m_outside.id)
    m_in_after = peer_store.get(m_inside.id)
    m_del_after = peer_store.get(m_delivering.id)
    assert m_out_after is not None and m_out_after.state == "failed"
    assert m_out_after.reason == "subtree_cancelled"
    assert m_out_after.notice_owed_at is not None
    assert m_in_after is not None and m_in_after.state == "failed"
    assert m_in_after.notice_owed_at is None
    assert m_del_after is not None and m_del_after.state == "failed"
    assert m_del_after.notice_owed_at is not None

    active_ids = {t.id for t in sched_store.list_active()}
    assert timer_task.id not in active_ids
    assert auto_task.id in active_ids

    chain_after = retry_store.get_chain(opened.chain.chain_id)
    assert chain_after is not None and chain_after.retry_closed is True

    child_after = conv_store.get_conversation(child.id)
    assert child_after is not None
    assert child_after.labels.get(SUBAGENT_DELIVERED_ID_LABEL_KEY) == "disp_1"
    assert CHILD_IDLE_LABEL in child_after.labels
    assert CHILD_RESUME_LABEL not in child_after.labels
    assert child_after.labels.get(_SUBAGENT_TERMINAL_STATUS_LABEL_KEY) == "stopped"
    assert "omnigent.last_task_error_code" not in child_after.labels
    assert "omnigent.last_task_error_message" not in child_after.labels

    items = conv_store.list_items(child.id).data
    assert any(
        item.type == "message"
        and getattr(item.data, "role", None) == "assistant"
        and getattr(item.data, "is_meta", False) is True
        and "Stopped with its parent session." in str(getattr(item.data, "content", ""))
        for item in items
    )


@pytest.mark.asyncio
async def test_legacy_runner_fallback_and_rebind_recovery(db_uri: str) -> None:
    """Legacy runner falls back to stop_session/interrupt with legacy=True; rebind recovers."""
    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(title="root")
    child = store.create_conversation(
        title="child",
        parent_conversation_id=root.id,
        labels={"omnigent.wrapper": "claude-code-native-ui"},
    )
    assert store.set_runner_id(root.id, "r_legacy")
    assert store.set_runner_id(child.id, "r_rebind_1")
    store.touch_runner_liveness(["r_rebind_1"], int(time.time()))

    legacy_posts: list[dict[str, object]] = []
    rebind_posts: list[dict[str, object]] = []

    async def legacy_handler(request: httpx.Request) -> httpx.Response:
        legacy_posts.append(json.loads(request.content))
        return httpx.Response(204)

    async def rebind_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        rebind_posts.append(body)
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(legacy_handler), base_url="http://legacy"
        ) as legacy_client,
        httpx.AsyncClient(
            transport=httpx.MockTransport(rebind_handler), base_url="http://rebind2"
        ) as rebind_client,
    ):
        clients: dict[str, httpx.AsyncClient] = {"r_legacy": legacy_client}
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter(clients),
            tunnel_registry=_tunnel_registry_with_caps(
                {"r_legacy": (), "r_rebind_2": (CAP_SUBTREE_CANCEL,)}
            ),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        res1 = await coord.request_cancel(root.id)
        assert res1["state"] == "active"
        assert res1["legacy"] is True
        assert legacy_posts == [{"type": "interrupt"}]

        store.clear_runner_id(child.id)
        assert store.set_runner_id(child.id, "r_rebind_2")
        clients["r_rebind_2"] = rebind_client
        store.update_subtree_cancel_target(
            root.id, 1, child.id, state="pending", next_attempt_at=0
        )
        await coord._execute_operation(0, root.id, 1)

        op = store.get_subtree_cancel_op(root.id, 1)
        assert op is not None and op.state == "completed"
        assert len(rebind_posts) == 1
        assert rebind_posts[0]["type"] == "subtree_cancel"
        assert rebind_posts[0]["mode"] == "stop"


@pytest.mark.asyncio
async def test_codex_side_chat_routes_subtree_cancel_to_parent_runner(db_uri: str) -> None:
    """Codex side-chat child routes subtree_cancel to parent runner with side thread id."""
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="codex-parent")
    side = store.create_conversation(
        title="codex-side",
        parent_conversation_id=parent.id,
        kind="sub_agent",
        labels={
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.subagent_thread_id": "thr_side_42",
        },
    )
    assert store.set_runner_id(parent.id, "r_codex")

    seen: list[tuple[str, dict[str, object]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        return httpx.Response(
            200,
            json={"confirmed": True, "confirmed_generation": body["generation"], "discarded": []},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    ) as client:
        coord = SubtreeCancelCoordinator(
            conversation_store=store,
            runner_router=_FakeRunnerRouter({"r_codex": client}, store=store),
            tunnel_registry=_tunnel_registry_with_caps({"r_codex": (CAP_SUBTREE_CANCEL,)}),
            observe_idle_timeout_seconds=0.2,
            observe_idle_poll_seconds=0.02,
        )
        res = await coord.request_cancel(side.id)

    assert res["state"] == "completed"
    assert len(seen) == 1
    assert seen[0][0] == f"/v1/sessions/{parent.id}/events"
    assert seen[0][1]["type"] == "subtree_cancel"
    assert seen[0][1]["codex_side_thread_id"] == "thr_side_42"
    assert seen[0][1]["codex_side_session_id"] == side.id


def test_f10_route_authorization_and_runner_ancestor_enforcement(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """F-10: owner/admin allowed, non-owner 403; runner needs header + token + strict ancestor."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    from omnigent.runner.identity import token_bound_runner_id

    tok_r1 = "tok_r1_secret"
    tok_r2 = "tok_r2_secret"
    r1_id = token_bound_runner_id(tok_r1)
    r2_id = token_bound_runner_id(tok_r2)

    app: FastAPI = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=perm_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        runner_tunnel_tokens=frozenset({tok_r1, tok_r2, "static_allowlisted_tok"}),
    )

    root = conv_store.create_conversation(title="root")
    child = conv_store.create_conversation(title="child", parent_conversation_id=root.id)
    grandchild = conv_store.create_conversation(
        title="grandchild", parent_conversation_id=child.id
    )
    sibling = conv_store.create_conversation(title="sibling", parent_conversation_id=root.id)
    assert conv_store.set_runner_id(root.id, r1_id)
    assert conv_store.set_runner_id(child.id, r1_id)
    assert conv_store.set_runner_id(sibling.id, r2_id)

    perm_store.ensure_user("admin@example.com", is_admin=True)
    for conv_id in (root.id, child.id, grandchild.id, sibling.id):
        perm_store.grant("owner@example.com", conv_id, LEVEL_OWNER)
        perm_store.grant("editor@example.com", conv_id, LEVEL_MANAGE)

    owner_hdr = {"X-Forwarded-Email": "owner@example.com"}
    editor_hdr = {"X-Forwarded-Email": "editor@example.com"}

    with TestClient(app) as client:
        # Non-owner (manage/edit) -> 403.
        assert (
            client.post(f"/v1/sessions/{child.id}/subtree-cancel", headers=editor_hdr).status_code
            == 403
        )

        # Runner tunnel header without AGENT_SESSION_HEADER -> 400.
        assert (
            client.post(
                f"/v1/sessions/{child.id}/subtree-cancel",
                headers={**owner_hdr, RUNNER_TUNNEL_TOKEN_HEADER: tok_r1},
            ).status_code
            == 400
        )

        # Runner calling with wrong tunnel token -> 403.
        assert (
            client.post(
                f"/v1/sessions/{child.id}/subtree-cancel",
                headers={
                    **owner_hdr,
                    RUNNER_TUNNEL_TOKEN_HEADER: "wrong_token",
                    AGENT_SESSION_HEADER: root.id,
                },
            ).status_code
            == 403
        )

        # S-3a: allow-listed token belonging to ANOTHER runner (tok_r2) or static unbound token
        # cannot claim an ancestor bound to r1_id -> 403.
        for bad_tok in (tok_r2, "static_allowlisted_tok"):
            assert (
                client.post(
                    f"/v1/sessions/{grandchild.id}/subtree-cancel",
                    headers={
                        **owner_hdr,
                        RUNNER_TUNNEL_TOKEN_HEADER: bad_tok,
                        AGENT_SESSION_HEADER: root.id,
                    },
                ).status_code
                == 403
            )

        # Runner calling on self / ancestor / sibling -> 403.
        for caller, target in (
            (child.id, child.id),
            (child.id, root.id),
            (child.id, sibling.id),
        ):
            resp = client.post(
                f"/v1/sessions/{target}/subtree-cancel",
                headers={
                    **owner_hdr,
                    RUNNER_TUNNEL_TOKEN_HEADER: tok_r1,
                    AGENT_SESSION_HEADER: caller,
                },
            )
            assert resp.status_code == 403, f"expected 403 for {caller} -> {target}"

        # Strict ancestor (root -> grandchild) with valid bound runner token -> 200.
        ok_runner = client.post(
            f"/v1/sessions/{grandchild.id}/subtree-cancel",
            headers={
                **owner_hdr,
                RUNNER_TUNNEL_TOKEN_HEADER: tok_r1,
                AGENT_SESSION_HEADER: root.id,
            },
        )
        assert ok_runner.status_code == 200
        assert ok_runner.json()["state"] == "completed"

        # Human owner directly -> 200.
        ok_owner = client.post(f"/v1/sessions/{root.id}/subtree-cancel", headers=owner_hdr)
        assert ok_owner.status_code == 200
        assert ok_owner.json()["state"] == "completed"

        # Admin user -> 200.
        ok_admin = client.post(
            f"/v1/sessions/{child.id}/subtree-cancel",
            headers={"X-Forwarded-Email": "admin@example.com"},
        )
        assert ok_admin.status_code == 200
        assert ok_admin.json()["state"] == "completed"


@pytest.mark.asyncio
async def test_s2_settlement_before_confirmed_and_sp3_dispatching_wake_closed(
    db_uri: str,
) -> None:
    """S-2/SP-3: append failure keeps pending; retry is idempotent; dispatching wake closed."""
    from omnigent.entities.subagent_retry import RetryOutcome
    from omnigent.entities.subagent_terminal import TerminalEnvelope
    from omnigent.stores.subagent_retry_store.sqlalchemy_store import SqlAlchemySubagentRetryStore

    conv_store = SqlAlchemyConversationStore(db_uri)
    retry_store = SqlAlchemySubagentRetryStore(db_uri)
    root = conv_store.create_conversation(title="root-s2")
    child = conv_store.create_conversation(
        title="child-s2", parent_conversation_id=root.id, kind="sub_agent"
    )
    assert conv_store.set_runner_id(root.id, "r-owner")
    owner = retry_store.claim_owner(root.id, "r-owner", expected_epoch=0)
    assert owner is not None
    inp_id = uuid4().hex
    ctrl = retry_store.record_input(
        child.id,
        input_id=inp_id,
        turn_id="turn_s2_1",
        expected_generation=0,
        payload={"text": "work"},
    )
    assert ctrl is not None
    term = TerminalEnvelope.from_data(
        child.id,
        parent_id=root.id,
        status="failed",
        data={"turn_id": "turn_s2_1", "input_id": inp_id, "input_generation": ctrl.generation},
        error={"code": "transient", "message": "503"},
    )
    opened = retry_store.open_chain(term, owner=owner, limit=2, observed_at=100.0)
    assert opened is not None and opened.chain is not None
    final = retry_store.finalize(
        opened.chain.chain_id,
        owner=owner,
        expected_version=opened.chain.version,
        outcome=RetryOutcome(
            status="failed",
            reason="exhausted",
            output="",
            error={"code": "transient"},
        ),
        wake_payload={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "final wake"}]},
        },
    )
    assert final is not None
    assert (
        retry_store.record_inbox(opened.chain.chain_id, owner=owner, result_id=final.result_id)
        is not None
    )
    claimed = retry_store.claim_input(final.notice_id, owner=owner)
    assert claimed is not None and claimed.claimed and claimed.receipt.state == "dispatching"

    # Simulate transient failure on first append -> target must stay pending, fence stays active.
    orig_append = conv_store.append
    fail_once = {"failed": False}

    def flaky_append(*args: Any, **kwargs: Any) -> Any:
        if not fail_once["failed"]:
            fail_once["failed"] = True
            raise RuntimeError("transient db error")
        return orig_append(*args, **kwargs)

    conv_store.append = flaky_append  # type: ignore[method-assign]
    coord = SubtreeCancelCoordinator(
        conversation_store=conv_store,
        runner_router=_FakeRunnerRouter({}),
        subagent_retry_admission=SimpleNamespace(journal=retry_store),
        wait_timeout_seconds=1.0,
    )
    first = await coord.request_cancel(root.id)
    assert first["state"] == "active"

    # Claimed dispatching durable wake MUST have been closed by step-3 cleanup (SP-3).
    wake_after = retry_store.get_input(final.notice_id)
    assert wake_after is not None and wake_after.state == "closed"

    # Retry succeeds and appends the deterministic bounded notice exactly once.
    second = await coord.request_cancel(root.id)
    assert second["state"] == "completed"
    items = conv_store.list_items(child.id).data
    notice_items = [it for it in items if (it.response_id or "").startswith("sc_")]
    assert len(notice_items) == 1
    assert len(notice_items[0].response_id or "") <= 64

    # Spec #3: cancelling ONLY a child must NOT close a wake addressed to its uncancelled parent.
    child_only = conv_store.create_conversation(
        title="child-only", parent_conversation_id=root.id, kind="sub_agent"
    )
    inp_id_2 = uuid4().hex
    ctrl_2 = retry_store.record_input(
        child_only.id,
        input_id=inp_id_2,
        turn_id="turn_s2_2",
        expected_generation=0,
        payload={"text": "work2"},
    )
    assert ctrl_2 is not None
    term_2 = TerminalEnvelope.from_data(
        child_only.id,
        parent_id=root.id,
        status="failed",
        data={"turn_id": "turn_s2_2", "input_id": inp_id_2, "input_generation": ctrl_2.generation},
        error={"code": "transient", "message": "503"},
    )
    opened_2 = retry_store.open_chain(term_2, owner=owner, limit=2, observed_at=200.0)
    assert opened_2 is not None and opened_2.chain is not None
    final_2 = retry_store.finalize(
        opened_2.chain.chain_id,
        owner=owner,
        expected_version=opened_2.chain.version,
        outcome=RetryOutcome(
            status="failed",
            reason="exhausted",
            output="",
            error={"code": "transient"},
        ),
        wake_payload={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "parent wake"}]},
        },
    )
    assert final_2 is not None
    retry_store.close_for_subtree_cancel({child_only.id}, reason={"code": "subtree_cancelled"})
    parent_wake = retry_store.get_input(final_2.notice_id)
    assert parent_wake is not None and parent_wake.state == "prepared"


@pytest.mark.asyncio
async def test_f2_orphan_reconcile_cas_loss_keeps_target_pending(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SP-1c: if runner reconnects during orphan reconcile CAS, do not confirm as no_runtime."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    root = conv_store.create_conversation(title="reconn-root")
    assert conv_store.set_runner_id(root.id, "r-stale")
    conv_store.touch_runner_liveness(["r-stale"], 1)
    conv_store.set_session_live_status(root.id, "running")
    _publish_status(root.id, "running", background_task_count=0)

    def simulate_reconnect_cas_loss(tid: str, store: Any, *_a: Any, **_kw: Any) -> bool:
        store.set_runner_id(tid, "r-fresh")
        store.touch_runner_liveness(["r-fresh"], int(time.time()))
        store.set_session_live_status(tid, "running")
        return False

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers.reconcile_orphaned_running_status",
        simulate_reconnect_cas_loss,
    )
    coord = SubtreeCancelCoordinator(
        conversation_store=conv_store,
        runner_router=_FakeRunnerRouter({}),
        wait_timeout_seconds=1.0,
    )
    res = await coord.request_cancel(root.id)
    assert res["state"] == "active"
    op = conv_store.get_subtree_cancel_op(root.id, 1)
    assert op is not None
    assert op.targets[0].state == "pending"
    assert op.targets[0].last_detail == "runner_reconnected"
