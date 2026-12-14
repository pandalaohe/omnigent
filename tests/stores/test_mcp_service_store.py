"""Multi-backend store tests for ``McpServiceStore`` (SQLite / PG / CRDB / MySQL)."""

from __future__ import annotations

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores.mcp_service_store import (
    MAX_STORED_SERVICE_BYTES,
    McpServiceStore,
    StoredMcpService,
    StoredOAuthConfig,
)
from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore


def _record(service_id: str = "docs", **kwargs) -> StoredMcpService:
    return StoredMcpService.model_validate(
        {
            "id": service_id,
            "title": "Docs search",
            "description": "Search internal docs",
            "url": "https://docs.example.test/mcp",
            "auth": "none",
            "tools": ["search_docs", "get_page"],
            "default": True,
            "timeout": 60,
            **kwargs,
        }
    )


def test_crud_roundtrip_and_ordering(db_uri: str) -> None:
    store = McpServiceStore(db_uri)
    assert store.list() == []
    assert store.get("docs") is None

    store.upsert(
        _record("zeta", title="Zeta", auth="api_key", header="X-API-Key", header_format="raw")
    )
    store.upsert(
        _record(
            "alpha",
            title="Alpha OAuth",
            auth="oauth",
            oauth=StoredOAuthConfig(
                authorize_url="https://auth.example.test/authorize",
                token_url="https://auth.example.test/token",
                client_id="client-123",
                scopes=["read", "write"],
                resource="https://mcp.example.test",
                registration_url="https://auth.example.test/register",
            ),
            tools=[],
            default=False,
        )
    )

    items = store.list()
    assert [item.id for item in items] == ["alpha", "zeta"]
    assert items[0].oauth is not None
    assert items[0].oauth.registration_url == "https://auth.example.test/register"
    assert items[1].header == "X-API-Key"
    assert items[1].header_format == "raw"

    # Update in place preserves single row.
    store.upsert(_record("zeta", title="Zeta v2", tools=["only_one"], default=False))
    updated = store.get("zeta")
    assert updated is not None
    assert updated.title == "Zeta v2"
    assert updated.tools == ["only_one"]
    assert updated.default is False

    assert store.delete("zeta") is True
    assert store.delete("zeta") is False
    assert [item.id for item in store.list()] == ["alpha"]


def test_workspace_isolation_and_preference_key_separation(db_uri: str) -> None:
    store = McpServiceStore(db_uri)
    proactive = ProactiveAgentSettingsStore(db_uri)
    proactive.set_workspace_enabled(False, actor=None, require_admin=False)

    store.upsert(_record("docs"))
    with workspace_scope(42):
        assert store.list() == []
        store.upsert(_record("other", title="Other workspace"))
        assert [item.id for item in store.list()] == ["other"]

    assert [item.id for item in store.list()] == ["docs"]
    assert proactive.read("alice")[0] is False


def test_rejects_oversized_service_payload(db_uri: str) -> None:
    store = McpServiceStore(db_uri)
    huge_tools = [f"tool_{i}_" + ("a" * 300) for i in range(60)]
    rec = _record("huge", tools=huge_tools)
    assert len(rec.model_dump_json().encode("utf-8")) > MAX_STORED_SERVICE_BYTES
    with pytest.raises(ValueError, match="limit"):
        store.upsert(rec)


def test_admin_account_lock_enforced_on_write(db_uri: str) -> None:
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("admin", "synthetic-hash-admin", is_admin=True)
    accounts.create_user_with_password("member", "synthetic-hash-member", is_admin=False)
    store = McpServiceStore(db_uri)

    with pytest.raises(OmnigentError) as exc_info:
        store.upsert(_record("docs"), actor="member", require_admin=True)
    assert exc_info.value.code == ErrorCode.FORBIDDEN
    assert store.list() == []

    store.upsert(_record("docs"), actor="admin", require_admin=True)
    assert store.get("docs") is not None

    with pytest.raises(OmnigentError) as del_exc:
        store.delete("docs", actor="member", require_admin=True)
    assert del_exc.value.code == ErrorCode.FORBIDDEN
    assert store.get("docs") is not None

    assert store.delete("docs", actor="admin", require_admin=True) is True
