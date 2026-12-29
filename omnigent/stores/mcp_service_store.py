"""Persistent storage for admin-managed MCP services in the ``preferences`` table.

Each service has a backward-compatible v1 row under WORKSPACE_SETTINGS_USER.
Policies v1 cannot represent also have an authoritative v2 row in the same
transaction. Secret material (API keys, OAuth client secrets)
NEVER enters this store — it lives encrypted in ``connections`` and is committed
in the same write transaction as the service definition so definitions and
credentials cannot diverge.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import zstandard
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import LargeBinary, delete, or_, select, type_coerce
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from omnigent.db.account_authority import lock_account, require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlConnection, SqlPreference, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.blind_secret_store import BlindRequestConflict, settle_saved
from omnigent.stores.credential_store.secret_cipher import SecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import (
    _check_encrypted_size,
    _enc_context,
)
from omnigent.stores.proactive_agent_settings_store import WORKSPACE_SETTINGS_USER

_logger = logging.getLogger(__name__)

_KEY_PREFIX = "mcp_services.v1."
_POLICY_PREFIX = "mcp_services.v2."
_ANY_REVISION = object()
_LOCK_KEY = "mcp_services.__lock__"

# Keep every serialized service row comfortably under the 16,383-byte DB value cap.
MAX_STORED_SERVICE_BYTES = 16_000
_MAX_DECODED_BYTES = 4 * MAX_STORED_SERVICE_BYTES


class ServiceConflictError(Exception):
    """Raised when an atomic create/takeover collides with an existing service."""


class ServiceCapacityError(Exception):
    """Raised when adding a new service would exceed the configured service cap."""


class CredentialClearRequiredError(Exception):
    """Raised when a write would remove an existing credential without explicit clear."""


@dataclass(frozen=True)
class BlindCredentialCompletion:
    session_id: str
    request_id: str
    actor: str
    submission: str
    selection_handle: str | None = None


@dataclass(frozen=True)
class CredentialWriteOp:
    """One encrypted ``connections`` row mutation committed with a service write."""

    provider: str
    action: Literal["upsert", "delete"]
    secret: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class StoredOAuthConfig(BaseModel):
    """Non-secret OAuth metadata persisted with a Settings-managed MCP service."""

    model_config = ConfigDict(extra="forbid")
    authorize_url: str
    token_url: str
    client_id: str
    client_secret_env: str | None = None
    scopes: list[str] = Field(default_factory=list)
    resource: str | None = None
    registration_url: str | None = None
    redirect_uri: str | None = None


class StoredMcpService(BaseModel):
    """Non-secret service definition persisted in the ``preferences`` table."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    url: str = Field(min_length=1, max_length=2048)
    auth: Literal["none", "bearer", "oauth", "github", "databricks", "env", "api_key"] = "none"
    token_env: str | None = None
    header: str = Field(default="Authorization", pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
    header_format: Literal["bearer", "raw"] = "bearer"
    oauth: StoredOAuthConfig | None = None
    allowed_users: list[str] | None = None
    tools: list[str] = Field(default_factory=list)
    tool_mode: Literal["fixed", "automatic"] = "fixed"
    excluded_tools: list[str] = Field(default_factory=list, repr=False)
    policy_generation: str = ""
    default: bool = False
    allow_http: bool = False
    apps_enabled: bool = False
    timeout: int = Field(default=60, ge=1, le=300)


def _service_key(service_id: str) -> str:
    return f"{_KEY_PREFIX}{service_id}"


def _service_rows():
    return or_(
        SqlPreference.key.startswith(_KEY_PREFIX, autoescape=True),
        SqlPreference.key.startswith(_POLICY_PREFIX, autoescape=True),
    )


def _serialized_rows(record: StoredMcpService) -> tuple[str, str | None]:
    """A v1 reader must see a valid override even for an empty non-OAuth service."""
    automatic = record.tool_mode == "automatic"
    disabled = automatic or (not record.tools and record.auth != "oauth")
    legacy = record.model_dump(exclude={"tool_mode", "excluded_tools", "policy_generation"})
    if disabled:
        # The previous reader requires a nonempty array. No account is permitted,
        # and an empty string cannot match a callable MCP name.
        legacy.update(tools=[""], allowed_users=[], default=False)
    projection = json.dumps(legacy, separators=(",", ":"), ensure_ascii=False)
    full = (
        record.model_dump_json()
        if (disabled or record.excluded_tools or record.policy_generation)
        else None
    )
    if any(len(value.encode()) > MAX_STORED_SERVICE_BYTES for value in (projection, full or "")):
        raise ValueError(
            f"MCP service definition exceeds the {MAX_STORED_SERVICE_BYTES}-byte limit"
        )
    return projection, full


def mcp_service_revision(record: StoredMcpService | None) -> str | None:
    """Bind a pending credential write to the exact stored service definition."""
    if record is None:
        return None
    return hashlib.sha256(record.model_dump_json().encode()).hexdigest()


def _credential_revision(db: Session, provider: str, *, locked: bool) -> str | None:
    stmt = select(SqlConnection.secret_enc, SqlConnection.metadata_json).where(
        SqlConnection.workspace_id == current_workspace_id(),
        SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
        SqlConnection.provider == provider,
        SqlConnection.account_id == "",
    )
    row = db.execute(stmt.with_for_update() if locked else stmt).one_or_none()
    if row is None:
        return None
    return hashlib.sha256(json.dumps(list(row)).encode()).hexdigest()


def _decode_row(raw: bytes | str | memoryview | None) -> StoredMcpService | None:
    if raw is None:
        return None
    try:
        text = decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
        if not text:
            return None
        return StoredMcpService.model_validate(json.loads(text))
    except (ValueError, TypeError, zstandard.ZstdError):
        _logger.warning("mcp_service_store: skipping unreadable stored service row")
        return None


def _authoritative(service_id: str, rows: dict[str, bytes]) -> StoredMcpService | None:
    policy_key = _POLICY_PREFIX + service_id
    key = policy_key if policy_key in rows else _service_key(service_id)
    if key not in rows:
        return None
    record = _decode_row(rows[key])
    if record is None or record.id != service_id:
        # Dropping an unreadable override could expose a same-name file service.
        raise ValueError("Unreadable MCP service override")
    if key == policy_key:
        # Older servers can replace or delete just v1. Neither the remaining
        # policy nor the new projection is safe to activate in isolation.
        projection, _ = _serialized_rows(record)
        try:
            legacy = decode(
                rows.get(_service_key(service_id)), max_decoded_bytes=_MAX_DECODED_BYTES
            )
        except (ValueError, TypeError, zstandard.ZstdError):
            legacy = None
        if legacy != projection:
            raise ServiceConflictError("MCP service policy and legacy definition disagree.")
    return record


def _current(session: Session, service_id: str) -> StoredMcpService | None:
    stmt = select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary)).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
        SqlPreference.key.in_((_service_key(service_id), _POLICY_PREFIX + service_id)),
    )
    try:
        return _authoritative(service_id, dict(session.execute(stmt).tuples().all()))
    except ServiceConflictError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc


def _revoke_user_grants(session: Session, workspace_id: int, providers: Collection[str]) -> None:
    # Match callback lock order. After pending consents are invalidated a separate
    # statement sees any grant committed while waiting for the pending row lock.
    for provider in sorted(providers, key=lambda p: not p.startswith("mcp-pending:")):
        session.execute(
            delete(SqlConnection).where(
                SqlConnection.workspace_id == workspace_id,
                SqlConnection.provider == provider,
            )
        )


class McpServiceStore:
    """CRUD store for server-wide admin-managed MCP services."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.mcp_service_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.mcp_service_store",
            immediate=True,
        )

    def list(self) -> list[StoredMcpService]:
        """Return every stored service in the current workspace, sorted by id."""
        stmt = (
            select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary))
            .where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                _service_rows(),
            )
            .order_by(SqlPreference.key)
        )
        with self._session("list_mcp_services") as session:
            rows = session.execute(stmt).tuples().all()
        services: list[StoredMcpService] = []
        by_key = dict(rows)
        for service_id in sorted({key.rsplit(".", 1)[1] for key in by_key}):
            try:
                parsed = _authoritative(service_id, by_key)
            except (ValueError, ServiceConflictError):
                # Keep this ID reserved and deny all accounts without disabling
                # unrelated services. Invalid rows cannot be edited via get().
                parsed = StoredMcpService(
                    id=service_id,
                    title="Unreadable service",
                    url="https://disabled.invalid",
                    allowed_users=[],
                    tools=[],
                )
            if parsed is not None:
                services.append(parsed)
        return services

    def revision_fingerprint(self) -> tuple[tuple[str, bytes], ...]:
        """Return a coherent snapshot key of stored services and admin credentials."""
        ws_id = current_workspace_id()
        pref_stmt = (
            select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary))
            .where(
                SqlPreference.workspace_id == ws_id,
                SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                _service_rows(),
            )
            .order_by(SqlPreference.key)
        )
        conn_stmt = (
            select(SqlConnection.provider, SqlConnection.updated_at, SqlConnection.metadata_json)
            .where(
                SqlConnection.workspace_id == ws_id,
                SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
                SqlConnection.account_id == "",
            )
            .order_by(SqlConnection.provider)
        )
        with self._session("mcp_services_fingerprint") as session:
            pref_rows = session.execute(pref_stmt).tuples().all()
            conn_rows = session.execute(conn_stmt).tuples().all()
        entries: list[tuple[str, bytes]] = [
            (key, bytes(raw) if raw is not None else b"") for key, raw in pref_rows
        ]
        for provider, updated_at, meta_json in conn_rows:
            if provider.startswith(("mcp-svc-key:", "mcp-svc-oauth:")):
                entries.append(
                    (
                        f"conn:{provider}",
                        f"{updated_at}:{meta_json or ''}".encode(),
                    )
                )
        return tuple(entries)

    def set_default(
        self,
        service_id: str,
        is_default: bool,
        *,
        actor: str | None = None,
        require_admin: bool = False,
    ) -> StoredMcpService | None:
        """Atomically update only ``default`` on an existing stored service row.

        Reads the current row under the workspace MCP lock so concurrent edits are
        preserved and concurrent deletes are never resurrected. Returns ``None``
        when no Settings row exists for *service_id*.
        """
        workspace_id = current_workspace_id()
        target_key = _service_key(service_id)
        updated_holder: list[StoredMcpService | None] = [None]

        def write(session: Session) -> None:
            self._check_actor(session, actor=actor, require_admin=require_admin)
            self._lock_workspace_mcp(session, workspace_id)
            existing = _current(session, service_id)
            if existing is None:
                updated_holder[0] = None
                return
            updated = existing.model_copy(update={"default": bool(is_default)})
            serialized, full = _serialized_rows(updated)
            self._write_row(session, target_key, serialized)
            if full is not None:
                self._write_row(session, _POLICY_PREFIX + service_id, full)
            updated_holder[0] = updated

        run_write_transaction(
            self._session_immediate,
            "set_mcp_service_default",
            write,
        )
        return updated_holder[0]

    def get(self, service_id: str) -> StoredMcpService | None:
        """Return one stored service by *service_id*, or ``None``."""
        with self._session("get_mcp_service") as session:
            return _current(session, service_id)

    def credential_revision(self, provider: str) -> str | None:
        with self._session("mcp_credential_revision") as session:
            return _credential_revision(session, provider, locked=False)

    def execution_binding(
        self, service_id: str, user_id: str, provider: str | None
    ) -> tuple[str | None, str | None] | None:
        """Read one service and the effective grant in the same SQL statement."""
        workspace = current_workspace_id()
        keys = (_service_key(service_id), _POLICY_PREFIX + service_id)
        values = [
            select(type_coerce(SqlPreference.value, LargeBinary))
            .where(
                SqlPreference.workspace_id == workspace,
                SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                SqlPreference.key == key,
            )
            .scalar_subquery()
            for key in keys
        ]
        statement = select(*values)
        if provider is not None:
            statement = statement.add_columns(
                SqlConnection.secret_enc,
                SqlConnection.metadata_json,
                SqlConnection.created_at,
                SqlConnection.updated_at,
            ).where(
                SqlConnection.workspace_id == workspace,
                SqlConnection.user_id == user_id,
                SqlConnection.provider == provider,
                SqlConnection.account_id == "",
            )
        with self._session("mcp_execution_binding") as session:
            row = session.execute(statement).one_or_none()
        if row is None:
            return None
        rows = {key: raw for key, raw in zip(keys, row[:2], strict=True) if raw is not None}
        try:
            revision = mcp_service_revision(_authoritative(service_id, rows))
        except ServiceConflictError:
            return None
        grant = hashlib.sha256(json.dumps(row[2:]).encode()).hexdigest() if provider else None
        return revision, grant

    def upsert(
        self,
        record: StoredMcpService,
        *,
        actor: str | None = None,
        require_admin: bool = False,
    ) -> StoredMcpService:
        """Create or replace one stored service row."""
        return self.upsert_with_credentials(record, actor=actor, require_admin=require_admin)

    def connection_exists(self, provider: str) -> bool:
        """Return whether a workspace-settings credential row exists (no cipher needed)."""
        stmt = select(SqlConnection.provider).where(
            SqlConnection.workspace_id == current_workspace_id(),
            SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
            SqlConnection.provider == provider,
            SqlConnection.account_id == "",
        )
        with self._session("check_mcp_connection") as session:
            return session.scalar(stmt) is not None

    def upsert_with_credentials(
        self,
        record: StoredMcpService,
        *,
        actor: str | None = None,
        require_admin: bool = False,
        credential_ops: Collection[CredentialWriteOp] = (),
        cipher: SecretCipher | None = None,
        if_absent: bool = False,
        file_service_ids: Collection[str] = (),
        max_services: int | None = None,
        require_explicit_clear_for: Collection[str] = (),
        revoke_user_providers: Collection[str] = (),
        blind_completion: BlindCredentialCompletion | None = None,
        expected_revision: str | object | None = _ANY_REVISION,
    ) -> StoredMcpService:
        """Atomically persist *record* and encrypted credentials in one transaction."""
        serialized, full = _serialized_rows(record)

        workspace_id = current_workspace_id()
        dialect_name = self._engine.dialect.name
        prepared_ops: list[tuple[str, Literal["upsert", "delete"], str | None, str]] = []
        for op in credential_ops:
            if op.action == "upsert":
                if cipher is None or op.secret is None:
                    raise ValueError("A server encryption key is required to save secrets")
                ctx = _enc_context(workspace_id, WORKSPACE_SETTINGS_USER, op.provider, "")
                enc = cipher.encrypt(json.dumps(op.secret), context=ctx)
                _check_encrypted_size(enc, dialect_name)
                meta_json = json.dumps(op.metadata, separators=(",", ":"))
                prepared_ops.append((op.provider, "upsert", enc, meta_json))
            else:
                prepared_ops.append((op.provider, "delete", None, "{}"))

        file_ids = set(file_service_ids)
        target_key = _service_key(record.id)
        explicit_clear_guards = tuple(require_explicit_clear_for)
        revoke_providers = tuple(revoke_user_providers)

        def write(session: Session) -> None:
            self._check_actor(session, actor=actor, require_admin=require_admin)
            self._lock_workspace_mcp(session, workspace_id)

            if expected_revision is not _ANY_REVISION and (
                mcp_service_revision(_current(session, record.id)) != expected_revision
            ):
                raise ServiceConflictError("MCP settings changed. Reload before saving.")

            if blind_completion is not None:
                if actor is None or actor != blind_completion.actor or record.auth != "api_key":
                    raise BlindRequestConflict
                target = settle_saved(
                    session,
                    blind_completion.session_id,
                    blind_completion.request_id,
                    actor,
                    blind_completion.submission,
                    blind_completion.selection_handle,
                )
                current = _current(session, record.id)
                if (
                    target.service_id != record.id
                    or target.destination != record.url
                    or target.revision != mcp_service_revision(current)
                    or len(credential_ops) != 1
                    or target.credential_revision
                    != _credential_revision(
                        session, next(iter(credential_ops)).provider, locked=True
                    )
                ):
                    raise BlindRequestConflict

            if explicit_clear_guards:
                present = (
                    session.execute(
                        select(SqlConnection.provider).where(
                            SqlConnection.workspace_id == workspace_id,
                            SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
                            SqlConnection.provider.in_(explicit_clear_guards),
                            SqlConnection.account_id == "",
                        )
                    )
                    .scalars()
                    .first()
                )
                if present is not None:
                    raise CredentialClearRequiredError(
                        "Pass clear_secret=true to remove the saved credential when changing "
                        "auth mode."
                    )

            if if_absent or max_services is not None:
                existing_keys = set(
                    session.execute(
                        select(SqlPreference.key).where(
                            SqlPreference.workspace_id == workspace_id,
                            SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                            _service_rows(),
                        )
                    )
                    .scalars()
                    .all()
                )
                existing_ids = {k.rsplit(".", 1)[1] for k in existing_keys}
                if if_absent and (record.id in existing_ids or record.id in file_ids):
                    raise ServiceConflictError(f"A service with ID {record.id!r} already exists.")
                if max_services is not None:
                    total = len(existing_ids | file_ids | {record.id})
                    if total > max_services:
                        raise ServiceCapacityError(
                            f"Maximum of {max_services} MCP services reached."
                        )

            if if_absent:
                try:
                    session.add(
                        SqlPreference(
                            user_id=WORKSPACE_SETTINGS_USER,
                            key=target_key,
                            value=serialized,
                        )
                    )
                    session.flush()
                except IntegrityError as exc:
                    raise ServiceConflictError(
                        f"A service with ID {record.id!r} already exists."
                    ) from exc
            else:
                self._write_row(session, target_key, serialized)

            if full is not None:
                self._write_row(session, _POLICY_PREFIX + record.id, full)
            elif not if_absent:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == workspace_id,
                        SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                        SqlPreference.key == _POLICY_PREFIX + record.id,
                    )
                )

            now = now_epoch()
            for provider, action, secret_enc, meta_json in prepared_ops:
                if action == "delete":
                    session.execute(
                        delete(SqlConnection).where(
                            SqlConnection.workspace_id == workspace_id,
                            SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
                            SqlConnection.provider == provider,
                            SqlConnection.account_id == "",
                        )
                    )
                else:
                    assert secret_enc is not None
                    pk = (workspace_id, WORKSPACE_SETTINGS_USER, provider, "")
                    row = session.get(SqlConnection, pk)
                    if row is None:
                        session.add(
                            SqlConnection(
                                user_id=WORKSPACE_SETTINGS_USER,
                                provider=provider,
                                account_id="",
                                secret_enc=secret_enc,
                                metadata_json=meta_json,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                    else:
                        row.secret_enc = secret_enc
                        row.metadata_json = meta_json
                        row.updated_at = now

            _revoke_user_grants(session, workspace_id, revoke_providers)

        run_write_transaction(self._session_immediate, "upsert_mcp_service", write)
        return record

    def delete(
        self,
        service_id: str,
        *,
        actor: str | None = None,
        require_admin: bool = False,
    ) -> bool:
        """Remove one stored service row. Returns ``True`` when a row was deleted."""
        return self.delete_with_credentials(service_id, actor=actor, require_admin=require_admin)

    def delete_with_credentials(
        self,
        service_id: str,
        *,
        actor: str | None = None,
        require_admin: bool = False,
        credential_providers: Collection[str] = (),
        revoke_user_providers: Collection[str] = (),
    ) -> bool:
        """Atomically delete *service_id* and its associated credential rows in one transaction."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            self._check_actor(session, actor=actor, require_admin=require_admin)
            self._lock_workspace_mcp(session, workspace_id)
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == workspace_id,
                        SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                        SqlPreference.key.in_(
                            (_service_key(service_id), _POLICY_PREFIX + service_id)
                        ),
                    )
                ),
            )
            deleted = (result.rowcount or 0) > 0
            if deleted and credential_providers:
                for provider in credential_providers:
                    session.execute(
                        delete(SqlConnection).where(
                            SqlConnection.workspace_id == workspace_id,
                            SqlConnection.user_id == WORKSPACE_SETTINGS_USER,
                            SqlConnection.provider == provider,
                            SqlConnection.account_id == "",
                        )
                    )
            if deleted:
                _revoke_user_grants(session, workspace_id, revoke_user_providers)
            return deleted

        return run_write_transaction(self._session_immediate, "delete_mcp_service", write)

    def _lock_workspace_mcp(self, session: Session, workspace_id: int) -> None:
        """Serialize workspace-wide MCP service mutations across concurrent admins."""
        dialect = self._engine.dialect.name
        if dialect == "sqlite":
            # ``self._session_immediate`` already holds SQLite's RESERVED write lock.
            return
        values = {
            "workspace_id": workspace_id,
            "user_id": WORKSPACE_SETTINGS_USER,
            "key": _LOCK_KEY,
            "value": "1",
        }
        if dialect == "mysql":
            stmt: Insert = mysql_insert(SqlPreference).values(**values).prefix_with("IGNORE")
        else:
            stmt = pg_insert(SqlPreference).values(**values).on_conflict_do_nothing()
        session.execute(stmt)
        session.execute(
            select(SqlPreference.key)
            .where(
                SqlPreference.workspace_id == workspace_id,
                SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                SqlPreference.key == _LOCK_KEY,
            )
            .with_for_update()
        ).scalar_one_or_none()

    def _check_actor(
        self,
        session: Session,
        *,
        actor: str | None,
        require_admin: bool,
    ) -> None:
        if actor is None and not require_admin:
            return
        require_active_account(session, actor)
        if require_admin and actor is not None:
            row = lock_account(session, actor)
            if row is not None and not row.is_admin:
                raise OmnigentError(
                    "Admin privileges required to manage MCP services",
                    code=ErrorCode.FORBIDDEN,
                )

    def _write_row(self, session: Session, key: str, value: str) -> None:
        values = {
            "workspace_id": current_workspace_id(),
            "user_id": WORKSPACE_SETTINGS_USER,
            "key": key,
            "value": value,
        }
        dialect = self._engine.dialect.name
        stmt: Insert
        if dialect == "mysql":
            stmt = (
                mysql_insert(SqlPreference).values(**values).on_duplicate_key_update(value=value)
            )
        else:
            insert = sqlite_insert if dialect == "sqlite" else pg_insert
            stmt = (
                insert(SqlPreference)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["workspace_id", "user_id", "key"],
                    set_={"value": value},
                )
            )
        session.execute(stmt)
