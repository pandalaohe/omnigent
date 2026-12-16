"""Persist and query the task board's per-session activity projection."""

from __future__ import annotations

import logging
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from itertools import batched
from threading import Event
from typing import cast
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    case,
    exists,
    func,
    literal,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import FromClause

from omnigent._wrapper_labels import ACP_SUBAGENT_ID_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.db.db_models import (
    SqlAttentionReminder,
    SqlConversation,
    SqlConversationLabel,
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
    KEEP_WARM_LABEL_KEY,
    MOVING_LIVENESS,
    STUCK_SECONDS,
    WAKE_WINDOW_SECONDS,
    Liveness,
    RunnerLivenessEdge,
    SessionLiveness,
    StoredState,
    derive_liveness,
    is_keep_warm_label_active,
    stored_state,
)
from omnigent.stores.conversation_store import (
    OPEN_USER_TERMINALS_GEN_LABEL_KEY,
    OPEN_USER_TERMINALS_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SIDE_CHAT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    ConversationStore,
    LabelGroupChange,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)
SessionRow = SqlConversationMetadata
_UNCONDITIONAL_CHILD = ("inbox", "parent_wait", "running", "children", "background")
_MAX_PENDING_REPORTED_AT = 2**63 - 1


def _parse_terminal_generation(raw: str | None) -> tuple[str, float, int] | None:
    if not raw:
        return None
    parts = raw.rsplit("|", 2)
    if len(parts) != 3:
        return None
    runner_id, conn_text, rep_text = parts
    try:
        return runner_id, float(conn_text), int(rep_text)
    except ValueError:
        return None


def sync_user_terminals_label(
    conversations: ConversationStore,
    session_id: str,
    *,
    runner_id: str,
    connection_at: float,
    reported_at: int,
    user_terminals: int,
) -> None:
    """Persist ``omnigent.open_user_terminals`` under the lock with generation fencing."""
    new_gen = f"{runner_id}|{connection_at!r}|{reported_at}"

    def change(current: dict[str, str]) -> LabelGroupChange:
        cur = _parse_terminal_generation(current.get(OPEN_USER_TERMINALS_GEN_LABEL_KEY))
        if cur is not None:
            cur_runner, cur_conn, cur_rep = cur
            if cur_runner == runner_id and (
                cur_conn > connection_at or (cur_conn == connection_at and cur_rep > reported_at)
            ):
                return LabelGroupChange({}, set())
        if (
            user_terminals == 0
            and not current.get(OPEN_USER_TERMINALS_LABEL_KEY)
            and not current.get(OPEN_USER_TERMINALS_GEN_LABEL_KEY)
        ):
            return LabelGroupChange({}, set())
        return LabelGroupChange(
            {
                OPEN_USER_TERMINALS_LABEL_KEY: str(user_terminals) if user_terminals > 0 else "",
                OPEN_USER_TERMINALS_GEN_LABEL_KEY: new_gen,
            },
            set(),
        )

    conversations.mutate_label_group(session_id, OPEN_USER_TERMINALS_LABEL_KEY, change)


def clear_user_terminals_label(
    conversations: ConversationStore,
    session_id: str,
    *,
    runner_id: str,
    connection_at: float,
    reconnect: bool,
) -> None:
    """Clear ``omnigent.open_user_terminals`` under the lock only if its generation matches."""

    def change(current: dict[str, str]) -> LabelGroupChange:
        if not current.get(OPEN_USER_TERMINALS_LABEL_KEY) and not current.get(
            OPEN_USER_TERMINALS_GEN_LABEL_KEY
        ):
            return LabelGroupChange({}, set())
        cur = _parse_terminal_generation(current.get(OPEN_USER_TERMINALS_GEN_LABEL_KEY))
        if cur is not None:
            cur_runner, cur_conn, _ = cur
            if cur_runner != runner_id:
                return LabelGroupChange({}, set())
            if reconnect and not (cur_conn < connection_at):
                return LabelGroupChange({}, set())
            if not reconnect and not (cur_conn <= connection_at):
                return LabelGroupChange({}, set())
        tombstone_conn = cur[1] if cur is not None else (0.0 if reconnect else connection_at)
        tombstone_gen = (
            f"{runner_id}|{tombstone_conn!r}|{_MAX_PENDING_REPORTED_AT}" if tombstone_conn else ""
        )
        return LabelGroupChange(
            {
                OPEN_USER_TERMINALS_LABEL_KEY: "",
                OPEN_USER_TERMINALS_GEN_LABEL_KEY: tombstone_gen,
            },
            set(),
        )

    conversations.mutate_label_group(session_id, OPEN_USER_TERMINALS_LABEL_KEY, change)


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

        cascade_root: list[tuple[str, bool]] = []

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
                    root_archived = False
                    if not own.archived and own.root_conversation_id != current:
                        root_archived = bool(
                            ap_session.scalar(
                                select(conv.archived).where(
                                    conv.workspace_id == workspace,
                                    conv.id == own.root_conversation_id,
                                )
                            )
                        )
                    effective_archived = bool(own.archived or root_archived)
                    child_ids = (
                        ap_session.scalars(
                            select(conv.id).where(
                                conv.workspace_id == workspace,
                                conv.parent_conversation_id == current,
                                conv.archived.is_(False),
                                conv.agent_id.is_not(None),
                            )
                        ).all()
                        if not effective_archived
                        else []
                    )
                    keep_warm_raw: str | None = None
                    if not effective_archived:
                        keep_warm_raw = ap_session.scalar(
                            select(SqlConversationLabel.value).where(
                                SqlConversationLabel.workspace_id == workspace,
                                SqlConversationLabel.conversation_id == current,
                                SqlConversationLabel.key == KEEP_WARM_LABEL_KEY,
                            )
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
                            runner_edge.busy
                            or runner_edge.wake_at is not None
                            or runner_edge.has_user_terminals
                        )
                bound_report = (
                    row.runner_id is not None and row.liveness_pending_runner == row.runner_id
                )
                child_active = False
                child_wake = None
                child_wake_any = None
                child_idle_until = None
                has_stale_archived_child = False
                if child_ids:
                    children = session.execute(
                        select(
                            SessionRow.liveness_state,
                            SessionRow.liveness_archived,
                            SessionRow.idle_since,
                            SessionRow.next_wake_at,
                            SessionRow.child_idle_until,
                            SessionRow.child_next_wake_at,
                        ).where(SessionRow.workspace_id == workspace, SessionRow.id.in_(child_ids))
                    )
                    for child in children:
                        if child.liveness_state == "archived" or child.liveness_archived:
                            has_stale_archived_child = True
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
                    if not effective_archived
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
                    if not effective_archived
                    else None
                )
                turn_status = (
                    decode_session_live_status(row.live_status) if row.live_status else None
                )
                background = bool(
                    row.liveness_shell_count
                    or row.background_work_running
                    or (bound_report and row.liveness_pending_busy)
                )
                keep_warm = (
                    not effective_archived
                    and row.liveness_own_prompt not in ("inbox", "parent_wait")
                    and turn_status not in ("running", "waiting", "failed")
                    and not child_active
                    and not background
                    and is_keep_warm_label_active(keep_warm_raw)
                )
                state = stored_state(
                    archived=effective_archived,
                    inbox=row.liveness_own_prompt == "inbox",
                    parent_wait=row.liveness_own_prompt == "parent_wait",
                    turn=turn_status,
                    child_active=child_active,
                    background=background,
                    keep_warm=keep_warm,
                )
                values = {
                    "liveness_state": state,
                    "liveness_root_id": own.root_conversation_id,
                    "liveness_owner_id": owner or RESERVED_USER_LOCAL,
                    "liveness_archived": effective_archived,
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
                        if not effective_archived
                        else None
                    ),
                    "child_idle_until": child_idle_until,
                    "child_next_wake_at": child_wake,
                }
                changed = {
                    key: value for key, value in values.items() if getattr(row, key) != value
                }
                for key, value in changed.items():
                    setattr(row, key, value)
                if (
                    current == session_id
                    and own.root_conversation_id == current
                    and (
                        effective_archived
                        or "liveness_archived" in changed
                        or (not effective_archived and has_stale_archived_child)
                    )
                ):
                    cascade_root[:] = [(current, effective_archived)]
                if not changed:
                    break
                if not propagate or changed.keys() == {"liveness_last_activity"}:
                    break
                session.flush()
                current = own.parent_conversation_id
            return True

        committed = run_write_transaction(self._writes, "refresh_session_liveness", write)
        if committed and cascade_root:
            root_id, target_archived = cascade_root[0]
            with self._conversations._conv_session("list_root_descendants_liveness") as ap_session:
                descendant_rows = ap_session.execute(
                    select(conv.id, conv.parent_conversation_id)
                    .where(
                        conv.workspace_id == workspace,
                        conv.root_conversation_id == root_id,
                        conv.id != root_id,
                        conv.agent_id.is_not(None),
                    )
                    .order_by(conv.id)
                ).all()
            descendant_ids = [str(row.id) for row in descendant_rows]
            parent_by_id = {
                str(row.id): (
                    str(row.parent_conversation_id)
                    if row.parent_conversation_id is not None
                    else None
                )
                for row in descendant_rows
            }
            stale_ids: list[str] = []
            for chunk in batched(descendant_ids, 200):
                with self._conversations._session("check_descendants_liveness") as session:
                    stale_ids.extend(
                        str(sid)
                        for sid in session.scalars(
                            select(SessionRow.id)
                            .where(
                                SessionRow.workspace_id == workspace,
                                SessionRow.id.in_(chunk),
                                or_(
                                    SessionRow.liveness_archived.is_not(target_archived),
                                    SessionRow.liveness_seeded.is_(False),
                                ),
                            )
                            .order_by(SessionRow.id)
                        ).all()
                    )
            stale_set = set(stale_ids)
            if target_archived:
                for did in sorted(stale_set):
                    # Each descendant locks only its own row (propagate=False, leaf-only) after
                    # the root lock is released, avoiding root-to-leaf lock-order inversions.
                    self.refresh(did, now=as_of, propagate=False)
            elif stale_set:
                # Reconcile descendants bottom-up so restored active children/grandchildren
                # feed into their parent rollups, then recompute root_id once at the end.
                children_by_parent: dict[str, list[str]] = defaultdict(list)
                for did, pid in parent_by_id.items():
                    if pid is not None:
                        children_by_parent[pid].append(did)
                depth: dict[str, int] = {}
                frontier: list[tuple[str, int]] = [(root_id, 0)]
                visited = {root_id}
                while frontier:
                    next_frontier: list[tuple[str, int]] = []
                    for node_id, d in frontier:
                        for child_id in children_by_parent.get(node_id, ()):
                            if child_id not in visited:
                                visited.add(child_id)
                                depth[child_id] = d + 1
                                next_frontier.append((child_id, d + 1))
                    frontier = next_frontier
                to_refresh = set(stale_set)
                for did in stale_set:
                    ancestor = parent_by_id.get(did)
                    while (
                        ancestor is not None and ancestor != root_id and ancestor not in to_refresh
                    ):
                        to_refresh.add(ancestor)
                        ancestor = parent_by_id.get(ancestor)
                for did in sorted(to_refresh, key=lambda sid: (-depth.get(sid, 1), sid)):
                    self.refresh(did, now=as_of, propagate=False)
                self.refresh(root_id, now=as_of, propagate=False)
        return committed

    def pending_report_matches(
        self,
        session_id: str,
        runner_id: str,
        connection_at: float,
        reported_at: int,
    ) -> bool:
        """Return True when the persisted pending-work generation matches this report."""
        with self._conversations._session("check_pending_work_generation") as session:
            row = session.execute(
                select(
                    SessionRow.runner_id,
                    SessionRow.liveness_pending_runner,
                    SessionRow.liveness_pending_connection,
                    SessionRow.liveness_pending_reported_at,
                ).where(
                    SessionRow.workspace_id == current_workspace_id(),
                    SessionRow.id == session_id,
                )
            ).one_or_none()
        if row is None:
            return False
        return (
            row.runner_id == runner_id
            and row.liveness_pending_runner == runner_id
            and (row.liveness_pending_connection or 0.0) == connection_at
            and row.liveness_pending_reported_at == reported_at
        )

    def clear_runner_reports(
        self, runner_id: str, connection_at: float, *, reconnect: bool
    ) -> list[str]:
        """Remove outstanding reports for a departed or replaced tunnel and return cleared IDs."""
        cleared_ids: list[str] = []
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
                return cleared_ids
            for session_id, reported_at, previous_connection in rows:
                try:
                    clear_user_terminals_label(
                        self._conversations,
                        str(session_id),
                        runner_id=runner_id,
                        connection_at=connection_at,
                        reconnect=reconnect,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to clear open user terminals label for runner %s session %s",
                        runner_id,
                        session_id,
                        exc_info=True,
                    )
                    continue
                if self.refresh(
                    session_id,
                    runner_edge=RunnerLivenessEdge(
                        runner_id,
                        reported_at,
                        clear=True,
                        connection_at=previous_connection,
                    ),
                ):
                    cleared_ids.append(str(session_id))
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
                SessionRow.runner_id,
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
        for workspace, session_id, row_runner_id, runner_id, reported_at, connection_at in reports:
            with workspace_scope(workspace):
                if runner_id is not None and row_runner_id == runner_id:
                    try:
                        clear_user_terminals_label(
                            self._conversations,
                            str(session_id),
                            runner_id=runner_id,
                            connection_at=connection_at,
                            reconnect=False,
                        )
                    except Exception:
                        _logger.warning(
                            "Failed to clear expired user terminals for runner %s session %s",
                            runner_id,
                            session_id,
                            exc_info=True,
                        )
                        continue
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

    def _seed_archived_rows(self, archived: FromClause, *, only_unseeded: bool = False) -> None:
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
        seeded_filter = (
            SessionRow.liveness_seeded.is_(False)
            if only_unseeded
            else or_(
                SessionRow.liveness_seeded.is_(False),
                SessionRow.liveness_archived.is_(False),
            )
        )
        statement = (
            update(SessionRow)
            .where(
                seeded_filter,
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
        root_conv = aliased(conv)
        archived = (
            select(conv.workspace_id, conv.id, conv.root_conversation_id, conv.updated_at)
            .outerjoin(
                root_conv,
                and_(
                    root_conv.workspace_id == conv.workspace_id,
                    root_conv.id == conv.root_conversation_id,
                ),
            )
            .where(
                conv.agent_id.is_not(None),
                or_(conv.archived.is_(True), root_conv.archived.is_(True)),
            )
        )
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
                break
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
                    self._seed_archived_rows(union_all(*sources).subquery(), only_unseeded=True)
            for workspace, session_id in pending:
                if stop is not None and stop.is_set():
                    return
                if (workspace, session_id) in archived_keys:
                    continue
                with workspace_scope(workspace):
                    self.refresh(session_id, seed=True)

        if split:
            # Also repair already-seeded sessions (e.g. from earlier slices) whose own or root
            # row is archived in the split AP database, rechecking under SessionRow lock.
            last_workspace: int | None = None
            last_id: str | None = None
            while stop is None or not stop.is_set():
                reconcile_query = (
                    select(SessionRow.workspace_id, SessionRow.id)
                    .where(
                        SessionRow.liveness_seeded.is_(True),
                        SessionRow.liveness_archived.is_(False),
                    )
                    .order_by(SessionRow.workspace_id, SessionRow.id)
                    .limit(200)
                )
                if last_workspace is not None and last_id is not None:
                    reconcile_query = reconcile_query.where(
                        or_(
                            SessionRow.workspace_id > last_workspace,
                            and_(
                                SessionRow.workspace_id == last_workspace,
                                SessionRow.id > last_id,
                            ),
                        )
                    )
                with self._conversations._session("seeded_descendants_liveness_check") as session:
                    batch = session.execute(reconcile_query).all()
                if not batch:
                    break
                last_workspace = int(batch[-1].workspace_id)
                last_id = str(batch[-1].id)
                batch_keys = [(int(row.workspace_id), str(row.id)) for row in batch]
                with self._conversations._conv_session("seeded_archived_sessions") as ap_session:
                    archived_rows = ap_session.execute(
                        archived.where(tuple_(conv.workspace_id, conv.id).in_(batch_keys))
                    ).all()
                for row in archived_rows:
                    if stop is not None and stop.is_set():
                        return
                    with workspace_scope(row.workspace_id):
                        self.refresh(row.id, propagate=False)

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

    @staticmethod
    def _single_db_candidate_filters(
        *, top_level_only: bool, exclude_mirrors: bool
    ) -> list[ColumnElement[bool]]:
        filters: list[ColumnElement[bool]] = []
        if exclude_mirrors:
            filters.append(SessionRow.side_chat_parent_id.is_(None))
            filters.append(
                ~exists().where(
                    SqlConversation.workspace_id == SessionRow.workspace_id,
                    SqlConversation.id == SessionRow.liveness_root_id,
                    SqlConversation.archived.is_(True),
                )
            )
            filters.append(
                ~exists().where(
                    SqlConversationLabel.workspace_id == SessionRow.workspace_id,
                    SqlConversationLabel.conversation_id == SessionRow.id,
                    or_(
                        and_(
                            SqlConversationLabel.key == SIDE_CHAT_LABEL_KEY,
                            SqlConversationLabel.value == "1",
                        ),
                        and_(
                            SqlConversationLabel.key == ACP_SUBAGENT_ID_LABEL_KEY,
                            SqlConversationLabel.value != "",
                        ),
                        and_(
                            SqlConversationLabel.key == WRAPPER_LABEL_KEY,
                            SqlConversationLabel.value.like("%-subagent"),
                        ),
                        and_(
                            SqlConversationLabel.key == SUCCEEDED_BY_LABEL_KEY,
                            SqlConversationLabel.value != "",
                        ),
                    ),
                )
            )
        if top_level_only:
            filters.append(SessionRow.liveness_root_id == SessionRow.id)
            filters.append(
                exists().where(
                    SqlConversation.workspace_id == SessionRow.workspace_id,
                    SqlConversation.id == SessionRow.id,
                    SqlConversation.parent_conversation_id.is_(None),
                    SqlConversation.root_conversation_id == SqlConversation.id,
                )
            )
        return filters

    def _filter_split_candidates(
        self,
        ids: list[str],
        *,
        top_level_only: bool,
        exclude_mirrors: bool,
        require_user_terminals: bool = False,
    ) -> tuple[set[str], set[str]]:
        """Filter candidate IDs in split-DB deployments without cross-engine joins.

        Returns ``(accepted_ids, user_terminal_ids)`` for *ids*.
        """
        if not ids:
            return set(), set()
        workspace = current_workspace_id()
        accepted: set[str] = set()
        side_chat_ids: set[str] = set()
        meta_root_by_id: dict[str, str | None] = {}
        if exclude_mirrors or top_level_only:
            with self._conversations._session("filter_liveness_side_chats") as meta_session:
                meta_rows = meta_session.execute(
                    select(
                        SessionRow.id,
                        SessionRow.side_chat_parent_id,
                        SessionRow.liveness_root_id,
                    ).where(
                        SessionRow.workspace_id == workspace,
                        SessionRow.id.in_(ids),
                    )
                ).all()
            for meta_row in meta_rows:
                msid = str(meta_row.id)
                if meta_row.side_chat_parent_id is not None:
                    side_chat_ids.add(msid)
                meta_root_by_id[msid] = (
                    str(meta_row.liveness_root_id)
                    if meta_row.liveness_root_id is not None
                    else None
                )
        with self._conversations._conv_session("filter_liveness_candidates") as ap_session:
            convs = ap_session.execute(
                select(
                    SqlConversation.id,
                    SqlConversation.root_conversation_id,
                    SqlConversation.parent_conversation_id,
                    SqlConversation.archived,
                ).where(SqlConversation.workspace_id == workspace, SqlConversation.id.in_(ids))
            ).all()
            conv_by_id = {str(row.id): row for row in convs}
            root_ids = {
                str(row.root_conversation_id)
                for row in convs
                if row.root_conversation_id is not None and not row.archived
            }
            archived_roots: set[str] = set()
            if exclude_mirrors and root_ids:
                archived_roots = {
                    str(rid)
                    for rid in ap_session.scalars(
                        select(SqlConversation.id).where(
                            SqlConversation.workspace_id == workspace,
                            SqlConversation.id.in_(root_ids),
                            SqlConversation.archived.is_(True),
                        )
                    )
                }
            noise_keys = (
                SIDE_CHAT_LABEL_KEY,
                ACP_SUBAGENT_ID_LABEL_KEY,
                WRAPPER_LABEL_KEY,
                SUCCEEDED_BY_LABEL_KEY,
            )
            keys = (
                (*noise_keys, OPEN_USER_TERMINALS_LABEL_KEY)
                if require_user_terminals
                else noise_keys
            )
            label_rows = ap_session.execute(
                select(
                    SqlConversationLabel.conversation_id,
                    SqlConversationLabel.key,
                    SqlConversationLabel.value,
                ).where(
                    SqlConversationLabel.workspace_id == workspace,
                    SqlConversationLabel.conversation_id.in_(ids),
                    SqlConversationLabel.key.in_(keys),
                )
            ).all()
        labels_by_id: dict[str, dict[str, str]] = defaultdict(dict)
        for cid, key, val in label_rows:
            labels_by_id[str(cid)][key] = val

        user_terminal_ids: set[str] = set()
        for sid in ids:
            row = conv_by_id.get(sid)
            if row is None:
                continue
            lbls = labels_by_id.get(sid, {})
            if exclude_mirrors:
                if sid in side_chat_ids or row.archived:
                    continue
                if str(row.root_conversation_id) in archived_roots:
                    continue
                if (
                    lbls.get(SIDE_CHAT_LABEL_KEY) == "1"
                    or bool(lbls.get(ACP_SUBAGENT_ID_LABEL_KEY))
                    or lbls.get(WRAPPER_LABEL_KEY, "").endswith("-subagent")
                    or bool(lbls.get(SUCCEEDED_BY_LABEL_KEY))
                ):
                    continue
            if top_level_only and (
                row.parent_conversation_id is not None
                or str(row.root_conversation_id) != sid
                or meta_root_by_id.get(sid) != sid
            ):
                continue
            accepted.add(sid)
            term_val = lbls.get(OPEN_USER_TERMINALS_LABEL_KEY, "")
            if term_val and term_val != "0":
                user_terminal_ids.add(sid)
        return accepted, user_terminal_ids

    def _stopped_ids_unfiltered(
        self,
        owner: str,
        online_hosts: Collection[str],
        *,
        now: float,
        limit: int,
        cursor: tuple[float, str] | None = None,
        extra_filters: Collection[ColumnElement[bool]] = (),
    ) -> list[tuple[str, float]]:
        # Two ordered index ranges avoid sorting the owner's entire stopped
        # population on a COALESCE across idle and failed timestamps.
        scope = [*self._scope(owner, online_hosts), self._no_moving_child(now), *extra_filters]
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

    def stopped_ids(
        self,
        owner: str,
        online_hosts: Collection[str],
        *,
        now: float,
        limit: int,
        cursor: tuple[float, str] | None = None,
        top_level_only: bool = False,
        exclude_mirrors: bool = True,
    ) -> list[tuple[str, float]]:
        """Return bounded stopped session IDs ordered by stop timestamp."""
        if limit <= 0:
            return []
        split = self._conversations._conv_engine is not self._conversations._engine
        if not split:
            extra = self._single_db_candidate_filters(
                top_level_only=top_level_only, exclude_mirrors=exclude_mirrors
            )
            return self._stopped_ids_unfiltered(
                owner,
                online_hosts,
                now=now,
                limit=limit,
                cursor=cursor,
                extra_filters=extra,
            )
        if not (top_level_only or exclude_mirrors):
            return self._stopped_ids_unfiltered(
                owner, online_hosts, now=now, limit=limit, cursor=cursor
            )
        split_filters: list[ColumnElement[bool]] = []
        if exclude_mirrors:
            split_filters.append(SessionRow.side_chat_parent_id.is_(None))
        if top_level_only:
            split_filters.append(SessionRow.liveness_root_id == SessionRow.id)
        collected: list[tuple[str, float]] = []
        scan_cursor = cursor
        chunk_limit = max(limit * 4, 200)
        while True:
            raw_chunk = self._stopped_ids_unfiltered(
                owner,
                online_hosts,
                now=now,
                limit=chunk_limit,
                cursor=scan_cursor,
                extra_filters=split_filters,
            )
            if not raw_chunk:
                break
            accepted, _ = self._filter_split_candidates(
                [sid for sid, _ in raw_chunk],
                top_level_only=top_level_only,
                exclude_mirrors=exclude_mirrors,
            )
            for item in raw_chunk:
                if item[0] in accepted:
                    collected.append(item)
                    if len(collected) >= limit:
                        return collected
            if len(raw_chunk) < chunk_limit:
                break
            last_sid, last_ts = raw_chunk[-1]
            scan_cursor = (last_ts, last_sid)
        return collected

    def stopped_ids_with_counts(
        self,
        owner: str,
        online_hosts: Collection[str],
        *,
        now: float,
        limit: int,
        cursor: tuple[float, str] | None = None,
        top_level_only: bool = False,
        exclude_mirrors: bool = True,
    ) -> tuple[list[tuple[str, float]], int]:
        """Return ``(page_rows, folded_count)`` for stopped candidate views."""
        page = self.stopped_ids(
            owner,
            online_hosts,
            now=now,
            limit=limit,
            cursor=cursor,
            top_level_only=top_level_only,
            exclude_mirrors=exclude_mirrors,
        )
        if not (top_level_only or exclude_mirrors):
            return page, 0
        split = self._conversations._conv_engine is not self._conversations._engine
        base_scope = [*self._scope(owner, online_hosts), self._no_moving_child(now)]
        stopped_pred = or_(self._stopped_idle(now), SessionRow.liveness_state == "failed")
        if not split:
            candidate_preds = self._single_db_candidate_filters(
                top_level_only=top_level_only, exclude_mirrors=exclude_mirrors
            )
            with self._conversations._session("count_folded_stopped_sessions") as session:
                folded = session.scalar(
                    select(func.count())
                    .select_from(SessionRow)
                    .where(*base_scope, stopped_pred, ~and_(*candidate_preds))
                )
            return page, int(folded or 0)
        # Split DB: page across all stopped IDs in owner/online scope for exact folded count.
        folded_total = 0
        scan_cursor: tuple[float, str] | None = None
        while True:
            batch = self._stopped_ids_unfiltered(
                owner, online_hosts, now=now, limit=500, cursor=scan_cursor
            )
            if not batch:
                break
            accepted, _ = self._filter_split_candidates(
                [sid for sid, _ in batch],
                top_level_only=top_level_only,
                exclude_mirrors=exclude_mirrors,
            )
            folded_total += len(batch) - len(accepted)
            if len(batch) < 500:
                break
            scan_cursor = (batch[-1][1], batch[-1][0])
        return page, folded_total

    def leftover_terminal_ids(
        self,
        owner: str,
        online_hosts: Collection[str],
        *,
        now: float,
        min_idle_seconds: float = 600.0,
        limit: int = 50,
        top_level_only: bool = True,
    ) -> list[str]:
        """Return bounded IDs holding idle background shells or open user PTYs."""
        if limit <= 0:
            return []
        split = self._conversations._conv_engine is not self._conversations._engine
        base_scope = [*self._scope(owner, online_hosts), self._no_moving_child(now)]
        bg_shell_pred = and_(
            SessionRow.liveness_state == "background",
            SessionRow.liveness_last_activity <= now - min_idle_seconds,
            or_(SessionRow.liveness_shell_count > 0, SessionRow.background_work_running.is_(True)),
        )
        non_moving_for_term = or_(
            self._stopped_idle(now),
            SessionRow.liveness_state.in_(("failed", "background")),
        )
        activity_sort = func.coalesce(SessionRow.liveness_last_activity, 0)
        if not split:
            candidate_preds = self._single_db_candidate_filters(
                top_level_only=top_level_only, exclude_mirrors=True
            )
            user_term_exists = exists().where(
                SqlConversationLabel.workspace_id == SessionRow.workspace_id,
                SqlConversationLabel.conversation_id == SessionRow.id,
                SqlConversationLabel.key == OPEN_USER_TERMINALS_LABEL_KEY,
                SqlConversationLabel.value != "",
                SqlConversationLabel.value != "0",
            )
            with self._conversations._session("list_leftover_terminal_sessions") as session:
                rows = session.scalars(
                    select(SessionRow.id)
                    .where(
                        *base_scope,
                        *candidate_preds,
                        or_(bg_shell_pred, and_(non_moving_for_term, user_term_exists)),
                    )
                    .order_by(activity_sort, SessionRow.id)
                    .limit(limit)
                ).all()
            return [str(sid) for sid in rows]
        # Split DB: keyset-page background shells + non-moving candidates via _conv_session.
        split_filters: list[ColumnElement[bool]] = [SessionRow.side_chat_parent_id.is_(None)]
        if top_level_only:
            split_filters.append(SessionRow.liveness_root_id == SessionRow.id)
        matched: list[str] = []
        cutoff = now - min_idle_seconds
        chunk_limit = max(limit * 4, 200)
        last_activity_key: int | None = None
        last_id_key: str | None = None
        while True:
            query = (
                select(
                    SessionRow.id,
                    SessionRow.liveness_state,
                    SessionRow.liveness_last_activity,
                    SessionRow.liveness_shell_count,
                    SessionRow.background_work_running,
                    activity_sort.label("activity_sort"),
                )
                .where(
                    *base_scope,
                    *split_filters,
                    or_(bg_shell_pred, non_moving_for_term),
                )
                .order_by(activity_sort, SessionRow.id)
                .limit(chunk_limit)
            )
            if last_id_key is not None and last_activity_key is not None:
                query = query.where(
                    or_(
                        activity_sort > last_activity_key,
                        and_(activity_sort == last_activity_key, SessionRow.id > last_id_key),
                    )
                )
            with self._conversations._session("list_leftover_terminal_candidates") as session:
                rows = session.execute(query).all()
            if not rows:
                break
            ids = [str(r.id) for r in rows]
            accepted, user_term_ids = self._filter_split_candidates(
                ids,
                top_level_only=top_level_only,
                exclude_mirrors=True,
                require_user_terminals=True,
            )
            for r in rows:
                sid = str(r.id)
                if sid not in accepted:
                    continue
                has_bg_shell = (
                    r.liveness_state == "background"
                    and r.liveness_last_activity is not None
                    and r.liveness_last_activity <= cutoff
                    and (bool(r.liveness_shell_count) or bool(r.background_work_running))
                )
                if has_bg_shell or sid in user_term_ids:
                    matched.append(sid)
                    if len(matched) >= limit:
                        return matched
            if len(rows) < chunk_limit:
                break
            last_row = rows[-1]
            last_activity_key = int(last_row.activity_sort)
            last_id_key = str(last_row.id)
        return matched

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
