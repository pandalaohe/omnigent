"""Per-project daily usage rollup: ``usage_project_days`` and its write/read API.

One row per ``(workspace_id, owner_id, project_id, day_utc, model)`` holding
running totals for cost, tokens by kind, and distinct session count. Updated
O(1) at the same turn/native usage write seams that update ``session_usage``
so summary queries read bounded rollup rows instead of scanning conversations.

Project membership is frozen at write time: moving a session to another project
leaves earlier day rows under the original project and attributes subsequent
turns to the new project.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import Select, delete, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlUsageProjectDay,
    SqlUsageProjectDaySession,
    current_workspace_id,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    get_or_create_engine,
    is_postgresql_family,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.stores.usage_hours_store import TokenGrowth

_logger = logging.getLogger(__name__)

_BUCKET_KIND_MODEL = "model"
_BUCKET_KIND_PROJECT = "project"
_MAX_OWNER_LEN = 128
_MAX_PROJECT_LEN = 64
_MAX_DAY_LEN = 10
_MAX_MODEL_LEN = 128
_MAX_SESSION_LEN = 64
_DEFAULT_LIMIT = 1000
_MAX_LIMIT = 5000


def _utc_day(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).date().isoformat()


def _sanitize_non_negative_int(value: int) -> int:
    return max(0, int(value))


def _sanitize_cost(value: float) -> float:
    cost = float(value)
    if not math.isfinite(cost) or cost <= 0.0:
        return 0.0
    return cost


@dataclass(frozen=True)
class ProjectDayUsageRow:
    """One ``usage_project_days`` row, as read back."""

    workspace_id: int
    owner_id: str
    project_id: str
    day_utc: str
    model: str
    input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    cost_usd: float
    sessions: int
    project_sessions: int
    active_seconds: int
    updated_at: int


@dataclass(frozen=True)
class ProjectModelUsage:
    """Aggregated usage for one model across the queried UTC days."""

    cost_usd: float
    input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    session_days: int


@dataclass(frozen=True)
class ProjectUsageSummary:
    """Aggregated usage across the queried day window for one project.

    ``session_days`` sums distinct sessions per UTC day (deduplicated across
    models within each day); on a single-day query it equals the distinct
    session count for that project. ``active_seconds`` sums session running
    time; ``active_since`` is the first UTC day carrying any.
    """

    project_id: str
    cost_usd: float
    input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    output_tokens: int
    total_tokens: int
    session_days: int
    active_seconds: int
    active_since: str | None
    first_day: str
    last_day: str
    models: dict[str, ProjectModelUsage]


@dataclass
class _ModelAccumulator:
    cost_usd: float = 0.0
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    session_days: int = 0


@dataclass
class _ProjectAccumulator:
    first_day: str
    last_day: str
    cost_usd: float = 0.0
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    session_days: int = 0
    active_seconds: int = 0
    active_since: str | None = None
    models: dict[str, _ModelAccumulator] = field(default_factory=dict)


def _is_activity_only(row: ProjectDayUsageRow) -> bool:
    """True for a row that carries running time only (no tokens, cost or sessions)."""
    return not (
        row.input_tokens
        or row.cached_tokens
        or row.cache_write_tokens
        or row.output_tokens
        or row.total_tokens
        or row.cost_usd
        or row.sessions
        or row.project_sessions
    )


def _row_from_orm(row: SqlUsageProjectDay) -> ProjectDayUsageRow:
    return ProjectDayUsageRow(
        workspace_id=row.workspace_id,
        owner_id=row.owner_id,
        project_id=row.project_id,
        day_utc=row.day_utc,
        model=row.model,
        input_tokens=row.input_tokens,
        cached_tokens=row.cached_tokens,
        cache_write_tokens=row.cache_write_tokens,
        output_tokens=row.output_tokens,
        total_tokens=row.total_tokens,
        cost_usd=row.cost_usd,
        sessions=row.sessions,
        project_sessions=row.project_sessions,
        active_seconds=row.active_seconds,
        updated_at=row.updated_at,
    )


class UsageProjectRollupStore:
    """Lazy synchronous access to ``usage_project_days``."""

    def __init__(self, storage_location: str) -> None:
        self._storage_location = storage_location
        self._read_sessions: NamedManagedSessionMaker | None = None
        self._write_sessions: NamedManagedSessionMaker | None = None

    def _read_session(self) -> NamedManagedSessionMaker:
        if self._read_sessions is None:
            self._read_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.usage_project_rollup_store",
            )
        return self._read_sessions

    def _write_session(self) -> NamedManagedSessionMaker:
        if self._write_sessions is None:
            self._write_sessions = make_named_managed_session_maker(
                get_or_create_engine(self._storage_location),
                query_name_prefix="omnigent.usage_project_rollup_store",
                immediate=True,
            )
        return self._write_sessions

    # -- writes ---------------------------------------------------------

    def add_turn(
        self,
        owner: str,
        project_id: str,
        day_utc: str,
        model: str,
        session_id: str,
        *,
        input_tokens: int,
        cached_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost_usd: float,
    ) -> None:
        """Atomically accumulate one turn's delta into ``usage_project_days``."""
        in_tok = _sanitize_non_negative_int(input_tokens)
        cached_tok = _sanitize_non_negative_int(cached_tokens)
        cache_write_tok = _sanitize_non_negative_int(cache_write_tokens)
        out_tok = _sanitize_non_negative_int(output_tokens)
        total_tok = _sanitize_non_negative_int(total_tokens)
        cost = _sanitize_cost(cost_usd)
        if not (in_tok or cached_tok or cache_write_tok or out_tok or total_tok) and cost <= 0.0:
            return

        owner_key = owner[:_MAX_OWNER_LEN]
        project_key = (project_id or "")[:_MAX_PROJECT_LEN]
        day_key = day_utc[:_MAX_DAY_LEN]
        model_key = (model or "")[:_MAX_MODEL_LEN]
        session_key = (session_id or "")[:_MAX_SESSION_LEN]

        def write(session: Session) -> None:
            require_active_account(session, owner_key)
            workspace_id = current_workspace_id()
            if session_key:
                session_delta = self._record_session_presence(
                    session,
                    workspace_id=workspace_id,
                    owner_id=owner_key,
                    project_id=project_key,
                    day_utc=day_key,
                    bucket_kind=_BUCKET_KIND_MODEL,
                    model=model_key,
                    session_id=session_key,
                )
                project_session_delta = self._record_session_presence(
                    session,
                    workspace_id=workspace_id,
                    owner_id=owner_key,
                    project_id=project_key,
                    day_utc=day_key,
                    bucket_kind=_BUCKET_KIND_PROJECT,
                    model="",
                    session_id=session_key,
                )
            else:
                session_delta = 0
                project_session_delta = 0
            self._upsert_day_row(
                session,
                workspace_id=workspace_id,
                owner_id=owner_key,
                project_id=project_key,
                day_utc=day_key,
                model=model_key,
                input_tokens=in_tok,
                cached_tokens=cached_tok,
                cache_write_tokens=cache_write_tok,
                output_tokens=out_tok,
                total_tokens=total_tok,
                cost_usd=cost,
                session_delta=session_delta,
                project_session_delta=project_session_delta,
                updated_at=now_epoch(),
            )

        run_write_transaction(self._write_session(), "add_usage_project_day", write)

    def add_growth(
        self,
        *,
        owner: str,
        project_id: str,
        model: str,
        session_id: str,
        growth: TokenGrowth,
        cost_usd: float,
        priced: bool,
        day_utc: str | None = None,
    ) -> None:
        """Record one turn's growth at the current UTC day, swallowing store failures."""
        if not owner:
            return
        try:
            self.add_turn(
                owner,
                project_id,
                day_utc if day_utc is not None else _utc_day(now_epoch()),
                model or "",
                session_id,
                input_tokens=growth.input_tokens,
                cached_tokens=growth.cached_tokens,
                cache_write_tokens=growth.cache_write_tokens,
                output_tokens=growth.output_tokens,
                total_tokens=growth.total_tokens,
                cost_usd=cost_usd if priced else 0.0,
            )
        except Exception:
            _logger.warning("usage_project_days write failed; continuing the turn", exc_info=True)

    def add_active_seconds(
        self,
        owner: str,
        project_id: str,
        day_utc: str,
        seconds: int,
    ) -> None:
        """Add one turn's running time to the project's day (model ``""`` row)."""
        delta = _sanitize_non_negative_int(seconds)
        if not owner or delta <= 0:
            return
        owner_key = owner[:_MAX_OWNER_LEN]
        project_key = (project_id or "")[:_MAX_PROJECT_LEN]
        day_key = day_utc[:_MAX_DAY_LEN]

        def write(session: Session) -> None:
            require_active_account(session, owner_key)
            self._upsert_day_row(
                session,
                workspace_id=current_workspace_id(),
                owner_id=owner_key,
                project_id=project_key,
                day_utc=day_key,
                model="",
                input_tokens=0,
                cached_tokens=0,
                cache_write_tokens=0,
                output_tokens=0,
                total_tokens=0,
                cost_usd=0.0,
                session_delta=0,
                project_session_delta=0,
                active_seconds=delta,
                updated_at=now_epoch(),
            )

        run_write_transaction(self._write_session(), "add_usage_project_active_time", write)

    @staticmethod
    def _record_session_presence(
        session: Session,
        *,
        workspace_id: int,
        owner_id: str,
        project_id: str,
        day_utc: str,
        bucket_kind: str,
        model: str,
        session_id: str,
    ) -> int:
        values = {
            "workspace_id": workspace_id,
            "owner_id": owner_id,
            "project_id": project_id,
            "day_utc": day_utc,
            "bucket_kind": bucket_kind,
            "model": model,
            "session_id": session_id,
        }
        key = [
            "workspace_id",
            "owner_id",
            "project_id",
            "day_utc",
            "bucket_kind",
            "model",
            "session_id",
        ]
        dialect = session.get_bind().dialect.name
        if is_postgresql_family(dialect):
            pg_stmt = (
                pg_insert(SqlUsageProjectDaySession)
                .values(**values)
                .on_conflict_do_nothing(index_elements=key)
                .returning(SqlUsageProjectDaySession.session_id)
            )
            return 1 if session.execute(pg_stmt).first() is not None else 0
        if dialect == "mysql":
            stmt: Insert = (
                mysql_insert(SqlUsageProjectDaySession).prefix_with("IGNORE").values(**values)
            )
        elif dialect == "sqlite":
            stmt = (
                sqlite_insert(SqlUsageProjectDaySession)
                .values(**values)
                .on_conflict_do_nothing(index_elements=key)
            )
        else:
            raise RuntimeError(f"usage_project_day_sessions has no insert for dialect {dialect!r}")
        result = cast(CursorResult[Any], session.execute(stmt))
        return 1 if (result.rowcount or 0) > 0 else 0

    @staticmethod
    def _upsert_day_row(
        session: Session,
        *,
        workspace_id: int,
        owner_id: str,
        project_id: str,
        day_utc: str,
        model: str,
        input_tokens: int,
        cached_tokens: int,
        cache_write_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost_usd: float,
        session_delta: int,
        project_session_delta: int,
        updated_at: int,
        active_seconds: int = 0,
    ) -> None:
        values = {
            "workspace_id": workspace_id,
            "owner_id": owner_id,
            "project_id": project_id,
            "day_utc": day_utc,
            "model": model,
            "input_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "sessions": session_delta,
            "project_sessions": project_session_delta,
            "active_seconds": active_seconds,
            "updated_at": updated_at,
        }
        key = ["workspace_id", "owner_id", "project_id", "day_utc", "model"]
        dialect = session.get_bind().dialect.name
        if dialect == "mysql":
            mysql_stmt = mysql_insert(SqlUsageProjectDay).values(**values)
            proposed: Any = mysql_stmt.inserted
            stmt: Insert = mysql_stmt.on_duplicate_key_update(
                input_tokens=SqlUsageProjectDay.input_tokens + proposed.input_tokens,
                cached_tokens=SqlUsageProjectDay.cached_tokens + proposed.cached_tokens,
                cache_write_tokens=(
                    SqlUsageProjectDay.cache_write_tokens + proposed.cache_write_tokens
                ),
                output_tokens=SqlUsageProjectDay.output_tokens + proposed.output_tokens,
                total_tokens=SqlUsageProjectDay.total_tokens + proposed.total_tokens,
                cost_usd=SqlUsageProjectDay.cost_usd + proposed.cost_usd,
                sessions=SqlUsageProjectDay.sessions + proposed.sessions,
                project_sessions=SqlUsageProjectDay.project_sessions + proposed.project_sessions,
                active_seconds=SqlUsageProjectDay.active_seconds + proposed.active_seconds,
                updated_at=updated_at,
            )
        elif dialect == "sqlite":
            sqlite_stmt = sqlite_insert(SqlUsageProjectDay).values(**values)
            proposed = sqlite_stmt.excluded
            stmt = sqlite_stmt.on_conflict_do_update(
                index_elements=key,
                set_={
                    "input_tokens": SqlUsageProjectDay.input_tokens + proposed.input_tokens,
                    "cached_tokens": SqlUsageProjectDay.cached_tokens + proposed.cached_tokens,
                    "cache_write_tokens": (
                        SqlUsageProjectDay.cache_write_tokens + proposed.cache_write_tokens
                    ),
                    "output_tokens": SqlUsageProjectDay.output_tokens + proposed.output_tokens,
                    "total_tokens": SqlUsageProjectDay.total_tokens + proposed.total_tokens,
                    "cost_usd": SqlUsageProjectDay.cost_usd + proposed.cost_usd,
                    "sessions": SqlUsageProjectDay.sessions + proposed.sessions,
                    "project_sessions": (
                        SqlUsageProjectDay.project_sessions + proposed.project_sessions
                    ),
                    "active_seconds": (
                        SqlUsageProjectDay.active_seconds + proposed.active_seconds
                    ),
                    "updated_at": updated_at,
                },
            )
        elif is_postgresql_family(dialect):
            pg_stmt = pg_insert(SqlUsageProjectDay).values(**values)
            proposed = pg_stmt.excluded
            stmt = pg_stmt.on_conflict_do_update(
                index_elements=key,
                set_={
                    "input_tokens": SqlUsageProjectDay.input_tokens + proposed.input_tokens,
                    "cached_tokens": SqlUsageProjectDay.cached_tokens + proposed.cached_tokens,
                    "cache_write_tokens": (
                        SqlUsageProjectDay.cache_write_tokens + proposed.cache_write_tokens
                    ),
                    "output_tokens": SqlUsageProjectDay.output_tokens + proposed.output_tokens,
                    "total_tokens": SqlUsageProjectDay.total_tokens + proposed.total_tokens,
                    "cost_usd": SqlUsageProjectDay.cost_usd + proposed.cost_usd,
                    "sessions": SqlUsageProjectDay.sessions + proposed.sessions,
                    "project_sessions": (
                        SqlUsageProjectDay.project_sessions + proposed.project_sessions
                    ),
                    "active_seconds": (
                        SqlUsageProjectDay.active_seconds + proposed.active_seconds
                    ),
                    "updated_at": updated_at,
                },
            )
        else:
            raise RuntimeError(f"usage_project_days has no upsert for dialect {dialect!r}")
        session.execute(stmt)

    # -- reads ----------------------------------------------------------

    @staticmethod
    def _build_list_days_stmt(
        dialect: str,
        *,
        workspace_id: int,
        owner: str,
        project_id: str | None = None,
        from_day: str | None = None,
        to_day: str | None = None,
        limit: int = _DEFAULT_LIMIT,
        after: tuple[str, str, str] | None = None,
    ) -> Select[tuple[SqlUsageProjectDay]]:
        clamped_limit = max(1, min(int(limit), _MAX_LIMIT))
        stmt = select(SqlUsageProjectDay).where(
            SqlUsageProjectDay.workspace_id == workspace_id,
            SqlUsageProjectDay.owner_id == owner,
        )
        if project_id is not None:
            stmt = stmt.where(SqlUsageProjectDay.project_id == project_id)
        if from_day is not None:
            stmt = stmt.where(SqlUsageProjectDay.day_utc >= from_day)
        if to_day is not None:
            stmt = stmt.where(SqlUsageProjectDay.day_utc <= to_day)

        if project_id is not None:
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        dialect,
                        (SqlUsageProjectDay.day_utc, SqlUsageProjectDay.model),
                        (after[0], after[2]),
                    )
                )
            stmt = stmt.order_by(
                SqlUsageProjectDay.project_id.asc(),
                SqlUsageProjectDay.day_utc.asc(),
                SqlUsageProjectDay.model.asc(),
            )
        else:
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        dialect,
                        (
                            SqlUsageProjectDay.day_utc,
                            SqlUsageProjectDay.project_id,
                            SqlUsageProjectDay.model,
                        ),
                        after,
                    )
                )
            stmt = stmt.order_by(
                SqlUsageProjectDay.day_utc.asc(),
                SqlUsageProjectDay.project_id.asc(),
                SqlUsageProjectDay.model.asc(),
            )
        return stmt.limit(clamped_limit + 1)

    def list_days(
        self,
        owner: str,
        *,
        project_id: str | None = None,
        from_day: str | None = None,
        to_day: str | None = None,
        limit: int = _DEFAULT_LIMIT,
        after: tuple[str, str, str] | None = None,
    ) -> tuple[list[ProjectDayUsageRow], bool]:
        """Read bounded ``usage_project_days`` rows via PK or ``owner_day`` index.

        :param owner: Authenticated owner id.
        :param project_id: Optional project filter (``""`` for unfiled). When set,
            reads through the primary key; when omitted, reads through
            ``ix_usage_project_days_owner_day``.
        :param from_day: Optional inclusive lower UTC day bound (``YYYY-MM-DD``).
        :param to_day: Optional inclusive upper UTC day bound (``YYYY-MM-DD``).
        :param limit: Maximum rows to return (clamped to ``1..5000``).
        :param after: Optional continuation key ``(day_utc, project_id, model)``.
        :returns: ``(rows, has_more)``.
        """
        if from_day is not None and to_day is not None and from_day > to_day:
            return ([], False)
        clamped_limit = max(1, min(int(limit), _MAX_LIMIT))
        workspace_id = current_workspace_id()

        with self._read_session()("list_usage_project_days") as session:
            dialect = session.get_bind().dialect.name
            stmt = self._build_list_days_stmt(
                dialect,
                workspace_id=workspace_id,
                owner=owner,
                project_id=project_id,
                from_day=from_day,
                to_day=to_day,
                limit=clamped_limit,
                after=after,
            )
            rows = list(session.scalars(stmt))

        has_more = len(rows) > clamped_limit
        if has_more:
            rows = rows[:clamped_limit]
        return ([_row_from_orm(row) for row in rows], has_more)

    def summarize_by_project(
        self,
        owner: str,
        *,
        project_id: str | None = None,
        from_day: str | None = None,
        to_day: str | None = None,
        limit: int = _MAX_LIMIT,
    ) -> tuple[list[ProjectUsageSummary], bool]:
        """Aggregate bounded rollup rows into per-project totals and model maps."""
        rows, truncated = self.list_days(
            owner,
            project_id=project_id,
            from_day=from_day,
            to_day=to_day,
            limit=limit,
        )
        grouped: dict[str, _ProjectAccumulator] = {}
        for row in rows:
            entry = grouped.get(row.project_id)
            if entry is None:
                entry = _ProjectAccumulator(first_day=row.day_utc, last_day=row.day_utc)
                grouped[row.project_id] = entry
            entry.cost_usd += row.cost_usd
            entry.input_tokens += row.input_tokens
            entry.cached_tokens += row.cached_tokens
            entry.cache_write_tokens += row.cache_write_tokens
            entry.output_tokens += row.output_tokens
            entry.total_tokens += row.total_tokens
            entry.session_days += row.project_sessions
            entry.active_seconds += row.active_seconds
            if row.active_seconds > 0 and (
                entry.active_since is None or row.day_utc < entry.active_since
            ):
                entry.active_since = row.day_utc
            if row.day_utc < entry.first_day:
                entry.first_day = row.day_utc
            if row.day_utc > entry.last_day:
                entry.last_day = row.day_utc

            if _is_activity_only(row):
                continue
            m_entry = entry.models.get(row.model)
            if m_entry is None:
                m_entry = _ModelAccumulator()
                entry.models[row.model] = m_entry
            m_entry.cost_usd += row.cost_usd
            m_entry.input_tokens += row.input_tokens
            m_entry.cached_tokens += row.cached_tokens
            m_entry.cache_write_tokens += row.cache_write_tokens
            m_entry.output_tokens += row.output_tokens
            m_entry.total_tokens += row.total_tokens
            m_entry.session_days += row.sessions

        summaries = [
            ProjectUsageSummary(
                project_id=pid,
                cost_usd=data.cost_usd,
                input_tokens=data.input_tokens,
                cached_tokens=data.cached_tokens,
                cache_write_tokens=data.cache_write_tokens,
                output_tokens=data.output_tokens,
                total_tokens=data.total_tokens,
                session_days=data.session_days,
                active_seconds=data.active_seconds,
                active_since=data.active_since,
                first_day=data.first_day,
                last_day=data.last_day,
                models={
                    model_name: ProjectModelUsage(
                        cost_usd=model_data.cost_usd,
                        input_tokens=model_data.input_tokens,
                        cached_tokens=model_data.cached_tokens,
                        cache_write_tokens=model_data.cache_write_tokens,
                        output_tokens=model_data.output_tokens,
                        total_tokens=model_data.total_tokens,
                        session_days=model_data.session_days,
                    )
                    for model_name, model_data in sorted(data.models.items())
                },
            )
            for pid, data in sorted(grouped.items())
        ]
        return (summaries, truncated)

    # -- lifecycle ------------------------------------------------------

    @staticmethod
    def delete_owner_in_session(session: Session, owner_id: str) -> None:
        """Delete an account's per-project rollup rows inside a revocation transaction."""
        workspace_id = current_workspace_id()
        session.execute(
            delete(SqlUsageProjectDay).where(
                SqlUsageProjectDay.workspace_id == workspace_id,
                SqlUsageProjectDay.owner_id == owner_id,
            )
        )
        session.execute(
            delete(SqlUsageProjectDaySession).where(
                SqlUsageProjectDaySession.workspace_id == workspace_id,
                SqlUsageProjectDaySession.owner_id == owner_id,
            )
        )


__all__ = [
    "ProjectDayUsageRow",
    "ProjectModelUsage",
    "ProjectUsageSummary",
    "UsageProjectRollupStore",
]
