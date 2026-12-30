"""Session-open routes with durable SQLite stores and a fake host.

Covers every refusal of the resolver chain, the immediate open (top-level,
owned, on the named host), ``from_ref`` worktree options, the first
message as an ordinary peer send, and the pending-open registry's fire /
expire paths.
"""

from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Agent, ProjectHostBinding
from omnigent.errors import OmnigentError
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
)
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server import session_open_rate
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._host_worktree import WorktreeProxyError
from omnigent.server.routes._session_create_validation import (
    resolve_project_session_create,
)
from omnigent.server.routes._sessions.helpers import SessionLiveness
from omnigent.server.routes.sessions import routes_open
from omnigent.server.routes.sessions.routes_open import register_open_routes
from omnigent.server.routes.sessions.routes_peer import register_peer_routes
from omnigent.server.schemas import SessionResponse
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.peer_message_store.sqlalchemy_store import SqlAlchemyPeerMessageStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_host_binding_store.sqlalchemy_store import (
    SqlAlchemyProjectHostBindingStore,
)
from omnigent.stores.project_repository_store.sqlalchemy_store import (
    SqlAlchemyProjectRepositoryStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

ALICE = "alice@example.com"
BOB = "bob@example.com"
HOST_ID = "1" * 32
HOST_NAME = "host-one"
HOST2_ID = "2" * 32
HOST2_NAME = "host-two"


class _FakePreferences:
    """Minimal ``user_preferences_store`` for the collab namespace."""

    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self._settings = settings

    def get(self, _user_id: str) -> dict[str, Any] | None:
        if self._settings is None:
            return None
        return {"version": 1, "settings": {"session_collab": self._settings}}


class _PeerProxy:
    """Delegating peer routes so tests can spy on ``send``."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.send = real.send
        self.true_state = real.true_state


@pytest.fixture()
def open_env(db_uri: str) -> dict[str, Any]:
    session_open_rate._OPEN_TIMESTAMPS.clear()
    agents = SqlAlchemyAgentStore(db_uri)
    agent_id = generate_agent_id()
    agents.create(agent_id, "test-agent", "test:///bundle")
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    permissions.ensure_user(BOB)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        uuid.uuid4().hex,
        "Target",
        ALICE,
        {"host_id": HOST_ID, "workspace": "/repo", "agent_id": agent_id},
    )
    sender_token = secrets.token_hex(16)
    sender = conversations.create_conversation(
        agent_id=agent_id, title="sender", runner_id=token_bound_runner_id(sender_token)
    )
    permissions.grant(ALICE, sender.id, LEVEL_OWNER)
    peers = SqlAlchemyPeerMessageStore(db_uri)
    host = SimpleNamespace(host_id=HOST_ID, name=HOST_NAME, user_id=ALICE, deleted_at=None)
    host2 = SimpleNamespace(host_id=HOST2_ID, name=HOST2_NAME, user_id=ALICE, deleted_at=None)
    host_store = SimpleNamespace(
        list_hosts=lambda user: [host, host2] if user == ALICE else [],
        get_host=lambda hid: {HOST_ID: host, HOST2_ID: host2}.get(hid),
    )
    online = {"on": True}
    host_registry = SimpleNamespace(
        get=lambda hid: SimpleNamespace() if online["on"] and hid == HOST_ID else None
    )
    app = FastAPI()
    app.state.peer_message_store = peers
    app.state.host_store = host_store
    bindings_store = SqlAlchemyProjectHostBindingStore(db_uri)
    app.state.project_host_binding_store = bindings_store
    repository_store = SqlAlchemyProjectRepositoryStore(db_uri)
    app.state.project_repository_store = repository_store
    app.state.host_registry = host_registry

    @app.exception_handler(OmnigentError)
    async def omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    async def post_event(
        _request: Request, _session_id: str, _body: Any, **_kwargs: Any
    ) -> dict[str, Any]:
        return {"item_id": uuid.uuid4().hex, "queued": True}

    flags = resolve_feature_flags({"OMNIGENT_FEATURES": "session_peer_messaging"})
    router = APIRouter()
    real_peer = register_peer_routes(
        router,
        post_event_impl=post_event,
        conversation_store=conversations,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header"),
        liveness_lookup=lambda ids: {sid: SessionLiveness(False, False) for sid in ids},
        runner_tunnel_tokens=None,
        feature_flags=flags,
        peer_message_store=peers,
        runner_router=None,
        agent_store=agents,
        app_state=app.state,
    )
    proxy = _PeerProxy(real_peer)
    register_open_routes(
        router,
        peer=proxy,  # type: ignore[arg-type]
        project_store=projects,
        conversation_store=conversations,
        agent_store=agents,
        runner_router=None,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(source="header"),
        runner_tunnel_tokens=None,
        feature_flags=flags,
        host_registry=host_registry,
        agent_cache=None,
        file_store=None,
        artifact_store=None,
        background_title_coordinator=None,
        app_state=app.state,
    )
    app.include_router(router, prefix="/v1")
    return {
        "app": app,
        "sender": sender,
        "sender_token": sender_token,
        "peers": peers,
        "project": project,
        "projects": projects,
        "agents": agents,
        "agent_id": agent_id,
        "host_store": host_store,
        "host_registry": host_registry,
        "bindings_store": bindings_store,
        "repository_store": repository_store,
        "conversations": conversations,
        "permissions": permissions,
        "peer": proxy,
        "online": online,
    }


def _headers(token: str, user: str = ALICE) -> dict[str, str]:
    return {RUNNER_TUNNEL_TOKEN_HEADER: token, "X-Forwarded-Email": user}


async def _client(env: dict[str, Any]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]), base_url="http://test")


def _body(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"project": "Target", "host": HOST_NAME, "agent": "test-agent"}
    base.update(overrides)
    return base


async def _post(
    client: httpx.AsyncClient, sender_id: str, token: str, **overrides: Any
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{sender_id}/open",
        json=_body(**overrides),
        headers=_headers(token),
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_first", [False, True])
@pytest.mark.parametrize("waiting", [False, True])
async def test_session_choice_open_accepts_work_type_and_preserves_choice_fields(
    open_env, monkeypatch, stale_first, waiting
):
    env = open_env
    env["app"].state.user_preferences_store = _FakePreferences(
        {
            "sessionChoice": {
                "enabled": True,
                "workTypes": [{"id": "review", "label": "Review"}],
                "hosts": {
                    HOST_ID: {
                        "review": [
                            [
                                {
                                    "links": [
                                        *([{"agent": "f" * 32}] if stale_first else []),
                                        {"agent": env["agent_id"]},
                                    ]
                                }
                            ]
                        ]
                    }
                },
            }
        }
    )
    captured = _patch_create(env, monkeypatch)
    env["online"]["on"] = not waiting
    async with await _client(env) as client:
        response = await client.post(
            f"/v1/sessions/{env['sender'].id}/open",
            headers={**_headers(env["sender_token"]), "x-omnigent-session-choice": "1"},
            json={
                "project": "Target",
                "host": HOST_NAME,
                "work_type": "review",
                "exclude": ["account-a"],
                "wait_for_host": waiting,
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == ("waiting_for_host" if waiting else "opened"), response.text
    if waiting:
        env["online"]["on"] = True
        env["app"].state.pending_session_opens.trigger(0, HOST_ID)
        assert await _wait_for(lambda: "body" in captured)
    assert captured["body"].work_type == "review"
    assert captured["body"].agent_id is None
    assert captured["body"].exclude == ["account-a"]
    assert captured["kwargs"]["created_by_session_id"] == env["sender"].id


def _patch_create(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    error: Exception | None = None,
    persist_before_error: bool = False,
    after_seed: AsyncMock | None = None,
) -> dict[str, Any]:
    """Replace the create orchestration and record its call.

    :param error: Exception the replacement raises, or ``None`` to succeed.
    :param persist_before_error: Write the conversation row before raising,
        modelling a create that fails after its row is durable.
    """
    captured: dict[str, Any] = {}

    async def create_session(*args: Any, **kwargs: Any) -> Any:
        body = args[3]
        sid = kwargs["conversation_id"]
        captured["body"] = body
        captured["kwargs"] = kwargs
        if after_seed is not None:
            kwargs["defer_until_seeded"](after_seed)
        if error is not None and not persist_before_error:
            raise error
        conv = env["conversations"].create_conversation(
            conversation_id=sid,
            agent_id=body.agent_id,
            title=body.title or "opened",
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=body.project_id,
            runner_id=token_bound_runner_id(secrets.token_hex(16)),
        )
        if error is not None:
            raise error
        response = SessionResponse(
            id=sid,
            agent_id=body.agent_id or env["agent_id"],
            status="idle",
            created_at=conv.created_at,
        )
        return response, conv, body

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", create_session)
    return captured


def _patch_create_gated(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, dict[str, Any]]:
    """Replace the create orchestration; the first call waits for the event."""
    gate = asyncio.Event()
    captured: dict[str, Any] = {"calls": 0, "sids": []}

    async def create_session(*args: Any, **kwargs: Any) -> Any:
        body = args[3]
        sid = kwargs["conversation_id"]
        captured["calls"] += 1
        captured["sids"].append(sid)
        if captured["calls"] == 1:
            await gate.wait()
        conv = env["conversations"].create_conversation(
            conversation_id=sid,
            agent_id=body.agent_id,
            title=body.title or "opened",
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=body.project_id,
            runner_id=token_bound_runner_id(secrets.token_hex(16)),
        )
        response = SessionResponse(
            id=sid,
            agent_id=body.agent_id or env["agent_id"],
            status="idle",
            created_at=conv.created_at,
        )
        return response, conv, body

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", create_session)
    return gate, captured


async def _wait_for(predicate: Any, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


@pytest.mark.asyncio
async def test_runner_token_is_required(open_env: dict[str, Any]) -> None:
    """A token not bound to the sender's runner is refused with 403."""
    async with await _client(open_env) as client:
        response = await client.post(
            f"/v1/sessions/{open_env['sender'].id}/open",
            json=_body(),
            headers=_headers(secrets.token_hex(16)),
        )
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "subagents", "all"])
@pytest.mark.parametrize("caller_is_child", [False, True])
async def test_child_sender_open_switch(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str, caller_is_child: bool
) -> None:
    """The root owner's opt-in controls a child's open request."""
    env = open_env
    child_token = secrets.token_hex(16)
    child = env["conversations"].create_conversation(
        agent_id=env["agent_id"],
        title="child",
        parent_conversation_id=env["sender"].id,
        runner_id=token_bound_runner_id(child_token),
    )
    env["permissions"].grant(ALICE, child.id, LEVEL_OWNER)
    env["app"].state.user_preferences_store = _FakePreferences({"sessionRestrictions": mode})
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            child.id if caller_is_child else env["sender"].id,
            child_token if caller_is_child else env["sender_token"],
        )
    if mode == "off" or not caller_is_child:
        assert data["state"] == "opened", data
        assert captured["body"].parent_session_id is None
    else:
        assert data["state"] == "refused"
        assert data["reason"] == "is_subagent"
        assert "final output" in data["message"]
        assert captured == {}


@pytest.mark.asyncio
async def test_sender_without_owner_refused(open_env: dict[str, Any]) -> None:
    """A sender with no owner grant is not the same owner."""
    env = open_env
    token = secrets.token_hex(16)
    orphan = env["conversations"].create_conversation(
        agent_id=env["agent_id"],
        title="orphan",
        runner_id=token_bound_runner_id(token),
    )
    async with await _client(env) as client:
        data = await _post(client, orphan.id, token)
    assert data["state"] == "refused"
    assert data["reason"] == "not_same_owner"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project", "reason"),
    [("missing", "project_not_found"), ("Other", "project_ambiguous")],
)
async def test_project_resolution_refusals(
    open_env: dict[str, Any], project: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown or ambiguous project is ``needs_input`` with candidates."""
    env = open_env
    if reason == "project_ambiguous":
        from dataclasses import replace

        # Case-insensitive databases cannot persist this pair. Supply both
        # names at the listing boundary to exercise the resolver on every DB.
        first = env["projects"].create(uuid.uuid4().hex, "Other", ALICE, {})
        second = replace(first, id=uuid.uuid4().hex, name="other")
        list_projects = env["projects"].list

        def ambiguous_projects(**kwargs):
            return [*list_projects(**kwargs), second]

        monkeypatch.setattr(env["projects"], "list", ambiguous_projects)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], project=project)
    assert data["state"] == "needs_input"
    assert data["reason"] == reason
    assert data["candidates"]
    if reason == "project_ambiguous":
        assert {candidate["name"] for candidate in data["candidates"]} == {"Other", "other"}


@pytest.mark.asyncio
async def test_host_not_found_lists_rooted_hosts(open_env: dict[str, Any]) -> None:
    """An unknown host is refused with the hosts that have a root."""
    env = open_env
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], host="nope")
    assert data["state"] == "needs_input"
    assert data["reason"] == "host_not_found"
    assert data["candidates"] == [{"id": HOST_ID, "name": HOST_NAME}]


@pytest.mark.parametrize("by_id", [False, True])
async def test_archived_project_is_refused(open_env: dict[str, Any], by_id: bool) -> None:
    env = open_env
    project = env["projects"].list(user_id=ALICE)[0]
    env["projects"].begin_archive_op(project.id, user_id=ALICE, kind="archive")
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            project=project.id if by_id else project.name,
        )
    assert data["state"] == "refused"
    assert data["reason"] == "project_archived"
    assert project.name in data["message"]


@pytest.mark.asyncio
async def test_known_host_without_root_refused(open_env: dict[str, Any]) -> None:
    """A host the project has no directory on is ``no_root``."""
    env = open_env
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], host=HOST2_NAME)
    assert data["state"] == "needs_input"
    assert data["reason"] == "no_root"


@pytest.mark.asyncio
async def test_from_ref_requires_a_project_entry(open_env: dict[str, Any]) -> None:
    """A config-only root cannot host a branch worktree."""
    env = open_env
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
    assert data["state"] == "needs_input"
    assert data["reason"] == "no_entry_for_worktree"


@pytest.mark.asyncio
async def test_agent_not_found(open_env: dict[str, Any]) -> None:
    """An unknown agent is ``needs_input/agent_not_found``."""
    env = open_env
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], agent="nope")
    assert data["state"] == "needs_input"
    assert data["reason"] == "agent_not_found"


@pytest.mark.asyncio
async def test_read_shared_session_agent_of_another_owner_refused(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """READ sharing a session-scoped agent is not ownership."""
    env = open_env
    shared_agent_id = generate_agent_id()
    bob_conv = env["conversations"].create_conversation(
        agent_id=env["agent_id"], title="bob", runner_id=token_bound_runner_id("bob")
    )
    env["permissions"].grant(BOB, bob_conv.id, LEVEL_OWNER)
    env["permissions"].grant(ALICE, bob_conv.id, LEVEL_READ)
    shared_agent = Agent(
        id=shared_agent_id,
        created_at=1,
        name="shared-agent",
        bundle_location="test:///shared",
        session_id=bob_conv.id,
    )
    real_get = env["agents"].get
    monkeypatch.setattr(
        env["agents"],
        "get",
        lambda aid: shared_agent if aid == shared_agent_id else real_get(aid),
    )
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], agent=shared_agent_id)
    assert data["state"] == "needs_input"
    assert data["reason"] == "agent_not_found"


def _patch_worktrees(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]] | None = None,
    error: Exception | None = None,
) -> list[str]:
    """Stub the host worktree listing and record the requested repo paths."""
    seen: list[str] = []

    async def _list(*, host_registry: Any, host_conn: Any, repo_path: str) -> Any:
        seen.append(repo_path)
        if error is not None:
            raise error
        return rows if rows is not None else []

    monkeypatch.setattr(routes_open, "list_worktrees_on_host", _list)
    return seen


def _holder(env: dict[str, Any], title: str, **overrides: Any) -> Any:
    """Create one live top-level session in the project root."""
    conv = env["conversations"].create_conversation(
        agent_id=env["agent_id"],
        title=title,
        host_id=HOST_ID,
        workspace="/repo",
        runner_id=token_bound_runner_id(secrets.token_hex(16)),
        **overrides,
    )
    env["permissions"].grant(ALICE, conv.id, LEVEL_OWNER)
    return conv


@pytest.mark.asyncio
async def test_occupied_root_opens_and_lists_shared_with(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared root opens; ``shared_with`` lists the live holder only."""
    env = open_env
    live = _holder(env, "live-holder")
    archived = _holder(env, "archived-holder")
    env["conversations"].update_conversation(archived.id, archived=True)
    closed = _holder(env, "closed-holder")
    env["conversations"].set_labels(closed.id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    side = _holder(env, "side-chat")
    env["conversations"].set_labels(side.id, {SIDE_CHAT_LABEL_KEY: "true"})
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"])
    assert data["state"] == "opened"
    assert data["shared_with"] == [{"id": live.id, "name": "live-holder"}]
    assert "shared_with_total" not in data
    assert captured["body"].git is None


@pytest.mark.asyncio
async def test_shared_with_caps_at_ten_with_total(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """More than ten holders cap ``shared_with`` and report the full count."""
    env = open_env
    holders = [_holder(env, f"holder-{index}") for index in range(12)]
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"])
    assert data["state"] == "opened"
    assert len(data["shared_with"]) == 10
    assert data["shared_with_total"] == len(holders)
    assert data["session_id"] not in {item["id"] for item in data["shared_with"]}


@pytest.mark.asyncio
async def test_two_concurrent_root_opens_both_succeed(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two root opens in flight at once both create their sessions."""
    env = open_env
    gate, captured = _patch_create_gated(env, monkeypatch)
    async with await _client(env) as client:
        first = asyncio.create_task(
            client.post(
                f"/v1/sessions/{env['sender'].id}/open",
                json=_body(),
                headers=_headers(env["sender_token"]),
            )
        )
        assert await _wait_for(lambda: captured["calls"] == 1)
        second = await asyncio.wait_for(
            _post(client, env["sender"].id, env["sender_token"]), timeout=5
        )
        gate.set()
        response = await first
    assert response.status_code == 200
    assert response.json()["state"] == "opened"
    assert second["state"] == "opened"
    assert second["session_id"] != response.json()["session_id"]


@pytest.mark.asyncio
async def test_shared_with_omitted_for_a_new_branch_worktree(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A from_ref/branch open cuts a fresh worktree, so nothing is shared."""
    env = open_env
    _holder(env, "root-holder")
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
    assert data["state"] == "opened"
    assert data["shared_with"] == []
    assert "shared_with_total" not in data


@pytest.mark.asyncio
@pytest.mark.parametrize("from_ref", ["", "   "])
async def test_blank_from_ref_opens_plain(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, from_ref: str
) -> None:
    """A blank ``from_ref`` is no ref: a plain root open with no worktree."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], from_ref=from_ref)
    assert data["state"] == "opened"
    assert captured["body"].git is None
    assert captured["body"].workspace == "/repo"


@pytest.mark.asyncio
async def test_failed_create_does_not_block_a_later_open(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A create that raises before writing a row frees the root and drops the grant."""
    env = open_env
    captured = _patch_create(env, monkeypatch, error=Exception("boom"))
    async with await _client(env) as client:
        failed = await _post(client, env["sender"].id, env["sender_token"])
        assert failed["state"] == "failed"
        assert failed["reason"] == "create_failed"
        sid = captured["kwargs"]["conversation_id"]
        assert env["conversations"].get_conversation(sid) is None
        assert env["permissions"].get(ALICE, sid) is None
        _patch_create(env, monkeypatch)
        opened = await _post(client, env["sender"].id, env["sender_token"])
    assert opened["state"] == "opened"


@pytest.mark.asyncio
async def test_failed_create_after_row_keeps_the_session_owned(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A create that fails after persisting leaves the row owned."""
    env = open_env
    captured = _patch_create(env, monkeypatch, error=Exception("boom"), persist_before_error=True)
    async with await _client(env) as client:
        failed = await _post(client, env["sender"].id, env["sender_token"])
        assert failed["state"] == "failed"
        assert failed["reason"] == "create_failed"
        sid = captured["kwargs"]["conversation_id"]
        assert env["conversations"].get_conversation(sid) is not None
        assert env["permissions"].get(ALICE, sid) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code", ["session_choice_ask", "agent_busy", "agent_exhausted", "agent_paused"]
)
@pytest.mark.parametrize("persist_before_error", [False, True])
async def test_session_choice_rejection_preserves_detail_and_only_cleans_up_orphans(
    open_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    persist_before_error: bool,
) -> None:
    env = open_env
    detail = {"code": code, "message": "Session choice rejected this request"}
    captured = _patch_create(
        env,
        monkeypatch,
        error=HTTPException(status_code=409, detail=detail),
        persist_before_error=persist_before_error,
    )
    async with await _client(env) as client:
        rejected = await _post(client, env["sender"].id, env["sender_token"])
    assert rejected == {"error": code, **detail}
    sid = captured["kwargs"]["conversation_id"]
    assert (env["conversations"].get_conversation(sid) is not None) == persist_before_error
    assert (env["permissions"].get(ALICE, sid) is not None) == persist_before_error


@pytest.mark.asyncio
async def test_pending_fire_into_an_occupied_root_opens(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting root open fires even though a session took the directory."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    sid = waiting["session_id"]
    _holder(env, "holder")
    env["online"]["on"] = True
    env["app"].state.pending_session_opens.trigger(0, HOST_ID)
    assert await _wait_for(lambda: len(lines) == 1)
    assert lines == [f"[System: session {sid} opened on host {HOST_NAME}]"]


@pytest.mark.asyncio
async def test_rate_limits_the_eleventh_open(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The open past the window's count is refused with the setting text."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        for _ in range(10):
            data = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
            assert data["state"] == "opened"
        refused = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
    assert refused["state"] == "refused"
    assert refused["reason"] == "open_rate"
    assert refused["message"] == (
        "Opening sessions too fast (setting: 10 per 1 minute; Settings > Session collaboration)"
    )


@pytest.mark.asyncio
async def test_changed_open_rate_setting_is_honoured(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A smaller setting refuses sooner and a larger one admits again."""
    env = open_env
    prefs = _FakePreferences({"openRateCount": 2})
    env["app"].state.user_preferences_store = prefs
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        for _ in range(2):
            data = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
            assert data["state"] == "opened"
        refused = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
        assert refused["reason"] == "open_rate"
        assert "setting: 2 per 1 minute" in refused["message"]
        prefs._settings = {"openRateCount": 10}
        admitted = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
    assert admitted["state"] == "opened"


@pytest.mark.asyncio
async def test_host_offline_refused_without_wait(open_env: dict[str, Any]) -> None:
    """An offline host without ``wait_for_host`` is refused."""
    env = open_env
    env["online"]["on"] = False
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"])
    assert data["state"] == "refused"
    assert data["reason"] == "host_offline"
    assert "wait_for_host" in data["message"]


@pytest.mark.asyncio
async def test_open_creates_top_level_owned_session(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An immediate open creates a top-level session owned by the sender's user."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], title="opened here")
    assert data["state"] == "opened"
    assert data["project"] == "Target"
    assert data["host_id"] == HOST_ID
    assert data["host"] == HOST_NAME
    assert data["agent"] == "test-agent"
    assert data["workspace"] == "/repo"
    assert data["first_message"] is None
    sid = data["session_id"]
    conv = env["conversations"].get_conversation(sid)
    assert conv is not None and conv.parent_conversation_id is None
    assert conv.host_id == HOST_ID
    assert conv.workspace == "/repo"
    grants, _ = env["permissions"].list_for_session(sid, limit=100)
    assert any(g.user_id == ALICE and g.level >= LEVEL_OWNER for g in grants)
    assert captured["kwargs"]["calling_path_label"] == "sys_session_open"
    assert captured["kwargs"]["user_id"] == ALICE


@pytest.mark.asyncio
async def test_plain_open_leaves_model_effort_and_git_for_defaults(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain open omits model / effort / git so project defaults can fill them."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"])
    assert data["state"] == "opened"
    body = captured["body"]
    assert "model_override" not in body.model_fields_set
    assert "reasoning_effort" not in body.model_fields_set
    assert "git" not in body.model_fields_set


@pytest.mark.asyncio
async def test_open_model_and_effort_stay_explicit(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open that names model / effort keeps them explicit on the create body."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            model="databricks-claude-sonnet-4-6",
            reasoning_effort="high",
            speed="fast",
        )
    assert data["state"] == "opened"
    body = captured["body"]
    assert body.model_fields_set >= {"model_override", "reasoning_effort"}
    assert body.model_override == "databricks-claude-sonnet-4-6"
    assert body.reasoning_effort == "high"
    assert body.labels["omnigent.speed_tier"] == "fast"


@pytest.mark.asyncio
async def test_open_null_model_and_effort_are_omitted_like_the_runner(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit JSON null falls through to defaults, matching sys_session_create."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            model=None,
            reasoning_effort=None,
        )
    assert data["state"] == "opened"
    body = captured["body"]
    assert "model_override" not in body.model_fields_set
    assert "reasoning_effort" not in body.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_plain_open_body_lets_project_calling_defaults_fill(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    """The captured plain-open body resolves model / effort from the project row."""
    env = open_env
    native_agent_id = generate_agent_id()
    native_agent = native_coding_agent_for_harness(harness)
    assert native_agent is not None
    env["agents"].create(native_agent_id, native_agent.agent_name, "test:///bundle")
    modes = {
        "model": "project-model",
        "effort": "high",
        "permission": "plan" if harness == "claude-native" else "approve-for-me",
    }
    modes["speed"] = "fast"
    config = dict(env["project"].config)
    config["calling_defaults"] = {
        HOST_ID: {"agent_id": native_agent_id, "harnesses": {native_agent.harness: modes}}
    }
    env["projects"].update(env["project"].id, user_id=ALICE, config=config)
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client, env["sender"].id, env["sender_token"], agent=native_agent.agent_name
        )
    assert data["state"] == "opened"
    state = SimpleNamespace(
        host_store=None,
        agent_store=env["agents"],
        agent_cache=None,
        user_preferences_store=None,
        host_model_catalog_cache_store=None,
    )
    resolved = await resolve_project_session_create(
        body=captured["body"],
        user_id=ALICE,
        project_store=env["projects"],
        binding_store=env["bindings_store"],
        request=SimpleNamespace(app=SimpleNamespace(state=state)),
        apply_calling_defaults=True,
    )
    assert resolved.body.model_override == "project-model"
    assert resolved.body.reasoning_effort == "high"

    assert resolved.permission == modes["permission"]
    assert resolved.speed == modes.get("speed")


@pytest.mark.asyncio
async def test_from_ref_creates_a_branch_worktree(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``from_ref`` rides ``SessionGitOptions`` with the generated branch."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], from_ref="release/1.2")
    assert data["state"] == "opened"
    git = captured["body"].git
    assert git is not None
    assert git.branch_name == f"open-{data['session_id'][:8]}"
    assert git.base_branch == "release/1.2"
    assert git.existing_worktree is False


@pytest.mark.asyncio
async def test_create_failure_surfaces_branch_exists(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing branch is reported as ``failed/branch_exists``."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    _patch_create(env, monkeypatch, error=Exception("branch already exists"))
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], from_ref="main")
    assert data["state"] == "failed"
    assert data["reason"] == "branch_exists"


@pytest.mark.asyncio
async def test_workspace_joins_a_listed_worktree(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace matching a listed worktree binds with its branch."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    captured = _patch_create(env, monkeypatch)
    seen = _patch_worktrees(
        monkeypatch,
        rows=[
            {
                "path": "/repo/.worktrees/task",
                "branch": "task/fix",
                "is_main": False,
                "detached": False,
            },
            {"path": "/repo", "branch": "main", "is_main": True, "detached": False},
        ],
    )
    async with await _client(env) as client:
        data = await _post(
            client, env["sender"].id, env["sender_token"], workspace="/repo/.worktrees/task"
        )
    assert data["state"] == "opened"
    assert seen == ["/repo"]
    body = captured["body"]
    assert body.workspace == "/repo/.worktrees/task"
    assert body.git is not None
    assert body.git.branch_name == "task/fix"
    assert body.git.existing_worktree is True
    assert data["shared_with"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [
        [{"path": "/repo/.worktrees/other", "branch": "other", "is_main": False}],
        [{"path": "/repo/sub", "branch": "", "is_main": False, "detached": True}],
    ],
    ids=["no-matching-path", "detached-head"],
)
async def test_workspace_not_a_worktree_places_plainly(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> None:
    """A subdirectory or detached worktree gets no git options."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    _patch_worktrees(monkeypatch, rows=rows)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], workspace="/repo/sub")
    assert data["state"] == "opened"
    assert captured["body"].workspace == "/repo/sub"
    assert captured["body"].git is None


@pytest.mark.asyncio
async def test_workspace_listing_failure_places_plainly(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host listing failure falls back to plain placement, never a refusal."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    _patch_worktrees(monkeypatch, error=WorktreeProxyError("listing failed"))
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], workspace="/repo/sub")
    assert data["state"] == "opened"
    assert captured["body"].workspace == "/repo/sub"
    assert captured["body"].git is None


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", ["/elsewhere", "relative/dir"])
async def test_workspace_outside_the_project_refused(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    """A workspace outside (or not inside) the root is a needs_input problem."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], workspace=workspace)
    assert data["state"] == "needs_input"
    assert data["reason"] == "workspace_outside_project"
    assert "body" not in captured, "a placement refusal must not create a session"


@pytest.mark.asyncio
async def test_workspace_dotdot_traversal_refused(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace that only escapes the root after lexical normalisation is refused."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client, env["sender"].id, env["sender_token"], workspace="/repo/../outside"
        )
    assert data["state"] == "needs_input"
    assert data["reason"] == "workspace_outside_project"
    assert "body" not in captured, "a placement refusal must not create a session"


@pytest.mark.asyncio
async def test_workspace_dotdot_segments_normalised(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-root workspace reaches create and worktree matching without ``..``."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    seen = _patch_worktrees(
        monkeypatch,
        rows=[
            {"path": "/repo/task", "branch": "task/fix", "is_main": False, "detached": False},
        ],
    )
    async with await _client(env) as client:
        data = await _post(
            client, env["sender"].id, env["sender_token"], workspace="/repo/sub/../task"
        )
    assert data["state"] == "opened"
    assert seen == ["/repo"]
    assert captured["body"].workspace == "/repo/task"
    assert captured["body"].git is not None
    assert captured["body"].git.branch_name == "task/fix"


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", ["/opt/work", "/opt/work/sub"])
async def test_trailing_slash_root_contains_itself_and_subdirs(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, workspace: str
) -> None:
    """A root with a trailing slash still accepts the root and its subdirectories."""
    env = open_env
    env["projects"].create(
        uuid.uuid4().hex,
        "Trailing",
        ALICE,
        {"host_id": HOST_ID, "workspace": "/opt/work/"},
    )
    captured = _patch_create(env, monkeypatch)
    _patch_worktrees(monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            project="Trailing",
            workspace=workspace,
        )
    assert data["state"] == "opened"
    assert captured["body"].workspace == workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("companion", [{"branch": "task/fix"}, {"from_ref": "main"}])
async def test_workspace_with_a_branch_refused(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, companion: dict[str, Any]
) -> None:
    """workspace and branch/from_ref are exclusive directions."""
    env = open_env
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client, env["sender"].id, env["sender_token"], workspace="/repo/sub", **companion
        )
    assert data["state"] == "needs_input"
    assert data["reason"] == "workspace_with_branch"
    assert "workspace joins an existing directory" in data["message"]
    assert "body" not in captured


@pytest.mark.asyncio
async def test_branch_alone_cuts_a_new_branch_worktree(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """branch alone rides SessionGitOptions with no base."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], branch="task/fix")
    assert data["state"] == "opened"
    git = captured["body"].git
    assert git is not None
    assert git.branch_name == "task/fix"
    assert git.base_branch is None
    assert git.existing_worktree is False


@pytest.mark.asyncio
async def test_branch_alone_uses_the_code_repository_default_base(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new branch with no from_ref forks from the code repo's default branch."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    env["repository_store"].apply_repository(
        project_id=env["project"].id,
        name="root",
        remote_url="https://example.com/org/repo.git",
        default_branch="release",
        role="code",
    )
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], branch="task/fix")
    assert data["state"] == "opened"
    git = captured["body"].git
    assert git is not None
    assert git.branch_name == "task/fix"
    assert git.base_branch == "release"


@pytest.mark.asyncio
async def test_branch_with_from_ref_beats_the_code_repository_base(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit from_ref wins over the code repository default branch."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    env["repository_store"].apply_repository(
        project_id=env["project"].id,
        name="root",
        remote_url="https://example.com/org/repo.git",
        default_branch="release",
        role="code",
    )
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            branch="task/fix",
            from_ref="topic/base",
        )
    assert data["state"] == "opened"
    git = captured["body"].git
    assert git is not None
    assert git.base_branch == "topic/base"


@pytest.mark.asyncio
async def test_branch_with_from_ref_uses_it_as_the_base(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """branch + from_ref branches the new branch from that ref."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            branch="task/fix",
            from_ref="release/1.2",
        )
    assert data["state"] == "opened"
    git = captured["body"].git
    assert git is not None
    assert git.branch_name == "task/fix"
    assert git.base_branch == "release/1.2"


@pytest.mark.asyncio
async def test_branch_on_a_binding_only_root_needs_an_entry(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binding-supplied root cannot cut a worktree without an entry."""
    env = open_env
    binding = ProjectHostBinding(
        "b1", env["project"].id, HOST_ID, "primary", "repo", "/bound", 1, 1, is_primary=True
    )

    async def _bindings(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [binding]

    monkeypatch.setattr(routes_open, "load_bindings", _bindings)
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], branch="task/fix")
    assert data["state"] == "needs_input"
    assert data["reason"] == "no_entry_for_worktree"


@pytest.mark.asyncio
async def test_branch_exists_reason_and_join_hint(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing branch is reported with the workspace join hint."""
    env = open_env
    env["bindings_store"].put_entry(env["project"].id, HOST_ID, "/repo")
    _patch_create(env, monkeypatch, error=Exception("branch already exists"))
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], branch="task/fix")
    assert data["state"] == "failed"
    assert data["reason"] == "branch_exists"
    assert "pass workspace=" in data["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_first_message_is_a_peer_send(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    """The first message uses the peer contract."""
    env = open_env
    commit = AsyncMock(return_value=None)
    _patch_create(env, monkeypatch, after_seed=commit)
    calls: list[dict[str, Any]] = []

    async def send(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        commit.assert_not_awaited()
        return {
            "disposition": "delivered" if accepted else "refused",
            "peer_id": kwargs["peer_id"] if accepted else None,
            "reason": None,
        }

    monkeypatch.setattr(env["peer"], "send", send)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], message="please review")
    assert commit.await_count == int(accepted)
    assert data["first_message"] == {
        "disposition": "delivered" if accepted else "refused",
        "reason": None,
    }
    assert len(calls) == 1
    call = calls[0]
    assert call["receiver_id"] == data["session_id"]
    assert call["text"] == "please review"
    assert call["correlation_id"] == data["session_id"]
    assert call["require_init_success"] is True
    assert call["acting_user_id"] == ALICE


@pytest.mark.asyncio
async def test_waiting_open_fires_on_host_trigger(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting open fires when the host connects and posts one line."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    assert waiting["state"] == "waiting_for_host"
    sid = waiting["session_id"]
    env["online"]["on"] = True
    env["app"].state.pending_session_opens.trigger(0, HOST_ID)
    assert await _wait_for(lambda: len(lines) == 1)
    assert lines == [f"[System: session {sid} opened on host {HOST_NAME}]"]


@pytest.mark.asyncio
async def test_fire_revalidates_session_agent_ownership(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending open refuses when its agent becomes another owner's."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    sid = waiting["session_id"]

    # The agent was a template at registration; by fire time it is a
    # session-scoped agent owned by Bob (Alice has only READ sharing).
    shared_agent_id = generate_agent_id()
    bob_conv = env["conversations"].create_conversation(
        agent_id=env["agent_id"], title="bob", runner_id=token_bound_runner_id("bob")
    )
    env["permissions"].grant(BOB, bob_conv.id, LEVEL_OWNER)
    env["permissions"].grant(ALICE, bob_conv.id, LEVEL_READ)
    shared_agent = Agent(
        id=shared_agent_id,
        created_at=1,
        name="shared-agent",
        bundle_location="test:///shared",
        session_id=bob_conv.id,
    )
    real_get = env["agents"].get
    monkeypatch.setattr(
        env["agents"],
        "get",
        lambda aid: shared_agent if aid == shared_agent_id else real_get(aid),
    )
    pending = env["app"].state.pending_session_opens
    if pending._store is not None:
        pending._store.transition(
            0, ALICE, sid, expected="waiting", updates={"agent_id": shared_agent_id}
        )
    else:
        pending._entries[sid].agent_id = shared_agent_id

    env["online"]["on"] = True
    pending.trigger(0, HOST_ID)
    assert await _wait_for(lambda: len(lines) == 1)
    assert lines == [
        f"[System: session {sid} could not open on host {HOST_NAME}: agent_not_found]"
    ]


@pytest.mark.asyncio
async def test_waiting_open_expires_with_a_line(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unconnected host expires the entry and posts the expired line."""
    env = open_env
    env["app"].state.user_preferences_store = _FakePreferences({"undeliveredTtlSeconds": 1})
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    sid = waiting["session_id"]
    assert await _wait_for(lambda: len(lines) == 1, timeout=4.0)
    assert lines == [
        f"[System: session {sid} on host {HOST_NAME} expired: the host stayed offline]"
    ]


@pytest.mark.asyncio
async def test_fire_and_expire_race_runs_once(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fire and expiry claim the entry by pop: exactly one outcome line."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    sid = waiting["session_id"]
    pending = env["app"].state.pending_session_opens
    env["online"]["on"] = True
    pending.trigger(0, HOST_ID)
    pending._expire(sid)
    await asyncio.sleep(0.2)
    assert len(lines) == 1


@pytest.mark.asyncio
async def test_fire_revalidates_the_host(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fire while the host is still offline reports the failed re-check."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    sid = waiting["session_id"]
    pending = env["app"].state.pending_session_opens
    pending.trigger(0, HOST_ID)
    if pending._store is not None:
        assert await _wait_for(
            lambda: (
                (rec := pending._store.get(0, ALICE, sid)) is not None
                and rec.state == "waiting"
                and rec.attempts == 1
                and rec.last_reason == "host_offline"
            )
        )
        assert lines == []
        await pending.shutdown()
    else:
        assert await _wait_for(lambda: len(lines) == 1)
        assert lines == [
            f"[System: session {sid} could not open on host {HOST_NAME}: host_offline]"
        ]


@pytest.mark.asyncio
async def test_master_switch_off_refuses_open(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the owner's collaboration switch off the route refuses; on admits."""
    env = open_env
    _patch_create(env, monkeypatch)
    env["app"].state.user_preferences_store = _FakePreferences({"enabled": False})
    async with await _client(env) as client:
        refused = await _post(client, env["sender"].id, env["sender_token"])
        assert refused["state"] == "refused"
        assert refused["reason"] == "collab_disabled"
        env["app"].state.user_preferences_store = _FakePreferences({"enabled": True})
        opened = await _post(client, env["sender"].id, env["sender_token"])
    assert opened["state"] == "opened"


@pytest.mark.asyncio
async def test_open_j1_uses_project_host_default_and_maps_blocked_409(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scenarios 22 & 29: J1 allows no-agent open with project default; blocked maps to refused."""
    from omnigent.errors import ErrorCode, OmnigentError

    env = open_env
    orig_config = dict(env["project"].config)
    # Scenario 22: no agent, session choice off, host default present → opens with agent_id omitted
    config = {**orig_config, "calling_defaults": {HOST_ID: {"agent_id": env["agent_id"]}}}
    env["projects"].update(env["project"].id, user_id=ALICE, config=config)
    captured = _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        opened = await _post(client, env["sender"].id, env["sender_token"], agent=None)
    assert opened["state"] == "opened", opened
    assert "agent_id" not in captured["body"].model_fields_set

    # Scenario 22: without host default or legacy agent, and session choice off → needs_input
    no_default_config = {k: v for k, v in orig_config.items() if k != "agent_id"}
    env["projects"].update(env["project"].id, user_id=ALICE, config=no_default_config)
    async with await _client(env) as client:
        missing = await _post(client, env["sender"].id, env["sender_token"], agent=None)
    assert missing["state"] == "needs_input"

    # Scenario 29: blocked agent error from funnel → refused with agent_blocked_for_project
    _patch_create(
        env,
        monkeypatch,
        error=OmnigentError(
            "Agent is blocked for this project on this host.",
            code=ErrorCode.AGENT_BLOCKED_FOR_PROJECT,
        ),
    )
    async with await _client(env) as client:
        refused = await _post(client, env["sender"].id, env["sender_token"])
    assert refused["state"] == "refused"
    assert refused["reason"] == "agent_blocked_for_project"
    assert "blocked" in refused["message"].lower()


@pytest.mark.asyncio
async def test_f2_open_receipt_exposes_startup_host_load_paused_and_choice_source(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open receipt exposes startup, host_load, paused, choice_source; Coordinate held."""
    from omnigent.host.load_level import FACTORY_LINES

    env = open_env
    # Top-level strict Coordinate entry stays held on open.
    async with await _client(env) as client:
        held_resp = await client.post(
            f"/v1/sessions/{env['sender'].id}/open",
            json={**_body(), "require_work_type": True},
            headers=_headers(env["sender_token"]),
        )
    assert held_resp.status_code == 422, held_resp.text
    env["app"].state.system_status = SimpleNamespace(
        host_load=lambda _ws, _hid: {
            "level": "normal",
            "load_per_core": 0.4,
            "lines": {"heavy": FACTORY_LINES.heavy, "new_session": FACTORY_LINES.new_session},
        }
    )

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        body = args[3]
        sid = kwargs["conversation_id"]
        conv = env["conversations"].create_conversation(
            conversation_id=sid,
            agent_id=env["agent_id"],
            title=body.title or "opened",
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=body.project_id,
            runner_id=token_bound_runner_id(secrets.token_hex(16)),
        )
        resp = SessionResponse(
            id=sid,
            agent_id=env["agent_id"],
            agent_name="test-agent",
            status="idle",
            created_at=int(time.time()),
            title=conv.title,
            host_id=conv.host_id,
            workspace=conv.workspace,
            project_id=conv.project_id,
            session_choice={
                "outcome": "pick",
                "work_type": "review",
                "paused": [{"scope": "pool", "pool": "paused-pool"}],
            },
            startup={"status": "queued", "reason": "host_load", "host_id": HOST_ID},
            startup_hold={"reason": "host_load", "host_id": HOST_ID, "since": 1},
        )
        return resp, conv, body

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", fake_create)

    async def fake_send(**_kwargs: Any) -> dict[str, Any]:
        return {"disposition": "delivered", "reason": None}

    monkeypatch.setattr(env["peer"], "send", fake_send)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], agent=None, message="go")
    assert data["state"] == "opened"
    assert data["choice_source"] == "session_choice"
    assert data["host_load"]["level"] == "normal"
    assert data["host_load"]["host_id"] == HOST_ID
    assert data["startup"] == {"status": "queued", "reason": "host_load", "host_id": HOST_ID}
    assert data["startup_hold"] == {"reason": "host_load", "host_id": HOST_ID, "since": 1}
    assert data["paused"] == [{"scope": "pool", "pool": "paused-pool"}]
    assert data["first_message"] == {"disposition": "delivered", "reason": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "detail"),
    [
        ("agent_stopped", {"code": "agent_stopped", "reason": "Quota stop line"}),
        ("agent_reserved", {"code": "agent_reserved", "reason": "Quota reserve line"}),
        ("agent_excluded", {"code": "agent_excluded", "reason": "Excluded"}),
        (
            "agent_paused",
            {"code": "agent_paused", "paused": True, "reason": "Paused (maxRunning is 0)"},
        ),
        (
            "session_choice_ask",
            {
                "code": "session_choice_ask",
                "reason": "Paused (maxRunning is 0)",
                "skipped": [{"why": "paused", "link": {"agent": "a"}}],
            },
        ),
    ],
)
async def test_f2_open_choice_refusals_surface_stop_reserve_exclude_paused_without_handle(
    open_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    detail: dict[str, Any],
) -> None:
    """Choice refusals propagate structured error without creating a session."""
    env = open_env
    before = len(env["conversations"].list_conversations().data)
    _patch_create(env, monkeypatch, error=HTTPException(409, detail))
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"])
    assert data["error"] == code
    assert data["code"] == code
    assert "session_id" not in data
    if code in {"agent_paused", "session_choice_ask"}:
        assert data["paused"] is True
    assert len(env["conversations"].list_conversations().data) == before


@pytest.mark.asyncio
async def test_r1_f6_open_choice_refusal_keeps_state_reason_message_and_legacy_shape(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """New choice refusals keep state/reason/message; legacy F1 codes stay byte-for-byte."""
    env = open_env
    # F1 legacy paused detail without skipped keeps exact F1 {"error": code, **detail} shape.
    _patch_create(
        env,
        monkeypatch,
        error=HTTPException(409, {"code": "agent_paused", "message": "Paused on host"}),
    )
    async with await _client(env) as client:
        legacy_paused = await _post(client, env["sender"].id, env["sender_token"])
    assert legacy_paused == {
        "error": "agent_paused",
        "code": "agent_paused",
        "message": "Paused on host",
    }

    # F1 envelope comparison: fell through to _problem("failed", "create_failed", f"...: {exc}").
    err = HTTPException(
        409,
        {
            "code": "agent_stopped",
            "reason": "Quota stop threshold reached",
            "savedRevision": "rev-1",
        },
    )
    expected_f1_message = f"Could not open the session: {err}"
    _patch_create(env, monkeypatch, error=err)
    async with await _client(env) as client:
        stopped = await _post(client, env["sender"].id, env["sender_token"])
    assert stopped["state"] == "failed"
    assert stopped["reason"] == "create_failed"
    assert stopped["message"] == expected_f1_message
    assert stopped["error"] == "agent_stopped"
    assert stopped["code"] == "agent_stopped"
    assert stopped["savedRevision"] == "rev-1"
    assert stopped["choice_detail"]["reason"] == "Quota stop threshold reached"


@pytest.mark.asyncio
async def test_r1_f7_open_choice_source_reflects_effective_admission_not_ignored_hint(
    open_env: dict[str, Any], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignored agent hint under active choice reports project_default, never explicit_agent."""
    from types import SimpleNamespace

    from omnigent.calling_defaults import default_agent_for_host_or_legacy
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.routes import _session_create_validation
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    env = open_env
    default_agent_id = generate_agent_id()
    env["agents"].create(default_agent_id, "default-agent", "test:///default")
    hint_agent_id = generate_agent_id()
    env["agents"].create(hint_agent_id, "hint-agent", "test:///hint")

    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.replace_session_choice(
        ALICE,
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {HOST_ID: {"work": [[{"links": [{"agent": env["agent_id"]}]}]]}},
        },
        prefs.session_choice(ALICE)["revision"],
    )
    env["app"].state.user_preferences_store = prefs
    env["app"].state.project_store = env["projects"]
    env["app"].state.agent_store = env["agents"]
    env["app"].state.conversation_store = env["conversations"]
    env["app"].state.permission_store = env["permissions"]
    env["app"].state.child_cap_locks = ChildCapLocks()
    host_row = env["host_store"].get_host(HOST_ID)
    assert host_row is not None
    monkeypatch.setattr(host_row, "status", "online", raising=False)
    monkeypatch.setattr(host_row, "updated_at", int(time.time()), raising=False)
    monkeypatch.setattr(host_row, "configured_harnesses", None, raising=False)
    monkeypatch.setattr(
        env["host_registry"],
        "get",
        lambda hid: (
            SimpleNamespace(
                configured_harnesses=None,
                hello=SimpleNamespace(configured_harnesses=None, capabilities=()),
            )
            if hid == HOST_ID
            else None
        ),
    )
    from omnigent.spec.types import AgentSpec

    fake_spec = AgentSpec(spec_version=1)
    fake_cache = SimpleNamespace(load=lambda *_a, **_k: SimpleNamespace(spec=fake_spec))
    orig_create = routes_open._create_session_from_existing_agent

    async def create_with_cache(*args: Any, **kwargs: Any) -> Any:
        kwargs["agent_cache"] = fake_cache
        return await orig_create(*args, **kwargs)

    async def fake_validate_ws(*_args: Any, **kwargs: Any) -> str:
        return kwargs.get("workspace") or kwargs.get("path") or "/repo"

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", create_with_cache)
    monkeypatch.setattr(orchestration, "validate_workspace", fake_validate_ws)
    monkeypatch.setattr(
        _session_create_validation,
        "_canonical_workspace_or_invalid_input",
        fake_validate_ws,
    )
    monkeypatch.setattr(
        orchestration,
        "_create_resolved_harness",
        lambda *_a, **_k: "claude-sdk",
    )

    env["projects"].update(
        env["project"].id,
        user_id=ALICE,
        config={
            **env["project"].config,
            "calling_defaults": {HOST_ID: {"agent_id": default_agent_id}},
        },
    )
    assert (
        default_agent_for_host_or_legacy(
            env["projects"].get(env["project"].id, user_id=ALICE).config, HOST_ID
        )
        == default_agent_id
    )

    async def fake_runner_client(*_a: Any, **_k: Any) -> Any:
        return None

    monkeypatch.setattr(orchestration, "_get_runner_client", fake_runner_client)

    async with await _client(env) as client:
        resp = await client.post(
            f"/v1/sessions/{env['sender'].id}/open",
            headers={**_headers(env["sender_token"]), "x-omnigent-session-choice": "1"},
            json={"project": "Target", "host": HOST_NAME, "agent": "hint-agent"},
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["state"] == "opened", data
    assert data["agent"] == "default-agent"
    assert data["choice_source"] == "project_default"


@pytest.mark.asyncio
async def test_r1_f8_open_startup_receipt_strips_internal_ids(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open receipt projects public startup fields only and excludes id/attempt_id/input_id."""
    env = open_env

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        body = args[3]
        sid = kwargs["conversation_id"]
        conv = env["conversations"].create_conversation(
            conversation_id=sid,
            agent_id=env["agent_id"],
            title="opened",
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=body.project_id,
            runner_id=token_bound_runner_id(secrets.token_hex(16)),
        )
        resp = SessionResponse(
            id=sid,
            agent_id=env["agent_id"],
            agent_name="test-agent",
            status="idle",
            created_at=int(time.time()),
            startup={
                "id": "s_internal_id",
                "host_id": HOST_ID,
                "attempt_id": "a_internal_id",
                "input_id": "i_internal_id",
                "state": "verifying",
                "reason": "waiting_runtime",
                "elapsed_seconds": 2,
                "evidence": {
                    "runtime_ready": True,
                    "tools_ready": False,
                    "input_accepted": False,
                    "work_started": False,
                },
            },
            startup_hold={"reason": "host_load", "host_id": HOST_ID, "since": 1},
        )
        return resp, conv, body

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", fake_create)
    async with await _client(env) as client:
        data = await _post(client, env["sender"].id, env["sender_token"], agent=None)
    startup = data["startup"]
    assert "id" not in startup
    assert "attempt_id" not in startup
    assert "input_id" not in startup
    assert startup["state"] == "verifying"
    assert startup["reason"] == "waiting_runtime"
    assert startup["evidence"] == {
        "runtime_ready": True,
        "tools_ready": False,
        "input_accepted": False,
        "work_started": False,
    }
    assert data["startup_hold"] == {"reason": "host_load", "host_id": HOST_ID, "since": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["agent_stopped", "agent_reserved", "agent_excluded"])
async def test_r2_4_open_stop_reserve_exclude_match_f1_failed_envelope(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """stop/reserve/exclude preserve F1 state='failed', reason='create_failed', message."""
    env = open_env
    detail = {"code": code, "reason": f"Detail for {code}", "savedRevision": "rev-f1"}
    err = HTTPException(409, detail)
    expected_message = f"Could not open the session: {err}"
    _patch_create(env, monkeypatch, error=err)
    async with await _client(env) as client:
        out = await _post(client, env["sender"].id, env["sender_token"])
    assert out["state"] == "failed"
    assert out["reason"] == "create_failed"
    assert out["message"] == expected_message
    assert out["error"] == code
    assert out["code"] == code
    assert out["savedRevision"] == "rev-f1"
    assert out["choice_detail"] == detail


@pytest.mark.asyncio
async def test_r2_7_open_receipt_does_not_mutate_stale_host_load_or_enqueue_transition(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Open receipt reads host_load without expiring entry or queuing transitions."""
    from omnigent.host.frames import CAP_LOAD_LEVEL_V1, CAP_RESOURCE_SNAPSHOT
    from omnigent.server.system_status import SystemStatusHub

    env = open_env
    hub = SystemStatusHub(tmp_path / "sys-status", None)
    try:
        stale_ts = time.time() - 1000.0
        hub.host_changed(
            host_id=HOST_ID,
            workspace_id=0,
            owner=ALICE,
            name=HOST_NAME,
            conn_capabilities=[CAP_LOAD_LEVEL_V1, CAP_RESOURCE_SNAPSHOT],
            now=stale_ts,
        )
        entry = hub._entries[(0, HOST_ID)]
        entry.level = "normal"
        entry.reason = "below"
        entry.level_since = "2026-01-01T00:00:00+00:00"
        hub.drain_level_changes()
        env["app"].state.system_status = hub

        async def fake_create(*args: Any, **kwargs: Any) -> Any:
            body = args[3]
            sid = kwargs["conversation_id"]
            conv = env["conversations"].create_conversation(
                conversation_id=sid,
                agent_id=env["agent_id"],
                title="opened",
                host_id=body.host_id,
                workspace=body.workspace,
                project_id=body.project_id,
                runner_id=token_bound_runner_id(secrets.token_hex(16)),
            )
            resp = SessionResponse(
                id=sid,
                agent_id=env["agent_id"],
                agent_name="test-agent",
                status="idle",
                created_at=int(time.time()),
            )
            return resp, conv, body

        monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", fake_create)
        async with await _client(env) as client:
            out = await _post(client, env["sender"].id, env["sender_token"], agent=None)

        assert out["state"] == "opened"
        assert out["host_load"]["level"] == "unknown"
        assert entry.level == "normal"
        assert entry.reason == "below"
        assert entry.level_since == "2026-01-01T00:00:00+00:00"
        assert hub.drain_level_changes() == []
    finally:
        hub.close()


@pytest.mark.asyncio
async def test_pending_open_inspect_cancel_and_no_retry_on_quota_refusal(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Durable pending opens expose GET/cancel and terminate immediately on quota/route refusal."""
    env = open_env
    env["online"]["on"] = False
    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
        sid = waiting["session_id"]
        info = await client.get(
            f"/v1/sessions/{env['sender'].id}/open/{sid}",
            headers=_headers(env["sender_token"]),
        )
        assert info.status_code == 200, info.text
        assert info.json()["state"] == "waiting"
        pending_path = f"/v1/sessions/{env['sender'].id}/open/{sid}"
        for request, path in ((client.get, pending_path), (client.post, f"{pending_path}/cancel")):
            denied = await request(path, headers={"X-Forwarded-Email": BOB})
            assert denied.status_code == 403, denied.text

        cancelled = await client.post(
            f"/v1/sessions/{env['sender'].id}/open/{sid}/cancel",
            headers=_headers(env["sender_token"]),
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json() == {"cancelled": True, "state": "cancelled"}

        waiting_refused = await _post(
            client, env["sender"].id, env["sender_token"], wait_for_host=True
        )
        sid_refused = waiting_refused["session_id"]
        pending = env["app"].state.pending_session_opens
        open_entry = AsyncMock(
            return_value={"error": "agent_exhausted", "reason": "agent_exhausted"}
        )
        monkeypatch.setattr(pending, "_open_entry", open_entry)
        env["online"]["on"] = True
        pending.trigger(0, HOST_ID)
        assert await _wait_for(lambda: len(lines) == 1)
        assert "agent_exhausted" in lines[0]
        open_entry.assert_awaited_once()
        assert open_entry.await_args.args[0].sid == sid_refused
        final = pending._store.get(0, ALICE, sid_refused)
        assert final is not None and final.state == "failed" and final.attempts == 0
        assert final.body_json == ""
        cancelled_row = pending._store.get(0, ALICE, sid)
        assert cancelled_row is not None and cancelled_row.state == "cancelled"
        assert cancelled_row.body_json == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [False, True], ids=["archived", "restored"])
async def test_archive_discovery_can_miss_a_concurrent_registration_but_it_cannot_open(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, restored: bool
) -> None:
    env = open_env
    env["online"]["on"] = False
    pending = env["app"].state.pending_session_opens
    sender_id = env["sender"].id
    create = _patch_create(env, monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(env["peer"], "send", send)
    register = pending.register
    captured = {}

    async def archive_before_insert(entry, ttl_s):
        archived = env["conversations"].update_conversation(sender_id, archived=True)
        assert archived is not None and archived.archived
        assert await pending.cancel_for_sender(0, sender_id, archived.archive_revision) == 0
        if restored:
            env["conversations"].update_conversation(sender_id, archived=False)
        captured["sid"] = entry.sid
        return await register(entry, ttl_s)

    monkeypatch.setattr(pending, "register", archive_before_insert)
    async with await _client(env) as client:
        waiting = await _post(
            client, sender_id, env["sender_token"], wait_for_host=True, message="old request"
        )
    assert waiting.get("reason") == "sender_inactive", waiting
    sid = captured["sid"]
    cancelled = pending._store.get(0, ALICE, sid)
    assert cancelled is not None and cancelled.state == "cancelled" and cancelled.body_json == ""
    env["online"]["on"] = True
    pending.trigger(0, HOST_ID)
    await pending.shutdown()
    assert not create
    send.assert_not_awaited()
    assert env["conversations"].get_conversation(sid) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [False, True], ids=["archived", "restored"])
async def test_reconnect_cancels_wait_when_sender_archive_cleanup_was_missed(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, restored: bool
) -> None:
    env = open_env
    env["online"]["on"] = False
    pending = env["app"].state.pending_session_opens
    sender_id = env["sender"].id
    create = _patch_create(env, monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(env["peer"], "send", send)
    async with await _client(env) as client:
        waiting = await _post(
            client, sender_id, env["sender_token"], wait_for_host=True, message="old request"
        )
    assert waiting["state"] == "waiting_for_host"
    sid = waiting["session_id"]
    # Archive is durable but its separate pending-open cleanup did not run.
    env["conversations"].update_conversation(sender_id, archived=True)
    if restored:
        env["conversations"].update_conversation(sender_id, archived=False)
    env["online"]["on"] = True
    pending.trigger(0, HOST_ID)
    assert await _wait_for(
        lambda: pending._store.get(0, ALICE, sid).state in {"cancelled", "failed", "opened"}
    )
    await pending.shutdown()
    final = pending._store.get(0, ALICE, sid)
    assert final is not None and final.state == "cancelled" and final.body_json == ""
    assert not create
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_host_reconnect_recovers_expired_open_claim(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = open_env
    env["online"]["on"] = False
    pending = env["app"].state.pending_session_opens
    _patch_create(env, monkeypatch)
    open_entry = AsyncMock(wraps=pending._open_entry)
    monkeypatch.setattr(pending, "_open_entry", open_entry)
    send = AsyncMock(wraps=env["peer"].send)
    monkeypatch.setattr(env["peer"], "send", send)
    async with await _client(env) as client:
        waiting = await _post(
            client,
            env["sender"].id,
            env["sender_token"],
            wait_for_host=True,
            message="resume once",
        )
        assert waiting["state"] == "waiting_for_host"
        sid = waiting["session_id"]
        # Simulate a different server dying after claiming the row.
        assert (
            pending._store.transition(
                0,
                ALICE,
                sid,
                expected="waiting",
                updates={
                    "state": "opening",
                    "claim_id": "previous",
                    "claim_until": time.time() - 1,
                },
            )
            is not None
        )
        env["online"]["on"] = True
        pending.trigger(0, HOST_ID)
        pending.trigger(0, HOST_ID)
        assert await _wait_for(lambda: pending._store.get(0, ALICE, sid).state == "opened")
        await pending.shutdown()
        open_entry.assert_awaited_once()
        send.assert_awaited_once()
        assert env["conversations"].get_conversation(sid) is not None


@pytest.mark.asyncio
async def test_pending_open_register_then_recheck_and_state_aware_peer_dedup(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host coming online mid-insert triggers once; existing peer receipt prevents replay."""

    env = open_env
    env["online"]["on"] = False
    pending = env["app"].state.pending_session_opens
    real_register = pending.register

    async def flip_online_after_register(entry: Any, ttl_s: int) -> Any:
        outcome = await real_register(entry, ttl_s)
        env["online"]["on"] = True
        return outcome

    lines: list[str] = []

    async def notify_line(_sender_id: str, line: str) -> None:
        lines.append(line)

    monkeypatch.setattr(pending, "register", flip_online_after_register)
    monkeypatch.setattr(env["app"].state.peer_sweeper, "notify_line", notify_line)
    _patch_create(env, monkeypatch)
    async with await _client(env) as client:
        waiting = await _post(client, env["sender"].id, env["sender_token"], wait_for_host=True)
    assert waiting["state"] == "waiting_for_host"
    assert await _wait_for(lambda: len(lines) == 1)

    # State-aware peer receipt dedup: delivered skips peer.send completely.
    existing_sid = uuid.uuid4().hex
    env["conversations"].create_conversation(
        conversation_id=existing_sid,
        agent_id=env["agent_id"],
        title="existing",
        host_id=HOST_ID,
        workspace="/repo",
        project_id=env["project"].id,
    )
    env["permissions"].grant(ALICE, existing_sid, LEVEL_OWNER)
    from omnigent.entities import SessionPeerMessage

    now = int(time.time())
    env["peers"].create(
        SessionPeerMessage(
            id=uuid.uuid4().hex,
            sender_session_id=env["sender"].id,
            receiver_session_id=existing_sid,
            ref=existing_sid,
            text="hi",
            state="delivered",
            created_at=now,
            expires_at=now + 3600,
        )
    )
    created_pm = env["peers"].find_sent(env["sender"].id, existing_sid, existing_sid, 0)
    assert created_pm is not None
    assert created_pm.state == "delivered"
    peer_send_spy = AsyncMock()
    monkeypatch.setattr(env["peer"], "send", peer_send_spy)
    entry = routes_open._PendingOpen(
        sid=existing_sid,
        owner=ALICE,
        create_user_id=ALICE,
        sender_id=env["sender"].id,
        host_id=HOST_ID,
        host_name=HOST_NAME,
        project_id=env["project"].id,
        root_workspace="/repo",
        agent_id=env["agent_id"],
        body=routes_open.SessionOpenRequest(
            project="Target",
            host=HOST_NAME,
            agent=env["agent_id"],
            message="hi",
        ),
        created_at=int(time.time()),
        workspace_id=0,
    )
    result = await pending._open_entry(entry)
    assert result["state"] == "opened"
    assert result["first_message"]["disposition"] == "delivered"
    peer_send_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_session_surfaces_reasoning_effort_and_source(
    open_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = open_env

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        body = args[3]
        sid = kwargs["conversation_id"]
        conv = env["conversations"].create_conversation(
            conversation_id=sid,
            agent_id=env["agent_id"],
            title="opened",
            host_id=body.host_id,
            workspace=body.workspace,
            project_id=body.project_id,
            reasoning_effort="high",
            labels={"omnigent.effort_source": "link"},
        )
        resp = SessionResponse(
            id=sid,
            agent_id=env["agent_id"],
            agent_name="test-agent",
            status="idle",
            created_at=int(time.time()),
            reasoning_effort="high",
            reasoning_effort_source="link",
        )
        return resp, conv, body

    monkeypatch.setattr(routes_open, "_create_session_from_existing_agent", fake_create)
    async with await _client(env) as client:
        out = await _post(client, env["sender"].id, env["sender_token"], agent=None)

    assert out["state"] == "opened"
    assert out["reasoning_effort"] == "high"
    assert out["reasoning_effort_source"] == "link"
