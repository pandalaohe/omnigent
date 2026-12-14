"""Latest usage readings in the existing workspace-scoped preferences table."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)

_PREFIX = "usage."
_MAX_DECODED_BYTES = 4 * 1024 * 1024


class UsageSnapshotStore:
    """Lazy synchronous access to one owner's ``usage.*`` preference rows."""

    def __init__(self, storage_location: str) -> None:
        self._storage_location = storage_location
        self._read_sessions: NamedManagedSessionMaker | None = None
        self._write_sessions: NamedManagedSessionMaker | None = None

    def _read_session(self) -> NamedManagedSessionMaker:
        if self._read_sessions is None:
            self._read_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.usage_snapshot_store",
            )
        return self._read_sessions

    def _write_session(self) -> NamedManagedSessionMaker:
        if self._write_sessions is None:
            self._write_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.usage_snapshot_store",
                immediate=True,
            )
        return self._write_sessions

    def read(self, owner: str, *, prefix: str = _PREFIX) -> dict[str, dict[str, Any]]:
        with self._read_session()("read_usage_snapshots") as session:
            rows = session.execute(
                select(
                    SqlPreference.key,
                    type_coerce(SqlPreference.value, LargeBinary),
                ).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == owner,
                    SqlPreference.key.startswith(prefix, autoescape=True),
                )
            ).all()
        result: dict[str, dict[str, Any]] = {}
        for key, raw in rows:
            text = decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
            value = json.loads(text or "")
            if not isinstance(value, dict):
                raise ValueError(f"usage snapshot {key} is not an object")
            result[key] = value
        return result

    def write(self, owner: str, key: str, record: dict[str, Any]) -> None:
        def write(session: Session) -> None:
            self.write_in_session(session, owner, key, record)

        run_write_transaction(self._write_session(), "write_usage_snapshot", write)

    def update_existing(
        self,
        owner: str,
        key: str,
        update: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Lock one existing snapshot and apply a pure conditional update."""

        def mutate(session: Session) -> tuple[dict[str, Any] | None, bool]:
            value = session.scalar(
                select(SqlPreference.value)
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == owner,
                    SqlPreference.key == key,
                )
                .with_for_update()
            )
            if value is None:
                return None, False
            current = json.loads(value)
            updated = update(current)
            if updated is None:
                return current, False
            self.write_in_session(session, owner, key, updated)
            return updated, True

        return run_write_transaction(self._write_session(), "update_usage_snapshot", mutate)

    def delete_if(
        self,
        owner: str,
        key: str,
        condition: Callable[[dict[str, Any]], bool],
    ) -> bool:
        """Delete one snapshot only when the locked row satisfies condition."""

        def remove(session: Session) -> bool:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary))
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == owner,
                    SqlPreference.key == key,
                )
                .with_for_update()
            )
            if raw is None:
                return False
            text = decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
            current = json.loads(text or "")
            if not isinstance(current, dict) or not condition(current):
                return False
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == owner,
                    SqlPreference.key == key,
                )
            )
            return True

        return run_write_transaction(self._write_session(), "delete_usage_snapshot_if", remove)

    def upsert(
        self,
        owner: str,
        key: str,
        merge: Callable[[dict[str, Any] | None], dict[str, Any] | None],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically insert or conditionally update one owner snapshot row."""

        def mutate(session: Session) -> tuple[dict[str, Any] | None, bool]:
            workspace_id = current_workspace_id()

            def locked_value() -> str | None:
                return session.scalar(
                    select(SqlPreference.value)
                    .where(
                        SqlPreference.workspace_id == workspace_id,
                        SqlPreference.user_id == owner,
                        SqlPreference.key == key,
                    )
                    .with_for_update()
                )

            value = locked_value()
            if value is None:
                proposed = merge(None)
                if proposed is None:
                    return None, False
                encoded = json.dumps(proposed, separators=(",", ":"), allow_nan=False)
                values = {
                    "workspace_id": workspace_id,
                    "user_id": owner,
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
                    )
                result = session.execute(stmt)
                if getattr(result, "rowcount", None) == 1:
                    return proposed, True
                value = locked_value()
                if value is None:
                    return proposed, True
            current = json.loads(value)
            updated = merge(current)
            if updated is None:
                return current, False
            self.write_in_session(session, owner, key, updated)
            return updated, True

        return run_write_transaction(self._write_session(), "upsert_usage_snapshot", mutate)

    @staticmethod
    def write_in_session(session: Session, owner: str, key: str, record: dict[str, Any]) -> None:
        """Join a usage-counter transaction so its writer marker commits with it."""
        value = json.dumps(record, separators=(",", ":"), allow_nan=False)
        values = {
            "workspace_id": current_workspace_id(),
            "user_id": owner,
            "key": key,
            "value": value,
        }
        dialect = session.get_bind().dialect.name
        stmt: Insert
        if dialect == "mysql":
            stmt = (
                mysql_insert(SqlPreference).values(**values).on_duplicate_key_update(value=value)
            )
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

    def delete(self, owner: str, key: str) -> None:
        def remove(session: Session) -> None:
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == owner,
                    SqlPreference.key == key,
                )
            )

        run_write_transaction(self._write_session(), "delete_usage_snapshot", remove)
