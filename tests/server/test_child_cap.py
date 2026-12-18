"""Session child-cap HTTP behavior at the create boundary."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY, ChildCapLocks
from omnigent.server.session_open_rate import CREATE_ORIGIN_AGENT, CREATE_ORIGIN_HEADER
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.helpers import build_agent_bundle, create_test_agent
from tests.server.routes.test_project_collaboration_routes import _build_app


async def test_project_cap_at_create_boundary(runtime_init, db_uri, tmp_path):
    app = _build_app(db_uri, tmp_path, preferences=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await _exercise_project_cap(client, db_uri)


async def _exercise_project_cap(client, db_uri):
    agent = await create_test_agent(client)
    parent_id = agent["_session_id"]
    from omnigent.server.auth import RESERVED_USER_LOCAL

    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        "a" * 32, "Project cap", None, config={"orchestration": {"child_cap": 4}}
    )
    store = SqlAlchemyConversationStore(db_uri)
    store.set_conversation_project(parent_id, project.id)
    path = f"/v1/sessions/{parent_id}/child-cap"
    assert (await client.get(path)).json() == {"cap": 4, "source": "project", "open_children": 0}
    prefs.patch_namespace(RESERVED_USER_LOCAL, "session_collab", {"childCap": 2})
    assert (await client.get(path)).json()["cap"] == 4
    body = {"agent_id": agent["id"], "parent_session_id": parent_id, "reasoning_effort": "high"}
    headers = {CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT}
    for _ in range(4):
        response = await client.post("/v1/sessions", json=body, headers=headers)
        assert response.status_code == 201, response.text
    refused = await client.post("/v1/sessions", json=body, headers=headers)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "child_cap"
    store.set_labels(parent_id, {CHILD_CAP_LABEL_KEY: "5"})
    assert (await client.get(path)).json()["source"] == "session"
    assert (await client.get(path)).json()["cap"] == 5
    store.set_labels(parent_id, {CHILD_CAP_LABEL_KEY: "none"})
    assert (await client.get(path)).json()["cap"] is None
    store.delete_label(parent_id, CHILD_CAP_LABEL_KEY)
    projects.update(project.id, user_id=None, config={"orchestration": {"child_cap": "none"}})
    unlimited = (await client.get(path)).json()
    assert (unlimited["cap"], unlimited["source"]) == (None, "project")
    projects.update(project.id, user_id=None, config={})
    inherited = (await client.get(path)).json()
    assert (inherited["cap"], inherited["source"]) == (2, "user")


def test_project_orchestration_reads_only_the_session_owners_project(db_uri):
    from omnigent.server.child_cap import child_cap_for

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        "a" * 32,
        "Private project",
        "alice@example.test",
        config={"orchestration": {"child_cap": 2}},
    )
    parent = conversations.create_conversation(project_id=project.id)
    permissions.grant("alice@example.test", parent.id, LEVEL_OWNER)
    assert child_cap_for(parent, conversations, permissions, None, projects) == (2, "project")
    permissions.revoke("alice@example.test", parent.id)
    permissions.grant("bob@example.test", parent.id, LEVEL_OWNER)
    assert child_cap_for(parent, conversations, permissions, None, projects) == (None, "none")
    permissions.revoke("bob@example.test", parent.id)
    local_project = projects.create(
        "b" * 32,
        "Local project",
        None,
        config={"orchestration": {"child_cap": 3}},
    )
    conversations.set_conversation_project(parent.id, local_project.id)
    parent = conversations.get_conversation(parent.id)
    assert child_cap_for(parent, conversations, permissions, None, projects) == (3, "project")


async def test_cap_precedence_validation_and_user_exemption(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await create_test_agent(client)
    parent_id = agent["_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs
    from omnigent.server.auth import RESERVED_USER_LOCAL

    prefs.patch_namespace(RESERVED_USER_LOCAL, "session_collab", {"childCap": 1})
    path = f"/v1/sessions/{parent_id}/child-cap"
    initial = await client.get(path)
    assert initial.status_code == 200
    assert initial.json() == {"cap": 1, "source": "user", "open_children": 0}

    body = {"agent_id": agent["id"], "parent_session_id": parent_id}
    user_create = await client.post("/v1/sessions", json=body)
    assert user_create.status_code == 201, user_create.text
    assert (await client.get(path)).json()["open_children"] == 1

    from omnigent.server.routes.sessions import routes_core

    monkeypatch.setattr(
        routes_core, "admit_open", lambda *_args: pytest.fail("cap refusal spent open rate")
    )
    refused = await client.post(
        "/v1/sessions", json=body, headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "code": "child_cap",
        "message": (
            "This session already has 1 open child sessions (cap 1). "
            "Archive a finished child or reuse an idle one, then retry."
        ),
    }
    assert store.count_counted_children(parent_id) == 1

    for invalid in (0, -1, True, 1.0, "1", None):
        response = await client.patch(path, json={"cap": invalid})
        assert response.status_code == 422, invalid
    assert (await client.patch(path, json={"cap": 2})).json() == {
        "cap": 2,
        "source": "session",
        "open_children": 1,
    }
    assert store.get_conversation(parent_id).labels[CHILD_CAP_LABEL_KEY] == "2"
    assert (await client.patch(path, json={"cap": "none"})).json()["cap"] is None
    assert (await client.get(path)).json()["source"] == "session"


async def test_concurrent_agent_creates_take_only_last_slot(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await create_test_agent(client)
    parent_id = agent["_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent_id, {CHILD_CAP_LABEL_KEY: "1"})
    original_count = SqlAlchemyConversationStore.count_counted_children
    entered = threading.Event()
    release = threading.Event()

    def held_count(self: SqlAlchemyConversationStore, session_id: str) -> int:
        count = original_count(self, session_id)
        if session_id == parent_id and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return count

    monkeypatch.setattr(SqlAlchemyConversationStore, "count_counted_children", held_count)
    headers = {CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT}

    async def create(title: str) -> httpx.Response:
        return await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": parent_id,
                "title": title,
                "reasoning_effort": "high",
            },
            headers=headers,
        )

    first = asyncio.create_task(create("first"))
    assert await asyncio.to_thread(entered.wait, 5)
    second = asyncio.create_task(create("second"))
    await asyncio.sleep(0)
    release.set()
    responses = await asyncio.gather(first, second)
    assert sorted(response.status_code for response in responses) == [201, 409]
    assert original_count(store, parent_id) == 1


async def test_multipart_child_create_checks_cap_before_insert(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    agent = await create_test_agent(client)
    parent_id = agent["_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent_id, {CHILD_CAP_LABEL_KEY: "1"})
    store.create_conversation(kind="sub_agent", parent_conversation_id=parent_id)

    response = await client.post(
        "/v1/sessions",
        data={
            "metadata": json.dumps({"parent_session_id": parent_id, "reasoning_effort": "high"})
        },
        files={
            "bundle": ("agent.tar.gz", build_agent_bundle(name="cap-child"), "application/gzip")
        },
        headers={CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "child_cap"
    assert store.count_counted_children(parent_id) == 1


@pytest.mark.parametrize("contender_mode", ["json", "multipart"])
async def test_cancelled_multipart_insert_keeps_slot_locked_until_writer_finishes(
    client, db_uri, monkeypatch, contender_mode
):
    from omnigent.server.routes.sessions import routes_core

    agent = await create_test_agent(client)
    parent_id = agent["_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent_id, {CHILD_CAP_LABEL_KEY: "1"})
    entered, release = threading.Event(), threading.Event()
    second_attempt = asyncio.Event()
    second_admitted = asyncio.Event()
    rollback_started, finish_rollback = asyncio.Event(), asyncio.Event()
    cancelled_ids: list[str] = []
    original_insert = routes_core._create_session_from_bundle
    original_hold = ChildCapLocks.hold
    original_delete = SqlAlchemyConversationStore.delete_conversation
    attempts = 0

    def held_insert(*args, **kwargs):
        first_insert = not entered.is_set()
        if first_insert:
            entered.set()
            assert release.wait(5)
        result = original_insert(*args, **kwargs)
        if first_insert:
            cancelled_ids.append(result.session_id)
        return result

    async def held_delete(self, session_id):
        if session_id in cancelled_ids:
            rollback_started.set()
            await finish_rollback.wait()
        return await original_delete(self, session_id)

    @asynccontextmanager
    async def traced_hold(self, session_id):
        nonlocal attempts
        is_contender = False
        if session_id == parent_id:
            attempts += 1
            is_contender = attempts == 2
            if is_contender:
                second_attempt.set()
        async with original_hold(self, session_id):
            if is_contender:
                second_admitted.set()
            yield

    monkeypatch.setattr(routes_core, "_create_session_from_bundle", held_insert)
    monkeypatch.setattr(ChildCapLocks, "hold", traced_hold)
    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", held_delete)
    headers = {CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT}

    async def create(mode):
        if mode == "json":
            return await client.post(
                "/v1/sessions",
                headers=headers,
                json={
                    "agent_id": agent["id"],
                    "parent_session_id": parent_id,
                    "title": "contender",
                    "reasoning_effort": "high",
                },
            )
        return await client.post(
            "/v1/sessions",
            headers=headers,
            data={
                "metadata": json.dumps(
                    {"parent_session_id": parent_id, "reasoning_effort": "high"}
                )
            },
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle(name="cancel-child"),
                    "application/gzip",
                )
            },
        )

    first = asyncio.create_task(create("multipart"))
    requests = [first]
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        second = asyncio.create_task(create(contender_mode))
        requests.append(second)
        await asyncio.wait_for(second_attempt.wait(), 5)
        assert not second_admitted.is_set()
        assert store.count_counted_children(parent_id) == 0
        release.set()

        await asyncio.wait_for(rollback_started.wait(), 5)
        assert not second_admitted.is_set()
        assert store.count_counted_children(parent_id) == 1
        finish_rollback.set()

        with pytest.raises(asyncio.CancelledError):
            await first
        response = await second
    finally:
        release.set()
        finish_rollback.set()
        await asyncio.gather(*requests, return_exceptions=True)

    assert response.status_code == 201, response.text
    [cancelled_id] = cancelled_ids
    assert store.get_conversation(cancelled_id) is None
    assert store.count_counted_children(parent_id) == 1


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


async def test_forged_parent_cannot_read_cap_or_spend_budget(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=_HeaderAuth(),
        permission_store=permissions,
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
    )
    parent = conversations.create_conversation()
    permissions.grant("alice@example.test", parent.id, LEVEL_OWNER)
    conversations.set_labels(parent.id, {CHILD_CAP_LABEL_KEY: "1"})
    monkeypatch.setattr(
        conversations,
        "count_counted_children",
        lambda _id: pytest.fail("unauthorized request reached cap count"),
    )
    headers = {"x-test-user": "mallory@example.test"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        get = await client.get(f"/v1/sessions/{parent.id}/child-cap", headers=headers)
        patch = await client.patch(
            f"/v1/sessions/{parent.id}/child-cap", json={"cap": 2}, headers=headers
        )
        create = await client.post(
            "/v1/sessions",
            json={"agent_id": "missing", "parent_session_id": parent.id},
            headers={**headers, CREATE_ORIGIN_HEADER: CREATE_ORIGIN_AGENT},
        )
    assert get.status_code in (403, 404)
    assert patch.status_code in (403, 404)
    assert create.status_code in (403, 404)
    assert conversations.get_conversation(parent.id).labels[CHILD_CAP_LABEL_KEY] == "1"
