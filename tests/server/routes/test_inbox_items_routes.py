"""Tests for the ``/v1/inbox/items`` routes."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import INBOX_MAX_STORED_BYTES, SqlInboxItem
from omnigent.db.envelope import seal
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes.inbox_items import MAX_FEEDBACK_CHARS, MAX_ITEMS_PER_SESSION
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.spec.types import ToolGroupsConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store import InboxItemTooLargeError
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

_INBOX_AGENT = "1" * 32
_PLAIN_AGENT = "2" * 32
_BUNDLE_HASH = "c" * 64
_TOKEN = "runner-binding-token"
# Varied four-byte characters, so compression cannot bring an oversized post back
# under the stored-size limit.
_WIDE_TEXT = "".join(chr(0x10000 + (n * 7919) % 0x30000) for n in range(8000))


class _AgentCacheStub:
    """Loads a spec whose ``user_inbox`` group is on only for the Inbox agent.

    Each agent has a named sub-agent, and that one a nested sub-agent, whose
    opt-ins are the opposite of the root's.
    """

    def load(self, agent_id: str, bundle_location: str, **_: Any) -> SimpleNamespace:
        posts = agent_id == _INBOX_AGENT
        grandchild = SimpleNamespace(
            name="grandchild", tool_groups=ToolGroupsConfig(user_inbox=not posts), sub_agents=[]
        )
        child = SimpleNamespace(
            name="child",
            tool_groups=ToolGroupsConfig(user_inbox=not posts),
            sub_agents=[grandchild],
        )
        return SimpleNamespace(
            spec=SimpleNamespace(
                tool_groups=ToolGroupsConfig(user_inbox=posts), sub_agents=[child]
            )
        )


@pytest.fixture()
def stores(db_uri: str) -> SimpleNamespace:
    agents = SqlAlchemyAgentStore(db_uri)
    for agent_id in (_INBOX_AGENT, _PLAIN_AGENT):
        agents.create(agent_id, f"agent-{agent_id[0]}", f"{agent_id}/{_BUNDLE_HASH}")
    return SimpleNamespace(
        agents=agents,
        conversations=SqlAlchemyConversationStore(db_uri),
        inbox=SqlAlchemyInboxItemStore(db_uri),
        permissions=SqlAlchemyPermissionStore(db_uri),
    )


def _app(
    stores: SimpleNamespace,
    tmp_path: Path,
    *,
    enabled: bool = True,
    auth: bool = False,
    **extra: Any,
) -> FastAPI:
    if auth:
        extra["auth_provider"] = UnifiedAuthProvider(source="header", local_single_user=False)
        extra["permission_store"] = stores.permissions
    return create_app(
        agent_store=stores.agents,
        file_store=SqlAlchemyFileStore(stores.conversations.storage_location),
        conversation_store=stores.conversations,
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        agent_cache=_AgentCacheStub(),  # type: ignore[arg-type]
        inbox_item_store=stores.inbox,
        proactive_agent_settings_store=ProactiveAgentSettingsStore(
            stores.conversations.storage_location
        ),
        feature_flags=resolve_feature_flags(
            {"OMNIGENT_FEATURES": "" if enabled else "-user_inbox"}
        ),
        **extra,
    )


@pytest_asyncio.fixture()
async def client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _session(
    stores: SimpleNamespace,
    agent_id: str = _INBOX_AGENT,
    *,
    bound: bool = True,
    sub_agent_name: str | None = None,
) -> str:
    runner_id = token_bound_runner_id(_TOKEN) if bound else None
    return stores.conversations.create_conversation(
        agent_id=agent_id, runner_id=runner_id, sub_agent_name=sub_agent_name
    ).id


def _from(session_id: str, token: str = _TOKEN) -> dict[str, str]:
    return {ORCHESTRATION_SOURCE_HEADER: session_id, RUNNER_TUNNEL_TOKEN_HEADER: token}


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "followup",
        "title": "Ramp up the flag",
        "body_md": "The PR merged yesterday.",
        "links": [{"type": "pr", "ref": "https://github.com/acme/app/pull/7/files"}],
        "actions": [{"label": "Ramp it up", "prompt": "Ramp up the flag for acme/app#7"}],
        "topic": "Rampup Flag",
    }
    body.update(overrides)
    return body


async def test_attention_settings_root_only_and_system_notices(stores, tmp_path):
    uri = stores.conversations.storage_location
    projects = SqlAlchemyProjectStore(uri)
    project_id = "f" * 32
    projects.create(project_id, "Example", None, {"orchestration": {"child_cap": 2}})
    app = _app(
        stores,
        tmp_path,
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        project_store=projects,
    )
    root = stores.conversations.create_conversation(
        agent_id=_INBOX_AGENT, runner_id=token_bound_runner_id(_TOKEN), project_id=project_id
    )
    child = stores.conversations.create_conversation(
        parent_conversation_id=root.id,
        agent_id=_INBOX_AGENT,
        runner_id=token_bound_runner_id(_TOKEN),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        settings = (
            await client.get("/v1/me/attention/settings", params={"project": project_id})
        ).json()
        assert settings["personal"]["window_minutes"] == 30
        assert settings["project"]["close_gate"] == "remind"
        path = "/v1/me/preferences/attention"
        body = {"value": {"window_minutes": 20}}
        assert (await client.patch(path, json=body, headers=_from(child.id))).status_code == 403
        assert (await client.patch(path, json=body, headers=_from(root.id))).status_code == 200
        assert (await client.patch(path, json=body, headers=_from(root.id))).status_code == 200
        assert (
            await client.patch(path, json={"value": {"timezone": "invalid"}})
        ).status_code == 422
        project_path = f"/v1/projects/{project_id}/attention"
        assert (
            await client.patch(project_path, json={"close_gate": "block"}, headers=_from(child.id))
        ).status_code == 403
        assert (
            await client.patch(project_path, json={"close_gate": "block"}, headers=_from(root.id))
        ).status_code == 200
        assert projects.get(project_id, user_id=None).config["orchestration"]["child_cap"] == 2
        coordinator_path = project_path + "/coordinator"
        assert (
            await client.post(coordinator_path, json={"action": "claim"}, headers=_from(child.id))
        ).status_code == 403
        claim = await client.post(
            coordinator_path, json={"action": "claim"}, headers=_from(root.id)
        )
        assert claim.status_code == 200
        assert claim.json()["coordinator_session_id"] == root.id
        generic = await client.patch(
            f"/v1/projects/{project_id}", json={"config": {"orchestration": {"child_cap": 4}}}
        )
        assert generic.status_code == 200
        assert (
            generic.json()["config"]["orchestration"]["attention"]["coordinator_session_id"]
            == root.id
        )
        new_project = await client.post(
            "/v1/projects",
            json={
                "name": "Another",
                "config": {"orchestration": {"attention": {"coordinator_session_id": root.id}}},
            },
            headers=_from(child.id),
        )
        assert new_project.status_code == 200
        assert "attention" not in new_project.json()["config"].get("orchestration", {})
        created = await client.post(
            "/v1/me/tasks/native",
            headers=_from(root.id),
            json={"title": "Review", "owner": f"session:{root.id}", "group": {"id": project_id}},
        )
        assert created.status_code == 200
        item = created.json()
        assert item["omnigent.ai:group"]["name"] == "Example"
        assert item["omnigent.ai:workedBy"][0]["session"] == root.id
        stores.conversations.update_conversation(root.id, archived=True)
        archived_task = app.state.task_board_store.get_item("local", "native", item["uid"])
        assert archived_task["omnigent.ai:workedBy"][0]["to"]
        notices = (await client.get("/v1/inbox/items")).json()["data"]
        assert len(notices) == 3
        assert all(
            notice["origin"] == "system" and notice["source_session_id"] is None
            for notice in notices
        )


async def test_attention_settings_local_header_project_owner(stores, tmp_path):
    uri = stores.conversations.storage_location
    projects = SqlAlchemyProjectStore(uri)
    project_id = "f" * 32
    projects.create(project_id, "Example", "local")
    app = _app(
        stores,
        tmp_path,
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        project_store=projects,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=True),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/v1/projects/{project_id}/attention", json={"close_gate": "block"}
        )
        assert response.status_code == 200
        settings = await client.get("/v1/me/attention/settings", params={"project": project_id})
        assert settings.json()["project"]["close_gate"] == "block"


def test_native_work_span_closure_rolls_back_with_archive(stores, tmp_path, monkeypatch):
    board = _app(stores, tmp_path).state.task_board_store
    source = _session(stores)
    item = board.native_create("local", f"session:{source}", {"title": "Work"})
    close_worked_by = board.close_worked_by

    def fail_after_closing(*args, **kwargs):
        assert close_worked_by(*args, **kwargs) == 1
        raise RuntimeError("archive transaction interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(board, "close_worked_by", fail_after_closing)
        with pytest.raises(RuntimeError, match="archive transaction interrupted"):
            stores.conversations.update_conversation(source, archived=True)
    assert not stores.conversations.get_conversation(source).archived
    stored = board.get_item("local", "native", item["uid"])
    assert "to" not in stored["omnigent.ai:workedBy"][0]
    stores.conversations.update_conversation(source, archived=True)
    stored = board.get_item("local", "native", item["uid"])
    assert "to" in stored["omnigent.ai:workedBy"][0]
    with pytest.raises(OmnigentError, match="Unknown source session"):
        board.native_comment("local", f"session:{source}", item["uid"], "Too late")


def test_mysql_archive_closes_a_span_committed_while_waiting(stores, tmp_path, monkeypatch):
    if stores.conversations._engine.dialect.name != "mysql":
        pytest.skip("Requires MySQL REPEATABLE READ")
    board = _app(stores, tmp_path).state.task_board_store
    source = _session(stores)
    actor = f"session:{source}"
    item = board.native_create("local", "user:local", {"title": "Before"})
    writing, archive_waiting = Event(), Event()
    original_fence = board.session_fence
    original_lock = stores.conversations._lock_conversation

    @contextmanager
    def held_fence(transaction, session_id):
        with original_fence(transaction, session_id) as split:
            writing.set()
            assert archive_waiting.wait(10)
            yield split

    def observe_archive_lock(session, conversation_id):
        archive_waiting.set()
        return original_lock(session, conversation_id)

    monkeypatch.setattr(board, "session_fence", held_fence)
    monkeypatch.setattr(stores.conversations, "_lock_conversation", observe_archive_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(board.native_patch, "local", actor, item["uid"], {"title": "After"})
        assert writing.wait(10)
        archive = pool.submit(stores.conversations.update_conversation, source, archived=True)
        committed = writer.result(timeout=30)
        assert archive.result(timeout=30).archived
    stored = board.get_item("local", "native", item["uid"])
    assert stored["title"] == "After"
    assert stored["sequence"] == committed["sequence"] + 1
    assert "to" in stored["omnigent.ai:workedBy"][0]
    assert len(stored["omnigent.ai:history"]) == 3


def test_split_storage_persists_work_span_closure_before_restore(stores, tmp_path):
    stores.conversations = SqlAlchemyConversationStore(
        stores.conversations.storage_location,
        conversation_storage_location=f"sqlite:///{tmp_path / 'conversations.db'}",
    )
    board = _app(stores, tmp_path).state.task_board_store
    source = _session(stores)
    actor = f"session:{source}"
    item = board.native_create("local", actor, {"title": "Work"})
    old_source = board.list_sources("local", source="native")[0]["last_write"]
    assert "to" not in item["omnigent.ai:workedBy"][0]
    stores.conversations.update_conversation(source, archived=True)
    stored = board.get_item("local", "native", item["uid"])
    assert "to" in stored["omnigent.ai:workedBy"][0]
    assert stored["sequence"] == item["sequence"] + 1
    assert board.list_sources("local", source="native")[0]["last_write"] != old_source
    with pytest.raises(OmnigentError, match="Unknown source session"):
        board.native_comment("local", actor, item["uid"], "Too late")
    stores.conversations.update_conversation(source, archived=False)
    updated = board.native_comment("local", actor, item["uid"], "After restore")
    assert "to" in updated["omnigent.ai:workedBy"][0]
    assert "to" not in updated["omnigent.ai:workedBy"][1]

    # Reproduce an old split archive whose span was never materialized.
    hook = stores.conversations._task_board_archive_hook
    stores.conversations.set_task_board_archive_hook(None)
    stores.conversations.update_conversation(source, archived=True)
    stores.conversations.set_task_board_archive_hook(hook)

    def fail_metadata_commit(session):
        if session.get_bind().engine is stores.conversations._engine:
            raise RuntimeError("metadata commit interrupted")

    event.listen(Session, "before_commit", fail_metadata_commit)
    try:
        with pytest.raises(RuntimeError, match="metadata commit interrupted"):
            stores.conversations.update_conversation(source, archived=False)
    finally:
        event.remove(Session, "before_commit", fail_metadata_commit)
    assert stores.conversations.get_conversation(source).archived
    stores.conversations.update_conversation(source, archived=False)
    restored = board.native_comment("local", actor, item["uid"], "Restored")
    assert "to" in restored["omnigent.ai:workedBy"][1]
    assert "to" not in restored["omnigent.ai:workedBy"][2]


async def test_attention_writes_reject_an_edit_shared_source(stores, tmp_path):
    uri = stores.conversations.storage_location
    owner = "alice@example.com"
    project_id = "f" * 32
    projects = SqlAlchemyProjectStore(uri)
    projects.create(project_id, "Example", owner)
    app = _app(
        stores,
        tmp_path,
        auth=True,
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        project_store=projects,
    )
    root = _session(stores)
    stores.permissions.grant(owner, root, LEVEL_OWNER)
    stores.permissions.grant("collaborator@example.com", root, LEVEL_EDIT)
    headers = {**_from(root), "X-Forwarded-Email": owner}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    ) as client:
        for path, body in (
            ("/v1/me/preferences/attention", {"value": {"window_minutes": 20}}),
            (f"/v1/projects/{project_id}/attention", {"close_gate": "block"}),
            ("/v1/me/tasks/attention/item", {"star": 1}),
        ):
            assert (
                await client.patch(path, params={"ref": f"session:{root}"}, json=body)
            ).status_code == 403
        assert (
            await client.post("/v1/me/tasks/native", json={"title": "Private"})
        ).status_code == 403
    assert stores.inbox.list_for_user(owner) == ([], None)


@pytest.mark.parametrize("stable", [False, True])
async def test_private_attention_accepts_verified_runner_binding(stores, tmp_path, stable):
    owner = "alice@example.com"
    app = _app(
        stores, tmp_path, auth=True, runner_tunnel_tokens=frozenset({_TOKEN}) if stable else None
    )
    root = stores.conversations.create_conversation(
        agent_id=_INBOX_AGENT,
        runner_id="stable-runner" if stable else token_bound_runner_id(_TOKEN),
    ).id
    stores.permissions.grant(owner, root, LEVEL_OWNER)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("198.51.100.3", 1000)),
        base_url="http://test",
        headers={"X-Forwarded-Email": owner},
    ) as client:
        path = "/v1/me/tasks/native"
        assert (
            await client.post(path, headers=_from(root, "wrong"), json={"title": "Work"})
        ).status_code == 403
        assert (
            await client.post(path, headers=_from(root), json={"title": "Work"})
        ).status_code == 200
        stores.permissions.grant("collaborator@example.com", root, LEVEL_EDIT)
        assert (
            await client.post(path, headers=_from(root), json={"title": "Work"})
        ).status_code == 403


@pytest.mark.parametrize("scope", ["personal", "project"])
async def test_attention_notice_failure_rolls_back_settings_and_retry_posts_once(
    stores, tmp_path, monkeypatch, scope
):
    uri = stores.conversations.storage_location
    project_id = "f" * 32
    projects = SqlAlchemyProjectStore(uri)
    projects.create(project_id, "Example", None)
    app = _app(
        stores,
        tmp_path,
        user_preferences_store=SqlAlchemyUserPreferencesStore(uri),
        project_store=projects,
    )
    source = _session(stores)
    path, body, key, before, after = (
        (
            "/v1/me/preferences/attention",
            {"value": {"window_minutes": 20}},
            "window_minutes",
            30,
            20,
        )
        if scope == "personal"
        else (
            f"/v1/projects/{project_id}/attention",
            {"close_gate": "block"},
            "close_gate",
            "remind",
            "block",
        )
    )
    insert = stores.inbox.create_system_in_transaction

    def fail_after_insert(*args, **kwargs):
        insert(*args, **kwargs)
        raise RuntimeError("notice transaction interrupted")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        with monkeypatch.context() as patch:
            patch.setattr(stores.inbox, "create_system_in_transaction", fail_after_insert)
            assert (await client.patch(path, headers=_from(source), json=body)).status_code == 500
        read_path = "/v1/me/attention/settings"
        params = {"project": project_id}
        assert (await client.get(read_path, params=params)).json()[scope][key] == before
        assert stores.inbox.list_for_user("local") == ([], None)
        for _ in range(2):
            assert (await client.patch(path, headers=_from(source), json=body)).status_code == 200
        assert (await client.get(read_path, params=params)).json()[scope][key] == after
    items, _ = stores.inbox.list_for_user("local")
    assert len(items) == 1
    assert f"session:{source}" in items[0].body_md


async def test_session_ref_spellings_share_checklist_and_resolve_only_for_owner(stores, tmp_path):
    app = _app(stores, tmp_path, auth=True)
    owner, other = "alice@example.com", "bob@example.com"
    owned, hidden = _session(stores), _session(stores)
    stores.permissions.grant(owner, owned, LEVEL_OWNER)
    stores.permissions.grant(other, hidden, LEVEL_OWNER)
    dashed = f"session:{uuid.UUID(owned)}"
    canonical = f"session:{owned}"
    hidden_ref = f"session:{hidden}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Forwarded-Email": owner},
    ) as client:
        added = await client.post(
            "/v1/me/tasks/attention/checklist", params={"ref": dashed}, json={"text": "Check"}
        )
        assert added.status_code == 200
        read = await client.get("/v1/me/tasks/attention/item", params={"ref": canonical})
        assert read.json()["ref"] == canonical
        assert [line["text"] for line in read.json()["checklist"]] == ["Check"]
        relation = {"@type": "Relation", "relation": {"parent": True}}
        result = await client.post(
            "/v1/me/tasks/native",
            json={
                "title": "Related",
                "relatedTo": {dashed: relation, canonical: relation, hidden_ref: relation},
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["omnigent.ai:relatedSessions"] == {dashed: owned, canonical: owned}
        assert result.json()["omnigent.ai:unresolved"] == [hidden_ref]


def test_mysql_session_relation_requires_exact_grantee(stores, tmp_path):
    if stores.conversations._engine.dialect.name != "mysql":
        pytest.skip("Requires MySQL case-insensitive grantee comparison")
    board = _app(stores, tmp_path, auth=True).state.task_board_store
    root = _session(stores)
    stores.permissions.grant("alice@example.com", root, LEVEL_OWNER)
    ref = f"session:{root}"
    item = board.native_create(
        "ALICE@example.com",
        "user:ALICE@example.com",
        {
            "title": "Related",
            "relatedTo": {ref: {"@type": "Relation", "relation": {"parent": True}}},
        },
    )
    assert item["omnigent.ai:unresolved"] == [ref]
    assert "omnigent.ai:relatedSessions" not in item


async def test_digest_run_state_is_server_owned_across_edits(stores, tmp_path):
    preferences = SqlAlchemyUserPreferencesStore(stores.conversations.storage_location)
    app = _app(stores, tmp_path, user_preferences_store=preferences)
    digest = {
        "id": "digest",
        "name": "Morning",
        "target": "user",
        "include": ["watched"],
        "schedule": {"rrule": "FREQ=DAILY"},
        "last_run_at": 999,
        "updated_actor": "other-user",
    }
    other = {**digest, "id": "other", "name": "Other"}
    path = "/v1/me/preferences/attention"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.patch(path, json={"value": {"digests": [digest, other]}})
        assert response.status_code == 200
        initial, other_initial = response.json()["settings"]["attention"]["digests"]
        assert initial["last_run_at"] is None
        assert initial["updated_actor"] == "user:local"
        with preferences._write_session("seed_digest_run") as session:
            preferences._upsert_row(
                session,
                user_id="local",
                key="settings.attention",
                value=json.dumps(
                    {
                        "digests": [
                            {**initial, "last_run_at": 123},
                            {**other_initial, "last_run_at": 456, "updated_actor": "key:other"},
                        ]
                    }
                ),
            )
        actor = _session(stores)
        response = await client.patch(
            path,
            json={"value": {"digests": [other, {**digest, "name": "Evening"}]}},
            headers=_from(actor),
        )
        assert response.status_code == 200
        other_updated, updated = response.json()["settings"]["attention"]["digests"]
        assert other_updated["last_run_at"] == 456
        assert other_updated["updated_actor"] == "key:other"
        assert updated["last_run_at"] == 123
        assert updated["updated_actor"] == f"session:{actor}"
        duplicate = {**updated, "name": "Duplicate", "last_run_at": 999, "updated_actor": "other"}
        rejected = await client.patch(path, json={"value": {"digests": [updated, duplicate]}})
        assert rejected.status_code == 422
        with preferences._write_session("seed_legacy_duplicate_digest") as session:
            preferences._upsert_row(
                session,
                user_id="local",
                key="settings.attention",
                value=json.dumps({"digests": [updated, duplicate]}),
            )
        persisted = preferences.get("local")["settings"]["attention"]["digests"]
        assert persisted == [updated]
        edit = await client.patch(
            path, json={"value": {"digests": [{**updated, "name": "Night"}]}}
        )
        assert edit.status_code == 200
        saved = edit.json()["settings"]["attention"]["digests"][0]
        assert saved["last_run_at"] == 123 and saved["updated_actor"] == "user:local"


async def test_post_creates_an_item(client: httpx.AsyncClient, stores: SimpleNamespace) -> None:
    session_id = _session(stores)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=_from(session_id))

    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["duplicate"] is False
    item = payload["item"]
    assert (item["source_session_id"], item["agent_id"]) == (session_id, _INBOX_AGENT)
    assert (item["primary_link"], item["topic"]) == ("github.com/acme/app/pull/7", "rampup-flag")
    assert item["actions"] == _body()["actions"]
    assert (item["status"], item["resolution"]) == ("unread", "none")


async def test_post_stores_a_chart_block(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    chart = {
        "version": 1,
        "type": "bar",
        "title": "Failures",
        "x": ["a", "b"],
        "series": [{"name": "n", "values": [1, 2]}],
    }

    ok = await client.post(
        "/v1/inbox/items",
        json=_body(media=[{"type": "chart", "chart": chart}]),
        headers=_from(_session(stores)),
    )
    bad = await client.post(
        "/v1/inbox/items",
        json=_body(topic="other", media=[{"type": "chart", "chart": {**chart, "x": ["a"]}}]),
        headers=_from(_session(stores)),
    )

    assert ok.status_code == 200, ok.text
    assert ok.json()["item"]["media"] == [
        {
            "type": "chart",
            "chart": {
                **chart,
                "markers": [],
                "series": [{"name": "n", "values": [1.0, 2.0], "emphasis": False}],
            },
        }
    ]
    assert bad.status_code == 422
    assert "one value per x label" in bad.text


@pytest.mark.parametrize(
    "media",
    [
        [{"type": "svg", "svg": "<svg/>"}],
        [{"type": "chart"}],
        [{"type": "chart", "chart": {"version": 2}}],
    ],
    ids=["unknown-type", "missing-content", "unknown-chart-version"],
)
async def test_post_rejects_media_the_server_cannot_validate(
    client: httpx.AsyncClient, stores: SimpleNamespace, media: list[dict[str, Any]]
) -> None:
    resp = await client.post(
        "/v1/inbox/items", json=_body(media=media), headers=_from(_session(stores))
    )

    assert resp.status_code == 422, resp.text


async def test_post_rejects_more_media_than_fits(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    labels = [f"{n:02d}" + "x" * 38 for n in range(60)]
    chart = {
        "version": 1,
        "type": "line",
        "title": "t",
        "x": labels,
        # Each chart fits on its own; three of them do not.
        "series": [{"name": f"s{n}", "values": [1.2345678901234] * 60} for n in range(4)],
    }
    resp = await client.post(
        "/v1/inbox/items",
        json=_body(media=[{"type": "chart", "chart": chart}] * 3),
        headers=_from(_session(stores)),
    )

    assert resp.status_code == 400, resp.text
    assert "larger than" in resp.text


async def test_repeat_post_returns_the_existing_item(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    first = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()

    again = await client.post(
        "/v1/inbox/items",
        json=_body(
            links=[{"type": "pr", "ref": "https://github.com/ACME/app/pull/7"}], title="Other"
        ),
        headers=headers,
    )

    assert again.json() == {"item": first["item"], "duplicate": True}


async def test_an_expired_item_is_replaced(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    first = (
        await client.post("/v1/inbox/items", json=_body(expires_at=1), headers=headers)
    ).json()

    again = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()

    assert again["duplicate"] is False
    assert again["item"]["id"] != first["item"]["id"]


@pytest.mark.parametrize(
    ("agent_id", "sub_agent_name", "expected"),
    [
        (_PLAIN_AGENT, "child", 200),
        (_INBOX_AGENT, "child", 403),
        (_PLAIN_AGENT, "grandchild", 200),
        (_INBOX_AGENT, "grandchild", 403),
        (_PLAIN_AGENT, "stranger", 403),
        (_INBOX_AGENT, "stranger", 403),
    ],
    ids=[
        "child-opts-in",
        "child-opts-out",
        "grandchild-opts-in",
        "grandchild-opts-out",
        "unknown-name-under-opted-out-root",
        "unknown-name-under-opted-in-root",
    ],
)
async def test_post_checks_the_named_sub_agents_opt_in(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    agent_id: str,
    sub_agent_name: str,
    expected: int,
) -> None:
    """A named session posts under its own spec's tool groups, wherever it sits in the tree.

    A name the bundle does not define never falls back to the root's opt-in.
    """
    session_id = _session(stores, agent_id, sub_agent_name=sub_agent_name)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=_from(session_id))

    assert resp.status_code == expected, resp.text


@pytest.mark.parametrize(
    ("agent_id", "bound", "headers_for"),
    [
        (_INBOX_AGENT, True, lambda session_id: {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}),
        (_PLAIN_AGENT, True, _from),
        (_INBOX_AGENT, True, lambda session_id: _from("9" * 32)),
        (_INBOX_AGENT, False, _from),
        (_INBOX_AGENT, True, lambda session_id: _from(session_id, token="another-runner")),
    ],
    ids=[
        "no-source-session",
        "agent-without-inbox-group",
        "unknown-session",
        "unbound",
        "wrong-runner",
    ],
)
async def test_post_requires_a_bound_inbox_agent_session(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    agent_id: str,
    bound: bool,
    headers_for: Any,
) -> None:
    session_id = _session(stores, agent_id, bound=bound)

    resp = await client.post("/v1/inbox/items", json=_body(), headers=headers_for(session_id))

    assert resp.status_code == 403, resp.text


async def test_post_cap_holds_under_concurrency_and_id_spellings(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    session_id = _session(stores)
    for n in range(MAX_ITEMS_PER_SESSION - 1):
        resp = await client.post(
            "/v1/inbox/items", json=_body(topic=f"t{n}"), headers=_from(session_id)
        )
        assert resp.status_code == 200, resp.text

    racing = await asyncio.gather(
        *(
            client.post("/v1/inbox/items", json=_body(topic=topic), headers=_from(session_id))
            for topic in ("race-a", "race-b")
        )
    )
    dashed = str(uuid.UUID(session_id))
    alias = await client.post("/v1/inbox/items", json=_body(topic="alias"), headers=_from(dashed))

    # SQLite serializes the two admissions; a concurrent-writer engine may
    # admit both, which the store contract allows.
    outcomes = sorted(resp.status_code for resp in racing)
    if db_uri.startswith("sqlite"):
        assert outcomes == [200, 400]
    else:
        assert outcomes in ([200, 400], [200, 200])
    assert alias.status_code == 400


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"links": [{"type": "url", "ref": "https://["}]}, 400),
        ({"body_md": "".join(chr(0x4E00 + (n * 7919) % 20000) for n in range(8000))}, 400),
        ({"topic": "\u0130" * 100}, 400),
        (
            {
                "links": [
                    {"type": "pr", "ref": "https://github.com/acme/app/pull/7"},
                    {"type": "url", "ref": "javascript:alert(1);'@example.com'"},
                ]
            },
            400,
        ),
        ({"expires_at": 2**63}, 422),
    ],
    ids=[
        "unparseable-link",
        "body-too-large-to-store",
        "topic-too-long-once-lowercased",
        "bad-secondary-link",
        "expiry-past-bigint",
    ],
)
async def test_post_rejects_items_it_cannot_store(
    client: httpx.AsyncClient, stores: SimpleNamespace, overrides: dict[str, Any], expected: int
) -> None:
    resp = await client.post(
        "/v1/inbox/items", json=_body(**overrides), headers=_from(_session(stores))
    )

    # Request validation is 422; a payload the store refuses to hold is 400.
    assert resp.status_code == expected, resp.text


def _scalar(db_uri: str, statement: Any) -> Any:
    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(statement).scalar_one()


def _posted_by(db_uri: str, session_id: str) -> int:
    """Rows the session has posted, which its cap counts."""
    return _scalar(
        db_uri,
        select(func.count())
        .select_from(SqlInboxItem)
        .where(SqlInboxItem.source_session_id == session_id),
    )


async def test_post_is_refused_one_character_past_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    session_id = _session(stores)
    headers = _from(session_id)
    first = await client.post("/v1/inbox/items", json=_body(topic="first"), headers=headers)
    assert first.status_code == 200, first.text
    # The fields the store wrote for that post, to measure a longer body the same way.
    content = _scalar(
        db_uri, select(SqlInboxItem.content).where(SqlInboxItem.id == first.json()["item"]["id"])
    )

    def stored_bytes(chars: int) -> int:
        return len(seal({**content, "body_md": _WIDE_TEXT[:chars], "topic": "boundary"}))

    # Find the longest body that fits; one more character does not.
    fits, overflows = 1, len(_WIDE_TEXT)
    assert stored_bytes(overflows) > INBOX_MAX_STORED_BYTES
    while overflows - fits > 1:
        middle = (fits + overflows) // 2
        if stored_bytes(middle) <= INBOX_MAX_STORED_BYTES:
            fits = middle
        else:
            overflows = middle
    assert stored_bytes(fits) > INBOX_MAX_STORED_BYTES - 16
    rows_before = _scalar(db_uri, select(func.count()).select_from(SqlInboxItem))

    over = await client.post(
        "/v1/inbox/items",
        json=_body(topic="boundary", body_md=_WIDE_TEXT[:overflows]),
        headers=headers,
    )

    assert over.status_code == 400, over.text
    error = over.json()["error"]
    assert error["code"] == "invalid_input"
    assert f"at most {INBOX_MAX_STORED_BYTES:,} bytes after compression" in error["message"]
    # Nothing was written, so the refused post does not count against the session's cap.
    assert _scalar(db_uri, select(func.count()).select_from(SqlInboxItem)) == rows_before
    assert _posted_by(db_uri, session_id) == 1

    under = await client.post(
        "/v1/inbox/items",
        json=_body(topic="boundary", body_md=_WIDE_TEXT[:fits]),
        headers=headers,
    )

    assert under.status_code == 200, under.text
    item = under.json()["item"]
    assert (under.json()["duplicate"], item["body_md"]) == (False, _WIDE_TEXT[:fits])
    # The measurement above matches what the store really wrote.
    stored = _scalar(
        db_uri, select(func.length(SqlInboxItem.content)).where(SqlInboxItem.id == item["id"])
    )
    assert stored == stored_bytes(fits)
    assert _posted_by(db_uri, session_id) == 2


async def test_the_longest_feedback_fits_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, db_uri: str
) -> None:
    created = await client.post("/v1/inbox/items", json=_body(), headers=_from(_session(stores)))
    url = f"/v1/inbox/items/{created.json()['item']['id']}"
    longest = _WIDE_TEXT[:MAX_FEEDBACK_CHARS]

    answered = await client.patch(url, json={"resolution": "useful", "feedback_text": longest})

    # The character cap keeps feedback under the stored-size limit, so the
    # store never refuses a person's answer for its size.
    assert answered.status_code == 200, answered.text
    assert answered.json()["feedback_text"] == longest
    stored = _scalar(
        db_uri,
        select(func.length(SqlInboxItem.resolution)).where(
            SqlInboxItem.id == created.json()["item"]["id"]
        ),
    )
    assert stored < INBOX_MAX_STORED_BYTES
    too_long = await client.patch(
        url, json={"feedback_text": _WIDE_TEXT[: MAX_FEEDBACK_CHARS + 1]}
    )
    assert too_long.status_code == 422, too_long.text
    assert (await client.get("/v1/inbox/items")).json()["data"][0]["feedback_text"] == longest


async def test_feedback_the_store_refuses_names_the_stored_size_limit(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await client.post("/v1/inbox/items", json=_body(), headers=_from(_session(stores)))
    url = f"/v1/inbox/items/{created.json()['item']['id']}"

    def refuse(*_: Any, **__: Any) -> None:
        raise InboxItemTooLargeError("stored value exceeds the column's limit")

    # Requests cannot reach the limit (see the test above), so the store refuses here.
    monkeypatch.setattr(stores.inbox, "update", refuse)

    resp = await client.patch(url, json={"resolution": "useful", "feedback_text": "Thanks"})

    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == {
        "code": "invalid_input",
        "message": "feedback_text is too large to store "
        f"(at most {INBOX_MAX_STORED_BYTES:,} bytes after compression)",
    }


async def test_list_and_resolve(client: httpx.AsyncClient, stores: SimpleNamespace) -> None:
    headers = _from(_session(stores))
    item = (await client.post("/v1/inbox/items", json=_body(), headers=headers)).json()["item"]
    url = f"/v1/inbox/items/{item['id']}"

    listed = (await client.get("/v1/inbox/items")).json()
    assert [entry["id"] for entry in listed["data"]] == [item["id"]]
    assert (listed["unread_count"], listed["unread_count_capped"]) == (1, False)
    assert listed["next_cursor"] is None

    taken = await client.patch(url, json={"resolution": "action_taken", "resolution_action": 0})
    assert taken.status_code == 200
    assert (taken.json()["status"], taken.json()["resolution_action"]) == ("done", 0)
    # Each change reports the caller's unread total after it.
    assert (taken.json()["unread_count"], taken.json()["unread_count_capped"]) == (0, False)
    reopened = (await client.patch(url, json={"resolution": "none"})).json()
    assert (reopened["status"], reopened["resolution"]) == ("read", "none")
    back = (await client.patch(url, json={"status": "unread"})).json()
    assert (back["status"], back["unread_count"], back["unread_count_capped"]) == (
        "unread",
        1,
        False,
    )
    # "Already done" closes the item as done, not as a dismissal.
    already = (await client.patch(url, json={"resolution": "already_done"})).json()
    assert (already["status"], already["resolution"]) == ("done", "already_done")
    done = (await client.get("/v1/inbox/items", params={"status": "done"})).json()
    assert [entry["id"] for entry in done["data"]] == [item["id"]]
    assert (await client.get("/v1/inbox/items", params={"status": "dismissed"})).json()[
        "data"
    ] == []
    assert (await client.patch(url, json={"resolution": "none"})).json()["status"] == "read"
    dismissed = (await client.patch(url, json={"resolution": "not_now"})).json()
    assert (dismissed["status"], dismissed["resolution"]) == ("dismissed", "not_now")
    unread = (await client.get("/v1/inbox/items", params={"status": "unread"})).json()
    assert (unread["data"], unread["unread_count"]) == ([], 0)

    assert (
        await client.patch(url, json={"resolution": "action_taken", "resolution_action": 2})
    ).status_code == 400
    assert (
        await client.patch(url, json={"status": "read", "resolution": "useful"})
    ).status_code == 422
    assert (await client.patch(f"/v1/inbox/items/{'0' * 32}", json={})).status_code == 404
    assert (await client.patch("/v1/inbox/items/not-an-id", json={})).status_code == 404
    for cursor in ("x", "\u00b2:" + "a" * 32, "1:" + "a" * 32 + "\n", f"{2**63}:" + "a" * 32):
        assert (await client.get("/v1/inbox/items", params={"after": cursor})).status_code == 400
    too_late = await client.get("/v1/inbox/items", params={"created_after": 2**63})
    assert too_late.status_code == 422
    late_read = (await client.patch(url, json={"status": "read"})).json()
    assert (late_read["status"], late_read["resolution"]) == ("dismissed", "not_now")


async def test_agent_inbox_pages_and_counts_before_hidden_guidance(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from itertools import count

    from tests._helpers.statements import recorded_statements

    clock = count(1000)
    monkeypatch.setattr(
        "omnigent.stores.inbox_item_store.sqlalchemy_store.now_epoch", clock.__next__
    )
    headers = _from(_session(stores))
    first_post = await client.post("/v1/inbox/items", json=_body(topic="older"), headers=headers)
    assert first_post.status_code == 200
    older = first_post.json()["item"]
    ordinary = stores.inbox.create_system(
        "local", title="Reminder", body_md="Check the result.", dedupe_key="system:ordinary"
    )
    for index in range(20):
        stores.inbox.create_system(
            "local",
            title="Approval declined",
            body_md="Check the current guidance status.",
            dedupe_key=f"decline-guidance:elicit_fixture_{index}:pending",
        )
    last_post = await client.post("/v1/inbox/items", json=_body(topic="newer"), headers=headers)
    assert last_post.status_code == 200
    newer = last_post.json()["item"]

    with recorded_statements(stores.inbox.storage_location) as statements:
        listed = await client.get("/v1/inbox/items", params={"limit": 1}, headers=headers)
    assert listed.status_code == 200
    first = listed.json()
    assert [item["id"] for item in first["data"]] == [newer["id"]]
    assert first["next_cursor"] == f"{newer['created_at']}:{newer['id']}"
    assert (first["unread_count"], first["unread_count_capped"]) == (3, False)
    assert sum("FROM inbox_items" in statement for statement in statements) == 2

    remaining = await client.get(
        "/v1/inbox/items",
        params={"limit": 2, "after": first["next_cursor"]},
        headers=headers,
    )
    assert [item["id"] for item in remaining.json()["data"]] == [ordinary.id, older["id"]]
    assert remaining.json()["next_cursor"] is None
    assert (await client.get("/v1/inbox/items")).json()["unread_count"] == 23


async def test_mark_read_marks_every_unread_item_and_reports_the_total(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    headers = _from(_session(stores))
    ids = [
        (await client.post("/v1/inbox/items", json=_body(topic=f"t{n}"), headers=headers)).json()[
            "item"
        ]["id"]
        for n in range(3)
    ]
    await client.patch(f"/v1/inbox/items/{ids[0]}", json={"resolution": "not_now"})

    other = await client.post("/v1/inbox/items/mark-read", json={"agent_id": _PLAIN_AGENT})
    assert other.json() == {
        "marked_ids": [],
        "next_cursor": None,
        "unread_count": 2,
        "unread_count_capped": False,
    }
    marked = (
        await client.post("/v1/inbox/items/mark-read", json={"agent_id": _INBOX_AGENT})
    ).json()
    assert sorted(marked["marked_ids"]) == sorted(ids[1:])
    assert (marked["next_cursor"], marked["unread_count"]) == (None, 0)
    listed = (await client.get("/v1/inbox/items", params={"status": "read"})).json()
    assert sorted(entry["id"] for entry in listed["data"]) == sorted(ids[1:])
    # The dismissed item stays dismissed.
    dismissed = (await client.get("/v1/inbox/items", params={"status": "dismissed"})).json()
    assert [entry["id"] for entry in dismissed["data"]] == [ids[0]]
    assert (await client.post("/v1/inbox/items/mark-read", json={})).json()["marked_ids"] == []
    assert (
        await client.post("/v1/inbox/items/mark-read", json={"agent_id": "not-an-id"})
    ).status_code == 422
    assert (await client.post("/v1/inbox/items/mark-read", json={"after": "x"})).status_code == 400
    assert (await client.get("/v1/info")).json()["inbox_mark_all_read"] is True


async def test_mark_read_continues_from_the_cursor(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.server.routes.inbox_items.MARK_READ_BATCH_LIMIT", 1)
    headers = _from(_session(stores))
    for n in range(2):
        await client.post("/v1/inbox/items", json=_body(topic=f"t{n}"), headers=headers)

    first = (await client.post("/v1/inbox/items/mark-read", json={})).json()
    assert (len(first["marked_ids"]), first["unread_count"]) == (1, 1)
    assert first["next_cursor"] is not None
    rest = (
        await client.post("/v1/inbox/items/mark-read", json={"after": first["next_cursor"]})
    ).json()
    assert (len(rest["marked_ids"]), rest["next_cursor"], rest["unread_count"]) == (1, None, 0)


async def test_authenticated_owners_see_only_their_items(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    session_id = _session(stores)
    stores.permissions.grant("alice@example.com", session_id, LEVEL_OWNER)
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, auth=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        alice = {"X-Forwarded-Email": "alice@example.com"}
        bob = {"X-Forwarded-Email": "bob@example.com"}
        posted = await c.post(
            "/v1/inbox/items", json=_body(), headers={**alice, **_from(session_id)}
        )
        assert posted.status_code == 200, posted.text
        item_id = posted.json()["item"]["id"]

        stolen = await c.post(
            "/v1/inbox/items", json=_body(topic="x"), headers={**bob, **_from(session_id)}
        )
        assert stolen.status_code == 403
        assert (await c.get("/v1/inbox/items", headers=bob)).json()["data"] == []
        assert (
            await c.patch(f"/v1/inbox/items/{item_id}", json={"status": "read"}, headers=bob)
        ).status_code == 404
        assert (await c.post("/v1/inbox/items/mark-read", json={}, headers=bob)).json()[
            "marked_ids"
        ] == []
        assert len((await c.get("/v1/inbox/items", headers=alice)).json()["data"]) == 1
        assert (await c.get("/v1/inbox/items", headers=alice)).json()["unread_count"] == 1


async def test_routes_serve_every_agent_while_the_proactive_agent_is_off(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/v1/inbox/items")).status_code == 200
    info = (await client.get("/v1/info")).json()
    assert info["inbox_items_available"] is True
    assert info["proactive_agent_available"] is False


async def test_routes_are_off_without_the_feature(stores: SimpleNamespace, tmp_path: Path) -> None:
    app = _app(stores, tmp_path, enabled=False, proactive_agent=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        assert (await c.get("/v1/inbox/items")).status_code == 404
        assert (await c.post("/v1/inbox/items/mark-read", json={})).status_code == 404
        info = (await c.get("/v1/info")).json()
        assert info["inbox_items_available"] is False
        assert info["inbox_mark_all_read"] is False
        # The proactive agent posts to the Inbox, so it is off with it.
        assert info["proactive_agent_available"] is False


async def test_a_per_request_gate_turns_the_routes_on_and_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    gate = {"on": False}
    app = _app(stores, tmp_path, user_inbox=lambda: gate["on"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        assert (await c.get("/v1/inbox/items")).status_code == 404
        gate["on"] = True
        assert (await c.get("/v1/inbox/items")).status_code == 200
        assert (await c.get("/v1/info")).json()["inbox_items_available"] is True
