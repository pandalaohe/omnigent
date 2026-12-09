"""``GET /v1/sessions/{id}/collab-settings`` — the runner's read of row 8."""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


class _HeaderAuthProvider(AuthProvider):
    """Resolve a test identity from ``X-Test-User``."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


def _app(
    db_uri: str,
    tmp_path: Path,
    *,
    auth: bool,
) -> tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=_HeaderAuthProvider() if auth else None,
        permission_store=permission_store if auth else None,
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
    )
    return app, conversation_store, permission_store


async def test_local_mode_reads_the_local_user_row_and_defaults(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app, conversations, _perms = _app(db_uri, tmp_path, auth=False)
    session_id = conversations.create_conversation().id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        default = await client.get(f"/v1/sessions/{session_id}/collab-settings")
        assert default.status_code == 200
        assert default.json()["flow_timer_enabled"] is True
        assert default.json()["enabled"] is True
        assert default.json()["session_choice"]["workTypes"] == []

        preferences = SqlAlchemyUserPreferencesStore(db_uri)
        preferences.patch_namespace(
            RESERVED_USER_LOCAL, "session_collab", {"flowTimerEnabled": False}
        )
        preferences.replace_session_choice(
            RESERVED_USER_LOCAL,
            {
                "enabled": True,
                "defaultWorkType": "implementation",
                "workTypes": [{"id": "implementation", "label": "Implementation"}],
                "hosts": {
                    "host-a": {"implementation": [[{"links": [{"agent": "codex-native"}]}]]}
                },
            },
            preferences.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
        off = await client.get(f"/v1/sessions/{session_id}/collab-settings")
    assert off.json()["flow_timer_enabled"] is False
    choice = off.json()["session_choice"]
    assert choice["defaultWorkType"] == "implementation"
    assert choice["hosts"]["host-a"]["implementation"][0][0]["links"][0]["agent"] == "codex-native"


async def test_auth_mode_reads_the_top_level_owner_and_checks_access(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app, conversations, perms = _app(db_uri, tmp_path, auth=True)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    perms.grant("alice@example.com", parent.id, LEVEL_OWNER)
    perms.grant("alice@example.com", child.id, LEVEL_OWNER)
    SqlAlchemyUserPreferencesStore(db_uri).patch_namespace(
        "alice@example.com", "session_collab", {"flowTimerEnabled": False}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        alice = await client.get(
            f"/v1/sessions/{child.id}/collab-settings",
            headers={"x-test-user": "alice@example.com"},
        )
        mallory = await client.get(
            f"/v1/sessions/{child.id}/collab-settings",
            headers={"x-test-user": "mallory@example.com"},
        )
        missing = await client.get(
            "/v1/sessions/conv_missing/collab-settings",
            headers={"x-test-user": "alice@example.com"},
        )
    assert alice.status_code == 200
    assert alice.json()["flow_timer_enabled"] is False
    assert mallory.status_code in (403, 404)
    assert missing.status_code == 404


async def test_official_rules_route_returns_only_the_owner_texts(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    """The runner reads the top-level owner's official texts; others cannot."""
    app, conversations, perms = _app(db_uri, tmp_path, auth=True)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    perms.grant("alice@example.com", parent.id, LEVEL_OWNER)
    perms.grant("alice@example.com", child.id, LEVEL_OWNER)
    perms.grant("bob@example.com", parent.id, LEVEL_READ)
    perms.grant("bob@example.com", child.id, LEVEL_READ)
    SqlAlchemyUserPreferencesStore(db_uri).patch_namespace(
        "alice@example.com",
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "claude-native": {
                    "official": {"auto_mode": {"environment": ["Trusted: git.example.com"]}},
                    "allow_terminals": False,
                },
                "codex-native": {"official": {"auto_review_policy": "Allow pushes."}},
            },
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        alice = await client.get(
            f"/v1/sessions/{child.id}/official-permission-rules",
            headers={"x-test-user": "alice@example.com"},
        )
        mallory = await client.get(
            f"/v1/sessions/{child.id}/official-permission-rules",
            headers={"x-test-user": "mallory@example.com"},
        )
        bob = await client.get(
            f"/v1/sessions/{child.id}/official-permission-rules",
            headers={"x-test-user": "bob@example.com"},
        )
        bob_session = await client.get(
            f"/v1/sessions/{child.id}/collab-settings",
            headers={"x-test-user": "bob@example.com"},
        )
    # A collaborator who can read the session still cannot read the owner's rules.
    assert bob_session.status_code == 200
    assert bob.status_code == 403
    assert alice.status_code == 200
    assert alice.json() == {
        "agents": {
            "claude-native": {"auto_mode": {"environment": ["Trusted: git.example.com"]}},
            "codex-native": {"auto_review_policy": "Allow pushes."},
        }
    }
    assert mallory.status_code in (403, 404)


async def test_official_rules_route_is_empty_without_saved_texts(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app, conversations, _perms = _app(db_uri, tmp_path, auth=False)
    session_id = conversations.create_conversation().id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/v1/sessions/{session_id}/official-permission-rules")
    assert response.status_code == 200
    assert response.json() == {"agents": {}}
