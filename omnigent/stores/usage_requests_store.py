"""Workspace-scoped storage for pushed per-request usage telemetry and hour status."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Any, cast

from sqlalchemy import ColumnElement, delete, or_, select, tuple_
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from omnigent.db.account_authority import lock_account, require_active_account
from omnigent.db.db_models import (
    SqlUsageRequestHour,
    SqlUsageRequestRow,
    current_workspace_id,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import run_write_transaction
from omnigent.stores.usage_hours_store import hours_of
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.contract import (
    MAX_USAGE_REQUEST_CURSOR_LENGTH,
    UsageRequestRow,
    UsageRequestSection,
    UsageRequestsError,
    UsageRequestsView,
    UsageRequestTokens,
)

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:\d{2})$"
)
_ROW_KEY_COLS = ("workspace_id", "owner_id", "account_id", "source", "request_id")
_HOUR_KEY_COLS = ("workspace_id", "owner_id", "account_id", "hour_utc")
_DELETE_BATCH_SIZE = 100
# Reserve space in the 16,383-byte column for the storage envelope.
MAX_HOUR_SECTIONS_JSON_BYTES = 16_000


@dataclass(frozen=True)
class UsageRequestPruneBatch:
    selected: int
    deleted: int


def encode_hour_sections(sections: Mapping[str, UsageRequestSection]) -> str:
    return json.dumps(
        {
            name: {"state": section.state, "reason": section.reason}
            for name, section in sections.items()
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def parse_at_us(value: str) -> int:
    """Parse an RFC 3339 timestamp with explicit timezone offset into UTC microseconds."""
    match = _RFC3339_RE.fullmatch(value)
    if match is None:
        raise ValueError("Timestamp must be RFC 3339 with timezone offset")
    date_part, time_part, frac_part, tz_part = match.groups()
    iso = f"{date_part}T{time_part}"
    if frac_part is not None:
        iso += "." + frac_part[:6].ljust(6, "0")
    iso += "+00:00" if tz_part in {"Z", "z"} else tz_part
    dt_utc = datetime.fromisoformat(iso).astimezone(UTC)
    delta = dt_utc - _EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def format_at_us(at_us: int) -> str:
    """Format UTC epoch microseconds as a canonical UTC RFC 3339 string."""
    sec, us = divmod(at_us, 1_000_000)
    dt = _EPOCH_UTC + timedelta(seconds=sec, microseconds=us)
    if us == 0:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    frac = f"{us:06d}".rstrip("0")
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"


def _norm_float(value: float | None) -> float | None:
    if value is None:
        return None
    out = float(value)
    return 0.0 if out == 0.0 else out


def _num_out(value: float | None) -> int | float | None:
    if value is None:
        return None
    out = float(value)
    if out == 0.0:
        return 0
    return int(out) if out.is_integer() else out


@dataclass(frozen=True)
class RequestRowRecord:
    """Normalized per-request row ready for persistence and idempotency checks."""

    id: str
    source: str
    account: str
    at_us: int
    host: str | None = None
    agent: str | None = None
    group: str | None = None
    model: str | None = None
    model_requested: str | None = None
    tokens_input: int | None = None
    tokens_cache_read: int | None = None
    tokens_cache_write: int | None = None
    tokens_output: int | None = None
    tokens_reasoning: int | None = None
    cost_usd: str | None = None
    cost_basis: str | None = None
    ttft_ms: float | None = None
    duration_ms: float | None = None
    tps: float | None = None
    status: str = "ok"
    http_status: int | None = None
    error_class: str | None = None
    fallback: bool | None = None

    def content_tuple(self) -> tuple[Any, ...]:
        """Return all mutable columns in deterministic equality-comparable form."""
        return (
            self.at_us,
            self.host,
            self.agent,
            self.group,
            self.model,
            self.model_requested,
            self.tokens_input,
            self.tokens_cache_read,
            self.tokens_cache_write,
            self.tokens_output,
            self.tokens_reasoning,
            self.cost_usd,
            self.cost_basis,
            _norm_float(self.ttft_ms),
            _norm_float(self.duration_ms),
            _norm_float(self.tps),
            self.status,
            self.http_status,
            self.error_class,
            self.fallback,
        )

    def to_values(self, workspace_id: int, owner: str) -> dict[str, Any]:
        return {
            "workspace_id": workspace_id,
            "owner_id": owner,
            "account_id": self.account,
            "source": self.source,
            "request_id": self.id,
            "at": self.at_us,
            "host": self.host,
            "agent": self.agent,
            "request_group": self.group,
            "model": self.model,
            "model_requested": self.model_requested,
            "tokens_input": self.tokens_input,
            "tokens_cache_read": self.tokens_cache_read,
            "tokens_cache_write": self.tokens_cache_write,
            "tokens_output": self.tokens_output,
            "tokens_reasoning": self.tokens_reasoning,
            "cost_usd": self.cost_usd,
            "cost_basis": self.cost_basis,
            "ttft_ms": _norm_float(self.ttft_ms),
            "duration_ms": _norm_float(self.duration_ms),
            "tps": _norm_float(self.tps),
            "status": self.status,
            "http_status": self.http_status,
            "error_class": self.error_class,
            "fallback": self.fallback,
        }


def _row_content_tuple(row: SqlUsageRequestRow) -> tuple[Any, ...]:
    return (
        int(row.at),
        row.host,
        row.agent,
        row.request_group,
        row.model,
        row.model_requested,
        row.tokens_input,
        row.tokens_cache_read,
        row.tokens_cache_write,
        row.tokens_output,
        row.tokens_reasoning,
        row.cost_usd,
        row.cost_basis,
        _norm_float(row.ttft_ms),
        _norm_float(row.duration_ms),
        _norm_float(row.tps),
        row.status,
        row.http_status,
        row.error_class,
        row.fallback,
    )


def _to_contract_row(row: SqlUsageRequestRow) -> UsageRequestRow:
    return UsageRequestRow(
        id=row.request_id,
        source=row.source,
        at=format_at_us(int(row.at)),
        host=row.host,
        agent=row.agent,
        account=row.account_id,
        group=row.request_group,
        model=row.model,
        model_requested=row.model_requested,
        tokens=UsageRequestTokens(
            input=row.tokens_input,
            cache_read=row.tokens_cache_read,
            cache_write=row.tokens_cache_write,
            output=row.tokens_output,
            reasoning=row.tokens_reasoning,
        ),
        cost_usd=row.cost_usd,
        cost_basis=row.cost_basis,
        ttft_ms=_num_out(row.ttft_ms),
        duration_ms=_num_out(row.duration_ms),
        tps=_norm_float(row.tps),
        status=row.status,
        http_status=row.http_status,
        error_class=row.error_class,
        fallback=row.fallback,
    )


def _upsert_batch(
    session: Session,
    table: Any,
    key_cols: tuple[str, ...],
    values_list: Sequence[dict[str, Any]],
) -> None:
    if not values_list:
        return
    dialect = session.get_bind().dialect.name
    insert_fn = (
        mysql_insert if dialect == "mysql" else sqlite_insert if dialect == "sqlite" else pg_insert
    )
    stmt: Any = insert_fn(table).values(list(values_list))
    update_cols = [col for col in values_list[0] if col not in key_cols]
    if dialect == "mysql":
        stmt = stmt.on_duplicate_key_update(**{col: stmt.inserted[col] for col in update_cols})
    else:
        stmt = stmt.on_conflict_do_update(
            index_elements=list(key_cols),
            set_={col: getattr(stmt.excluded, col) for col in update_cols},
        )
    session.execute(stmt)


def _scope_hash(
    hour: int,
    accounts: Sequence[str],
    hosts: Iterable[str] | None,
    agents: Iterable[str] | None,
    models: Iterable[str] | None,
) -> str:
    doc = {
        "hour": hour,
        "accounts": sorted(set(accounts)),
        "hosts": sorted(set(hosts or ())),
        "agents": sorted(set(agents or ())),
        "models": sorted(set(models or ())),
    }
    encoded = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def _decode_cursor(raw: str, expected_scope: str) -> tuple[int, str, str, str]:
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise UsageRequestsError(422, "cursor-scope-mismatch") from None
    if (
        not isinstance(payload, Mapping)
        or payload.get("v") != 2
        or payload.get("scope") != expected_scope
    ):
        raise UsageRequestsError(422, "cursor-scope-mismatch")
    key = payload.get("key")
    if (
        not isinstance(key, list)
        or len(key) != 4
        or type(key[0]) is not int
        or not isinstance(key[1], str)
        or not isinstance(key[2], str)
        or not isinstance(key[3], str)
    ):
        raise UsageRequestsError(422, "cursor-scope-mismatch")
    return (key[0], key[1], key[2], key[3])


def _encode_cursor(scope: str, row: SqlUsageRequestRow) -> str:
    doc = {
        "v": 2,
        "scope": scope,
        "key": [int(row.at), row.request_id, row.source, row.account_id],
    }
    raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cursor = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    if len(cursor) > MAX_USAGE_REQUEST_CURSOR_LENGTH:
        raise ValueError("Stored request key exceeds the cursor length limit")
    return cursor


class UsageRequestsStore:
    """Persistent storage and queries for per-request usage telemetry."""

    def __init__(self, storage_location: str) -> None:
        self.sessions = UsageSnapshotStore(storage_location)

    def _lock(self, session: Session, owner: str) -> None:
        require_active_account(session, owner)
        UsageSnapshotStore.write_in_session(
            session, owner, "usage.requests.lock", {"schema_version": 1}
        )

    def ingest(
        self,
        owner: str,
        rows: Sequence[RequestRowRecord],
        hours: Sequence[tuple[str, int, Mapping[str, UsageRequestSection]]],
        *,
        now: float,
    ) -> dict[str, int]:
        """Upsert validated rows and hour statuses; return accepted/updated/unchanged/hours."""
        workspace_id = current_workspace_id()

        # Dedupe within batch, last entry wins per natural key.
        deduped_rows_map: dict[tuple[str, str, str], RequestRowRecord] = {}
        for record in rows:
            deduped_rows_map[(record.account, record.source, record.id)] = record
        deduped_rows = list(deduped_rows_map.values())

        deduped_hours_map: dict[tuple[str, int], Mapping[str, UsageRequestSection]] = {}
        for account_id, hour_utc, sections in hours:
            deduped_hours_map[(account_id, hour_utc)] = sections
        updated_at = int(now)

        def write(session: Session) -> dict[str, int]:
            self._lock(session, owner)
            existing: dict[tuple[str, str, str], tuple[Any, ...]] = {}
            keys = list(deduped_rows_map.keys())
            for batch in batched(keys, 200):
                found = session.scalars(
                    select(SqlUsageRequestRow).where(
                        SqlUsageRequestRow.workspace_id == workspace_id,
                        SqlUsageRequestRow.owner_id == owner,
                        tuple_(
                            SqlUsageRequestRow.account_id,
                            SqlUsageRequestRow.source,
                            SqlUsageRequestRow.request_id,
                        ).in_(batch),
                    )
                )
                for row in found:
                    existing[(row.account_id, row.source, row.request_id)] = _row_content_tuple(
                        row
                    )

            accepted = 0
            updated = 0
            unchanged = 0
            to_upsert: list[dict[str, Any]] = []
            for record in deduped_rows:
                natural_key = (record.account, record.source, record.id)
                prior = existing.get(natural_key)
                if prior is None:
                    accepted += 1
                    to_upsert.append(record.to_values(workspace_id, owner))
                elif prior == record.content_tuple():
                    unchanged += 1
                else:
                    updated += 1
                    to_upsert.append(record.to_values(workspace_id, owner))

            # 25 columns * 30 rows = 750 bind parameters (< 999 SQLite limit).
            for batch in batched(to_upsert, 30):
                _upsert_batch(session, SqlUsageRequestRow, _ROW_KEY_COLS, batch)

            hour_values = [
                {
                    "workspace_id": workspace_id,
                    "owner_id": owner,
                    "account_id": account_id,
                    "hour_utc": hour_utc,
                    "sections_json": encode_hour_sections(sections),
                    "updated_at": updated_at,
                }
                for (account_id, hour_utc), sections in deduped_hours_map.items()
            ]
            for batch in batched(hour_values, 100):
                _upsert_batch(session, SqlUsageRequestHour, _HOUR_KEY_COLS, batch)

            return {
                "accepted": accepted,
                "updated": updated,
                "unchanged": unchanged,
                "hours": len(deduped_hours_map),
            }

        return run_write_transaction(
            self.sessions._write_session(), "ingest_usage_requests", write
        )

    def known_accounts(self, owner: str) -> set[str]:
        """Return account IDs with local request rows or hour statuses for this owner."""
        workspace_id = current_workspace_id()
        with self.sessions._read_session()("read_usage_request_accounts") as session:
            row_accounts = set(
                session.scalars(
                    select(SqlUsageRequestRow.account_id)
                    .where(
                        SqlUsageRequestRow.workspace_id == workspace_id,
                        SqlUsageRequestRow.owner_id == owner,
                    )
                    .distinct()
                )
            )
            hour_accounts = set(
                session.scalars(
                    select(SqlUsageRequestHour.account_id)
                    .where(
                        SqlUsageRequestHour.workspace_id == workspace_id,
                        SqlUsageRequestHour.owner_id == owner,
                    )
                    .distinct()
                )
            )
            return row_accounts | hour_accounts

    def has_scope_rows(
        self,
        owner: str,
        *,
        hour: int,
        accounts: Sequence[str],
    ) -> bool:
        """Return whether the owner has local request rows in the queried scope."""
        if not accounts:
            return False
        workspace_id = current_workspace_id()
        hour_start_us = hour * 1_000_000
        hour_end_us = (hour + 3600) * 1_000_000
        with self.sessions._read_session()("check_usage_request_scope") as session:
            has_row = session.scalar(
                select(SqlUsageRequestRow.request_id)
                .where(
                    SqlUsageRequestRow.workspace_id == workspace_id,
                    SqlUsageRequestRow.owner_id == owner,
                    SqlUsageRequestRow.account_id.in_(accounts),
                    SqlUsageRequestRow.at >= hour_start_us,
                    SqlUsageRequestRow.at < hour_end_us,
                )
                .limit(1)
            )
            return has_row is not None

    def read_page(
        self,
        owner: str,
        *,
        hour: int,
        accounts: Sequence[str],
        tz: str = "UTC",
        hosts: Iterable[str] | None = None,
        agents: Iterable[str] | None = None,
        models: Iterable[str] | None = None,
        cursor: str | None = None,
        limit: int = 8,
    ) -> UsageRequestsView:
        """Read one keyset-paginated hour page and its sections for scoped accounts."""
        scope = _scope_hash(hour, accounts, hosts, agents, models)
        cursor_key = _decode_cursor(cursor, scope) if cursor is not None else None
        if not accounts:
            return UsageRequestsView(hour=hour, tz=tz, state="ok", rows=[])

        workspace_id = current_workspace_id()
        hour_start_us = hour * 1_000_000
        hour_end_us = (hour + 3600) * 1_000_000
        host_list = tuple(sorted(set(hosts or ())))
        agent_list = tuple(sorted(set(agents or ())))
        model_list = tuple(sorted(set(models or ())))
        unique_accounts = tuple(sorted(set(accounts)))

        with self.sessions._read_session()("read_usage_requests_page") as session:
            dialect = session.get_bind().dialect.name
            conditions: list[ColumnElement[bool]] = [
                SqlUsageRequestRow.workspace_id == workspace_id,
                SqlUsageRequestRow.owner_id == owner,
                SqlUsageRequestRow.account_id.in_(unique_accounts),
                SqlUsageRequestRow.at >= hour_start_us,
                SqlUsageRequestRow.at < hour_end_us,
            ]
            if host_list:
                conditions.append(SqlUsageRequestRow.host.in_(host_list))
            if model_list:
                conditions.append(SqlUsageRequestRow.model.in_(model_list))
            if agent_list:
                named = [name for name in agent_list if name]
                agent_clauses: list[ColumnElement[bool]] = []
                if "" in agent_list:
                    agent_clauses.append(SqlUsageRequestRow.agent.is_(None))
                    agent_clauses.append(SqlUsageRequestRow.agent == "")
                if named:
                    agent_clauses.append(SqlUsageRequestRow.agent.in_(named))
                conditions.append(or_(*agent_clauses))
            if cursor_key is not None:
                conditions.append(
                    keyset_after(
                        dialect,
                        (
                            SqlUsageRequestRow.at,
                            SqlUsageRequestRow.request_id,
                            SqlUsageRequestRow.source,
                            SqlUsageRequestRow.account_id,
                        ),
                        cursor_key,
                        descending=True,
                    )
                )

            fetched = list(
                session.scalars(
                    select(SqlUsageRequestRow)
                    .where(*conditions)
                    .order_by(
                        SqlUsageRequestRow.at.desc(),
                        SqlUsageRequestRow.request_id.desc(),
                        SqlUsageRequestRow.source.desc(),
                        SqlUsageRequestRow.account_id.desc(),
                    )
                    .limit(limit + 1)
                )
            )
            has_more = len(fetched) > limit
            page_rows = fetched[:limit]
            next_cursor = _encode_cursor(scope, page_rows[-1]) if has_more and page_rows else None

            hour_rows = list(
                session.scalars(
                    select(SqlUsageRequestHour)
                    .where(
                        SqlUsageRequestHour.workspace_id == workspace_id,
                        SqlUsageRequestHour.owner_id == owner,
                        SqlUsageRequestHour.account_id.in_(unique_accounts),
                        SqlUsageRequestHour.hour_utc == hour,
                    )
                    .order_by(SqlUsageRequestHour.account_id.asc())
                )
            )

        sections: dict[str, UsageRequestSection] = {}
        multi = len(unique_accounts) > 1
        for hour_row in hour_rows:
            decoded = json.loads(hour_row.sections_json)
            if isinstance(decoded, Mapping):
                for name, entry in decoded.items():
                    if isinstance(name, str) and isinstance(entry, Mapping):
                        section = UsageRequestSection(
                            state=str(entry.get("state", "ok")),
                            reason=entry.get("reason")
                            if isinstance(entry.get("reason"), str)
                            else None,
                        )
                        out_name = f"{hour_row.account_id}:{name}" if multi else name
                        sections[out_name] = section

        page_state: str = (
            "partial" if any(section.state != "ok" for section in sections.values()) else "ok"
        )
        return UsageRequestsView(
            hour=hour,
            tz=tz,
            state="partial" if page_state == "partial" else "ok",
            rows=[_to_contract_row(row) for row in page_rows],
            next_cursor=next_cursor,
            retained_from=None,
            sections=sections or None,
        )

    @staticmethod
    def _owner_rows(
        table: type[SqlUsageRequestRow] | type[SqlUsageRequestHour],
        key_columns: tuple[str, ...],
        owner: str,
        account: str | None,
    ):
        columns = tuple(getattr(table, name) for name in key_columns)
        query = select(*columns).where(
            table.workspace_id == current_workspace_id(), table.owner_id == owner
        )
        if account is not None:
            query = query.where(table.account_id == account)
        return columns, query

    @staticmethod
    def has_owner_data(session: Session, owner: str) -> bool:
        for table, key_columns in (
            (SqlUsageRequestRow, _ROW_KEY_COLS),
            (SqlUsageRequestHour, _HOUR_KEY_COLS),
        ):
            _, query = UsageRequestsStore._owner_rows(table, key_columns, owner, None)
            if session.execute(query.limit(1)).first() is not None:
                return True
        return False

    @staticmethod
    def _delete_batch(session: Session, owner: str, account: str | None) -> int:
        for table, key_columns in (
            (SqlUsageRequestRow, _ROW_KEY_COLS),
            (SqlUsageRequestHour, _HOUR_KEY_COLS),
        ):
            columns, query = UsageRequestsStore._owner_rows(table, key_columns, owner, account)
            keys = list(session.execute(query.order_by(*columns).limit(_DELETE_BATCH_SIZE)))
            if keys:
                session.execute(delete(table).where(tuple_(*columns).in_(keys)))
                return len(keys)
        return 0

    def delete_account_batch(self, owner: str, account: str) -> int:
        """Remove one batch of a usage account's request data."""

        def write(session: Session) -> int:
            self._lock(session, owner)
            return self._delete_batch(session, owner, account)

        return run_write_transaction(
            self.sessions._write_session(), "delete_usage_request_account", write
        )

    @staticmethod
    def delete_tombstoned_owner(session: Session, owner: str) -> int:
        """Delete one batch while the current owner generation is still tombstoned."""
        account = lock_account(session, owner)
        if account is None or account.deleted_at is None:
            return 0
        return UsageRequestsStore._delete_batch(session, owner, None)

    def prune_requests(self, *, cutoff_epoch: int, limit: int = 5000) -> UsageRequestPruneBatch:
        """Delete one bounded batch of expired request rows and hours across all workspaces."""
        if not 1 <= limit <= 5000:
            raise ValueError("prune limit must be between 1 and 5000")
        cutoff_us = int(cutoff_epoch) * 1_000_000
        cutoff_hour = hours_of(int(cutoff_epoch))

        def write(session: Session) -> UsageRequestPruneBatch:
            removed = 0
            row_pk = [
                SqlUsageRequestRow.workspace_id,
                SqlUsageRequestRow.owner_id,
                SqlUsageRequestRow.account_id,
                SqlUsageRequestRow.source,
                SqlUsageRequestRow.request_id,
            ]
            expired_rows = list(
                session.execute(
                    select(*row_pk)
                    .where(SqlUsageRequestRow.at < cutoff_us)
                    .order_by(SqlUsageRequestRow.at, *row_pk)
                    .limit(limit)
                )
            )
            # 5 PK cols * 150 = 750 bind parameters (< 999 SQLite limit).
            for batch in batched(expired_rows, 150):
                result = session.execute(
                    delete(SqlUsageRequestRow).where(
                        tuple_(*row_pk).in_(batch), SqlUsageRequestRow.at < cutoff_us
                    )
                )
                removed += cast(CursorResult[Any], result).rowcount

            selected = len(expired_rows)
            if selected < limit:
                hour_pk = [
                    SqlUsageRequestHour.workspace_id,
                    SqlUsageRequestHour.owner_id,
                    SqlUsageRequestHour.account_id,
                    SqlUsageRequestHour.hour_utc,
                ]
                expired_hours = list(
                    session.execute(
                        select(*hour_pk)
                        .where(SqlUsageRequestHour.hour_utc < cutoff_hour)
                        .order_by(SqlUsageRequestHour.hour_utc, *hour_pk[:-1])
                        .limit(limit - len(expired_rows))
                    )
                )
                # 4 PK cols * 200 = 800 bind parameters (< 999 SQLite limit).
                for batch in batched(expired_hours, 200):
                    session.execute(delete(SqlUsageRequestHour).where(tuple_(*hour_pk).in_(batch)))
                selected += len(expired_hours)
                removed += len(expired_hours)

            return UsageRequestPruneBatch(selected=selected, deleted=removed)

        return run_write_transaction(self.sessions._write_session(), "prune_usage_requests", write)
