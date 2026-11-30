"""End-to-end server + runner integration tests for subtree cancel (S7)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from omnigent.host.frames import CAP_SUBTREE_CANCEL
from omnigent.runner import create_runner_app, subagent_work
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.routes._sessions.common import _SUBAGENT_TERMINAL_STATUS_LABEL_KEY
from omnigent.server.subtree_cancel import SubtreeCancelCoordinator
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.runner.conftest import (
    _FakeProcessManager,
    _ScriptedHarnessClient,
    _spec_resolver_returning,
)
from tests.runner.native_helpers import _harness_spec


class _ASGIRunnerRouter:
    """Routes server runner calls straight into an in-process ASGI runner client."""

    def __init__(
        self,
        runner_id: str,
        client: httpx.AsyncClient,
        store: SqlAlchemyConversationStore | None = None,
    ) -> None:
        self._runner_id = runner_id
        self._client = client
        self._store = store
        self._tunnel_registry = SimpleNamespace(
            get=lambda rid: (
                SimpleNamespace(hello=SimpleNamespace(capabilities=(CAP_SUBTREE_CANCEL,)))
                if rid == runner_id
                else None
            )
        )

    def _resolve(self, session_id: str, *, conversation: object | None = None) -> SimpleNamespace:
        rid = getattr(conversation, "runner_id", None) if conversation is not None else None
        if rid is None and self._store is not None:
            row = self._store.get_conversation(session_id)
            rid = row.runner_id if row is not None else None
        if rid != self._runner_id:
            raise LookupError(f"No runner for {session_id}")
        return SimpleNamespace(client=self._client, runner_id=rid)

    def client_for_session_control(
        self, session_id: str, *, conversation: object | None = None
    ) -> SimpleNamespace:
        return self._resolve(session_id, conversation=conversation)

    def client_for_session_resources(
        self, session_id: str, *, conversation: object | None = None
    ) -> SimpleNamespace:
        return self._resolve(session_id, conversation=conversation)


def _build_server_app(db_uri: str, tmp_path: Path) -> tuple[FastAPI, SqlAlchemyConversationStore]:
    conv_store = SqlAlchemyConversationStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    server_app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        peer_message_store=SqlAlchemyPeerMessageStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
    )
    return server_app, conv_store


async def _make_harness_runner(
    server_client: httpx.AsyncClient,
    *,
    harness_client: _ScriptedHarnessClient,
) -> FastAPI:
    spec = _harness_spec("worker", kind="claude")
    pm = _FakeProcessManager(harness_client)
    return create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
        server_client=server_client,
    )


async def _init_on_runner(
    runner_client: httpx.AsyncClient, session_id: str, agent_id: str
) -> None:
    resp = await runner_client.post(
        "/v1/sessions",
        json={
            "session_id": session_id,
            "agent_id": agent_id,
            "workspace_dir": "/opt/work/project",
        },
    )
    assert resp.status_code in (200, 201)


@pytest.mark.asyncio
async def test_s7_e2e_subtree_cancel_three_levels_and_late_wake_suppressed(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    Real server + real runner over ASGI:
    * Parent -> child -> grandchild subtree cancel settles all 3 as confirmed.
    * Queued runner messages are discarded; child/grandchild terminal labels & notices written.
    * Subsequent new human message at gen 1 succeeds while late gen-0 child wake is dropped.
    """
    server_app, store = _build_server_app(db_uri, tmp_path)
    agent_id = uuid4().hex
    parent = store.create_conversation(title="parent", agent_id=agent_id)
    child = store.create_conversation(
        title="child", parent_conversation_id=parent.id, kind="sub_agent", agent_id=agent_id
    )
    grandchild = store.create_conversation(
        title="grandchild", parent_conversation_id=child.id, kind="sub_agent", agent_id=agent_id
    )
    for sid in (parent.id, child.id, grandchild.id):
        assert store.set_runner_id(sid, "r_e2e")

    harness = _ScriptedHarnessClient([])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server_app), base_url="http://server"
    ) as server_client:
        runner_app = await _make_harness_runner(server_client, harness_client=harness)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        ) as runner_client:
            router = _ASGIRunnerRouter("r_e2e", runner_client, store=store)
            coord = SubtreeCancelCoordinator(
                conversation_store=store,
                runner_router=router,
                tunnel_registry=router._tunnel_registry,
                observe_idle_timeout_seconds=1.0,
                observe_idle_poll_seconds=0.02,
            )
            server_app.state.subtree_cancel_coordinator = coord
            server_app.state.runner_router = router

            for sid in (parent.id, child.id, grandchild.id):
                await _init_on_runner(runner_client, sid, agent_id)

            subagent_work.register_subagent_work(
                parent_session_id=parent.id,
                child_session_id=child.id,
                agent="worker",
                title="c1",
            )
            runner_app.state.session_message_buffers.setdefault(child.id, []).append(
                {
                    "type": "message",
                    "_cancel_generation": 0,
                    "pending_input_id": "pi_queued_child",
                    "content": [{"type": "input_text", "text": "queued child prompt"}],
                }
            )

            try:
                resp = await server_client.post(f"/v1/sessions/{parent.id}/subtree-cancel")
                assert resp.status_code == 200
                body = resp.json()
                assert body["state"] == "completed"
                assert body["generation"] == 1
                assert body["targets"] == {"confirmed": 3}

                for sid in (parent.id, child.id, grandchild.id):
                    row = store.get_conversation(sid)
                    assert row is not None
                    assert row.cancel_generation == 1
                    assert row.cancel_fenced_generation is None

                for sid in (child.id, grandchild.id):
                    row = store.get_conversation(sid)
                    assert row is not None
                    assert row.labels.get(_SUBAGENT_TERMINAL_STATUS_LABEL_KEY) == "stopped"
                    items = store.list_items(sid).data
                    assert any(
                        item.type == "message"
                        and getattr(item.data, "role", None) == "assistant"
                        and getattr(item.data, "is_meta", False) is True
                        for item in items
                    )

                assert not runner_app.state.session_message_buffers.get(child.id)

                late_wake = await server_client.post(
                    f"/v1/sessions/{parent.id}/events",
                    json={
                        "type": "message",
                        "data": {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "[System: old child done]"}
                            ],
                            "wake_generation": 0,
                        },
                    },
                )
                assert late_wake.status_code in (200, 202)
                assert late_wake.json() == {"queued": False, "reason": "subtree_cancelled"}

                fresh_msg = await runner_client.post(
                    f"/v1/sessions/{parent.id}/events",
                    json={
                        "type": "message",
                        "_cancel_generation": 1,
                        "role": "user",
                        "content": [{"type": "input_text", "text": "fresh turn"}],
                    },
                )
                assert fresh_msg.status_code in (200, 202)
            finally:
                subagent_work.unregister_subagent_work(child.id)


@pytest.mark.asyncio
async def test_s7_e2e_concurrent_child_create_fenced_restart_resume_and_overlap(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    Real server + real runner over ASGI:
    * Child creation under a fenced parent returns 409; succeeds after settle.
    * Server restart resumes an active installed op against the real runner.
    * Overlapping child cancel followed by ancestor cancel completes cleanly.
    """
    server_app, store = _build_server_app(db_uri, tmp_path)
    agent = SqlAlchemyAgentStore(db_uri).create(
        uuid4().hex, name="s7-agent", bundle_location="/opt/work/agent"
    )
    agent_id = agent.id
    root = store.create_conversation(title="root", agent_id=agent_id)
    child = store.create_conversation(
        title="child", parent_conversation_id=root.id, kind="sub_agent", agent_id=agent_id
    )
    for sid in (root.id, child.id):
        assert store.set_runner_id(sid, "r_e2e_2")

    harness = _ScriptedHarnessClient([])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server_app), base_url="http://server"
    ) as server_client:
        runner_app = await _make_harness_runner(server_client, harness_client=harness)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        ) as runner_client:
            for sid in (root.id, child.id):
                await _init_on_runner(runner_client, sid, agent_id)

            # 1. Install op on child (fences child) -> creating grandchild is refused 409.
            store.install_subtree_cancel(child.id)
            blocked = await server_client.post(
                "/v1/sessions",
                json={
                    "parent_session_id": child.id,
                    "agent_id": agent_id,
                    "title": "blocked-grandchild",
                },
            )
            assert blocked.status_code == 409

            # 2. Simulate server restart: new coordinator resumes active op and settles it.
            router = _ASGIRunnerRouter("r_e2e_2", runner_client, store=store)
            coord = SubtreeCancelCoordinator(
                conversation_store=store,
                runner_router=router,
                tunnel_registry=router._tunnel_registry,
                observe_idle_timeout_seconds=1.0,
                observe_idle_poll_seconds=0.02,
            )
            server_app.state.subtree_cancel_coordinator = coord
            await coord._execute_operation(0, child.id, 1)

            op_child = store.get_subtree_cancel_op(child.id, 1)
            assert op_child is not None and op_child.state == "completed"

            unblocked = await server_client.post(
                "/v1/sessions",
                json={
                    "parent_session_id": child.id,
                    "agent_id": agent_id,
                    "title": "new-grandchild",
                },
            )
            assert unblocked.status_code == 201
            new_gc_id = unblocked.json()["id"]
            new_gc_row = store.get_conversation(new_gc_id)
            assert new_gc_row is not None
            if new_gc_row.runner_id != "r_e2e_2":
                assert store.set_runner_id(new_gc_id, "r_e2e_2")
            await _init_on_runner(runner_client, new_gc_id, agent_id)

            # 3. Ancestor cancel sweeps root + child (gen -> 2) + new_grandchild (gen -> 1).
            anc_resp = await server_client.post(f"/v1/sessions/{root.id}/subtree-cancel")
            assert anc_resp.status_code == 200
            anc_body = anc_resp.json()
            assert anc_body["state"] == "completed"
            assert anc_body["targets"] == {"confirmed": 3}

            child_row = store.get_conversation(child.id)
            gc_row = store.get_conversation(new_gc_id)
            assert child_row is not None and child_row.cancel_generation == 2
            assert gc_row is not None and gc_row.cancel_generation == 1


@pytest.mark.asyncio
async def test_s7_e2e_partial_release_and_retry_against_real_runner(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    Real server + real runner over ASGI:
    * Target rejects 5x -> op settles partial & real runner receives subtree_cancel_release
      clearing its cancel hold.
    * Retrying POST /subtree-cancel installs gen 2 and confirms all targets cleanly.
    """
    server_app, store = _build_server_app(db_uri, tmp_path)
    agent = SqlAlchemyAgentStore(db_uri).create(
        uuid4().hex, name="s7-agent", bundle_location="/opt/work/agent"
    )
    agent_id = agent.id
    root = store.create_conversation(title="root", agent_id=agent_id)
    child = store.create_conversation(
        title="child", parent_conversation_id=root.id, kind="sub_agent", agent_id=agent_id
    )
    for sid in (root.id, child.id):
        assert store.set_runner_id(sid, "r_e2e_3")

    harness = _ScriptedHarnessClient([])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server_app), base_url="http://server"
    ) as server_client:
        runner_app = await _make_harness_runner(server_client, harness_client=harness)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        ) as runner_client:
            for sid in (root.id, child.id):
                await _init_on_runner(runner_client, sid, agent_id)

            # Wrap runner_client transport so child's subtree_cancel 409s while keeping
            # real runner handling for root and for subtree_cancel_release.
            reject_child = True
            real_transport = httpx.ASGITransport(app=runner_app)

            async def _intercept(request: httpx.Request) -> httpx.Response:
                if (
                    reject_child
                    and request.method == "POST"
                    and request.url.path == f"/v1/sessions/{child.id}/events"
                ):
                    import json as _json

                    payload = _json.loads(request.content)
                    if payload.get("type") == "subtree_cancel":
                        # Put runner hold on child first so release must clear it.
                        runner_app.state.cancel_hold[child.id] = (
                            payload["generation"],
                            [{"pending_input_id": "pi_held_1"}],
                        )
                        return httpx.Response(409, json={"error": "ag_conversation_pending"})
                return await real_transport.handle_async_request(request)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_intercept), base_url="http://runner"
            ) as wrapped_runner_client:
                router = _ASGIRunnerRouter("r_e2e_3", wrapped_runner_client, store=store)
                coord = SubtreeCancelCoordinator(
                    conversation_store=store,
                    runner_router=router,
                    tunnel_registry=router._tunnel_registry,
                    observe_idle_timeout_seconds=1.0,
                    observe_idle_poll_seconds=0.02,
                )
                server_app.state.subtree_cancel_coordinator = coord

                r1 = await server_client.post(f"/v1/sessions/{root.id}/subtree-cancel")
                assert r1.status_code == 202
                assert r1.json()["state"] == "active"

                for _ in range(4):
                    store.update_subtree_cancel_target(
                        root.id, 1, child.id, state="rejected", next_attempt_at=0
                    )
                    await coord._execute_operation(0, root.id, 1)

                op1 = store.get_subtree_cancel_op(root.id, 1)
                assert op1 is not None and op1.state == "partial"
                # Real runner received subtree_cancel_release and cleared the hold.
                assert child.id not in runner_app.state.cancel_hold

                # Unblock child and retry -> gen 2 completes.
                reject_child = False
                r2 = await server_client.post(f"/v1/sessions/{root.id}/subtree-cancel")
                assert r2.status_code == 200
                body2 = r2.json()
                assert body2["state"] == "completed"
                assert body2["generation"] == 2
                assert body2["targets"] == {"confirmed": 2}
