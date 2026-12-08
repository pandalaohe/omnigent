"""Attention reminders CRUD, when-grammar validation, schedule listing, and merge suggestions."""

from __future__ import annotations

import builtins
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import CursorResult, and_, or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlAttentionDelivery,
    SqlAttentionReminder,
    SqlInboxSystemOwner,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    Delivery,
    validate_target,
    window_slot,
)
from omnigent.server.child_checkin import checkin_followups
from omnigent.server.scheduled.rrule import (
    RRuleValidationError,
    get_next_fire_time,
    validate_rrule,
)
from omnigent.server.task_board.models import ReportError
from omnigent.server.task_board.references import SessionRef, parse_ref
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

MAX_ACTIVE_REMINDERS_PER_OWNER = 200
MIN_INTERVAL_MINUTES = 30
MAX_INTERVAL_MINUTES = 525_600
MIN_SESSION_IDLE_MINUTES = 15
MAX_SESSION_IDLE_MINUTES = 525_600
MERGE_SUGGESTION_WINDOW_SECONDS = 15 * 60

CONDITION_KINDS = frozenset(
    {"item_closed", "item_progress", "checklist_complete", "session_archived", "session_idle"}
)
VALID_PROGRESS_STATES = frozenset(
    {"needs-action", "in-process", "completed", "cancelled", "failed"}
)

_UNSET: Any = object()


@dataclass(frozen=True)
class Reminder:
    id: str
    workspace_id: int
    owner_id: str
    target: str
    ref: str | None
    text: str
    when: dict[str, Any]
    condition_kind: str | None
    condition_ref: str | None
    next_due_at: float | None
    active: bool
    created_actor: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "ref": self.ref,
            "text": self.text,
            "when": self.when,
            "condition_kind": self.condition_kind,
            "condition_ref": self.condition_ref,
            "next_due_at": self.next_due_at,
            "active": self.active,
            "created_actor": self.created_actor,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _to_reminder(row: SqlAttentionReminder) -> Reminder:
    return Reminder(
        id=row.id,
        workspace_id=row.workspace_id,
        owner_id=row.owner_id,
        target=row.target,
        ref=row.ref,
        text=row.text,
        when=dict(row.when),
        condition_kind=row.condition_kind,
        condition_ref=row.condition_ref,
        next_due_at=row.next_due_at,
        active=row.active,
        created_actor=row.created_actor,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _parse_epoch_or_iso(value: Any, path: str) -> float:
    if type(value) in {int, float}:
        ts = float(value)
        if not 0 <= ts < 253_402_300_800:
            raise ReportError("bad_value", path, "Timestamp out of range")
        return ts
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ReportError(
                "bad_value", path, "Expected UTC epoch seconds or ISO-8601 time"
            ) from None
        if parsed.tzinfo is None:
            raise ReportError("bad_value", path, "ISO-8601 time must include a timezone")
        ts = parsed.timestamp()
        if not 0 <= ts < 253_402_300_800:
            raise ReportError("bad_value", path, "Timestamp out of range")
        return ts
    raise ReportError("bad_value", path, "Expected UTC epoch seconds or ISO-8601 time")


def _validate_timezone(value: Any, path: str) -> tuple[str, ZoneInfo]:
    if not isinstance(value, str) or not value:
        raise ReportError("bad_value", path, "Expected an IANA timezone")
    try:
        return value, ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ReportError("bad_value", path, "Expected an IANA timezone") from None


def _validate_interval(value: Any, path: str) -> int:
    if type(value) is not int or not MIN_INTERVAL_MINUTES <= value <= MAX_INTERVAL_MINUTES:
        raise ReportError(
            "bad_value",
            path,
            f"every_minutes must be between {MIN_INTERVAL_MINUTES} and {MAX_INTERVAL_MINUTES}",
        )
    return value


def _validate_condition(raw: Any) -> tuple[dict[str, Any], str, str]:
    if not isinstance(raw, Mapping):
        raise ReportError("bad_value", "when.condition", "Expected condition object")
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in CONDITION_KINDS:
        raise ReportError("bad_value", "when.condition.kind", "Unknown condition kind")

    if kind in {"item_closed", "checklist_complete"}:
        if set(raw.keys()) != {"kind", "ref"}:
            raise ReportError("bad_value", "when.condition", f"{kind} requires only kind and ref")
        ref = raw.get("ref")
        if not isinstance(ref, str):
            raise ReportError("bad_value", "when.condition.ref", "Expected item reference")
        parse_ref(ref)
        return {"kind": kind, "ref": ref}, kind, ref

    if kind == "item_progress":
        if set(raw.keys()) != {"kind", "ref", "state"}:
            raise ReportError(
                "bad_value", "when.condition", "item_progress requires kind, ref and state"
            )
        ref = raw.get("ref")
        state = raw.get("state")
        if not isinstance(ref, str):
            raise ReportError("bad_value", "when.condition.ref", "Expected item reference")
        parse_ref(ref)
        if not isinstance(state, str) or state not in VALID_PROGRESS_STATES:
            raise ReportError("bad_value", "when.condition.state", "Unknown progress state")
        return {"kind": kind, "ref": ref, "state": state}, kind, ref

    if kind == "session_archived":
        if set(raw.keys()) != {"kind", "session"}:
            raise ReportError(
                "bad_value", "when.condition", "session_archived requires kind and session"
            )
        session_id = raw.get("session")
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise ReportError("bad_value", "when.condition.session", "Invalid session id")
        cond_ref = session_id if session_id.startswith("session:") else f"session:{session_id}"
        parsed = parse_ref(cond_ref)
        if not isinstance(parsed, SessionRef):
            raise ReportError("bad_value", "when.condition.session", "Invalid session id")
        return {"kind": kind, "session": parsed.session_id}, kind, f"session:{parsed.session_id}"

    # session_idle
    if set(raw.keys()) != {"kind", "session", "minutes"}:
        raise ReportError(
            "bad_value", "when.condition", "session_idle requires kind, session and minutes"
        )
    session_id = raw.get("session")
    minutes = raw.get("minutes")
    if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
        raise ReportError("bad_value", "when.condition.session", "Invalid session id")
    if (
        type(minutes) is not int
        or not MIN_SESSION_IDLE_MINUTES <= minutes <= MAX_SESSION_IDLE_MINUTES
    ):
        raise ReportError(
            "bad_value",
            "when.condition.minutes",
            f"minutes must be an integer >= {MIN_SESSION_IDLE_MINUTES}",
        )
    cond_ref = session_id if session_id.startswith("session:") else f"session:{session_id}"
    parsed = parse_ref(cond_ref)
    if not isinstance(parsed, SessionRef):
        raise ReportError("bad_value", "when.condition.session", "Invalid session id")
    return (
        {"kind": kind, "session": parsed.session_id, "minutes": minutes},
        kind,
        f"session:{parsed.session_id}",
    )


def validate_when(
    when: Mapping[str, Any],
    *,
    now: float,
    created_at: float | None = None,
) -> tuple[dict[str, Any], str | None, str | None, float | None]:
    """Validate one of the five reminder ``when`` forms and compute its initial ``next_due_at``."""
    if not isinstance(when, Mapping) or not when:
        raise ReportError("bad_value", "when", "Expected a non-empty schedule object")
    keys = set(when.keys())
    anchor = now if created_at is None else created_at

    # Form 1: {at}
    if "at" in keys:
        if keys != {"at"}:
            raise ReportError("bad_value", "when", "One-time reminder accepts only 'at'")
        at_ts = _parse_epoch_or_iso(when["at"], "when.at")
        return {"at": at_ts}, None, None, at_ts

    # Form 3: {rrule, timezone?}
    if "rrule" in keys:
        if not keys <= {"rrule", "timezone"}:
            raise ReportError(
                "bad_value", "when", "Calendar reminder accepts only 'rrule' and 'timezone'"
            )
        rule_str = when["rrule"]
        if not isinstance(rule_str, str) or not rule_str.strip() or len(rule_str) > 1000:
            raise ReportError("bad_value", "when.rrule", "Invalid RRULE")
        tz_name, tz = _validate_timezone(when.get("timezone", "UTC"), "when.timezone")
        try:
            validate_rrule(rule_str, tz, session_mode="continue", allow_single_fire=True)
            next_dt = get_next_fire_time(
                rule_str,
                datetime.fromtimestamp(now, UTC),
                tz,
                anchor=datetime.fromtimestamp(anchor, UTC),
            )
        except RRuleValidationError as exc:
            raise ReportError("bad_value", "when.rrule", str(exc)) from None
        if next_dt is None:
            raise ReportError("bad_value", "when.rrule", "RRULE has no upcoming occurrence")
        return {"rrule": rule_str, "timezone": tz_name}, None, None, next_dt.timestamp()

    # Forms 4 & 5: {condition, repeat?} or {condition, every_minutes, repeat?}
    if "condition" in keys:
        if not keys <= {"condition", "every_minutes", "repeat"}:
            raise ReportError(
                "bad_value",
                "when",
                "Condition reminder accepts 'condition', optional 'every_minutes' and 'repeat'",
            )
        cond_dict, cond_kind, cond_ref = _validate_condition(when["condition"])
        normalized: dict[str, Any] = {"condition": cond_dict}
        if "repeat" in keys:
            if type(when["repeat"]) is not bool:
                raise ReportError("bad_value", "when.repeat", "repeat must be a boolean")
            normalized["repeat"] = when["repeat"]
        next_due: float | None = None
        if "every_minutes" in keys:
            interval = _validate_interval(when["every_minutes"], "when.every_minutes")
            normalized["every_minutes"] = interval
            next_due = now + interval * 60
        return normalized, cond_kind, cond_ref, next_due

    # Form 2: {every_minutes}
    if "every_minutes" in keys:
        if keys != {"every_minutes"}:
            raise ReportError(
                "bad_value", "when", "Interval reminder accepts only 'every_minutes'"
            )
        interval = _validate_interval(when["every_minutes"], "when.every_minutes")
        return {"every_minutes": interval}, None, None, now + interval * 60

    raise ReportError(
        "bad_value",
        "when",
        "Expected {at}, {every_minutes}, {rrule, timezone}, {condition}, "
        "or {condition, every_minutes}",
    )


def compute_next_due_at(
    when: Mapping[str, Any],
    *,
    after: float,
    created_at: float,
    previous_due_at: float | None = None,
) -> float | None:
    """Compute the next occurrence strictly after ``after`` (or ``None`` when exhausted)."""
    if "at" in when:
        return None if previous_due_at is not None else float(when["at"])
    if "every_minutes" in when:
        step = int(when["every_minutes"]) * 60
        if previous_due_at is None:
            return after + step
        if previous_due_at > after:
            return previous_due_at
        jumps = int((after - previous_due_at) // step) + 1
        return previous_due_at + jumps * step
    if "rrule" in when:
        tz = _validate_timezone(when.get("timezone", "UTC"), "when.timezone")[1]
        base = max(after, previous_due_at) if previous_due_at is not None else after
        try:
            nxt = get_next_fire_time(
                str(when["rrule"]),
                datetime.fromtimestamp(base, UTC),
                tz,
                anchor=datetime.fromtimestamp(created_at, UTC),
            )
        except RRuleValidationError:
            return None
        return nxt.timestamp() if nxt is not None else None
    return None


def _condition_delivery_ref(reminder: Reminder) -> str | None:
    if reminder.ref is not None:
        return reminder.ref
    if reminder.condition_kind in {"item_closed", "item_progress", "checklist_complete"}:
        return reminder.condition_ref
    return None


class ReminderStore:
    """Persistent reminder CRUD and CAS tick progression."""

    def __init__(self, storage_location: str, hub: AttentionHub | None = None) -> None:
        self.storage_location = storage_location
        self.hub = hub or AttentionHub(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._reads = make_named_managed_session_maker(
            self._engine, query_name_prefix="attention_reminders"
        )
        self._writes = make_named_managed_session_maker(
            self._engine, query_name_prefix="attention_reminders", immediate=True
        )

    @staticmethod
    def _lock_owner_admission(session: Session, workspace_id: int, owner: str) -> None:
        """Serialize per-owner active-reminder cap admission across concurrent connections."""
        values = {"workspace_id": workspace_id, "user_id": owner}
        dialect = session.get_bind().dialect.name
        if dialect == "mysql":
            session.execute(
                mysql_insert(SqlInboxSystemOwner)
                .values(**values)
                .on_duplicate_key_update(workspace_id=workspace_id)
            )
        elif dialect == "sqlite":
            session.execute(
                sqlite_insert(SqlInboxSystemOwner).values(**values).on_conflict_do_nothing()
            )
        else:
            session.execute(
                pg_insert(SqlInboxSystemOwner)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["workspace_id", "user_id"], set_={"user_id": owner}
                )
            )

    def _active_cap_reached(self, session: Session, workspace_id: int, owner: str) -> bool:
        self._lock_owner_admission(session, workspace_id, owner)
        active_ids = list(
            session.scalars(
                select(SqlAttentionReminder.id)
                .where(
                    SqlAttentionReminder.workspace_id == workspace_id,
                    SqlAttentionReminder.owner_id == owner,
                    SqlAttentionReminder.active.is_(True),
                )
                .limit(MAX_ACTIVE_REMINDERS_PER_OWNER)
                .with_for_update()
            )
        )
        return len(active_ids) >= MAX_ACTIVE_REMINDERS_PER_OWNER

    def create_in_session(
        self,
        session: Session,
        owner: str,
        actor: str,
        *,
        target: str,
        text: str,
        when: Mapping[str, Any],
        ref: str | None = None,
        initial_next_due_at: float | None = None,
        now: float | None = None,
    ) -> Reminder:
        """Validate, check per-owner cap, and insert a reminder inside an open transaction."""
        validate_target(target)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_DELIVERY_TEXT_LEN:
            raise ReportError(
                "bad_value", "text", f"Reminder text must be 1–{MAX_DELIVERY_TEXT_LEN} characters"
            )
        if ref is not None:
            parse_ref(ref)
        ts = time.time() if now is None else float(now)
        normalized_when, cond_kind, cond_ref, next_due = validate_when(when, now=ts, created_at=ts)
        if initial_next_due_at is not None and next_due is not None:
            next_due = float(initial_next_due_at)
        workspace_id = current_workspace_id()
        if self._active_cap_reached(session, workspace_id, owner):
            raise ReportError(
                "limit_exceeded",
                "reminders",
                f"At most {MAX_ACTIVE_REMINDERS_PER_OWNER} active reminders per owner",
                status=409,
            )
        row = SqlAttentionReminder(
            workspace_id=workspace_id,
            id=f"r-{uuid.uuid4().hex}",
            owner_id=owner,
            target=target,
            ref=ref,
            text=text,
            when=normalized_when,
            condition_kind=cond_kind,
            condition_ref=cond_ref,
            next_due_at=next_due,
            active=True,
            created_actor=actor,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        session.flush()
        return _to_reminder(row)

    def create(
        self,
        owner: str,
        actor: str,
        *,
        target: str,
        text: str,
        when: Mapping[str, Any],
        ref: str | None = None,
        initial_next_due_at: float | None = None,
        now: float | None = None,
    ) -> Reminder:
        validate_target(target)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_DELIVERY_TEXT_LEN:
            raise ReportError(
                "bad_value", "text", f"Reminder text must be 1–{MAX_DELIVERY_TEXT_LEN} characters"
            )
        if ref is not None:
            parse_ref(ref)
        ts = time.time() if now is None else float(now)
        validate_when(when, now=ts, created_at=ts)

        def write(session: Session) -> Reminder:
            return self.create_in_session(
                session,
                owner,
                actor,
                target=target,
                text=text,
                when=when,
                ref=ref,
                initial_next_due_at=initial_next_due_at,
                now=ts,
            )

        return run_write_transaction(self._writes, "attention_reminder_create", write)

    def get(self, owner: str, reminder_id: str) -> Reminder | None:
        workspace_id = current_workspace_id()
        with self._reads("attention_reminder_get") as session:
            row = session.scalar(
                select(SqlAttentionReminder).where(
                    SqlAttentionReminder.workspace_id == workspace_id,
                    SqlAttentionReminder.owner_id == owner,
                    SqlAttentionReminder.id == reminder_id,
                )
            )
            return _to_reminder(row) if row is not None else None

    def list(
        self,
        owner: str,
        *,
        target: str | None = None,
        include_inactive: bool = False,
    ) -> list[Reminder]:
        workspace_id = current_workspace_id()
        with self._reads("attention_reminder_list") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.workspace_id == workspace_id,
                SqlAttentionReminder.owner_id == owner,
            )
            if target is not None:
                stmt = stmt.where(SqlAttentionReminder.target == target)
            if not include_inactive:
                stmt = stmt.where(SqlAttentionReminder.active.is_(True))
            stmt = stmt.order_by(SqlAttentionReminder.created_at, SqlAttentionReminder.id)
            return [_to_reminder(row) for row in session.scalars(stmt)]

    def update(
        self,
        owner: str,
        reminder_id: str,
        *,
        target: str = _UNSET,
        text: str = _UNSET,
        ref: str | None = _UNSET,
        when: Mapping[str, Any] = _UNSET,
        active: bool = _UNSET,
        now: float | None = None,
    ) -> Reminder:
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        if target is not _UNSET:
            validate_target(target)
        if text is not _UNSET and (
            not isinstance(text, str) or not text.strip() or len(text) > MAX_DELIVERY_TEXT_LEN
        ):
            raise ReportError(
                "bad_value", "text", f"Reminder text must be 1–{MAX_DELIVERY_TEXT_LEN} characters"
            )
        if ref is not _UNSET and ref is not None:
            parse_ref(ref)
        if active is not _UNSET and type(active) is not bool:
            raise ReportError("bad_value", "active", "active must be a boolean")

        def write(session: Session) -> Reminder:
            # Acquire owner lock before any reminder row lock to match create() and
            # deactivate_dead_target() lock ordering (prevents PostgreSQL AB/BA deadlock).
            if active is True:
                self._lock_owner_admission(session, workspace_id, owner)
            row = session.scalar(
                select(SqlAttentionReminder)
                .where(
                    SqlAttentionReminder.workspace_id == workspace_id,
                    SqlAttentionReminder.owner_id == owner,
                    SqlAttentionReminder.id == reminder_id,
                )
                .with_for_update()
            )
            if row is None:
                raise ReportError("not_found", "id", "Reminder not found", status=404)
            if active is True and not row.active:
                if self._active_cap_reached(session, workspace_id, owner):
                    raise ReportError(
                        "limit_exceeded",
                        "reminders",
                        f"At most {MAX_ACTIVE_REMINDERS_PER_OWNER} active reminders per owner",
                        status=409,
                    )
            if target is not _UNSET:
                row.target = target
            if text is not _UNSET:
                row.text = text
            if ref is not _UNSET:
                row.ref = ref
            if when is not _UNSET:
                normalized_when, cond_kind, cond_ref, next_due = validate_when(
                    when, now=ts, created_at=row.created_at
                )
                row.when = normalized_when
                row.condition_kind = cond_kind
                row.condition_ref = cond_ref
                row.next_due_at = next_due
            if active is not _UNSET:
                if not active:
                    row.next_due_at = None
                    # Cancel pending or not-yet-dispatched occurrences in the same
                    # transaction, even when a one-shot already became inactive on fire.
                    session.execute(
                        update(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.owner_id == owner,
                            SqlAttentionDelivery.reminder_id == reminder_id,
                            SqlAttentionDelivery.state.in_(("pending", "leased")),
                        )
                        .values(
                            state="cancelled",
                            lease_owner=None,
                            lease_token=None,
                            lease_until=None,
                            updated_at=ts,
                        )
                    )
                elif not row.active and active and when is _UNSET and row.next_due_at is None:
                    row.next_due_at = compute_next_due_at(
                        row.when, after=ts, created_at=row.created_at
                    )
                row.active = active
            row.updated_at = ts
            session.flush()
            return _to_reminder(row)

        return run_write_transaction(self._writes, "attention_reminder_update", write)

    def cancel(self, owner: str, reminder_id: str, *, now: float | None = None) -> Reminder:
        return self.update(owner, reminder_id, active=False, now=now)

    def list_due_reminders(
        self,
        now: float,
        *,
        all_workspaces: bool = True,
        limit: int = 200,
        after: tuple[float, str] | None = None,
    ) -> builtins.list[Reminder]:
        """List active non-condition reminders whose ``next_due_at <= now``."""
        with self._reads("attention_reminder_list_due") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.active.is_(True),
                SqlAttentionReminder.condition_kind.is_(None),
                SqlAttentionReminder.next_due_at.is_not(None),
                SqlAttentionReminder.next_due_at <= now,
            )
            if not all_workspaces:
                stmt = stmt.where(SqlAttentionReminder.workspace_id == current_workspace_id())
            if after is not None:
                after_due, after_id = after
                stmt = stmt.where(
                    or_(
                        SqlAttentionReminder.next_due_at > after_due,
                        and_(
                            SqlAttentionReminder.next_due_at == after_due,
                            SqlAttentionReminder.id > after_id,
                        ),
                    )
                )
            stmt = stmt.order_by(SqlAttentionReminder.next_due_at, SqlAttentionReminder.id).limit(
                limit
            )
            return [_to_reminder(row) for row in session.scalars(stmt)]

    def advance_and_enqueue(
        self,
        reminder: Reminder,
        *,
        now: float,
        window_minutes: int = 30,
    ) -> Delivery | None:
        """Advance ``next_due_at`` by CAS and enqueue one occurrence delivery atomically."""
        if reminder.next_due_at is None or reminder.condition_kind is not None:
            return None
        occurrence = reminder.next_due_at
        new_next = compute_next_due_at(
            reminder.when,
            after=now,
            created_at=reminder.created_at,
            previous_due_at=occurrence,
        )
        new_active = new_next is not None
        slot = window_slot(occurrence, window_minutes)
        dedupe_key = f"reminder:{reminder.id}:{int(occurrence)}"

        def write(session: Session) -> Delivery | None:
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == reminder.workspace_id,
                        SqlAttentionReminder.id == reminder.id,
                        SqlAttentionReminder.active.is_(True),
                        SqlAttentionReminder.next_due_at == occurrence,
                    )
                    .values(next_due_at=new_next, active=new_active, updated_at=now)
                ),
            )
            if int(result.rowcount or 0) != 1:
                return None
            return self.hub.enqueue_in_session(
                session,
                owner=reminder.owner_id,
                target=reminder.target,
                kind="reminder",
                text=reminder.text,
                ref=reminder.ref,
                due_at=occurrence,
                window_at=slot,
                urgency="normal",
                mode="wake",
                dedupe_key=dedupe_key,
                reminder_id=reminder.id,
                created_actor=reminder.created_actor,
                now=now,
            )

        return run_write_transaction(self._writes, "attention_reminder_advance", write)

    def list_active_event_conditions(
        self,
        owner: str,
        condition_ref: str,
        *,
        kinds: Collection[str] | None = None,
    ) -> builtins.list[Reminder]:
        """List active event-driven (non-interval) condition reminders for ``condition_ref``."""
        workspace_id = current_workspace_id()
        with self._reads("attention_condition_list_by_ref") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.workspace_id == workspace_id,
                SqlAttentionReminder.owner_id == owner,
                SqlAttentionReminder.active.is_(True),
                SqlAttentionReminder.condition_ref == condition_ref,
                SqlAttentionReminder.next_due_at.is_(None),
            )
            if kinds is not None:
                stmt = stmt.where(SqlAttentionReminder.condition_kind.in_(sorted(kinds)))
            else:
                stmt = stmt.where(SqlAttentionReminder.condition_kind.is_not(None))
            stmt = stmt.order_by(SqlAttentionReminder.created_at, SqlAttentionReminder.id)
            return [_to_reminder(row) for row in session.scalars(stmt)]

    def list_active_event_conditions_for_refs(
        self,
        owner: str,
        condition_refs: Collection[str],
        *,
        kinds: Collection[str] | None = None,
    ) -> builtins.list[Reminder]:
        """Batch-list active event-driven condition reminders matching ``condition_refs``."""
        ref_set = {ref for ref in condition_refs if ref}
        if not ref_set:
            return []
        workspace_id = current_workspace_id()
        with self._reads("attention_condition_list_by_refs") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.workspace_id == workspace_id,
                SqlAttentionReminder.owner_id == owner,
                SqlAttentionReminder.active.is_(True),
                SqlAttentionReminder.next_due_at.is_(None),
            )
            if kinds is not None:
                stmt = stmt.where(SqlAttentionReminder.condition_kind.in_(sorted(kinds)))
            else:
                stmt = stmt.where(SqlAttentionReminder.condition_kind.is_not(None))
            # Active reminders per owner are capped at MAX_ACTIVE_REMINDERS_PER_OWNER, so
            # larger ref sets stay within one bounded query by filtering in Python.
            if len(ref_set) <= MAX_ACTIVE_REMINDERS_PER_OWNER:
                stmt = stmt.where(SqlAttentionReminder.condition_ref.in_(sorted(ref_set)))
                stmt = stmt.order_by(SqlAttentionReminder.created_at, SqlAttentionReminder.id)
                return [_to_reminder(row) for row in session.scalars(stmt)]
            stmt = stmt.where(SqlAttentionReminder.condition_ref.is_not(None)).order_by(
                SqlAttentionReminder.created_at, SqlAttentionReminder.id
            )
            return [
                _to_reminder(row) for row in session.scalars(stmt) if row.condition_ref in ref_set
            ]

    def list_due_interval_conditions(
        self,
        now: float,
        *,
        all_workspaces: bool = True,
        limit: int = 200,
        after: tuple[float, str] | None = None,
    ) -> builtins.list[Reminder]:
        """List active interval-polled condition reminders whose ``next_due_at <= now``."""
        with self._reads("attention_condition_list_due_interval") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.active.is_(True),
                SqlAttentionReminder.condition_kind.is_not(None),
                SqlAttentionReminder.next_due_at.is_not(None),
                SqlAttentionReminder.next_due_at <= now,
            )
            if not all_workspaces:
                stmt = stmt.where(SqlAttentionReminder.workspace_id == current_workspace_id())
            if after is not None:
                after_due, after_id = after
                stmt = stmt.where(
                    or_(
                        SqlAttentionReminder.next_due_at > after_due,
                        and_(
                            SqlAttentionReminder.next_due_at == after_due,
                            SqlAttentionReminder.id > after_id,
                        ),
                    )
                )
            stmt = stmt.order_by(SqlAttentionReminder.next_due_at, SqlAttentionReminder.id).limit(
                limit
            )
            return [_to_reminder(row) for row in session.scalars(stmt)]

    def list_active_session_idle_conditions(
        self,
        *,
        all_workspaces: bool = True,
        limit: int = 200,
        after_id: str | None = None,
    ) -> builtins.list[Reminder]:
        """List active non-interval ``session_idle`` condition reminders evaluated on the tick."""
        with self._reads("attention_condition_list_session_idle") as session:
            stmt = select(SqlAttentionReminder).where(
                SqlAttentionReminder.active.is_(True),
                SqlAttentionReminder.condition_kind == "session_idle",
                SqlAttentionReminder.next_due_at.is_(None),
            )
            if not all_workspaces:
                stmt = stmt.where(SqlAttentionReminder.workspace_id == current_workspace_id())
            if after_id is not None:
                stmt = stmt.where(SqlAttentionReminder.id > after_id)
            stmt = stmt.order_by(SqlAttentionReminder.id).limit(limit)
            return [_to_reminder(row) for row in session.scalars(stmt)]

    def advance_interval_condition(
        self,
        reminder: Reminder,
        *,
        matched: bool,
        now: float,
        window_minutes: int = 30,
    ) -> Delivery | None:
        """Advance an interval-polled condition by CAS and enqueue one delivery when matched."""
        if reminder.next_due_at is None or reminder.condition_kind is None:
            return None
        occurrence = reminder.next_due_at
        repeat = bool(reminder.when.get("repeat"))
        if matched and not repeat:
            new_next: float | None = None
            new_active = False
        else:
            new_next = compute_next_due_at(
                reminder.when,
                after=now,
                created_at=reminder.created_at,
                previous_due_at=occurrence,
            )
            new_active = new_next is not None
        slot = window_slot(now, window_minutes)
        dedupe_key = f"condition:{reminder.id}:{int(occurrence)}"
        ref_value = _condition_delivery_ref(reminder)

        def write(session: Session) -> Delivery | None:
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == reminder.workspace_id,
                        SqlAttentionReminder.id == reminder.id,
                        SqlAttentionReminder.active.is_(True),
                        SqlAttentionReminder.next_due_at == occurrence,
                    )
                    .values(next_due_at=new_next, active=new_active, updated_at=now)
                ),
            )
            if int(result.rowcount or 0) != 1 or not matched:
                return None
            return self.hub.enqueue_in_session(
                session,
                owner=reminder.owner_id,
                target=reminder.target,
                kind="condition",
                text=reminder.text,
                ref=ref_value,
                due_at=now,
                window_at=slot,
                urgency="normal",
                mode="wake",
                dedupe_key=dedupe_key,
                reminder_id=reminder.id,
                created_actor=reminder.created_actor,
                now=now,
            )

        return run_write_transaction(self._writes, "attention_condition_advance", write)

    def fire_event_condition(
        self,
        reminder: Reminder,
        *,
        dedupe_key: str,
        now: float,
        window_minutes: int = 30,
    ) -> Delivery | None:
        """Fire an event-driven condition atomically, deactivating unless ``repeat`` is True."""
        repeat = bool(reminder.when.get("repeat"))
        slot = window_slot(now, window_minutes)
        ref_value = _condition_delivery_ref(reminder)

        def write(session: Session) -> Delivery | None:
            if not repeat:
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SqlAttentionReminder)
                        .where(
                            SqlAttentionReminder.workspace_id == reminder.workspace_id,
                            SqlAttentionReminder.id == reminder.id,
                            SqlAttentionReminder.active.is_(True),
                        )
                        .values(active=False, next_due_at=None, updated_at=now)
                    ),
                )
                if int(result.rowcount or 0) != 1:
                    return None
            else:
                still_active = session.scalar(
                    select(SqlAttentionReminder.id).where(
                        SqlAttentionReminder.workspace_id == reminder.workspace_id,
                        SqlAttentionReminder.id == reminder.id,
                        SqlAttentionReminder.active.is_(True),
                    )
                )
                if still_active is None:
                    return None
                existing = session.scalar(
                    select(SqlAttentionDelivery.id).where(
                        SqlAttentionDelivery.workspace_id == reminder.workspace_id,
                        SqlAttentionDelivery.owner_id == reminder.owner_id,
                        SqlAttentionDelivery.dedupe_key == dedupe_key,
                    )
                )
                if existing is not None:
                    return None
            return self.hub.enqueue_in_session(
                session,
                owner=reminder.owner_id,
                target=reminder.target,
                kind="condition",
                text=reminder.text,
                ref=ref_value,
                due_at=now,
                window_at=slot,
                urgency="normal",
                mode="wake",
                dedupe_key=dedupe_key,
                reminder_id=reminder.id,
                created_actor=reminder.created_actor,
                now=now,
            )

        return run_write_transaction(self._writes, "attention_condition_fire", write)

    def move_target(
        self,
        workspace_id: int,
        reminder_id: str,
        old_target: str,
        new_target: str,
        *,
        now: float,
    ) -> bool:
        validate_target(new_target)

        def write(session: Session) -> bool:
            res = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == workspace_id,
                        SqlAttentionReminder.id == reminder_id,
                        SqlAttentionReminder.target == old_target,
                        SqlAttentionReminder.active.is_(True),
                    )
                    .values(target=new_target, updated_at=now)
                ),
            )
            return int(res.rowcount or 0) == 1

        return run_write_transaction(self._writes, "attention_reminder_move_target", write)

    def deactivate_dead_target(
        self,
        workspace_id: int,
        reminder_id: str,
        old_target: str,
        *,
        now: float,
        inbox_item_store: InboxItemStore | None = None,
        inbox_owner_id: str | None = None,
        inbox_title: str | None = None,
        inbox_body_md: str | None = None,
        inbox_dedupe_key: str | None = None,
    ) -> bool:
        want_inbox = (
            inbox_item_store is not None
            and inbox_owner_id is not None
            and inbox_title is not None
            and inbox_body_md is not None
            and inbox_dedupe_key is not None
        )
        same_engine = (
            inbox_item_store
            if want_inbox
            and isinstance(inbox_item_store, SqlAlchemyInboxItemStore)
            and inbox_item_store._engine is self._engine
            else None
        )
        if want_inbox and same_engine is None:
            with self._reads("attention_reminder_dead_check") as session:
                still_active = session.scalar(
                    select(SqlAttentionReminder.id).where(
                        SqlAttentionReminder.workspace_id == workspace_id,
                        SqlAttentionReminder.id == reminder_id,
                        SqlAttentionReminder.target == old_target,
                        SqlAttentionReminder.active.is_(True),
                    )
                )
            if still_active is None:
                return False
            assert inbox_item_store is not None
            assert inbox_owner_id is not None
            assert inbox_title is not None
            assert inbox_body_md is not None
            assert inbox_dedupe_key is not None
            inbox_item_store.create_system(
                inbox_owner_id,
                title=inbox_title,
                body_md=inbox_body_md,
                dedupe_key=inbox_dedupe_key,
            )

        def write(session: Session) -> bool:
            # Lock the owner row before locking the reminder row so concurrent create()
            # and deactivate_dead_target() always take locks in identical order.
            if same_engine is not None:
                assert inbox_owner_id is not None
                self._lock_owner_admission(session, workspace_id, inbox_owner_id)
            res = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == workspace_id,
                        SqlAttentionReminder.id == reminder_id,
                        SqlAttentionReminder.target == old_target,
                        SqlAttentionReminder.active.is_(True),
                    )
                    .values(active=False, next_due_at=None, updated_at=now)
                ),
            )
            changed = int(res.rowcount or 0) == 1
            if changed and same_engine is not None:
                assert inbox_owner_id is not None
                assert inbox_title is not None
                assert inbox_body_md is not None
                assert inbox_dedupe_key is not None
                same_engine.create_system_in_transaction(
                    session,
                    user_id=inbox_owner_id,
                    title=inbox_title,
                    body_md=inbox_body_md,
                    dedupe_key=inbox_dedupe_key,
                )
            return changed

        return run_write_transaction(self._writes, "attention_reminder_deactivate_dead", write)


def build_unified_schedule(
    *,
    reminders: Sequence[Reminder],
    deliveries: Sequence[Delivery],
    scheduled_tasks: Sequence[ScheduledTask] = (),
    conversation: Conversation | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Build the unified schedule across reminders, deliveries, scheduled tasks, and check-ins."""
    items: list[dict[str, Any]] = []

    for rem in reminders:
        items.append(
            {
                "id": rem.id,
                "origin": "attention_reminder",
                "kind": "condition" if rem.condition_kind else "reminder",
                "target": rem.target,
                "ref": rem.ref,
                "text": rem.text,
                "next_fire_at": rem.next_due_at,
                "state": "active" if rem.active else "inactive",
                "can_merge": False,
                "when": rem.when,
            }
        )

    for deliv in deliveries:
        items.append(
            {
                "id": deliv.id,
                "origin": "attention_delivery",
                "kind": deliv.kind,
                "target": deliv.target,
                "ref": deliv.ref,
                "text": deliv.text,
                "next_fire_at": deliv.window_at if deliv.urgency != "decision" else deliv.due_at,
                "due_at": deliv.due_at,
                "window_at": deliv.window_at,
                "urgency": deliv.urgency,
                "mode": deliv.mode,
                "state": deliv.state,
                "can_merge": False,
            }
        )

    if target != "user":
        session_filter = (
            target.removeprefix("session:") if target and target.startswith("session:") else None
        )
        for task in scheduled_tasks:
            if task.session_mode != "continue" or not task.session_id:
                continue
            if session_filter is not None and task.session_id != session_filter:
                continue
            if task.state != "active":
                continue
            items.append(
                {
                    "id": task.id,
                    "origin": "scheduled_task",
                    "kind": task.kind,
                    "target": f"session:{task.session_id}",
                    "ref": None,
                    "text": task.prompt,
                    "next_fire_at": (
                        float(task.next_run_at) if task.next_run_at is not None else None
                    ),
                    "state": task.state,
                    "can_merge": task.kind in {"reminder", "timer"},
                }
            )

    if conversation is not None:
        followups = checkin_followups(conversation.labels or {})
        for followup in sorted(followups.values(), key=lambda f: (f.due, f.id)):
            items.append(
                {
                    "id": followup.id,
                    "origin": "child_checkin_followup",
                    "kind": "follow_up",
                    "target": f"session:{conversation.id}",
                    "ref": None,
                    "text": followup.text,
                    "next_fire_at": float(followup.due),
                    "state": "active",
                    "can_merge": False,
                }
            )

    items.sort(
        key=lambda row: (
            row["next_fire_at"] is None,
            row["next_fire_at"] if row["next_fire_at"] is not None else 0.0,
            row["origin"],
            row["id"],
        )
    )
    return {
        "target": target,
        "reminders": [r.to_dict() for r in reminders],
        "deliveries": [d.to_dict() for d in deliveries],
        "items": items,
        "excluded_sources": ["flows"],
        "notes": "Flows live in runner memory and are not listed.",
    }


def find_merge_suggestions(
    new_reminder: Reminder,
    unified_items: Sequence[Mapping[str, Any]],
    *,
    window_minutes: int = 30,
) -> list[dict[str, Any]]:
    """Find mergeable rows firing within ±15 min of ``new_reminder`` or its window slot."""
    if new_reminder.next_due_at is None:
        return []
    due = new_reminder.next_due_at
    slot = window_slot(due, window_minutes)
    suggestions: list[dict[str, Any]] = []
    for item in unified_items:
        if item.get("id") == new_reminder.id:
            continue
        if item.get("target") != new_reminder.target:
            continue
        if not item.get("can_merge"):
            continue
        fire_at = item.get("next_fire_at")
        if not isinstance(fire_at, (int, float)):
            continue
        if (
            abs(fire_at - due) <= MERGE_SUGGESTION_WINDOW_SECONDS
            or abs(fire_at - slot) <= MERGE_SUGGESTION_WINDOW_SECONDS
        ):
            suggestions.append(dict(item))
    return suggestions
