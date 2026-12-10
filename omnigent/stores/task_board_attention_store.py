"""Owner-scoped attention annotations and append-only activity."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAttention,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardItem,
    current_workspace_id,
)
from omnigent.db.utils import run_write_transaction
from omnigent.entities import Conversation
from omnigent.server.task_board.models import (
    BOARD_MARK_VALUES,
    NATIVE_SOURCE,
    OPEN_PROGRESS,
    ReportError,
    utc_timestamp,
)
from omnigent.server.task_board.references import ItemRef, SessionRef, parse_ref
from omnigent.stores.task_board_store import TaskBoardStore

_FIELDS = (
    "star",
    "star_actor",
    "star_at",
    "watch",
    "watch_reason",
    "expected_by",
    "snooze_until",
    "snooze_on_activity",
    "pinned_note",
    "pinned_actor",
    "checklist",
    "board_mark",
    "board_mark_source_updated",
    "updated_at",
)


def _is_mark_active(data: dict[str, Any], item_changed_at: float | None = None) -> bool:
    mark = data.get("board_mark")
    if mark not in BOARD_MARK_VALUES:
        return False
    source_updated = data.get("board_mark_source_updated")
    if item_changed_at is None or source_updated is None:
        return True
    return item_changed_at <= source_updated + 1e-6


def _data(ref: str, row: SqlTaskBoardAttention | None = None) -> dict[str, Any]:
    if row is not None:
        return {"ref": ref, **{field: getattr(row, field) for field in _FIELDS}}
    return {
        "ref": ref,
        "star": 0,
        "watch": False,
        "snooze_on_activity": False,
        "checklist": [],
        **{
            key: None
            for key in _FIELDS
            if key not in {"star", "watch", "snooze_on_activity", "checklist"}
        },
    }


def _invalid(path: str, message: str) -> ReportError:
    return ReportError("bad_value", path, message)


class AttentionStore:
    def __init__(self, storage_location: str, board: TaskBoardStore | None = None) -> None:
        self.board = board or TaskBoardStore(storage_location)

    def resolve_ref(self, owner: str, ref: str) -> str:
        parsed = parse_ref(ref)
        if isinstance(parsed, SessionRef):
            return f"session:{parsed.session_id}"
        if isinstance(parsed, ItemRef):
            items, partial = self.board.read_committed(
                owner, {parsed.source_id}, refs={(parsed.source_id, parsed.uid)}
            )
            if items or partial:
                return ref
        items, _ = self.board.read_committed(owner, uid=ref)
        matches = {
            f"{item['omnigent.ai:source']}/{item['uid']}" for item in items if item["uid"] == ref
        }
        if not matches and isinstance(parsed, ItemRef):
            return ref
        if len(matches) != 1:
            raise ReportError(
                "ambiguous_ref" if matches else "not_found",
                "ref",
                "Supply a qualified item reference",
                status=409 if matches else 404,
            )
        return matches.pop()

    @staticmethod
    def effective_expected_by(
        data: dict[str, Any], item: dict[str, Any] | None, settings: dict[str, Any]
    ) -> float | None:
        expected = data["expected_by"]
        if expected is not None or not item:
            return expected
        if data["ref"].startswith("native/") and item.get("created"):
            return (
                utc_timestamp(item["created"]) + settings.get("expected_default_hours", 24) * 3600
            )
        if item.get("due"):
            try:
                timezone = ZoneInfo(item.get("timeZone") or "UTC")
            except (ValueError, ZoneInfoNotFoundError):
                return None
            return datetime.fromisoformat(item["due"]).replace(tzinfo=timezone).timestamp()
        return None

    def get(self, owner: str, ref: str) -> dict[str, Any]:
        ref = self.resolve_ref(owner, ref)

        def read(session: Session) -> dict[str, Any]:
            row = session.get(SqlTaskBoardAttention, (current_workspace_id(), owner, ref))
            data = _data(ref, row)
            item_changed_at: float | None = None
            if row is not None and row.board_mark in BOARD_MARK_VALUES:
                parsed = parse_ref(ref)
                if isinstance(parsed, ItemRef) and parsed.source_id != NATIVE_SOURCE:
                    item_row = session.get(
                        SqlTaskBoardItem,
                        (current_workspace_id(), owner, parsed.source_id, parsed.uid),
                    )
                    item_changed_at = float(item_row.changed_at) if item_row is not None else None
            mark_active = _is_mark_active(data, item_changed_at)
            if not mark_active and data.get("board_mark") is not None:
                data["board_mark"] = None
                data["board_mark_source_updated"] = None
            data["board_mark_active"] = mark_active
            return data

        return self.board._read("get_attention", read)

    def events(self, owner: str, ref: str) -> list[dict[str, Any]]:
        ref = self.resolve_ref(owner, ref)
        internal_kinds = ("done_unticked", "stall_nudge")

        def read(session: Session) -> list[dict[str, Any]]:
            rows = session.scalars(
                select(SqlTaskBoardAttentionEvent)
                .where(
                    *self.board._scope(SqlTaskBoardAttentionEvent, owner),
                    SqlTaskBoardAttentionEvent.ref == ref,
                    SqlTaskBoardAttentionEvent.kind.not_in(internal_kinds),
                )
                .order_by(SqlTaskBoardAttentionEvent.time, SqlTaskBoardAttentionEvent.event_id)
            )
            return [
                {
                    "id": row.event_id,
                    "time": row.time,
                    "actor": row.actor,
                    "kind": row.kind,
                    "payload": row.payload,
                }
                for row in rows
            ]

        return self.board._read("attention_events", read)

    def _write(
        self,
        owner: str,
        actor: str,
        ref: str,
        change: Callable[[SqlTaskBoardAttention, float], list[tuple[str, dict[str, Any]]]],
    ) -> dict[str, Any]:
        return self._write_with_session(
            owner,
            actor,
            ref,
            lambda row, now, _session: change(row, now),
        )

    def _write_with_session(
        self,
        owner: str,
        actor: str,
        ref: str,
        change: Callable[
            [SqlTaskBoardAttention, float, Session], list[tuple[str, dict[str, Any]]]
        ],
    ) -> dict[str, Any]:
        ref = self.resolve_ref(owner, ref)

        def write(session: Session) -> dict[str, Any]:
            self.board._lock_owner(session, owner)
            now = time.time()
            row = session.get(SqlTaskBoardAttention, (current_workspace_id(), owner, ref))
            if row is None:
                row = SqlTaskBoardAttention(
                    owner_id=owner,
                    ref=ref,
                    star=0,
                    watch=False,
                    snooze_on_activity=False,
                    checklist=[],
                    updated_at=now,
                )
                session.add(row)
            changes = change(row, now, session)
            for kind, payload in changes:
                session.add(
                    SqlTaskBoardAttentionEvent(
                        owner_id=owner,
                        ref=ref,
                        event_id=uuid.uuid4().hex,
                        time=now,
                        actor=actor,
                        kind=kind,
                        payload=payload,
                    )
                )
            if changes:
                row.updated_at = now
            data = _data(ref, row)
            data["board_mark_active"] = _is_mark_active(data)
            return data

        return run_write_transaction(self.board._writes, "write_attention", write)

    def set(self, owner: str, actor: str, ref: str, **fields: Any) -> dict[str, Any]:
        allowed = {
            "star",
            "reason",
            "watch",
            "watch_reason",
            "expected_by",
            "snooze_until",
            "snooze_on_activity",
            "pinned_note",
            "board_mark",
        }
        if fields.keys() - allowed:
            raise _invalid("fields", "Unknown attention field")
        if "board_mark" in fields and fields["board_mark"] not in {None, *BOARD_MARK_VALUES}:
            raise _invalid("board_mark", "Expected 'shelved', 'closed', or null")
        if "star" in fields and (
            type(fields["star"]) is not int or fields["star"] not in {-1, 0, 1}
        ):
            raise _invalid("star", "Expected -1, 0 or 1")
        for key in ("watch", "snooze_on_activity"):
            if key in fields and type(fields[key]) is not bool:
                raise _invalid(key, "Expected boolean")
        for key in ("expected_by", "snooze_until"):
            value = fields.get(key)
            if value is not None and (
                type(value) not in {int, float} or not 0 <= value < 253402300800
            ):
                raise _invalid(key, "Expected UTC epoch seconds")
        for key, cap in (("pinned_note", 2000), ("reason", 500)):
            value = fields.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > cap):
                raise _invalid(key, "Text exceeds the length limit")
        if (
            "watch_reason" in fields
            and fields["watch_reason"] is not None
            and fields["watch_reason"]
            not in {
                "created",
                "dispatched",
                "replied",
                "manual",
            }
        ):
            raise _invalid("watch_reason", "Invalid watch reason")

        def change(
            row: SqlTaskBoardAttention, now: float, session: Session
        ) -> list[tuple[str, dict[str, Any]]]:
            events = []
            if "star" in fields and row.star != fields["star"]:
                row.star, row.star_actor, row.star_at = fields["star"], actor, now
                events.append(("star", {"star": row.star, "reason": fields.get("reason")}))
            if "watch" in fields:
                watch = fields["watch"]
                watch_reason = (fields.get("watch_reason") or "manual") if watch else None
                if row.watch != watch or row.watch_reason != watch_reason:
                    row.watch, row.watch_reason = watch, watch_reason
                    events.append(
                        ("watch", {"watch": row.watch, "watch_reason": row.watch_reason})
                    )
            if "expected_by" in fields and row.expected_by != fields["expected_by"]:
                row.expected_by = fields["expected_by"]
                events.append(("expect", {"expected_by": row.expected_by}))
            snooze = {
                key: fields[key] for key in ("snooze_until", "snooze_on_activity") if key in fields
            }
            if any(getattr(row, key) != value for key, value in snooze.items()):
                for key, value in snooze.items():
                    setattr(row, key, value)
                events.append(("snooze", snooze))
            if "pinned_note" in fields and row.pinned_note != fields["pinned_note"]:
                row.pinned_note, row.pinned_actor = fields["pinned_note"], actor
                events.append(("pin", {"pinned_note": row.pinned_note}))
            if "board_mark" in fields:
                mark = fields["board_mark"]
                if mark is None:
                    if row.board_mark is not None or row.board_mark_source_updated is not None:
                        row.board_mark = None
                        row.board_mark_source_updated = None
                        events.append(("board_mark", {"board_mark": None}))
                else:
                    parsed_ref = parse_ref(row.ref)
                    if (
                        not isinstance(parsed_ref, ItemRef)
                        or parsed_ref.source_id == NATIVE_SOURCE
                    ):
                        raise _invalid("board_mark", "Board marks apply to reported tasks only")
                    item_row = session.get(
                        SqlTaskBoardItem,
                        (current_workspace_id(), owner, parsed_ref.source_id, parsed_ref.uid),
                    )
                    source_updated = float(item_row.changed_at) if item_row is not None else None
                    if row.board_mark != mark or row.board_mark_source_updated != source_updated:
                        row.board_mark = mark
                        row.board_mark_source_updated = source_updated
                        events.append(
                            (
                                "board_mark",
                                {
                                    "board_mark": row.board_mark,
                                    "board_mark_source_updated": row.board_mark_source_updated,
                                },
                            )
                        )
            return events

        return self._write_with_session(owner, actor, ref, change)

    def checklist_add(
        self, owner: str, actor: str, ref: str, text: str, *, done: bool = False
    ) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip() or len(text) > 300:
            raise _invalid("text", "Checklist text must contain 1–300 characters")
        if type(done) is not bool:
            raise _invalid("done", "Expected boolean")

        def change(row: SqlTaskBoardAttention, now: float) -> list[tuple[str, dict[str, Any]]]:
            if len(row.checklist) >= 50:
                raise ReportError("checklist_limit", "", "Checklist limit reached", status=409)
            line = {
                "id": uuid.uuid4().hex,
                "text": text,
                "done": done,
                "actor": actor,
                "at": now,
                "evidence": None,
            }
            row.checklist = [*row.checklist, line]
            return [("check_add", line)]

        return self._write(owner, actor, ref, change)

    def checklist_tick(
        self, owner: str, actor: str, ref: str, line: str, evidence: str | None = None
    ) -> dict[str, Any]:
        return self._checklist_change(owner, actor, ref, line, "check_tick", evidence)

    def checklist_untick(self, owner: str, actor: str, ref: str, line: str) -> dict[str, Any]:
        return self._checklist_change(owner, actor, ref, line, "check_untick")

    def checklist_remove(self, owner: str, actor: str, ref: str, line: str) -> dict[str, Any]:
        return self._checklist_change(owner, actor, ref, line, "check_remove")

    def _checklist_change(
        self, owner: str, actor: str, ref: str, line: str, kind: str, evidence: str | None = None
    ) -> dict[str, Any]:
        if evidence is not None and (not isinstance(evidence, str) or len(evidence) > 500):
            raise _invalid("evidence", "Evidence exceeds the length limit")

        def change(row: SqlTaskBoardAttention, now: float) -> list[tuple[str, dict[str, Any]]]:
            current = next((entry for entry in row.checklist if entry["id"] == line), None)
            if current is None:
                raise ReportError("not_found", "line", "Checklist line not found", status=404)
            if kind == "check_remove":
                row.checklist = [entry for entry in row.checklist if entry["id"] != line]
                return [(kind, {"id": line})]
            edited = {
                **current,
                "done": kind == "check_tick",
                "actor": actor,
                "at": now,
                "evidence": evidence,
            }
            row.checklist = [edited if entry["id"] == line else entry for entry in row.checklist]
            return [(kind, edited)]

        return self._write(owner, actor, ref, change)

    def list(
        self,
        owner: str,
        filter: str | None = None,
        project: str | None = None,
        cursor: str | None = None,
        *,
        limit: int = 100,
        project_settings: Callable[[str | None], dict[str, Any]] | None = None,
        session_lookup: Callable[[str], Conversation | None] | None = None,
    ) -> dict[str, Any]:
        def read(session: Session) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
            statement = select(SqlTaskBoardAttention).where(
                *self.board._scope(SqlTaskBoardAttention, owner)
            )
            if filter == "starred":
                statement = statement.where(SqlTaskBoardAttention.star != 0)
            if filter == "watched":
                statement = statement.where(SqlTaskBoardAttention.watch.is_(True))
            if filter == "marked":
                statement = statement.where(
                    SqlTaskBoardAttention.board_mark.in_(BOARD_MARK_VALUES)
                )
            rows_map = {row.ref: _data(row.ref, row) for row in session.scalars(statement)}
            mark_pairs: list[tuple[str, str]] = []
            for row_ref, row_data in rows_map.items():
                if row_data.get("board_mark") in BOARD_MARK_VALUES:
                    parsed_ref = parse_ref(row_ref)
                    if isinstance(parsed_ref, ItemRef) and parsed_ref.source_id != NATIVE_SOURCE:
                        mark_pairs.append((parsed_ref.source_id, parsed_ref.uid))
            mark_changed_at: dict[str, float] = {}
            for offset in range(0, len(mark_pairs), 200):
                chunk = mark_pairs[offset : offset + 200]
                for item_src, item_uid, changed_at in session.execute(
                    select(
                        SqlTaskBoardItem.source_id,
                        SqlTaskBoardItem.uid,
                        SqlTaskBoardItem.changed_at,
                    ).where(
                        *self.board._scope(SqlTaskBoardItem, owner),
                        or_(
                            *(
                                and_(
                                    SqlTaskBoardItem.source_id == src_id,
                                    SqlTaskBoardItem.uid == uid,
                                )
                                for src_id, uid in chunk
                            )
                        ),
                    )
                ):
                    mark_changed_at[f"{item_src}/{item_uid}"] = float(changed_at)
            return rows_map, mark_changed_at

        annotations, mark_changed_at = self.board._read("list_attention", read)
        annotation_only = filter in {None, "starred", "watched", "closed_unticked", "marked"}
        references = set()
        if annotation_only:
            for ref in annotations:
                parsed = parse_ref(ref)
                if isinstance(parsed, ItemRef):
                    references.add((parsed.source_id, parsed.uid))
        items, partial = self.board.read_committed(
            owner,
            refs=references if annotation_only else None,
            progress=set(OPEN_PROGRESS) if not annotation_only else None,
        )
        by_ref = {f"{item['omnigent.ai:source']}/{item['uid']}": item for item in items}
        now = time.time()
        result = []
        settings_by_project: dict[str | None, dict[str, Any]] = {}
        sessions: dict[str, Conversation | None] = {}

        def lookup(session_id: str) -> Conversation | None:
            if session_id not in sessions:
                sessions[session_id] = session_lookup(session_id) if session_lookup else None
            return sessions[session_id]

        for ref in sorted(set(by_ref) | set(annotations)):
            parsed = parse_ref(ref)
            if isinstance(parsed, ItemRef) and parsed.source_id in partial:
                continue
            item = by_ref.get(ref)
            group = None
            if item:
                raw_proj = item.get("omnigent.ai:project")
                if isinstance(raw_proj, str) and raw_proj and not raw_proj.startswith("src:"):
                    group = raw_proj
                else:
                    group = item.get("omnigent.ai:group", {}).get("id")
            conversation = lookup(parsed.session_id) if isinstance(parsed, SessionRef) else None
            if conversation is not None:
                group = conversation.project_id
            if project is not None and group != project:
                continue
            data = annotations.get(ref) or _data(ref)
            if group not in settings_by_project:
                settings_by_project[group] = project_settings(group) if project_settings else {}
            settings = settings_by_project[group]
            expected = self.effective_expected_by(data, item, settings)
            gone = (
                (item is None)
                if isinstance(parsed, ItemRef)
                else bool(session_lookup and conversation is None)
            ) or bool(item and item.get("omnigent.ai:gone"))
            mark_active = _is_mark_active(data, mark_changed_at.get(ref))
            if not mark_active and data.get("board_mark") is not None:
                data = {**data, "board_mark": None, "board_mark_source_updated": None}
            opened = (
                bool(item and item["progress"] in OPEN_PROGRESS and not gone)
                or bool(conversation and not conversation.archived)
            ) and not mark_active
            overdue = opened and expected is not None and expected < now
            waiting = bool(
                item and item.get("omnigent.ai:waiting", {}).get("on") == "user" and opened
            ) or bool(conversation and conversation.pending_elicitation_count and opened)
            interval = settings.get("stall_after_minutes", 120) * 60
            worker = None
            item_owner = item.get("omnigent.ai:owner") if item else None
            if isinstance(item_owner, str) and item_owner.startswith("session:"):
                worker = lookup(item_owner.removeprefix("session:"))
            last_activity = max(
                utc_timestamp(item["updated"]) if item else 0,
                worker.updated_at if worker else 0,
                conversation.updated_at if conversation else 0,
            )
            elapsed = now - last_activity
            active_session = worker or conversation
            stalled = opened and bool(
                interval
                and (elapsed >= interval or overdue)
                and active_session
                and not active_session.archived
                and active_session.live_status not in {"running", "waiting"}
                and not active_session.background_work_running
                and not active_session.pending_elicitation_count
                and not (item and item.get("omnigent.ai:waiting"))
            )
            closed_unticked = bool(
                item
                and item["progress"] not in OPEN_PROGRESS
                and any(not line["done"] for line in (data["checklist"] or ()))
            )
            flags = {
                "starred": data["star"] != 0,
                "watched": data["watch"],
                "overdue": overdue,
                "waiting_on_me": waiting,
                "stalled": stalled,
                "stuck": stalled and elapsed >= interval * max(1, settings.get("max_nudges", 2)),
                "closed_unticked": closed_unticked,
                "marked": mark_active,
            }
            if filter and not flags.get(filter):
                continue
            if cursor and ref <= cursor:
                continue
            result.append(
                {
                    **data,
                    "board_mark_active": mark_active,
                    "item": item,
                    "session": {
                        "id": conversation.id,
                        "title": conversation.title,
                        "project_id": conversation.project_id,
                        "archived": conversation.archived,
                        "live_status": conversation.live_status,
                        "updated_at": conversation.updated_at,
                    }
                    if conversation is not None
                    else None,
                    "gone": gone,
                    "effective_expected_by": expected,
                    **{key: bool(value) for key, value in flags.items()},
                }
            )
        return {
            "items": result[:limit],
            "next_cursor": result[limit - 1]["ref"] if len(result) > limit else None,
            "partial": partial,
        }
