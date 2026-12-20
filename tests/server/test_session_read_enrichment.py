"""Authorization and enrichment behavior of the session snapshot and sidebar."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock, call

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Connection, event, text

from omnigent.db.utils import generate_agent_id, get_or_create_engine, make_managed_session_maker
from omnigent.entities import Agent, Conversation
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.child_keep_warm import KEEP_WARM_LABEL
from omnigent.server.routes.sessions import routes_core
from omnigent.server.session_pull_requests import PullRequestRefresher
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

pytestmark = pytest.mark.asyncio

OWNER = "owner@example.test"
VIEWER = "viewer@example.test"
OTHER = "other@example.test"
COLD_LABELS = {KEEP_WARM_LABEL: '{"s":"c","y":"claude"}'}
SNAPSHOT_PARAMS = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
}


def _headers(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


def _seed_session(app: FastAPI, owner: str, title: str = "Workspace") -> Conversation:
    permissions = app.state.permission_store
    permissions.ensure_user(owner)
    agent_id = generate_agent_id()
    app.state.agent_store.create_user_agent(
        agent_id, name="worker", bundle_location="test:///bundle", owner=owner
    )
    conv = app.state.conversation_store.create_conversation(
        agent_id=agent_id, title=title, labels=COLD_LABELS
    )
    permissions.grant(owner, conv.id, LEVEL_OWNER)
    return conv


@pytest.fixture
def preferences(auth_app: FastAPI, db_uri: str) -> SqlAlchemyUserPreferencesStore:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    auth_app.state.user_preferences_store = store
    return store


async def test_denied_snapshot_skips_enrichment(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv = _seed_session(auth_app, OWNER)
    auth_app.state.permission_store.ensure_user(VIEWER)
    sweeper = auth_app.state.child_keep_warm
    template_reads = Mock(wraps=auth_app.state.agent_store.get_template_ids)
    cold_after = Mock(wraps=sweeper.read_cold_after_settings)
    monkeypatch.setattr(auth_app.state.agent_store, "get_template_ids", template_reads)
    monkeypatch.setattr(sweeper, "read_cold_after_settings", cold_after)

    response = await auth_client.get(f"/v1/sessions/{conv.id}", headers=_headers(VIEWER))

    assert response.status_code == 404, response.text
    template_reads.assert_not_called()
    cold_after.assert_not_called()


@pytest.mark.parametrize("child", [False, True], ids=["root", "child"])
async def test_shared_snapshot_uses_current_root_owner_preferences(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    preferences: SqlAlchemyUserPreferencesStore,
    child: bool,
) -> None:
    root = _seed_session(auth_app, OWNER)
    permissions = auth_app.state.permission_store
    permissions.ensure_user(VIEWER)
    permissions.grant(VIEWER, root.id, LEVEL_READ)
    conv = root
    if child:
        conv = auth_app.state.conversation_store.create_conversation(
            kind="sub_agent",
            title="worker:notes",
            agent_id=root.agent_id,
            parent_conversation_id=root.id,
            labels=COLD_LABELS,
        )
    preferences.patch_namespace(VIEWER, "keep_warm", {"default": {"coldAfterSeconds": 600}})

    async def warm_state() -> str:
        response = await auth_client.get(
            f"/v1/sessions/{conv.id}", headers=_headers(VIEWER), params=SNAPSHOT_PARAMS
        )
        assert response.status_code == 200, response.text
        assert response.json()["id"] == conv.id
        return response.json()["warm_state"]

    preferences.patch_namespace(OWNER, "keep_warm", {"default": {"coldAfterSeconds": 0}})
    assert await warm_state() == "warm"
    preferences.patch_namespace(OWNER, "keep_warm", {"default": {"coldAfterSeconds": 600}})
    assert await warm_state() == "cold"


async def test_snapshot_resolves_absent_template_and_cold_after_once(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    preferences: SqlAlchemyUserPreferencesStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv = _seed_session(auth_app, OWNER)
    template_reads = Mock(wraps=auth_app.state.agent_store.get_template_ids)
    preference_reads = Mock(wraps=preferences.get)
    monkeypatch.setattr(auth_app.state.agent_store, "get_template_ids", template_reads)
    monkeypatch.setattr(preferences, "get", preference_reads)

    for sweeper_available in (True, False):
        if not sweeper_available:
            preferences.patch_namespace(OWNER, "keep_warm", {"default": {"coldAfterSeconds": 0}})
            preference_reads.reset_mock()
            monkeypatch.setattr(auth_app.state, "child_keep_warm", None)
        response = await auth_client.get(
            f"/v1/sessions/{conv.id}", headers=_headers(OWNER), params=SNAPSHOT_PARAMS
        )

        assert response.status_code == 200, response.text
        assert response.json()["agent_template_id"] is None
        assert response.json()["warm_state"] == "cold"
        template_reads.assert_called_once_with([conv.agent_id])
        assert preference_reads.call_args_list == ([call(OWNER)] if sweeper_available else [])
        template_reads.reset_mock()
        preference_reads.reset_mock()


async def test_snapshot_applies_harness_preferences_after_retrying_agent_read(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    preferences: SqlAlchemyUserPreferencesStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = await post_session_bundle(
        auth_client.post,
        "/v1/sessions",
        build_agent_bundle(
            name="worker", executor={"type": "omnigent", "config": {"harness": "claude-sdk"}}
        ),
        headers=_headers(OWNER),
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    conversations = auth_app.state.conversation_store
    conv = conversations.get_conversation(session_id)
    assert conv is not None and conv.harness_override is None
    conversations.set_labels(session_id, COLD_LABELS)
    preferences.patch_namespace(
        OWNER, "keep_warm", {"agents": {"harness:claude-sdk": {"coldAfterSeconds": 0}}}
    )
    agent_get = auth_app.state.agent_store.get
    attempts: list[str] = []

    def transient_get(agent_id: str) -> Agent | None:
        attempts.append(agent_id)
        if len(attempts) == 1:
            raise RuntimeError("agent lookup temporarily unavailable")
        return agent_get(agent_id)

    monkeypatch.setattr(auth_app.state.agent_store, "get", transient_get)

    response = await auth_client.get(
        f"/v1/sessions/{session_id}", headers=_headers(OWNER), params=SNAPSHOT_PARAMS
    )

    assert response.status_code == 200, response.text
    assert attempts[:2] == [conv.agent_id, conv.agent_id]
    assert response.json()["harness"] == "claude-sdk"
    assert response.json()["warm_state"] == "warm"


@pytest.mark.parametrize(
    "failure", [None, "preferences", "owner"], ids=["visible-batches", "preferences", "owner"]
)
async def test_session_read_preserves_enrichment_after_caught_database_failures(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    preferences: SqlAlchemyUserPreferencesStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    first = _seed_session(auth_app, OWNER, "A shared workspace")
    second = _seed_session(auth_app, VIEWER, "B own workspace")
    _seed_session(auth_app, OTHER, "C private workspace")
    permissions = auth_app.state.permission_store
    permissions.grant(VIEWER, first.id, LEVEL_READ)
    preferences.patch_namespace(OWNER, "keep_warm", {"default": {"coldAfterSeconds": 0}})
    monkeypatch.setattr(routes_core, "_SESSION_LIST_BATCH_SIZE", 1)
    monkeypatch.setattr(PullRequestRefresher, "request", lambda *_: None)

    engine = get_or_create_engine(db_uri)
    fault_pending = False
    fault_connection: Connection | None = None
    rolled_back = False
    resumed = False

    def fail_read() -> None:
        nonlocal fault_pending
        fault_pending = True
        with make_managed_session_maker(engine)() as session:
            session.execute(text("SELECT * FROM table_that_does_not_exist"))

    def before_execute(connection: Connection, _cursor: Any, statement: str, *_: Any) -> None:
        # SQLite permits the next statement even after a failure. Watch the connection
        # to verify rollback before reuse, which PostgreSQL requires.
        nonlocal fault_pending, fault_connection, resumed
        if fault_pending and "table_that_does_not_exist" in statement:
            fault_pending = False
            fault_connection = connection
        elif connection is fault_connection:
            assert rolled_back, "the next read started before rollback"
            resumed = True

    def after_rollback(connection: Connection) -> None:
        nonlocal rolled_back
        if connection is fault_connection:
            rolled_back = True

    read_preferences = preferences.get

    def read_settings(user: str) -> Any:
        if failure == "preferences" and user == OWNER:
            fail_read()
        return read_preferences(user)

    reads = Mock(side_effect=read_settings)
    monkeypatch.setattr(preferences, "get", reads)

    path, params = "/v1/sessions", {"sort_by": "title", "order": "asc"}
    if failure == "owner":
        path, params = f"/v1/sessions/{first.id}", SNAPSHOT_PARAMS
        monkeypatch.setattr(
            permissions, "list_for_sessions", Mock(side_effect=lambda *_: fail_read())
        )

    event.listen(engine, "before_cursor_execute", before_execute)
    event.listen(engine, "rollback", after_rollback)
    try:
        response = await auth_client.get(path, headers=_headers(VIEWER), params=params)
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
        event.remove(engine, "rollback", after_rollback)

    assert response.status_code == 200, response.text
    if failure == "owner":
        assert response.json()["warm_state"] == "warm"
        reads.assert_called_once_with(OWNER)
    else:
        assert {row["id"]: row["warm_state"] for row in response.json()["data"]} == {
            first.id: "cold" if failure == "preferences" else "warm",
            second.id: "cold",
        }
        assert reads.call_args_list == [call(OWNER), call(VIEWER)]
    if failure:
        assert rolled_back and resumed
