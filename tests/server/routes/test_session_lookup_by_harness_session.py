"""``GET /v1/sessions/by-harness-session/{id}``: owner-scoped harness-id lookup.

An agent CLI rotates its own conversation id; the Omnigent session does not
move. Resolving a recorded (possibly old) harness id back to the session must
never name a session the caller cannot read — the answer for somebody else's
session is the same as for an id nobody recorded.
"""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.utils import generate_agent_id
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_OWNER = "owner@example.com"
_OTHER = "other@example.com"
_HEADERS_OWNER = {"X-Forwarded-Email": _OWNER, "X-Omnigent-Permission-Tiers": "1"}
_HEADERS_OTHER = {"X-Forwarded-Email": _OTHER, "X-Omnigent-Permission-Tiers": "1"}


@pytest_asyncio.fixture()
async def session_graph(db_uri: str, auth_app: FastAPI) -> dict[str, str]:
    """A leaf session under a parent, carrying an old harness conversation id."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="test-agent", bundle_location="test:///bundle")
    parent = conv_store.create_conversation(agent_id=agent_id, title="parent")
    child = conv_store.create_conversation(
        agent_id=agent_id, parent_conversation_id=parent.id, title="leaf"
    )
    conv_store.set_external_session_id(child.id, "68caaeac-old-antigravity-conversation")
    conv_store.record_acp_session_id(child.id, "vendor-acp-thread-old")
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.grant(_OWNER, parent.id, LEVEL_OWNER)
    permission_store.grant(_OWNER, child.id, LEVEL_OWNER)
    return {"parent": parent.id, "child": child.id}


async def test_an_old_harness_session_id_resolves_for_its_owner(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    auth_app: FastAPI,
) -> None:
    """The owner sees the session and its parent link."""
    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/68caaeac-old-antigravity-conversation",
        headers=_HEADERS_OWNER,
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()["data"]
    assert [row["id"] for row in rows] == [session_graph["child"]]
    assert rows[0]["parent_session_id"] == session_graph["parent"]


async def test_a_rotated_away_acp_thread_id_still_resolves(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    auth_app: FastAPI,
) -> None:
    """The pre-clear ACP id is in the history, not in the live label."""
    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/vendor-acp-thread-old", headers=_HEADERS_OWNER
    )
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()["data"]] == [session_graph["child"]]


async def test_another_users_session_is_not_named(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    auth_app: FastAPI,
) -> None:
    """An id the caller cannot read answers like an id nobody recorded."""
    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/68caaeac-old-antigravity-conversation",
        headers=_HEADERS_OTHER,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": [], "has_more": False}


async def test_an_unknown_id_is_an_empty_answer_not_an_error(
    auth_client: httpx.AsyncClient, session_graph: dict[str, str]
) -> None:
    """A miss is a normal empty page."""
    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/nobody-recorded-this", headers=_HEADERS_OWNER
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": [], "has_more": False}


async def test_a_caller_without_an_identity_is_refused(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the runtime demands an identity, this route demands one too.

    The shared test runtime runs single-user, where an absent header resolves
    to the local owner. Force the identity to be absent so the refusal path is
    the one under test.
    """
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._get_user_id",
        lambda _request, _provider: None,
    )
    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/68caaeac-old-antigravity-conversation"
    )
    assert resp.status_code in (401, 403), resp.text


async def test_two_sessions_sharing_an_id_are_an_empty_answer(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    db_uri: str,
) -> None:
    """One id on two rows is a collision, not a pick.

    The per-source store helpers each collapse a collision (earliest row, or
    ``None``); the route must instead see both, because either answer would name
    a session the id does not uniquely identify.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    twin = conv_store.create_conversation(title="twin")
    conv_store.record_acp_session_id(twin.id, "vendor-shared-thread")
    conv_store.record_acp_session_id(session_graph["child"], "vendor-shared-thread")

    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/vendor-shared-thread", headers=_HEADERS_OWNER
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"data": [], "has_more": False}


async def test_a_successor_the_caller_cannot_read_is_not_named(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    db_uri: str,
) -> None:
    """A handover target is a different session, so it needs its own access answer.

    Naming it here would turn the lookup into a way to discover that a session
    the caller cannot read exists.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    successor = conv_store.create_conversation(title="no access for you")
    conv_store.set_labels(session_graph["child"], {"omnigent.succeeded_by": successor.id})

    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/68caaeac-old-antigravity-conversation",
        headers=_HEADERS_OWNER,
    )
    assert resp.status_code == 200, resp.text
    row = resp.json()["data"][0]
    assert row["id"] == session_graph["child"]
    assert row["succeeded_by"] is None


async def test_a_readable_successor_is_named(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    db_uri: str,
) -> None:
    """The handover target an owner can read is reported, so a stale id still lands."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    successor = conv_store.create_conversation(title="after the clear")
    conv_store.set_labels(session_graph["child"], {"omnigent.succeeded_by": successor.id})
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.grant(_OWNER, successor.id, LEVEL_OWNER)

    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/68caaeac-old-antigravity-conversation",
        headers=_HEADERS_OWNER,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["succeeded_by"] == successor.id


async def test_an_id_containing_a_slash_resolves_through_the_query_form(
    auth_client: httpx.AsyncClient,
    session_graph: dict[str, str],
    db_uri: str,
) -> None:
    """A path segment cannot carry an id with "/" in it; ``?id=`` takes it verbatim."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv_store.record_acp_session_id(session_graph["child"], "acp/thread/one")

    resp = await auth_client.get(
        "/v1/sessions/by-harness-session/_",
        params={"id": "acp/thread/one"},
        headers=_HEADERS_OWNER,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["id"] == session_graph["child"]
