"""Durable offline-host pending session opens stored in ``SqlPreference``.

Reuses the existing ``preferences`` table in ``storage_location`` so zero schema
migrations are needed across SQLite, PostgreSQL, MySQL, and CockroachDB.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, replace
from itertools import batched
from typing import Any, Literal

import zstandard
from sqlalchemy import LargeBinary, Select, delete, select, tuple_, type_coerce
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)

PREFIX = "pending_open."
_OWNER_LOCK_KEY = "pending_open_lock"
_MAX_DECODED_BYTES = 256 * 1024
_ACTIVE_STATES = frozenset({"waiting", "opening"})
_TERMINAL_STATES = frozenset({"cancelled", "expired", "failed", "opened"})
PendingOpenState = Literal["waiting", "opening", "cancelled", "expired", "failed", "opened"]
InsertResult = Literal["inserted", "duplicate", "owner_cap_exceeded"]


def pending_open_key(sid: str) -> str:
    return f"{PREFIX}{sid}"


@dataclass(frozen=True)
class PendingOpenRecord:
    """Persisted record for one explicit ``wait_for_host=true`` open request."""

    sid: str
    workspace_id: int
    owner: str
    create_user_id: str | None
    sender_id: str
    host_id: str
    host_name: str
    project_id: str
    root_workspace: str
    agent_id: str | None
    body_json: str
    choice_protocol: bool
    state: PendingOpenState
    created_at: float
    expires_at: float
    attempts: int = 0
    next_retry_at: float | None = None
    last_reason: str | None = None
    cancel_requested: bool = False
    updated_at: float = 0.0
    claim_id: str | None = None
    claim_until: float = 0.0
    sender_archive_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingOpenRecord:
        return cls(
            sid=str(data["sid"]),
            workspace_id=int(data["workspace_id"]),
            owner=str(data["owner"]),
            create_user_id=(
                str(data["create_user_id"]) if data.get("create_user_id") is not None else None
            ),
            sender_id=str(data["sender_id"]),
            host_id=str(data["host_id"]),
            host_name=str(data["host_name"]),
            project_id=str(data["project_id"]),
            root_workspace=str(data["root_workspace"]),
            agent_id=str(data["agent_id"]) if data.get("agent_id") is not None else None,
            body_json=str(data["body_json"]),
            choice_protocol=bool(data.get("choice_protocol", False)),
            state=data["state"],
            created_at=float(data["created_at"]),
            expires_at=float(data["expires_at"]),
            attempts=int(data.get("attempts", 0)),
            next_retry_at=(
                float(data["next_retry_at"]) if data.get("next_retry_at") is not None else None
            ),
            last_reason=(
                str(data["last_reason"]) if data.get("last_reason") is not None else None
            ),
            cancel_requested=bool(data.get("cancel_requested", False)),
            updated_at=float(
                data["created_at"] if data.get("updated_at") is None else data["updated_at"]
            ),
            claim_id=data.get("claim_id"),
            claim_until=float(data.get("claim_until", 0.0)),
            sender_archive_revision=int(data.get("sender_archive_revision", 0)),
        )


def _decode_row(raw: Any) -> PendingOpenRecord | None:
    try:
        text = decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
        parsed = json.loads(text or "")
    except (ValueError, TypeError, RecursionError, zstandard.ZstdError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("state"), str):
        return None
    try:
        return PendingOpenRecord.from_dict(parsed)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


def _encode_record(record: PendingOpenRecord) -> str:
    return json.dumps(record.to_dict(), separators=(",", ":"), allow_nan=False)


def _upsert_preference(
    session: Session, workspace_id: int, owner: str, key: str, value: str
) -> None:
    values = {
        "workspace_id": workspace_id,
        "user_id": owner,
        "key": key,
        "value": value,
    }
    dialect = session.get_bind().dialect.name
    stmt: Insert
    if dialect == "mysql":
        stmt = mysql_insert(SqlPreference).values(**values).on_duplicate_key_update(value=value)
    elif dialect == "sqlite":
        stmt = (
            sqlite_insert(SqlPreference)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "user_id", "key"], set_={"value": value}
            )
        )
    else:
        stmt = (
            pg_insert(SqlPreference)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "user_id", "key"], set_={"value": value}
            )
        )
    session.execute(stmt)


def _write_record(session: Session, record: PendingOpenRecord) -> PendingOpenRecord:
    if record.state in _TERMINAL_STATES:
        record = replace(record, body_json="", next_retry_at=None)
    if record.state != "opening":
        record = replace(record, claim_id=None, claim_until=0.0)
    _upsert_preference(
        session,
        record.workspace_id,
        record.owner,
        pending_open_key(record.sid),
        _encode_record(record),
    )
    return record


class PendingOpenStore:
    """Dialect-safe store for ``pending_open.<sid>`` preference rows."""

    def __init__(self, storage_location: str) -> None:
        self._storage_location = storage_location
        self._read_sessions: NamedManagedSessionMaker | None = None
        self._write_sessions: NamedManagedSessionMaker | None = None

    def _read_session(self) -> NamedManagedSessionMaker:
        if self._read_sessions is None:
            self._read_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.pending_open_store",
            )
        return self._read_sessions

    def _write_session(self) -> NamedManagedSessionMaker:
        if self._write_sessions is None:
            self._write_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.pending_open_store",
                immediate=True,
            )
        return self._write_sessions

    @staticmethod
    def _supports_for_update(session: Session) -> bool:
        return session.get_bind().dialect.name != "sqlite"

    def _lock_row(
        self, session: Session, workspace_id: int, owner: str, sid: str
    ) -> PendingOpenRecord | None:
        stmt = select(type_coerce(SqlPreference.value, LargeBinary)).where(
            SqlPreference.workspace_id == workspace_id,
            SqlPreference.user_id == owner,
            SqlPreference.key == pending_open_key(sid),
        )
        if self._supports_for_update(session):
            stmt = stmt.with_for_update()
        raw = session.scalar(stmt)
        return _decode_row(raw) if raw is not None else None

    def insert(self, record: PendingOpenRecord, *, owner_cap: int = 64) -> InsertResult:
        """Atomically insert one pending open, enforcing *owner_cap* active rows."""
        key = pending_open_key(record.sid)

        def write(session: Session) -> InsertResult:
            if self._supports_for_update(session):
                # Every insert for this owner locks the same row, even for an empty queue.
                _upsert_preference(
                    session, record.workspace_id, record.owner, _OWNER_LOCK_KEY, "null"
                )
            existing = self._lock_row(session, record.workspace_id, record.owner, record.sid)
            if existing is not None:
                return "duplicate"
            active_stmt = select(type_coerce(SqlPreference.value, LargeBinary)).where(
                SqlPreference.workspace_id == record.workspace_id,
                SqlPreference.user_id == record.owner,
                SqlPreference.key.startswith(PREFIX, autoescape=True),
            )
            if self._supports_for_update(session):
                active_stmt = active_stmt.with_for_update()
            active_count = 0
            for (raw,) in session.execute(active_stmt).all():
                decoded = _decode_row(raw)
                if decoded is not None and decoded.state in _ACTIVE_STATES:
                    active_count += 1
            if active_count >= max(1, owner_cap):
                return "owner_cap_exceeded"
            encoded = _encode_record(record)
            values = {
                "workspace_id": record.workspace_id,
                "user_id": record.owner,
                "key": key,
                "value": encoded,
            }
            dialect = session.get_bind().dialect.name
            stmt: Insert
            if dialect == "mysql":
                stmt = mysql_insert(SqlPreference).values(**values).prefix_with("IGNORE")
            elif dialect == "sqlite":
                stmt = (
                    sqlite_insert(SqlPreference)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["workspace_id", "user_id", "key"])
                )
            else:
                stmt = (
                    pg_insert(SqlPreference)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["workspace_id", "user_id", "key"])
                    .returning(SqlPreference.key)
                )
                # PostgreSQL-family drivers can lose the INSERT rowcount when the cursor closes.
                inserted_key = session.execute(stmt).scalar_one_or_none()
                return "inserted" if inserted_key is not None else "duplicate"
            result = session.execute(stmt)
            return "inserted" if getattr(result, "rowcount", None) == 1 else "duplicate"

        return run_write_transaction(self._write_session(), "insert_pending_open", write)

    def get(self, workspace_id: int, owner: str, sid: str) -> PendingOpenRecord | None:
        with self._read_session()("get_pending_open") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == workspace_id,
                    SqlPreference.user_id == owner,
                    SqlPreference.key == pending_open_key(sid),
                )
            )
        return _decode_row(raw) if raw is not None else None

    def get_by_sender(
        self, workspace_id: int, sender_id: str, sid: str
    ) -> PendingOpenRecord | None:
        """Fetch one pending open for *sender_id* by scanning ``pending_open.<sid>``."""
        key = pending_open_key(sid)
        with self._read_session()("get_pending_open_by_sender") as session:
            rows = session.execute(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == workspace_id,
                    SqlPreference.key == key,
                )
            ).all()
        for (raw,) in rows:
            record = _decode_row(raw)
            if record is not None and record.sender_id == sender_id:
                return record
        return None

    def cancel_for_sender_sid(
        self, workspace_id: int, owner: str, sender_id: str, sid: str
    ) -> tuple[bool, PendingOpenState] | None:
        """Decide cancellation under the same lock as claim and requeue."""

        def write(session: Session) -> tuple[bool, PendingOpenState] | None:
            current = self._lock_row(session, workspace_id, owner, sid)
            if current is None or current.sender_id != sender_id:
                return None
            if current.state == "waiting":
                _write_record(
                    session,
                    replace(
                        current,
                        state="cancelled",
                        cancel_requested=True,
                        last_reason="cancelled",
                        updated_at=time.time(),
                    ),
                )
                return True, "cancelled"
            if current.state == "opening" and not current.cancel_requested:
                _write_record(
                    session, replace(current, cancel_requested=True, updated_at=time.time())
                )
            return False, current.state

        return run_write_transaction(self._write_session(), "cancel_pending_open", write)

    def transition(
        self,
        workspace_id: int,
        owner: str,
        sid: str,
        *,
        expected: str,
        updates: dict[str, Any],
        require_uncancelled: bool = False,
        expected_claim_id: str | None = None,
        claim_at: float | None = None,
    ) -> PendingOpenRecord | None:
        """Dialect-safe CAS updating *sid* only when its current state matches *expected*."""

        def write(session: Session) -> PendingOpenRecord | None:
            current = self._lock_row(session, workspace_id, owner, sid)
            if (
                current is None
                or current.state != expected
                or (require_uncancelled and current.cancel_requested)
                or (expected_claim_id is not None and current.claim_id != expected_claim_id)
            ):
                return None
            if claim_at is not None and (
                current.expires_at <= claim_at
                or (current.next_retry_at is not None and current.next_retry_at > claim_at)
                or (current.state == "opening" and current.claim_until > claim_at)
            ):
                return None
            payload = current.to_dict()
            payload.update(updates)
            payload["updated_at"] = float(updates.get("updated_at", time.time()))
            return _write_record(session, PendingOpenRecord.from_dict(payload))

        return run_write_transaction(self._write_session(), "transition_pending_open", write)

    def list_active_for_host(self, workspace_id: int, host_id: str) -> list[PendingOpenRecord]:
        with self._read_session()("list_waiting_pending_opens") as session:
            rows = session.execute(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == workspace_id,
                    SqlPreference.key.startswith(PREFIX, autoescape=True),
                )
            ).all()
        out: list[PendingOpenRecord] = []
        for (raw,) in rows:
            record = _decode_row(raw)
            if record is not None and record.state in _ACTIVE_STATES and record.host_id == host_id:
                out.append(record)
        return sorted(out, key=lambda item: (item.created_at, item.sid))

    def list_all_active(self) -> list[PendingOpenRecord]:
        """Return every ``waiting`` or ``opening`` row across all workspaces."""
        with self._read_session()("list_all_active_pending_opens") as session:
            rows = session.execute(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.key.startswith(PREFIX, autoescape=True),
                )
            ).all()
        out: list[PendingOpenRecord] = []
        for (raw,) in rows:
            record = _decode_row(raw)
            if record is not None and record.state in _ACTIVE_STATES:
                out.append(record)
        return sorted(out, key=lambda item: (item.workspace_id, item.created_at, item.sid))

    def cancel_for_sender(self, workspace_id: int, sender_id: str, archive_revision: int) -> int:
        """Cancel or flag opens from before this archive revision of the sender."""
        # The sender is inside the stored value. Discover matches without write locks,
        # then reread only those rows under their primary keys before changing them.
        with self._read_session()("find_pending_opens_for_sender_cancel") as session:
            rows = session.execute(
                select(
                    SqlPreference.user_id,
                    SqlPreference.key,
                    type_coerce(SqlPreference.value, LargeBinary),
                ).where(
                    SqlPreference.workspace_id == workspace_id,
                    SqlPreference.key.startswith(PREFIX, autoescape=True),
                )
            ).all()
        candidates = [
            (owner, key)
            for owner, key, raw in rows
            if (record := _decode_row(raw)) is not None
            and record.sender_id == sender_id
            and record.sender_archive_revision < archive_revision
            and record.state in _ACTIVE_STATES
        ]
        if not candidates:
            return 0

        now = time.time()

        def write(session: Session) -> int:
            stmt = (
                select(type_coerce(SqlPreference.value, LargeBinary))
                .where(
                    SqlPreference.workspace_id == workspace_id,
                    tuple_(SqlPreference.user_id, SqlPreference.key).in_(candidates),
                )
                .order_by(SqlPreference.user_id, SqlPreference.key)
            )
            if self._supports_for_update(session):
                stmt = stmt.with_for_update()
            changed = 0
            for raw in session.scalars(stmt):
                record = _decode_row(raw)
                if (
                    record is None
                    or record.sender_id != sender_id
                    or record.sender_archive_revision >= archive_revision
                ):
                    continue
                if record.state == "waiting":
                    _write_record(
                        session,
                        replace(
                            record,
                            state="cancelled",
                            last_reason="sender_archived",
                            cancel_requested=True,
                            updated_at=now,
                        ),
                    )
                    changed += 1
                elif record.state == "opening" and not record.cancel_requested:
                    _write_record(session, replace(record, cancel_requested=True, updated_at=now))
                    changed += 1
            return changed

        return run_write_transaction(self._write_session(), "cancel_pending_opens", write)

    def prune_terminal(self, older_than: float) -> int:
        """Delete terminal pending-open records whose ``updated_at`` precedes *older_than*."""

        identity = (SqlPreference.workspace_id, SqlPreference.user_id, SqlPreference.key)
        rows = select(*identity, type_coerce(SqlPreference.value, LargeBinary))

        def expired(
            session: Session, stmt: Select[tuple[int, str, str, bytes]]
        ) -> list[tuple[int, str, str]]:
            matches = []
            for ws_id, user_id, key, raw in session.execute(stmt):
                record = _decode_row(raw)
                if (
                    record is not None
                    and record.state in _TERMINAL_STATES
                    and record.updated_at < older_than
                    and (record.workspace_id, record.owner, pending_open_key(record.sid))
                    == (ws_id, user_id, key)
                ):
                    matches.append((ws_id, user_id, key))
            return matches

        # Discovery by key prefix cannot use the leading primary-key columns.
        # Recheck only exact candidates under lock before deleting.
        with self._read_session()("find_terminal_pending_opens") as session:
            candidates = expired(
                session, rows.where(SqlPreference.key.startswith(PREFIX, autoescape=True))
            )
        if not candidates:
            return 0

        def write(session: Session) -> int:
            removed = 0
            # Three binds per key, including on SQLite with a 999-variable limit.
            for batch in batched(sorted(candidates), 300):
                stmt = rows.where(tuple_(*identity).in_(batch)).order_by(*identity)
                if self._supports_for_update(session):
                    stmt = stmt.with_for_update()
                confirmed = expired(session, stmt)
                if confirmed:
                    session.execute(delete(SqlPreference).where(tuple_(*identity).in_(confirmed)))
                    removed += len(confirmed)
            return removed

        return run_write_transaction(self._write_session(), "prune_pending_opens", write)
