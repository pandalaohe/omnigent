"""Tests for gzip compression on GET /v1/sessions/{session_id}/items."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from omnigent.db.utils import generate_agent_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


@pytest_asyncio.fixture()
async def items_session(db_uri: str) -> tuple[str, SqlAlchemyConversationStore]:
    """Create a session and return its ID and store."""
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agent_store.create(agent_id, name="test-agent", bundle_location="test:///bundle")
    conv = conv_store.create_conversation(agent_id=agent_id)
    return conv.id, conv_store


@pytest.mark.asyncio
async def test_session_items_large_response_is_gzipped(
    client: httpx.AsyncClient,
    items_session: tuple[str, SqlAlchemyConversationStore],
) -> None:
    """A large /items page compresses when the client accepts gzip and round-trips intact."""
    session_id, conv_store = items_session
    large_body = "line of realistic tool output and diff content\n" * 120
    conv_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": large_body}],
                    user_authored=True,
                ),
            )
        ],
    )

    resp = await client.get(
        f"/v1/sessions/{session_id}/items?limit=100&order=desc",
        headers={"Accept-Encoding": "gzip"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    payload = resp.json()
    assert len(payload["data"]) == 1
    assert payload["data"][0]["content"][0]["text"] == large_body


@pytest.mark.asyncio
async def test_session_items_small_response_and_opt_out_stay_uncompressed(
    client: httpx.AsyncClient,
    items_session: tuple[str, SqlAlchemyConversationStore],
) -> None:
    """Tiny pages (<1 KB) and clients declining gzip (q=0) are served uncompressed."""
    session_id, conv_store = items_session
    conv_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_small",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "hi"}],
                    user_authored=True,
                ),
            )
        ],
    )
    small = await client.get(
        f"/v1/sessions/{session_id}/items?limit=100&order=desc",
        headers={"Accept-Encoding": "gzip"},
    )
    assert small.status_code == 200
    assert small.headers.get("content-encoding") is None

    # Add enough bytes to exceed GZIP_MINIMUM_SIZE, then explicitly decline gzip.
    conv_store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_large",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "x" * 4096}],
                    user_authored=True,
                ),
            )
        ],
    )
    declined = await client.get(
        f"/v1/sessions/{session_id}/items?limit=100&order=desc",
        headers={"Accept-Encoding": "gzip;q=0"},
    )
    assert declined.status_code == 200
    assert declined.headers.get("content-encoding") is None
    assert len(declined.json()["data"]) == 2
