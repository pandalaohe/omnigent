"""Delivery queue, window-slot math, batch caps, leasing, and retention for the attention hub."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import time as dt_time
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import CursorResult, and_, delete, func, not_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlAttentionDelivery,
    SqlAttentionReminder,
    SqlTaskBoardAttentionEvent,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.task_board.models import ReportError
from omnigent.server.task_board.references import parse_ref
from omnigent.server.task_board.settings import PersonalAttentionSettings
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore

DELIVERY_KINDS = frozenset(
    {
        "reminder",
        "condition",
        "stall",
        "star",
        "star_list",
        "digest",
        "done_unticked",
        "merge",
        "receipt",
        "receipt_timeout",
    }
)
DELIVERY_URGENCIES = frozenset({"normal", "decision"})
DELIVERY_MODES = frozenset({"wake", "ride_along", "digest"})
DELIVERY_STATES = frozenset({"pending", "leased", "delivered", "expired", "cancelled", "failed"})
TERMINAL_DELIVERY_STATES = frozenset({"delivered", "expired", "cancelled", "failed"})

RETRY_BACKOFF_SECONDS = (60, 300, 900, 3600)
MAX_DELIVERY_ATTEMPTS = 5
EXPIRY_SECONDS = 24 * 3600
DIGEST_EXPIRY_SECONDS = 7 * 24 * 3600
DELIVERY_RETENTION_DAYS = 30
REMINDER_RETENTION_DAYS = 30
ATTENTION_EVENT_RETENTION_DAYS = 365
ATTENTION_EVENT_MAX_PER_REF = 500
MAX_DELIVERY_TEXT_LEN = 1000
MAX_USER_INBOX_BODY_BYTES = 12 * 1024
MAX_DEDUPE_KEY_LEN = 255
INTERNAL_ATTENTION_EVENT_KINDS = frozenset({"done_unticked", "stall_nudge"})


def bounded_dedupe_key(prefix: str, *parts: str) -> str:
    """Return a deterministic dedupe key within the 255-char DB bound."""
    raw = ":".join((prefix, *parts))
    if len(raw) <= MAX_DEDUPE_KEY_LEN:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}:sha256:{digest}"


@dataclass(frozen=True)
class Delivery:
    id: str
    workspace_id: int
    owner_id: str
    target: str
    kind: str
    reminder_id: str | None
    ref: str | None
    dedupe_key: str | None
    text: str
    due_at: float
    window_at: float
    urgency: str
    mode: str
    state: str
    attempts: int
    next_attempt_at: float
    lease_owner: str | None
    lease_token: str | None
    lease_until: float | None
    delivered_at: float | None
    batch_id: str | None
    created_actor: str
    created_at: float
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "kind": self.kind,
            "reminder_id": self.reminder_id,
            "ref": self.ref,
            "dedupe_key": self.dedupe_key,
            "text": self.text,
            "due_at": self.due_at,
            "window_at": self.window_at,
            "urgency": self.urgency,
            "mode": self.mode,
            "state": self.state,
            "attempts": self.attempts,
            "next_attempt_at": self.next_attempt_at,
            "delivered_at": self.delivered_at,
            "batch_id": self.batch_id,
            "created_actor": self.created_actor,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _to_delivery(row: SqlAttentionDelivery) -> Delivery:
    return Delivery(
        id=row.id,
        workspace_id=row.workspace_id,
        owner_id=row.owner_id,
        target=row.target,
        kind=row.kind,
        reminder_id=row.reminder_id,
        ref=row.ref,
        dedupe_key=row.dedupe_key,
        text=row.text,
        due_at=row.due_at,
        window_at=row.window_at,
        urgency=row.urgency,
        mode=row.mode,
        state=row.state,
        attempts=row.attempts,
        next_attempt_at=row.next_attempt_at,
        lease_owner=row.lease_owner,
        lease_token=row.lease_token,
        lease_until=row.lease_until,
        delivered_at=row.delivered_at,
        batch_id=row.batch_id,
        created_actor=row.created_actor,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _zone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def _parse_hhmm(value: str) -> dt_time:
    hour_s, minute_s = value.split(":", 1)
    return dt_time(int(hour_s), int(minute_s))


def window_slot(due_at: float, window_minutes: int = 30) -> float:
    """Align ``due_at`` upward to the next ``window_minutes`` boundary (:00/:30 for 30 min)."""
    if window_minutes < 1:
        raise ValueError("window_minutes must be >= 1")
    step = window_minutes * 60
    whole = math.floor(due_at)
    if due_at == whole and whole % step == 0:
        return float(whole)
    return float(((whole // step) + 1) * step)


def local_day_bounds(ts: float, timezone_name: str = "UTC") -> tuple[float, float]:
    """Return ``[start, next_day_start)`` UTC epoch seconds for the local day containing ``ts``."""
    tz = _zone(timezone_name)
    local = datetime.fromtimestamp(ts, tz)
    day_start = datetime(local.year, local.month, local.day, 0, 0, tzinfo=tz)
    next_day = local.date() + timedelta(days=1)
    next_start = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz)
    return day_start.timestamp(), next_start.timestamp()


def in_quiet_hours(ts: float, settings: PersonalAttentionSettings) -> bool:
    """Whether ``ts`` falls inside the owner's configured quiet hours."""
    quiet = settings.quiet_hours
    if not quiet.enabled:
        return False
    start = _parse_hhmm(quiet.start)
    end = _parse_hhmm(quiet.end)
    if start == end:
        return False
    local = datetime.fromtimestamp(ts, _zone(settings.timezone))
    current = local.time().replace(tzinfo=None)
    if start < end:
        return start <= current < end
    return current >= start or current < end


def next_quiet_end(ts: float, settings: PersonalAttentionSettings) -> float:
    """Return the epoch timestamp when the active quiet window ends (or ``ts`` if not quiet)."""
    if not in_quiet_hours(ts, settings):
        return ts
    tz = _zone(settings.timezone)
    local = datetime.fromtimestamp(ts, tz)
    start = _parse_hhmm(settings.quiet_hours.start)
    end = _parse_hhmm(settings.quiet_hours.end)
    current = local.time().replace(tzinfo=None)
    end_date = local.date()
    if start > end and current >= start:
        end_date = end_date + timedelta(days=1)
    end_dt = datetime(end_date.year, end_date.month, end_date.day, end.hour, end.minute, tzinfo=tz)
    return max(ts, end_dt.timestamp())


def format_wake_batch(batch: Sequence[Delivery], slot: float, timezone_name: str = "UTC") -> str:
    """Format a merged wake batch as one runtime notice message."""
    label = datetime.fromtimestamp(slot, _zone(timezone_name)).strftime("%H:%M")
    lines = [f"[System: attention {label}]"]
    ordered = sorted(batch, key=lambda item: (item.due_at, item.created_at, item.id))
    for item in ordered:
        suffix = f" (delivery_id: {item.id})" if item.kind in {"reminder", "condition"} else ""
        if item.ref:
            lines.append(f"- [{item.kind}] {item.ref}: {item.text}{suffix}")
        else:
            lines.append(f"- [{item.kind}] {item.text}{suffix}")
    return "\n".join(lines)


def _truncate_utf8(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: max(0, limit - 4)].decode("utf-8", errors="ignore") + "…"


def _format_user_inbox_chunk(ordered: Sequence[Delivery]) -> tuple[str, str]:
    if len(ordered) == 1:
        item = ordered[0]
        title = f"Attention {item.kind}"
        body = f"[{item.kind}] `{item.ref}`: {item.text}" if item.ref else item.text
        return title, _truncate_utf8(body, MAX_USER_INBOX_BODY_BYTES)
    lines = [
        f"- [{item.kind}] `{item.ref}`: {item.text}"
        if item.ref
        else f"- [{item.kind}] {item.text}"
        for item in ordered
    ]
    return f"Attention updates ({len(ordered)})", "\n".join(lines)


def split_user_inbox_batches(
    batch: Sequence[Delivery],
) -> list[tuple[list[Delivery], str, str]]:
    """Split user deliveries into Inbox-sized chunks so no delivery is silently omitted."""
    ordered = sorted(batch, key=lambda item: (item.due_at, item.created_at, item.id))
    if not ordered:
        return []
    chunks: list[tuple[list[Delivery], str, str]] = []
    current: list[Delivery] = []
    used_bytes = 0
    for item in ordered:
        line = (
            f"- [{item.kind}] `{item.ref}`: {item.text}"
            if item.ref
            else f"- [{item.kind}] {item.text}"
        )
        line_bytes = len(line.encode("utf-8"))
        sep = 1 if current else 0
        if current and used_bytes + sep + line_bytes > MAX_USER_INBOX_BODY_BYTES:
            title, body = _format_user_inbox_chunk(current)
            chunks.append((current, title, body))
            current = []
            used_bytes = 0
            sep = 0
        if not current and line_bytes > MAX_USER_INBOX_BODY_BYTES:
            title, body = _format_user_inbox_chunk([item])
            chunks.append(([item], title, body))
            continue
        current.append(item)
        used_bytes += sep + line_bytes
    if current:
        title, body = _format_user_inbox_chunk(current)
        chunks.append((current, title, body))
    return chunks


def format_user_inbox_batch(batch: Sequence[Delivery]) -> tuple[str, str]:
    """Format a user-targeted delivery batch for system Inbox posting within the 12 KB limit."""
    chunks = split_user_inbox_batches(batch)
    if not chunks:
        return "Attention updates (0)", ""
    _, title, body = chunks[0]
    return title, body


def validate_target(target: str) -> str:
    if target == "user":
        return target
    if target.startswith("session:"):
        session_id = target.removeprefix("session:")
        if session_id and len(session_id) <= 128 and "/" not in session_id:
            return target
    raise ReportError("bad_value", "target", "Expected 'user' or 'session:<id>'")


class AttentionHub:
    """Persistent delivery store, window/cap scheduler state, and housekeeping."""

    def __init__(self, storage_location: str) -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location)
        self._reads = make_named_managed_session_maker(
            self._engine, query_name_prefix="attention_hub"
        )
        self._writes = make_named_managed_session_maker(
            self._engine, query_name_prefix="attention_hub", immediate=True
        )

    def enqueue(
        self,
        owner: str,
        target: str,
        kind: str,
        text: str,
        *,
        ref: str | None = None,
        due_at: float | None = None,
        urgency: str = "normal",
        mode: str = "wake",
        dedupe_key: str | None = None,
        reminder_id: str | None = None,
        created_actor: str = "system",
        window_minutes: int = 30,
        now: float | None = None,
    ) -> Delivery:
        validate_target(target)
        if kind not in DELIVERY_KINDS:
            raise ReportError("bad_value", "kind", f"Unknown delivery kind {kind!r}")
        if urgency not in DELIVERY_URGENCIES:
            raise ReportError("bad_value", "urgency", f"Unknown urgency {urgency!r}")
        if mode not in DELIVERY_MODES:
            raise ReportError("bad_value", "mode", f"Unknown mode {mode!r}")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_DELIVERY_TEXT_LEN:
            raise ReportError(
                "bad_value", "text", f"Delivery text must be 1–{MAX_DELIVERY_TEXT_LEN} characters"
            )
        if ref is not None:
            parse_ref(ref)
        if dedupe_key is not None and (not dedupe_key or len(dedupe_key) > 255):
            raise ReportError("bad_value", "dedupe_key", "dedupe_key must be 1–255 characters")

        ts = time.time() if now is None else float(now)
        effective_due = ts if due_at is None else float(due_at)
        slot = (
            effective_due
            if urgency == "decision" or mode in {"ride_along", "digest"}
            else window_slot(effective_due, window_minutes)
        )
        return self._enqueue_in_tx(
            owner=owner,
            target=target,
            kind=kind,
            text=text,
            ref=ref,
            due_at=effective_due,
            window_at=slot,
            urgency=urgency,
            mode=mode,
            dedupe_key=dedupe_key,
            reminder_id=reminder_id,
            created_actor=created_actor,
            now=ts,
        )

    def list_durable_events(
        self, owner: str, ref: str, *, kind: str
    ) -> dict[str, tuple[float, dict[str, Any]]]:
        """Return durable internal event ledger rows ``event_id -> (time, payload)``."""
        workspace_id = current_workspace_id()
        with self._reads("attention_durable_events") as session:
            rows = session.scalars(
                select(SqlTaskBoardAttentionEvent).where(
                    SqlTaskBoardAttentionEvent.workspace_id == workspace_id,
                    SqlTaskBoardAttentionEvent.owner_id == owner,
                    SqlTaskBoardAttentionEvent.ref == ref,
                    SqlTaskBoardAttentionEvent.kind == kind,
                )
            )
            return {row.event_id: (float(row.time), dict(row.payload or {})) for row in rows}

    def list_durable_events_for_refs(
        self, owner: str, refs: Sequence[str], *, kind: str
    ) -> dict[str, dict[str, tuple[float, dict[str, Any]]]]:
        """Batch-load durable internal event rows ``ref -> {event_id: (time, payload)}``."""
        unique_refs = list(dict.fromkeys(ref for ref in refs if ref))
        if not unique_refs:
            return {}
        workspace_id = current_workspace_id()
        result: dict[str, dict[str, tuple[float, dict[str, Any]]]] = {}
        with self._reads("attention_durable_events_batch") as session:
            for offset in range(0, len(unique_refs), 250):
                chunk = unique_refs[offset : offset + 250]
                rows = session.scalars(
                    select(SqlTaskBoardAttentionEvent).where(
                        SqlTaskBoardAttentionEvent.workspace_id == workspace_id,
                        SqlTaskBoardAttentionEvent.owner_id == owner,
                        SqlTaskBoardAttentionEvent.ref.in_(chunk),
                        SqlTaskBoardAttentionEvent.kind == kind,
                    )
                )
                for row in rows:
                    result.setdefault(row.ref, {})[row.event_id] = (
                        float(row.time),
                        dict(row.payload or {}),
                    )
        return result

    def list_durable_events_for_refs_kinds(
        self, owner: str, refs: Sequence[str], *, kinds: Collection[str]
    ) -> dict[str, list[tuple[str, str, float, str, dict[str, Any]]]]:
        """Batch-load attention event rows ``ref -> [(event_id, kind, time, actor, payload)]``."""
        unique_refs = list(dict.fromkeys(ref for ref in refs if ref))
        sorted_kinds = sorted(kinds)
        if not unique_refs or not sorted_kinds:
            return {}
        workspace_id = current_workspace_id()
        result: dict[str, list[tuple[str, str, float, str, dict[str, Any]]]] = {}
        with self._reads("attention_durable_events_batch_kinds") as session:
            for offset in range(0, len(unique_refs), 250):
                chunk = unique_refs[offset : offset + 250]
                rows = session.scalars(
                    select(SqlTaskBoardAttentionEvent)
                    .where(
                        SqlTaskBoardAttentionEvent.workspace_id == workspace_id,
                        SqlTaskBoardAttentionEvent.owner_id == owner,
                        SqlTaskBoardAttentionEvent.ref.in_(chunk),
                        SqlTaskBoardAttentionEvent.kind.in_(sorted_kinds),
                    )
                    .order_by(
                        SqlTaskBoardAttentionEvent.time,
                        SqlTaskBoardAttentionEvent.event_id,
                    )
                )
                for row in rows:
                    result.setdefault(row.ref, []).append(
                        (
                            row.event_id,
                            row.kind,
                            float(row.time),
                            row.actor,
                            dict(row.payload or {}),
                        )
                    )
        return result

    def list_pending_digest_deliveries(
        self,
        owner: str,
        target: str,
        *,
        now: float | None = None,
        limit: int = 50,
    ) -> list[Delivery]:
        """List due pending digest-mode deliveries queued for ``(owner, target)``."""
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        with self._reads("attention_delivery_list_digest") as session:
            # Align WHERE + ORDER BY with ix_attention_deliveries_caps
            # (workspace_id, target, mode, state, window_at) so future/wake rows are never scanned.
            rows = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.target == target,
                        SqlAttentionDelivery.mode == "digest",
                        SqlAttentionDelivery.state == "pending",
                        SqlAttentionDelivery.window_at <= ts,
                        SqlAttentionDelivery.owner_id == owner,
                        SqlAttentionDelivery.due_at <= ts,
                    )
                    .order_by(SqlAttentionDelivery.window_at)
                    .limit(limit)
                )
            )
            deliveries = [_to_delivery(row) for row in rows]
            deliveries.sort(key=lambda d: (d.due_at, d.created_at, d.id))
            return deliveries

    def mark_digest_deliveries_delivered_in_session(
        self,
        session: Session,
        owner: str,
        delivery_ids: Sequence[str],
        *,
        batch_id: str,
        now: float,
    ) -> list[Delivery]:
        """Mark pending digest-mode deliveries delivered inside the digest transaction."""
        if not delivery_ids:
            return []
        workspace_id = current_workspace_id()
        locked = list(
            session.scalars(
                select(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.id.in_(list(delivery_ids)),
                    SqlAttentionDelivery.mode == "digest",
                    SqlAttentionDelivery.state == "pending",
                )
                .order_by(SqlAttentionDelivery.id)
                .with_for_update()
            )
        )
        if not locked:
            return []
        for row in locked:
            row.state = "delivered"
            row.delivered_at = now
            row.batch_id = batch_id
            row.updated_at = now
        session.flush()
        return [_to_delivery(row) for row in locked]

    def reserve_digest_deliveries_in_session(
        self,
        session: Session,
        owner: str,
        delivery_ids: Sequence[str],
        *,
        batch_id: str,
        now: float,
    ) -> list[Delivery]:
        """Reserve pending digest-mode children until the parent session-digest wake accepts."""
        if not delivery_ids:
            return []
        workspace_id = current_workspace_id()
        locked = list(
            session.scalars(
                select(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.id.in_(list(delivery_ids)),
                    SqlAttentionDelivery.mode == "digest",
                    SqlAttentionDelivery.state == "pending",
                )
                .order_by(SqlAttentionDelivery.id)
                .with_for_update()
            )
        )
        if not locked:
            return []
        for row in locked:
            row.state = "leased"
            row.batch_id = batch_id
            row.lease_owner = "digest_batch"
            row.lease_token = batch_id
            row.lease_until = None
            row.updated_at = now
        session.flush()
        return [_to_delivery(row) for row in locked]

    @staticmethod
    def _release_digest_batches_in_session(
        session: Session,
        digest_rows: Sequence[SqlAttentionDelivery],
        *,
        now: float,
    ) -> int:
        """Release reserved digest children back to pending when parent digest wakes terminate."""
        released = 0
        for parent in digest_rows:
            if parent.kind != "digest":
                continue
            marker = session.get(
                SqlTaskBoardAttentionEvent,
                (parent.workspace_id, parent.owner_id, f"digest_batch:{parent.id}", "items"),
            )
            if marker is None:
                continue
            folded_ids = [
                str(item_id)
                for item_id in (marker.payload or {}).get("delivery_ids", [])
                if isinstance(item_id, str) and item_id
            ]
            if folded_ids:
                res = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == parent.workspace_id,
                            SqlAttentionDelivery.owner_id == parent.owner_id,
                            SqlAttentionDelivery.id.in_(folded_ids),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_owner == "digest_batch",
                            SqlAttentionDelivery.batch_id == parent.id,
                        )
                        .values(
                            state="pending",
                            batch_id=None,
                            lease_owner=None,
                            lease_token=None,
                            lease_until=None,
                            updated_at=now,
                        )
                    ),
                )
                released += int(res.rowcount or 0)
            session.delete(marker)
        if released:
            session.flush()
        return released

    def ensure_durable_event(
        self,
        owner: str,
        ref: str,
        *,
        event_id: str,
        event_kind: str,
        event_time: float,
        event_payload: dict[str, Any] | None = None,
        created_actor: str = "system",
    ) -> bool:
        """Idempotently backfill a durable event ledger marker for an existing delivery."""
        workspace_id = current_workspace_id()

        def write(session: Session) -> bool:
            existing = session.get(
                SqlTaskBoardAttentionEvent, (workspace_id, owner, ref, event_id)
            )
            if existing is not None:
                return False
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=workspace_id,
                    owner_id=owner,
                    ref=ref,
                    event_id=event_id,
                    time=float(event_time),
                    actor=created_actor,
                    kind=event_kind,
                    payload=dict(event_payload or {}),
                )
            )
            session.flush()
            return True

        try:
            return run_write_transaction(self._writes, "attention_ensure_durable_event", write)
        except IntegrityError:
            return False

    def enqueue_with_durable_event(
        self,
        owner: str,
        target: str,
        kind: str,
        text: str,
        *,
        ref: str,
        event_id: str,
        event_kind: str,
        event_payload: dict[str, Any] | None = None,
        due_at: float | None = None,
        urgency: str = "normal",
        mode: str = "wake",
        dedupe_key: str,
        created_actor: str = "system",
        window_minutes: int = 30,
        now: float | None = None,
    ) -> tuple[Delivery | None, bool]:
        """Atomically record a durable attention event marker and enqueue its delivery once."""
        validate_target(target)
        if kind not in DELIVERY_KINDS:
            raise ReportError("bad_value", "kind", f"Unknown delivery kind {kind!r}")
        if urgency not in DELIVERY_URGENCIES:
            raise ReportError("bad_value", "urgency", f"Unknown urgency {urgency!r}")
        if mode not in DELIVERY_MODES:
            raise ReportError("bad_value", "mode", f"Unknown mode {mode!r}")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_DELIVERY_TEXT_LEN:
            raise ReportError(
                "bad_value", "text", f"Delivery text must be 1–{MAX_DELIVERY_TEXT_LEN} characters"
            )
        parse_ref(ref)
        if not dedupe_key or len(dedupe_key) > MAX_DEDUPE_KEY_LEN:
            raise ReportError("bad_value", "dedupe_key", "dedupe_key must be 1–255 characters")

        ts = time.time() if now is None else float(now)
        effective_due = ts if due_at is None else float(due_at)
        slot = (
            effective_due
            if urgency == "decision" or mode in {"ride_along", "digest"}
            else window_slot(effective_due, window_minutes)
        )
        workspace_id = current_workspace_id()

        def write(session: Session) -> tuple[Delivery | None, bool]:
            existing = session.get(
                SqlTaskBoardAttentionEvent, (workspace_id, owner, ref, event_id)
            )
            if existing is not None:
                return None, False
            delivery = self.enqueue_in_session(
                session,
                owner=owner,
                target=target,
                kind=kind,
                text=text,
                ref=ref,
                due_at=effective_due,
                window_at=slot,
                urgency=urgency,
                mode=mode,
                dedupe_key=dedupe_key,
                created_actor=created_actor,
                now=ts,
            )
            payload = dict(event_payload or {})
            payload.setdefault("delivery_id", delivery.id)
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=workspace_id,
                    owner_id=owner,
                    ref=ref,
                    event_id=event_id,
                    time=ts,
                    actor=created_actor,
                    kind=event_kind,
                    payload=payload,
                )
            )
            session.flush()
            return delivery, True

        try:
            return run_write_transaction(
                self._writes, "attention_enqueue_with_durable_event", write
            )
        except IntegrityError:
            if event_id in self.list_durable_events(owner, ref, kind=event_kind):
                return None, False
            raise

    def enqueue_in_session(
        self,
        session: Session,
        *,
        owner: str,
        target: str,
        kind: str,
        text: str,
        ref: str | None = None,
        due_at: float,
        window_at: float,
        urgency: str = "normal",
        mode: str = "wake",
        dedupe_key: str | None = None,
        reminder_id: str | None = None,
        created_actor: str = "system",
        now: float,
    ) -> Delivery:
        """Insert or dedupe a delivery inside an existing write transaction."""
        workspace_id = current_workspace_id()
        if dedupe_key is not None:
            existing = session.scalar(
                select(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.dedupe_key == dedupe_key,
                )
                .with_for_update()
            )
            if existing is not None:
                if kind == "star_list":
                    if existing.state == "pending":
                        existing.target = target
                        existing.ref = ref
                        existing.text = text
                        existing.due_at = due_at
                        existing.window_at = window_at
                        existing.next_attempt_at = due_at
                        existing.created_actor = created_actor
                        existing.updated_at = now
                        session.flush()
                        return _to_delivery(existing)
                    existing.dedupe_key = None
                    session.flush()
                else:
                    return _to_delivery(existing)

        row = SqlAttentionDelivery(
            workspace_id=workspace_id,
            id=f"d-{uuid.uuid4().hex}",
            owner_id=owner,
            target=target,
            kind=kind,
            reminder_id=reminder_id,
            ref=ref,
            dedupe_key=dedupe_key,
            text=text,
            due_at=due_at,
            window_at=window_at,
            urgency=urgency,
            mode=mode,
            state="pending",
            attempts=0,
            next_attempt_at=due_at,
            lease_owner=None,
            lease_token=None,
            lease_until=None,
            delivered_at=None,
            batch_id=None,
            created_actor=created_actor,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        return _to_delivery(row)

    def _enqueue_in_tx(
        self,
        *,
        owner: str,
        target: str,
        kind: str,
        text: str,
        ref: str | None,
        due_at: float,
        window_at: float,
        urgency: str,
        mode: str,
        dedupe_key: str | None,
        reminder_id: str | None,
        created_actor: str,
        now: float,
    ) -> Delivery:
        def write(session: Session) -> Delivery:
            return self.enqueue_in_session(
                session,
                owner=owner,
                target=target,
                kind=kind,
                text=text,
                ref=ref,
                due_at=due_at,
                window_at=window_at,
                urgency=urgency,
                mode=mode,
                dedupe_key=dedupe_key,
                reminder_id=reminder_id,
                created_actor=created_actor,
                now=now,
            )

        try:
            return run_write_transaction(self._writes, "attention_delivery_enqueue", write)
        except IntegrityError:
            if dedupe_key is None:
                raise
            # A concurrent replica inserted the same dedupe_key first; return or update it.
            existing = self.get_by_dedupe_key(owner, dedupe_key)
            if existing is None:
                raise
            if kind == "star_list":
                return run_write_transaction(self._writes, "attention_delivery_enqueue", write)
            return existing

    def get_delivery(self, owner: str, delivery_id: str) -> Delivery | None:
        workspace_id = current_workspace_id()
        with self._reads("attention_delivery_get") as session:
            row = session.scalar(
                select(SqlAttentionDelivery).where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.id == delivery_id,
                )
            )
            return _to_delivery(row) if row is not None else None

    def get_by_dedupe_key(self, owner: str, dedupe_key: str) -> Delivery | None:
        workspace_id = current_workspace_id()
        with self._reads("attention_delivery_get_dedupe") as session:
            row = session.scalar(
                select(SqlAttentionDelivery).where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.dedupe_key == dedupe_key,
                )
            )
            return _to_delivery(row) if row is not None else None

    def get_by_dedupe_keys(self, owner: str, dedupe_keys: Sequence[str]) -> dict[str, Delivery]:
        """Batch-load deliveries matching ``dedupe_keys`` for ``owner``."""
        unique_keys = list(dict.fromkeys(key for key in dedupe_keys if key))
        if not unique_keys:
            return {}
        workspace_id = current_workspace_id()
        result: dict[str, Delivery] = {}
        with self._reads("attention_delivery_get_dedupes") as session:
            for offset in range(0, len(unique_keys), 250):
                chunk = unique_keys[offset : offset + 250]
                rows = session.scalars(
                    select(SqlAttentionDelivery).where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.owner_id == owner,
                        SqlAttentionDelivery.dedupe_key.in_(chunk),
                    )
                )
                for row in rows:
                    if row.dedupe_key is not None:
                        result[row.dedupe_key] = _to_delivery(row)
        return result

    def list_deliveries(
        self,
        owner: str,
        *,
        target: str | None = None,
        states: Collection[str] | None = None,
        mode: str | None = None,
        limit: int = 200,
        offset: int = 0,
        newest_first: bool = False,
    ) -> list[Delivery]:
        workspace_id = current_workspace_id()
        with self._reads("attention_delivery_list") as session:
            # Stream per state along ix_attention_deliveries_claim (workspace_id, state, window_at)
            # or ix_attention_deliveries_caps (workspace_id, target, mode, state, window_at) to
            # avoid sorting the entire backlog into a temp B-tree when listing upcoming rows.
            if (
                not newest_first
                and states is not None
                and (
                    (target is None and mode is None) or (target is not None and mode is not None)
                )
            ):
                per_state_limit = offset + limit
                merged: list[Delivery] = []
                for state_val in sorted(states):
                    stmt = select(SqlAttentionDelivery).where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.state == state_val,
                        SqlAttentionDelivery.owner_id == owner,
                    )
                    if target is not None:
                        stmt = stmt.where(SqlAttentionDelivery.target == target)
                    if mode is not None:
                        stmt = stmt.where(SqlAttentionDelivery.mode == mode)
                    stmt = stmt.order_by(SqlAttentionDelivery.window_at).limit(per_state_limit)
                    merged.extend(_to_delivery(row) for row in session.scalars(stmt))
                merged.sort(key=lambda d: (d.window_at, d.created_at, d.id))
                return merged[offset : offset + limit]

            stmt = select(SqlAttentionDelivery).where(
                SqlAttentionDelivery.workspace_id == workspace_id,
                SqlAttentionDelivery.owner_id == owner,
            )
            if target is not None:
                stmt = stmt.where(SqlAttentionDelivery.target == target)
            if states is not None:
                stmt = stmt.where(SqlAttentionDelivery.state.in_(sorted(states)))
            if mode is not None:
                stmt = stmt.where(SqlAttentionDelivery.mode == mode)
            if newest_first:
                event_ts = func.coalesce(
                    SqlAttentionDelivery.delivered_at,
                    SqlAttentionDelivery.updated_at,
                    SqlAttentionDelivery.window_at,
                    SqlAttentionDelivery.created_at,
                )
                stmt = stmt.order_by(event_ts.desc(), SqlAttentionDelivery.id.desc())
            else:
                stmt = stmt.order_by(
                    SqlAttentionDelivery.window_at,
                    SqlAttentionDelivery.created_at,
                    SqlAttentionDelivery.id,
                )
            if offset > 0:
                stmt = stmt.offset(offset)
            stmt = stmt.limit(limit)
            return [_to_delivery(row) for row in session.scalars(stmt)]

    def cancel_for_reminder(
        self, owner: str, reminder_id: str, *, now: float | None = None
    ) -> int:
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)

        def write(session: Session) -> int:
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.owner_id == owner,
                        SqlAttentionDelivery.reminder_id == reminder_id,
                        SqlAttentionDelivery.state == "pending",
                    )
                    .values(state="cancelled", updated_at=ts)
                ),
            )
            return int(result.rowcount or 0)

        return run_write_transaction(self._writes, "attention_delivery_cancel_reminder", write)

    def list_due_wake_candidates(
        self,
        now: float,
        *,
        all_workspaces: bool = True,
        limit: int = 200,
        after: tuple[float, float, str] | None = None,
    ) -> list[Delivery]:
        cutoff = float(now) - EXPIRY_SECONDS
        with self._reads("attention_delivery_due_candidates") as session:
            claimable_state = or_(
                SqlAttentionDelivery.state == "pending",
                and_(
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_until.is_not(None),
                    SqlAttentionDelivery.lease_until <= now,
                ),
            )
            due_filter = or_(
                and_(
                    SqlAttentionDelivery.urgency == "decision",
                    SqlAttentionDelivery.due_at <= now,
                ),
                and_(
                    SqlAttentionDelivery.urgency != "decision",
                    SqlAttentionDelivery.window_at <= now,
                ),
            )
            not_expired = or_(
                SqlAttentionDelivery.urgency == "decision",
                SqlAttentionDelivery.due_at > cutoff,
            )
            stmt = select(SqlAttentionDelivery).where(
                SqlAttentionDelivery.mode == "wake",
                claimable_state,
                SqlAttentionDelivery.next_attempt_at <= now,
                due_filter,
                not_expired,
            )
            if not all_workspaces:
                stmt = stmt.where(SqlAttentionDelivery.workspace_id == current_workspace_id())
            if after is not None:
                after_window, after_created, after_id = after
                stmt = stmt.where(
                    or_(
                        SqlAttentionDelivery.window_at > after_window,
                        and_(
                            SqlAttentionDelivery.window_at == after_window,
                            SqlAttentionDelivery.created_at > after_created,
                        ),
                        and_(
                            SqlAttentionDelivery.window_at == after_window,
                            SqlAttentionDelivery.created_at == after_created,
                            SqlAttentionDelivery.id > after_id,
                        ),
                    )
                )
            stmt = stmt.order_by(
                SqlAttentionDelivery.window_at,
                SqlAttentionDelivery.created_at,
                SqlAttentionDelivery.id,
            ).limit(limit)
            return [_to_delivery(row) for row in session.scalars(stmt)]

    def claim_group(
        self,
        workspace_id: int,
        delivery_ids: Sequence[str],
        *,
        lease_owner: str,
        lease_seconds: int = 120,
        now: float | None = None,
    ) -> tuple[str, list[Delivery]]:
        """Atomically claim a group of wake deliveries with one shared lease token."""
        if not delivery_ids:
            return "", []
        ts = time.time() if now is None else float(now)
        cutoff = ts - EXPIRY_SECONDS
        token = uuid.uuid4().hex
        until = ts + lease_seconds

        def write(session: Session) -> list[Delivery]:
            claimable = or_(
                SqlAttentionDelivery.state == "pending",
                and_(
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_until.is_not(None),
                    SqlAttentionDelivery.lease_until <= ts,
                ),
            )
            due_filter = or_(
                and_(
                    SqlAttentionDelivery.urgency == "decision",
                    SqlAttentionDelivery.due_at <= ts,
                ),
                and_(
                    SqlAttentionDelivery.urgency != "decision",
                    SqlAttentionDelivery.window_at <= ts,
                ),
            )
            not_expired = or_(
                SqlAttentionDelivery.urgency == "decision",
                SqlAttentionDelivery.due_at > cutoff,
            )
            session.execute(
                update(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.id.in_(list(delivery_ids)),
                    SqlAttentionDelivery.mode == "wake",
                    claimable,
                    SqlAttentionDelivery.next_attempt_at <= ts,
                    due_filter,
                    not_expired,
                )
                .values(
                    state="leased",
                    lease_owner=lease_owner,
                    lease_token=token,
                    lease_until=until,
                    updated_at=ts,
                )
            )
            claimed = session.scalars(
                select(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.id.in_(list(delivery_ids)),
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_token == token,
                )
                .order_by(SqlAttentionDelivery.created_at, SqlAttentionDelivery.id)
            )
            return [_to_delivery(row) for row in claimed]

        rows = run_write_transaction(self._writes, "attention_delivery_claim_group", write)
        return token, rows

    def claim_ride_along(
        self,
        session_id: str,
        lease_owner: str,
        *,
        lease_seconds: int = 60,
        now: float | None = None,
    ) -> list[Delivery]:
        """Claim all pending ride-along deliveries for ``session_id`` with one lease token."""
        workspace_id = current_workspace_id()
        target = f"session:{session_id}"
        ts = time.time() if now is None else float(now)
        cutoff = ts - EXPIRY_SECONDS
        token = uuid.uuid4().hex
        until = ts + lease_seconds

        def write(session: Session) -> list[Delivery]:
            claimable = or_(
                SqlAttentionDelivery.state == "pending",
                and_(
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_until.is_not(None),
                    SqlAttentionDelivery.lease_until <= ts,
                ),
            )
            superseded_star_list = and_(
                SqlAttentionDelivery.kind == "star_list",
                SqlAttentionDelivery.dedupe_key.is_(None),
            )
            session.execute(
                update(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.target == target,
                    SqlAttentionDelivery.mode == "ride_along",
                    claimable,
                    not_(superseded_star_list),
                    SqlAttentionDelivery.created_at > cutoff,
                )
                .values(
                    state="leased",
                    lease_owner=lease_owner,
                    lease_token=token,
                    lease_until=until,
                    updated_at=ts,
                )
            )
            claimed = session.scalars(
                select(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.target == target,
                    SqlAttentionDelivery.mode == "ride_along",
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_token == token,
                )
                .order_by(SqlAttentionDelivery.created_at, SqlAttentionDelivery.id)
            )
            return [_to_delivery(row) for row in claimed]

        return run_write_transaction(self._writes, "attention_delivery_claim_ride_along", write)

    def caps_ok(
        self,
        owner: str,
        target: str,
        slot: float,
        settings: PersonalAttentionSettings,
    ) -> bool:
        """Check hour and local-day wake caps on distinct delivered ``batch_id``s."""
        workspace_id = current_workspace_id()
        hour_start = slot - 3600.0
        day_start, next_day_start = local_day_bounds(slot, settings.timezone)
        with self._reads("attention_delivery_caps_check") as session:
            base = (
                SqlAttentionDelivery.workspace_id == workspace_id,
                SqlAttentionDelivery.owner_id == owner,
                SqlAttentionDelivery.target == target,
                SqlAttentionDelivery.mode == "wake",
                SqlAttentionDelivery.state == "delivered",
                SqlAttentionDelivery.batch_id.is_not(None),
            )
            hour_count = (
                session.scalar(
                    select(func.count(func.distinct(SqlAttentionDelivery.batch_id))).where(
                        *base,
                        SqlAttentionDelivery.window_at > hour_start,
                        SqlAttentionDelivery.window_at <= slot,
                    )
                )
                or 0
            )
            if hour_count >= settings.wake_cap_hour:
                return False
            day_count = (
                session.scalar(
                    select(func.count(func.distinct(SqlAttentionDelivery.batch_id))).where(
                        *base,
                        SqlAttentionDelivery.window_at >= day_start,
                        SqlAttentionDelivery.window_at < next_day_start,
                    )
                )
                or 0
            )
            return day_count < settings.wake_cap_day

    def next_eligible_slot(
        self,
        owner: str,
        target: str,
        slot: float,
        now: float,
        settings: PersonalAttentionSettings,
    ) -> float:
        """Return the earliest window slot at or after ``slot`` passing quiet hours and caps."""
        step = settings.window_minutes * 60
        candidate = max(slot, window_slot(now, settings.window_minutes))
        workspace_id = current_workspace_id()
        for _ in range(256):
            if in_quiet_hours(candidate, settings):
                candidate = window_slot(
                    next_quiet_end(candidate, settings), settings.window_minutes
                )
                continue
            day_start, next_day_start = local_day_bounds(candidate, settings.timezone)
            hour_start = candidate - 3600.0
            with self._reads("attention_delivery_next_slot") as session:
                base = (
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.owner_id == owner,
                    SqlAttentionDelivery.target == target,
                    SqlAttentionDelivery.mode == "wake",
                    SqlAttentionDelivery.state == "delivered",
                    SqlAttentionDelivery.batch_id.is_not(None),
                )
                day_count = (
                    session.scalar(
                        select(func.count(func.distinct(SqlAttentionDelivery.batch_id))).where(
                            *base,
                            SqlAttentionDelivery.window_at >= day_start,
                            SqlAttentionDelivery.window_at < next_day_start,
                        )
                    )
                    or 0
                )
                if day_count >= settings.wake_cap_day:
                    candidate = window_slot(next_day_start, settings.window_minutes)
                    continue
                hour_count = (
                    session.scalar(
                        select(func.count(func.distinct(SqlAttentionDelivery.batch_id))).where(
                            *base,
                            SqlAttentionDelivery.window_at > hour_start,
                            SqlAttentionDelivery.window_at <= candidate,
                        )
                    )
                    or 0
                )
                if hour_count < settings.wake_cap_hour:
                    return candidate
            candidate += step
        return candidate

    def prepare_dispatch(
        self,
        ids: Sequence[str],
        token: str,
        batch_id: str,
        *,
        lease_seconds: int = 120,
        now: float | None = None,
    ) -> list[Delivery]:
        """Persist ``batch_id``, renew lease via CAS, and return only the still-owned rows."""
        if not ids:
            return []
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        until = ts + lease_seconds

        def write(session: Session) -> list[Delivery]:
            locked = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                    .order_by(
                        SqlAttentionDelivery.due_at,
                        SqlAttentionDelivery.created_at,
                        SqlAttentionDelivery.id,
                    )
                    .with_for_update()
                )
            )
            if not locked:
                return []
            locked_ids = [row.id for row in locked]
            session.execute(
                update(SqlAttentionDelivery)
                .where(
                    SqlAttentionDelivery.workspace_id == workspace_id,
                    SqlAttentionDelivery.id.in_(locked_ids),
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_token == token,
                )
                .values(batch_id=batch_id, lease_until=until, updated_at=ts)
            )
            for row in locked:
                row.batch_id = batch_id
                row.lease_until = until
                row.updated_at = ts
            return [_to_delivery(row) for row in locked]

        return run_write_transaction(self._writes, "attention_delivery_prepare_dispatch", write)

    def release(
        self,
        ids: Sequence[str],
        token: str,
        *,
        window_at: float | None = None,
        next_attempt_at: float | None = None,
        new_target: str | None = None,
        clear_batch_id: bool = False,
        now: float | None = None,
    ) -> int:
        """Release a lease back to ``pending`` without incrementing attempts (CAS on token)."""
        if not ids:
            return 0
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        values: dict[str, Any] = {
            "state": "pending",
            "lease_owner": None,
            "lease_token": None,
            "lease_until": None,
            "updated_at": ts,
        }
        if clear_batch_id:
            values["batch_id"] = None
        if window_at is not None:
            values["window_at"] = float(window_at)
        if next_attempt_at is not None:
            values["next_attempt_at"] = float(next_attempt_at)
        if new_target is not None:
            validate_target(new_target)
            values["target"] = new_target

        def write(session: Session) -> int:
            superseded_star_list = and_(
                SqlAttentionDelivery.kind == "star_list",
                SqlAttentionDelivery.dedupe_key.is_(None),
            )
            cancel_values: dict[str, Any] = {
                "state": "cancelled",
                "lease_owner": None,
                "lease_token": None,
                "lease_until": None,
                "updated_at": ts,
            }
            if clear_batch_id:
                cancel_values["batch_id"] = None
            cancelled = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                        superseded_star_list,
                    )
                    .values(**cancel_values)
                ),
            )
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                        not_(superseded_star_list),
                    )
                    .values(**values)
                ),
            )
            return int(cancelled.rowcount or 0) + int(result.rowcount or 0)

        return run_write_transaction(self._writes, "attention_delivery_release", write)

    def _same_engine_inbox(
        self, inbox_item_store: InboxItemStore | None
    ) -> SqlAlchemyInboxItemStore | None:
        if (
            isinstance(inbox_item_store, SqlAlchemyInboxItemStore)
            and inbox_item_store._engine is self._engine
        ):
            return inbox_item_store
        return None

    def fail_leased(
        self,
        ids: Sequence[str],
        token: str,
        *,
        now: float | None = None,
        inbox_item_store: InboxItemStore | None = None,
        inbox_owner_id: str | None = None,
        inbox_title: str | None = None,
        inbox_body_md: str | None = None,
        inbox_dedupe_key: str | None = None,
    ) -> int:
        """Mark leased deliveries ``failed`` via CAS, optionally writing an Inbox notice."""
        if not ids:
            return 0
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        want_inbox = (
            inbox_item_store is not None
            and inbox_owner_id is not None
            and inbox_title is not None
            and inbox_body_md is not None
            and inbox_dedupe_key is not None
        )
        same_engine = self._same_engine_inbox(inbox_item_store) if want_inbox else None

        if want_inbox and same_engine is None:
            # Split database or non-SQL Inbox store: verify lease is still active,
            # persist the deduplicated Inbox notice first so failures stay retryable.
            with self._reads("attention_delivery_fail_check") as session:
                held = session.scalar(
                    select(func.count())
                    .select_from(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                )
            if not held:
                return 0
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

        def write(session: Session) -> int:
            locked = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                    .order_by(SqlAttentionDelivery.id)
                    .with_for_update()
                )
            )
            if not locked:
                return 0
            for row in locked:
                row.state = "failed"
                row.lease_owner = None
                row.lease_token = None
                row.lease_until = None
                row.updated_at = ts
            session.flush()
            self._release_digest_batches_in_session(session, locked, now=ts)
            changed = len(locked)
            if changed > 0 and same_engine is not None:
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

        return run_write_transaction(self._writes, "attention_delivery_fail", write)

    def finalize_user_inbox_chunk(
        self,
        ids: Sequence[str],
        token: str,
        *,
        batch_id: str,
        inbox_item_store: InboxItemStore,
        owner_id: str,
        now: float | None = None,
        on_delivered: Callable[[Session, list[Delivery]], None] | None = None,
    ) -> int:
        """Write one user Inbox chunk from only still-owned rows and mark them delivered."""
        if not ids:
            return 0
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        same_engine = self._same_engine_inbox(inbox_item_store)

        def _chunk_dedupe(rows: Sequence[Delivery]) -> str:
            if len(rows) == 1 and rows[0].dedupe_key:
                return rows[0].dedupe_key
            digest = hashlib.sha256(
                ",".join(sorted(r.id for r in rows)).encode("utf-8")
            ).hexdigest()
            return f"attention-user:{digest[:24]}"

        if same_engine is None:
            with self._reads("attention_delivery_inbox_check") as session:
                held = [
                    _to_delivery(row)
                    for row in session.scalars(
                        select(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id.in_(list(ids)),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                        )
                        .order_by(
                            SqlAttentionDelivery.due_at,
                            SqlAttentionDelivery.created_at,
                            SqlAttentionDelivery.id,
                        )
                    )
                ]
            if not held:
                return 0
            title, body_md = _format_user_inbox_chunk(held)
            inbox_item_store.create_system(
                owner_id,
                title=title,
                body_md=body_md,
                dedupe_key=_chunk_dedupe(held),
            )
            target_ids = [r.id for r in held]

            def write_split(session: Session) -> int:
                locked_split = list(
                    session.scalars(
                        select(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id.in_(target_ids),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                        )
                        .with_for_update()
                    )
                )
                if not locked_split:
                    return 0
                for row in locked_split:
                    row.state = "delivered"
                    row.delivered_at = ts
                    row.batch_id = batch_id
                    row.lease_owner = None
                    row.lease_token = None
                    row.lease_until = None
                    row.updated_at = ts
                session.flush()
                if on_delivered is not None:
                    on_delivered(session, [_to_delivery(row) for row in locked_split])
                return len(locked_split)

            return run_write_transaction(
                self._writes, "attention_delivery_user_inbox", write_split
            )

        def write(session: Session) -> int:
            locked = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                    .order_by(SqlAttentionDelivery.id)
                    .with_for_update()
                )
            )
            if not locked:
                return 0
            deliveries = sorted(
                (_to_delivery(row) for row in locked),
                key=lambda d: (d.due_at, d.created_at, d.id),
            )
            locked_ids = [row.id for row in locked]
            title, body_md = _format_user_inbox_chunk(deliveries)
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(locked_ids),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                    .values(
                        state="delivered",
                        delivered_at=ts,
                        batch_id=batch_id,
                        lease_owner=None,
                        lease_token=None,
                        lease_until=None,
                        updated_at=ts,
                    )
                ),
            )
            changed = int(result.rowcount or 0)
            if changed > 0:
                same_engine.create_system_in_transaction(
                    session,
                    user_id=owner_id,
                    title=title,
                    body_md=body_md,
                    dedupe_key=_chunk_dedupe(deliveries),
                )
                if on_delivered is not None:
                    session.flush()
                    finalized = [
                        _to_delivery(row)
                        for row in session.scalars(
                            select(SqlAttentionDelivery).where(
                                SqlAttentionDelivery.workspace_id == workspace_id,
                                SqlAttentionDelivery.id.in_(locked_ids),
                            )
                        )
                    ]
                    on_delivered(session, finalized)
            return changed

        return run_write_transaction(self._writes, "attention_delivery_user_inbox", write)

    def finalize(
        self,
        ids: Sequence[str],
        token: str,
        forwarded: bool,
        *,
        batch_id: str | None = None,
        preserve_batch_id: bool = False,
        now: float | None = None,
        on_delivered: Callable[[Session, list[Delivery]], None] | None = None,
    ) -> int:
        """Finalize leased deliveries using compare-and-set on ``token``."""
        if not ids:
            return 0
        workspace_id = current_workspace_id()
        ts = time.time() if now is None else float(now)
        effective_batch = batch_id or uuid.uuid4().hex

        def write(session: Session) -> int:
            if forwarded:
                if on_delivered is None:
                    result = cast(
                        CursorResult[Any],
                        session.execute(
                            update(SqlAttentionDelivery)
                            .where(
                                SqlAttentionDelivery.workspace_id == workspace_id,
                                SqlAttentionDelivery.id.in_(list(ids)),
                                SqlAttentionDelivery.state == "leased",
                                SqlAttentionDelivery.lease_token == token,
                            )
                            .values(
                                state="delivered",
                                delivered_at=ts,
                                batch_id=effective_batch,
                                lease_owner=None,
                                lease_token=None,
                                lease_until=None,
                                updated_at=ts,
                            )
                        ),
                    )
                    return int(result.rowcount or 0)
                locked_deliv = list(
                    session.scalars(
                        select(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id.in_(list(ids)),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                        )
                        .order_by(SqlAttentionDelivery.id)
                        .with_for_update()
                    )
                )
                if not locked_deliv:
                    return 0
                for row in locked_deliv:
                    row.state = "delivered"
                    row.delivered_at = ts
                    row.batch_id = effective_batch
                    row.lease_owner = None
                    row.lease_token = None
                    row.lease_until = None
                    row.updated_at = ts
                session.flush()
                on_delivered(session, [_to_delivery(row) for row in locked_deliv])
                return len(locked_deliv)

            rows = list(
                session.scalars(
                    select(SqlAttentionDelivery)
                    .where(
                        SqlAttentionDelivery.workspace_id == workspace_id,
                        SqlAttentionDelivery.id.in_(list(ids)),
                        SqlAttentionDelivery.state == "leased",
                        SqlAttentionDelivery.lease_token == token,
                    )
                    .order_by(SqlAttentionDelivery.id)
                    .with_for_update()
                )
            )
            updated = 0
            superseded_star_list = and_(
                SqlAttentionDelivery.kind == "star_list",
                SqlAttentionDelivery.dedupe_key.is_(None),
            )
            ride_along_ids = [row.id for row in rows if row.mode == "ride_along"]
            if ride_along_ids:
                res_cancel = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id.in_(ride_along_ids),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                            superseded_star_list,
                        )
                        .values(
                            state="cancelled",
                            lease_owner=None,
                            lease_token=None,
                            lease_until=None,
                            updated_at=ts,
                        )
                    ),
                )
                res_pending = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id.in_(ride_along_ids),
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                            not_(superseded_star_list),
                        )
                        .values(
                            state="pending",
                            next_attempt_at=ts,
                            lease_owner=None,
                            lease_token=None,
                            lease_until=None,
                            updated_at=ts,
                        )
                    ),
                )
                updated += int(res_cancel.rowcount or 0) + int(res_pending.rowcount or 0)
            for row in rows:
                if row.mode == "ride_along":
                    continue
                next_attempts = row.attempts + 1
                if next_attempts >= MAX_DELIVERY_ATTEMPTS:
                    values: dict[str, Any] = {
                        "state": "failed",
                        "attempts": next_attempts,
                        "lease_owner": None,
                        "lease_token": None,
                        "lease_until": None,
                        "updated_at": ts,
                    }
                else:
                    backoff = RETRY_BACKOFF_SECONDS[next_attempts - 1]
                    values = {
                        "state": "pending",
                        "attempts": next_attempts,
                        "next_attempt_at": ts + backoff,
                        "lease_owner": None,
                        "lease_token": None,
                        "lease_until": None,
                        "updated_at": ts,
                    }
                if not preserve_batch_id:
                    values["batch_id"] = None
                res = cast(
                    CursorResult[Any],
                    session.execute(
                        update(SqlAttentionDelivery)
                        .where(
                            SqlAttentionDelivery.workspace_id == workspace_id,
                            SqlAttentionDelivery.id == row.id,
                            SqlAttentionDelivery.state == "leased",
                            SqlAttentionDelivery.lease_token == token,
                        )
                        .values(**values)
                    ),
                )
                row_changed = int(res.rowcount or 0)
                updated += row_changed
                if row_changed > 0 and next_attempts >= MAX_DELIVERY_ATTEMPTS:
                    self._release_digest_batches_in_session(session, [row], now=ts)
            return updated

        return run_write_transaction(self._writes, "attention_delivery_finalize", write)

    def expire_stale(self, now: float, *, all_workspaces: bool = True) -> int:
        """Expire pending or reclaimably-leased non-decision wakes and ride-alongs past 24 h."""
        ts = float(now)
        cutoff = ts - EXPIRY_SECONDS
        digest_cutoff = ts - DIGEST_EXPIRY_SECONDS

        def write(session: Session) -> int:
            expirable_state = or_(
                SqlAttentionDelivery.state == "pending",
                and_(
                    SqlAttentionDelivery.state == "leased",
                    SqlAttentionDelivery.lease_until.is_not(None),
                    SqlAttentionDelivery.lease_until <= ts,
                ),
            )
            expirable_digest_stmt = select(SqlAttentionDelivery).where(
                expirable_state,
                SqlAttentionDelivery.kind == "digest",
                SqlAttentionDelivery.mode == "wake",
                SqlAttentionDelivery.urgency != "decision",
                SqlAttentionDelivery.due_at <= cutoff,
            )
            if not all_workspaces:
                expirable_digest_stmt = expirable_digest_stmt.where(
                    SqlAttentionDelivery.workspace_id == current_workspace_id()
                )
            expirable_digests = list(
                session.scalars(
                    expirable_digest_stmt.order_by(SqlAttentionDelivery.id).with_for_update()
                )
            )
            stmt = (
                update(SqlAttentionDelivery)
                .where(
                    expirable_state,
                    or_(
                        and_(
                            SqlAttentionDelivery.mode == "ride_along",
                            SqlAttentionDelivery.created_at <= cutoff,
                        ),
                        and_(
                            SqlAttentionDelivery.mode == "digest",
                            SqlAttentionDelivery.created_at <= digest_cutoff,
                        ),
                        and_(
                            SqlAttentionDelivery.mode == "wake",
                            SqlAttentionDelivery.urgency != "decision",
                            SqlAttentionDelivery.due_at <= cutoff,
                        ),
                    ),
                )
                .values(
                    state="expired",
                    lease_owner=None,
                    lease_token=None,
                    lease_until=None,
                    updated_at=ts,
                )
            )
            if not all_workspaces:
                stmt = stmt.where(SqlAttentionDelivery.workspace_id == current_workspace_id())
            result = cast(CursorResult[Any], session.execute(stmt))
            if expirable_digests:
                self._release_digest_batches_in_session(session, expirable_digests, now=ts)
            superseded_stmt = (
                update(SqlAttentionDelivery)
                .where(
                    expirable_state,
                    SqlAttentionDelivery.kind == "star_list",
                    SqlAttentionDelivery.dedupe_key.is_(None),
                )
                .values(
                    state="cancelled",
                    lease_owner=None,
                    lease_token=None,
                    lease_until=None,
                    updated_at=ts,
                )
            )
            if not all_workspaces:
                superseded_stmt = superseded_stmt.where(
                    SqlAttentionDelivery.workspace_id == current_workspace_id()
                )
            session.execute(superseded_stmt)
            return int(result.rowcount or 0)

        return run_write_transaction(self._writes, "attention_delivery_expire_stale", write)

    def prune_housekeeping(self, now: float, *, all_workspaces: bool = True) -> dict[str, int]:
        """Daily housekeeping: prune terminal deliveries, inactive reminders, and old events."""
        ts = float(now)
        delivery_cutoff = ts - DELIVERY_RETENTION_DAYS * 86400
        reminder_cutoff = ts - REMINDER_RETENTION_DAYS * 86400
        event_cutoff = ts - ATTENTION_EVENT_RETENTION_DAYS * 86400

        def write(session: Session) -> dict[str, int]:
            ws_filter_d = (
                ()
                if all_workspaces
                else (SqlAttentionDelivery.workspace_id == current_workspace_id(),)
            )
            ws_filter_r = (
                ()
                if all_workspaces
                else (SqlAttentionReminder.workspace_id == current_workspace_id(),)
            )
            ws_filter_e = (
                ()
                if all_workspaces
                else (SqlTaskBoardAttentionEvent.workspace_id == current_workspace_id(),)
            )

            deliveries_deleted = int(
                cast(
                    CursorResult[Any],
                    session.execute(
                        delete(SqlAttentionDelivery).where(
                            *ws_filter_d,
                            SqlAttentionDelivery.state.in_(sorted(TERMINAL_DELIVERY_STATES)),
                            SqlAttentionDelivery.updated_at < delivery_cutoff,
                        )
                    ),
                ).rowcount
                or 0
            )
            reminders_deleted = int(
                cast(
                    CursorResult[Any],
                    session.execute(
                        delete(SqlAttentionReminder).where(
                            *ws_filter_r,
                            SqlAttentionReminder.active.is_(False),
                            SqlAttentionReminder.updated_at < reminder_cutoff,
                        )
                    ),
                ).rowcount
                or 0
            )
            internal_kinds = sorted(INTERNAL_ATTENTION_EVENT_KINDS)
            events_deleted = int(
                cast(
                    CursorResult[Any],
                    session.execute(
                        delete(SqlTaskBoardAttentionEvent).where(
                            *ws_filter_e,
                            SqlTaskBoardAttentionEvent.kind.not_in(internal_kinds),
                            SqlTaskBoardAttentionEvent.time < event_cutoff,
                        )
                    ),
                ).rowcount
                or 0
            )

            # Enforce at most 500 user-facing attention events per (workspace_id, owner_id, ref).
            over_cap_refs = session.execute(
                select(
                    SqlTaskBoardAttentionEvent.workspace_id,
                    SqlTaskBoardAttentionEvent.owner_id,
                    SqlTaskBoardAttentionEvent.ref,
                    func.count().label("cnt"),
                )
                .where(
                    *ws_filter_e,
                    SqlTaskBoardAttentionEvent.kind.not_in(internal_kinds),
                )
                .group_by(
                    SqlTaskBoardAttentionEvent.workspace_id,
                    SqlTaskBoardAttentionEvent.owner_id,
                    SqlTaskBoardAttentionEvent.ref,
                )
                .having(func.count() > ATTENTION_EVENT_MAX_PER_REF)
            ).all()
            for ws_id, owner_id, ref, count in over_cap_refs:
                excess = int(count) - ATTENTION_EVENT_MAX_PER_REF
                victim_ids = list(
                    session.scalars(
                        select(SqlTaskBoardAttentionEvent.event_id)
                        .where(
                            SqlTaskBoardAttentionEvent.workspace_id == ws_id,
                            SqlTaskBoardAttentionEvent.owner_id == owner_id,
                            SqlTaskBoardAttentionEvent.ref == ref,
                            SqlTaskBoardAttentionEvent.kind.not_in(internal_kinds),
                        )
                        .order_by(
                            SqlTaskBoardAttentionEvent.time.asc(),
                            SqlTaskBoardAttentionEvent.event_id.asc(),
                        )
                        .limit(excess)
                    )
                )
                if victim_ids:
                    events_deleted += int(
                        cast(
                            CursorResult[Any],
                            session.execute(
                                delete(SqlTaskBoardAttentionEvent).where(
                                    SqlTaskBoardAttentionEvent.workspace_id == ws_id,
                                    SqlTaskBoardAttentionEvent.owner_id == owner_id,
                                    SqlTaskBoardAttentionEvent.ref == ref,
                                    SqlTaskBoardAttentionEvent.event_id.in_(victim_ids),
                                )
                            ),
                        ).rowcount
                        or 0
                    )

            return {
                "deliveries_pruned": deliveries_deleted,
                "reminders_pruned": reminders_deleted,
                "events_pruned": events_deleted,
            }

        return run_write_transaction(self._writes, "attention_hub_housekeeping", write)
