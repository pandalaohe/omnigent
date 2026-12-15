"""Persist and query the task board's per-session activity projection."""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from itertools import batched
from threading import Event
from typing import cast
from uuid import UUID

from sqlalchemy import and_, case, exists, func, literal, or_, select, tuple_, union_all, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import FromClause

from omnigent.db.db_models import (
    SqlAttentionReminder,
    SqlConversation,
    SqlConversationMetadata,
    SqlScheduledTask,
    SqlSessionPermission,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import decode_session_live_status, encode_scheduled_task_state
from omnigent.db.utils import make_named_managed_session_maker, run_write_transaction
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.session_liveness import (
    HOLD_SECONDS,
    MOVING_LIVENESS,
    STUCK_SECONDS,
    WAKE_WINDOW_SECONDS,
    Liveness,
    RunnerLivenessEdge,
    SessionLiveness,
    StoredState,
    derive_liveness,
    stored_state,
)
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

SessionRow = SqlConversationMetadata
_UNCONDITIONAL_CHILD = ("inbox", "parent_wait", "running", "children", "background")


def _earliest(*values: float | None) -> float | None:
    return min((value for value in values if value is not None), default=None)


class SessionLivenessStore:
    def __init__(self, conversations: SqlAlchemyConversationStore) -> None:
        self._conversations = conversations
        engine = conversations._engine
        self._writes = (
            make_named_managed_session_maker(
                engine.execution_options(isolation_level="READ COMMITTED"),
                query_name_prefix="omnigent.session_liveness",
                immediate=True,
            )
            if engine.dialect.name == "mysql"
            else conversations._session_immediate
        )

    @contextmanager
    def _conversation_rows(self, session: Session) -> Iterator[Session]:
        if self._conversations._conv_engine is self._conversations._engine:
            yield session
        else:
            with self._conversations._conv_session("read_liveness_inputs") as ap_session:
                yield ap_session

    def refresh(
        self,
        session_id: str,
        *,
        prompt: str | None = None,
        shells: int | None = None,
        runner_edge: RunnerLivenessEdge | None = None,
        now: float | None = None,
        seed: bool = False,
        propagate: bool = True,
    ) -> bool:
        """Refresh the changed session and the affected ancestry in one transaction.

        Lock each metadata row before reading its children. Concurrent changes
        serialize at the first common ancestor, with locks always leaf to root.
        """
        as_of = time.time() if now is None else now
        workspace = current_workspace_id()
        conv = SqlConversation
        schedule = SqlScheduledTask

        def write(session: Session) -> bool:
            current: str | None = session_id
            while current is not None:
                query = select(SessionRow).where(
                    SessionRow.workspace_id == workspace, SessionRow.id == current
                )
                if session.get_bind().dialect.name != "sqlite":
                    query = query.with_for_update()
                row = session.scalar(query)
                if row is None:
                    return runner_edge is None
                if seed and current == session_id and row.liveness_seeded:
                    return True
                row.liveness_seeded = True
                with self._conversation_rows(session) as ap_session:
                    own = ap_session.execute(
                        select(
                            conv.archived,
                            conv.root_conversation_id,
                            conv.parent_conversation_id,
                            conv.updated_at,
                            conv.agent_id,
                        ).where(conv.workspace_id == workspace, conv.id == current)
                    ).one_or_none()
                    if own is None or own.agent_id is None:
                        return runner_edge is None
                    child_ids = (
                        ap_session.scalars(
                            select(conv.id).where(
                                conv.workspace_id == workspace,
                                conv.parent_conversation_id == current,
                                conv.archived.is_(False),
                                conv.agent_id.is_not(None),
                            )
                        ).all()
                        if not own.archived
                        else []
                    )
                if current == session_id:
                    if prompt is not None:
                        row.liveness_own_prompt = prompt if prompt != "none" else None
                    if shells is not None:
                        row.liveness_shell_count = shells
                    if runner_edge is not None:
                        if runner_edge.stale_before is not None and (
                            not row.liveness_pending_active
                            or max(row.runner_last_seen or 0, row.liveness_pending_connection or 0)
                            >= runner_edge.stale_before
                        ):
                            return False
                        if (
                            row.runner_id != runner_edge.runner_id
                            and runner_edge.stale_before is None
                        ):
                            if not runner_edge.clear:
                                raise ValueError("The session runner changed")
                            return False
                        previous_at = (
                            row.liveness_pending_reported_at
                            if row.liveness_pending_runner == runner_edge.runner_id
                            else None
                        )
                        previous_connection = (
                            (row.liveness_pending_connection or 0.0)
                            if row.liveness_pending_runner == runner_edge.runner_id
                            else 0.0
                        )
                        if runner_edge.clear:
                            if (
                                previous_connection > runner_edge.connection_at
                                or previous_at != runner_edge.reported_at
                            ):
                                return False
                        else:
                            if previous_connection > runner_edge.connection_at:
                                raise ValueError(
                                    "The pending-work report is from a replaced connection"
                                )
                            if (
                                previous_connection == runner_edge.connection_at
                                and previous_at is not None
                                and previous_at >= runner_edge.reported_at
                            ):
                                return False
                        row.liveness_pending_runner = runner_edge.runner_id
                        row.liveness_pending_connection = runner_edge.connection_at
                        row.liveness_pending_reported_at = (
                            2**63 - 1
                            if runner_edge.clear and runner_edge.connection_at
                            else runner_edge.reported_at
                        )
                        row.liveness_pending_busy = runner_edge.busy
                        row.liveness_pending_wake_at = runner_edge.wake_at
                        row.liveness_pending_active = (
                            runner_edge.busy or runner_edge.wake_at is not None
                        )
                bound_report = (
                    row.runner_id is not None and row.liveness_pending_runner == row.runner_id
                )
                child_active = False
                child_wake = None
                child_wake_any = None
                child_idle_until = None
                if child_ids:
                    children = session.execute(
                        select(
                            SessionRow.liveness_state,
                            SessionRow.idle_since,
                            SessionRow.next_wake_at,
                            SessionRow.child_idle_until,
                            SessionRow.child_next_wake_at,
                        ).where(SessionRow.workspace_id == workspace, SessionRow.id.in_(child_ids))
                    )
                    for child in children:
                        if child.liveness_state in _UNCONDITIONAL_CHILD:
                            child_active = True
                            child_wake_any = _earliest(child_wake_any, child.next_wake_at)
                        if child.liveness_state == "idle":
                            if child.idle_since is not None:
                                child_idle_until = max(
                                    child_idle_until or 0, child.idle_since + HOLD_SECONDS
                                )
                            child_wake = _earliest(child_wake, child.next_wake_at)
                        if child.child_idle_until is not None:
                            child_idle_until = max(child_idle_until or 0, child.child_idle_until)
                        child_wake = _earliest(child_wake, child.child_next_wake_at)
                owner = session.scalar(
                    select(func.min(SqlSessionPermission.user_id)).where(
                        SqlSessionPermission.workspace_id == workspace,
                        SqlSessionPermission.conversation_id == own.root_conversation_id,
                        SqlSessionPermission.level == LEVEL_OWNER,
                    )
                )
                next_wake = (
                    session.scalar(
                        select(func.min(schedule.next_run_at)).where(
                            schedule.workspace_id == workspace,
                            schedule.session_id == current,
                            schedule.state == encode_scheduled_task_state("active"),
                        )
                    )
                    if not own.archived
                    else None
                )
                reminder_wake = (
                    session.scalar(
                        select(func.min(SqlAttentionReminder.next_due_at)).where(
                            SqlAttentionReminder.workspace_id == workspace,
                            SqlAttentionReminder.owner_id == (owner or RESERVED_USER_LOCAL),
                            SqlAttentionReminder.target.in_(
                                (
                                    f"session:{current}",
                                    f"session:{UUID(current)}",
                                    f"session:conv_{current}",
                                )
                            ),
                            SqlAttentionReminder.active.is_(True),
                            SqlAttentionReminder.condition_kind.is_(None),
                        )
                    )
                    if not own.archived
                    else None
                )
                state = stored_state(
                    archived=own.archived,
                    inbox=row.liveness_own_prompt == "inbox",
                    parent_wait=row.liveness_own_prompt == "parent_wait",
                    turn=decode_session_live_status(row.live_status) if row.live_status else None,
                    child_active=child_active,
                    background=bool(
                        row.liveness_shell_count
                        or row.background_work_running
                        or (bound_report and row.liveness_pending_busy)
                    ),
                )
                values = {
                    "liveness_state": state,
                    "liveness_root_id": own.root_conversation_id,
                    "liveness_owner_id": owner or RESERVED_USER_LOCAL,
                    "liveness_archived": own.archived,
                    "liveness_last_activity": own.updated_at,
                    "idle_since": (
                        (
                            row.idle_since
                            if row.idle_since is not None
                            else own.updated_at
                            if seed
                            else as_of
                        )
                        if state == "idle"
                        else None
                    ),
                    "next_wake_at": (
                        _earliest(
                            next_wake,
                            reminder_wake,
                            row.liveness_pending_wake_at if bound_report else None,
                            child_wake,
                            child_wake_any,
                        )
                        if not own.archived
                        else None
                    ),
                    "child_idle_until": child_idle_until,
                    "child_next_wake_at": child_wake,
                }
                changed = {
                    key: value for key, value in values.items() if getattr(row, key) != value
                }
                if not changed:
                    break
                for key, value in changed.items():
                    setattr(row, key, value)
                if not propagate or changed.keys() == {"liveness_last_activity"}:
                    break
                session.flush()
                current = own.parent_conversation_id
            return True

        return run_write_transaction(self._writes, "refresh_session_liveness", write)

    def clear_runner_reports(
        self, runner_id: str, connection_at: float, *, reconnect: bool
    ) -> None:
        """Remove outstanding reports for a departed or replaced tunnel."""
        last_id = None
        while True:
            connection = SessionRow.liveness_pending_connection
            query = select(
                SessionRow.id, SessionRow.liveness_pending_reported_at, connection
            ).where(
                SessionRow.workspace_id == current_workspace_id(),
                SessionRow.runner_id == runner_id,
                SessionRow.liveness_pending_runner == runner_id,
                connection < connection_at if reconnect else connection <= connection_at,
                SessionRow.liveness_pending_active.is_(True),
            )
            if last_id is not None:
                query = query.where(SessionRow.id > last_id)
            with self._conversations._session("departed_runner_reports") as session:
                rows = session.execute(query.order_by(SessionRow.id).limit(100)).all()
            if not rows:
                return
            for session_id, reported_at, previous_connection in rows:
                self.refresh(
                    session_id,
                    runner_edge=RunnerLivenessEdge(
                        runner_id,
                        reported_at,
                        clear=True,
                        connection_at=previous_connection,
                    ),
                )
            last_id = rows[-1][0]

    def expire_runner_reports(self, *, now: float | None = None) -> int:
        """Reconcile one indexed batch after runner heartbeats expire."""
        as_of = time.time() if now is None else now
        stale_before = int(as_of) - RUNNER_LIVENESS_TTL_S
        last_seen = SessionRow.runner_last_seen
        connection = SessionRow.liveness_pending_connection
        query = (
            select(
                SessionRow.workspace_id,
                SessionRow.id,
                SessionRow.liveness_pending_runner,
                SessionRow.liveness_pending_reported_at,
                connection,
            )
            .where(
                SessionRow.liveness_pending_active.is_(True),
                or_(last_seen.is_(None), last_seen < stale_before),
                connection > 0,
                connection < stale_before,
            )
            .order_by(last_seen, SessionRow.workspace_id, SessionRow.id)
            .limit(100)
        )
        with self._conversations._session("expired_runner_reports") as session:
            reports = session.execute(query).all()
        cleared = 0
        for workspace, session_id, runner_id, reported_at, connection_at in reports:
            with workspace_scope(workspace):
                cleared += self.refresh(
                    session_id,
                    now=as_of,
                    runner_edge=RunnerLivenessEdge(
                        runner_id,
                        reported_at,
                        clear=True,
                        connection_at=connection_at,
                        stale_before=stale_before,
                    ),
                )
        return cleared

    def _seed_archived_rows(self, archived: FromClause) -> None:
        grants = SqlSessionPermission
        owner = (
            select(func.min(grants.user_id))
            .where(
                grants.workspace_id == archived.c.workspace_id,
                grants.conversation_id == archived.c.root_conversation_id,
                grants.level == LEVEL_OWNER,
            )
            .correlate(archived)
            .scalar_subquery()
        )
        statement = (
            update(SessionRow)
            .where(
                SessionRow.liveness_seeded.is_(False),
                SessionRow.workspace_id == archived.c.workspace_id,
                SessionRow.id == archived.c.id,
            )
            .values(
                liveness_seeded=True,
                liveness_archived=True,
                liveness_state="archived",
                liveness_root_id=archived.c.root_conversation_id,
                liveness_owner_id=func.coalesce(owner, RESERVED_USER_LOCAL),
                liveness_last_activity=archived.c.updated_at,
                idle_since=None,
                next_wake_at=None,
                child_idle_until=None,
                child_next_wake_at=None,
            )
            .execution_options(synchronize_session=False)
        )

        def write(session: Session) -> None:
            session.execute(statement)

        run_write_transaction(self._writes, "seed_archived_session_liveness", write)

    def seed_existing_sessions(self, *, stop: Event | None = None) -> None:
        """Finish initializing upgraded rows, including split session databases."""
        conv = SqlConversation
        archived = select(
            conv.workspace_id, conv.id, conv.root_conversation_id, conv.updated_at
        ).where(conv.archived.is_(True), conv.agent_id.is_not(None))
        split = self._conversations._conv_engine is not self._conversations._engine
        mysql = self._writes.engine.dialect.name == "mysql"

        def source_id(value: str):
            # MySQL interprets bare UNION parameters as text. Decode the UUID
            # in SQL so the derived columns stay binary.
            return func.unhex(value) if mysql else literal(value, conv.id.type)

        if stop is not None and stop.is_set():
            return
        if not split:
            self._seed_archived_rows(archived.subquery())

        while stop is None or not stop.is_set():
            with self._conversations._session("unseeded_liveness_sessions") as session:
                pending = session.execute(
                    select(SessionRow.workspace_id, SessionRow.id)
                    .where(SessionRow.liveness_seeded.is_(False))
                    .order_by(SessionRow.workspace_id, SessionRow.id)
                    .limit(100)
                ).all()
            if not pending:
                return
            archived_keys = set()
            if split:
                # The two planes cannot join across engines. Transfer only the
                # archived inputs for this bounded metadata batch.
                with self._conversations._conv_session("unseeded_archived_sessions") as session:
                    archived_rows = session.execute(
                        archived.where(tuple_(conv.workspace_id, conv.id).in_(pending))
                    ).all()
                if archived_rows:
                    archived_keys = {(row.workspace_id, row.id) for row in archived_rows}
                    sources = [
                        select(
                            literal(row.workspace_id, conv.workspace_id.type).label(
                                "workspace_id"
                            ),
                            source_id(row.id).label("id"),
                            source_id(row.root_conversation_id).label("root_conversation_id"),
                            literal(row.updated_at, conv.updated_at.type).label("updated_at"),
                        )
                        for row in archived_rows
                    ]
                    self._seed_archived_rows(union_all(*sources).subquery())
            for workspace, session_id in pending:
                if stop is not None and stop.is_set():
                    return
                if (workspace, session_id) in archived_keys:
                    continue
                with workspace_scope(workspace):
                    self.refresh(session_id, seed=True)

    @staticmethod
    def _owner_scope(owner: str):
        scope = [
            SessionRow.workspace_id == current_workspace_id(),
            SessionRow.liveness_owner_id == owner,
        ]
        if owner != RESERVED_USER_LOCAL:
            # The index narrows the candidates. A revoked grant takes effect
            # immediately, even if no other status edge has reached this row.
            scope.append(
                exists().where(
                    SqlSessionPermission.workspace_id == SessionRow.workspace_id,
                    SqlSessionPermission.conversation_id == SessionRow.liveness_root_id,
                    SqlSessionPermission.user_id == owner,
                    SqlSessionPermission.level == LEVEL_OWNER,
                )
            )
        return scope

    @classmethod
    def _scope(cls, owner: str, online_hosts: Collection[str]):
        return [
            *cls._owner_scope(owner),
            SessionRow.liveness_archived.is_(False),
            or_(SessionRow.host_id.is_(None), SessionRow.host_id.in_(online_hosts)),
        ]

    @staticmethod
    def _no_moving_child(now: float):
        return and_(
            or_(SessionRow.child_idle_until.is_(None), SessionRow.child_idle_until <= now),
            or_(
                SessionRow.child_next_wake_at.is_(None),
                SessionRow.child_next_wake_at > now + WAKE_WINDOW_SECONDS,
            ),
        )

    @staticmethod
    def _stopped_idle(now: float):
        return and_(
            SessionRow.liveness_state == "idle",
            SessionRow.idle_since <= now - HOLD_SECONDS,
            or_(
                SessionRow.next_wake_at.is_(None),
                SessionRow.next_wake_at > now + WAKE_WINDOW_SECONDS,
            ),
        )

    def stopped_ids(
        self,
        owner: str,
        online_hosts: Collection[str],
        *,
        now: float,
        limit: int,
        cursor: tuple[float, str] | None = None,
    ) -> list[tuple[str, float]]:
        # Two ordered index ranges avoid sorting the owner's entire stopped
        # population on a COALESCE across idle and failed timestamps.
        scope = [*self._scope(owner, online_hosts), self._no_moving_child(now)]
        with self._conversations._session("list_stopped_sessions") as session:
            rows = []
            for stopped_at, state_filter in (
                (SessionRow.idle_since, self._stopped_idle(now)),
                (SessionRow.liveness_last_activity, SessionRow.liveness_state == "failed"),
            ):
                query = select(SessionRow.id, stopped_at).where(*scope, state_filter)
                if cursor is not None:
                    timestamp, session_id = cursor
                    query = query.where(
                        or_(
                            stopped_at > timestamp,
                            and_(stopped_at == timestamp, SessionRow.id > session_id),
                        )
                    )
                rows.extend(
                    (str(session_id), float(at))
                    for session_id, at in session.execute(
                        query.order_by(stopped_at, SessionRow.id).limit(limit)
                    )
                )
        return sorted(rows, key=lambda row: (row[1], row[0]))[:limit]

    @staticmethod
    def _normalize_session_ids(ids: Collection[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in ids:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip().removeprefix("session:").removeprefix("conv_")
            if not cleaned:
                continue
            try:
                norm = UUID(cleaned).hex
            except ValueError:
                continue
            if norm not in seen:
                seen.add(norm)
                normalized.append(norm)
        return normalized

    def blocked_on_for_sessions(self, owner: str, ids: Collection[str]) -> dict[str, str]:
        """Return non-empty ``blocked_on`` strings keyed by normalized session id."""
        normalized = self._normalize_session_ids(ids)
        if not normalized:
            return {}
        blocked: dict[str, str] = {}
        with self._conversations._session("read_sessions_blocked_on") as session:
            for chunk in batched(normalized, 250):
                rows = session.execute(
                    select(SessionRow.id, SessionRow.blocked_on).where(
                        *self._owner_scope(owner),
                        SessionRow.liveness_archived.is_(False),
                        SessionRow.id.in_(chunk),
                        SessionRow.blocked_on.is_not(None),
                        SessionRow.blocked_on != "",
                    )
                ).all()
                for sid, reason in rows:
                    if isinstance(reason, str) and reason.strip():
                        blocked[str(sid)] = reason.strip()
        return blocked

    def children_liveness_for_parents(
        self,
        owner: str,
        parent_ids: Collection[str],
        online_hosts: Collection[str],
        *,
        now: float,
    ) -> dict[str, dict[str, SessionLiveness]]:
        """Return derived liveness for active non-archived children of *parent_ids*."""
        normalized = self._normalize_session_ids(parent_ids)
        if not normalized:
            return {}
        workspace = current_workspace_id()
        conv = SqlConversation
        child_to_parent: dict[str, str] = {}
        with self._conversations._conv_session("read_child_sessions_for_parents") as ap_session:
            for chunk in batched(normalized, 250):
                rows = ap_session.execute(
                    select(conv.id, conv.parent_conversation_id).where(
                        conv.workspace_id == workspace,
                        conv.parent_conversation_id.in_(chunk),
                        conv.archived.is_(False),
                        conv.agent_id.is_not(None),
                    )
                ).all()
                for child_id, parent_id in rows:
                    if child_id and parent_id:
                        child_to_parent[str(child_id)] = str(parent_id)
        if not child_to_parent:
            return {}
        states = self.get_many(owner, child_to_parent.keys(), online_hosts, now=now)
        by_parent: dict[str, dict[str, SessionLiveness]] = defaultdict(dict)
        for child_id, liveness in states.items():
            parent_id = child_to_parent.get(child_id)
            if parent_id is not None:
                by_parent[parent_id][child_id] = liveness
        return dict(by_parent)

    def active_children_for_parents(
        self,
        owner: str,
        parent_ids: Collection[str],
        online_hosts: Collection[str],
        *,
        now: float,
    ) -> set[str]:
        """Return normalized parent session ids that currently have a moving child session."""
        by_parent = self.children_liveness_for_parents(owner, parent_ids, online_hosts, now=now)
        return {
            parent_id
            for parent_id, children in by_parent.items()
            if any(state in {"running", "background"} for state in children.values())
        }

    def overview(self, owner: str, online_hosts: Collection[str], *, now: float) -> dict:
        state = SessionRow.liveness_state
        bucket = case(
            (state.in_(("inbox", "parent_wait", "running", "children")), state),
            (~self._no_moving_child(now), "children"),
            (state != "idle", state),
            (SessionRow.next_wake_at <= now + WAKE_WINDOW_SECONDS, "timer"),
            (self._stopped_idle(now), "stopped"),
            else_="settling",
        ).label("liveness")
        activity = SessionRow.liveness_last_activity
        if self._conversations._conv_engine is self._conversations._engine:
            activity = (
                select(SqlConversation.updated_at)
                .where(
                    SqlConversation.workspace_id == SessionRow.workspace_id,
                    SqlConversation.id == SessionRow.id,
                )
                .scalar_subquery()
            )
        # MySQL and CockroachDB sum integers as DECIMAL; a conditional COUNT stays an int.
        stuck = func.count(
            case(
                (
                    and_(
                        state == "running",
                        activity <= now - STUCK_SECONDS,
                    ),
                    1,
                ),
            )
        )
        with self._conversations._session("count_session_liveness") as session:
            rows = session.execute(
                select(SessionRow.project_id, bucket, func.count(), stuck)
                .where(*self._scope(owner, online_hosts))
                .group_by(SessionRow.project_id, bucket)
            ).all()
        counts: Counter[str] = Counter()
        by_project: dict[str | None, Counter[str]] = defaultdict(Counter)
        for project, liveness, count, stuck_count in rows:
            counts[liveness] += count
            counts["stuck"] += stuck_count
            if liveness in MOVING_LIVENESS:
                by_project[project]["moving"] += count
            elif liveness in ("stopped", "failed"):
                by_project[project]["stopped"] += count
        return {
            "stopped": counts["stopped"] + counts["failed"],
            "failed": counts["failed"],
            "moving": {
                "running": sum(
                    counts[key] for key in ("running", "children", "settling", "parent_wait")
                ),
                "background": counts["background"],
                "timer": counts["timer"],
                "stuck": counts["stuck"],
            },
            "by_project": [
                {"project": project, "stopped": counts["stopped"], "moving": counts["moving"]}
                for project, counts in sorted(by_project.items(), key=lambda item: item[0] or "")
            ],
        }

    def get_many(
        self, owner: str, ids: Collection[str], online_hosts: Collection[str], *, now: float
    ) -> dict[str, SessionLiveness]:
        if not ids:
            return {}
        states = {}
        with self._conversations._session("read_session_liveness") as session:
            for batch in batched(sorted(ids), 500):
                rows = session.execute(
                    select(
                        SessionRow.id,
                        SessionRow.host_id,
                        SessionRow.liveness_state,
                        SessionRow.idle_since,
                        SessionRow.next_wake_at,
                        SessionRow.child_idle_until,
                        SessionRow.child_next_wake_at,
                    ).where(
                        *self._owner_scope(owner),
                        SessionRow.id.in_(batch),
                        SessionRow.liveness_state.is_not(None),
                    )
                )
                for row in rows:
                    states[row.id] = derive_liveness(
                        Liveness(
                            cast(StoredState, row.liveness_state),
                            row.idle_since,
                            row.next_wake_at,
                            row.child_idle_until,
                            row.child_next_wake_at,
                        ),
                        now=now,
                        online=row.host_id is None or row.host_id in online_hosts,
                    )
        return states
