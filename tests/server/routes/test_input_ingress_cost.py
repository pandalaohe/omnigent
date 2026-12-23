"""An ordinary HTTP send should not do a second protocol or side-chat permission lookup."""

from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent


@pytest.mark.asyncio
async def test_plain_send_checks_editor_once_without_querying_side_chat_ownership(
    auth_client: httpx.AsyncClient,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    agent = await create_test_agent(client, name="input-ingress")
    session = store.create_conversation(agent_id=agent["id"], harness_override="codex-native")
    editor, reader = "editor@example.test", "reader@example.test"
    for user, level in [(editor, LEVEL_EDIT), (reader, LEVEL_READ)]:
        grants.ensure_user(user)
        grants.grant(user, session.id, level)
    check = AsyncMock(wraps=routes_events._require_access_and_level)
    owner = Mock(wraps=routes_events._is_session_owner)
    monkeypatch.setattr(routes_events, "_require_access_and_level", check)
    monkeypatch.setattr(routes_events, "_is_session_owner", owner)

    async def send(user: str, text: str) -> int:
        response = await auth_client.post(
            f"/v1/sessions/{session.id}/events",
            headers={"X-Forwarded-Email": user},
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            },
        )
        return response.status_code

    assert await send(editor, "continue") == 202
    assert (check.await_count, owner.call_count) == (1, 0)
    assert await send(reader, "continue") == 403
    assert await send(editor, "  /side why?") == 403
    owner.assert_called_once()
