"""SQLAlchemy table definitions for the omnigent database."""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Double,
    Float,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    event,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.mysql import BINARY as MySQLBinary
from sqlalchemy.dialects.mysql import MEDIUMBLOB as MySQLMediumBlob
from sqlalchemy.dialects.mysql import VARCHAR as MySQLVarchar
from sqlalchemy.dialects.postgresql import VARCHAR as PGVarchar
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from omnigent.db.bounded_binary import BoundedBinary
from omnigent.db.compression import CompressedText
from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, EnvelopedJSON, EnvelopedText
from omnigent.entities.comment import COMMENT_ANCHOR_MAX_STORED_BYTES
from omnigent.util.uuid import InvalidUuidError as InvalidUuidError
from omnigent.util.uuid import normalize_uuid as normalize_uuid
from omnigent.util.uuid import uuid_to_bytes as uuid_to_bytes

if TYPE_CHECKING:
    from sqlalchemy import Connection, Dialect, Table
    from sqlalchemy.sql.compiler import DDLCompiler
    from sqlalchemy.sql.ddl import BaseDDLElement
    from sqlalchemy.sql.schema import SchemaItem

# 32-byte sha256 digest column. LargeBinary → BYTEA (Postgres) / BLOB (SQLite),
# but MySQL cannot index a BLOB without a key-prefix length, so use fixed-length
# BINARY(32) there — an exact fit for the digest and fully indexable.
_CKSUM32 = LargeBinary(32).with_variant(MySQLBinary(32), "mysql")

# MySQL stores these documents as BLOB (at most 65,535 bytes), so writes that
# compress past that fail before reaching MySQL. Other dialects keep the uncapped codec.
_MYSQL_BLOB_TEXT = CompressedText().with_variant(CompressedText(max_stored_bytes=65_535), "mysql")


class Uuid16(TypeDecorator[str]):
    """A uuid stored as 16 raw bytes, presented to Python as bare 32-char hex.

    Our ids are opaque 128-bit uuid4s stored as raw bytes — ``BYTEA``
    (PostgreSQL), ``BLOB`` (SQLite / D1), fixed-length ``BINARY(16)`` (MySQL,
    where a BLOB is not indexable without a key-prefix length). The rest of
    the system keeps the readable bare 32-char hex form (entities, JSON
    blobs, URLs, the FTS mirror), so this type converts at the column
    boundary and nothing else has to change. Binds accept bare, dashed, or
    legacy-prefixed uuids; results always come back as bare lowercase hex.
    Result values guard the same driver variance ``CompressedText`` does:
    ``bytes``, ``memoryview`` (some drivers), or ``str`` (already hex).

    Malformed binds raise ``InvalidUuidError``, wrapped by SQLAlchemy in
    ``StatementError``. The server maps these invalid URL ids to a 404.
    """

    impl = LargeBinary(16)
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "mysql":
            return dialect.type_descriptor(MySQLBinary(16))
        return dialect.type_descriptor(LargeBinary(16))

    def process_bind_param(self, value: str | uuid.UUID | None, dialect: object) -> bytes | None:
        del dialect
        if value is None:
            return None
        return uuid_to_bytes(value)

    def process_result_value(
        self, value: bytes | memoryview | str | None, dialect: object
    ) -> str | None:
        del dialect
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return bytes(value).hex()


class OmnigentBase(DeclarativeBase):
    """Declarative base for the Omnigent operational tables.

    Covers agents, files, users, tokens, session permissions,
    conversation metadata, comments, policies, hosts, and daily costs.
    Grouped under their own ``metadata`` so schema creation and Alembic
    autogenerate can target the Omnigent side independently of the
    conversation tables.
    """


class ConversationBase(DeclarativeBase):
    """Declarative base for the conversation tables.

    Covers ``conversations``, ``conversation_items``, and
    ``conversation_labels`` — the user-facing conversation surface
    (the Agent-Platform-side tables). Kept under their own ``metadata``
    so they can be created and, when ``conversation_storage_location``
    is configured, hosted on a separate physical database from the
    Omnigent tables.
    """


# Default workspace id stamped on every row and used as the leading
# member of every composite primary key. 0 is the single-workspace /
# unassigned sentinel: with no workspace bound to the request, all rows
# live in workspace 0.
DEFAULT_WORKSPACE_ID = 0

# Ambient per-request workspace id. Stores are process-wide singletons, so
# the active workspace can't ride on the store instance — it lives here.
# OSS leaves this at the default (single-workspace 0); a multi-tenant
# deployment (e.g. universe) sets it per request from the authenticated
# context (via ``workspace_scope`` in middleware). Reads and inserts
# resolve it through ``current_workspace_id()`` so the same store code
# scopes to the caller's workspace without threading the id through every
# signature — keeping this file byte-identical across deployments.
_current_workspace_id: ContextVar[int] = ContextVar(
    "omnigent_workspace_id", default=DEFAULT_WORKSPACE_ID
)


def current_workspace_id() -> int:
    """Return the workspace id bound to the active request/context.

    Defaults to :data:`DEFAULT_WORKSPACE_ID` (0) — the single-workspace OSS
    deployment. Multi-tenant deployments set it per request so every
    primary-key lookup, filter, and insert scopes to that workspace.
    """
    return _current_workspace_id.get()


@contextlib.contextmanager
def workspace_scope(workspace_id: int) -> Iterator[None]:
    """Bind *workspace_id* for the duration of the ``with`` block.

    Used by multi-tenant request middleware (and tests) to scope all
    store access to one workspace; resets to the prior value on exit so
    nested / concurrent contexts don't leak.
    """
    token = _current_workspace_id.set(workspace_id)
    try:
        yield
    finally:
        _current_workspace_id.reset(token)


AGENT_KIND_SERVER = "server"
AGENT_KIND_USER = "user"

POLICY_SCOPE_DEFAULT = "default"
POLICY_SCOPE_SESSION = "session"


class SqlCustomAgent(OmnigentBase):
    """Private library entries; never operator-trusted runtime templates."""

    __tablename__ = "custom_agents"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(256))
    name: Mapped[str] = mapped_column(String(256))
    description: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    harness: Mapped[str] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # JSON-encoded list of member dicts. NULL until projected from the bundle.
    members: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    bundle_location: Mapped[str] = mapped_column(String(512))
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    __table_args__ = (Index("ix_custom_agents_owner", "workspace_id", "owner_id", "deleted_at"),)


class SqlAgent(OmnigentBase):
    """
    SQLAlchemy model for the ``agents`` table.

    Each row represents a registered agent in the system.

    :param id: Unique agent identifier, e.g. ``"ag_0f1a2b3c..."``.
    :param created_at: Unix epoch seconds when the agent was created.
    :param name: Human-readable agent name. Registered template
        agents require unique names; session-scoped copies may reuse
        the same name across different sessions.
    :param bundle_location: Artifact store key for the current bundle.
        Content-addressed (SHA-256 hex), e.g.
        ``"ag_abc123/a1b2c3d4e5f6..."``.
    :param version: Monotonic version counter. Starts at 1, incremented
        on each update via ``PUT /api/agents/{id}``.
    :param kind: ``"server"`` for server-wide agents (built-ins, ``--agent``);
        ``"user"`` for agents users upload or install.
    :param description: Optional free-text description of the agent's
        purpose. ``None`` when not provided.
    :param updated_at: Unix epoch seconds of the last update, or
        ``None`` if the agent has never been updated.
    :param created_by: Identity of the user who created a session-scoped
        agent, used to restrict agent-code mutation to its owner. ``None``
        for template agents, single-user mode, and rows created before this
        column existed (an unowned session-scoped agent is admin-only to
        mutate).
    :param project_id: The project a project-scoped agent belongs to, or
        ``None`` for a personal or server agent. Only Factory code uses it, and
        some databases don't have the column yet, so ordinary agent queries
        must never name it. The column is deferred: agent reads don't select
        it, Factory code loads it with ``undefer``, and reading it without
        loading it raises an error instead of running another query. It has no
        default, and ``evaluates_none()`` leaves it out of an INSERT when it
        isn't set; otherwise SQLAlchemy writes an explicit NULL for every
        nullable column without a default. Setting it, even to ``None``, still
        writes it.
    """

    __tablename__ = "agents"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(256))
    bundle_location: Mapped[str] = mapped_column(String(512))
    version: Mapped[int] = mapped_column(Integer, default=1)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # AGENT_KIND: server=1, user=2). The store converts to/from the
    # string name at the row↔entity boundary.
    kind: Mapped[int] = mapped_column(SmallInteger)
    description: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Owner of a user agent (the creating user). Gates agent-code mutation to
    # the owner; NULL for server agents and pre-migration rows (an unowned
    # user agent is admin-only).
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # The project a project-scoped agent belongs to; NULL for a personal or server
    # agent. Relates to ``projects.id`` with no database foreign key. Ordinary
    # agent queries never name it; see the class docstring.
    project_id: Mapped[str | None] = mapped_column(
        Uuid16().evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_agents_kind"),
        Index("ix_agents_created_at", "workspace_id", "created_at", "id"),
        # Template agents have unique names; session-scoped agents (kind=2)
        # may reuse the same name. That "unique only within the template set"
        # rule can't be a partial unique index (MySQL has none), so it is
        # enforced in the store (SqlAlchemyAgentStore.create). This plain index
        # backs the (workspace_id, name, kind) lookup that check and get_by_name
        # do — kind is included so the seek skips same-named session copies
        # straight to the template row.
        Index("ix_agents_name", "workspace_id", "name", "kind", "id"),
        # Keyset listing of one user's own agents, newest first: equality on
        # kind and created_by, order on created_at, primary-key tie-break.
        Index(
            "ix_agents_kind_owner_created",
            "workspace_id",
            "kind",
            "created_by",
            "created_at",
            "id",
        ),
        # One owner's agents split by project, each newest first: personal agents
        # (``project_id IS NULL``) and one project's agents.
        Index(
            "ix_agents_owner_project_created",
            "workspace_id",
            "kind",
            "created_by",
            "project_id",
            "created_at",
            "id",
        ),
    )


class SqlFile(OmnigentBase):
    """
    SQLAlchemy model for the ``files`` table.

    Each row represents an uploaded file tracked by the system.

    :param id: Unique file identifier, e.g. ``"file_a1b2c3d4..."``.
    :param created_at: Unix epoch seconds when the file record was
        created.
    :param filename: Original filename as provided by the uploader,
        max 512 characters. e.g. ``"report.pdf"``.
    :param bytes: Size of the file in bytes.
    :param content_type: MIME type of the file, e.g.
        ``"application/pdf"``. ``None`` when not provided.
    :param blob_key: Artifact-store key for this row's bytes. Normally
        equals ``id``; a forked row points it at the source row's blob
        so the fork shares the bytes instead of duplicating them.
        NULL on pre-``blob_key`` rows, read as ``COALESCE(blob_key, id)``.
    """

    __tablename__ = "files"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(512))
    bytes: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(256), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Artifact-store key for the bytes. NULL means "under id" (pre-blob_key
    # rows); a fork copy sets it to the source's blob so many rows share one
    # blob. Read as COALESCE(blob_key, id); reference-count it before deleting
    # the blob so a fork's shared bytes survive the source's deletion.
    blob_key: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Opaque JSON metadata about the original upload; never SQL-filtered.
    source_metadata: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # Files are only ever listed per session (WHERE session_id = ?),
        # so a session-scoped composite is the only index needed. There is
        # no session-less "all files" listing.
        Index(
            "ix_files_session_id_created_at",
            "workspace_id",
            "session_id",
            "created_at",
            "id",
        ),
    )


class SqlUser(OmnigentBase):
    """
    SQLAlchemy model for the ``users`` table.

    Each row represents a user. In header / OIDC modes, ``id`` is
    the upstream identity (email or ``"local"``); the row is
    upserted on first sight and ``password_hash`` stays ``NULL``.
    In ``accounts`` mode, rows are created explicitly by the admin
    or via invite redemption with a populated ``password_hash``.

    :param id: User identifier — email in header/OIDC modes, chosen
        username in accounts mode, ``"local"`` in single-user.
    :param is_admin: When ``True``, the user bypasses all
        permission checks. ``False`` by default.
    :param password_hash: argon2id hash of the user's password.
        ``NULL`` for users created via header/OIDC modes (their
        password is the upstream IdP's).
    :param created_at: Unix epoch seconds when the row was inserted.
        Populated for accounts-mode users; ``NULL`` for legacy rows
        backfilled by the original permissions migration.
    :param last_login_at: Unix epoch seconds of the most recent
        successful ``/auth/login`` (accounts mode). ``NULL`` until
        the first login.
    :param background_session_titles_enabled: Typed Server-side preference;
        ``NULL`` and ``True`` enable automatic titles, ``False`` opts out.
    :param preferences: Versioned JSON envelope for cross-device user
        preferences. ``NULL`` means the user has never initialized synced
        preferences; an envelope with empty ``settings`` means they explicitly
        initialized and are using all defaults.
    """

    __tablename__ = "users"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    deleted_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_login_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Opaque JSON, never SQL-filtered. Compression keeps shortcut/button
    # payloads compact without leaking persistence details into API callers.
    preferences: Mapped[str | None] = mapped_column(
        CompressedText,
        nullable=True,
        deferred=True,
    )


class _PreferenceText(CompressedText):
    impl = LargeBinary().with_variant(MySQLMediumBlob(), "mysql")
    cache_ok = True


class SqlPreference(OmnigentBase):
    """Named user preferences, scoped to a workspace and stored as opaque JSON."""

    __tablename__ = "preferences"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(_PreferenceText, nullable=False)


class SqlAccountToken(OmnigentBase):
    """
    SQLAlchemy model for the ``account_tokens`` table.

    Backs both invite tokens (admin-issued, allow self-serve
    registration) and magic-login tokens (CLI-minted, hand off a
    signed-in session into the web UI). Both have the same
    short-TTL single-use lifecycle, so they share one table.

    :param id: Opaque random token string (43+ URL-safe base64
        chars). This is the secret — the user presents it as a
        query param. Stored verbatim because we need
        constant-time lookup; rotation = delete + recreate.
    :param kind: ``"invite"`` (anyone can redeem; creates a new
        user) or ``"magic"`` (the bound ``user_id`` is signed in).
    :param user_id: For ``magic``, the user the token signs in as.
        For ``invite``, ``NULL`` (the username is chosen at
        redemption time).
    :param created_by: User id of the admin who issued an invite
        (``NULL`` for magic tokens, which are self-issued).
    :param created_at: Unix epoch seconds when the token was
        minted. ``expires_at = created_at + ttl_seconds``.
    :param expires_at: Unix epoch seconds when the token stops
        being redeemable. Single-use enforcement is via
        ``redeemed_at``, this just bounds the window.
    :param redeemed_at: Unix epoch seconds when the token was
        consumed. ``NULL`` until then. After being set, the token
        is dead — redeem checks this column atomically.
    :param invited_is_admin: For invite tokens, whether the
        resulting user should be created with admin rights. False
        for magic tokens.
    """

    __tablename__ = "account_tokens"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ACCOUNT_TOKEN_KIND: invite=1, magic=2). The store converts to/from
    # the string name at the row↔entity boundary.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    redeemed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invited_is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_account_tokens_kind"),
        Index("ix_account_tokens_expires_at", "workspace_id", "expires_at", "id"),
    )


class SqlConnection(OmnigentBase):
    """
    SQLAlchemy model for the ``connections`` table.

    One row per ``(workspace_id, user_id, provider, account_id)`` recording a
    user's connected third-party integration (GitHub App today; MCP connectors
    later). Backs the "Connect …" flows and the per-user sandbox credential
    broker that vends the secret to managed sandboxes on demand.

    The secret material is stored as one encrypted JSON blob
    (:attr:`secret_enc`, AWS KMS ciphertext via
    :class:`omnigent.stores.credential_store.secret_cipher.KmsSecretCipher`)
    so any provider's secret shape fits without a schema change — plaintext
    never touches the database.
    Non-secret provider metadata (login, ids, scopes, expiries) lives in
    :attr:`metadata_json`. See ``designs/CREDENTIAL_STORE.md``.

    :param user_id: The omnigent user the connection belongs to —
        email in header/OIDC modes, username in accounts mode.
    :param provider: Integration provider key, e.g. ``"github"``.
    :param account_id: Provider account discriminator; ``""`` for the user's
        single account for that provider (in the PK so multi-account needs no
        migration).
    :param secret_enc: Encrypted JSON secret blob (all secret material).
    :param metadata_json: Non-secret provider metadata as a JSON object.
    :param created_at: Unix epoch seconds the connection was first made.
    :param updated_at: Unix epoch seconds of the last refresh/reconnect.
    """

    __tablename__ = "connections"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[str] = mapped_column(
        String(128), primary_key=True, nullable=False, server_default=""
    )
    # Both plain Text, deliberately (not CompressedText): secret_enc is KMS
    # ciphertext (base64) — high-entropy, so compression buys nothing — and
    # metadata_json is a small fixed set of provider fields (login, ids, scopes,
    # expiries), far below the size where zstd's framing overhead pays off.
    # Neither is filtered or pattern-matched in SQL.
    secret_enc: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlUserApiKey(OmnigentBase):
    """Personal API credentials, storing only a digest and display prefix."""

    __tablename__ = "user_api_keys"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    secret_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    scopes: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_used_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    regenerated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_user_api_keys_digest", "workspace_id", "secret_sha256", unique=True),
        Index("ix_user_api_keys_name", "workspace_id", "user_id", "name", unique=True),
        Index("ix_user_api_keys_owner", "workspace_id", "user_id"),
    )


class SqlDeviceGrant(OmnigentBase):
    """
    SQLAlchemy model for the ``device_grants`` table.

    Backs the generic OAuth 2.0 Device Authorization Grant (RFC 8628) —
    any browserless client (the Slack integration is the first, but the
    mechanism is not Slack-specific) obtains a delegated, per-user access
    token without a user credential passing through the client. One row per
    device-authorization request; it moves ``pending`` → ``approved`` /
    ``denied`` (browser consent) → ``redeemed`` (token issued) and can be
    ``revoked`` at any time.

    Secrets are stored **hashed** (never raw): the client's ``device_code``
    and the current ``refresh_token`` are HMAC-SHA256 digests, so a
    database read cannot recover a usable token.

    :param id: Opaque grant id (also the ``grant_id`` JWT claim on issued
        access tokens, used for revocation).
    :param device_code_hash: HMAC-SHA256 hex digest of the secret
        ``device_code`` the client polls with. Never store the raw code.
    :param user_code: Short human-readable code shown on the verification
        page (also carried in ``verification_uri_complete``).
    :param status: ``pending`` / ``approved`` / ``denied`` / ``redeemed`` /
        ``revoked`` (see :data:`omnigent.db.enum_codecs.DEVICE_GRANT_STATUS`).
    :param client_id: The RFC 8628 client identifier — a public string
        naming the requesting application (e.g. ``"slack"``), the same for
        every grant that application initiates. Shown on the consent page
        and recorded in the issued token's ``act`` claim for audit.
        Display/audit only — not a security-decision key.
    :param scope: Persisted authority; ``NULL`` only for first-party login
        grants, with device scopes including ``annotations:write``.
    :param user_id: The Omnigent identity that approved the grant, set at
        consent time. ``NULL`` while pending. The delegated token's ``sub``.
    :param refresh_token_hash: HMAC-SHA256 hex digest of the current
        refresh token. Rotated on every refresh; a presented token that no
        longer matches (and isn't the current one) is a reuse signal that
        revokes the grant.
    :param created_at: Unix epoch seconds when the grant was created.
    :param expires_at: Unix epoch seconds after which the ``device_code``
        can no longer be exchanged (the authorization request expires).
    :param approved_at: Unix epoch seconds when the grant was approved,
        starting its absolute lifetime clock. ``NULL`` until approved.
        Refresh is refused once ``approved_at`` is older than the absolute
        max lifetime, forcing periodic re-consent.
    :param last_polled_at: Unix epoch seconds of the last token-poll,
        used to enforce the RFC 8628 ``interval`` / ``slow_down``.
    """

    __tablename__ = "device_grants"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    device_code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    user_code: Mapped[str] = mapped_column(String(32), nullable=False)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # DEVICE_GRANT_STATUS). The store converts to/from the name at the
    # row↔entity boundary.
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    client_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scope: Mapped[str | None] = mapped_column(String(32), nullable=True)
    label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Digest of the just-superseded refresh token, kept only so a replay
    # of the previous token can be recognised as reuse (token theft) and
    # revoke the grant. Cleared on revoke.
    prev_refresh_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    approved_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_polled_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_used_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN (1, 2, 3, 4, 5)", name="ck_device_grants_status"),
        # Poll path looks up by device_code_hash; a top-level index keeps it
        # a point lookup rather than a partition scan.
        Index("ix_device_grants_device_code_hash", "workspace_id", "device_code_hash"),
        Index("ix_device_grants_user_code", "workspace_id", "user_code"),
        Index("ix_device_grants_expires_at", "workspace_id", "expires_at", "id"),
        # Refresh + revoke look up by the current / previous refresh-token
        # digest; index both so those paths stay point lookups.
        Index("ix_device_grants_refresh_hash", "workspace_id", "refresh_token_hash"),
        Index("ix_device_grants_prev_refresh_hash", "workspace_id", "prev_refresh_token_hash"),
    )


class SqlSessionPermission(OmnigentBase):
    """
    SQLAlchemy model for the ``session_permissions`` table.

    Junction table mapping ``(user_id, conversation_id)`` to a
    numeric permission level. PK is ``(user_id, conversation_id)``
    — optimized for the hot path ("list sessions I can access"
    = prefix scan on ``user_id``).

    The ``"__public__"`` sentinel ``user_id`` represents public
    read access to a session.

    :param user_id: The grantee, e.g. ``"alice@example.com"``
        or ``"__public__"`` for public access.
    :param conversation_id: The session being shared, e.g.
        ``"conv_e4f5a6b7..."``.
    :param level: Numeric permission level: ``1`` = read,
        ``2`` = edit, ``3`` = manage. Each level subsumes the
        ones below it (comparison is ``>=``).
    """

    __tablename__ = "session_permissions"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(
        String(128),
        primary_key=True,
    )
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    level: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint("level IN (1, 2, 3, 4)", name="ck_session_permissions_level"),
        # Lookups by conversation (get_session_owner) filter workspace_id +
        # conversation_id; user_id trails to complete the PK.
        Index(
            "ix_session_permissions_conversation_id",
            "workspace_id",
            "conversation_id",
            "user_id",
        ),
    )


class SqlAnnotationReceiver(OmnigentBase):
    """One browser-annotation receiving session per user and workspace."""

    __tablename__ = "annotation_receivers"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    session_archive_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    set_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_annotation_receivers_session", "workspace_id", "session_id"),)


class SqlAnnotationReceipt(OmnigentBase):
    """One durable Chrome batch identity, independent of grant-row retention."""

    __tablename__ = "annotation_receipts"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    grant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    batch_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    item_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    accepted_at: Mapped[int] = mapped_column(Integer, nullable=False)
    dispatch_phase: Mapped[str] = mapped_column(String(16), nullable=False)
    retry_required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())

    __table_args__ = (
        Index("ix_annotation_receipts_item", "workspace_id", "session_id", "item_id"),
    )


class SqlAnnotationGrantOwner(OmnigentBase):
    """Retain original owner after the credential grant row is purged."""

    __tablename__ = "annotation_grant_owners"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    grant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    account_generation: Mapped[str] = mapped_column(String(32), nullable=False)
    approved_at: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlAnnotationCapture(OmnigentBase):
    """Owner-bound staging and committed capture identity."""

    __tablename__ = "annotation_captures"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, server_default="0", default=current_workspace_id
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    grant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    capture_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    batch_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    evidence_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    file_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    expires_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    upload_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ready", server_default="ready"
    )
    committed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())

    __table_args__ = (Index("ix_annotation_captures_expiry", "workspace_id", "expires_at"),)


# Largest stored value of a new compressed column: under the 16 KiB per-value
# limit in docs/DATABASE_BEST_PRACTICES.md, which forbids exactly 16,384 bytes.
MAX_STORED_VALUE_BYTES = 16 * 1024 - 1
WORKFLOW_DESCRIPTION_MAX_STORED_BYTES = 2000


def _on_sqlite_family(
    ddl: BaseDDLElement,
    target: SchemaItem | str,
    bind: Connection | None,
    tables: list[Table] | None = None,
    state: Any | None = None,
    *,
    dialect: Dialect,
    compiler: DDLCompiler | None = None,
    checkfirst: bool = False,
) -> bool:
    """
    Whether DDL runs on SQLite or Cloudflare D1, which serves SQLite.

    Neither enforces declared column types, so a size or type bound needs a
    CHECK there.

    :param dialect: The dialect running the DDL, e.g. ``"sqlite"``.
    :returns: ``True`` for those two dialects.
    """
    del ddl, target, bind, tables, state, compiler, checkfirst
    return dialect.name in ("sqlite", "cloudflare_d1")


def sqlite_value_checks(
    table: str,
    *,
    text_chars: dict[str, int] | None = None,
    binary_bytes: dict[str, int] | None = None,
    uuids: tuple[str, ...] = (),
    integers: tuple[str, ...] = (),
) -> tuple[CheckConstraint, ...]:
    """
    SQLite and D1 CHECKs that bound what they store, since they enforce neither
    declared lengths nor types. Other engines enforce the column types instead.

    :param table: Table name, used to name each constraint.
    :param text_chars: String columns and their declared character lengths, each
        capped at four bytes per character.
    :param binary_bytes: Binary columns and their byte caps.
    :param uuids: ``Uuid16`` columns, which hold exactly 16 bytes.
    :param integers: Integer columns.
    :returns: One CHECK per bound, each allowing NULL.
    """
    bounds = [
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {chars * 4}", "bytes")
            for column, chars in (text_chars or {}).items()
        ),
        *(
            (column, f"length(CAST({column} AS BLOB)) <= {limit}", "bytes")
            for column, limit in (binary_bytes or {}).items()
        ),
        *((column, f"length(CAST({column} AS BLOB)) = 16", "uuid") for column in uuids),
        *((column, f"typeof({column}) = 'integer'", "integer") for column in integers),
    ]
    return tuple(
        CheckConstraint(
            f"{column} IS NULL OR {condition}", name=f"ck_{table}_{column}_{suffix}"
        ).ddl_if(callable_=_on_sqlite_family)
        for column, condition, suffix in bounds
    )


# Largest stored ``memories.content`` and ``memories.description`` envelopes,
# framing included. Content stays under the 16 KB per-value limit for new columns;
# a description is 512 characters of up to four bytes each, plus framing.
MEMORY_CONTENT_MAX_STORED_BYTES = 16_383
MEMORY_DESCRIPTION_MAX_STORED_BYTES = 2_100
# The owner's id within its ``actor_type``: for a user, up to the 128 characters
# other tables store for a user id.
MEMORY_ACTOR_ID_MAX_LENGTH = 128
# Exact comparison on MySQL, whose default collation ignores case and accents and
# would let two owners share one memory.
_MEMORY_ACTOR_ID = String(MEMORY_ACTOR_ID_MAX_LENGTH).with_variant(
    MySQLVarchar(MEMORY_ACTOR_ID_MAX_LENGTH, charset="utf8mb4", collation="utf8mb4_0900_bin"),
    "mysql",
)
# Byte-order comparison without trailing-space padding on every engine (SQLite and
# CockroachDB compare bytes by default), so each distinct path is its own key and
# the paths under a prefix form one contiguous primary-key range.
_MEMORY_PATH = (
    String(512)
    .with_variant(MySQLVarchar(512, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql")
    .with_variant(PGVarchar(512, collation="C"), "postgresql")
)


class SqlMemory(OmnigentBase):
    """
    Long-term memory entries, one row per ``(workspace, actor type, actor, path)``.

    :param workspace_id: Tenant scope; stamped from :func:`current_workspace_id`.
    :param actor_type: Kind of owner, as a ``MEMORY_ACTOR_TYPE`` code (``1`` for
        a user).
    :param actor_id: The owner's id within its type, e.g. ``"alice"``.
    :param path: Absolute entry path, e.g. ``"/projects/api/gotchas"``, compared
        byte for byte.
    :param content: Entry body, in an opaque storage envelope.
    :param description: One-line summary returned with listings, in an opaque
        storage envelope.
    :param created_at: Unix epoch seconds of the first write.
    :param updated_at: Unix epoch seconds of the last write.
    """

    __tablename__ = "memories"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    actor_type: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    actor_id: Mapped[str] = mapped_column(_MEMORY_ACTOR_ID, primary_key=True)
    path: Mapped[str] = mapped_column(_MEMORY_PATH, primary_key=True)
    content: Mapped[str] = mapped_column(
        EnvelopedText(MEMORY_CONTENT_MAX_STORED_BYTES), nullable=False
    )
    description: Mapped[str | None] = mapped_column(
        EnvelopedText(MEMORY_DESCRIPTION_MAX_STORED_BYTES), nullable=True
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        # MEMORY_ACTOR_TYPE codes: user.
        CheckConstraint("actor_type IN (1)", name="ck_memories_actor_type"),
        # SQLite ignores declared lengths and types, so bound every column there:
        # strings at up to four bytes per character, envelopes at their stored size.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'", name="ck_memories_workspace_id_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            f"length(CAST(actor_id AS BLOB)) <= {4 * MEMORY_ACTOR_ID_MAX_LENGTH}",
            name="ck_memories_actor_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(path AS BLOB)) <= 2048", name="ck_memories_path_bytes"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            f"length(CAST(content AS BLOB)) <= {MEMORY_CONTENT_MAX_STORED_BYTES}",
            name="ck_memories_content_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "description IS NULL OR "
            f"length(CAST(description AS BLOB)) <= {MEMORY_DESCRIPTION_MAX_STORED_BYTES}",
            name="ck_memories_description_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(created_at) = 'integer'", name="ck_memories_created_at_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(updated_at) = 'integer'", name="ck_memories_updated_at_integer"
        ).ddl_if(callable_=_on_sqlite_family),
    )


class SqlConversationMetadata(OmnigentBase):
    """
    SQLAlchemy model for the ``omnigent_conversation_metadata`` table.

    Omnigent-side operational state for a conversation: runner/host
    bindings, native-session linkage, policy accumulators, and launch
    arguments. Paired 1-to-1 with :class:`SqlConversation` by
    ``(workspace_id, id)``; rows are created and deleted together.
    """

    __tablename__ = "omnigent_conversation_metadata"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Enum stored as a stable int code (CONVERSATION_KIND: default=1, sub_agent=2).
    kind: Mapped[int] = mapped_column(SmallInteger, default=1)
    runner_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # No FK: host records are managed outside this table.
    host_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    sub_agent_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    task_summary: Mapped[str | None] = mapped_column(String(128), nullable=True)
    external_session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_state: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    session_usage: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    provider_usage_limits: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    # JSON-encoded provider binding and model catalog captured at session creation.
    inference_snapshot: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    # JSON-encoded list of strings. NULL for non-native sessions.
    terminal_launch_args: Mapped[str | None] = mapped_column(_MYSQL_BLOB_TEXT, nullable=True)
    # Required when host_id is set; enforced by check constraint below.
    workspace: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # The session's working tree when it differs from ``workspace`` (its launch
    # directory): set when a git worktree was placed under the project entry.
    # NULL for legacy rows and sessions that launch in their worktree.
    worktree: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Live-state columns, written by the replica holding the runner
    # tunnel so any replica can serve the sidebar's live fields.
    # Writes must never bump conversations.updated_at (it drives
    # sidebar ordering).
    # Epoch seconds the bound runner's tunnel was last seen alive;
    # runner_online is derived from freshness (like host_is_live).
    runner_last_seen: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Last relay-observed turn status (enum_codecs.SESSION_LIVE_STATUS);
    # NULL means no relay has ever reported on this session.
    live_status: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Outstanding elicitation (approval-prompt) count; NULL = never written.
    pending_elicitation_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Whether the agent's work outlives its ended turn, e.g. a background shell;
    # NULL = never written.
    background_work_running: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # When the bound runner decided that value, in its own epoch nanoseconds;
    # NULL = never written.
    background_work_reported_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Task-board projection. Time-dependent child signals stay separate from
    # unconditional activity so neither threshold needs a background sweep.
    liveness_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    idle_since: Mapped[float | None] = mapped_column(Double, nullable=True)
    next_wake_at: Mapped[float | None] = mapped_column(Double, nullable=True)
    child_idle_until: Mapped[float | None] = mapped_column(Double, nullable=True)
    child_next_wake_at: Mapped[float | None] = mapped_column(Double, nullable=True)
    liveness_owner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    liveness_root_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    liveness_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    liveness_last_activity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    liveness_own_prompt: Mapped[str | None] = mapped_column(String(16))
    liveness_shell_count: Mapped[int | None] = mapped_column(Integer)
    liveness_pending_runner: Mapped[str | None] = mapped_column(String(64))
    liveness_pending_connection: Mapped[float | None] = mapped_column(Double)
    liveness_pending_reported_at: Mapped[int | None] = mapped_column(BigInteger)
    liveness_pending_busy: Mapped[bool | None] = mapped_column(Boolean)
    liveness_pending_wake_at: Mapped[float | None] = mapped_column(Double)
    liveness_pending_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=false()
    )
    liveness_seeded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    # Why a running session's agent is parked on a terminal prompt; NULL = not parked.
    blocked_on: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # First-class project membership. Relates to projects.id; no DB FK
    # (Rule R032). NULL = unfiled. Coexists with the implicit ``omni_project``
    # label via the store's dual-read until labels are consolidated.
    project_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Independent peers share a stable ID; NULL means a standalone session.
    family_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # JSON document of the session's linked pull requests and pending unlinks,
    # kept under 16,384 stored bytes by SessionPullRequestStore; NULL = none
    # reported. Deferred so whole-row reads (e.g. the session list) skip it.
    pull_requests: Mapped[str | None] = mapped_column(CompressedText, nullable=True, deferred=True)
    # The session whose Workspace rail lists this side chat; NULL = not a side chat.
    # No DB FK (Rule R032).
    side_chat_parent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_conversation_metadata_kind"),
        CheckConstraint(
            "host_id IS NULL OR workspace IS NOT NULL",
            name="ck_conversation_metadata_workspace_required_for_host",
        ),
        # SQLite ignores VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "blocked_on IS NULL OR length(CAST(blocked_on AS BLOB)) <= 512",
            name="ck_conversation_metadata_blocked_on_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite stores any value in a BOOLEAN column, so it could hold a long string.
        CheckConstraint(
            "background_work_running IS NULL OR background_work_running IN (0, 1)",
            name="ck_conversation_metadata_running_boolean",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite stores any value in a BIGINT column, so it could hold a long string.
        CheckConstraint(
            "background_work_reported_at IS NULL "
            "OR typeof(background_work_reported_at) = 'integer'",
            name="ck_conversation_metadata_reported_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Supports list_conversations_by_runner_id and get_runner_ids.
        Index("ix_conversation_metadata_runner_id", "workspace_id", "runner_id", "id"),
        Index("ix_conversation_metadata_host_id", "workspace_id", "host_id", "id"),
        # "list sessions in project X" + per-project counts (GROUP BY project_id).
        Index("ix_conversation_metadata_project_id", "workspace_id", "project_id", "id"),
        # Lists a session's side chats on any device, in id order.
        Index(
            "ix_conversation_metadata_side_chat_parent_id",
            "workspace_id",
            "side_chat_parent_id",
            "id",
        ),
        Index("ix_conversation_metadata_family_id", "workspace_id", "family_id", "id"),
        Index(
            "ix_session_liveness_owner_state_idle",
            "workspace_id",
            "liveness_owner_id",
            "liveness_archived",
            "liveness_state",
            "idle_since",
            "id",
        ),
        Index(
            "ix_session_liveness_owner_state_activity",
            "workspace_id",
            "liveness_owner_id",
            "liveness_archived",
            "liveness_state",
            "liveness_last_activity",
            "id",
        ),
        Index("ix_session_liveness_seeded", "liveness_seeded", "workspace_id", "id"),
        Index(
            "ix_session_liveness_pending_expiry",
            "liveness_pending_active",
            "runner_last_seen",
            "workspace_id",
            "id",
        ),
    )


class SqlProject(OmnigentBase):
    """
    SQLAlchemy model for the ``projects`` table.

    A user-defined, owner-private container that groups sessions (see
    ``designs/PROJECTS_PRD.md``). A project row exists independently of its
    member sessions, so it can be empty, renamed, and carry its own config —
    the things the implicit ``omni_project`` label could not. Session
    membership lives on ``omnigent_conversation_metadata.project_id``, not
    here; there is no DB foreign key (Rule R032).

    Ownership is stamped on the row via ``user_id`` (like ``scheduled_tasks``),
    not derived from a permission table the way session ownership is — projects
    have no ACL of their own and are never shared.

    :param id: Uuid16 primary key (bare 32-char hex in Python).
    :param name: Human-readable project name; unique per owner, enforced in the
        store (``_name_taken``) rather than by a DB constraint — see
        ``__table_args__``.
    :param user_id: Owning user, or ``None`` in single-user mode.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None``.
    """

    __tablename__ = "projects"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Owning user identity. String(128) matches session_permissions.user_id and
    # every other user-identity column in this schema.
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Default session settings as a compact JSON object (host/workspace/harness/
    # model/reasoning_effort/git base-branch, …), or NULL for "no defaults". The
    # keys are an opaque, client-owned vocabulary: the value is read and written
    # whole with the row and never filtered in SQL, so new keys need no schema
    # change. Stored values are hints the new-chat dialog pre-fills and the user
    # can always override. Opaque and never SQL-filtered — stored compressed
    # (CompressedText).
    config: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    archived_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_state: Mapped[str | None] = mapped_column(CompressedText, nullable=True)

    __table_args__ = (
        # "list my projects" — prefix scan on (workspace_id, user_id) with
        # created_at in the key so the ORDER BY created_at, id is served by the
        # index (no filesort). Personal display order lives in preferences.
        #
        # Also covers the two name lookups via its (workspace_id, user_id)
        # prefix: the store's ``_name_taken`` probe and the ``?project=<name>``
        # member join. Both then filter ``name`` over the owner's handful of
        # rows, so neither needs a name-leading index of its own.
        #
        # There is deliberately NO unique index on (workspace_id, user_id, name).
        # Per-owner name uniqueness is a store-level check (``_name_taken``), not
        # a DB constraint: it never held for single-user mode anyway (``user_id``
        # is NULL there and SQL treats NULLs as distinct), and ``name`` is
        # mutable, so a unique key over it is maintained on every rename. The
        # cost is that two concurrent creates/renames to the same name can both
        # land; the member join already tolerates duplicate names by
        # construction, since it unions first-class members with label-projects
        # matched on the same string.
        Index(
            "ix_projects_user_id",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
    )


class SqlCliReleaseIntent(ConversationBase):
    """Durable, generation-fenced request to release one session runtime."""

    __tablename__ = "cli_release_intents"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(512), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    root_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    target_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    host_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    runner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    family: Mapped[str | None] = mapped_column("family", String(64), nullable=True, quote=True)
    policy_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    runtime_generation: Mapped[str | None] = mapped_column(String(128), nullable=True)
    activity_token: Mapped[str | None] = mapped_column(String(256), nullable=True)
    idle_threshold_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_attempt_at: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("workspace_id", "dedupe_key", name="uq_cli_release_intents_dedupe"),
        Index(
            "ix_cli_release_intents_due",
            "workspace_id",
            "status",
            "next_attempt_at",
            "id",
        ),
        Index(
            "ix_cli_release_intents_host",
            "workspace_id",
            "host_id",
            "status",
            "id",
        ),
        Index(
            "ix_cli_release_intents_root",
            "workspace_id",
            "root_session_id",
            "archive_revision",
            "status",
        ),
    )


class SqlSubtreeCancelOp(ConversationBase):
    """Durable operation row for one subtree cascade-cancel."""

    __tablename__ = "subtree_cancel_ops"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    root_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    root_generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    requested_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    settled_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index(
            "ix_subtree_cancel_ops_state",
            "workspace_id",
            "state",
            "created_at",
            "root_id",
            "root_generation",
        ),
    )


class SqlSubtreeCancelTarget(ConversationBase):
    """Per-member target row belonging to one subtree cascade-cancel operation."""

    __tablename__ = "subtree_cancel_targets"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    root_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    root_generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    target_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending", server_default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_detail: Mapped[str | None] = mapped_column(String(512), nullable=True)
    owner_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index(
            "ix_subtree_cancel_targets_target",
            "workspace_id",
            "target_id",
            "root_id",
            "root_generation",
        ),
    )


class SqlSessionSuccession(ConversationBase):
    """Durable receipt for one session succession (old parent → new parent).

    The row is the recoverable membership record of the phased operation:
    ``direct_ids``/``moved_ids`` are JSON lists of the child sessions moved,
    and every later phase resumes from the stored ``phase``. JSON payloads
    (``opening``, ``dropped``, ``questions``) are opaque to SQL.
    """

    __tablename__ = "session_successions"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    old_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    new_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    phase: Mapped[str] = mapped_column(
        String(16), nullable=False, default="planned", server_default="planned"
    )
    direct_ids: Mapped[str] = mapped_column(Text, nullable=False)
    moved_ids: Mapped[str] = mapped_column(Text, nullable=False)
    opening: Mapped[str | None] = mapped_column(Text, nullable=True)
    opening_item_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dropped: Mapped[str | None] = mapped_column(Text, nullable=True)
    questions: Mapped[str | None] = mapped_column(Text, nullable=True)
    deferred_runners: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "old_id",
            "new_id",
            name="uq_session_successions_pair",
        ),
    )


class SqlDetachedCard(ConversationBase):
    """Durable mirror of one detached card (deferred approval or async question).

    The live card is an in-memory park; this row lets the next server process
    re-park it, re-deliver a verdict still owed to the agent, and re-arm an
    accepted approval's one-shot grant. JSON columns are opaque to SQL.

    :param state: ``pending`` (card open), ``answered`` (verdict stored, its
        message still owed) or ``settled`` (message done; kept only while an
        accepted grant is live).
    :param grant_key: JSON list matching the re-issued call, or ``None`` for
        a question card.
    """

    __tablename__ = "detached_cards"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    elicitation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    mirror: Mapped[bool] = mapped_column(Boolean, nullable=False)
    params: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    grant_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    verdict: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (Index("ix_detached_cards_session", "workspace_id", "session_id"),)


# Byte caps for the project ticket board's storage envelopes, framing included.
PROJECT_TICKET_TITLE_MAX_STORED_BYTES = 1_024
PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES = 16_383
PROJECT_TICKET_LABELS_MAX_STORED_BYTES = 4_096
PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES = 2_048
# Up to 32 related ticket IDs, packed as 16 raw bytes each.
PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES = 1_024
PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES = 16_383
PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES = 2_048
PROJECT_IDENTITY_NAME_MAX_STORED_BYTES = 1_024
PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES = 16_383
PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES = 16_383


class SqlProjectTicket(OmnigentBase):
    """
    SQLAlchemy model for the ``project_tickets`` table.

    A project-owned unit of work on the project's board. Its activity and linked
    sessions live in ``project_ticket_events`` and ``project_ticket_sessions``;
    the application deletes them with the ticket (no DB foreign key, Rule R032).
    Only the gated project ticket board reads or writes this table.

    :param stage_id: ID from the project's stage list in ``projects.config``.
    :param labels: ``[{"key", "value"}]`` labels, stored in the ``tags`` column.
    :param related_ids: Related ticket IDs packed as 16 raw bytes each, or NULL.
    :param comment_count: Comments in the ticket's activity, kept by the store.
    :param next_event_position: Position the next activity event takes.
    """

    __tablename__ = "project_tickets"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    title: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_TICKET_TITLE_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    description: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    stage_id: Mapped[str] = mapped_column(String(64), nullable=False)
    labels: Mapped[list[dict[str, str]]] = mapped_column(
        "tags",
        EnvelopedJSON(PROJECT_TICKET_LABELS_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    related_ids: Mapped[bytes | None] = mapped_column(
        BoundedBinary(PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES), nullable=True
    )
    latest_update: Mapped[str] = mapped_column(
        EnvelopedText(
            PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    # Who asked for the work: a user ID, or another requester reference.
    requested_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
    comment_count: Mapped[int] = mapped_column(Integer, nullable=False)
    next_event_position: Mapped[int] = mapped_column(Integer, nullable=False)
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    # Maintained on ticket writes; ordinary reads defer these until filtered lanes ship.
    # Owner ids compare exactly on MySQL too. Its default collation ignores case
    # and accents, so one owner filter or lane could match several people.
    owner_id: Mapped[str | None] = mapped_column(
        # with_variant drops the evaluates_none flag, so set the flag last.
        String(256)
        .with_variant(MySQLVarchar(256, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql")
        .evaluates_none(),
        nullable=True,
        deferred=True,
        deferred_raiseload=True,
    )
    assignee_id: Mapped[str | None] = mapped_column(
        Uuid16().evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )
    kind: Mapped[str | None] = mapped_column(
        String(64).evaluates_none(), nullable=True, deferred=True, deferred_raiseload=True
    )

    __table_args__ = (
        *sqlite_value_checks(
            "project_tickets",
            text_chars={"stage_id": 64, "requested_by": 256, "owner_id": 256, "kind": 64},
            binary_bytes={
                "title": PROJECT_TICKET_TITLE_MAX_STORED_BYTES,
                "description": PROJECT_TICKET_DESCRIPTION_MAX_STORED_BYTES,
                "tags": PROJECT_TICKET_LABELS_MAX_STORED_BYTES,
                "related_ids": PROJECT_TICKET_RELATED_IDS_MAX_STORED_BYTES,
                "latest_update": PROJECT_TICKET_LATEST_UPDATE_MAX_STORED_BYTES,
            },
            uuids=("project_id", "id", "assignee_id"),
            integers=(
                "workspace_id",
                "comment_count",
                "next_event_position",
                "created_at",
                "updated_at",
            ),
        ),
        # A project's tickets, newest first.
        Index("ix_project_tickets_created", "workspace_id", "project_id", "created_at", "id"),
        # One board column: a project's tickets in one stage, newest first.
        Index(
            "ix_project_tickets_stage",
            "workspace_id",
            "project_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_owner",
            "workspace_id",
            "project_id",
            "owner_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_assignee",
            "workspace_id",
            "project_id",
            "assignee_id",
            "stage_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_project_tickets_kind",
            "workspace_id",
            "project_id",
            "kind",
            "stage_id",
            "created_at",
            "id",
        ),
    )


class SqlProjectTicketEvent(OmnigentBase):
    """
    SQLAlchemy model for the ``project_ticket_events`` table.

    One entry in a ticket's activity. Its content is immutable; the delivery worker
    updates ``notification_state`` and the payload's reserved handoff metadata.

    :param position: The event's order within its ticket, from 0.
    :param kind: Event kind code, owned by the ticket store.
    :param user_id: The person who acted, or NULL for an agent.
    :param session_id: The acting session, or NULL.
    :param agent_id: The acting session's agent, or NULL.
    :param payload: The event's content as one storage envelope.
    :param notification_state: Delivery state code, owned by the ticket store.
    """

    __tablename__ = "project_ticket_events"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(
            PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    notification_state: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        *sqlite_value_checks(
            "project_ticket_events",
            text_chars={"user_id": 128},
            binary_bytes={"payload": PROJECT_TICKET_EVENT_PAYLOAD_MAX_STORED_BYTES},
            uuids=("project_id", "ticket_id", "id", "session_id", "agent_id"),
            integers=("workspace_id", "position", "kind", "created_at", "notification_state"),
        ),
        # A ticket's activity in order.
        Index(
            "ix_project_ticket_events_position",
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ),
        # A ticket's latest event of one kind.
        Index(
            "ix_project_ticket_events_kind",
            "workspace_id",
            "project_id",
            "ticket_id",
            "kind",
            "position",
            "id",
        ),
        # The delivery worker's bounded page of undelivered events, across workspaces.
        Index(
            "ix_project_ticket_events_notification",
            "notification_state",
            "workspace_id",
            "project_id",
            "ticket_id",
            "position",
            "id",
        ),
    )


class SqlProjectTicketSession(OmnigentBase):
    """
    SQLAlchemy model for the ``project_ticket_sessions`` table.

    A session linked to a ticket in the same project. The link never owns the
    session or its history; reads page through the primary-key prefix.

    :param involvement: What the session contributes, or NULL.
    """

    __tablename__ = "project_ticket_sessions"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    involvement: Mapped[str | None] = mapped_column(
        EnvelopedText(
            PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=True,
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_project_ticket_sessions_created",
            "workspace_id",
            "project_id",
            "ticket_id",
            "created_at",
            "session_id",
        ),
        *sqlite_value_checks(
            "project_ticket_sessions",
            binary_bytes={"involvement": PROJECT_TICKET_SESSION_INVOLVEMENT_MAX_STORED_BYTES},
            uuids=("project_id", "ticket_id", "session_id"),
            integers=("workspace_id", "created_at"),
        ),
    )


class SqlProjectIdentity(OmnigentBase):
    """
    SQLAlchemy model for the ``project_identities`` table.

    A project's named, persistent role. Its sessions are ordinary conversations.
    The project's Lead is the row with a reserved ``id``, so the primary key allows
    at most one Lead per project.

    :param instructions: What this role does in this project. Guidance for the
        agent in every project belongs with the agent, not here.
    :param session_overrides: Sparse JSON overlay on ``projects.config`` for this
        role's sessions, using that column's key vocabulary, or NULL to inherit
        every project default. Read and written whole, never filtered in SQL.
    :param agent_id: The agent definition the role runs, or NULL for the project default.
    :param active_session_id: The one session currently working as this role, or NULL.
    :param created_by_session_id: The agent session that created the role, or NULL
        for one the owner made, which agents may not edit.
    """

    __tablename__ = "project_identities"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(
        EnvelopedText(PROJECT_IDENTITY_NAME_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN),
        nullable=False,
    )
    instructions: Mapped[str] = mapped_column(
        EnvelopedText(
            PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN
        ),
        nullable=False,
    )
    session_overrides: Mapped[str | None] = mapped_column(
        CompressedText(
            max_stored_bytes=PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES,
            bounded_binary=True,
        ),
        nullable=True,
    )
    active_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    created_by_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Unix epoch seconds; ``updated_at`` is NULL until the first edit.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "project_identities",
            binary_bytes={
                "name": PROJECT_IDENTITY_NAME_MAX_STORED_BYTES,
                "instructions": PROJECT_IDENTITY_INSTRUCTIONS_MAX_STORED_BYTES,
                "session_overrides": PROJECT_IDENTITY_SESSION_OVERRIDES_MAX_STORED_BYTES,
            },
            uuids=("project_id", "id", "active_session_id", "created_by_session_id", "agent_id"),
            integers=("workspace_id", "created_at", "updated_at"),
        ),
        # A project's roles in creation order.
        Index("ix_project_identities_created", "workspace_id", "project_id", "created_at", "id"),
    )


class SqlProjectShare(OmnigentBase):
    """
    SQLAlchemy model for the ``project_shares`` table.

    One row per user a project is shared with, read only by the default project
    access provider. Deployments with their own access control leave it empty.
    The owner is never stored here.

    :param level: The permission level granted. No CHECK constraint: the access
        provider owns the set of valid levels.
    :param created_by: The user who granted the share, or NULL.
    """

    __tablename__ = "project_shares"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # String(128) matches session_permissions.user_id.
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        *sqlite_value_checks(
            "project_shares",
            text_chars={"user_id": 128, "created_by": 128},
            uuids=("project_id",),
            integers=("workspace_id", "level", "created_at"),
        ),
        # The projects shared with one user, for "shared with me" pages.
        Index("ix_project_shares_user", "workspace_id", "user_id", "project_id"),
    )


class SqlConversation(ConversationBase):
    """
    SQLAlchemy model for the ``conversations`` table.

    Agent Platform (AP) fields for a conversation: identity, timestamps,
    title, hierarchy, the next_position allocator, and the agent binding
    (``agent_id`` + the ``session_overrides`` JSON blob). Omnigent
    operational state lives in :class:`SqlConversationMetadata`.

    :param id: Unique conversation identifier, e.g.
        ``"conv_e4f5a6b7..."``.
    :param created_at: Unix epoch seconds when the conversation was
        created.
    :param updated_at: Unix epoch seconds when the conversation was
        last updated (item append, title change, etc.).
    :param title: Human-readable title; empty string when untitled.
    :param parent_conversation_id: For Phase 4 named sub-agents,
        points at the parent conversation. ``None`` for top-level
        conversations.
    :param root_conversation_id: Id of the root (top-level)
        conversation in the spawn tree. Equal to ``id`` for
        top-level conversations.
    :param next_position: Monotonic allocator for the next item position.
    :param agent_id: Agent bound to the conversation at creation time.
        ``None`` for conversations created without an agent binding.
    :param session_overrides: Compact JSON blob of per-session config
        overrides (reasoning_effort, model_override,
        cost_control_mode_override, harness_override). ``None`` when the
        session uses all agent/spec defaults.
    """

    __tablename__ = "conversations"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(768), nullable=False, server_default="")
    parent_conversation_id: Mapped[str | None] = mapped_column(
        Uuid16(),
        nullable=True,
    )
    root_conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        nullable=False,
    )
    # Monotonic allocator for the next item position in this conversation.
    next_position: Mapped[int | None] = mapped_column(Integer, nullable=True, default=0)
    # Agent bound to this conversation at creation time. NULL for conversations
    # created without an agent binding. Indexed for the agent→conversation
    # reverse lookup and the list filters (agent_id / has_agent_id / agent_name).
    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    # Per-session config overrides packed as a compact JSON object, e.g.
    # ``{"model_override":"claude-opus-4-8","reasoning_effort":"high"}``. Keys:
    # reasoning_effort, model_override, cost_control_mode_override,
    # harness_override. NULL when the session uses all agent/spec defaults; only
    # set keys are stored. Never filtered in SQL — read and written whole with
    # the row (see the store's _encode/_decode_session_overrides).
    session_overrides: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Whether the session is archived (hidden from the default sidebar). Lives
    # here on the AP table so list_conversations can filter it inline alongside
    # the created_at/updated_at sort keys, instead of pre-fetching ids from the
    # Omnigent metadata DB.
    archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Timestamp of the most recent transition into archived state. Unlike
    # updated_at, later title/model/label edits do not move this value.
    archived_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Monotonic archive transition revision and durable close request state.
    # These live on the same row as ``archived`` so an archive transition and
    # its teardown intent commit atomically across Server replicas.
    archive_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    archive_close_requested_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_close_completed_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_close_claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    archive_close_claimed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    archive_close_last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Row-local mirror of the public archive-lock label. Keeping the delete
    # gate on this row makes lock-vs-claim a single conditional UPDATE across
    # Postgres/SQLite workers; the label remains the wire-compatible surface.
    archive_locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Short-lived, opaque ownership claim held while destructive session
    # cleanup runs.  It lives on the conversation row so archive-lock writes
    # and delete claims linearize on the same database record across workers.
    deletion_claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deletion_claimed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Monotonic subtree-cancel generation and active member fence. Bumped and
    # fenced atomically with subtree_cancel_ops/targets on the conversation DB.
    cancel_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cancel_fenced_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        # Keep created_at unindexed here: ACL-selective listings may rationally
        # use a semi-join plus sort, while an ordering index can encourage many
        # permission probes. The default sidebar (archived=false, updated_at
        # DESC) is served by the archived_updated index below.
        Index("ix_conversations_archived_updated", "workspace_id", "archived", "updated_at", "id"),
        Index(
            "ix_conversations_archived_archived_at",
            "workspace_id",
            "archived",
            "archived_at",
            "id",
        ),
        Index(
            "ix_conversations_root_conversation_id",
            "workspace_id",
            "root_conversation_id",
            "id",
        ),
        # Agent→conversation reverse lookup and the agent_id / has_agent_id /
        # agent_name list filters. id trails to complete the PK (index-only).
        Index(
            "ix_conversations_agent_id",
            "workspace_id",
            "agent_id",
            "id",
        ),
        # Child-session listing, and the per-parent title lookup that backs the
        # application-level (parent, title) uniqueness check in create_conversation
        # (no DB unique constraint: the check seeks this parent's children here and
        # filters title as a residual).
        Index(
            "idx_conversations_parent",
            "workspace_id",
            "parent_conversation_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        # Session title search uses lower(title) LIKE '%query%'. Alembic owns
        # the PostgreSQL index because its migration first enables pg_trgm;
        # CRDB bootstrap creates its index directly from model metadata.
        Index(
            "ix_conversations_title_trgm",
            func.lower(title).label("title_lower"),
            postgresql_using="gin",
            postgresql_ops={"title_lower": "gin_trgm_ops"},
        ).ddl_if(dialect="cockroachdb"),
    )


class SqlConversationItem(ConversationBase):
    """
    SQLAlchemy model for the ``conversation_items`` table.

    Each row represents a single item (message, function call,
    function call output, or reasoning block) within a conversation.

    :param id: Unique item identifier with a type-based prefix,
        e.g. ``"msg_a1b2c3..."``, ``"fc_d4e5f6..."``.
    :param conversation_id: Foreign key to
        :class:`SqlConversation.id`. Cascades on delete.
    :param response_id: The task/response ID this item belongs to,
        e.g. ``"resp_d8e9f0a1..."``.
    :param created_at: Unix epoch seconds when the item was created.
    :param status: Item status string. Defaults to ``"completed"``.
    :param position: Zero-based ordering index within the
        conversation. Used for deterministic item ordering.
    :param type: Item type discriminator, one of ``"message"``,
        ``"function_call"``, ``"function_call_output"``,
        ``"reasoning"``.
    :param data: JSON-serialized item payload. Structure varies by
        ``type``.
    :param search_text: Plain-text extraction of ``data`` used for
        full-text search indexing.
    :param created_by: Identity of the human actor who authored the
        item, or ``None`` for agent/tool/system items and single-user
        mode. Mirrors :class:`SqlComment.created_by`.
    """

    __tablename__ = "conversation_items"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # conversation_id leads id in the PK so a conversation's items stay
    # contiguous for the per-conversation prefix scans that dominate reads.
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    response_id: Mapped[str] = mapped_column(String(64))
    # In the PK so deployments can PARTITION BY (created_at) with pure DDL —
    # both PostgreSQL and MySQL require the partition key in the PK and in
    # every unique index. Immutable: items are insert/delete-only.
    created_at: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ITEM_STATUS: completed=1). Only "completed" is written today, but the
    # CHECK admits the wider OpenAI-style status vocabulary reserved there.
    status: Mapped[int] = mapped_column(SmallInteger, default=1)
    position: Mapped[int] = mapped_column(Integer)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # ITEM_TYPE). The store converts to/from the string name at the
    # row↔entity boundary.
    type: Mapped[int] = mapped_column(SmallInteger)
    data: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        # Backs the per-conversation position-ordered scan (the dominant read).
        # Non-unique on purpose: the real position allocator is the next_position
        # counter advanced under _lock_conversation, which never reuses a
        # position; the DB is not relied on to enforce it (nothing catches a
        # collision). Being non-unique also means it needs no partition key, so
        # created_at is left out — the PK still carries it for partition-readiness.
        Index(
            "ix_conversation_items_conversation_id_position",
            "workspace_id",
            "conversation_id",
            "position",
        ),
        # Fork-truncation looks up by workspace_id + conversation_id +
        # response_id; id trails to complete the PK.
        Index(
            "ix_conversation_items_response_id",
            "workspace_id",
            "conversation_id",
            "response_id",
            "id",
        ),
        # Latest-message previews scan one type per conversation ordered by
        # position DESC (list_latest_message_items_for_conversations). Ordering
        # type before position lets the scan seek to (workspace_id,
        # conversation_id, type) and walk position DESC directly, avoiding a
        # heap recheck on type — which no other index covers.
        Index(
            "ix_conversation_items_conv_type_position",
            "workspace_id",
            "conversation_id",
            "type",
            text("position DESC"),
        ),
        CheckConstraint(
            "type IN (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)",
            name="ck_conversation_items_type",
        ),
        CheckConstraint("status IN (1, 2, 3, 4)", name="ck_conversation_items_status"),
    )


# Width of the ``conversation_labels.value`` column. Exported so the store
# (and the session-status error-label path) can clamp values to fit instead
# of letting an over-length write raise ``DataError`` on PostgreSQL.
LABEL_VALUE_MAX_LEN = 256


class SqlConversationLabel(ConversationBase):
    """
    SQLAlchemy model for the ``conversation_labels`` table.

    One row per (conversation, label-key) pair. Labels live in
    a dedicated table rather than a JSON column on
    ``conversations`` so per-key UPDATEs are atomic without
    read-modify-write (see POLICIES.md §6). The table is keyed
    only by ``conversation_id`` + ``key``, so it is untouched
    by compaction (which rewrites ``conversation_items``) —
    labels set turn 3 still exist turn 20 even after the
    earlier turns have been folded into a summary.

    :param conversation_id: The conversation this label belongs
        to. Composite PK member. Deleted with the conversation
        via ``ON DELETE CASCADE``.
    :param key: The label key, e.g. ``"integrity"``,
        ``"sensitivity"``. Composite PK member.
    :param value: The label value as a string, e.g. ``"0"``,
        ``"confidential"``. All label values are string-typed
        regardless of what the YAML author wrote — the parser
        coerces scalar / list values during spec load
        (POLICIES.md §14).
    :param updated_at: Unix epoch seconds of the last write.
        Single timestamp for each row; on UPSERT the row's
        timestamp is refreshed even when the value is
        unchanged (matches omnigent parity and keeps
        debugging timelines accurate).
    """

    __tablename__ = "conversation_labels"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(String(LABEL_VALUE_MAX_LEN))
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlComment(OmnigentBase):
    """SQLAlchemy model for the ``comments`` table.

    Stores per-review comments associated with a conversation.
    Each comment is anchored to a character range in the file expressed
    as absolute document-level offsets. Comments survive server restarts
    and are cleaned up when the owning conversation is deleted.

    :param id: UUID primary key, e.g. ``"a1b2c3d4-..."``.
    :param conversation_id: The conversation this comment belongs to.
    :param path: File path relative to the workspace root,
        e.g. ``"src/App.tsx"``.
    :param start_index: 0-based absolute character offset (inclusive)
        within the file where the anchor range begins.
    :param end_index: 0-based absolute character offset (exclusive)
        within the file where the anchor range ends.
    :param body: The comment text.
    :param status: One of ``"draft"``, ``"addressed"``.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch **microseconds** of the last
        body/status mutation; set at creation for never-edited
        comments. Feeds the per-session comments fingerprint surfaced
        on ``GET /v1/sessions`` so clients can detect comment changes;
        microsecond precision keeps back-to-back mutations within one
        second distinguishable while remaining an exact integer in
        JavaScript. ``BigInteger`` because epoch-µs overflows a
        32-bit column on PostgreSQL.
    :param anchor_content: Plain-text snapshot of the selected range at
        comment creation time. Used to re-anchor the comment (e.g. via
        content search) when the file is subsequently edited.
        ``NULL`` for legacy comments created before anchor support.
    :param created_by: Email of the user who created this comment,
        e.g. ``"alice@example.com"``. ``NULL`` for legacy comments or
        comments created in single-user mode.
    :param anchor_metadata: Bounded provider-specific coordinates for comments
        that are not anchored by workspace-file character offsets.
    """

    __tablename__ = "comments"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # conversation_id leads id in the PK so a conversation's comments stay
    # contiguous for the per-conversation prefix scans that dominate reads
    # (list_for_conversation, fingerprints, cascade delete). This subsumes the
    # old ix_comments_conversation_id secondary index; list_for_conversation's
    # ORDER BY created_at now filesorts the (small) per-conversation row set.
    conversation_id: Mapped[str] = mapped_column(
        Uuid16(),
        primary_key=True,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    path: Mapped[str] = mapped_column(String(4096))
    start_index: Mapped[int] = mapped_column(Integer)
    end_index: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(CompressedText)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # COMMENT_STATUS: draft=1, addressed=2).
    status: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(BigInteger)
    anchor_content: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    anchor_metadata: Mapped[str | None] = mapped_column(
        CompressedText(max_stored_bytes=COMMENT_ANCHOR_MAX_STORED_BYTES), nullable=True
    )

    __table_args__ = (CheckConstraint("status IN (1, 2)", name="ck_comments_status"),)


def policy_name_cksum(name: str) -> bytes:
    """Return the sha256 digest of a policy name.

    This 32-byte digest is what the name-uniqueness indexes key on instead
    of the raw ``VARCHAR(256)`` name — a fixed, compact index entry. Two
    names collide iff their digests do, so uniqueness is preserved.
    """
    return hashlib.sha256(name.encode("utf-8")).digest()


def _default_policy_name_cksum(context: Any) -> bytes:
    """Column default: derive ``name_cksum`` from the bound ``name`` on INSERT.

    Mirrors the ``workspace_id`` default pattern so every ORM insert stamps
    the checksum without the caller setting it. Column defaults do not fire
    on UPDATE, so renames recompute it explicitly in the store.
    """
    return policy_name_cksum(context.get_current_parameters()["name"])


class SqlPolicy(OmnigentBase):
    """
    SQLAlchemy model for the ``policies`` table.

    Policies are either session-scoped (``session_id`` set, FK to
    ``conversations.id``) or server-wide defaults
    (``session_id IS NULL``).

    Session-scoped policies are created via
    ``POST /v1/sessions/{session_id}/policies``. Default policies
    are created via ``POST /v1/policies``.

    :param id: Opaque PK, e.g. ``"pol_a1b2c3..."``.
    :param name: Human-readable name. UNIQUE per session for
        session policies; globally unique for default policies
        (``session_id IS NULL``). Uniqueness is enforced in the
        store (application layer), not by a DB constraint, and
        keys on ``name_cksum`` rather than this column.
    :param name_cksum: sha256 digest of ``name`` (32 bytes). The
        store's name-uniqueness checks key on this compact digest
        instead of the wide ``VARCHAR(256)`` name, backed by
        ``ix_policies_name_cksum``. Stamped on INSERT by a column
        default; recomputed by the store on rename.
    :param session_id: FK to ``conversations.id``. ``None`` for
        server-wide default policies. ``ON DELETE CASCADE`` so
        removing a session cleans up its policies.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write,
        ``None`` if the row has never been updated.
    :param type: Handler discriminator: ``"python"``,
        ``"url"``.
    :param handler: Dotted import path (``type="python"``)
        or HTTPS URL (``type="url"``).
    :param factory_params: JSON-encoded dict of kwargs passed to
        the handler when it is a factory function. ``None`` when
        the handler is a direct callable or for ``type="url"``.
    :param enabled: Whether the engine consults this row.
        Defaults to true.
    :param scope: ``"default"`` for server-wide policies;
        ``"session"`` for session-scoped policies. Explicit
        discriminator so queries filter by column value instead
        of checking ``session_id IS NULL``.
    :param created_by: User ID of the admin who created this
        policy. ``None`` in single-user mode or for
        session-scoped policies.
    """

    __tablename__ = "policies"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    # sha256(name) — the value the name-uniqueness indexes key on instead of
    # the wide name column. Stamped from `name` on INSERT via the column
    # default; the store recomputes it on rename (defaults don't fire on UPDATE).
    name_cksum: Mapped[bytes] = mapped_column(_CKSUM32, default=_default_policy_name_cksum)
    # Nullable: NULL for server-wide default policies.
    session_id: Mapped[str | None] = mapped_column(
        Uuid16(),
        nullable=True,
    )
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Handler discriminator stored as a stable int code (see
    # omnigent.db.enum_codecs POLICY_TYPE: python=1, url=2).
    type: Mapped[int] = mapped_column(SmallInteger)
    # Dotted import path (type="python") or HTTPS URL
    # (type="url") for the policy handler. Opaque; never SQL-filtered
    # — stored compressed (CompressedText).
    handler: Mapped[str] = mapped_column(CompressedText)
    # JSON-encoded dict of factory kwargs for type="python" when
    # the handler is a factory function. NULL when the handler is
    # a direct callable or for type="url". See the design doc's
    # FunctionRef.arguments pattern. Opaque; never SQL-filtered
    # — stored compressed (CompressedText).
    factory_params: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=true())
    # "default" for server-wide policies; "session" for per-conversation
    # copies. Mirrors the agents.kind pattern so queries filter by column
    # value rather than session_id IS NULL. Enum stored as a stable int
    # code (see omnigent.db.enum_codecs POLICY_SCOPE: default=1, session=2).
    scope: Mapped[int] = mapped_column(SmallInteger)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        CheckConstraint("type IN (1, 2)", name="ck_policies_type"),
        CheckConstraint("scope IN (1, 2)", name="ck_policies_scope"),
        # One index serves both listing paths. scope leads (the global-vs-
        # session discriminator), then session_id:
        #   - list_defaults:     WHERE workspace_id=? AND scope='default'
        #   - list_for_session:  WHERE workspace_id=? AND scope='session'
        #                              AND session_id=?
        # scope must precede session_id so the defaults query (which does not
        # constrain session_id) can still seek. Both listings sort their small
        # result set by created_at in memory (created_at is deliberately left
        # out — it can't cover both sorts, see migration d4c1b9e6f3a2).
        # Any future session_id lookup must also constrain scope to seek here.
        Index("ix_policies_scope_session", "workspace_id", "scope", "session_id", "id"),
        # Name uniqueness is enforced in the store, not by a DB constraint:
        # default policies must have globally-unique names while session
        # policies must be unique only within their session — a "unique within
        # a subset" rule that can't be a partial unique index (MySQL has none).
        # The store's create/update checks (session) and create_default/
        # update_default (default) key on name_cksum; this plain index backs
        # those lookups.
        Index("ix_policies_name_cksum", "workspace_id", "name_cksum", "id"),
    )


class SqlGlobalInstructionRevision(OmnigentBase):
    """
    SQLAlchemy model for the ``global_instruction_revisions`` table.

    Append-only history per workspace and instruction layer. The newest
    row for a scope and its keys is live, including an empty text value.

    :param id: Opaque PK, e.g. ``"a1b2c3..."`` (bare 32-char hex uuid).
    :param text: The instruction text. Empty is a valid save and means
        "off". Stored compressed (CompressedText).
    :param created_us: Unix epoch microseconds at row creation. Finer
        than the seconds the entity and API expose so back-to-back
        saves still order newest-first.
    :param created_by: User ID of the admin who saved it, or ``None`` in
        single-user mode.
    """

    __tablename__ = "global_instruction_revisions"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    text: Mapped[str] = mapped_column(CompressedText)
    created_us: Mapped[int] = mapped_column(BigInteger)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scope: Mapped[str] = mapped_column(String(16), server_default="shared", default="shared")
    agent_key: Mapped[str] = mapped_column(String(64), server_default="", default="")
    host_id: Mapped[str] = mapped_column(String(64), server_default="", default="")

    # Only one writer may append after an observed revision (or empty layer).
    # Historical rows stay NULL; new writes participate even without a guard.
    parent_revision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        UniqueConstraint("workspace_id", "parent_revision_id", name="uq_instruction_parent"),
        Index(
            "ix_global_instruction_revisions_layer_latest",
            "workspace_id",
            "scope",
            "agent_key",
            "host_id",
            "created_us",
            "id",
        ),
    )


class SqlHost(OmnigentBase):
    """
    SQLAlchemy model for the ``hosts`` table.

    Each row represents a machine that has connected to the server
    via ``omnigent host``. The row is upserted on first connect
    and updated on subsequent reconnects (name, status, timestamps).

    :param host_id: Stable host identifier from the host's local
        ``~/.omnigent/config.yaml``, e.g. ``"host_a1b2c3d4e5f6..."``.
    :param name: Human-readable name from ``config.yaml``, e.g.
        ``"corey-laptop"``. Displayed in the Web UI host picker. Max 64
        characters.
    :param user_id: User ID from the Databricks auth Bearer token
        presented during the host's WebSocket handshake, e.g.
        ``"corey.zumar@databricks.com"``.
    :param status: ``"online"`` when the host has an active WebSocket
        connection, ``"offline"`` when disconnected.
    :param created_at: Unix epoch seconds when the host was first
        registered (first ``omnigent host``).
    :param updated_at: Unix epoch seconds the row was last touched — a
        status change (connect/disconnect) or a tunnel heartbeat. Doubles
        as the host's last-seen for the liveness freshness gate, so a
        host that crashed without a graceful disconnect ages out of the
        "online" set once this stops advancing.
    :param token_hash: Hex SHA-256 digest of the launch token that
        authenticates a SERVER-MANAGED sandbox host's tunnel connection
        (``host_type="managed"`` sessions) — never the raw token.
        ``NULL`` for external (user-connected) hosts. Overwritten when
        the sandbox is relaunched, which atomically revokes the
        previous generation's token.
    :param token_expires_at: Unix epoch seconds after which the launch
        token no longer authenticates. Scoped to the TOKEN, not the
        host — the host row is durable across sandbox generations; the
        expiry is set past the provider's maximum sandbox lifetime so a
        live sandbox can always reconnect while a token leaked from a
        dead one cannot. ``NULL`` for external hosts.
    :param sandbox_provider: Sandbox provider backing a managed host,
        e.g. ``"modal"``. ``NULL`` for external hosts — non-NULL is the
        "this host is server-managed" discriminator.
    :param sandbox_id: Provider-assigned id of the sandbox currently
        backing the host, e.g. ``"sb-a1b2c3"`` — what termination is
        issued against. ``NULL`` for external hosts.
    :param terminating_sandbox_id: Provider-assigned id detached from the
        active host generation and awaiting successful provider termination.
        A fresh generation may be registered in ``sandbox_id`` while this
        cleanup remains pending.
    :param deleted_at: Logical deletion timestamp for a managed host whose
        provider sandbox cleanup is still pending. The row is physically
        removed after every recorded sandbox id terminates successfully.
    :param configured_harnesses: JSON-encoded per-harness readiness map
        reported in the host's last ``host.hello`` frame, e.g.
        ``'{"claude-sdk": true, "codex": false}'``. ``NULL`` when the
        host has never reported it (older host build) — unknown, not
        "nothing configured". Surfaced via ``GET /v1/hosts`` so the web
        agent picker can warn about unconfigured harnesses.
    :param platform: Host process platform from its last hello; ``NULL``
        for older host builds or rows predating the column.
    """

    __tablename__ = "hosts"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    host_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Session-owner identity from the Databricks auth Bearer token. String(128)
    # matches session_permissions.user_id and every other user-identity column
    # in this schema.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # HOST_STATUS: online=1, offline=2).
    status: Mapped[int] = mapped_column(SmallInteger)
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)
    token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_expires_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sandbox_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sandbox_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    terminating_sandbox_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Opaque; never SQL-filtered — stored compressed (CompressedText).
    configured_harnesses: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    platform: Mapped[str | None] = mapped_column(Text, nullable=True)
    # User-selected starting directory for this physical host. Host-native
    # syntax is preserved (POSIX, Windows drive, or UNC).
    default_workspace: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Versioned Host policy for retaining idle main-session CLIs. NULL keeps
    # legacy idle-reaper behavior and archive-close=true compatibility.
    cli_retention_policy: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    cli_retention_revision: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default="0",
        default=0,
    )
    cli_retention_claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cli_retention_claimed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (1, 2)",
            name="ck_hosts_status",
        ),
        # (workspace_id, user_id, name) was the old PK; keep it unique so the
        # upsert-on-connect logic (look up by user_id+name to detect host_id
        # rotation) stays consistent.
        UniqueConstraint(
            "workspace_id", "user_id", "name", name="uq_hosts_workspace_user_id_name"
        ),
        Index("ix_hosts_sandbox_scan", "sandbox_id", "workspace_id", "host_id"),
        Index(
            "ix_hosts_terminating_sandbox_scan",
            "terminating_sandbox_id",
            "workspace_id",
            "host_id",
        ),
    )


class SqlHostModelCatalogCache(OmnigentBase):
    """
    SQLAlchemy model for the ``host_model_catalog_cache`` table.

    One row per ``(workspace_id, host_id, harness)``: the model catalog
    the host last answered a ``host.model_options`` request with, so the
    web pickers and the create-time offered check read a cached list
    instead of blocking on a live tunnel. A failed sync keeps the
    previous ``payload`` and records ``error``; a first-time failure
    stores an empty payload, so the pair reads as stale-but-known.

    :param host_id: The host the catalog came from (relates to
        ``hosts.host_id``). No DB foreign key (Rule R032).
    :param harness: Canonical harness id, e.g. ``"codex-native"``.
    :param payload: JSON list of model-option rows, opaque to SQL.
    :param fetched_at: Unix epoch seconds of the last successful sync,
        or ``None`` when only a failed sync has been recorded.
    :param error: The last sync's failure text, or ``None`` after a
        successful one.
    """

    __tablename__ = "host_model_catalog_cache"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    host_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    harness: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class SqlUserDailyCost(OmnigentBase):
    """
    SQLAlchemy model for the ``user_daily_cost`` table.

    A running per-user, per-UTC-day rollup of LLM spend, used by
    cost-aware policies (e.g. the "downgrade expensive model once a
    user has spent >$X today" sample policy) to read a user's
    accumulated daily cost as a single O(1) point lookup instead of
    aggregating the per-session ``conversations.session_usage`` blobs
    on every policy evaluation.

    One row per ``(workspace_id, user_id, day_utc)``. Incremented (UPSERT
    ``cost_usd = cost_usd + delta``) at each turn boundary from the
    cost write sites — but only when the session runs under at least
    one policy, so the table is never touched in deployments that
    have no policies configured (this keeps the shared server code
    inert against a database that lacks this table).

    :param user_id: The user the cost is attributed to — the session
        creator (``LEVEL_OWNER`` grantee), e.g.
        ``"alice@example.com"``.
    :param day_utc: The UTC calendar day the spend occurred, as an
        ISO date string ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        Bucketed by the turn's wall-clock time, so a session spanning
        midnight splits its cost across both days correctly.
    :param cost_usd: Cumulative USD spend for this user on this day.
        Starts at the first turn's delta and grows by each subsequent
        turn's delta.
    :param ask_approved_usd: Highest soft warning checkpoint (USD) the
        user has already approved continuing past for this day — read
        and written by the per-user daily cost-budget policy so an
        approved checkpoint prompts at most once per day (across all of
        the user's sessions), not once per session. ``0.0`` (the
        server default) means no checkpoint approved yet.
    :param updated_at: Unix epoch seconds of the last increment.
    """

    __tablename__ = "user_daily_cost"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    day_utc: Mapped[str] = mapped_column(String(10), primary_key=True)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False)
    ask_approved_usd: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    updated_at: Mapped[int] = mapped_column(Integer)


class SqlUsageHour(OmnigentBase):
    """
    SQLAlchemy model for the ``usage_hours`` table.

    One row per (workspace, owner, account, UTC hour, model, host, basis,
    priced): a running hourly total of LLM usage, written at the two points
    where Omnigent already records a turn's spend (the relay path's
    :func:`_accumulate_session_usage` and the native path's
    :func:`_persist_native_cumulative_usage`) and by a pushed report's
    ``activity``. Every amount, mark and per-model figure on the usage board
    reads it; :class:`SqlUserDailyCost` stays the policy rollup and is not
    rewritten by a later price.

    :param owner_id: The account the usage is attributed to, e.g.
        ``"alice@example.com"``; ``RESERVED_USER_LOCAL`` on a single-user
        server whose sessions carry no grant.
    :param account_id: The usage account: ``native:<agent key>`` for usage
        Omnigent itself recorded, else a provider-reported account id.
    :param hour_utc: Epoch seconds of the UTC hour start this usage fell in.
        Bucketing is by record time, matching the daily rollup.
    :param model: The model id the usage was priced with, or ``""`` when the
        path knows none.
    :param host_id: The host that ran the session, or ``""`` when unknown.
        Part of the key, so the board can show a host share.
    :param basis: How the money was incurred, frozen at write time so history
        never changes with a later reading: ``metered``, ``subscription``,
        ``estimate`` or ``unknown``.
    :param priced: ``1`` when ``cost_usd`` covers this row's tokens; ``0``
        keeps the token split in an unpriced row for a later one-time fill.
    :param input_tokens: Non-cached input tokens (the contract
        :func:`compute_llm_cost` expects).
    :param cached_tokens: Cache-read input tokens, priced at their own rate.
    :param cache_write_tokens: Cache-creation (cache-write) input tokens.
    :param output_tokens: Output tokens.
    :param total_tokens: The full count: input + cached + output.
    :param requests: Reported request count, when the source has one.
    :param failed: Reported failed request count, when the source has one.
    :param reasons: JSON object of failure reason to count, when reported.
    :param cost_usd: USD accumulated for this row; ``0.0`` on an unpriced row.
    :param updated_at: Unix epoch seconds of the last increment.
    """

    __tablename__ = "usage_hours"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # BIGINT: an epoch second overflows a 4-byte INTEGER in 2038, and a row
    # lives up to the report bound (400 days), not forever.
    hour_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Empty string, never NULL: every key column is non-nullable so the
    # dialect upserts compare on a plain equality.
    model: Mapped[str] = mapped_column(String(128), primary_key=True, server_default="")
    host_id: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    basis: Mapped[str] = mapped_column(String(16), primary_key=True, server_default="unknown")
    # 0/1 rather than BOOLEAN: a portable primary-key member on every engine.
    priced: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default="0")
    input_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True, server_default="0"
    )
    cached_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True, server_default="0"
    )
    cache_write_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True, server_default="0"
    )
    output_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True, server_default="0"
    )
    total_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True, server_default="0"
    )
    reasoning_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    coverage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    price_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasons: Mapped[str | None] = mapped_column(Text, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, server_default="0")
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index("ix_usage_hours_owner_hour", "workspace_id", "owner_id", "hour_utc"),
        CheckConstraint("priced IN (0, 1)", name="ck_usage_hours_priced"),
    )


class SqlUsageHourAgent(OmnigentBase):
    """Optional agent measures; main-hour identities and valuation remain authoritative."""

    __tablename__ = "usage_hour_agents"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    hour_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model: Mapped[str] = mapped_column(String(128), primary_key=True, server_default="")
    host_id: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    basis: Mapped[str] = mapped_column(String(16), primary_key=True, server_default="unknown")
    priced: Mapped[int] = mapped_column(SmallInteger, primary_key=True, server_default="0")
    agent: Mapped[str] = mapped_column(String(32), primary_key=True)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger().evaluates_none(), nullable=True)
    cached_tokens: Mapped[int | None] = mapped_column(BigInteger().evaluates_none(), nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True
    )
    output_tokens: Mapped[int | None] = mapped_column(BigInteger().evaluates_none(), nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger().evaluates_none(), nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(
        BigInteger().evaluates_none(), nullable=True
    )
    requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float().evaluates_none(), nullable=True)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index("ix_usage_hour_agents_owner_hour", "workspace_id", "owner_id", "hour_utc"),
        CheckConstraint("priced IN (0, 1)", name="ck_usage_hour_agents_priced"),
    )


def _usage_key(length: int) -> String:
    return String(length).with_variant(
        MySQLVarchar(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


class SqlUsageProjectDay(OmnigentBase):
    """Per-project, per-UTC-day, per-model LLM usage rollup.

    Updated O(1) at the turn and native usage write seams; ``project_id`` is
    frozen at write time (empty string for unfiled sessions).
    """

    __tablename__ = "usage_project_days"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    owner_id: Mapped[str] = mapped_column(_usage_key(128), primary_key=True)
    project_id: Mapped[str] = mapped_column(_usage_key(64), primary_key=True)
    day_utc: Mapped[str] = mapped_column(_usage_key(10), primary_key=True)
    model: Mapped[str] = mapped_column(_usage_key(128), primary_key=True)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Double, nullable=False)
    sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    project_sessions: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Session running time (turn start to turn end) attributed to the turn's end day.
    active_seconds: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_usage_project_days_owner_day",
            "workspace_id",
            "owner_id",
            "day_utc",
            "project_id",
            "model",
        ),
    )


class SqlUsageProjectDaySession(OmnigentBase):
    """Distinct-session deduplication set for model and project-day counts."""

    __tablename__ = "usage_project_day_sessions"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    owner_id: Mapped[str] = mapped_column(_usage_key(128), primary_key=True)
    project_id: Mapped[str] = mapped_column(_usage_key(64), primary_key=True)
    day_utc: Mapped[str] = mapped_column(_usage_key(10), primary_key=True)
    bucket_kind: Mapped[str] = mapped_column(_usage_key(16), primary_key=True)
    model: Mapped[str] = mapped_column(_usage_key(128), primary_key=True)
    session_id: Mapped[str] = mapped_column(_usage_key(64), primary_key=True)


class SqlUsageAccountRelation(OmnigentBase):
    """
    SQLAlchemy model for the ``usage_account_relations`` table.

    One immutable record per owner/workspace destination account asserting
    that the account reports a stable source pool under a parent account. The
    row is written only from a validated report-v2 ``pool_relation`` claim, and
    an older reporter that omits the claim never removes it.

    ``usage_hours`` keeps its original ``account_id`` and ``basis``; this table
    is joined onto those rows at read time, so a proven ``usage`` channel at or
    after ``effective_from_hour`` joins that pool while earlier and
    non-usage rows stay at the parent with no pool. No foreign key is guessed
    from ``window.group`` or ``band`` (schema Rule R032): the parent's existence
    in the same owner/workspace scope is enforced by the application under the
    writer's transaction.

    :param workspace_id: Tenant partition key owning this row.
    :param owner_id: The authenticated owner of both accounts.
    :param account_id: The destination account the relation was reported on;
        the exporter's stable identity, never a display label.
    :param parent_account_id: The parent account the pool rolls into; it must
        exist for the same owner in the same workspace.
    :param pool_id: The exporter's stable pool identity (namespace + digest).
    :param channel: ``usage``, ``metered_cost``, ``list_cost`` or ``quota``.
    :param display_name: The pool's last-reported label; a label edit changes
        this column only, never the identity columns.
    :param effective_from_hour: Epoch seconds of a UTC hour boundary; rows
        before it stay unattributed at the parent.
    :param created_at: Unix epoch seconds the relation was first stored.
    :param updated_at: Unix epoch seconds of the last display-name refresh.
    """

    __tablename__ = "usage_account_relations"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    parent_account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pool_id: Mapped[str] = mapped_column(String(128), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_from_hour: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        # One logical (parent, pool, channel) per owner: a second destination
        # account may join the same pool only through its own distinct channel.
        UniqueConstraint(
            "workspace_id",
            "owner_id",
            "parent_account_id",
            "pool_id",
            "channel",
            name="uq_usage_account_relations_logical",
        ),
        Index(
            "ix_usage_account_relations_owner_parent",
            "workspace_id",
            "owner_id",
            "parent_account_id",
        ),
        CheckConstraint(
            "channel IN ('usage', 'metered_cost', 'list_cost', 'quota')",
            name="ck_usage_account_relations_channel",
        ),
    )


class SqlScheduledTask(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_tasks`` table.

    A scheduled task is a saved, scheduled instruction that fires an agent
    session on a recurring schedule (``rrule``).

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param name: Human-readable task name, e.g. ``"nightly triage"``.
    :param prompt: The instruction dispatched to the agent on each firing.
    :param rrule: The required RFC 5545 recurrence rule for the recurring
        trigger, e.g. ``"FREQ=DAILY;BYHOUR=9;BYMINUTE=0"``. Evaluated in
        ``timezone``.
    :param user_id: User the spawned session's ``LEVEL_OWNER`` grant is
        written for — who the run belongs to, e.g. ``"alice@example.com"``.
        ``None`` in single-user / OSS mode; the fire path resolves it to the
        reserved ``"local"`` user.
    :param agent_id: The stored agent bound to this task (relates to
        ``agents.id``); ``None`` when the task binds a saved library Agent
        instead. Cascade cleanup on agent deletion is application-owned — there
        is no DB-level foreign key (schema Rule R032).
    :param custom_agent_id: The saved library Agent bound to this task
        (``custom_agents.id``, ``ca_<hex>``); ``None`` when the task binds an
        ``agents`` row. Exactly one of ``agent_id`` / ``custom_agent_id`` is
        set, so the store surfaces their single set value as the entity's
        ``agent_id``. No DB foreign key (schema Rule R032).
    :param project_id: The project the task was created in, whose calling
        defaults apply at fire time (relates to ``projects.id``). ``None``
        means the master table only. No DB foreign key (Rule R032).
    :param explicit_null_fields: JSON list of request field names the creator
        sent as explicit nulls, so a deferred fire does not refill them from
        the calling-defaults chain. Opaque, never SQL-queried. ``None`` when
        the creator omitted the fields entirely.
    :param model_override: Per-task LLM model override, e.g.
        ``"claude-opus-4-7"``. ``None`` means use the agent default.
    :param reasoning_effort: Per-task reasoning-effort hint, e.g. ``"high"``.
        ``None`` means use the agent default.
    :param permission_mode: Per-task permission mode for native coding harnesses
        that support one (Claude Code), e.g. ``"acceptEdits"``. The fire path
        turns it into the runner's ``--permission-mode`` launch arg. ``None``
        means use the agent default.
    :param workspace: Absolute path on disk where a fired session's runner
        should start (the source repo / working dir). ``None`` when unset.
    :param base_branch: Git base ref a firing branches FROM when it creates a
        worktree at fire time (mirrors session-create's ``git.base_branch``
        input). Pairs with ``workspace``:
        ``workspace`` is where, ``base_branch`` is what to branch from. ``None``
        when unset. The per-run *output* branch is not stored on the definition.
    :param execution_target: Where a firing runs —
        ``connected_host``/``managed_sandbox``. ``connected_host`` resolves the
        owner's live host at fire time (see ``host_id``); ``managed_sandbox``
        provisions/adopts a sandbox at fire time. Stored as a stable int code
        (see omnigent.db.enum_codecs SCHEDULED_TASK_EXECUTION_TARGET); the store
        converts to/from the string name at the row↔entity boundary. Defaults to
        ``connected_host``.
    :param host_id: For ``execution_target=connected_host``, the specific host
        to run on (relates to ``hosts.host_id``; no DB foreign key, Rule R032).
        ``None`` means "the owner's freshest online host". Always ``None`` for
        ``managed_sandbox`` (the sandbox is provisioned/adopted under a
        deterministic id at fire time, so there is nothing to pin).
    :param timezone: IANA timezone the trigger is evaluated in, e.g.
        ``"America/Los_Angeles"``.
    :param state: Lifecycle state — ``active``/``paused``/``deleted``/``completed``.
        The scheduler only dispatches ``active`` tasks; ``completed`` schedules
        have no remaining occurrences.
        Stored as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_STATE); the store converts to/from the string name at the
        row↔entity boundary. Defaults to ``active``.
    :param last_run_at: Unix epoch seconds of the most recent firing, or
        ``None`` if it has never fired.
    :param last_run_conversation_id: The conversation created by the most recent
        firing (relates to ``conversations.id``). ``None`` if never fired or the
        referenced conversation was deleted (application-owned SET-NULL cleanup;
        no DB foreign key).
    :param session_mode: Which session each firing uses — ``new`` (a new session
        per firing) or ``continue`` (one session, ``session_id``, across
        firings). Stored as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_SESSION_MODE). Defaults to ``new``.
    :param session_id: For ``session_mode=continue``, the session firings
        continue (relates to ``conversations.id``; no DB foreign key, Rule R032).
        ``None`` until the first such firing creates it, unless a session was
        chosen.
    :param workflow_id: The saved workflow every run starts as a run of (relates
        to ``workflows.id``; no DB foreign key, Rule R032). ``None`` for a task
        that runs no saved workflow.
    :param kind: What the task is for — ``automation`` (1, the default),
        ``reminder`` (2), a one-time message an agent set for its own session, or
        ``timer`` (3), a hidden one-shot or repeating wake an agent set with
        ``sys_timer_set``. Clients list only automations; timers also have their
        own schedule arithmetic and delivery.
    :param smart_routing: Whether the task's runs use Smart Routing instead of
        a fixed model: on (1) or off (2). ``None`` until the owner chooses.
    :param notifications: Whether the sessions the task's runs start notify its
        owner; ``False`` starts them muted. Defaults to ``True``.
    :param max_retries: How many times a run whose startup failed is started
        again. Defaults to ``0``, which never retries.
    :param overlap_mode: What a due occurrence does while the task's previous
        run is still going: start anyway (1, the default), be skipped (2) or
        wait in a queue (3).
    :param run_placement: Where each new run starts — ``separate`` (1) or
        ``under_lead`` (2). ``None`` uses the default placement for the task's configuration.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if the
        row has never been updated.
    """

    __tablename__ = "scheduled_tasks"
    account_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    next_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Opaque grant reference, never credentials.
    delegation_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16, primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Opaque free text, never SQL-queried — stored compressed (CompressedText).
    prompt: Mapped[str] = mapped_column(CompressedText, nullable=False)
    # RFC 5545 recurrence rule, e.g. "FREQ=DAILY;BYHOUR=9;BYMINUTE=0".
    rrule: Mapped[str] = mapped_column(String(512), nullable=False)
    # Session-owner identity: the spawned run's LEVEL_OWNER grant is written
    # for this user. Nullable — None in single-user/OSS mode (the fire path
    # resolves null to the reserved "local" user). String(128) to match
    # session_permissions.user_id (the column the LEVEL_OWNER grant is
    # written into) and every other user-identity column in this schema.
    user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Relates to agents.id. No DB foreign key (Rule R032); cascade is app-owned.
    agent_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # Saved library Agent binding (custom_agents.id, ``ca_<hex>``; width matches
    # that column). Exactly one of agent_id / custom_agent_id is set (see
    # ck_scheduled_tasks_agent_binding); no DB foreign key (Rule R032).
    custom_agent_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Relates to projects.id. No DB foreign key (Rule R032); NULL = master only.
    project_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    paused_by_archive_batch: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # JSON list of request fields sent as explicit nulls; opaque, never queried.
    explicit_null_fields: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Per-task overrides — None means fall back to the agent default. Widths
    # mirror the matching conversations.* override columns.
    model_override: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reasoning_effort: Mapped[str | None] = mapped_column(String(32), nullable=True)
    speed: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Per-task permission mode for native coding harnesses that carry one
    # (Claude Code). The fire path converts it to the runner's
    # ``--permission-mode`` launch arg. NULL = use the agent default.
    permission_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # JSON list of MCP service names every fired session starts with. NULL = none.
    mcp_services: Mapped[str | None] = mapped_column(String(4096), nullable=True)
    # Per-firing cost budget in USD. When set, the fire path attaches a
    # cost_budget policy to each spawned session. NULL = no per-firing cap.
    max_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    workspace: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Git base ref a firing branches from when it creates a worktree at fire
    # time (mirrors session-create's git.base_branch input). None when unset.
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Where a firing runs, as a stable int code (see omnigent.db.enum_codecs
    # SCHEDULED_TASK_EXECUTION_TARGET: connected_host=1, managed_sandbox=2).
    # connected_host → resolve the owner's live host at fire time (see host_id);
    # managed_sandbox → provision/adopt a sandbox at fire time. Defaults to
    # connected_host so existing rows keep connected-host behavior. The store
    # converts to/from the string name at the row↔entity boundary.
    execution_target: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # For execution_target=connected_host: the specific host to run on (relates
    # to hosts.host_id; No DB foreign key, Rule R032). None = "the owner's
    # freshest online host, whichever". Always None for managed_sandbox (the
    # sandbox is provisioned/adopted under a deterministic id at fire time, so
    # there is nothing to pin here).
    host_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="UTC")
    # Enum stored as a stable int code (see omnigent.db.enum_codecs
    # SCHEDULED_TASK_STATE: active=1, paused=2, deleted=3, completed=4). The
    # store converts to/from the string name at the row↔entity boundary.
    state: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    last_run_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Relates to conversations.id. No DB foreign key (Rule R032); the
    # application nulls this out when the referenced conversation is deleted.
    last_run_conversation_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # Stable int code (see omnigent.db.enum_codecs SCHEDULED_TASK_SESSION_MODE:
    # new=1, continue=2). Defaults to new so existing tasks keep a new session
    # per firing.
    session_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # Relates to conversations.id. No DB foreign key (Rule R032).
    session_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # The session each run's new session starts as a copy of. Relates to
    # conversations.id. No DB foreign key (Rule R032).
    source_session_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # The saved workflow every run starts as a run of. Relates to workflows.id.
    # No DB foreign key (Rule R032).
    workflow_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # Stable int code: automation=1, reminder=2, timer=3. Defaults to automation so
    # existing tasks keep listing as automations.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # Stable int code: on=1, off=2. NULL keeps "never chosen" apart from off.
    smart_routing: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # False starts run sessions muted for the task's owner.
    notifications: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    # Defaults keep existing tasks, and servers that omit these, on today's behavior.
    max_retries: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")
    # Stable int code: allow=1, skip=2, queue=3.
    overlap_mode: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="1")
    # Stable int code (see omnigent.db.enum_codecs SCHEDULED_TASK_RUN_PLACEMENT:
    # separate=1, under_lead=2). NULL reads as separate so existing rows need
    # no backfill.
    run_placement: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("state IN (1, 2, 3, 4)", name="ck_scheduled_tasks_lifecycle_state"),
        CheckConstraint("execution_target IN (1, 2)", name="ck_scheduled_tasks_execution_target"),
        # A task binds exactly one agent: a stored ``agents`` row or a saved
        # library Agent, never both and never neither.
        CheckConstraint(
            "(agent_id IS NULL) <> (custom_agent_id IS NULL)",
            name="ck_scheduled_tasks_agent_binding",
        ),
        CheckConstraint("session_mode IN (1, 2)", name="ck_scheduled_tasks_session_mode"),
        CheckConstraint("kind IN (1, 2, 3)", name="ck_scheduled_tasks_task_kind"),
        CheckConstraint("smart_routing IN (1, 2)", name="ck_scheduled_tasks_smart_routing"),
        CheckConstraint("overlap_mode IN (1, 2, 3)", name="ck_scheduled_tasks_overlap_mode"),
        # SQLite stores any value in a SMALLINT column, so it could hold a long string.
        CheckConstraint(
            "typeof(max_retries) = 'integer'", name="ck_scheduled_tasks_max_retries_integer"
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint("run_placement IN (1, 2)", name="ck_scheduled_tasks_run_placement"),
        Index("ix_scheduled_tasks_due", "state", "next_run_at", "workspace_id", "id"),
        Index(
            "ix_scheduled_tasks_session_wakes",
            "workspace_id",
            "session_id",
            "state",
            "next_run_at",
        ),
        # Covers a user's task listing ordered by creation time.
        Index(
            "ix_scheduled_tasks_user_scope",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
        # Lists one kind of a user's tasks without reading other kinds' rows, and finds
        # any task of a kind in one lookup, as the timer-kind downgrade does.
        Index(
            "ix_scheduled_tasks_kind_scope",
            "kind",
            "workspace_id",
            "user_id",
            "created_at",
            "id",
        ),
        # Pages one agent's tasks across owners, e.g. every proactive-agent task.
        Index("ix_scheduled_tasks_agent", "workspace_id", "agent_id", "id"),
    )


class SqlScheduledTaskRun(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_task_runs`` table.

    One row per firing of a scheduled task — the run history. Recorded and
    advanced by the scheduler as a firing moves through its lifecycle.

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param scheduled_task_id: The task this run belongs to (relates to
        ``scheduled_tasks.id``; also a :class:`Uuid16`). Indexed for per-task
        history listing. Cascade cleanup on task deletion is application-owned —
        no DB foreign key (Rule R032).
    :param conversation_id: The conversation created by this firing (relates to
        ``conversations.id``). ``None`` before dispatch, or after the referenced
        conversation is deleted (application-owned SET-NULL; no DB foreign key).
    :param status: Lifecycle state —
        ``scheduled``/``starting``/``running``/``succeeded``/``failed``/``skipped``. Stored
        as a stable int code (see omnigent.db.enum_codecs
        SCHEDULED_TASK_RUN_STATUS); the store converts to/from the string name
        at the row↔entity boundary.
    :param scheduled_at: Unix epoch seconds the firing was scheduled for.
    :param fired_at: Unix epoch seconds dispatch actually began, or ``None`` if
        it has not fired yet.
    :param finished_at: Unix epoch seconds the run reached a terminal state, or
        ``None`` if still pending/running.
    :param error: Failure detail when ``status = 'failed'``; ``None`` otherwise.
    :param error_code: Short failure classification (e.g. ``"timeout"``,
        ``"rate_limited"``) for future retryable-vs-terminal retry logic;
        ``None`` unless ``status = 'failed'``.
    :param trigger_kind: What started the run, as a stable int code: its
        schedule (1), a Run now request (2) or a retry of an earlier run (3).
        It repeats the prefix of ``trigger_key`` as an integer an index can
        seek. ``None`` on a run recorded by a release without this column.
    :param prompt_dispatch: Whether the run's prompt has left the executor that
        claimed it, as a stable int code: not started (1) or started (2).
        ``None`` on a run claimed by a release that doesn't record it, which
        proves nothing either way.
    """

    __tablename__ = "scheduled_task_runs"
    # Canonical occurrence key, without trailing whitespace.
    trigger_key: Mapped[str | None] = mapped_column(
        String(256).with_variant(
            MySQLVarchar(256, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"
        ),
        nullable=True,
    )
    # The occurrence's assigned host, independent of later task edits.
    host_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    lease_expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16, primary_key=True)
    # Relates to scheduled_tasks.id. No DB foreign key (Rule R032); cascade is
    # app-owned.
    scheduled_task_id: Mapped[str] = mapped_column(Uuid16, nullable=False)
    # Relates to conversations.id. No DB foreign key; app nulls on delete.
    conversation_id: Mapped[str | None] = mapped_column(Uuid16, nullable=True)
    # SCHEDULED_TASK_RUN_STATUS int code; 6 represents starting.
    status: Mapped[int] = mapped_column(SmallInteger)
    scheduled_at: Mapped[int] = mapped_column(BigInteger)
    fired_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    finished_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Opaque free-text error blob, never SQL-queried — stored compressed.
    error: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    # Short, queryable failure classification token (e.g. "timeout",
    # "rate_limited") for future retry logic. Bounded plain string, not a blob;
    # no CHECK constraint (no code taxonomy defined yet).
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Stable int code: schedule=1, manual=2, retry=3.
    trigger_kind: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Stable int code: not_started=1, started=2.
    prompt_dispatch: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (1, 2, 3, 4, 5, 6)",
            name="ck_scheduled_task_runs_dispatch_status",
        ),
        CheckConstraint("trigger_kind IN (1, 2, 3)", name="ck_scheduled_task_runs_trigger_kind"),
        CheckConstraint(
            "prompt_dispatch IN (1, 2)", name="ck_scheduled_task_runs_prompt_dispatch"
        ),
        UniqueConstraint(
            "workspace_id",
            "scheduled_task_id",
            "trigger_key",
            name="uq_scheduled_task_runs_occurrence",
        ),
        Index(
            "ix_scheduled_task_runs_expired_claims",
            "status",
            "lease_expires_at",
            "workspace_id",
            "id",
        ),
        Index(
            "ix_scheduled_task_runs_scheduled_task_id",
            "workspace_id",
            "scheduled_task_id",
            "scheduled_at",
            "id",
        ),
        # Reverse lookup conversation_id -> run for the event-driven completion
        # hook (get_running_run_by_conversation), which fires on every turn's
        # terminal edge; without this the lookup is a full-table scan.
        # Superseded by ix_scheduled_task_runs_conversation_status; a later
        # migration drops it after an observation period.
        Index(
            "ix_scheduled_task_runs_conversation_id",
            "workspace_id",
            "conversation_id",
        ),
        # The same lookup once a continued session has collected one run per
        # firing: status keeps it to the running run.
        Index(
            "ix_scheduled_task_runs_conversation_status",
            "workspace_id",
            "conversation_id",
            "status",
            "id",
        ),
        # Seeks a task's runs of one status and kind, such as its waiting retry, and
        # the ones of them scheduled after a given time, without reading its history.
        Index(
            "ix_scheduled_task_runs_task_status",
            "workspace_id",
            "scheduled_task_id",
            "status",
            "trigger_kind",
            "scheduled_at",
            "id",
        ),
    )


class SqlScheduledRunLeadNotice(OmnigentBase):
    """Completion notice awaiting validation and admission to the peer queue."""

    __tablename__ = "scheduled_run_lead_notices"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[str] = mapped_column(Uuid16, primary_key=True)
    scheduled_task_id: Mapped[str] = mapped_column(Uuid16, nullable=False)
    conversation_id: Mapped[str] = mapped_column(Uuid16, nullable=False)
    task_name: Mapped[str] = mapped_column(String(256), nullable=False)
    task_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    queued_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    attempt_after: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        Index(
            "ix_scheduled_run_lead_notices_due",
            "attempt_after",
            "workspace_id",
            "run_id",
        ),
    )


class SqlProjectRepository(OmnigentBase):
    """
    SQLAlchemy model for the ``project_repositories`` table.

    One registered repository of a collaboration project. A project may span
    more than one repository because a coordination root with a nested clone
    is two repositories, not two directories.

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param project_id: The project this repository is registered on (relates
        to ``projects.id``). No DB foreign key (Rule R032); cleanup on
        project deletion is application-owned.
    :param name: Stable identity; unique per project.
    :param role: ``"code"`` for the repository the project's agents change,
        ``"related"`` for the rest. At most one code repository per project,
        enforced by the store.
    :param remote_url: The shared remote. Carries no credentials; may be
        empty when no git location is registered.
    :param default_branch: The repository's default branch name.
    :param context_manifest_path: Repo-relative path of the project-context
        manifest, e.g. ``".agents/project/manifest.json"``.
    :param revision: Bumped on any change.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if
        the row has never been updated.
    """

    __tablename__ = "project_repositories"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Relates to projects.id. No DB foreign key (Rule R032); cascade is app-owned.
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default="related", server_default="related"
    )
    remote_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    context_manifest_path: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        default=".agents/project/manifest.json",
        server_default=".agents/project/manifest.json",
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "project_id",
            "name",
            name="uq_project_repositories_name",
        ),
        Index(
            "ix_project_repositories_project",
            "workspace_id",
            "project_id",
            "id",
        ),
    )


class SqlProjectHostBinding(OmnigentBase):
    """
    SQLAlchemy model for the ``project_host_bindings`` table.

    One host's local directory for a registered repository: one global
    project identity, N per-host records each naming a local path. Binding
    granularity is host → directory, never agent → directory.

    :param id: UUID primary key stored as 16 raw bytes (see :class:`Uuid16`),
        surfaced as a bare 32-char hex string (no dashes).
    :param project_id: The project this binding belongs to (relates to
        ``projects.id``). No DB foreign key (Rule R032).
    :param host_id: The bound host (relates to ``hosts.host_id``). No DB
        foreign key (Rule R032).
    :param name: Binding name; ``primary`` is the conventional value. Unique
        per (project, host).
    :param is_primary: At most one true per (project_id, host_id), enforced
        by the store — a second primary is rejected, never silently applied.
    :param repository_id: Which registered repository this directory holds
        (relates to ``project_repositories.id``). No DB foreign key (Rule
        R032).
    :param workspace: Absolute path as the host canonicalised it, never as
        typed. Host-native syntax is preserved (POSIX, Windows drive, UNC).
    :param enabled: Disabled bindings are skipped at claim time.
    :param revision: Bumped on any change.
    :param path_verified_at: Unix epoch seconds of the last successful
        ``host.stat``, or ``None`` if never verified.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if
        the row has never been updated.
    """

    __tablename__ = "project_host_bindings"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Relates to projects.id. No DB foreign key (Rule R032); cascade is app-owned.
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    # Relates to hosts.host_id. No DB foreign key (Rule R032).
    host_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Relates to project_repositories.id. No DB foreign key (Rule R032).
    repository_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    workspace: Mapped[str] = mapped_column(String(2048), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    path_verified_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "project_id",
            "host_id",
            "name",
            name="uq_project_host_bindings_name",
        ),
        Index(
            "ix_project_host_bindings_project",
            "workspace_id",
            "project_id",
            "id",
        ),
    )


class SqlProjectHostEntry(OmnigentBase):
    """
    SQLAlchemy model for the ``project_host_entries`` table.

    One project's own directory on one host — the entry its sessions open in.
    Entries are a project setting of their own, separate from the registered
    repositories and host bindings: they work with collaboration off, and once
    a project has one, it is its only root on that host. Host-native syntax is
    preserved (POSIX, Windows drive, UNC).

    :param project_id: The project this entry belongs to (relates to
        ``projects.id``). No DB foreign key (Rule R032).
    :param host_id: The host this entry lives on (relates to
        ``hosts.host_id``). No DB foreign key (Rule R032).
    :param workspace: Absolute path as the host canonicalised it, never as
        typed.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if
        the row has never been updated.
    """

    __tablename__ = "project_host_entries"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    # Relates to projects.id. No DB foreign key (Rule R032); cascade is app-owned.
    project_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Relates to hosts.host_id. No DB foreign key (Rule R032).
    host_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    workspace: Mapped[str] = mapped_column(String(2048), nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


class SqlSessionHandoff(OmnigentBase):
    """Durable hand-off between sessions in one workspace."""

    __tablename__ = "session_handoffs"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sender_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    receiver_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    create_session: Mapped[bool] = mapped_column(Boolean, nullable=False)
    project_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    host_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    root: Mapped[str | None] = mapped_column(Text, nullable=True)
    checkout: Mapped[str | None] = mapped_column(Text, nullable=True)
    worktree: Mapped[str | None] = mapped_column(Text, nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    git_plan: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    brief_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    brief: Mapped[str] = mapped_column(CompressedText, nullable=False)
    allow_onward: Mapped[bool] = mapped_column(Boolean, nullable=False)
    parent_handoff_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    disclosure: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    brief_peer_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    result_peer_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    result_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    stop_peer_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    stop_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    outcome: Mapped[str | None] = mapped_column(CompressedText, nullable=True)
    lease_until: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    cancel_requested_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reported_at: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_session_handoffs_owner_state", "workspace_id", "owner_user_id", "state"),
        Index(
            "ix_session_handoffs_sender_created", "workspace_id", "sender_session_id", "created_at"
        ),
        Index(
            "ix_session_handoffs_receiver_state", "workspace_id", "receiver_session_id", "state"
        ),
        Index("ix_session_handoffs_state_expires", "workspace_id", "state", "expires_at"),
        Index(
            "ix_session_handoffs_branch_state",
            "workspace_id",
            "host_id",
            "checkout",
            "git_branch",
            "state",
            mysql_length={"checkout": 191},
        ),
    )


class SqlSessionPeerMessage(OmnigentBase):
    """
    SQLAlchemy model for the ``session_peer_messages`` table.

    Durable peer messages between two sessions the same user owns: the
    server stores a record whenever a send cannot be delivered inline
    (receiver busy, offline, policy hold) and a background sweeper
    delivers, expires, or fails it. Delivered messages become ordinary
    conversation items; the record keeps the disposition and reply.

    :param id: UUID primary key (see :class:`Uuid16`), surfaced as a bare
        32-char hex string (no dashes).
    :param sender_session_id: The sending session (relates to
        ``conversations.id``). No DB foreign key (Rule R032).
    :param receiver_session_id: The receiving session (relates to
        ``conversations.id``). No DB foreign key (Rule R032).
    :param correlation_id: Optional caller correlation id (≤ 64 chars),
        used to thread replies and match them to the original record.
    :param ref: ``correlation_id`` or the id hex — the envelope always
        carries it so a reply can be matched to this record.
    :param text: Message text. Opaque free text, never SQL-filtered —
        stored compressed (CompressedText).
    :param state: ``pending``/``queued``/``held``/``delivering``/
        ``delivered``/``failed``/``expired``/``refused_by_user``.
    :param reason: Short disposition classification (e.g. ``offline``,
        ``closed``, ``feature_disabled``), or ``None``.
    :param created_at: Unix epoch seconds at row creation.
    :param updated_at: Unix epoch seconds of the last write, or ``None``.
    :param expires_at: Unix epoch seconds the sweeper expires the record.
    :param reply_peer_id: The reply record's id (relates to
        ``session_peer_messages.id``), or ``None``. No DB foreign key
        (Rule R032).
    :param replied_at: Unix epoch seconds the reply was recorded, or
        ``None``.
    :param relay_depth: Relay hops since the sender's latest human input
        (1 when that input was human, else the trigger's depth + 1).
    :param not_before: Earliest Unix epoch second the sweeper may deliver
        this record, or ``None`` when it may deliver immediately.
    :param notice_owed_at: Unix epoch second the terminal record's
        back-notice was left unposted for its sender, or ``None`` when no
        notice is owed.
    :param pair_sequence: Durable admission order within one sender/receiver pair.
    """

    __tablename__ = "session_peer_messages"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # Relate to conversations.id. No DB foreign keys (Rule R032); cascade
    # is app-owned.
    sender_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    receiver_session_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ref: Mapped[str] = mapped_column(String(64), nullable=False)
    # Opaque free text, never SQL-queried — stored compressed (CompressedText).
    text: Mapped[str] = mapped_column(CompressedText, nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    # Relates to session_peer_messages.id. No DB foreign key (Rule R032).
    reply_peer_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    in_reply_to: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    accepted_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    replied_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relay_depth: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1", default=1
    )
    not_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notice_owed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pair_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        # Receiver-side reads: the sweeper and the held panel.
        Index(
            "ix_session_peer_messages_receiver",
            "workspace_id",
            "receiver_session_id",
            "state",
            "id",
        ),
        # Sender-side reads: dispositions and back-notices.
        Index(
            "ix_session_peer_messages_sender",
            "workspace_id",
            "sender_session_id",
            "created_at",
            "id",
        ),
        # Reply matching by envelope ref.
        Index(
            "ix_session_peer_messages_ref",
            "workspace_id",
            "ref",
            "id",
        ),
        Index(
            "ix_session_peer_messages_pair_sequence",
            "workspace_id",
            "sender_session_id",
            "receiver_session_id",
            "pair_sequence",
        ),
    )


def _task_board_key(length: int) -> String:
    return String(length).with_variant(
        MySQLVarchar(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


class SqlTaskBoardSource(OmnigentBase):
    __tablename__ = "task_board_sources"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(128))
    source: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)
    last_write: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    complete_updated: Mapped[float | None] = mapped_column(Double)
    complete_version: Mapped[str | None] = mapped_column(Text)
    issues: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    source_generation: Mapped[str | None] = mapped_column(
        String(32), default=lambda: uuid.uuid4().hex
    )
    source_display: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    snapshot_state: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    project_id: Mapped[str | None] = mapped_column(_task_board_key(64), nullable=True)


class SqlTaskBoardItem(OmnigentBase):
    __tablename__ = "task_board_items"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    uid: Mapped[str] = mapped_column(_task_board_key(255), primary_key=True)
    body: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    progress: Mapped[str] = mapped_column(String(16), nullable=False)
    group_id: Mapped[str] = mapped_column(_task_board_key(64), nullable=False, default="")
    project_key: Mapped[str] = mapped_column(
        _task_board_key(72), nullable=False, default="", server_default=""
    )
    source_updated: Mapped[float] = mapped_column(Double, nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closed_at: Mapped[float | None] = mapped_column(Double)
    closed_seen_at: Mapped[float | None] = mapped_column(Double)
    closed_key: Mapped[float | None] = mapped_column(Double)
    planned_key: Mapped[float | None] = mapped_column(Double)
    key_text: Mapped[str] = mapped_column(
        _task_board_key(64), nullable=False, default="", server_default=""
    )
    changed_at: Mapped[float] = mapped_column(Double, nullable=False)
    gone_at: Mapped[float | None] = mapped_column(Double)
    # Lowercased key, title, and next step; history search matches substrings here.
    search_text: Mapped[str] = mapped_column(
        String(1024), nullable=False, default="", server_default=""
    )
    __table_args__ = (
        Index("ix_task_board_items_changed", "workspace_id", "owner_id", "changed_at"),
        Index("ix_task_board_items_closed", "workspace_id", "owner_id", "closed_at"),
        Index(
            "ix_task_board_items_project_group_closed",
            "workspace_id",
            "owner_id",
            "project_key",
            "group_id",
            "closed_key",
            "uid",
            "source_id",
        ),
        Index(
            "ix_task_board_items_project_closed",
            "workspace_id",
            "owner_id",
            "project_key",
            "closed_key",
            "uid",
            "source_id",
        ),
        Index(
            "ix_task_board_items_project_changed",
            "workspace_id",
            "owner_id",
            "project_key",
            "changed_at",
            "uid",
            "source_id",
        ),
        Index(
            "ix_task_board_items_group_closed",
            "workspace_id",
            "owner_id",
            "group_id",
            "closed_key",
            "uid",
            "source_id",
        ),
        Index(
            "ix_task_board_items_source_group_closed",
            "workspace_id",
            "owner_id",
            "source_id",
            "group_id",
            "closed_key",
            "uid",
        ),
        Index(
            "ix_task_board_items_closed_key",
            "workspace_id",
            "owner_id",
            "closed_key",
            "uid",
            "source_id",
        ),
        Index("ix_task_board_items_planned_key", "workspace_id", "owner_id", "planned_key"),
        Index(
            "ix_task_board_items_key_text",
            "workspace_id",
            "owner_id",
            "key_text",
            "uid",
            "source_id",
        ),
        Index(
            "ix_task_board_items_project_key_text",
            "workspace_id",
            "owner_id",
            "project_key",
            "key_text",
            "uid",
            "source_id",
        ),
        # Alembic owns the PostgreSQL index (its migration enables pg_trgm);
        # CRDB bootstrap creates this trigram inverted index from model metadata.
        Index(
            "ix_task_board_items_search_trgm",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ).ddl_if(dialect="cockroachdb"),
    )


class SqlTaskBoardWorkLabel(OmnigentBase):
    """Distinct workedBy hosts and agents per owner, offered as history filters."""

    __tablename__ = "task_board_work_labels"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    value: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)


class SqlTaskBoardItemWorkLabel(OmnigentBase):
    """Exact indexed host/agent membership per task board item."""

    __tablename__ = "task_board_item_work_labels"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    value: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    uid: Mapped[str] = mapped_column(_task_board_key(255), primary_key=True)
    __table_args__ = (
        Index(
            "ix_task_board_item_work_labels_item",
            "workspace_id",
            "owner_id",
            "source_id",
            "uid",
            "kind",
            "value",
        ),
    )


class SqlTaskBoardCloseHour(OmnigentBase):
    """Hourly closed and opened counts per owner and project key.

    ``closed_n`` is every close; ``done_n`` and ``failed_n`` split it by outcome, so
    cancelled (dropped / split) closes are ``closed_n - done_n - failed_n``.
    """

    __tablename__ = "task_board_close_hours"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    hour_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    closed_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    opened_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    done_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    __table_args__ = (
        Index(
            "ix_task_board_close_hours_owner_hour",
            "workspace_id",
            "owner_id",
            "hour_utc",
            "project_key",
        ),
    )


class SqlTaskBoardScopeCount(OmnigentBase):
    """Open visible item counts per owner, project key, and series group."""

    __tablename__ = "task_board_scope_counts"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    group_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    open_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class SqlTaskBoardProjectCount(OmnigentBase):
    """Per-project task totals for visible items: open, done, cancelled, first and last done."""

    __tablename__ = "task_board_project_counts"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    open_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    done_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    cancelled_n: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Earliest opened hour (epoch seconds) of a counted item.
    first_at: Mapped[int | None] = mapped_column(BigInteger)
    # Latest closed_key of a counted completed item.
    last_done_at: Mapped[float | None] = mapped_column(Double)


class SqlTaskBoardFile(OmnigentBase):
    """One file a task reports, derived from its item; present only while its source is visible."""

    __tablename__ = "task_board_files"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    file_id: Mapped[str] = mapped_column(_task_board_key(32), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), nullable=False)
    uid: Mapped[str] = mapped_column(_task_board_key(255), nullable=False)
    project_key: Mapped[str] = mapped_column(
        _task_board_key(72), nullable=False, default="", server_default=""
    )
    group_id: Mapped[str] = mapped_column(
        _task_board_key(64), nullable=False, default="", server_default=""
    )
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False)
    ord: Mapped[int] = mapped_column(Integer, nullable=False)
    host: Mapped[str] = mapped_column(
        _task_board_key(128), nullable=False, default="", server_default=""
    )
    path: Mapped[str] = mapped_column(String(2048), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    ext: Mapped[str] = mapped_column(String(16), nullable=False, default="", server_default="")
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    size: Mapped[int | None] = mapped_column(BigInteger)
    modified: Mapped[float] = mapped_column(Double, nullable=False)
    old: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (
        Index("ix_task_board_files_item", "workspace_id", "owner_id", "source_id", "uid"),
        Index("ix_task_board_files_modified", "workspace_id", "owner_id", "modified", "file_id"),
        Index(
            "ix_task_board_files_project_modified",
            "workspace_id",
            "owner_id",
            "project_key",
            "modified",
            "file_id",
        ),
        Index(
            "ix_task_board_files_series_modified",
            "workspace_id",
            "owner_id",
            "project_key",
            "group_id",
            "modified",
            "file_id",
        ),
    )


class SqlTaskBoardFileCount(OmnigentBase):
    """Indexed file counts per owner, project key, and host."""

    __tablename__ = "task_board_file_counts"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    host: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    files_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class SqlTaskBoardFileSeriesCount(OmnigentBase):
    """Indexed file and task counts per owner, project key, and series group."""

    __tablename__ = "task_board_file_series_counts"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    group_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    files_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    tasks_n: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class SqlTaskBoardSessionTask(OmnigentBase):
    """Reverse index mapping a session to the task board items it worked on."""

    __tablename__ = "task_board_session_tasks"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    session_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    uid: Mapped[str] = mapped_column(_task_board_key(255), primary_key=True)
    first_at: Mapped[float] = mapped_column(Double, nullable=False)
    last_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index(
            "ix_task_board_session_tasks_session_last",
            "workspace_id",
            "owner_id",
            "session_id",
            "last_at",
            "source_id",
            "uid",
        ),
        Index(
            "ix_task_board_session_tasks_item",
            "workspace_id",
            "owner_id",
            "source_id",
            "uid",
        ),
    )


class SqlTaskBoardHistory(OmnigentBase):
    __tablename__ = "task_board_history"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    uid: Mapped[str] = mapped_column(_task_board_key(255), primary_key=True)
    entry_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    time: Mapped[float] = mapped_column(Double, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    entry: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    __table_args__ = (Index("ix_task_board_history_time", "workspace_id", "owner_id", "time"),)


class SqlTaskBoardAttention(OmnigentBase):
    __tablename__ = "task_board_attention"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    ref: Mapped[str] = mapped_column(_task_board_key(320), primary_key=True)
    star: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False)
    star_actor: Mapped[str | None] = mapped_column(String(256))
    star_at: Mapped[float | None] = mapped_column(Double)
    watch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    watch_reason: Mapped[str | None] = mapped_column(String(16))
    expected_by: Mapped[float | None] = mapped_column(Double)
    snooze_until: Mapped[float | None] = mapped_column(Double)
    snooze_on_activity: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pinned_note: Mapped[str | None] = mapped_column(Text)
    pinned_actor: Mapped[str | None] = mapped_column(String(256))
    checklist: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    board_mark: Mapped[str | None] = mapped_column(String(16))
    board_mark_source_updated: Mapped[float | None] = mapped_column(Double)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index("ix_task_board_attention_star", "workspace_id", "owner_id", "star"),
        Index("ix_task_board_attention_watch", "workspace_id", "owner_id", "watch"),
        Index("ix_task_board_attention_mark", "workspace_id", "owner_id", "board_mark"),
    )


class SqlTaskBoardAttentionEvent(OmnigentBase):
    __tablename__ = "task_board_attention_events"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    ref: Mapped[str] = mapped_column(_task_board_key(320), primary_key=True)
    event_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    time: Mapped[float] = mapped_column(Double, nullable=False)
    actor: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    __table_args__ = (
        Index("ix_task_board_attention_events_time", "workspace_id", "owner_id", "time"),
        Index(
            "ix_task_board_attention_events_owner_ref_time",
            "workspace_id",
            "owner_id",
            "ref",
            "kind",
            "time",
            "event_id",
        ),
    )


class SqlTaskBoardFollow(OmnigentBase):
    """Per-user followed project or series scopes on the task board."""

    __tablename__ = "task_board_follows"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    scope_kind: Mapped[str] = mapped_column(_task_board_key(16), primary_key=True)
    scope_id: Mapped[str] = mapped_column(_task_board_key(160), primary_key=True)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)
    keep_until_new: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class SqlTaskBoardAsk(OmnigentBase):
    """User Ask grouping native/external tasks with origin transcript provenance."""

    __tablename__ = "task_board_asks"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    ask_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str | None] = mapped_column(_task_board_key(64))
    external_ask_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    project_key: Mapped[str] = mapped_column(
        _task_board_key(72), nullable=False, default="", server_default=""
    )
    source_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="native", server_default="native"
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    quote: Mapped[str | None] = mapped_column(Text)
    origin_session_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    origin_message_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    origin_url: Mapped[str | None] = mapped_column(String(500))
    origin_dedupe_key: Mapped[str | None] = mapped_column(_task_board_key(128))
    reopened_from_ask_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    shelved_at: Mapped[float | None] = mapped_column(Double)
    closed_at: Mapped[float | None] = mapped_column(Double)
    evidence_rev: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=1, server_default="1"
    )
    summary_text: Mapped[str | None] = mapped_column(String(600))
    summary_evidence_rev: Mapped[int | None] = mapped_column(BigInteger)
    summary_updated_at: Mapped[float | None] = mapped_column(Double)
    content_sha: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default=""
    )
    created_at: Mapped[float] = mapped_column(Double, nullable=False)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index(
            "uq_task_board_asks_source_ext",
            "workspace_id",
            "owner_id",
            "source_id",
            "external_ask_id",
            unique=True,
        ),
        Index(
            "uq_task_board_asks_origin_dedupe",
            "workspace_id",
            "owner_id",
            "origin_dedupe_key",
            unique=True,
        ),
        Index(
            "ix_task_board_asks_project_updated",
            "workspace_id",
            "owner_id",
            "project_key",
            "updated_at",
            "ask_id",
        ),
        Index(
            "ix_task_board_asks_origin_session",
            "workspace_id",
            "owner_id",
            "origin_session_id",
            "updated_at",
            "ask_id",
        ),
    )


class SqlTaskBoardAskLink(OmnigentBase):
    """Link between an Ask and a board task item with single-confirmed invariant."""

    __tablename__ = "task_board_ask_links"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    ask_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    uid: Mapped[str] = mapped_column(_task_board_key(255), primary_key=True)
    link_state: Mapped[str] = mapped_column(String(16), nullable=False)
    link_origin: Mapped[str] = mapped_column(String(16), nullable=False)
    user_locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    suggested_group_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    confirmed_item_key: Mapped[str | None] = mapped_column(_task_board_key(320))
    confidence: Mapped[float | None] = mapped_column(Double)
    reason: Mapped[str | None] = mapped_column(String(255))
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index(
            "uq_task_board_ask_links_confirmed_item",
            "workspace_id",
            "owner_id",
            "confirmed_item_key",
            unique=True,
        ),
        Index(
            "ix_task_board_ask_links_item",
            "workspace_id",
            "owner_id",
            "source_id",
            "uid",
            "ask_id",
        ),
        Index(
            "ix_task_board_ask_links_state",
            "workspace_id",
            "owner_id",
            "ask_id",
            "link_state",
            "source_id",
            "uid",
        ),
    )


class SqlTaskBoardAcceptanceOffer(OmnigentBase):
    """Acceptance offer awaiting user confirmation, rejection, or server auto-accept."""

    __tablename__ = "task_board_acceptance_offers"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    source_id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    offer_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    ask_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    uid: Mapped[str | None] = mapped_column(_task_board_key(255))
    project_key: Mapped[str] = mapped_column(
        _task_board_key(72), nullable=False, default="", server_default=""
    )
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    offered_at: Mapped[float] = mapped_column(Double, nullable=False)
    expires_at: Mapped[float | None] = mapped_column(Double)
    decided_at: Mapped[float | None] = mapped_column(Double)
    delivery_summary: Mapped[str | None] = mapped_column(String(500))
    delivery_ref: Mapped[str | None] = mapped_column(String(255))
    feedback_text: Mapped[str | None] = mapped_column(String(1000))
    followup_ask_id: Mapped[str | None] = mapped_column(_task_board_key(128))
    undo_until: Mapped[float | None] = mapped_column(Double)
    daily_notice_date: Mapped[str | None] = mapped_column(String(10))
    ask_closed_by_offer: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    ask_prior_shelved_at: Mapped[float | None] = mapped_column(Double)
    responded_rev: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    __table_args__ = (
        Index(
            "ix_task_board_offers_project_state",
            "workspace_id",
            "owner_id",
            "project_key",
            "state",
            "expires_at",
            "source_id",
            "offer_id",
        ),
        Index(
            "ix_task_board_offers_ask",
            "workspace_id",
            "owner_id",
            "ask_id",
            "state",
            "source_id",
            "offer_id",
        ),
        Index(
            "ix_task_board_offers_expiry",
            "state",
            "expires_at",
            "workspace_id",
            "owner_id",
            "source_id",
            "offer_id",
        ),
    )


class SqlTaskBoardOrganizerQueue(OmnigentBase):
    """Per-project dirty counter, lease fencing, and last published digest summary."""

    __tablename__ = "task_board_organizer_queue"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), primary_key=True)
    project_key: Mapped[str] = mapped_column(_task_board_key(72), primary_key=True)
    dirty_rev: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    processed_rev: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    remaining_backlog: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_run_at: Mapped[float | None] = mapped_column(Double)
    next_due_at: Mapped[float | None] = mapped_column(Double)
    lease_id: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[float | None] = mapped_column(Double)
    last_error: Mapped[str | None] = mapped_column(String(255))
    last_summary: Mapped[str | None] = mapped_column(String(500))
    last_summary_rev: Mapped[int | None] = mapped_column(BigInteger)
    item_cursor: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index(
            "ix_task_board_organizer_queue_due",
            "next_due_at",
            "workspace_id",
            "owner_id",
            "project_key",
        ),
    )


class SqlAttentionReminder(OmnigentBase):
    __tablename__ = "attention_reminders"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), nullable=False)
    target: Mapped[str] = mapped_column(_task_board_key(160), nullable=False)
    ref: Mapped[str | None] = mapped_column(_task_board_key(320))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    when: Mapped[dict[str, Any]] = mapped_column("when", JSON, nullable=False)
    condition_kind: Mapped[str | None] = mapped_column(String(32))
    condition_ref: Mapped[str | None] = mapped_column(_task_board_key(320))
    next_due_at: Mapped[float | None] = mapped_column(Double)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_actor: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index("ix_attention_reminders_due", "workspace_id", "active", "next_due_at"),
        Index("ix_attention_reminders_target", "workspace_id", "owner_id", "target", "active"),
        Index("ix_attention_reminders_condition", "workspace_id", "active", "condition_ref"),
    )


class SqlAttentionDelivery(OmnigentBase):
    __tablename__ = "attention_deliveries"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    id: Mapped[str] = mapped_column(_task_board_key(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(_task_board_key(128), nullable=False)
    target: Mapped[str] = mapped_column(_task_board_key(160), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    reminder_id: Mapped[str | None] = mapped_column(_task_board_key(64))
    ref: Mapped[str | None] = mapped_column(_task_board_key(320))
    dedupe_key: Mapped[str | None] = mapped_column(_task_board_key(255))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    due_at: Mapped[float] = mapped_column(Double, nullable=False)
    window_at: Mapped[float] = mapped_column(Double, nullable=False)
    urgency: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False)
    next_attempt_at: Mapped[float] = mapped_column(Double, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[float | None] = mapped_column(Double)
    delivered_at: Mapped[float | None] = mapped_column(Double)
    batch_id: Mapped[str | None] = mapped_column(_task_board_key(64))
    created_actor: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)
    __table_args__ = (
        Index(
            "uq_attention_deliveries_dedupe",
            "workspace_id",
            "owner_id",
            "dedupe_key",
            unique=True,
        ),
        Index("ix_attention_deliveries_claim", "workspace_id", "state", "window_at"),
        Index(
            "ix_attention_deliveries_ride_along",
            "workspace_id",
            "target",
            "mode",
            "state",
            "created_at",
        ),
        Index(
            "ix_attention_deliveries_caps",
            "workspace_id",
            "target",
            "mode",
            "state",
            "window_at",
        ),
    )


class SqlUsageFeed(OmnigentBase):
    """Durable owner feed, sequence allocator, cursor key, and read budget."""

    __tablename__ = "usage_feeds"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    owner_scope_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    feed_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    feed_epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    signing_key: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    next_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    read_timestamps: Mapped[str] = mapped_column(Text, nullable=False)
    progress: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # JSON map of usage:read grant id to the highest cursor position presented.
    grant_positions: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class SqlUsageUnit(OmnigentBase):
    """Current revision of a producer unit, independent of session lifetime."""

    __tablename__ = "usage_units"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    unit_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    observation: Mapped[str] = mapped_column(Text, nullable=False)
    original_event_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    latest_event_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    latest_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    request_count: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    # Association result of the unit's turn: the linked admission, or the
    # reason it stays unadmitted (see usage_export/cutover.py).
    admission_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    association: Mapped[str | None] = mapped_column(String(32), nullable=True)


class SqlUsageCallAllocation(OmnigentBase):
    """First producer unit assigned to a proven logical response."""

    __tablename__ = "usage_call_allocations"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    call_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    first_unit_digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)


class SqlUsageEvent(OmnigentBase):
    """Immutable committed feed event in owner-local sequence order."""

    __tablename__ = "usage_events"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    # Domain the event belongs to, so a cutover can read the domain's highest
    # committed sequence under the hold and feed locks.
    host_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    harness: Mapped[str | None] = mapped_column(String(16), nullable=True)
    __table_args__ = (
        Index(
            "ix_usage_events_domain_sequence",
            "workspace_id",
            "owner_digest",
            "host_id",
            "harness",
            "sequence",
        ),
    )


class SqlUsageCutoverHold(OmnigentBase):
    """Durable per-domain cutover hold: generation and lifecycle state.

    One row per ``(workspace_id, host_id, harness)``. ``generation`` is null
    before the domain's first hold; once set it never decreases and a released
    generation is never reused. ``created_at`` is the hold time H every gate
    and every detection rule compares against.
    """

    __tablename__ = "usage_cutover_holds"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    host_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    harness: Mapped[str] = mapped_column(String(16), primary_key=True)
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # none | held | drained | released | invalidated | abandoned
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    created_at: Mapped[float | None] = mapped_column(Double, nullable=True)
    released_at: Mapped[float | None] = mapped_column(Double, nullable=True)
    state_changed_at: Mapped[float | None] = mapped_column(Double, nullable=True)
    refused_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SqlUsageTurnAdmission(OmnigentBase):
    """Durable record of one server admission, written before the turn starts.

    ``admitted_at`` is server clock and is the ``call_started_not_before`` bound
    of every call the turn produces. ``terminal_evidence`` is the JSON map of
    physical thread key to the evidence kind that closed it.
    """

    __tablename__ = "usage_turn_admissions"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    admission_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    host_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    harness: Mapped[str | None] = mapped_column(String(16), nullable=True)
    admitted_at: Mapped[float] = mapped_column(Double, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    binding_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    binding_digest: Mapped[bytes | None] = mapped_column(_CKSUM32, nullable=True)
    account_hint: Mapped[str | None] = mapped_column(Text, nullable=True)
    route_check: Mapped[str | None] = mapped_column(String(16), nullable=True)
    main_turn_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    terminal_state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    terminal_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)


class SqlUsageCutoverReceipt(OmnigentBase):
    """Append-only cutover receipt, chained by digest inside one domain."""

    __tablename__ = "usage_cutover_receipts"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    host_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    harness: Mapped[str] = mapped_column(String(16), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)


class SqlUsageAccountBindingRevision(OmnigentBase):
    """Immutable pinned copy of an owner's account-binding document."""

    __tablename__ = "usage_account_binding_revisions"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    config_revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    document: Mapped[str] = mapped_column(Text, nullable=False)
    digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    created_at: Mapped[float] = mapped_column(Double, nullable=False)


class SqlUsageAccountBindingActivation(OmnigentBase):
    """The one pinned binding revision an owner's admissions resolve against."""

    __tablename__ = "usage_account_binding_activation"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    config_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    activated_at: Mapped[float] = mapped_column(Double, nullable=False)


class SqlUsageRouteAttestation(OmnigentBase):
    """Latest runner-attested billing route and opaque route reference per domain."""

    __tablename__ = "usage_route_attestations"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    host_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    harness: Mapped[str] = mapped_column(String(16), primary_key=True)
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, nullable=False)
    billing_route: Mapped[str] = mapped_column(String(16), nullable=False)
    route_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    updated_at: Mapped[float] = mapped_column(Double, nullable=False)


class SqlUsageProducer(OmnigentBase):
    """Immutable owner-authorized producer binding; no session foreign key."""

    __tablename__ = "usage_producers"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    producer_digest: Mapped[bytes] = mapped_column(_CKSUM32, primary_key=True)
    producer_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    binding: Mapped[str] = mapped_column(Text, nullable=False)


def _usage_evidence_key(length: int) -> String:
    return String(length).with_variant(
        MySQLVarchar(length, charset="utf8mb4", collation="utf8mb4_0900_bin"), "mysql"
    )


class SqlUsagePriceEvidence(OmnigentBase):
    __tablename__ = "usage_price_evidence"
    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True, default="")
    hour_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    low_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)
    high_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)
    state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    missing: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    priced_units: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    usage_units: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_savings_low_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)
    cache_savings_high_usd: Mapped[str | None] = mapped_column(String(40), nullable=True)
    rates: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    priced_as: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    price_source: Mapped[str | None] = mapped_column(String(256), nullable=True)
    price_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fetched_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    as_of: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    partitions: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SqlUsagePriceAliases(OmnigentBase):
    __tablename__ = "usage_price_aliases"
    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True, default="")
    mappings: Mapped[dict[str, str | None]] = mapped_column(JSON)
    observed_at: Mapped[int | None] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SqlUsageSpeedPoint(OmnigentBase):
    __tablename__ = "usage_speed_points"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True, default="")
    model: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    producer: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    metric: Mapped[str] = mapped_column(String(16), primary_key=True)
    start_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    end_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    unit: Mapped[str] = mapped_column(String(16))
    bounds: Mapped[list[float] | None] = mapped_column(JSON)
    bucket_counts: Mapped[list[int] | None] = mapped_column(JSON)
    count: Mapped[int] = mapped_column(BigInteger)
    coverage: Mapped[str | None] = mapped_column(String(16))
    description: Mapped[str | None] = mapped_column(String(256))
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SqlUsageSourceStatus(OmnigentBase):
    __tablename__ = "usage_source_status"

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True, default="")
    source: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    state: Mapped[str] = mapped_column(String(24))
    last_ok: Mapped[int | None] = mapped_column(BigInteger)
    last_error_at: Mapped[int | None] = mapped_column(BigInteger)
    observed_at: Mapped[int | None] = mapped_column(BigInteger)
    fresh_until: Mapped[int | None] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SqlUsageSourceEvent(OmnigentBase):
    __tablename__ = "usage_source_events"
    __table_args__ = (
        Index(
            "ix_usage_source_events_account_time",
            "workspace_id",
            "owner_id",
            "account_id",
            "time_utc",
        ),
    )

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=0)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    source: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    event_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True, default="")
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), default="")
    type: Mapped[str] = mapped_column(String(128))
    time_utc: Mapped[int] = mapped_column(BigInteger)
    severity: Mapped[str] = mapped_column(String(8))
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    received_at: Mapped[int] = mapped_column(BigInteger)


class SqlUsageRequestRow(OmnigentBase):
    """Pushed per-request telemetry detail; never contributes to hourly rollups."""

    __tablename__ = "usage_request_rows"
    __table_args__ = (
        Index(
            "ix_usage_request_rows_owner_account_at",
            "workspace_id",
            "owner_id",
            "account_id",
            "at",
            "source",
            "request_id",
        ),
        Index(
            "ix_usage_request_rows_at",
            "at",
            "workspace_id",
            "owner_id",
            "account_id",
            "source",
            "request_id",
        ),
    )

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(32), primary_key=True)
    source: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True)
    at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    host: Mapped[str | None] = mapped_column(String(256), nullable=True)
    agent: Mapped[str | None] = mapped_column(String(256), nullable=True)
    request_group: Mapped[str | None] = mapped_column(String(256), nullable=True)
    model: Mapped[str | None] = mapped_column(String(256), nullable=True)
    model_requested: Mapped[str | None] = mapped_column(String(256), nullable=True)
    tokens_input: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tokens_cache_read: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tokens_cache_write: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tokens_output: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tokens_reasoning: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_usd: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cost_basis: Mapped[str | None] = mapped_column(String(256), nullable=True)
    ttft_ms: Mapped[float | None] = mapped_column(Double, nullable=True)
    duration_ms: Mapped[float | None] = mapped_column(Double, nullable=True)
    tps: Mapped[float | None] = mapped_column(Double, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_class: Mapped[str | None] = mapped_column(String(256), nullable=True)
    fallback: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class SqlUsageRequestHour(OmnigentBase):
    """Per-account per-hour section status pushed alongside request rows."""

    __tablename__ = "usage_request_hours"
    __table_args__ = (
        Index("ix_usage_request_hours_hour", "hour_utc", "workspace_id", "owner_id", "account_id"),
    )

    workspace_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(32), primary_key=True)
    hour_utc: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sections_json: Mapped[str] = mapped_column(EnvelopedText(16_383), nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)


class SqlUsagePriceOverride(OmnigentBase):
    __tablename__ = "usage_price_overrides"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id
    )
    owner_id: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(_usage_evidence_key(64), primary_key=True)
    model: Mapped[str] = mapped_column(_usage_evidence_key(128), primary_key=True)
    read_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    write_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    cache_read_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    cache_write_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    payload: Mapped[str] = mapped_column(Text, nullable=False)


class SqlUsagePricingDefaults(OmnigentBase):
    """Revision authority and defaults, outside the preferences envelope."""

    __tablename__ = "usage_pricing_defaults"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    default_discount: Mapped[Decimal] = mapped_column(
        Numeric(38, 18, asdecimal=True), nullable=False
    )
    cny_fx: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    usd_fx: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    hkd_fx: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    # Canonical input strings preserve original precision, including on SQLite.
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    account_classes: Mapped[str | None] = mapped_column(Text)


class SqlUsagePricingCard(OmnigentBase):
    """One actual purchased period; omission from an edit never deletes history."""

    __tablename__ = "usage_pricing_cards"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    card_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    retail_amount: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False)
    allowance_usd: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    discount_override: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    read_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    write_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    cache_read_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    cache_write_rate: Mapped[Decimal | None] = mapped_column(Numeric(38, 18, asdecimal=True))
    payload: Mapped[str] = mapped_column(Text, nullable=False)


class SqlUsageQuotaClosing(OmnigentBase):
    """Closest received pre-reset observation, never synthesized from pricing."""

    __tablename__ = "usage_quota_closings"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    resets_at: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    observed_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)


class SqlSessionJournalEntry(OmnigentBase):
    """
    SQLAlchemy model for the ``session_journal_entries`` table.

    One append-only entry in a session's journal: a plan, a step status, a note,
    or a record of work sent to another session. Entries are never updated and
    are deleted only with their session.

    :param conversation_id: The session that owns the journal (relates to
        ``conversations.id``; no DB foreign key, Rule R032).
    :param position: The entry's place in the session's journal, 0, 1, 2, …,
        allocated from ``session_journal_heads.next_position`` under its lock.
    :param created_at: Unix epoch seconds when the entry was appended. Set once;
        a deployment can partition the table on it.
    :param id: UUID of the entry, stored as 16 raw bytes.
    :param kind: The entry kind as a ``JOURNAL_ENTRY_KIND`` code
        (``omnigent.db.enum_codecs``).
    :param scheduled_task_run_id: The automation run the session was serving
        (relates to ``scheduled_task_runs.id``; no DB foreign key); ``None``
        outside automation runs.
    :param workflow_id: The saved workflow the entry was written under, a UUID
        in the session ID's format: set on the plan that starts a run of it, and
        on the statuses and notes written while that plan is current. ``None``
        outside saved workflows.
    :param step: The plan step the entry is about, e.g. ``"propose"``; ``None``
        for entries about no step, such as plans.
    :param idempotency_key: Names the write that appended the entry, e.g.
        ``"tool:toolu_01…"``, so a retried append returns the existing entry.
    :param content: The kind's fields as the journal store encodes them:
        compressed JSON, or a deployment's encrypted envelope, at most
        :data:`MAX_STORED_VALUE_BYTES` bytes stored.
    """

    __tablename__ = "session_journal_entries"

    # A new table takes no database defaults; writes always name the workspace.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    conversation_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    # In the PK so a deployment can partition by time with pure DDL; no unique
    # key may leave it out. Immutable: entries are insert/delete-only.
    created_at: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    # No CHECK, so adding a kind needs no migration.
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    scheduled_task_run_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    workflow_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    step: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # Encoded by the journal store rather than the column type, so a deployment
    # that encrypts content can do a whole page in one call.
    content: Mapped[bytes] = mapped_column(BoundedBinary(MAX_STORED_VALUE_BYTES), nullable=False)

    # Every index is non-unique and ends with the primary key: the heads lock,
    # not the database, keeps positions and idempotency keys unique.
    __table_args__ = (
        # Resolves an entry ID to its position for after/before cursors.
        Index(
            "ix_session_journal_entries_id",
            "workspace_id",
            "conversation_id",
            "id",
            "position",
            "created_at",
        ),
        # Finds an earlier attempt of a retried append.
        Index(
            "ix_session_journal_entries_idempotency_key",
            "workspace_id",
            "conversation_id",
            "idempotency_key",
            "position",
            "created_at",
        ),
        # Pages one kind in order, e.g. the current plan and plan history.
        Index(
            "ix_session_journal_entries_kind",
            "workspace_id",
            "conversation_id",
            "kind",
            "position",
            "created_at",
        ),
        # Pages one kind for one step, e.g. a step's newest status.
        Index(
            "ix_session_journal_entries_kind_step",
            "workspace_id",
            "conversation_id",
            "kind",
            "step",
            "position",
            "created_at",
        ),
        # One kind recorded during one automation run, e.g. its statuses for the
        # run history. A run serves a single session.
        Index(
            "ix_session_journal_entries_scheduled_task_run_id",
            "workspace_id",
            "scheduled_task_run_id",
            "conversation_id",
            "kind",
            "position",
            "created_at",
        ),
        # Pages one step's entries of every kind in order, for the step drawer.
        Index(
            "ix_session_journal_entries_step",
            "workspace_id",
            "conversation_id",
            "step",
            "position",
            "created_at",
        ),
        # Pages a saved workflow's runs in every session, newest first: each run
        # is the plan entry that named the workflow.
        Index(
            "ix_session_journal_entries_workflow",
            "workspace_id",
            "workflow_id",
            "kind",
            "created_at",
            "conversation_id",
            "position",
        ),
    )


class SqlSessionJournalHead(OmnigentBase):
    """
    SQLAlchemy model for the ``session_journal_heads`` table.

    A session's journal counter. Appends lock this row, so a session's appends
    run one at a time without waiting on its metadata row. Created by the
    session's first append and deleted with the session.

    :param conversation_id: The session (relates to ``conversations.id``; no DB
        foreign key, Rule R032).
    :param next_position: The position the session's next entry gets.
    """

    __tablename__ = "session_journal_heads"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    conversation_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    next_position: Mapped[int] = mapped_column(Integer, nullable=False)


class SqlWorkflow(OmnigentBase):
    """
    SQLAlchemy model for the ``workflows`` table.

    A saved workflow: a named plan its owner can run. A run copies the plan into
    the session's journal, whose entries then carry the workflow's ID in
    ``session_journal_entries.workflow_id``. Workflows have no versions: an edit
    rewrites the row, and each run's journal keeps the plan it ran.

    :param id: The workflow's ID from the store's allocator, in the session ID's format
        (bare hex); by default a UUID4.
    :param user_id: The owning user, or the reserved ``local`` user in single-user mode.
    :param name: One line, e.g. ``"nightly-build"``; a run's plan takes this name.
    :param description: What the workflow is for; a run gives it to the agent as
        the goal.
    :param plan: The plan in the journal's plan format, as compressed JSON, at
        most :data:`MAX_STORED_VALUE_BYTES` bytes stored.
    :param created_at: Unix epoch seconds when the workflow was saved.
    :param updated_at: Unix epoch seconds of the last write; ``created_at`` until
        the first edit.
    """

    __tablename__ = "workflows"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, nullable=False, default=current_workspace_id
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # String(128) matches every other user-identity column.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # A run's plan takes this name, and plan names are at most 80 characters.
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    # Opaque user content uses the same storage envelope as journal text and plans.
    description: Mapped[bytes] = mapped_column(
        BoundedBinary(WORKFLOW_DESCRIPTION_MAX_STORED_BYTES), nullable=False
    )
    # Deferred so callers load the compressed plan explicitly.
    plan: Mapped[bytes] = mapped_column(
        BoundedBinary(MAX_STORED_VALUE_BYTES),
        nullable=False,
        deferred=True,
    )
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    planning_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)

    __table_args__ = (
        Index("uq_workflows_user_id_name", "workspace_id", "user_id", "name", unique=True),
    )


class SqlWorkflowShare(OmnigentBase):
    """
    SQLAlchemy model for the ``workflow_shares`` table.

    One row per user or group a saved workflow is shared with. They may view, run
    and copy it, but not change it; a run is their own session, which stays theirs.
    These rows are not session grants; those stay in ``session_permissions``. Public
    shares (``__public__``) are never stored; the application enforces that.

    :param workflow_id: The workflow this share belongs to (relates to
        ``workflows.id``). Rows are deleted with their workflow by the application;
        there is no DB foreign key (schema Rule R032).
    :param user_id: The grantee, a user or group ID, e.g. ``"alice@example.com"``.
        String(128) matches ``session_permissions.user_id``.
    :param level: The permission level granted. No CHECK constraint: the permission
        store owns the set of valid levels.
    """

    __tablename__ = "workflow_shares"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    # No database default; the ORM always supplies it.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    workflow_id: Mapped[str] = mapped_column(Uuid16, primary_key=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    # Permission level code, stored as a small integer like scheduled_task_shares.level.
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        # SQLite and D1 ignore VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "length(CAST(user_id AS BLOB)) <= 512",
            name="ck_workflow_shares_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite and D1 store any value in an integer column.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_workflow_shares_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(level) = 'integer'",
            name="ck_workflow_shares_level_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Looks up the workflows shared with one user; the primary key already
        # covers the remaining columns.
        Index(
            "ix_workflow_shares_user_id",
            "workspace_id",
            "user_id",
            "workflow_id",
        ),
    )


# Largest stored (compressed) value for a new column, per the database guide.
INBOX_MAX_STORED_BYTES = 16_383


class SqlInboxSystemOwner(OmnigentBase):
    """Transaction lock for a user's system Inbox, including external-auth users."""

    __tablename__ = "inbox_system_owners"
    workspace_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=current_workspace_id, server_default="0"
    )
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)


class SqlInboxItem(OmnigentBase):
    """Agent-posted Inbox suggestions, scoped to a workspace and owner.

    Agent and session relationships are maintained by application code (no DB
    foreign key, Rule R032). What the agent wrote and how the owner answered are
    two storage envelopes; the other columns route, order, and deduplicate.
    """

    __tablename__ = "inbox_items"

    # Tenant partition key: workspace id owning this row (0 = default). Part of the PK.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    id: Mapped[str] = mapped_column(Uuid16(), primary_key=True)
    # The reserved "local" user in single-user mode, so the unique index applies there too.
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # System notices have no posting session or agent.
    source_session_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    origin: Mapped[str] = mapped_column(
        String(8), nullable=False, default="agent", server_default="agent"
    )
    # Versioned duplicate key: a hash of the kind, primary link, and topic.
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # INBOX_ITEM_STATUS code: unread, read, done, or dismissed.
    status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # What the agent posted, which a deployment may encrypt, as one storage
    # envelope: {"kind", "title", "body_md", "links", "actions", "topic",
    # "primary_link", "media"}. Always read and written together.
    content: Mapped[dict[str, Any]] = mapped_column(
        EnvelopedJSON(max_stored_bytes=INBOX_MAX_STORED_BYTES), nullable=False
    )
    # How the owner answered, in its own envelope since it is written alone:
    # {"reason", "action", "text"}. NULL until the owner answers.
    resolution: Mapped[dict[str, Any] | None] = mapped_column(
        EnvelopedJSON(max_stored_bytes=INBOX_MAX_STORED_BYTES), nullable=True
    )
    # Unix epoch seconds.
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN (1, 2, 3, 4)", name="ck_inbox_items_status"),
        # SQLite enforces neither declared lengths nor types; these bound what it stores.
        CheckConstraint(
            "user_id IS NULL OR length(CAST(user_id AS BLOB)) <= 512",
            name="ck_inbox_items_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "dedupe_key IS NULL OR length(CAST(dedupe_key AS BLOB)) <= 512",
            name="ck_inbox_items_dedupe_key_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "content IS NULL OR length(CAST(content AS BLOB)) <= 16383",
            name="ck_inbox_items_content_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "resolution IS NULL OR length(CAST(resolution AS BLOB)) <= 16383",
            name="ck_inbox_items_resolution_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "workspace_id IS NULL OR typeof(workspace_id) = 'integer'",
            name="ck_inbox_items_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "created_at IS NULL OR typeof(created_at) = 'integer'",
            name="ck_inbox_items_created_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "resolved_at IS NULL OR typeof(resolved_at) = 'integer'",
            name="ck_inbox_items_resolved_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "expires_at IS NULL OR typeof(expires_at) = 'integer'",
            name="ck_inbox_items_expires_at_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "length(CAST(id AS BLOB)) = 16",
            name="ck_inbox_items_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "source_session_id IS NULL OR length(CAST(source_session_id AS BLOB)) = 16",
            name="ck_inbox_items_source_session_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "agent_id IS NULL OR length(CAST(agent_id AS BLOB)) = 16",
            name="ck_inbox_items_agent_id_uuid",
        ).ddl_if(callable_=_on_sqlite_family),
        # Newest-first list of all of an owner's items.
        Index("ix_inbox_items_user_created", "workspace_id", "user_id", "created_at", "id"),
        # Newest-first list and bounded count of an owner's items in one status.
        Index(
            "ix_inbox_items_user_status_created",
            "workspace_id",
            "user_id",
            "status",
            "created_at",
            "id",
        ),
        # Bounded count of the items one session posted, for the per-session cap.
        Index("ix_inbox_items_session", "workspace_id", "user_id", "source_session_id", "id"),
        Index(
            "uq_inbox_items_user_dedupe_key",
            "workspace_id",
            "user_id",
            "dedupe_key",
            unique=True,
        ),
    )


class SqlScheduledTaskShare(OmnigentBase):
    """
    SQLAlchemy model for the ``scheduled_task_shares`` table.

    One row per user or group an automation is shared with. Each run grants its
    session to these recipients, and they may also view the automation itself
    (read-only). These rows are not session grants; those stay in
    ``session_permissions``. Public shares (``__public__``) are never stored; the
    application enforces that.

    :param scheduled_task_id: The automation this share belongs to (relates to
        ``scheduled_tasks.id``). Rows are deleted with their task by the
        application; there is no DB foreign key (schema Rule R032).
    :param user_id: The grantee, a user or group ID, e.g. ``"alice@example.com"``.
        String(128) matches ``session_permissions.user_id``.
    :param level: The permission level granted on each run's session. No CHECK
        constraint: the permission store owns the set of valid levels.
    """

    __tablename__ = "scheduled_task_shares"

    # Tenant partition key: Databricks workspace id owning this row (0 = default). Part of the PK.
    # No database default; the ORM always supplies it.
    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        default=current_workspace_id,
    )
    scheduled_task_id: Mapped[str] = mapped_column(Uuid16, primary_key=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True, nullable=False)
    # Permission level code, stored as a small integer like scheduled_task_runs.status.
    level: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    __table_args__ = (
        # SQLite and D1 ignore VARCHAR lengths: 128 characters at up to four bytes each.
        CheckConstraint(
            "length(CAST(user_id AS BLOB)) <= 512",
            name="ck_scheduled_task_shares_user_id_bytes",
        ).ddl_if(callable_=_on_sqlite_family),
        # SQLite and D1 store any value in an integer column.
        CheckConstraint(
            "typeof(workspace_id) = 'integer'",
            name="ck_scheduled_task_shares_workspace_id_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        CheckConstraint(
            "typeof(level) = 'integer'",
            name="ck_scheduled_task_shares_level_integer",
        ).ddl_if(callable_=_on_sqlite_family),
        # Looks up the automations shared with one user; the primary key already
        # covers the remaining columns.
        Index(
            "ix_scheduled_task_shares_user_id",
            "workspace_id",
            "user_id",
            "scheduled_task_id",
        ),
    )


class SqlSessionSearchIndex(OmnigentBase):
    """
    SQLAlchemy model for the ``session_search_index`` table.

    One compact, incrementally maintained search row per session that survives
    cold-archive pack-and-delete. Pre-tokenized ASCII words and CJK bigrams
    back native full-text search on PostgreSQL, CockroachDB, SQLite FTS5, and
    MySQL ngram with identical indexed surfaces.
    """

    __tablename__ = "session_search_index"

    workspace_id: Mapped[int] = mapped_column(
        BigInteger,
        primary_key=True,
        nullable=False,
        server_default="0",
        default=current_workspace_id,
    )
    session_id: Mapped[str] = mapped_column(Uuid16(), primary_key=True, nullable=False)
    root_id: Mapped[str] = mapped_column(Uuid16(), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    kind: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")
    owner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    title: Mapped[str] = mapped_column(String(768), nullable=False, default="", server_default="")
    project_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    project_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    host_id: Mapped[str | None] = mapped_column(Uuid16(), nullable=True)
    agent_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    workspace_path: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    labels_text: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", server_default=""
    )
    meta_text: Mapped[str] = mapped_column(
        String(1024), nullable=False, default="", server_default=""
    )

    created_at: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    archived_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 1 = hot (live in conversations/conversation_items), 2 = cold (packed on disk).
    storage_tier: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=1, server_default="1"
    )
    archive_month: Mapped[str | None] = mapped_column(String(7), nullable=True)
    packed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    latest_visible_position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=-1, server_default="-1"
    )
    indexed_position: Mapped[int] = mapped_column(
        Integer, nullable=False, default=-1, server_default="-1"
    )
    digest_version: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    digest_dirty: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    # MySQL rejects DEFAULT '' on TEXT columns, so omit server_default.
    digest_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    title_tokens: Mapped[str] = mapped_column(Text, nullable=False, default="")
    meta_tokens: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body_tokens: Mapped[str] = mapped_column(Text, nullable=False, default="")

    __table_args__ = (
        CheckConstraint("kind IN (1, 2)", name="ck_session_search_index_kind"),
        CheckConstraint("storage_tier IN (1, 2)", name="ck_session_search_index_storage_tier"),
        Index(
            "ix_session_search_owner_updated",
            "workspace_id",
            "owner_id",
            "storage_tier",
            "updated_at",
            "session_id",
        ),
        Index(
            "ix_session_search_dirty",
            "digest_dirty",
            "storage_tier",
            "updated_at",
            "workspace_id",
            postgresql_where=text("digest_dirty = true"),
            sqlite_where=text("digest_dirty = 1"),
        ),
        Index(
            "ix_session_search_tier_month",
            "workspace_id",
            "storage_tier",
            "archive_month",
            "session_id",
        ),
    )


@event.listens_for(SqlSessionSearchIndex.__table__, "after_create")
def _create_session_search_index_fts(target: Table, connection: Connection, **_: Any) -> None:
    del target
    from omnigent.db.session_search_ddl import ensure_session_search_fts

    ensure_session_search_fts(connection)
