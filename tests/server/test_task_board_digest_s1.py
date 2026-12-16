"""HTTP and sys_task integration tests for S1 Ask capture, propagation, and Offer routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.db.db_models import SqlUser
from omnigent.errors import OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.task_board_tools import execute_task_tool
from omnigent.server.app import ServerInfoResponse
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes.runner_tunnel import token_bound_runner_id
from omnigent.server.routes.task_board import create_task_board_router
from omnigent.server.task_board.models import utc_text
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.tools.builtins.task_board import SysTaskTool, validate_task_arguments

OWNER = "alice@example.test"
_RUNNER_TOKEN = "digest-s1-runner-token"
NOW = datetime(2026, 12, 15, 9, 0, 0, tzinfo=UTC)


class _StubPreferencesStore:
    def __init__(self, organizer_settings: dict[str, Any] | None = None) -> None:
        self._settings = organizer_settings or {}

    def get(self, owner: str) -> dict[str, Any] | None:
        return {"version": 1, "settings": {"task_board_organizer": dict(self._settings)}}


@pytest.fixture
def store(db_uri: str) -> TaskBoardStore:
    return TaskBoardStore(db_uri)


@pytest.fixture
def conv_store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def project_store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
async def digest_client(
    db_uri: str,
    store: TaskBoardStore,
    conv_store: SqlAlchemyConversationStore,
    project_store: SqlAlchemyProjectStore,
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI, str, str]]:
    with store._writes("seed_s1_owner") as session:
        if session.get(SqlUser, (0, OWNER)) is None:
            session.add(SqlUser(id=OWNER, is_admin=False))
    perm_store = SqlAlchemyPermissionStore(db_uri)
    runner_id = token_bound_runner_id(_RUNNER_TOKEN)
    project = project_store.create(
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "Demo Repo",
        OWNER,
    )
    root_conv = conv_store.create_conversation(
        conversation_id="11111111111111111111111111111111",
        project_id=project.id,
        project_owner_user_id=OWNER,
        runner_id=runner_id,
        title="Root session",
    )
    child_conv = conv_store.create_conversation(
        conversation_id="22222222222222222222222222222222",
        parent_conversation_id=root_conv.id,
        project_id=project.id,
        project_owner_user_id=OWNER,
        runner_id=runner_id,
        title="Child session",
    )
    archived_conv = conv_store.create_conversation(
        conversation_id="33333333333333333333333333333333",
        project_id=project.id,
        project_owner_user_id=OWNER,
        runner_id=runner_id,
        title="Archived session",
    )
    for conv in (root_conv, child_conv, archived_conv):
        perm_store.grant(OWNER, conv.id, LEVEL_OWNER)
    conv_store.update_conversation(archived_conv.id, archived=True)

    app = FastAPI()
    app.state.conversation_store = conv_store
    app.state.permission_store = perm_store
    app.state.project_store = project_store
    app.state.runner_tunnel_tokens = {_RUNNER_TOKEN}
    app.state.user_preferences_store = _StubPreferencesStore({"auto_accept_days": 7})
    store.session_fence = conv_store.fence_task_board_session

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": str(exc), "code": exc.code},
        )

    app.include_router(
        create_task_board_router(
            store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER},
    ) as client:
        yield client, app, project.id, f"{root_conv.id}:{child_conv.id}:{archived_conv.id}"


async def test_s2_capability_exposed_in_server_info_model() -> None:
    assert "task_board_digest_contract" in ServerInfoResponse.model_fields
    assert ServerInfoResponse.model_fields["task_board_digest_contract"].default == 0


async def test_asks_and_offers_http_roundtrip_and_runner_origin_guard(
    digest_client: tuple[httpx.AsyncClient, FastAPI, str, str],
) -> None:
    client, _app, project_id, session_ids = digest_client
    root_id, child_id, archived_id = session_ids.split(":")

    created = await client.post(
        "/v1/me/tasks/asks",
        json={
            "project": project_id,
            "title": "Add project digest",
            "quote": "Show daily digest per project",
            "origin_session_id": root_id,
            "origin_message_id": "msg-42",
        },
    )
    assert created.status_code == 200
    assert created.headers["cache-control"] == "no-store"
    assert created.json()["created"] is True
    ask = created.json()["ask"]
    ask_id = ask["ask_id"]
    assert ask["origin_url"] == f"/sessions/{root_id}?message=msg-42"

    # Duplicate capture from same message dedupes cleanly.
    dup = await client.post(
        "/v1/me/tasks/asks",
        json={
            "project": project_id,
            "title": "Add project digest duplicate",
            "origin_session_id": root_id,
            "origin_message_id": "msg-42",
        },
    )
    assert dup.status_code == 200
    assert dup.json()["created"] is False
    assert dup.json()["ask"]["ask_id"] == ask_id

    # Child session creating native task inherits root active Ask automatically.
    runner_headers = {RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN}
    child_task = await client.post(
        "/v1/me/tasks/native",
        json={"title": "Child subtask", "project": project_id},
        headers={ORCHESTRATION_SOURCE_HEADER: child_id, **runner_headers},
    )
    assert child_task.status_code == 200
    child_uid = child_task.json()["uid"]

    fetched = await client.get(f"/v1/me/tasks/asks/{ask_id}")
    assert fetched.status_code == 200
    assert [link["ref"] for link in fetched.json()["links"]] == [f"native/{child_uid}"]

    # Close with offer_acceptance=True reads user's 7-day auto_accept_days.
    closed = await client.post(
        "/v1/me/tasks/native/close",
        params={"uid": child_uid},
        json={
            "disposition": "done",
            "offer_acceptance": True,
            "delivery_summary": "Subtask landed cleanly",
        },
        headers={ORCHESTRATION_SOURCE_HEADER: child_id, **runner_headers},
    )
    assert closed.status_code == 200
    offer = closed.json()["acceptance_offer"]
    assert offer["ask_id"] == ask_id
    assert offer["state"] == "pending"
    assert offer["expires_at"] is not None

    # Archived runner header must be rejected on mutating digest routes.
    spoof = await client.post(
        "/v1/me/tasks/offers",
        json={"ask_id": ask_id, "delivery_summary": "Spoofed"},
        headers={ORCHESTRATION_SOURCE_HEADER: archived_id, **runner_headers},
    )
    assert spoof.status_code == 403

    # Shelve and confirm-group routes round-trip properly.
    shelved = await client.patch(f"/v1/me/tasks/asks/{ask_id}/shelve", json={"shelved": True})
    assert shelved.status_code == 200
    assert shelved.json()["shelved_at"] is not None
    unshelved = await client.patch(f"/v1/me/tasks/asks/{ask_id}/shelve", json={"shelved": False})
    assert unshelved.status_code == 200
    assert unshelved.json()["shelved_at"] is None


async def test_feed_read_only_and_terminal_acceptance_422(
    digest_client: tuple[httpx.AsyncClient, FastAPI, str, str],
) -> None:
    client, _app, _project_id, _ = digest_client
    for ro_key in (
        "omnigent.ai:digestStatus",
        "omnigent.ai:digestReason",
        "omnigent.ai:acceptanceOutcome",
    ):
        resp = await client.put(
            "/v1/me/tasks/sources/feed-ro",
            content=json.dumps(
                {
                    "@type": "Task",
                    "uid": "t-ro",
                    "updated": utc_text(NOW.timestamp()),
                    "title": "Bad field",
                    ro_key: "x",
                }
            ),
            headers={"Content-Type": "application/jscalendar+json"},
        )
        assert resp.status_code == 422
        assert resp.json()["code"] == "bad_value"

    term = await client.put(
        "/v1/me/tasks/sources/feed-acc",
        content=json.dumps(
            {
                "@type": "Task",
                "uid": "t-acc",
                "updated": utc_text(NOW.timestamp()),
                "title": "Terminal offer blocked",
                "omnigent.ai:acceptance": {
                    "offerId": "o-1",
                    "state": "accepted",
                    "offeredAt": utc_text(NOW.timestamp()),
                },
            }
        ),
        headers={"Content-Type": "application/jscalendar+json"},
    )
    assert term.status_code == 422


async def test_sys_task_ask_id_close_offer_and_offer_action(
    digest_client: tuple[httpx.AsyncClient, FastAPI, str, str],
) -> None:
    client, app, project_id, session_ids = digest_client
    root_id, _, _ = session_ids.split(":")
    schema = SysTaskTool().get_schema()
    assert "offer" in schema["function"]["parameters"]["properties"]["action"]["enum"]
    assert "ask_id" in schema["function"]["parameters"]["properties"]

    with pytest.raises(ValueError, match="offer requires ask_id or ref"):
        validate_task_arguments({"action": "offer"})
    with pytest.raises(ValueError, match="offer_acceptance requires disposition: done"):
        validate_task_arguments(
            {
                "action": "close",
                "ref": "native/n-1",
                "disposition": "cancelled",
                "offer_acceptance": True,
            }
        )

    ask_resp = await client.post(
        "/v1/me/tasks/asks",
        json={"project": project_id, "title": "Runner tool ask"},
    )
    ask_id = ask_resp.json()["ask"]["ask_id"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://test",
        headers={"X-Forwarded-Email": OWNER, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN},
    ) as runner_client:
        created_raw = await execute_task_tool(
            {
                "action": "create",
                "title": "Task bound via sys_task",
                "project": project_id,
                "ask_id": ask_id,
            },
            server_client=runner_client,
            conversation_id=root_id,
        )
        created = json.loads(created_raw)
        assert "uid" in created
        ref = f"native/{created['uid']}"

        offered_raw = await execute_task_tool(
            {
                "action": "offer",
                "ref": ref,
                "delivery_summary": "Ready via offer action",
                "delivery_ref": "sha:def456",
            },
            server_client=runner_client,
            conversation_id=root_id,
        )
        offered = json.loads(offered_raw)
        assert offered["offer"]["ask_id"] == ask_id
        assert offered["offer"]["state"] == "pending"

        closed_raw = await execute_task_tool(
            {
                "action": "close",
                "ref": ref,
                "disposition": "done",
                "offer_acceptance": True,
                "delivery_summary": "Closed and offered",
            },
            server_client=runner_client,
            conversation_id=root_id,
        )
        closed = json.loads(closed_raw)
        assert closed["acceptance_offer"]["ask_id"] == ask_id
        assert closed["acceptance_offer"]["state"] == "pending"


async def test_digest_routes_fence_archived_session_and_reject_untrusted_origin(
    digest_client: tuple[httpx.AsyncClient, FastAPI, str, str],
    conv_store: SqlAlchemyConversationStore,
    store: TaskBoardStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: untrusted Origin fails 403 and archive-interleaving is fenced before commit."""
    client, _app, project_id, session_ids = digest_client
    root_id, _, _ = session_ids.split(":")
    evil_origin = {"Origin": "https://evil.example"}

    # Untrusted Origin rejected on mutating digest routes.
    bad_ask = await client.post(
        "/v1/me/tasks/asks",
        json={"project": project_id, "title": "CSRF ask"},
        headers=evil_origin,
    )
    assert bad_ask.status_code == 403

    seed_ask = await client.post(
        "/v1/me/tasks/asks",
        json={"project": project_id, "title": "Seed fenced ask"},
    )
    assert seed_ask.status_code == 200
    seed_ask_id = seed_ask.json()["ask"]["ask_id"]
    seed_item = store.native_create(
        OWNER, "user:alice", {"title": "Seed item", "project": project_id}
    )

    for method, url, payload in (
        ("PATCH", f"/v1/me/tasks/asks/{seed_ask_id}/shelve", {"shelved": True}),
        ("POST", "/v1/me/tasks/offers", {"ask_id": seed_ask_id, "delivery_summary": "CSRF offer"}),
    ):
        resp = await client.request(method, url, json=payload, headers=evil_origin)
        assert resp.status_code == 403

    # Simulate archival committing between get_attention_actor and store write across every route.
    from omnigent.server.routes import task_attention as routes_attention

    real_get_actor = routes_attention.get_attention_actor
    runner_headers = {
        RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        ORCHESTRATION_SOURCE_HEADER: root_id,
    }

    def interleaving_actor(request: Request, owner: str, auth_provider: Any) -> Any:
        actor = real_get_actor(request, owner, auth_provider)
        conv_store.update_conversation(root_id, archived=True)
        return actor

    monkeypatch.setattr(routes_attention, "get_attention_actor", interleaving_actor)

    for method, url, payload in (
        ("POST", "/v1/me/tasks/asks", {"project": project_id, "title": "After archive"}),
        (
            "POST",
            "/v1/me/tasks/asks/confirm-group",
            {
                "project": project_id,
                "title": "Grouped",
                "item_refs": [f"native/{seed_item['uid']}"],
            },
        ),
        (
            "POST",
            f"/v1/me/tasks/asks/{seed_ask_id}/links",
            {"ref": f"native/{seed_item['uid']}", "action": "confirm"},
        ),
        (
            "POST",
            f"/v1/me/tasks/asks/{seed_ask_id}/confirm-group",
            {"project": project_id, "item_refs": [f"native/{seed_item['uid']}"]},
        ),
        ("PATCH", f"/v1/me/tasks/asks/{seed_ask_id}/shelve", {"shelved": True}),
        ("POST", f"/v1/me/tasks/asks/{seed_ask_id}/reopen", {"title": "Reopened after archive"}),
        (
            "POST",
            "/v1/me/tasks/offers",
            {"ask_id": seed_ask_id, "delivery_summary": "Raced offer"},
        ),
    ):
        conv_store.update_conversation(root_id, archived=False)
        resp = await client.request(method, url, json=payload, headers=runner_headers)
        assert resp.status_code == 403, f"{method} {url} unexpectedly returned {resp.status_code}"

    # Verify zero side effects persisted across all 7 blocked calls.
    fetched = await client.get(f"/v1/me/tasks/asks/{seed_ask_id}")
    assert fetched.status_code == 200
    assert fetched.json()["shelved_at"] is None
    assert fetched.json().get("links", []) == []
    assert fetched.json().get("offers", []) == []

    from sqlalchemy import select as sa_select

    from omnigent.db.db_models import SqlTaskBoardAsk

    asks_after = store._read(
        "verify_no_asks",
        lambda session: session.scalars(sa_select(SqlTaskBoardAsk.ask_id)).all(),
    )
    assert list(asks_after) == [seed_ask_id]


async def test_native_close_offer_retry_is_idempotent_over_http(
    digest_client: tuple[httpx.AsyncClient, FastAPI, str, str],
) -> None:
    client, _app, project_id, session_ids = digest_client
    root_id, _, _ = session_ids.split(":")
    runner_headers = {
        RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        ORCHESTRATION_SOURCE_HEADER: root_id,
    }

    created = await client.post(
        "/v1/me/tasks/native",
        json={"title": "HTTP close idempotency", "project": project_id},
        headers=runner_headers,
    )
    assert created.status_code == 200
    uid = created.json()["uid"]

    first = await client.post(
        "/v1/me/tasks/native/close",
        params={"uid": uid},
        json={"disposition": "done", "offer_acceptance": True, "delivery_summary": "Done 1"},
        headers=runner_headers,
    )
    assert first.status_code == 200
    offer_1 = first.json()["acceptance_offer"]

    retry = await client.post(
        "/v1/me/tasks/native/close",
        params={"uid": uid},
        json={"disposition": "done", "offer_acceptance": True, "delivery_summary": "Done retry"},
        headers=runner_headers,
    )
    assert retry.status_code == 200
    offer_2 = retry.json()["acceptance_offer"]
    assert offer_2["offer_id"] == offer_1["offer_id"]
    assert offer_2["expires_at"] == pytest.approx(offer_1["expires_at"])

    # Post-close comment advances sequence without altering close offer identity.
    comment_resp = await client.post(
        "/v1/me/tasks/native/comment",
        params={"uid": uid},
        json={"text": "Comment after close"},
        headers=runner_headers,
    )
    assert comment_resp.status_code == 200
    retry_comment = await client.post(
        "/v1/me/tasks/native/close",
        params={"uid": uid},
        json={"disposition": "done", "offer_acceptance": True, "delivery_summary": "Done retry 2"},
        headers=runner_headers,
    )
    assert retry_comment.status_code == 200
    offer_3 = retry_comment.json()["acceptance_offer"]
    assert offer_3["offer_id"] == offer_1["offer_id"]
    assert offer_3["expires_at"] == pytest.approx(offer_1["expires_at"])

    # Reserved close-offer prefix is rejected on POST /offers.
    forged = await client.post(
        "/v1/me/tasks/offers",
        json={"uid": uid, "offer_id": "native-close:hijack", "delivery_summary": "Forged"},
        headers=runner_headers,
    )
    assert forged.status_code == 422
