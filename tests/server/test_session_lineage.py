"""Server integration tests for the session lineage endpoint.

The route walks the succession chain from one session using the completed
receipt and both succession labels, returning only readable segments. These
tests build links directly through the store's move transaction so the route's
authorization and pagination behavior is exercised without a runner.
"""

from __future__ import annotations

import json
import logging
from itertools import pairwise
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_READ
from omnigent.stores.conversation_store import (
    HANDOVER_ITEM_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    SessionSuccession,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

pytestmark = pytest.mark.asyncio

OWNER = {"X-Forwarded-Email": "owner@example.test"}
GUEST = {"X-Forwarded-Email": "guest@example.test"}
LINEAGE_LOGGER = "omnigent.server.routes.sessions.routes_lineage"


@pytest.fixture(autouse=True)
def multi_user(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite defaults to a local owner when the identity header is absent.
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)


@pytest.fixture()
def store(db_uri: str) -> SqlAlchemyConversationStore:
    """A conversation store backed by the per-test SQLite database."""
    return SqlAlchemyConversationStore(db_uri)


def _create(store: SqlAlchemyConversationStore, title: str) -> str:
    """Create a top-level conversation and return its id."""
    return store.create_conversation(title=title).id


def _link(store: SqlAlchemyConversationStore, old: str, new: str) -> SessionSuccession:
    """Commit one completed succession link directly through the store."""
    receipt_id = uuid4().hex
    store.reassign_live_children(old, new, receipt_id, allow_empty=True)
    assert store.update_succession(receipt_id, expected_phase="moved", phase="done")
    store.update_conversation(old, archived=True, close_cli_on_archive=False)
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "done"
    return receipt


def _grant(app: FastAPI, *session_ids: str, user: str = OWNER["X-Forwarded-Email"]) -> None:
    """Grant read on each session through the app's own permission store."""
    permissions = app.state.permission_store
    for session_id in session_ids:
        permissions.grant(user, session_id, LEVEL_READ)


async def _get(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    direction: str = "older",
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Call the lineage endpoint and return its parsed body."""
    params: dict[str, Any] = {"direction": direction, "limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    response = await client.get(f"/v1/sessions/{session_id}/lineage", params=params, headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()


async def test_agent_project_scope_stops_even_when_owner_can_read_both(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes.sessions import routes_lineage

    old = _create(store, "current project")
    new = _create(store, "different project")
    _link(store, old, new)
    _grant(auth_app, old, new)
    monkeypatch.setattr(routes_lineage, "agent_scope_enabled", lambda request: True)

    def require(request, session_id, operation):
        if session_id == new:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

    monkeypatch.setattr(auth_app.state.agent_session_scope, "require", require)
    result = await _get(auth_client, old, direction="newer")
    assert new not in json.dumps(result)
    assert result["boundary"] == "unavailable"
    assert result["segments"][0]["edge_committed_at"] is None


async def test_lineage_older_and_newer_order_and_edge_metadata(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    old = _create(store, "oldest")
    middle = _create(store, "middle")
    new = _create(store, "newest")
    first_receipt = _link(store, old, middle)
    second_receipt = _link(store, middle, new)
    _grant(auth_app, old, middle, new)
    store.set_labels(old, {pinned_label_key(OWNER["X-Forwarded-Email"]): "1"})
    store.set_labels(middle, {pinned_label_key(GUEST["X-Forwarded-Email"]): "1"})

    older = await _get(auth_client, new)
    assert [segment["id"] for segment in older["segments"]] == [new, middle, old]
    assert [segment["tier"] for segment in older["segments"]] == [
        "hot",
        "archived_hot",
        "archived_hot",
    ]
    newest, previous, oldest = older["segments"]
    assert oldest["pinned"] and not previous["pinned"]
    assert oldest["updated_at"] == store.get_conversation(old).updated_at
    assert newest["edge_committed_at"] is None and newest["handover"] is None
    assert previous["edge_committed_at"] == second_receipt.updated_at
    assert oldest["edge_committed_at"] == first_receipt.updated_at
    assert older["older_cursor"] is None
    assert older["newer_cursor"] is None
    assert older["boundary"] is None
    assert older["older_boundary"] is None

    newer = await _get(auth_client, old, direction="newer")
    assert newer == older

    from_middle = await _get(auth_client, middle, direction="newer")
    assert [segment["id"] for segment in from_middle["segments"]] == [new, middle]
    assert from_middle["older_cursor"] == middle
    assert from_middle["newer_cursor"] is None


async def test_lineage_requires_read_and_revocation_makes_tail_opaque(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _create(store, "old")
    new = _create(store, "new")
    _link(store, old, new)
    _grant(auth_app, old, new)
    # A live-but-unreadable peer must not trigger the cold-archive probe.
    monkeypatch.setattr(
        auth_app.state,
        "session_retention",
        SimpleNamespace(build_archive=lambda: pytest.fail("archive scanned for a live peer")),
    )

    unauthenticated = await auth_client.get(f"/v1/sessions/{new}/lineage")
    guest = await auth_client.get(f"/v1/sessions/{new}/lineage", headers=GUEST)
    assert unauthenticated.status_code == 401
    assert guest.status_code == 404

    visible = await _get(auth_client, new)
    assert [segment["id"] for segment in visible["segments"]] == [new, old]

    permissions = auth_app.state.permission_store
    assert permissions.revoke(OWNER["X-Forwarded-Email"], old)
    hidden = await _get(auth_client, new, limit=1)
    assert [segment["id"] for segment in hidden["segments"]] == [new]
    assert hidden["segments"][0]["edge_committed_at"] is None
    assert hidden["older_cursor"] is None
    assert hidden["boundary"] == "unavailable"
    assert old not in json.dumps(hidden)

    backward_from_newer = await _get(auth_client, new, direction="newer")
    assert backward_from_newer["older_boundary"] == "unavailable"
    assert backward_from_newer["older_cursor"] is None
    assert backward_from_newer["boundary"] is None
    assert old not in json.dumps(backward_from_newer)

    forbidden = await auth_client.get(
        f"/v1/sessions/{old}/lineage", params={"cursor": old}, headers=OWNER
    )
    assert forbidden.status_code == 404

    _grant(auth_app, old)
    assert permissions.revoke(OWNER["X-Forwarded-Email"], new)
    forward_denied = await _get(auth_client, old, direction="newer", limit=1)
    assert [segment["id"] for segment in forward_denied["segments"]] == [old]
    assert forward_denied["segments"][0]["edge_committed_at"] is None
    assert forward_denied["segments"][0]["handover"] is None
    assert forward_denied["newer_cursor"] is None
    assert forward_denied["boundary"] == "unavailable"
    assert new not in json.dumps(forward_denied)


async def test_lineage_loads_the_start_without_a_permission_store(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    session = _create(store, "standalone")
    response = await client.get(f"/v1/sessions/{session}/lineage")
    assert response.status_code == 200, response.text
    assert [segment["id"] for segment in response.json()["segments"]] == [session]

    missing = await client.get(f"/v1/sessions/{uuid4().hex}/lineage")
    assert missing.status_code == 404


async def test_lineage_pages_a_long_chain_newest_first(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    ids = [_create(store, f"lineage {index}") for index in range(121)]
    receipts = {old: _link(store, old, new) for old, new in pairwise(ids)}
    _grant(auth_app, *ids)

    expected = list(reversed(ids))
    seen: list[str] = []
    cursor: str | None = None
    pages: list[dict[str, Any]] = []
    for _ in range(3):
        page = await _get(
            auth_client,
            cursor if cursor is not None else expected[0],
            limit=50,
            cursor=cursor,
        )
        pages.append(page)
        seen.extend(segment["id"] for segment in page["segments"])
        cursor = page["older_cursor"]

    assert [len(page["segments"]) for page in pages] == [50, 50, 21]
    assert seen == expected
    assert len(set(seen)) == 121
    for page in pages[1:]:
        first = page["segments"][0]
        assert first["edge_committed_at"] == receipts[first["id"]].updated_at
    assert pages[-1]["older_cursor"] is None
    assert pages[-1]["boundary"] is None
    for page in pages[:-1]:
        assert page["boundary"] is None
        assert page["older_cursor"] == page["segments"][-1]["id"]

    unrelated = await auth_client.get(
        f"/v1/sessions/{ids[-1]}/lineage",
        params={"cursor": ids[0]},
        headers=OWNER,
    )
    assert unrelated.status_code == 400


async def test_lineage_newer_pages_confirm_the_last_segments_edge(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    ids = [_create(store, f"newer page {index}") for index in range(4)]
    receipts = [_link(store, old, new) for old, new in pairwise(ids)]
    _grant(auth_app, *ids)

    first = await _get(auth_client, ids[0], direction="newer", limit=2)
    assert [segment["id"] for segment in first["segments"]] == [ids[1], ids[0]]
    assert first["segments"][0]["edge_committed_at"] == receipts[1].updated_at
    assert first["newer_cursor"] == ids[1]
    assert first["boundary"] is None

    second = await _get(auth_client, ids[1], direction="newer", limit=2, cursor=ids[1])
    assert [segment["id"] for segment in second["segments"]] == [ids[3], ids[2]]
    assert second["segments"][0]["edge_committed_at"] is None
    assert second["segments"][1]["edge_committed_at"] == receipts[2].updated_at
    assert second["older_cursor"] == ids[1]
    assert second["newer_cursor"] is None
    assert second["boundary"] is None


async def test_lineage_prepared_succession_is_not_followed(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    old = _create(store, "prepared old")
    new = _create(store, "prepared new")
    _grant(auth_app, old, new)
    store.set_labels(new, {SUCCEEDS_LABEL_KEY: old})
    prepared = await _get(auth_client, new)
    assert [segment["id"] for segment in prepared["segments"]] == [new]
    assert prepared["boundary"] is None
    assert prepared["older_cursor"] is None
    assert old not in json.dumps(prepared)

    receipt_id = uuid4().hex
    store.reassign_live_children(old, new, receipt_id, allow_empty=True)
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "moved"

    older = await _get(auth_client, new)
    assert [segment["id"] for segment in older["segments"]] == [new]
    assert older["segments"][0]["edge_committed_at"] is None
    assert older["boundary"] == "unavailable"
    assert old not in json.dumps(older)

    newer = await _get(auth_client, old, direction="newer")
    assert [segment["id"] for segment in newer["segments"]] == [old]
    assert newer["segments"][0]["edge_committed_at"] is None
    assert newer["boundary"] == "unavailable"
    assert new not in json.dumps(newer)

    assert store.update_succession(receipt_id, expected_phase="moved", phase="rekeyed")
    rekeyed = await _get(auth_client, old, direction="newer")
    assert rekeyed == newer

    assert store.update_succession(receipt_id, expected_phase="rekeyed", phase="done")
    done = await _get(auth_client, old, direction="newer")
    assert [segment["id"] for segment in done["segments"]] == [new, old]
    assert done["boundary"] is None


async def test_lineage_one_sided_reverse_label_is_not_an_edge(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    old = _create(store, "one-sided old")
    new = _create(store, "one-sided new")
    _link(store, old, new)
    store.delete_label(new, SUCCEEDS_LABEL_KEY)
    _grant(auth_app, old, new)

    older = await _get(auth_client, new)
    assert [segment["id"] for segment in older["segments"]] == [new]
    assert older["boundary"] is None
    assert old not in json.dumps(older)

    # The old side still points forward, but the reverse label is gone, so the
    # forward walk refuses to trust the dangling one-sided marker.
    newer = await _get(auth_client, old, direction="newer")
    assert [segment["id"] for segment in newer["segments"]] == [old]
    assert newer["boundary"] == "unavailable"
    assert new not in json.dumps(newer)


@pytest.mark.parametrize(("direction", "limit"), [("older", 3), ("newer", 3), ("newer", 20)])
async def test_lineage_cycle_stops_without_a_repeated_segment(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
    direction: str,
    limit: int,
) -> None:
    first = _create(store, "cycle first")
    second = _create(store, "cycle second")
    third = _create(store, "cycle third")
    _link(store, first, second)
    _link(store, second, third)
    store.update_conversation(first, archived=False, close_cli_on_archive=False)
    store.delete_label(first, SUCCEEDED_BY_LABEL_KEY)
    _link(store, third, first)
    store.set_labels(first, {SUCCEEDED_BY_LABEL_KEY: second})
    _grant(auth_app, first, second, third)
    caplog.set_level(logging.WARNING, logger=LINEAGE_LOGGER)

    start = third if direction == "older" else first
    page = await _get(auth_client, start, direction=direction, limit=limit)

    assert [segment["id"] for segment in page["segments"]] == [third, second, first]
    assert page["boundary"] == "truncated"
    assert page["older_cursor"] is None
    assert page["newer_cursor"] is None
    cycle_logs = [
        record.getMessage() for record in caplog.records if "cycle" in record.getMessage()
    ]
    assert cycle_logs
    assert all(
        session_id not in message
        for message in cycle_logs
        for session_id in (first, second, third)
    )


@pytest.mark.parametrize(("packed", "boundary"), [(True, "truncated"), (False, "unavailable")])
async def test_lineage_missing_peer_distinguishes_cold_pack_without_content(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    packed: bool,
    boundary: str,
) -> None:
    old = _create(store, "cold old")
    new = _create(store, "cold new")
    _link(store, old, new)
    assert await store.delete_conversation(old)
    assert store.get_succession(old, new) is not None
    _grant(auth_app, new)
    calls: list[tuple[int, str]] = []

    class _Archive:
        def generations(self, workspace_id: int, root_id: str) -> list[object]:
            calls.append((workspace_id, root_id))
            return [object()] if packed else []

    monkeypatch.setattr(
        auth_app.state,
        "session_retention",
        SimpleNamespace(build_archive=lambda: _Archive()),
    )

    page = await _get(auth_client, new)

    assert [segment["id"] for segment in page["segments"]] == [new]
    assert page["segments"][0]["edge_committed_at"] is None
    assert page["segments"][0]["handover"] is None
    assert page["older_cursor"] is None
    assert page["boundary"] == boundary
    assert old not in json.dumps(page)

    forward = await _get(auth_client, new, direction="newer")
    assert forward["older_boundary"] == boundary
    assert forward["older_cursor"] is None
    assert forward["boundary"] is None
    assert old not in json.dumps(forward)
    assert calls == [(current_workspace_id(), old)] * 2


async def test_window_resolves_assistant_link_in_its_own_segment(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, store: SqlAlchemyConversationStore
) -> None:
    sid = _create(store, "linked")
    _grant(auth_app, sid)
    [item] = store.append(
        sid,
        [
            NewConversationItem(
                type="message",
                response_id="resp_shared",
                data=MessageData(
                    role="assistant",
                    agent="observer",
                    content=[{"type": "output_text", "text": "A linked response"}],
                ),
            )
        ],
    )
    response = await auth_client.get(
        f"/v1/sessions/{sid}/items/window", params={"anchor_id": "resp_shared"}, headers=OWNER
    )
    assert response.status_code == 200
    assert response.json()["anchor_id"] == item.id


async def test_lineage_handover_pointer_and_edge_timestamp_live_on_old_segment(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    store: SqlAlchemyConversationStore,
) -> None:
    old = _create(store, "divider old")
    new = _create(store, "divider new")
    [item] = store.append(
        old,
        [
            NewConversationItem(
                type="message",
                response_id=uuid4().hex,
                data=MessageData(
                    role="assistant",
                    agent="omnigent",
                    is_handover_note=True,
                    content=[{"type": "output_text", "text": "Continue the work."}],
                ),
            )
        ],
    )
    store.set_labels(old, {HANDOVER_ITEM_LABEL_KEY: item.id})
    receipt = _link(store, old, new)
    _grant(auth_app, old, new)

    page = await _get(auth_client, old, direction="newer")

    successor, divider = page["segments"]
    assert divider["handover"] == {"item_id": item.id}
    assert divider["edge_committed_at"] == receipt.updated_at
    assert successor["handover"] is None
    assert successor["edge_committed_at"] is None

    for pointer in (uuid4().hex, "malformed"):
        store.set_labels(old, {HANDOVER_ITEM_LABEL_KEY: pointer})
        stale = await _get(auth_client, old, direction="newer")
        assert stale["segments"][1]["handover"] is None
        assert stale["segments"][1]["edge_committed_at"] == receipt.updated_at
