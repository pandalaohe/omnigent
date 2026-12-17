"""Multi-backend store tests for ``McpServiceStore`` (SQLite / PG / CRDB / MySQL)."""

from __future__ import annotations

import time

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.blind_secret_store import (
    BlindRequest,
    BlindRequestConflict,
    BlindRequestStore,
    CredentialTarget,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.credential_store.local_cipher import LocalSecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.mcp_service_store import (
    MAX_STORED_SERVICE_BYTES,
    BlindCredentialCompletion,
    CredentialWriteOp,
    McpServiceStore,
    StoredMcpService,
    StoredOAuthConfig,
    mcp_service_revision,
)
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.proactive_agent_settings_store import (
    WORKSPACE_SETTINGS_USER,
    ProactiveAgentSettingsStore,
)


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


def test_blind_status_and_credential_commit_or_roll_back_together(db_uri: str) -> None:
    actor = "blind-admin"
    session_id = "7" * 32
    SqlAlchemyAccountStore(db_uri).create_user_with_password(
        actor, "synthetic-hash-blind-admin", is_admin=True
    )
    SqlAlchemyConversationStore(db_uri).create_conversation(
        conversation_id=session_id, runner_id="fake-runner"
    )
    SqlAlchemyPermissionStore(db_uri).grant(actor, session_id, LEVEL_OWNER)
    cipher = LocalSecretCipher(b"f" * 32)
    credentials = CredentialStore(db_uri, cipher)
    services = McpServiceStore(db_uri)
    requests = BlindRequestStore(db_uri)
    original = _record(auth="api_key")
    services.upsert(original)
    changed = original.model_copy(update={"url": "https://other.example.test/mcp"})
    provider = "fake-test-mcp-api-key"
    value = "fake-blind-database-key"

    def create(card_id: str, record: StoredMcpService) -> BlindCredentialCompletion:
        now = int(time.time())
        requests.create(
            session_id,
            BlindRequest(
                id=card_id,
                actor=actor,
                runner_id="fake-runner",
                invocation=card_id,
                cancel_generation=0,
                expires_at=now + 60,
                lease_until=now + 60,
                target=CredentialTarget(
                    service_id=record.id,
                    title=record.title,
                    destination=record.url,
                    revision=mcp_service_revision(record),
                ),
            ),
        )
        submission, _ = requests.begin_submission(session_id, card_id, actor, None)
        return BlindCredentialCompletion(session_id, card_id, actor, submission)

    def write(record: StoredMcpService, completion: BlindCredentialCompletion) -> None:
        services.upsert_with_credentials(
            record,
            actor=actor,
            require_admin=True,
            cipher=cipher,
            credential_ops=[CredentialWriteOp(provider, "upsert", {"secret": value})],
            blind_completion=completion,
        )

    first = create("fake-card-1", original)
    services.upsert(changed)
    with pytest.raises(BlindRequestConflict):
        write(original, first)
    assert requests.get(session_id).status is None
    assert credentials.get(WORKSPACE_SETTINGS_USER, provider) is None

    requests.close(session_id, "fake-card-1", actor, "declined")
    second = create("fake-card-2", changed)
    write(changed, second)
    with pytest.raises(BlindRequestConflict):
        write(changed, second)
    assert BlindRequestStore(db_uri).get(session_id).status == "saved"
    assert credentials.get(WORKSPACE_SETTINGS_USER, provider, with_secret=True).secret == {
        "secret": value
    }
