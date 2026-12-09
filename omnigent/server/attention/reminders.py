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
    SqlTaskBoardAttentionEvent,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.entities import Conversation, ScheduledTask
from omnigent.server import session_live_state
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    Delivery,
    _to_delivery,
    bounded_dedupe_key,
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
MIN_CONFIRM_MINUTES = 15
MAX_CONFIRM_MINUTES = 10_080
MIN_SNOOZE_MINUTES = 15
MAX_SNOOZE_MINUTES = 10_080
DEFAULT_SNOOZE_MINUTES = 60
MAX_RECEIPT_NOTE_LEN = 500

REMINDER_ACTIONS = frozenset(
    {"review_close", "continue_next", "answer_question", "check_checklist", "custom"}
)
REMINDER_ACTION_LABELS: dict[str, str] = {
    "review_close": "Review & close",
    "continue_next": "Continue next step",
    "answer_question": "Answer a question",
    "check_checklist": "Check checklist",
}
REMINDER_CHANNELS = frozenset({"session_queue", "inbox", "daily_digest"})
RECEIPT_STATUSES = frozenset({"seen", "done", "snoozed"})
RECEIPT_EVENT_KIND = "reminder_rcpt"
RECEIPT_MISSED_EVENT_KIND = "receipt_missed"
DIGEST_ITEMS_EVENT_KIND = "digest_items"
UNCONFIRMED_INDEX_REF = "__attention_unconfirmed__"
RECEIPT_BY_DELIVERY_REF = "__attention_receipt_by_delivery__"
DIGEST_BATCH_REF_PREFIX = "digest_batch:"
_META_KEY = "_meta"

CONDITION_KINDS = frozenset(
    {"item_closed", "item_progress", "checklist_complete", "session_archived", "session_idle"}
)
VALID_PROGRESS_STATES = frozenset(
    {"needs-action", "in-process", "completed", "cancelled", "failed"}
)

_UNSET: Any = object()


def validate_reminder_target(target: str) -> str:
    """Validate a reminder recipient target: user, session:<id>, or coordinator:<project_id>."""
    if target == "user":
        return target
    if target.startswith("session:"):
        session_id = target.removeprefix("session:")
        if session_id and len(session_id) <= 128 and "/" not in session_id:
            return target
    if target.startswith("coordinator:"):
        project_id = target.removeprefix("coordinator:")
        if project_id and len(project_id) <= 128 and "/" not in project_id:
            return target
    raise ReportError(
        "bad_value", "target", "Expected 'user', 'session:<id>', or 'coordinator:<project_id>'"
    )


def default_channel_for_target(target: str) -> str:
    return "inbox" if target == "user" else "session_queue"


def validate_reminder_options(
    target: str,
    *,
    action: Any = None,
    channel: Any = None,
    confirm_after_minutes: Any = None,
) -> tuple[str, str, int | None]:
    """Validate reminder action, delivery channel, and confirmation window."""
    norm_action = "custom" if action is None else action
    if not isinstance(norm_action, str) or norm_action not in REMINDER_ACTIONS:
        raise ReportError("bad_value", "action", "Unknown reminder action")
    norm_channel = default_channel_for_target(target) if channel is None else channel
    if not isinstance(norm_channel, str) or norm_channel not in REMINDER_CHANNELS:
        raise ReportError("bad_value", "channel", "Unknown delivery channel")
    if target == "user" and norm_channel == "session_queue":
        raise ReportError(
            "bad_value",
            "channel",
            "User target cannot use session_queue; choose inbox or daily_digest",
        )
    if confirm_after_minutes is not None:
        if (
            type(confirm_after_minutes) is not int
            or not MIN_CONFIRM_MINUTES <= confirm_after_minutes <= MAX_CONFIRM_MINUTES
        ):
            raise ReportError(
                "bad_value",
                "confirm_after_minutes",
                (
                    f"confirm_after_minutes must be between "
                    f"{MIN_CONFIRM_MINUTES} and {MAX_CONFIRM_MINUTES}"
                ),
            )
    return norm_action, norm_channel, confirm_after_minutes


def _encode_when(
    clean_when: Mapping[str, Any],
    *,
    target: str,
    action: str,
    channel: str,
    channel_explicit: bool = False,
    confirm_after_minutes: int | None,
    last_delivery_id: str | None = None,
    last_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    stored = {k: v for k, v in clean_when.items() if k != _META_KEY}
    meta: dict[str, Any] = {}
    if action != "custom":
        meta["action"] = action
    if channel_explicit or channel != default_channel_for_target(target):
        meta["channel"] = channel
    if confirm_after_minutes is not None:
        meta["confirm_after_minutes"] = confirm_after_minutes
    if last_delivery_id:
        meta["last_delivery_id"] = last_delivery_id
    if isinstance(last_receipt, Mapping) and last_receipt:
        meta["last_receipt"] = dict(last_receipt)
    if meta:
        stored[_META_KEY] = meta
    return stored


def _decode_when(
    raw_when: Mapping[str, Any] | None, *, target: str
) -> tuple[dict[str, Any], str, str, bool, int | None, str | None, dict[str, Any] | None]:
    raw = dict(raw_when or {})
    meta = raw.pop(_META_KEY, None)
    action = "custom"
    channel = default_channel_for_target(target)
    channel_explicit = False
    confirm_after_minutes: int | None = None
    last_delivery_id: str | None = None
    last_receipt: dict[str, Any] | None = None
    if isinstance(meta, Mapping):
        if isinstance(meta.get("action"), str) and meta["action"] in REMINDER_ACTIONS:
            action = meta["action"]
        if isinstance(meta.get("channel"), str) and meta["channel"] in REMINDER_CHANNELS:
            if not (target == "user" and meta["channel"] == "session_queue"):
                channel = meta["channel"]
                channel_explicit = True
        raw_confirm = meta.get("confirm_after_minutes")
        if type(raw_confirm) is int and MIN_CONFIRM_MINUTES <= raw_confirm <= MAX_CONFIRM_MINUTES:
            confirm_after_minutes = raw_confirm
        raw_deliv = meta.get("last_delivery_id")
        if isinstance(raw_deliv, str) and raw_deliv:
            last_delivery_id = raw_deliv
        raw_rcpt = meta.get("last_receipt")
        if isinstance(raw_rcpt, Mapping):
            last_receipt = dict(raw_rcpt)
    return (
        raw,
        action,
        channel,
        channel_explicit,
        confirm_after_minutes,
        last_delivery_id,
        last_receipt,
    )


def format_reminder_delivery_text(
    reminder: Reminder, *, delivery_target: str | None = None
) -> str:
    """Format a fired reminder's delivery text with its action tag and recipient context."""
    text = reminder.text
    label = REMINDER_ACTION_LABELS.get(reminder.action)
    if label:
        text = f"[{label}] {text}"
    if (
        reminder.channel == "inbox"
        and reminder.target != "user"
        and delivery_target == "user"
        and reminder.target not in text
    ):
        text = f"{text} (for {reminder.target})"
    if len(text) > MAX_DELIVERY_TEXT_LEN:
        text = text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
    return text


def _delivery_route_for_reminder(
    reminder: Reminder, *, delivery_target: str | None = None
) -> tuple[str, str]:
    """Return ``(enqueue_target, enqueue_mode)`` for a firing reminder."""
    if reminder.channel == "inbox":
        return "user", "wake"
    resolved = delivery_target or reminder.target
    if reminder.channel == "daily_digest":
        return resolved, "digest"
    return resolved, "wake"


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
    action: str = "custom"
    channel: str = "session_queue"
    confirm_after_minutes: int | None = None
    last_delivery_id: str | None = None
    last_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "ref": self.ref,
            "text": self.text,
            "when": self.when,
            "action": self.action,
            "channel": self.channel,
            "confirm_after_minutes": self.confirm_after_minutes,
            "last_delivery_id": self.last_delivery_id,
            "last_receipt": self.last_receipt,
            "condition_kind": self.condition_kind,
            "condition_ref": self.condition_ref,
            "next_due_at": self.next_due_at,
            "active": self.active,
            "created_actor": self.created_actor,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _to_reminder(row: SqlAttentionReminder) -> Reminder:
    (
        clean_when,
        action,
        channel,
        _channel_explicit,
        confirm_after,
        last_delivery_id,
        last_receipt,
    ) = _decode_when(row.when, target=row.target)
    return Reminder(
        id=row.id,
        workspace_id=row.workspace_id,
        owner_id=row.owner_id,
        target=row.target,
        ref=row.ref,
        text=row.text,
        when=clean_when,
        condition_kind=row.condition_kind,
        condition_ref=row.condition_ref,
        next_due_at=row.next_due_at,
        active=row.active,
        created_actor=row.created_actor,
        created_at=row.created_at,
        updated_at=row.updated_at,
        action=action,
        channel=channel,
        confirm_after_minutes=confirm_after,
        last_delivery_id=last_delivery_id,
        last_receipt=last_receipt,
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
        action: str | None = None,
        channel: str | None = None,
        confirm_after_minutes: int | None = None,
        initial_next_due_at: float | None = None,
        now: float | None = None,
    ) -> Reminder:
        """Validate, check per-owner cap, and insert a reminder inside an open transaction."""
        validate_reminder_target(target)
        norm_action, norm_channel, norm_confirm = validate_reminder_options(
            target,
            action=action,
            channel=channel,
            confirm_after_minutes=confirm_after_minutes,
        )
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
        stored_when = _encode_when(
            normalized_when,
            target=target,
            action=norm_action,
            channel=norm_channel,
            channel_explicit=channel is not None,
            confirm_after_minutes=norm_confirm,
        )
        row = SqlAttentionReminder(
            workspace_id=workspace_id,
            id=f"r-{uuid.uuid4().hex}",
            owner_id=owner,
            target=target,
            ref=ref,
            text=text,
            when=stored_when,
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
        action: str | None = None,
        channel: str | None = None,
        confirm_after_minutes: int | None = None,
        initial_next_due_at: float | None = None,
        now: float | None = None,
    ) -> Reminder:
        validate_reminder_target(target)
        validate_reminder_options(
            target,
            action=action,
            channel=channel,
            confirm_after_minutes=confirm_after_minutes,
        )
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
                action=action,
                channel=channel,
                confirm_after_minutes=confirm_after_minutes,
                initial_next_due_at=initial_next_due_at,
                now=ts,
            )

        result = run_write_transaction(self._writes, "attention_reminder_create", write)
        if result.next_due_at is not None and result.condition_kind is None:
            session_live_state.note_reminder_liveness(result.target)
        return result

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
        action: str = _UNSET,
        channel: str = _UNSET,
        confirm_after_minutes: int | None = _UNSET,
        active: bool = _UNSET,
        now: float | None = None,
    ) -> Reminder:
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        if target is not _UNSET:
            validate_reminder_target(target)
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

        previous_schedule: tuple[str, float | None, bool, str | None] | None = None

        def write(session: Session) -> Reminder:
            nonlocal previous_schedule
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
            previous_schedule = (row.target, row.next_due_at, row.active, row.condition_kind)
            if active is True and not row.active:
                if self._active_cap_reached(session, workspace_id, owner):
                    raise ReportError(
                        "limit_exceeded",
                        "reminders",
                        f"At most {MAX_ACTIVE_REMINDERS_PER_OWNER} active reminders per owner",
                        status=409,
                    )
            (
                clean_when,
                cur_action,
                cur_channel,
                cur_channel_explicit,
                cur_confirm,
                cur_last_delivery_id,
                cur_last_receipt,
            ) = _decode_when(row.when, target=row.target)
            eff_target = row.target if target is _UNSET else target
            eff_action = cur_action if action is _UNSET else action
            if channel is _UNSET:
                if not cur_channel_explicit and target is not _UNSET:
                    eff_channel = default_channel_for_target(eff_target)
                    eff_channel_explicit = False
                else:
                    eff_channel = cur_channel
                    eff_channel_explicit = cur_channel_explicit
            else:
                eff_channel = channel
                eff_channel_explicit = True
            eff_confirm = cur_confirm if confirm_after_minutes is _UNSET else confirm_after_minutes
            norm_action, norm_channel, norm_confirm = validate_reminder_options(
                eff_target,
                action=eff_action,
                channel=eff_channel,
                confirm_after_minutes=eff_confirm,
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
                clean_when = normalized_when
                row.condition_kind = cond_kind
                row.condition_ref = cond_ref
                row.next_due_at = next_due
            if (
                when is not _UNSET
                or action is not _UNSET
                or channel is not _UNSET
                or confirm_after_minutes is not _UNSET
                or target is not _UNSET
            ):
                row.when = _encode_when(
                    clean_when,
                    target=row.target,
                    action=norm_action,
                    channel=norm_channel,
                    channel_explicit=eff_channel_explicit,
                    confirm_after_minutes=norm_confirm,
                    last_delivery_id=cur_last_delivery_id,
                    last_receipt=cur_last_receipt,
                )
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
                        clean_when, after=ts, created_at=row.created_at
                    )
                row.active = active
            row.updated_at = ts
            session.flush()
            return _to_reminder(row)

        result = run_write_transaction(self._writes, "attention_reminder_update", write)
        assert previous_schedule is not None
        if previous_schedule != (
            result.target,
            result.next_due_at,
            result.active,
            result.condition_kind,
        ):
            for affected_target in {previous_schedule[0], result.target}:
                session_live_state.note_reminder_liveness(affected_target)
        return result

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
        delivery_target: str | None = None,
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
        enqueue_target, enqueue_mode = _delivery_route_for_reminder(
            reminder, delivery_target=delivery_target
        )
        validate_target(enqueue_target)
        slot = occurrence if enqueue_mode == "digest" else window_slot(occurrence, window_minutes)
        dedupe_key = f"reminder:{reminder.id}:{int(occurrence)}"
        delivery_text = format_reminder_delivery_text(reminder, delivery_target=enqueue_target)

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
                target=enqueue_target,
                kind="reminder",
                text=delivery_text,
                ref=reminder.ref,
                due_at=occurrence,
                window_at=slot,
                urgency="normal",
                mode=enqueue_mode,
                dedupe_key=dedupe_key,
                reminder_id=reminder.id,
                created_actor=reminder.created_actor,
                now=now,
            )

        result = run_write_transaction(self._writes, "attention_reminder_advance", write)
        if result is not None:
            with workspace_scope(reminder.workspace_id):
                session_live_state.note_reminder_liveness(reminder.target)
        return result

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
        delivery_target: str | None = None,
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
        enqueue_target, enqueue_mode = _delivery_route_for_reminder(
            reminder, delivery_target=delivery_target
        )
        validate_target(enqueue_target)
        slot = now if enqueue_mode == "digest" else window_slot(now, window_minutes)
        dedupe_key = f"condition:{reminder.id}:{int(occurrence)}"
        ref_value = _condition_delivery_ref(reminder)
        delivery_text = format_reminder_delivery_text(reminder, delivery_target=enqueue_target)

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
                target=enqueue_target,
                kind="condition",
                text=delivery_text,
                ref=ref_value,
                due_at=now,
                window_at=slot,
                urgency="normal",
                mode=enqueue_mode,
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
        delivery_target: str | None = None,
    ) -> Delivery | None:
        """Fire an event-driven condition atomically, deactivating unless ``repeat`` is True."""
        repeat = bool(reminder.when.get("repeat"))
        enqueue_target, enqueue_mode = _delivery_route_for_reminder(
            reminder, delivery_target=delivery_target
        )
        validate_target(enqueue_target)
        slot = now if enqueue_mode == "digest" else window_slot(now, window_minutes)
        ref_value = _condition_delivery_ref(reminder)
        delivery_text = format_reminder_delivery_text(reminder, delivery_target=enqueue_target)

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
                target=enqueue_target,
                kind="condition",
                text=delivery_text,
                ref=ref_value,
                due_at=now,
                window_at=slot,
                urgency="normal",
                mode=enqueue_mode,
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

        changed = run_write_transaction(self._writes, "attention_reminder_move_target", write)
        if changed:
            with workspace_scope(workspace_id):
                session_live_state.note_reminder_liveness(old_target)
                session_live_state.note_reminder_liveness(new_target)
        return changed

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

        changed = run_write_transaction(self._writes, "attention_reminder_deactivate_dead", write)
        if changed:
            with workspace_scope(workspace_id):
                session_live_state.note_reminder_liveness(old_target)
        return changed

    def _update_reminder_meta_in_session(
        self,
        row: SqlAttentionReminder,
        *,
        last_delivery_id: str | None = _UNSET,
        last_receipt: Mapping[str, Any] | None = _UNSET,
        now: float,
    ) -> None:
        (
            clean_when,
            action,
            channel,
            channel_explicit,
            confirm_after,
            cur_last_delivery_id,
            cur_last_receipt,
        ) = _decode_when(row.when, target=row.target)
        next_deliv_id = cur_last_delivery_id if last_delivery_id is _UNSET else last_delivery_id
        next_rcpt = cur_last_receipt if last_receipt is _UNSET else last_receipt
        row.when = _encode_when(
            clean_when,
            target=row.target,
            action=action,
            channel=channel,
            channel_explicit=channel_explicit,
            confirm_after_minutes=confirm_after,
            last_delivery_id=next_deliv_id,
            last_receipt=next_rcpt,
        )
        row.updated_at = now

    def record_digest_batch_items_in_session(
        self,
        session: Session,
        *,
        workspace_id: int,
        owner: str,
        digest_delivery_id: str,
        reminder_delivery_ids: Sequence[str],
        now: float,
    ) -> None:
        """Attach folded reminder delivery IDs to a pending session-digest wake delivery."""
        if not reminder_delivery_ids:
            return
        ref_key = f"{DIGEST_BATCH_REF_PREFIX}{digest_delivery_id}"
        existing = session.get(
            SqlTaskBoardAttentionEvent,
            (workspace_id, owner, ref_key, "items"),
        )
        if existing is None:
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=workspace_id,
                    owner_id=owner,
                    ref=ref_key,
                    event_id="items",
                    time=now,
                    actor="system",
                    kind=DIGEST_ITEMS_EVENT_KIND,
                    payload={"delivery_ids": list(reminder_delivery_ids)},
                )
            )
            session.flush()

    def schedule_receipt_timeout_in_session(
        self,
        session: Session,
        deliveries: Sequence[Delivery],
        *,
        now: float,
    ) -> builtins.list[Delivery]:
        """Record latest delivery ID and schedule confirmation deadlines atomically."""
        eligible = [d for d in deliveries if d.kind in {"reminder", "condition"} and d.reminder_id]
        if not eligible:
            return []
        rem_ids = sorted({d.reminder_id for d in eligible if d.reminder_id})
        workspace_id = eligible[0].workspace_id
        rem_rows = {
            row.id: row
            for row in session.scalars(
                select(SqlAttentionReminder)
                .where(
                    SqlAttentionReminder.workspace_id == workspace_id,
                    SqlAttentionReminder.id.in_(rem_ids),
                )
                .order_by(SqlAttentionReminder.id)
                .with_for_update()
            )
        }
        scheduled: builtins.list[Delivery] = []
        for deliv in eligible:
            assert deliv.reminder_id is not None
            rem_row = rem_rows.get(deliv.reminder_id)
            if rem_row is None:
                continue
            rem = _to_reminder(rem_row)
            self._update_reminder_meta_in_session(rem_row, last_delivery_id=deliv.id, now=now)
            if rem.confirm_after_minutes is None:
                continue
            deadline = now + rem.confirm_after_minutes * 60
            timeout_text = (
                f"Unconfirmed reminder after {rem.confirm_after_minutes}m "
                f"({deliv.target}): {deliv.text}"
            )
            if len(timeout_text) > MAX_DELIVERY_TEXT_LEN:
                timeout_text = timeout_text[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
            scheduled.append(
                self.hub.enqueue_in_session(
                    session,
                    owner=deliv.owner_id,
                    target="user",
                    kind="receipt_timeout",
                    text=timeout_text,
                    ref=deliv.ref,
                    due_at=deadline,
                    window_at=deadline,
                    urgency="normal",
                    mode="wake",
                    dedupe_key=f"receipt_timeout:{deliv.id}",
                    reminder_id=deliv.reminder_id,
                    created_actor=deliv.created_actor,
                    now=now,
                )
            )
        session.flush()
        return scheduled

    def record_receipt_missed_in_session(
        self,
        session: Session,
        deliveries: Sequence[Delivery],
        *,
        now: float,
    ) -> int:
        """Record durable unconfirmed events and active unconfirmed index rows atomically."""
        timeouts = [d for d in deliveries if d.kind == "receipt_timeout"]
        if not timeouts:
            return 0
        added = 0
        rem_ids = sorted({d.reminder_id for d in timeouts if d.reminder_id})
        rem_rows: dict[str, SqlAttentionReminder] = {}
        if rem_ids:
            rem_rows = {
                row.id: row
                for row in session.scalars(
                    select(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == timeouts[0].workspace_id,
                        SqlAttentionReminder.id.in_(rem_ids),
                    )
                    .order_by(SqlAttentionReminder.id)
                    .with_for_update()
                )
            }
        for deliv in timeouts:
            source_delivery_id = (
                deliv.dedupe_key.removeprefix("receipt_timeout:")
                if deliv.dedupe_key and deliv.dedupe_key.startswith("receipt_timeout:")
                else deliv.id
            )
            ref_key = (
                deliv.ref
                or (f"reminder:{deliv.reminder_id}" if deliv.reminder_id else None)
                or f"delivery:{source_delivery_id}"
            )
            event_id = f"rcpt_miss:{source_delivery_id}"[:128]
            payload = {
                "reminder_id": deliv.reminder_id,
                "delivery_id": source_delivery_id,
                "ref": deliv.ref,
                "target": deliv.target,
                "deadline_at": deliv.due_at,
                "text": deliv.text,
            }
            existing = session.get(
                SqlTaskBoardAttentionEvent,
                (deliv.workspace_id, deliv.owner_id, ref_key, event_id),
            )
            if existing is None:
                session.add(
                    SqlTaskBoardAttentionEvent(
                        workspace_id=deliv.workspace_id,
                        owner_id=deliv.owner_id,
                        ref=ref_key,
                        event_id=event_id,
                        time=now,
                        actor="system",
                        kind=RECEIPT_MISSED_EVENT_KIND,
                        payload=payload,
                    )
                )
                added += 1
            idx_key = (
                deliv.workspace_id,
                deliv.owner_id,
                UNCONFIRMED_INDEX_REF,
                source_delivery_id[:128],
            )
            if session.get(SqlTaskBoardAttentionEvent, idx_key) is None:
                session.add(
                    SqlTaskBoardAttentionEvent(
                        workspace_id=deliv.workspace_id,
                        owner_id=deliv.owner_id,
                        ref=UNCONFIRMED_INDEX_REF,
                        event_id=source_delivery_id[:128],
                        time=now,
                        actor="system",
                        kind=RECEIPT_MISSED_EVENT_KIND,
                        payload=payload,
                    )
                )
            missed_summary = {
                "event_id": event_id,
                "reminder_id": deliv.reminder_id,
                "delivery_id": source_delivery_id,
                "ref": deliv.ref,
                "status": "unconfirmed",
                "time": now,
                "deadline_at": deliv.due_at,
                "target": deliv.target,
                "text": deliv.text,
            }
            by_deliv_miss_key = (
                deliv.workspace_id,
                deliv.owner_id,
                RECEIPT_BY_DELIVERY_REF,
                source_delivery_id[:128],
            )
            if session.get(SqlTaskBoardAttentionEvent, by_deliv_miss_key) is None:
                session.add(
                    SqlTaskBoardAttentionEvent(
                        workspace_id=deliv.workspace_id,
                        owner_id=deliv.owner_id,
                        ref=RECEIPT_BY_DELIVERY_REF,
                        event_id=source_delivery_id[:128],
                        time=now,
                        actor="system",
                        kind=RECEIPT_MISSED_EVENT_KIND,
                        payload=missed_summary,
                    )
                )
            if deliv.reminder_id and deliv.reminder_id in rem_rows:
                rem_row = rem_rows[deliv.reminder_id]
                cur = _to_reminder(rem_row)
                if cur.last_delivery_id in (None, source_delivery_id) and (
                    cur.last_receipt is None or float(cur.last_receipt.get("time", 0.0)) < now
                ):
                    self._update_reminder_meta_in_session(
                        rem_row,
                        last_receipt=missed_summary,
                        now=now,
                    )
        session.flush()
        return added

    def on_deliveries_finalized_in_session(
        self,
        session: Session,
        deliveries: Sequence[Delivery],
        *,
        now: float,
    ) -> None:
        """Apply atomic post-delivery state inside the hub finalization transaction."""
        if not deliveries:
            return
        expanded: builtins.list[Delivery] = list(deliveries)
        for deliv in deliveries:
            if deliv.kind != "digest":
                continue
            marker = session.get(
                SqlTaskBoardAttentionEvent,
                (
                    deliv.workspace_id,
                    deliv.owner_id,
                    f"{DIGEST_BATCH_REF_PREFIX}{deliv.id}",
                    "items",
                ),
            )
            if marker is None:
                continue
            folded_ids = [
                str(item_id)
                for item_id in (marker.payload or {}).get("delivery_ids", [])
                if isinstance(item_id, str) and item_id
            ]
            if folded_ids:
                folded_rows = list(
                    session.scalars(
                        select(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == deliv.workspace_id,
                            SqlAttentionDelivery.owner_id == deliv.owner_id,
                            SqlAttentionDelivery.id.in_(folded_ids),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_owner == "digest_batch",
                            SqlAttentionDelivery.batch_id == deliv.id,
                        )
                        .order_by(SqlAttentionDelivery.id)
                        .with_for_update()
                    )
                )
                for child in folded_rows:
                    child.state = "delivered"
                    child.delivered_at = now
                    child.lease_owner = None
                    child.lease_token = None
                    child.lease_until = None
                    child.updated_at = now
                if folded_rows:
                    session.flush()
                    expanded.extend(_to_delivery(row) for row in folded_rows)
            session.delete(marker)
        self.schedule_receipt_timeout_in_session(session, expanded, now=now)
        self.record_receipt_missed_in_session(session, expanded, now=now)

    def list_unconfirmed_deliveries(
        self, owner: str, *, limit: int = 100
    ) -> builtins.list[dict[str, Any]]:
        """Read bounded active unconfirmed reminder escalations via PK prefix."""
        workspace_id = current_workspace_id()
        with self._reads("attention_unconfirmed_list") as session:
            # Order by PK suffix (event_id) so the planner seeks the PK prefix
            # (workspace_id, owner_id, UNCONFIRMED_INDEX_REF) instead of walking the time index.
            rows = session.scalars(
                select(SqlTaskBoardAttentionEvent)
                .where(
                    SqlTaskBoardAttentionEvent.workspace_id == workspace_id,
                    SqlTaskBoardAttentionEvent.owner_id == owner,
                    SqlTaskBoardAttentionEvent.ref == UNCONFIRMED_INDEX_REF,
                )
                .order_by(SqlTaskBoardAttentionEvent.event_id.desc())
                .limit(limit)
            )
            result: builtins.list[dict[str, Any]] = []
            for row in rows:
                payload = dict(row.payload or {})
                result.append(
                    {
                        "event_id": f"rcpt_miss:{row.event_id}",
                        "reminder_id": payload.get("reminder_id"),
                        "delivery_id": payload.get("delivery_id") or row.event_id,
                        "ref": payload.get("ref"),
                        "status": "unconfirmed",
                        "time": float(row.time),
                        "deadline_at": payload.get("deadline_at"),
                        "target": payload.get("target"),
                        "text": payload.get("text"),
                    }
                )
            result.sort(key=lambda item: (-float(item["time"]), str(item["delivery_id"])))
            return result

    def record_receipt(
        self,
        owner: str,
        actor: str,
        *,
        status: str,
        delivery_id: str | None = None,
        reminder_id: str | None = None,
        note: str | None = None,
        snooze_minutes: int | None = None,
        snooze_until: float | str | None = None,
        conversation_store: Any | None = None,
        permission_store: Any | None = None,
        project_store: Any | None = None,
        window_minutes: int = 30,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a receipt for one delivered reminder occurrence and notify the sender."""
        if not isinstance(status, str) or status not in RECEIPT_STATUSES:
            raise ReportError("bad_value", "status", "status must be seen, done, or snoozed")
        if not delivery_id and not reminder_id:
            raise ReportError("bad_value", "delivery_id", "Provide delivery_id or reminder_id")
        clean_note: str | None = None
        if note is not None:
            if not isinstance(note, str) or len(note) > MAX_RECEIPT_NOTE_LEN:
                raise ReportError(
                    "bad_value", "note", f"note must be at most {MAX_RECEIPT_NOTE_LEN} characters"
                )
            clean_note = note.strip() or None

        ts = time.time() if now is None else float(now)
        snooze_at: float | None = None
        if status == "snoozed":
            if snooze_until is not None:
                snooze_at = _parse_epoch_or_iso(snooze_until, "snooze_until")
                if snooze_at <= ts:
                    raise ReportError(
                        "bad_value", "snooze_until", "snooze_until must be in the future"
                    )
            else:
                mins = DEFAULT_SNOOZE_MINUTES if snooze_minutes is None else snooze_minutes
                if type(mins) is not int or not MIN_SNOOZE_MINUTES <= mins <= MAX_SNOOZE_MINUTES:
                    raise ReportError(
                        "bad_value",
                        "snooze_minutes",
                        (
                            f"snooze_minutes must be between "
                            f"{MIN_SNOOZE_MINUTES} and {MAX_SNOOZE_MINUTES}"
                        ),
                    )
                snooze_at = ts + mins * 60
        elif snooze_minutes is not None or snooze_until is not None:
            raise ReportError(
                "bad_value", "snooze_minutes", "snooze options apply only when status is snoozed"
            )

        workspace_id = current_workspace_id()

        class _RetryShorthand(Exception):
            def __init__(self, next_deliv_id: str) -> None:
                super().__init__(next_deliv_id)
                self.next_deliv_id = next_deliv_id

        forced_deliv_id: str | None = delivery_id

        def write(session: Session) -> dict[str, Any]:
            # Resolve reminder_id shorthand to its latest delivered occurrence first, then lock
            # SqlAttentionDelivery (target + timeout, ascending id) BEFORE SqlAttentionReminder
            # to match hub finalization's lock order and prevent AB-BA deadlocks on PostgreSQL.
            target_deliv_id = forced_deliv_id
            if target_deliv_id is None:
                assert reminder_id is not None
                peek_rem = session.scalar(
                    select(SqlAttentionReminder).where(
                        SqlAttentionReminder.workspace_id == workspace_id,
                        SqlAttentionReminder.owner_id == owner,
                        SqlAttentionReminder.id == reminder_id,
                    )
                )
                if peek_rem is None:
                    raise ReportError("not_found", "reminder_id", "Reminder not found", status=404)
                resolved_last = _to_reminder(peek_rem).last_delivery_id
                if not resolved_last:
                    resolved_last = session.scalar(
                        select(SqlAttentionDelivery.id)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.owner_id == owner,
                            SqlAttentionDelivery.reminder_id == reminder_id,
                            SqlAttentionDelivery.state == "delivered",
                            SqlAttentionDelivery.kind.in_(("reminder", "condition")),
                        )
                        .order_by(
                            SqlAttentionDelivery.delivered_at.desc(),
                            SqlAttentionDelivery.id.desc(),
                        )
                        .limit(1)
                    )
                if not resolved_last:
                    raise ReportError(
                        "invalid_state",
                        "reminder_id",
                        "Reminder has no delivered occurrence to acknowledge",
                        status=409,
                    )
                target_deliv_id = resolved_last

            timeout_dedupe = f"receipt_timeout:{target_deliv_id}"
            locked_deliveries = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.owner_id == owner,
                        or_(
                            SqlAttentionDelivery.id == target_deliv_id,
                            SqlAttentionDelivery.dedupe_key == timeout_dedupe,
                        ),
                    )
                    .order_by(SqlAttentionDelivery.id)
                    .with_for_update()
                )
            )
            deliv_row = next((row for row in locked_deliveries if row.id == target_deliv_id), None)
            timeout_row = next(
                (row for row in locked_deliveries if row.dedupe_key == timeout_dedupe), None
            )
            if deliv_row is None:
                raise ReportError("not_found", "delivery_id", "Delivery not found", status=404)
            if deliv_row.kind not in {"reminder", "condition"}:
                raise ReportError(
                    "bad_value",
                    "delivery_id",
                    "Receipts apply only to reminder or condition deliveries",
                )
            if deliv_row.state != "delivered":
                raise ReportError(
                    "invalid_state",
                    "delivery_id",
                    "Delivery has not been delivered yet",
                    status=409,
                )
            if reminder_id is not None and deliv_row.reminder_id != reminder_id:
                raise ReportError(
                    "bad_value", "delivery_id", "Delivery does not belong to reminder_id"
                )

            eff_rem_id = reminder_id or deliv_row.reminder_id
            rem_row: SqlAttentionReminder | None = None
            if eff_rem_id:
                rem_row = session.scalar(
                    select(SqlAttentionReminder)
                    .where(
                        SqlAttentionReminder.workspace_id == workspace_id,
                        SqlAttentionReminder.owner_id == owner,
                        SqlAttentionReminder.id == eff_rem_id,
                    )
                    .with_for_update()
                )
                if rem_row is None and reminder_id is not None:
                    raise ReportError("not_found", "reminder_id", "Reminder not found", status=404)

            rem = _to_reminder(rem_row) if rem_row is not None else None
            if (
                delivery_id is None
                and rem is not None
                and rem.last_delivery_id
                and rem.last_delivery_id != deliv_row.id
            ):
                raise _RetryShorthand(rem.last_delivery_id)
            eff_deliv_id = deliv_row.id
            task_ref = deliv_row.ref or (rem.ref if rem is not None else None)
            ref_key = (
                task_ref
                or (f"reminder:{eff_rem_id}" if eff_rem_id else None)
                or f"delivery:{eff_deliv_id}"
            )
            sender = deliv_row.created_actor or (
                rem.created_actor if rem is not None else "system"
            )
            eff_target = deliv_row.target
            base_text = deliv_row.text

            event_id = f"rcpt:{uuid.uuid4().hex}"
            receipt_summary = {
                "event_id": event_id,
                "reminder_id": eff_rem_id,
                "delivery_id": eff_deliv_id,
                "ref": task_ref,
                "status": status,
                "actor": actor,
                "time": ts,
                "note": clean_note,
                "snooze_until": snooze_at,
            }
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=workspace_id,
                    owner_id=owner,
                    ref=ref_key,
                    event_id=event_id,
                    time=ts,
                    actor=actor,
                    kind=RECEIPT_EVENT_KIND,
                    payload={
                        "reminder_id": eff_rem_id,
                        "delivery_id": eff_deliv_id,
                        "status": status,
                        "note": clean_note,
                        "sender": sender,
                        "target": eff_target,
                        "snooze_until": snooze_at,
                    },
                )
            )

            # Cancel only this occurrence's already-locked confirmation deadline (same lock order).
            if timeout_row is not None and timeout_row.state in ("pending", "leased"):
                timeout_row.state = "cancelled"
                timeout_row.lease_owner = None
                timeout_row.lease_token = None
                timeout_row.lease_until = None
                timeout_row.updated_at = ts

            # Upsert latest receipt per delivery_id for O(1) schedule history PK lookup.
            by_deliv_key = (workspace_id, owner, RECEIPT_BY_DELIVERY_REF, eff_deliv_id[:128])
            by_deliv_row = session.get(SqlTaskBoardAttentionEvent, by_deliv_key)
            if by_deliv_row is None:
                session.add(
                    SqlTaskBoardAttentionEvent(
                        workspace_id=workspace_id,
                        owner_id=owner,
                        ref=RECEIPT_BY_DELIVERY_REF,
                        event_id=eff_deliv_id[:128],
                        time=ts,
                        actor=actor,
                        kind=RECEIPT_EVENT_KIND,
                        payload=receipt_summary,
                    )
                )
            else:
                by_deliv_row.time = ts
                by_deliv_row.actor = actor
                by_deliv_row.kind = RECEIPT_EVENT_KIND
                by_deliv_row.payload = receipt_summary

            # Clear this occurrence from the active unconfirmed index by primary key.
            idx_row = session.get(
                SqlTaskBoardAttentionEvent,
                (workspace_id, owner, UNCONFIRMED_INDEX_REF, eff_deliv_id[:128]),
            )
            if idx_row is not None:
                session.delete(idx_row)

            # Delivery finalization owns last_delivery_id; only refresh last_receipt when
            # acknowledging the reminder's latest occurrence (or a legacy row without pointer).
            if rem_row is not None and (
                rem is None or rem.last_delivery_id in (None, eff_deliv_id)
            ):
                self._update_reminder_meta_in_session(
                    rem_row,
                    last_receipt=receipt_summary,
                    now=ts,
                )

            snooze_delivery_id: str | None = None
            if status == "snoozed" and snooze_at is not None:
                if rem is not None and rem.channel == "inbox":
                    snooze_target = "user"
                elif (
                    rem is not None
                    and rem.target.startswith("coordinator:")
                    and conversation_store is not None
                ):
                    from omnigent.server.attention.star import resolve_coordinator_session

                    live_coord = resolve_coordinator_session(
                        owner,
                        rem.target.removeprefix("coordinator:"),
                        project_store=project_store,
                        conversation_store=conversation_store,
                        permission_store=permission_store,
                    )
                    snooze_target = (
                        f"session:{live_coord}" if live_coord is not None else deliv_row.target
                    )
                else:
                    snooze_target = deliv_row.target
                is_digest = rem is not None and rem.channel == "daily_digest"
                snooze_mode = "digest" if is_digest else "wake"
                snooze_slot = (
                    snooze_at
                    if snooze_mode == "digest"
                    else window_slot(snooze_at, window_minutes)
                )
                snooze_deliv = self.hub.enqueue_in_session(
                    session,
                    owner=owner,
                    target=snooze_target,
                    kind="reminder",
                    text=base_text,
                    ref=task_ref,
                    due_at=snooze_at,
                    window_at=snooze_slot,
                    urgency="normal",
                    mode=snooze_mode,
                    dedupe_key=bounded_dedupe_key("snooze", eff_deliv_id, str(int(snooze_at))),
                    reminder_id=eff_rem_id,
                    created_actor=sender,
                    now=ts,
                )
                snooze_delivery_id = snooze_deliv.id

            sender_notified = False
            if sender != actor and sender != "system":
                notify_target: str | None = None
                if sender.startswith("session:"):
                    sender_sid = sender.removeprefix("session:")
                    if conversation_store is not None:
                        from omnigent.server.attention.star import follow_successor

                        live_sid = follow_successor(
                            conversation_store,
                            sender_sid,
                            owner=owner,
                            permission_store=permission_store,
                        )
                        notify_target = f"session:{live_sid}" if live_sid is not None else "user"
                    else:
                        notify_target = sender
                elif sender.startswith(("user:", "key:")):
                    notify_target = "user"
                if notify_target is not None:
                    summary = f"Receipt ({status}) from {actor}: {base_text}"
                    if clean_note:
                        summary = f"{summary} — {clean_note}"
                    if len(summary) > MAX_DELIVERY_TEXT_LEN:
                        summary = summary[: MAX_DELIVERY_TEXT_LEN - 1] + "…"
                    self.hub.enqueue_in_session(
                        session,
                        owner=owner,
                        target=notify_target,
                        kind="receipt",
                        text=summary,
                        ref=task_ref,
                        due_at=ts,
                        window_at=window_slot(ts, window_minutes),
                        urgency="normal",
                        mode="wake",
                        dedupe_key=f"receipt:{event_id}",
                        reminder_id=eff_rem_id,
                        created_actor=actor,
                        now=ts,
                    )
                    sender_notified = True

            session.flush()
            return {
                "event_id": event_id,
                "reminder_id": eff_rem_id,
                "delivery_id": eff_deliv_id,
                "ref": task_ref,
                "status": status,
                "actor": actor,
                "sender": sender,
                "time": ts,
                "note": clean_note,
                "snooze_until": snooze_at,
                "sender_notified": sender_notified,
                "snooze_delivery_id": snooze_delivery_id,
            }

        for _attempt in range(2):
            try:
                return run_write_transaction(self._writes, "attention_reminder_receipt", write)
            except _RetryShorthand as retry:
                forced_deliv_id = retry.next_deliv_id
        return run_write_transaction(self._writes, "attention_reminder_receipt", write)

    def list_receipts_for_deliveries(
        self, owner: str, delivery_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Batch-load latest receipts for specific delivery IDs via primary-key lookup."""
        unique_ids = sorted({did[:128] for did in delivery_ids if did})
        if not unique_ids:
            return {}
        workspace_id = current_workspace_id()
        result: dict[str, dict[str, Any]] = {}
        with self._reads("attention_receipt_by_delivery") as session:
            for idx in range(0, len(unique_ids), 200):
                chunk = unique_ids[idx : idx + 200]
                rows = session.scalars(
                    select(SqlTaskBoardAttentionEvent).where(
                        SqlTaskBoardAttentionEvent.workspace_id == workspace_id,
                        SqlTaskBoardAttentionEvent.owner_id == owner,
                        SqlTaskBoardAttentionEvent.ref == RECEIPT_BY_DELIVERY_REF,
                        SqlTaskBoardAttentionEvent.event_id.in_(chunk),
                    )
                )
                for row in rows:
                    payload = dict(row.payload or {})
                    did = str(payload.get("delivery_id") or row.event_id)
                    result[did] = payload
        return result

    def list_receipts_for_refs(
        self, owner: str, refs: Sequence[str]
    ) -> dict[str, builtins.list[tuple[str, str, float, str, dict[str, Any]]]]:
        """Batch-load reminder receipt and missed-confirmation events for ``refs``."""
        return self.hub.list_durable_events_for_refs_kinds(
            owner,
            refs,
            kinds=(RECEIPT_EVENT_KIND, RECEIPT_MISSED_EVENT_KIND),
        )


def _summarize_receipt_events(
    receipt_events: Mapping[str, Sequence[tuple[str, str, float, str, dict[str, Any]]]] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Summarize latest receipts by reminder_id, by delivery_id, and active unconfirmed rows."""
    by_reminder: dict[str, dict[str, Any]] = {}
    by_delivery: dict[str, dict[str, Any]] = {}
    missed_by_delivery: dict[str, dict[str, Any]] = {}
    if not receipt_events:
        return by_reminder, by_delivery, []
    for ref_key, rows in receipt_events.items():
        for event_id, kind, ev_time, actor, payload in rows:
            rem_id = payload.get("reminder_id")
            deliv_id = payload.get("delivery_id")
            if kind == RECEIPT_EVENT_KIND:
                entry = {
                    "event_id": event_id,
                    "reminder_id": rem_id,
                    "delivery_id": deliv_id,
                    "ref": None if ref_key.startswith(("reminder:", "delivery:")) else ref_key,
                    "status": payload.get("status"),
                    "actor": actor,
                    "time": ev_time,
                    "note": payload.get("note"),
                    "snooze_until": payload.get("snooze_until"),
                }
                if isinstance(deliv_id, str) and deliv_id:
                    prev_d = by_delivery.get(deliv_id)
                    if prev_d is None or ev_time >= prev_d["time"]:
                        by_delivery[deliv_id] = entry
                if isinstance(rem_id, str) and rem_id:
                    prev_r = by_reminder.get(rem_id)
                    if prev_r is None or ev_time >= prev_r["time"]:
                        by_reminder[rem_id] = entry
            elif kind == RECEIPT_MISSED_EVENT_KIND:
                if isinstance(deliv_id, str) and deliv_id:
                    missed_by_delivery[deliv_id] = {
                        "event_id": event_id,
                        "reminder_id": rem_id,
                        "delivery_id": deliv_id,
                        "ref": None if ref_key.startswith(("reminder:", "delivery:")) else ref_key,
                        "status": "unconfirmed",
                        "time": ev_time,
                        "deadline_at": payload.get("deadline_at"),
                        "target": payload.get("target"),
                        "text": payload.get("text"),
                    }
    unconfirmed: list[dict[str, Any]] = []
    for deliv_id, missed in missed_by_delivery.items():
        latest_d = by_delivery.get(deliv_id)
        rem_id = missed.get("reminder_id")
        latest_r = by_reminder.get(rem_id) if isinstance(rem_id, str) else None
        cleared = (latest_d is not None and latest_d["time"] >= missed["time"]) or (
            latest_r is not None
            and latest_r.get("delivery_id") in {None, deliv_id}
            and latest_r["time"] >= missed["time"]
        )
        if not cleared:
            unconfirmed.append(missed)
            by_delivery.setdefault(deliv_id, missed)
            if isinstance(rem_id, str) and rem_id:
                prev_r = by_reminder.get(rem_id)
                if prev_r is None or missed["time"] > prev_r["time"]:
                    by_reminder[rem_id] = missed
    unconfirmed.sort(key=lambda row: (-float(row["time"]), str(row["delivery_id"])))
    return by_reminder, by_delivery, unconfirmed


def build_unified_schedule(
    *,
    reminders: Sequence[Reminder],
    deliveries: Sequence[Delivery],
    scheduled_tasks: Sequence[ScheduledTask] = (),
    conversation: Conversation | None = None,
    target: str | None = None,
    receipt_events: Mapping[str, Sequence[tuple[str, str, float, str, dict[str, Any]]]]
    | None = None,
    receipt_by_delivery: Mapping[str, Mapping[str, Any]] | None = None,
    unconfirmed_deliveries: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the unified schedule across reminders, deliveries, scheduled tasks, and check-ins."""
    receipt_by_rem, receipt_by_deliv, ev_unconfirmed = _summarize_receipt_events(receipt_events)
    if receipt_by_delivery:
        for did, rcpt in receipt_by_delivery.items():
            receipt_by_deliv[did] = dict(rcpt)
    unconfirmed = (
        [dict(item) for item in unconfirmed_deliveries]
        if unconfirmed_deliveries is not None
        else ev_unconfirmed
    )
    rem_by_id = {r.id: r for r in reminders}
    items: list[dict[str, Any]] = []

    reminder_dicts: list[dict[str, Any]] = []
    for rem in reminders:
        last_receipt = receipt_by_rem.get(rem.id) or rem.last_receipt
        rem_dict = {**rem.to_dict(), "last_receipt": last_receipt}
        reminder_dicts.append(rem_dict)
        items.append(
            {
                "id": rem.id,
                "origin": "attention_reminder",
                "kind": "condition" if rem.condition_kind else "reminder",
                "target": rem.target,
                "ref": rem.ref,
                "text": rem.text,
                "action": rem.action,
                "channel": rem.channel,
                "confirm_after_minutes": rem.confirm_after_minutes,
                "last_delivery_id": rem.last_delivery_id,
                "last_receipt": last_receipt,
                "next_fire_at": rem.next_due_at,
                "state": "active" if rem.active else "inactive",
                "can_merge": False,
                "when": rem.when,
            }
        )

    delivery_dicts: list[dict[str, Any]] = []
    for deliv in deliveries:
        receipt = receipt_by_deliv.get(deliv.id)
        parent_rem = rem_by_id.get(deliv.reminder_id) if deliv.reminder_id else None
        deliv_dict = {**deliv.to_dict(), "receipt": receipt}
        delivery_dicts.append(deliv_dict)
        items.append(
            {
                "id": deliv.id,
                "origin": "attention_delivery",
                "kind": deliv.kind,
                "target": deliv.target,
                "ref": deliv.ref,
                "text": deliv.text,
                "reminder_id": deliv.reminder_id,
                "action": parent_rem.action if parent_rem is not None else None,
                "channel": parent_rem.channel if parent_rem is not None else None,
                "receipt": receipt,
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
        "reminders": reminder_dicts,
        "deliveries": delivery_dicts,
        "items": items,
        "unconfirmed_deliveries": unconfirmed,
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
