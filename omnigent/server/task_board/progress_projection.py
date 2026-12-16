"""Deterministic 5+1 task-board status classification and indexed SQL digest projections."""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardHistory,
    SqlTaskBoardItem,
    SqlTaskBoardOrganizerQueue,
    SqlTaskBoardSource,
    current_workspace_id,
)
from omnigent.runtime import pending_elicitations
from omnigent.server.task_board.models import (
    NATIVE_SOURCE,
    ReportError,
    utc_text,
    utc_timestamp,
)
from omnigent.server.task_board.overview import (
    DAY_SECONDS,
    HOUR_SECONDS,
    STALLED_THRESHOLD_SECONDS,
    _group_display_name,
    _normalize_session_id,
    _OpenItemSummary,
    _resolve_project_names,
    _summarize_open_row,
    active_board_marks,
)
from omnigent.server.task_board.recovery import recovery_candidates, recovery_rows, window_cursor
from omnigent.server.task_board.references import BareUid, ItemRef, parse_ref
from omnigent.server.task_board.settings import (
    TaskBoardOrganizerSettings,
    read_user_organizer_settings,
)
from omnigent.session_liveness import SessionLiveness
from omnigent.stores.session_liveness_store import SessionLivenessStore
from omnigent.stores.task_board_snapshots import is_counter_visible, is_shadow
from omnigent.stores.task_board_store import TaskBoardStore

ProgressStatus = Literal[
    "shelved",
    "done",
    "awaiting_acceptance",
    "needs_you",
    "running",
    "not_moving",
]

OutcomeCode = Literal[
    "accepted",
    "auto_accepted",
    "completed",
    "cancelled",
    "failed",
    "closed_mark",
]

NotMovingReason = Literal[
    "session_failed",
    "host_offline",
    "blocked_by_item",
    "session_stopped",
    "inactive_72h",
    "scheduled_future",
    "unassigned",
    "telemetry_unknown",
]

OverviewFilterMode = Literal["all", "need", "stopped", "running"]

_WEEK_SECONDS = 7 * DAY_SECONDS
_MONTH_SECONDS = 30 * DAY_SECONDS
_TERMINAL_PROGRESS = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class ClassifiedProgress:
    """Strictly signal-backed 5+1 classification and companion explanation codes."""

    status: ProgressStatus
    outcome_code: OutcomeCode | None
    reason_code: NotMovingReason | None
    reason_text: str
    current_session_ids: tuple[str, ...]
    waiting_note: str | None = None
    waiting_since_at: float | None = None
    blocker_title: str | None = None


def _digest_future_start_at(item: _OpenItemSummary, now: float) -> float | None:
    """Return explicit future start timestamp only; active deadlines do not defer tasks."""
    if item.start_ts is not None and item.start_ts > now:
        return item.start_ts
    return None


def _local_day_text(ts: float, tz_offset_minutes: int) -> str:
    return datetime.fromtimestamp(ts + float(tz_offset_minutes) * 60.0, tz=UTC).date().isoformat()


def _day_window_bounds(
    now: float,
    *,
    day: str | None,
    tz_offset_minutes: int,
) -> tuple[float, float, str]:
    offset_s = float(tz_offset_minutes) * 60.0
    if day is not None:
        if len(day) != 10 or not day.isascii():
            raise ReportError("bad_value", "day", "Invalid date; expected YYYY-MM-DD")
        try:
            parsed = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            raise ReportError("bad_value", "day", "Invalid date; expected YYYY-MM-DD") from None
        if parsed.date().isoformat() != day:
            raise ReportError("bad_value", "day", "Invalid date; expected YYYY-MM-DD")
        start = parsed.timestamp() - offset_s
        return start, start + DAY_SECONDS, day
    return now - DAY_SECONDS, now, _local_day_text(now, tz_offset_minutes)


def _encode_cursor(rank: int, sort_ts: float, key: str) -> str:
    payload = json.dumps(
        {"r": rank, "t": sort_ts, "k": key}, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(raw: str, param_name: str) -> tuple[int, float, str]:
    padded = raw + ("=" * (-len(raw) % 4))
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        return int(data["r"]), float(data["t"]), str(data["k"])
    except (ValueError, KeyError, TypeError, binascii.Error):
        raise ReportError("bad_value", param_name, "Invalid pagination cursor") from None


def _paginate_ranked(
    entries: list[tuple[tuple[int, float, str], dict[str, Any]]],
    *,
    cursor: str | None,
    param_name: str,
    limit: int,
) -> tuple[list[dict[str, Any]], int, bool, str | None]:
    sorted_entries = sorted(entries, key=lambda pair: pair[0])
    total = len(sorted_entries)
    if cursor is not None:
        anchor = _decode_cursor(cursor, param_name)
        filtered = [pair for pair in sorted_entries if pair[0] > anchor]
    else:
        filtered = sorted_entries
    page = filtered[:limit]
    has_more = len(filtered) > limit
    next_cursor = _encode_cursor(*page[-1][0]) if has_more and page else None
    return [payload for _, payload in page], total, has_more, next_cursor


def _effective_offer_state(
    offer: SqlTaskBoardAcceptanceOffer, now: float, tz_offset_minutes: int = 0
) -> tuple[str, float | None, str | None]:
    if offer.state == "pending" and offer.expires_at is not None and offer.expires_at <= now:
        decided = float(offer.expires_at)
        return "auto_accepted", decided, _local_day_text(decided, tz_offset_minutes)
    if offer.state in {"accepted", "auto_accepted"} and offer.decided_at is not None:
        decided = float(offer.decided_at)
        return offer.state, decided, _local_day_text(decided, tz_offset_minutes)
    return offer.state, offer.decided_at, offer.daily_notice_date


def _parse_optional_utc(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return utc_timestamp(value)
    except ValueError:
        return None


def _extract_current_sessions(
    body: Mapping[str, Any],
    summary: _OpenItemSummary,
    archived_sessions: Mapping[str, int | None],
) -> tuple[str, ...]:
    """Return ONLY active/current assigned session ids (never ended historical spans)."""
    current: list[str] = []
    seen: set[str] = set()

    def _add(raw_sid: Any) -> None:
        if not isinstance(raw_sid, str) or not raw_sid:
            return
        norm = _normalize_session_id(raw_sid)
        if norm and norm not in seen:
            seen.add(norm)
            current.append(norm)

    owner_val = body.get("omnigent.ai:owner")
    if isinstance(owner_val, str) and owner_val.startswith("session:"):
        _add(owner_val.removeprefix("session:"))

    for sid, _from_ts in summary.unended_native_spans:
        norm = _normalize_session_id(sid)
        if norm is None:
            continue
        archived_at = archived_sessions.get(sid)
        if archived_at is None:
            archived_at = archived_sessions.get(norm)
        if archived_at is None:
            _add(norm)

    display = body.get("omnigent.ai:sourceDisplay")
    if isinstance(display, Mapping):
        sessions = display.get("sessions")
        if isinstance(sessions, list):
            for sess in sessions:
                if isinstance(sess, Mapping) and sess.get("status") == "running":
                    _add(sess.get("id"))

    for sid in summary.non_native_live_sessions:
        _add(sid)

    return tuple(current)


def _extract_depends_on_refs(row: SqlTaskBoardItem) -> tuple[tuple[str, str], ...]:
    body = row.body if isinstance(row.body, Mapping) else {}
    related = body.get("relatedTo")
    if not isinstance(related, Mapping):
        return ()
    refs: list[tuple[str, str]] = []
    for raw_ref, raw_rel in related.items():
        if not isinstance(raw_ref, str) or not isinstance(raw_rel, Mapping):
            continue
        rel_map = (
            raw_rel.get("relation") if isinstance(raw_rel.get("relation"), Mapping) else raw_rel
        )
        if not isinstance(rel_map, Mapping):
            continue
        if not (bool(rel_map.get("depends-on")) or bool(rel_map.get("dependsOn"))):
            continue
        try:
            parsed = parse_ref(raw_ref)
        except ReportError:
            continue
        if isinstance(parsed, ItemRef):
            refs.append((parsed.source_id, parsed.uid))
        elif isinstance(parsed, BareUid):
            refs.append((row.source_id, parsed.uid))
    return tuple(refs)


def _extract_item_shelved_at(row: SqlTaskBoardItem) -> float | None:
    body = row.body if isinstance(row.body, Mapping) else {}
    explicit = _parse_optional_utc(body.get("omnigent.ai:shelvedAt"))
    if explicit is not None:
        return explicit
    updated = _parse_optional_utc(body.get("updated"))
    return updated if updated is not None else float(row.changed_at)


def _extract_plan_step(body: Mapping[str, Any] | None) -> tuple[int, int, str] | None:
    if not isinstance(body, Mapping):
        return None
    plan = body.get("omnigent.ai:planProgress")
    if not isinstance(plan, Mapping):
        checklist = body.get("omnigent.ai:checklist")
        if isinstance(checklist, list) and checklist:
            total = len(checklist)
            done = sum(
                1 for entry in checklist if isinstance(entry, Mapping) and bool(entry.get("done"))
            )
            current = min(total, done + 1) if done < total else total
            label = f"已完成 {total}/{total} 步" if done == total else f"第 {current}/{total} 步"
            return done, total, label
        return None
    raw_total = plan.get("total")
    raw_done = plan.get("done")
    if (
        isinstance(raw_total, int)
        and raw_total > 0
        and isinstance(raw_done, int)
        and raw_done >= 0
    ):
        current = min(raw_total, raw_done + 1) if raw_done < raw_total else raw_total
        label = (
            f"已完成 {raw_total}/{raw_total} 步"
            if raw_done >= raw_total
            else f"第 {current}/{raw_total} 步"
        )
        return raw_done, raw_total, label
    return None


def _summarize_step_progress(
    confirmed_items: Iterable[tuple[bool, Mapping[str, Any] | None, _OpenItemSummary | None]],
) -> tuple[int, int, str]:
    total = 0
    done = 0
    has_active = False
    first_plan: tuple[int, int, str] | None = None
    for is_closed, body, summary in confirmed_items:
        total += 1
        if first_plan is None:
            first_plan = _extract_plan_step(body)
        if is_closed:
            done += 1
        elif summary is not None and summary.progress == "in-process":
            has_active = True
    if first_plan is not None and total <= 1:
        return first_plan
    if total == 0:
        return 0, 0, ""
    if done >= total:
        return total, total, f"已完成 {total}/{total} 步"
    current_step = min(total, done + 1 if has_active or done > 0 else 1)
    return done, total, f"第 {current_step}/{total} 步"


def _item_activity_ts(
    summary: _OpenItemSummary, archived_sessions: Mapping[str, int | None]
) -> float | None:
    activity_ts = (
        summary.last_activity_ts if summary.last_activity_ts is not None else summary.updated_ts
    )
    candidates: list[float] = [activity_ts] if activity_ts is not None else []
    for sid, from_ts in summary.unended_native_spans:
        norm = _normalize_session_id(sid)
        arch = archived_sessions.get(sid)
        if arch is None and norm is not None:
            arch = archived_sessions.get(norm)
        if arch is not None:
            candidates.append(max(from_ts, float(arch)) if from_ts is not None else float(arch))
    return max(candidates) if candidates else None


def _acceptance_in_done_window(
    offer: SqlTaskBoardAcceptanceOffer,
    as_of: float,
    tz_offset_minutes: int,
    *,
    active_day: str,
    done_48h_cutoff: float,
) -> float | None:
    eff_state, eff_decided, eff_notice = _effective_offer_state(offer, as_of, tz_offset_minutes)
    if eff_state not in {"accepted", "auto_accepted"} or eff_decided is None:
        return None
    if eff_decided < done_48h_cutoff:
        return None
    notice_day = eff_notice or _local_day_text(eff_decided, tz_offset_minutes)
    if notice_day != active_day:
        return None
    return float(eff_decided)


def _active_board_mark(
    row: SqlTaskBoardItem,
    summary: _OpenItemSummary,
    active_marks: Mapping[tuple[str, str], tuple[str, float | None]],
) -> str | None:
    """Return active non-native board_mark unless superseded by source update."""
    if row.source_id == NATIVE_SOURCE:
        return None
    mark = active_marks.get((row.source_id, row.uid))
    if mark is None:
        return None
    if mark[1] is not None and summary.changed_at > mark[1] + 1e-6:
        return None
    return mark[0]


def classify_progress_status(
    *,
    is_ask: bool,
    ask_shelved: bool,
    ask_closed: bool,
    pending_offer: SqlTaskBoardAcceptanceOffer | None,
    latest_decided_offer: SqlTaskBoardAcceptanceOffer | None,
    has_open_followup: bool,
    item_rows: Sequence[SqlTaskBoardItem],
    item_summaries: Sequence[_OpenItemSummary],
    current_session_ids: Sequence[str],
    archived_sessions: Mapping[str, int | None],
    linked_liveness: Mapping[str, SessionLiveness] | None,
    child_liveness: Mapping[str, Mapping[str, SessionLiveness]],
    actionable_prompts: Mapping[str, Mapping[str, tuple[str, str]]],
    active_marks: Mapping[tuple[str, str], tuple[str, float | None]],
    dependency_open_by_ref: Mapping[tuple[str, str], str],
    now: float,
    tz_offset_minutes: int = 0,
) -> ClassifiedProgress:
    """Classify one Ask or standalone item into the design's 5+1 statuses with exact precedence."""
    cur_sids = tuple(current_session_ids)

    # 0 (Fold): Shelved
    if ask_shelved:
        return ClassifiedProgress(
            status="shelved",
            outcome_code=None,
            reason_code=None,
            reason_text="已搁置",
            current_session_ids=(),
        )

    visible_open: list[tuple[SqlTaskBoardItem, _OpenItemSummary]] = []
    all_marked_closed = bool(item_rows)
    all_marked_shelved = bool(item_rows)
    any_closed_mark = False
    for row, summary in zip(item_rows, item_summaries, strict=True):
        active_mark = _active_board_mark(row, summary, active_marks)
        marked_closed = active_mark == "closed"
        marked_shelved = active_mark == "shelved"
        if not (marked_closed or row.closed_key is not None or row.progress in _TERMINAL_PROGRESS):
            all_marked_closed = False
        if marked_closed:
            any_closed_mark = True
        if not (summary.shelved or marked_shelved):
            all_marked_shelved = False
        if not (marked_closed or row.closed_key is not None):
            visible_open.append((row, summary))

    if item_rows and all_marked_shelved and not all_marked_closed:
        return ClassifiedProgress(
            status="shelved",
            outcome_code=None,
            reason_code=None,
            reason_text="已搁置",
            current_session_ids=(),
        )

    # 2 before 1 when pending acceptance offer exists (even if item progress is completed).
    if pending_offer is not None:
        eff_state, _eff_decided, _ = _effective_offer_state(pending_offer, now, tz_offset_minutes)
        if eff_state == "pending":
            return ClassifiedProgress(
                status="awaiting_acceptance",
                outcome_code=None,
                reason_code=None,
                reason_text="已做完，等你验收",
                current_session_ids=(),
            )
        if eff_state == "auto_accepted" and latest_decided_offer is None:
            latest_decided_offer = pending_offer

    # 1: Done (checked BEFORE linked sessions so lingering sessions cannot revive accepted Asks).
    if is_ask:
        if ask_closed:
            outcome: OutcomeCode = "closed_mark"
            if latest_decided_offer is not None:
                eff_s, _, _ = _effective_offer_state(latest_decided_offer, now, tz_offset_minutes)
                if eff_s == "accepted":
                    outcome = "accepted"
                elif eff_s == "auto_accepted":
                    outcome = "auto_accepted"
            label = (
                "你已验收通过"
                if outcome == "accepted"
                else "满 3 天未提异议自动验收"
                if outcome == "auto_accepted"
                else "已结束"
            )
            return ClassifiedProgress(
                status="done",
                outcome_code=outcome,
                reason_code=None,
                reason_text=label,
                current_session_ids=(),
            )
        if (
            latest_decided_offer is not None
            and not has_open_followup
            and _effective_offer_state(latest_decided_offer, now, tz_offset_minutes)[0]
            in {"accepted", "auto_accepted"}
        ):
            eff_s, _, _ = _effective_offer_state(latest_decided_offer, now, tz_offset_minutes)
            outcome = "accepted" if eff_s == "accepted" else "auto_accepted"
            label = "你已验收通过" if outcome == "accepted" else "满 3 天未提异议自动验收"
            return ClassifiedProgress(
                status="done",
                outcome_code=outcome,
                reason_code=None,
                reason_text=label,
                current_session_ids=(),
            )
    else:
        # Standalone item
        if item_rows:
            row = item_rows[0]
            if row.progress in _TERMINAL_PROGRESS or row.closed_key is not None or any_closed_mark:
                outcome = (
                    "failed"
                    if row.progress == "failed"
                    else "cancelled"
                    if row.progress == "cancelled"
                    else "closed_mark"
                    if any_closed_mark and row.progress not in _TERMINAL_PROGRESS
                    else "completed"
                )
                if latest_decided_offer is not None:
                    eff_s, _, _ = _effective_offer_state(
                        latest_decided_offer, now, tz_offset_minutes
                    )
                    if eff_s == "accepted":
                        outcome = "accepted"
                    elif eff_s == "auto_accepted":
                        outcome = "auto_accepted"
                return ClassifiedProgress(
                    status="done",
                    outcome_code=outcome,
                    reason_code=None,
                    reason_text="已完成"
                    if outcome in {"completed", "accepted", "auto_accepted"}
                    else "已结束",
                    current_session_ids=(),
                )

    # 3: Needs you (backed strictly by server actionable prompts or explicit waiting.on="user").
    for sid in cur_sids:
        liveness = linked_liveness.get(sid) if linked_liveness is not None else None
        has_own_prompt = bool(actionable_prompts.get(sid))
        child_map = child_liveness.get(sid, {})
        has_child_prompt = any(bool(actionable_prompts.get(cid)) for cid in child_map)
        if has_child_prompt or (liveness == "inbox" and has_own_prompt):
            return ClassifiedProgress(
                status="needs_you",
                outcome_code=None,
                reason_code=None,
                reason_text="会话有待确认操作或审批",
                current_session_ids=cur_sids,
            )

    for _row, summary in visible_open:
        wait_ts = summary.active_waiting_at(now)
        if wait_ts is not None:
            note = (
                summary.waiting_note.strip()
                if isinstance(summary.waiting_note, str) and summary.waiting_note.strip()
                else None
            )
            return ClassifiedProgress(
                status="needs_you",
                outcome_code=None,
                reason_code=None,
                reason_text=note or "明确标记待你处理",
                current_session_ids=cur_sids,
                waiting_note=note,
                waiting_since_at=wait_ts,
            )

    # 4: Running (current session in {"running", "background"} or child in those two).
    running_sids: list[str] = []
    if linked_liveness is not None:
        for sid in cur_sids:
            state = linked_liveness.get(sid)
            if state in {"running", "background"}:
                running_sids.append(sid)
            elif state == "children":
                children = child_liveness.get(sid, {})
                if any(st in {"running", "background"} for st in children.values()):
                    running_sids.append(sid)
    if running_sids:
        return ClassifiedProgress(
            status="running",
            outcome_code=None,
            reason_code=None,
            reason_text="进行中",
            current_session_ids=tuple(running_sids),
        )

    # 5: Not moving (strict 8-level reason precedence).
    cur_states = (
        [linked_liveness.get(sid) for sid in cur_sids] if linked_liveness is not None else []
    )

    # 5.1 session_failed
    if "failed" in cur_states or any(row.progress == "failed" for row, _ in visible_open):
        return ClassifiedProgress(
            status="not_moving",
            outcome_code=None,
            reason_code="session_failed",
            reason_text="会话执行异常失败",
            current_session_ids=cur_sids,
        )

    # 5.2 host_offline
    if "offline" in cur_states:
        return ClassifiedProgress(
            status="not_moving",
            outcome_code=None,
            reason_code="host_offline",
            reason_text="运行所在主机已离线",
            current_session_ids=cur_sids,
        )

    # 5.3 blocked_by_item
    for row, _summary in visible_open:
        for dep_ref in _extract_depends_on_refs(row):
            if dep_ref in dependency_open_by_ref:
                blocker_title = dependency_open_by_ref[dep_ref]
                return ClassifiedProgress(
                    status="not_moving",
                    outcome_code=None,
                    reason_code="blocked_by_item",
                    reason_text=f"等前置「{blocker_title}」",
                    current_session_ids=cur_sids,
                    blocker_title=blocker_title,
                )

    # 5.4 session_stopped
    if "stopped" in cur_states:
        return ClassifiedProgress(
            status="not_moving",
            outcome_code=None,
            reason_code="session_stopped",
            reason_text="关联会话已停止",
            current_session_ids=cur_sids,
        )

    # 5.5 inactive_72h
    for _row, summary in visible_open:
        if summary.progress == "in-process":
            act_ts = _item_activity_ts(summary, archived_sessions)
            if act_ts is not None and (now - act_ts) > STALLED_THRESHOLD_SECONDS:
                return ClassifiedProgress(
                    status="not_moving",
                    outcome_code=None,
                    reason_code="inactive_72h",
                    reason_text="超过 72 小时未见新进展",
                    current_session_ids=cur_sids,
                )

    # 5.6 scheduled_future (_digest_future_start_at checks start > now, or liveness == "timer").
    soonest_start: float | None = None
    for _row, summary in visible_open:
        st = _digest_future_start_at(summary, now)
        if st is not None:
            soonest_start = min(soonest_start, st) if soonest_start is not None else st
    if soonest_start is not None or "timer" in cur_states:
        text = (
            f"已排程至 {utc_text(soonest_start)}"
            if soonest_start is not None
            else "等待定时器唤醒"
        )
        return ClassifiedProgress(
            status="not_moving",
            outcome_code=None,
            reason_code="scheduled_future",
            reason_text=text,
            current_session_ids=cur_sids,
        )

    # 5.8 telemetry_unknown vs 5.7 unassigned
    if cur_sids and (
        linked_liveness is None or any(linked_liveness.get(sid) is None for sid in cur_sids)
    ):
        return ClassifiedProgress(
            status="not_moving",
            outcome_code=None,
            reason_code="telemetry_unknown",
            reason_text="暂无会话状态遥测",
            current_session_ids=cur_sids,
        )

    return ClassifiedProgress(
        status="not_moving",
        outcome_code=None,
        reason_code="unassigned",
        reason_text="尚未分配活动执行任务" if not item_rows else "当前无活动执行会话",
        current_session_ids=cur_sids,
    )


def _visible_source_rows(session: Session, ws: int, owner: str) -> dict[str, SqlTaskBoardSource]:
    rows = list(
        session.scalars(
            select(SqlTaskBoardSource).where(
                SqlTaskBoardSource.workspace_id == ws,
                SqlTaskBoardSource.owner_id == owner,
                SqlTaskBoardSource.source_id != "",
            )
        )
    )
    return {row.source_id: row for row in rows if not is_shadow(row) and is_counter_visible(row)}


def _batch_session_signals(
    store: TaskBoardStore,
    session: Session,
    owner: str,
    liveness_store: SessionLivenessStore | None,
    online_hosts: Collection[str],
    open_items: Sequence[tuple[SqlTaskBoardItem, _OpenItemSummary]],
    now: float,
) -> tuple[
    dict[tuple[str, str], tuple[str, ...]],
    dict[str, SessionLiveness] | None,
    dict[str, dict[str, SessionLiveness]],
    dict[str, dict[str, tuple[str, str]]],
    dict[str, int | None],
]:
    archived_sessions: dict[str, int | None] = {}
    if store.session_lookup is not None:
        native_ids = {
            norm
            for _, summary in open_items
            for sid, _ in summary.unended_native_spans
            if (norm := _normalize_session_id(sid)) is not None
        }
        if native_ids:
            archived_sessions = store.session_lookup(session, owner, native_ids)

    item_current_sids: dict[tuple[str, str], tuple[str, ...]] = {}
    all_cur_sids: set[str] = set()
    for row, summary in open_items:
        body = row.body if isinstance(row.body, Mapping) else {}
        sids = _extract_current_sessions(body, summary, archived_sessions)
        item_current_sids[(row.source_id, row.uid)] = sids
        all_cur_sids.update(sids)

    linked_liveness: dict[str, SessionLiveness] | None = None
    child_liveness: dict[str, dict[str, SessionLiveness]] = {}
    prompt_query_ids = set(all_cur_sids)
    if liveness_store is not None and all_cur_sids:
        linked_liveness = liveness_store.get_many(owner, all_cur_sids, online_hosts, now=now)
        child_liveness = liveness_store.children_liveness_for_parents(
            owner, all_cur_sids, online_hosts, now=now
        )
        for child_map in child_liveness.values():
            prompt_query_ids.update(child_map.keys())

    prompts = (
        pending_elicitations.actionable_prompts_for(sorted(prompt_query_ids))
        if prompt_query_ids
        else {}
    )
    return item_current_sids, linked_liveness, child_liveness, prompts, archived_sessions


def _build_overview_headline(counts: Mapping[str, int]) -> str:
    parts: list[str] = []
    need = counts.get("awaiting_acceptance", 0) + counts.get("needs_you", 0)
    if need > 0:
        parts.append(f"{need} 项待你处理")
    if counts.get("running", 0) > 0:
        parts.append(f"{counts['running']} 项进行中")
    if counts.get("not_moving", 0) > 0:
        parts.append(f"{counts['not_moving']} 项未见进行")
    if not parts:
        done_48h = counts.get("done_48h", 0)
        if done_48h > 0:
            return f"近 48 小时已结束 {done_48h} 项"
        return "暂无进行中需求"
    return " · ".join(parts)


def _collect_closed_pending_standalone(
    session: Session,
    ws: int,
    owner: str,
    pending_offer_by_item: Mapping[tuple[str, str], SqlTaskBoardAcceptanceOffer],
    *,
    visible_ids: Iterable[str],
    open_row_by_key: Mapping[tuple[str, str], SqlTaskBoardItem],
    confirmed_items: Collection[tuple[str, str]],
    active_ask_ids: Collection[str],
    known_items: Mapping[tuple[str, str], SqlTaskBoardItem],
) -> list[tuple[SqlTaskBoardItem, _OpenItemSummary]]:
    """Collect closed standalone items still carrying an active pending acceptance offer."""
    visible_set = set(visible_ids)
    result: list[tuple[SqlTaskBoardItem, _OpenItemSummary]] = []
    for ref, offer in pending_offer_by_item.items():
        if ref in open_row_by_key or ref in confirmed_items or ref[0] not in visible_set:
            continue
        if offer.ask_id is not None and offer.ask_id in active_ask_ids:
            continue
        row = known_items.get(ref) or session.get(SqlTaskBoardItem, (ws, owner, ref[0], ref[1]))
        if row is not None and row.gone_at is None:
            result.append((row, _summarize_open_row(row)))
    return result


def read_overview_progress(
    store: TaskBoardStore,
    owner: str,
    *,
    filter_mode: OverviewFilterMode = "all",
    recovery_signals: dict[str, dict[str, Any]] | None = None,
    next_root: str | None = None,
    cursor: str | None = None,
    page_size: int = 4,
    backfill_days: int | None = None,
    project: str | None = None,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    tz_offset_minutes: int = 0,
    settle_expired: bool = True,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
    user_preferences_store: Any | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Query indexed SQL directly for fixed-page Overview cards and deduplicated filter counts."""
    as_of = float(now) if now is not None else time.time()
    after, cursor = window_cursor(cursor) if filter_mode == "stopped" else (None, cursor)
    if recovery_signals is None:
        recovery_signals, _, next_root = (
            recovery_candidates(liveness_store, owner, online_hosts, as_of, after=after)
            if liveness_store is not None
            else ({}, [], None)
        )
    if settle_expired:
        store.settle_expired_offers(
            owner,
            tz_offset_minutes=tz_offset_minutes,
            now=datetime.fromtimestamp(as_of, tz=UTC),
        )
    settings: TaskBoardOrganizerSettings = read_user_organizer_settings(
        user_preferences_store, owner
    )
    effective_backfill = settings.backfill_days if backfill_days is None else max(0, backfill_days)
    cutoff_recent = as_of - float(effective_backfill) * DAY_SECONDS
    done_48h_cutoff = as_of - 48.0 * HOUR_SECONDS
    bounded_size = max(1, min(50, int(page_size)))

    def _run(session: Session) -> dict[str, Any]:
        ws = current_workspace_id()
        visible_sources = _visible_source_rows(session, ws, owner)
        visible_ids = sorted(visible_sources)

        open_rows: list[SqlTaskBoardItem] = []
        if visible_ids:
            open_stmt = select(SqlTaskBoardItem).where(
                SqlTaskBoardItem.workspace_id == ws,
                SqlTaskBoardItem.owner_id == owner,
                SqlTaskBoardItem.closed_key.is_(None),
                SqlTaskBoardItem.gone_at.is_(None),
                SqlTaskBoardItem.source_id.in_(visible_ids),
            )
            if project is not None:
                open_stmt = open_stmt.where(SqlTaskBoardItem.project_key == project)
            open_rows = list(session.scalars(open_stmt))

        open_pairs = [(row, _summarize_open_row(row)) for row in open_rows]
        open_row_by_key = {(row.source_id, row.uid): row for row, _ in open_pairs}
        open_sum_by_key = {(row.source_id, row.uid): summary for row, summary in open_pairs}
        dep_open_titles = {
            (row.source_id, row.uid): summary.title
            for row, summary in open_pairs
            if summary.progress not in _TERMINAL_PROGRESS and row.closed_key is None
        }

        ask_stmt = select(SqlTaskBoardAsk).where(
            SqlTaskBoardAsk.workspace_id == ws,
            SqlTaskBoardAsk.owner_id == owner,
            ~SqlTaskBoardAsk.ask_id.like("cand_%"),
        )
        if project is not None:
            ask_stmt = ask_stmt.where(SqlTaskBoardAsk.project_key == project)
        asks = list(session.scalars(ask_stmt))
        reopened_open_asks = {
            ask.reopened_from_ask_id
            for ask in asks
            if ask.reopened_from_ask_id and ask.closed_at is None
        }

        links = list(
            session.scalars(
                select(SqlTaskBoardAskLink).where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                )
            )
        )
        confirmed_by_ask: dict[str, list[tuple[str, str]]] = {}
        confirmed_items_set: set[tuple[str, str]] = set()
        suggested_count_by_ask: dict[str, int] = {}
        for lnk in links:
            if lnk.link_state == "confirmed":
                confirmed_by_ask.setdefault(lnk.ask_id, []).append((lnk.source_id, lnk.uid))
                confirmed_items_set.add((lnk.source_id, lnk.uid))
            elif lnk.link_state == "suggested":
                suggested_count_by_ask[lnk.ask_id] = suggested_count_by_ask.get(lnk.ask_id, 0) + 1

        # Fetch closed items referenced by open Asks for dependency/outcome correctness.
        missing_refs = [
            ref
            for ask in asks
            for ref in confirmed_by_ask.get(ask.ask_id, [])
            if ref not in open_row_by_key
        ]
        closed_linked_rows: dict[tuple[str, str], SqlTaskBoardItem] = {}
        for src_id, uid in missing_refs:
            found = session.get(SqlTaskBoardItem, (ws, owner, src_id, uid))
            if found is not None and found.gone_at is None:
                closed_linked_rows[(src_id, uid)] = found

        offer_stmt = select(SqlTaskBoardAcceptanceOffer).where(
            SqlTaskBoardAcceptanceOffer.workspace_id == ws,
            SqlTaskBoardAcceptanceOffer.owner_id == owner,
        )
        if project is not None:
            offer_stmt = offer_stmt.where(SqlTaskBoardAcceptanceOffer.project_key == project)
        offers = list(
            session.scalars(
                offer_stmt.order_by(
                    SqlTaskBoardAcceptanceOffer.offered_at.desc(),
                    SqlTaskBoardAcceptanceOffer.offer_id.asc(),
                )
            )
        )
        pending_offer_by_ask: dict[str, SqlTaskBoardAcceptanceOffer] = {}
        decided_offer_by_ask: dict[str, SqlTaskBoardAcceptanceOffer] = {}
        pending_offer_by_item: dict[tuple[str, str], SqlTaskBoardAcceptanceOffer] = {}
        decided_offer_by_item: dict[tuple[str, str], SqlTaskBoardAcceptanceOffer] = {}
        active_day = _local_day_text(as_of, tz_offset_minutes)
        for offer in offers:
            eff_state, _eff_decided, _ = _effective_offer_state(offer, as_of, tz_offset_minutes)
            if eff_state == "pending":
                if offer.ask_id and offer.ask_id not in pending_offer_by_ask:
                    pending_offer_by_ask[offer.ask_id] = offer
                if offer.uid and (offer.source_id, offer.uid) not in pending_offer_by_item:
                    pending_offer_by_item[(offer.source_id, offer.uid)] = offer
            elif eff_state in {"accepted", "auto_accepted"}:
                if offer.ask_id and offer.ask_id not in decided_offer_by_ask:
                    decided_offer_by_ask[offer.ask_id] = offer
                if offer.uid and (offer.source_id, offer.uid) not in decided_offer_by_item:
                    decided_offer_by_item[(offer.source_id, offer.uid)] = offer

        closed_pending_standalone = _collect_closed_pending_standalone(
            session,
            ws,
            owner,
            pending_offer_by_item,
            visible_ids=visible_ids,
            open_row_by_key=open_row_by_key,
            confirmed_items=confirmed_items_set,
            active_ask_ids={a.ask_id for a in asks},
            known_items=closed_linked_rows,
        )

        closed_recent_proj_ts: dict[str, float] = {}
        if visible_ids:
            closed_proj_rows = session.execute(
                select(SqlTaskBoardItem.project_key, func.max(SqlTaskBoardItem.closed_key))
                .where(
                    SqlTaskBoardItem.workspace_id == ws,
                    SqlTaskBoardItem.owner_id == owner,
                    SqlTaskBoardItem.closed_key.is_not(None),
                    SqlTaskBoardItem.closed_key >= min(cutoff_recent, done_48h_cutoff),
                    SqlTaskBoardItem.gone_at.is_(None),
                    SqlTaskBoardItem.source_id.in_(visible_ids),
                )
                .group_by(SqlTaskBoardItem.project_key)
            ).all()
            for pk, max_ts in closed_proj_rows:
                if max_ts is not None:
                    closed_recent_proj_ts[str(pk)] = float(max_ts)

        item_cur_sids, linked_liveness, child_liveness, prompts, archived_sessions = (
            _batch_session_signals(
                store, session, owner, liveness_store, online_hosts, open_pairs, as_of
            )
        )
        marks = active_board_marks(
            session,
            lambda model, own: (model.workspace_id == ws, model.owner_id == own),
            owner,
        )

        queue_rows = {
            row.project_key: row
            for row in session.scalars(
                select(SqlTaskBoardOrganizerQueue).where(
                    SqlTaskBoardOrganizerQueue.workspace_id == ws,
                    SqlTaskBoardOrganizerQueue.owner_id == owner,
                )
            )
        }
        cand_asks = list(
            session.scalars(
                select(SqlTaskBoardAsk).where(
                    SqlTaskBoardAsk.workspace_id == ws,
                    SqlTaskBoardAsk.owner_id == owner,
                    SqlTaskBoardAsk.ask_id.like("cand_%"),
                )
            )
        )
        cand_groups_by_proj: dict[str, int] = {}
        for cand in cand_asks:
            if suggested_count_by_ask.get(cand.ask_id, 0) >= 2:
                cand_groups_by_proj[cand.project_key] = (
                    cand_groups_by_proj.get(cand.project_key, 0) + 1
                )

        projects: dict[str, dict[str, Any]] = {}

        def _bucket(pk: str) -> dict[str, Any]:
            entry = projects.get(pk)
            if entry is None:
                q = queue_rows.get(pk)
                entry = {
                    "project_key": pk,
                    "counts": {
                        "shelved": 0,
                        "done_48h": 0,
                        "awaiting_acceptance": 0,
                        "needs_you": 0,
                        "running": 0,
                        "not_moving": 0,
                        "possible_related": cand_groups_by_proj.get(pk, 0),
                    },
                    "has_active_work": False,
                    "last_activity_at": closed_recent_proj_ts.get(pk),
                    "top_need": None,
                    "organizer_summary": q.last_summary if q is not None else None,
                    "last_organized_at": q.last_run_at if q is not None else None,
                    "dirty": bool(
                        q is not None
                        and (q.dirty_rev > q.processed_rev or q.remaining_backlog > 0)
                    ),
                }
                projects[pk] = entry
            return entry

        need_rank_map = {
            "awaiting_acceptance": 0,
            "needs_you": 1,
            "session_failed": 2,
            "inactive_72h": 3,
        }
        need_rows_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        stopped_sessions: dict[str, dict[str, Any]] = {}

        def _need_actions(cl: ClassifiedProgress) -> list[str]:
            if cl.status == "awaiting_acceptance":
                return ["accept", "reject"]
            if cl.status == "needs_you":
                return ["handle"]
            if cl.reason_code == "session_failed":
                return ["view_failed_session", "resume_new_session", "shelve"]
            if cl.reason_code == "inactive_72h":
                return ["resume_new_session", "shelve"]
            return []

        def _record_stopped_sessions(
            cur_sids: Sequence[str],
            *,
            pk: str,
            title: str,
            ask_id: str | None,
            source_id: str | None,
            uid: str | None,
            ts: float,
        ) -> None:
            if linked_liveness is None:
                return
            for sid in cur_sids:
                s_state = linked_liveness.get(sid)
                if s_state not in {"failed", "stopped"}:
                    continue
                existing = stopped_sessions.get(sid)
                if existing is None:
                    reason_code: NotMovingReason = (
                        "session_failed" if s_state == "failed" else "session_stopped"
                    )
                    stopped_sessions[sid] = {
                        "session_id": sid,
                        "project_key": pk,
                        "kind": "session_recovery",
                        "ask_id": ask_id,
                        "source": source_id,
                        "uid": uid,
                        "title": title,
                        "status": "not_moving",
                        "reason_code": reason_code,
                        "reason_text": "会话执行异常失败"
                        if s_state == "failed"
                        else "关联会话已停止",
                        "waiting_note": None,
                        "blocker_title": None,
                        "current_sessions": [sid],
                        "pending_offer": None,
                        "affected_count": 1,
                        "actions": [
                            "view_failed_session",
                            "resume",
                            "shelve",
                            "close_session",
                        ]
                        if s_state == "failed"
                        else ["resume", "shelve", "close_session"],
                        "_ts": ts,
                    }
                else:
                    existing["affected_count"] = int(existing["affected_count"]) + 1
                    if ts > float(existing["_ts"]):
                        existing["_ts"] = ts
                        existing["project_key"] = pk
                        existing["title"] = title
                        existing["ask_id"] = ask_id
                        existing["source"] = source_id
                        existing["uid"] = uid

        def _top_need_rank(cl: ClassifiedProgress) -> int:
            if cl.status in {"awaiting_acceptance", "needs_you"}:
                return need_rank_map[cl.status]
            if cl.reason_code in {"session_failed", "inactive_72h"}:
                return need_rank_map[cl.reason_code]
            return 99

        top_need_rank_by_proj: dict[str, int] = {}

        for ask in asks:
            pk = ask.project_key or ""
            b = _bucket(pk)
            b["counts"]["possible_related"] += suggested_count_by_ask.get(ask.ask_id, 0)
            ask_ts = float(ask.updated_at)
            b["last_activity_at"] = (
                max(b["last_activity_at"], ask_ts) if b["last_activity_at"] is not None else ask_ts
            )
            refs = confirmed_by_ask.get(ask.ask_id, [])
            ask_rows: list[SqlTaskBoardItem] = []
            ask_sums: list[_OpenItemSummary] = []
            ask_cur_sids: list[str] = []
            seen_sids: set[str] = set()
            for ref in refs:
                row = open_row_by_key.get(ref) or closed_linked_rows.get(ref)
                if row is None:
                    continue
                summary = open_sum_by_key.get(ref) or _summarize_open_row(row)
                ask_rows.append(row)
                ask_sums.append(summary)
                ask_ts = max(ask_ts, float(row.changed_at))
                for sid in item_cur_sids.get(ref, ()):
                    if sid not in seen_sids:
                        seen_sids.add(sid)
                        ask_cur_sids.append(sid)

            pending_offer = pending_offer_by_ask.get(ask.ask_id)
            classified = classify_progress_status(
                is_ask=True,
                ask_shelved=ask.shelved_at is not None,
                ask_closed=ask.closed_at is not None,
                pending_offer=pending_offer,
                latest_decided_offer=decided_offer_by_ask.get(ask.ask_id),
                has_open_followup=ask.ask_id in reopened_open_asks,
                item_rows=ask_rows,
                item_summaries=ask_sums,
                current_session_ids=ask_cur_sids,
                archived_sessions=archived_sessions,
                linked_liveness=linked_liveness,
                child_liveness=child_liveness,
                actionable_prompts=prompts,
                active_marks=marks,
                dependency_open_by_ref=dep_open_titles,
                now=as_of,
                tz_offset_minutes=tz_offset_minutes,
            )
            if classified.status == "done":
                decided_ask_offer = decided_offer_by_ask.get(ask.ask_id)
                done_ts_ask: float | None = None
                if decided_ask_offer is not None and classified.outcome_code in {
                    "accepted",
                    "auto_accepted",
                }:
                    done_ts_ask = _acceptance_in_done_window(
                        decided_ask_offer,
                        as_of,
                        tz_offset_minutes,
                        active_day=active_day,
                        done_48h_cutoff=done_48h_cutoff,
                    )
                else:
                    cand_ts_ask = float(ask.closed_at or ask.updated_at)
                    if cand_ts_ask >= done_48h_cutoff:
                        done_ts_ask = cand_ts_ask
                if done_ts_ask is not None:
                    b["counts"]["done_48h"] += 1
                    b["last_activity_at"] = (
                        max(b["last_activity_at"], done_ts_ask)
                        if b["last_activity_at"] is not None
                        else done_ts_ask
                    )
            elif classified.status in b["counts"]:
                b["counts"][classified.status] += 1

            if classified.status in {"awaiting_acceptance", "needs_you", "running", "not_moving"}:
                b["has_active_work"] = True
            if classified.status not in {"shelved", "done"}:
                _record_stopped_sessions(
                    ask_cur_sids,
                    pk=pk,
                    title=ask.title,
                    ask_id=ask.ask_id,
                    source_id=None,
                    uid=None,
                    ts=ask_ts,
                )
            need_actions = _need_actions(classified)
            t_rank = _top_need_rank(classified)
            if t_rank < top_need_rank_by_proj.get(pk, 99):
                top_need_rank_by_proj[pk] = t_rank
                b["top_need"] = {
                    "ask_id": ask.ask_id,
                    "title": ask.title,
                    "status": classified.status,
                    "reason_code": classified.reason_code,
                    "reason": classified.reason_text,
                }
            if need_actions:
                need_rows_entries.append(
                    (
                        (t_rank, -ask_ts, ask.ask_id),
                        {
                            "project_key": pk,
                            "kind": "ask",
                            "ask_id": ask.ask_id,
                            "source": None,
                            "uid": None,
                            "title": ask.title,
                            "status": classified.status,
                            "reason_code": classified.reason_code,
                            "reason_text": classified.reason_text,
                            "waiting_note": classified.waiting_note,
                            "blocker_title": classified.blocker_title,
                            "current_sessions": list(classified.current_session_ids),
                            "pending_offer": _offer_payload(
                                pending_offer, as_of, tz_offset_minutes
                            )
                            if pending_offer is not None
                            and classified.status == "awaiting_acceptance"
                            else None,
                            "updated_at": utc_text(ask_ts),
                            "actions": need_actions,
                        },
                    )
                )

        for row, summary in (*open_pairs, *closed_pending_standalone):
            ref = (row.source_id, row.uid)
            if ref in confirmed_items_set:
                continue
            pk = row.project_key or ""
            b = _bucket(pk)
            b["last_activity_at"] = (
                max(b["last_activity_at"], summary.changed_at)
                if b["last_activity_at"] is not None
                else summary.changed_at
            )
            pending_offer = pending_offer_by_item.get(ref)
            classified = classify_progress_status(
                is_ask=False,
                ask_shelved=False,
                ask_closed=False,
                pending_offer=pending_offer,
                latest_decided_offer=decided_offer_by_item.get(ref),
                has_open_followup=False,
                item_rows=(row,),
                item_summaries=(summary,),
                current_session_ids=item_cur_sids.get(ref, ()),
                archived_sessions=archived_sessions,
                linked_liveness=linked_liveness,
                child_liveness=child_liveness,
                actionable_prompts=prompts,
                active_marks=marks,
                dependency_open_by_ref=dep_open_titles,
                now=as_of,
                tz_offset_minutes=tz_offset_minutes,
            )
            if classified.status == "done":
                close_ts = float(row.closed_key or row.changed_at)
                if close_ts >= done_48h_cutoff and ref not in decided_offer_by_item:
                    b["counts"]["done_48h"] += 1
            elif classified.status in b["counts"]:
                b["counts"][classified.status] += 1

            if classified.status in {"awaiting_acceptance", "needs_you", "running", "not_moving"}:
                b["has_active_work"] = True
            if classified.status not in {"shelved", "done"}:
                _record_stopped_sessions(
                    item_cur_sids.get(ref, ()),
                    pk=pk,
                    title=summary.title,
                    ask_id=None,
                    source_id=row.source_id,
                    uid=row.uid,
                    ts=summary.changed_at,
                )
            need_actions = _need_actions(classified)
            t_rank = _top_need_rank(classified)
            if t_rank < top_need_rank_by_proj.get(pk, 99):
                top_need_rank_by_proj[pk] = t_rank
                b["top_need"] = {
                    "ask_id": None,
                    "source": row.source_id,
                    "uid": row.uid,
                    "title": summary.title,
                    "status": classified.status,
                    "reason_code": classified.reason_code,
                    "reason": classified.reason_text,
                }
            if need_actions:
                ref_key = f"{row.source_id}/{row.uid}"
                need_rows_entries.append(
                    (
                        (t_rank, -summary.changed_at, ref_key),
                        {
                            "project_key": pk,
                            "kind": "unlinked_item",
                            "ask_id": None,
                            "source": row.source_id,
                            "uid": row.uid,
                            "title": summary.title,
                            "status": classified.status,
                            "reason_code": classified.reason_code,
                            "reason_text": classified.reason_text,
                            "waiting_note": classified.waiting_note,
                            "blocker_title": classified.blocker_title,
                            "current_sessions": list(classified.current_session_ids),
                            "pending_offer": _offer_payload(
                                pending_offer, as_of, tz_offset_minutes
                            )
                            if pending_offer is not None
                            and classified.status == "awaiting_acceptance"
                            else None,
                            "updated_at": utc_text(summary.changed_at),
                            "actions": need_actions,
                        },
                    )
                )

        visible_set = set(visible_ids)
        real_ask_ids = {a.ask_id for a in asks}
        for ref, dec_offer in decided_offer_by_item.items():
            if ref in confirmed_items_set or ref[0] not in visible_set:
                continue
            if project is not None and dec_offer.project_key != project:
                continue
            if dec_offer.ask_id is not None and dec_offer.ask_id in real_ask_ids:
                continue
            dec_ts = _acceptance_in_done_window(
                dec_offer,
                as_of,
                tz_offset_minutes,
                active_day=active_day,
                done_48h_cutoff=done_48h_cutoff,
            )
            if dec_ts is None:
                continue
            dec_row = (
                open_row_by_key.get(ref)
                or closed_linked_rows.get(ref)
                or session.get(SqlTaskBoardItem, (ws, owner, ref[0], ref[1]))
            )
            if dec_row is None or dec_row.gone_at is not None:
                continue
            dec_bucket = _bucket(dec_offer.project_key)
            dec_bucket["counts"]["done_48h"] += 1
            dec_bucket["last_activity_at"] = (
                max(dec_bucket["last_activity_at"], dec_ts)
                if dec_bucket["last_activity_at"] is not None
                else dec_ts
            )

        for pk in closed_recent_proj_ts:
            if project is None or pk == project:
                _bucket(pk)

        recoveries = recovery_rows(recovery_signals, stopped_sessions, project)
        for recovery in recoveries:
            summary = open_sum_by_key.get((recovery["source"], recovery["uid"]))
            if summary is not None:
                recovery["task_key"] = summary.key
                recovery["waiting_note"] = summary.waiting_note
        resolved_names = _resolve_project_names(
            session,
            list(projects.keys() | {row["project_key"] for row in recoveries}),
            project_owner=owner if project_owner is None else project_owner,
            include_unowned_projects=include_unowned_projects,
        )

        eligible_all: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        totals = {
            "shelved": 0,
            "done_48h": 0,
            "awaiting_acceptance": 0,
            "needs_you": 0,
            "running": 0,
            "not_moving": 0,
            "possible_related": 0,
        }
        stopped_rows_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        for entry in recoveries:
            ts = float(entry.pop("_ts"))
            entry["updated_at"] = utc_text(ts)
            stop_rank = 0 if entry["reason_code"] == "session_failed" else 1
            stopped_rows_entries.append(((stop_rank, -ts, str(entry["session_id"])), entry))

        filter_counts = {
            "all": 0,
            "need": len(need_rows_entries),
            "stopped": len(stopped_rows_entries),
            "running": 0,
        }

        for pk, entry in projects.items():
            counts = entry["counts"]
            for k in totals:
                totals[k] += counts.get(k, 0)
            last_ts = float(entry["last_activity_at"] or 0.0)
            is_recent = effective_backfill > 0 and last_ts >= cutoff_recent
            if not (entry["has_active_work"] or counts["possible_related"] > 0 or is_recent):
                continue

            filter_counts["all"] += 1
            if counts["running"] > 0:
                filter_counts["running"] += 1

            if filter_mode == "running" and counts["running"] == 0:
                continue

            need_proj = (counts["awaiting_acceptance"] + counts["needs_you"]) > 0
            rank = (
                0
                if need_proj
                else 1
                if counts["not_moving"] > 0
                else 2
                if counts["running"] > 0
                else 3
            )
            sort_key = (rank, -last_ts, pk)
            eligible_all.append(
                (
                    sort_key,
                    {
                        "project_key": pk,
                        "project_name": resolved_names.get(pk) or pk or "未归类项目",
                        "counts": counts,
                        "headline": entry["organizer_summary"] or _build_overview_headline(counts),
                        "top_need": entry["top_need"],
                        "last_activity_at": utc_text(last_ts) if last_ts > 0 else None,
                        "last_organized_at": utc_text(entry["last_organized_at"])
                        if entry["last_organized_at"] is not None
                        else None,
                        "dirty": entry["dirty"],
                    },
                )
            )

        if filter_mode in {"need", "stopped"}:
            view_kind = "action_rows" if filter_mode == "need" else "recovery_rows"
            target_entries = need_rows_entries if filter_mode == "need" else stopped_rows_entries
            row_page, _row_total, has_more, next_cursor = _paginate_ranked(
                target_entries,
                cursor=cursor,
                param_name="cursor",
                limit=bounded_size,
            )
            if filter_mode == "stopped":
                if next_cursor and after:
                    next_cursor = f"roots:{after}:{next_cursor}"
                elif not next_cursor and next_root:
                    has_more = True
                    next_cursor = f"roots:{next_root}:"
            for row_item in row_page:
                rpk = str(row_item.get("project_key") or "")
                row_item["project_name"] = resolved_names.get(rpk) or rpk or "未归类项目"
            page_items = []
        else:
            view_kind = "projects"
            page_items, _total_matching, has_more, next_cursor = _paginate_ranked(
                eligible_all,
                cursor=cursor,
                param_name="cursor",
                limit=bounded_size,
            )
            row_page = []

        return {
            "as_of": utc_text(as_of),
            "filter": filter_mode,
            "view_kind": view_kind,
            "backfill_days": effective_backfill,
            "filter_counts": filter_counts,
            "stopped_partial": bool(after or next_root),
            "folded_count": len(recovery_signals) - len(recoveries),
            "totals": {
                **totals,
                "active_projects": filter_counts["all"],
                "summary_line": _build_overview_headline(totals),
            },
            "projects": page_items,
            "rows": row_page,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    return store._read("read_overview_progress", _run)


def _offer_payload(
    offer: SqlTaskBoardAcceptanceOffer, now: float, tz_offset_minutes: int = 0
) -> dict[str, Any]:
    eff_state, eff_decided, eff_notice = _effective_offer_state(offer, now, tz_offset_minutes)
    remaining_s = (
        max(0.0, float(offer.expires_at) - now)
        if eff_state == "pending" and offer.expires_at is not None
        else 0.0
    )
    return {
        "source": offer.source_id,
        "offer_id": offer.offer_id,
        "ask_id": offer.ask_id,
        "uid": offer.uid,
        "project_key": offer.project_key,
        "state": eff_state,
        "offered_at": utc_text(offer.offered_at),
        "expires_at": utc_text(offer.expires_at) if offer.expires_at is not None else None,
        "remaining_seconds": remaining_s,
        "decided_at": utc_text(eff_decided) if eff_decided is not None else None,
        "delivery_summary": offer.delivery_summary,
        "delivery_ref": offer.delivery_ref,
        "feedback_text": offer.feedback_text,
        "followup_ask_id": offer.followup_ask_id,
        "undo_until": utc_text(offer.undo_until) if offer.undo_until is not None else None,
        "can_undo": bool(
            offer.state in {"accepted", "rejected"}
            and offer.undo_until is not None
            and now <= offer.undo_until
        ),
        "daily_notice_date": eff_notice,
        "responded_rev": int(offer.responded_rev),
    }


def _describe_history_kind(kind: str, entry: Any) -> str:
    if kind == "closed":
        return "完成归档"
    if kind == "reopened":
        return "重新打开"
    if kind == "created":
        return "创建任务"
    if kind == "commit":
        return "代码提交"
    if kind == "comment":
        return "添加备注"
    if isinstance(entry, Mapping):
        field = entry.get("field")
        if isinstance(field, str) and field:
            return f"更新 {field}"
    return f"记录变更 ({kind})"


def read_project_digest(
    store: TaskBoardStore,
    owner: str,
    *,
    project: str,
    day: str | None = None,
    tz_offset_minutes: int = 0,
    wait_cursor: str | None = None,
    day_cursor: str | None = None,
    open_cursor: str | None = None,
    done_cursor: str | None = None,
    shelved_open: bool = False,
    in_progress_limit: int = 5,
    page_size: int = 14,
    settle_expired: bool = True,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    liveness_store: SessionLivenessStore | None = None,
    online_hosts: Collection[str] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Read keyset-paginated per-project digest and append-only historical day events."""
    as_of = float(now) if now is not None else time.time()
    if settle_expired:
        store.settle_expired_offers(
            owner,
            tz_offset_minutes=tz_offset_minutes,
            now=datetime.fromtimestamp(as_of, tz=UTC),
        )
    norm_project = (project or "")[:72]
    win_start, win_end, window_day = _day_window_bounds(
        as_of,
        day=day,
        tz_offset_minutes=tz_offset_minutes,
    )
    today_local = _local_day_text(as_of, tz_offset_minutes)
    in_prog_cap = max(1, min(50, int(in_progress_limit)))
    cap = max(1, min(50, int(page_size)))
    done_48h_cutoff = as_of - 48.0 * HOUR_SECONDS
    recent_floor = min(win_start, done_48h_cutoff)

    def _run(session: Session) -> dict[str, Any]:
        ws = current_workspace_id()
        visible_sources = _visible_source_rows(session, ws, owner)
        visible_ids = sorted(visible_sources)

        open_rows: list[SqlTaskBoardItem] = []
        recent_closed_rows: list[SqlTaskBoardItem] = []
        if visible_ids:
            open_rows = list(
                session.scalars(
                    select(SqlTaskBoardItem).where(
                        SqlTaskBoardItem.workspace_id == ws,
                        SqlTaskBoardItem.owner_id == owner,
                        SqlTaskBoardItem.project_key == norm_project,
                        SqlTaskBoardItem.closed_key.is_(None),
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                    )
                )
            )
            recent_closed_rows = list(
                session.scalars(
                    select(SqlTaskBoardItem).where(
                        SqlTaskBoardItem.workspace_id == ws,
                        SqlTaskBoardItem.owner_id == owner,
                        SqlTaskBoardItem.project_key == norm_project,
                        SqlTaskBoardItem.closed_key.is_not(None),
                        SqlTaskBoardItem.closed_key >= recent_floor,
                        SqlTaskBoardItem.gone_at.is_(None),
                        SqlTaskBoardItem.source_id.in_(visible_ids),
                    )
                )
            )

        open_pairs = [(row, _summarize_open_row(row)) for row in open_rows]
        open_row_by_key = {(row.source_id, row.uid): row for row, _ in open_pairs}
        open_sum_by_key = {(row.source_id, row.uid): summary for row, summary in open_pairs}
        closed_by_key = {(row.source_id, row.uid): row for row in recent_closed_rows}
        dep_open_titles = {
            (row.source_id, row.uid): summary.title
            for row, summary in open_pairs
            if summary.progress not in _TERMINAL_PROGRESS and row.closed_key is None
        }

        group_names: dict[str, str] = {}
        for row in (*open_rows, *recent_closed_rows):
            if row.group_id and row.group_id not in group_names and isinstance(row.body, Mapping):
                gname = _group_display_name(row.body)
                if gname:
                    group_names[row.group_id] = gname

        all_asks = list(
            session.scalars(
                select(SqlTaskBoardAsk)
                .where(
                    SqlTaskBoardAsk.workspace_id == ws,
                    SqlTaskBoardAsk.owner_id == owner,
                    SqlTaskBoardAsk.project_key == norm_project,
                )
                .order_by(SqlTaskBoardAsk.updated_at.desc(), SqlTaskBoardAsk.ask_id.asc())
            )
        )
        real_asks = [ask for ask in all_asks if not ask.ask_id.startswith("cand_")]
        cand_asks = {ask.ask_id: ask for ask in all_asks if ask.ask_id.startswith("cand_")}
        asks_by_id = {ask.ask_id: ask for ask in real_asks}
        reopened_open_asks = {
            ask.reopened_from_ask_id
            for ask in real_asks
            if ask.reopened_from_ask_id and ask.closed_at is None
        }

        all_links = list(
            session.scalars(
                select(SqlTaskBoardAskLink).where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                )
            )
        )
        links_by_ask: dict[str, list[SqlTaskBoardAskLink]] = {}
        ask_for_confirmed_item: dict[tuple[str, str], str] = {}
        for lnk in all_links:
            links_by_ask.setdefault(lnk.ask_id, []).append(lnk)
            if lnk.link_state == "confirmed":
                ask_for_confirmed_item[(lnk.source_id, lnk.uid)] = lnk.ask_id

        # Query append-only history & attention events inside the day window (T8).
        window_history = list(
            session.scalars(
                select(SqlTaskBoardHistory)
                .where(
                    SqlTaskBoardHistory.workspace_id == ws,
                    SqlTaskBoardHistory.owner_id == owner,
                    SqlTaskBoardHistory.time >= win_start,
                    SqlTaskBoardHistory.time < win_end,
                )
                .order_by(SqlTaskBoardHistory.time.desc(), SqlTaskBoardHistory.entry_id.asc())
            )
        )
        window_att_events = list(
            session.scalars(
                select(SqlTaskBoardAttentionEvent)
                .where(
                    SqlTaskBoardAttentionEvent.workspace_id == ws,
                    SqlTaskBoardAttentionEvent.owner_id == owner,
                    SqlTaskBoardAttentionEvent.time >= win_start,
                    SqlTaskBoardAttentionEvent.time < win_end,
                )
                .order_by(
                    SqlTaskBoardAttentionEvent.time.desc(),
                    SqlTaskBoardAttentionEvent.event_id.asc(),
                )
            )
        )

        # Fetch missing referenced items (closed earlier or in day history/attention events).
        needed_refs: set[tuple[str, str]] = {
            (lnk.source_id, lnk.uid)
            for ask in real_asks
            for lnk in links_by_ask.get(ask.ask_id, [])
            if lnk.link_state == "confirmed"
        }
        for hist in window_history:
            needed_refs.add((hist.source_id, hist.uid))
        att_item_refs: list[tuple[SqlTaskBoardAttentionEvent, tuple[str, str]]] = []
        for ev in window_att_events:
            try:
                parsed = parse_ref(ev.ref)
            except ReportError:
                continue
            if isinstance(parsed, ItemRef):
                ref = (parsed.source_id, parsed.uid)
                needed_refs.add(ref)
                att_item_refs.append((ev, ref))

        extra_items_by_key: dict[tuple[str, str], SqlTaskBoardItem] = {}
        for src_id, uid in needed_refs:
            if (src_id, uid) in open_row_by_key or (src_id, uid) in closed_by_key:
                continue
            found = session.get(SqlTaskBoardItem, (ws, owner, src_id, uid))
            if found is not None and found.gone_at is None:
                extra_items_by_key[(src_id, uid)] = found

        def _get_item(ref: tuple[str, str]) -> SqlTaskBoardItem | None:
            return (
                open_row_by_key.get(ref) or closed_by_key.get(ref) or extra_items_by_key.get(ref)
            )

        offers = list(
            session.scalars(
                select(SqlTaskBoardAcceptanceOffer)
                .where(
                    SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                    SqlTaskBoardAcceptanceOffer.owner_id == owner,
                    SqlTaskBoardAcceptanceOffer.project_key == norm_project,
                )
                .order_by(
                    SqlTaskBoardAcceptanceOffer.offered_at.desc(),
                    SqlTaskBoardAcceptanceOffer.offer_id.asc(),
                )
            )
        )
        pending_offer_by_ask: dict[str, SqlTaskBoardAcceptanceOffer] = {}
        decided_offer_by_ask: dict[str, SqlTaskBoardAcceptanceOffer] = {}
        pending_offer_by_item: dict[tuple[str, str], SqlTaskBoardAcceptanceOffer] = {}
        decided_offer_by_item: dict[tuple[str, str], SqlTaskBoardAcceptanceOffer] = {}
        offers_by_ask: dict[str, list[SqlTaskBoardAcceptanceOffer]] = {}
        recent_undoable: list[dict[str, Any]] = []

        for offer in offers:
            if offer.ask_id:
                offers_by_ask.setdefault(offer.ask_id, []).append(offer)
            serialized = _offer_payload(offer, as_of, tz_offset_minutes)
            if serialized["state"] == "pending":
                if offer.ask_id and offer.ask_id not in pending_offer_by_ask:
                    pending_offer_by_ask[offer.ask_id] = offer
                if offer.uid and (offer.source_id, offer.uid) not in pending_offer_by_item:
                    pending_offer_by_item[(offer.source_id, offer.uid)] = offer
            elif serialized["state"] in {"accepted", "auto_accepted"}:
                if offer.ask_id and offer.ask_id not in decided_offer_by_ask:
                    decided_offer_by_ask[offer.ask_id] = offer
                if offer.uid and (offer.source_id, offer.uid) not in decided_offer_by_item:
                    decided_offer_by_item[(offer.source_id, offer.uid)] = offer
            if serialized["can_undo"]:
                recent_undoable.append(serialized)

        closed_pending_standalone = _collect_closed_pending_standalone(
            session,
            ws,
            owner,
            pending_offer_by_item,
            visible_ids=visible_ids,
            open_row_by_key=open_row_by_key,
            confirmed_items=ask_for_confirmed_item,
            active_ask_ids={a.ask_id for a in real_asks},
            known_items={**closed_by_key, **extra_items_by_key},
        )
        for pending_row, _pending_sum in closed_pending_standalone:
            extra_items_by_key.setdefault((pending_row.source_id, pending_row.uid), pending_row)

        item_cur_sids, linked_liveness, child_liveness, prompts, archived_sessions = (
            _batch_session_signals(
                store, session, owner, liveness_store, online_hosts, open_pairs, as_of
            )
        )
        marks = active_board_marks(
            session,
            lambda model, own: (model.workspace_id == ws, model.owner_id == own),
            owner,
        )

        counts = {
            "shelved": 0,
            "done_48h": 0,
            "awaiting_acceptance": 0,
            "needs_you": 0,
            "running": 0,
            "not_moving": 0,
            "possible_related": 0,
        }

        waiting_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        in_progress_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        done_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        shelved_raw: list[tuple[float, str, str | None, str | None, str, str | None, bool]] = []
        ask_cards_by_id: dict[str, dict[str, Any]] = {}

        in_progress_rank = {
            "awaiting_acceptance": 0,
            "needs_you": 1,
            "running": 2,
            "not_moving": 3,
        }

        for ask in real_asks:
            ask_links = links_by_ask.get(ask.ask_id, [])
            confirmed_refs = [
                (lnk.source_id, lnk.uid) for lnk in ask_links if lnk.link_state == "confirmed"
            ]
            ask_rows: list[SqlTaskBoardItem] = []
            ask_sums: list[_OpenItemSummary] = []
            ask_cur_sids: list[str] = []
            seen_sids: set[str] = set()
            step_inputs: list[tuple[bool, Mapping[str, Any] | None, _OpenItemSummary | None]] = []
            linked_item_payloads: list[dict[str, Any]] = []
            max_change = float(ask.updated_at)

            for ref in confirmed_refs:
                row = _get_item(ref)
                if row is None:
                    continue
                summary = open_sum_by_key.get(ref) or _summarize_open_row(row)
                is_closed = row.closed_key is not None or row.progress in _TERMINAL_PROGRESS
                ask_rows.append(row)
                ask_sums.append(summary)
                step_inputs.append((is_closed, row.body, None if is_closed else summary))
                max_change = max(max_change, float(row.closed_key or row.changed_at))
                if not is_closed:
                    for sid in item_cur_sids.get(ref, ()):
                        if sid not in seen_sids:
                            seen_sids.add(sid)
                            ask_cur_sids.append(sid)
                body = row.body if isinstance(row.body, Mapping) else {}
                linked_item_payloads.append(
                    {
                        "source": row.source_id,
                        "uid": row.uid,
                        "key": row.key_text,
                        "title": str(body.get("title") or row.uid),
                        "progress": row.progress,
                        "closed": is_closed,
                    }
                )

            classified = classify_progress_status(
                is_ask=True,
                ask_shelved=ask.shelved_at is not None,
                ask_closed=ask.closed_at is not None,
                pending_offer=pending_offer_by_ask.get(ask.ask_id),
                latest_decided_offer=decided_offer_by_ask.get(ask.ask_id),
                has_open_followup=ask.ask_id in reopened_open_asks,
                item_rows=ask_rows,
                item_summaries=ask_sums,
                current_session_ids=ask_cur_sids,
                archived_sessions=archived_sessions,
                linked_liveness=linked_liveness,
                child_liveness=child_liveness,
                actionable_prompts=prompts,
                active_marks=marks,
                dependency_open_by_ref=dep_open_titles,
                now=as_of,
                tz_offset_minutes=tz_offset_minutes,
            )
            step_done, step_total, step_label = _summarize_step_progress(step_inputs)
            pending_offer = pending_offer_by_ask.get(ask.ask_id)
            decided_offer = decided_offer_by_ask.get(ask.ask_id)

            card = {
                "kind": "ask",
                "ask_id": ask.ask_id,
                "title": ask.title,
                "quote": ask.quote,
                "origin_url": ask.origin_url,
                "origin_session_id": ask.origin_session_id,
                "reopened_from_ask_id": ask.reopened_from_ask_id,
                "summary_text": ask.summary_text,
                "status": classified.status,
                "outcome_code": classified.outcome_code,
                "reason_code": classified.reason_code,
                "reason_text": classified.reason_text,
                "waiting_note": classified.waiting_note,
                "blocker_title": classified.blocker_title,
                "step": {"completed": step_done, "total": step_total, "label": step_label},
                "items": linked_item_payloads,
                "current_sessions": list(classified.current_session_ids),
                "pending_offer": _offer_payload(pending_offer, as_of, tz_offset_minutes)
                if pending_offer is not None
                and _effective_offer_state(pending_offer, as_of, tz_offset_minutes)[0] == "pending"
                else None,
                "updated_at": utc_text(max_change),
            }
            ask_cards_by_id[ask.ask_id] = card

            if classified.status in counts:
                counts[classified.status] += 1
            if classified.status in {"awaiting_acceptance", "needs_you"}:
                wait_rank = 0 if classified.status == "awaiting_acceptance" else 1
                waiting_entries.append(((wait_rank, -max_change, ask.ask_id), card))
            if classified.status in in_progress_rank:
                in_progress_entries.append(
                    ((in_progress_rank[classified.status], -max_change, ask.ask_id), card)
                )
            elif classified.status == "shelved":
                sh_ts = float(
                    ask.shelved_at
                    if ask.shelved_at is not None
                    else min(
                        (_extract_item_shelved_at(r) or max_change for r in ask_rows),
                        default=max_change,
                    )
                )
                ser_id = ask_rows[0].group_id if ask_rows and ask_rows[0].group_id else None
                ser_name = group_names.get(ser_id or "") if ser_id else None
                shelved_raw.append(
                    (
                        sh_ts,
                        ask.title,
                        ser_id,
                        ser_name,
                        ask.ask_id,
                        ask.origin_url,
                        ask.shelved_at is not None,
                    )
                )
            elif classified.status == "done":
                done_ts: float | None = None
                if decided_offer is not None and classified.outcome_code in {
                    "accepted",
                    "auto_accepted",
                }:
                    done_ts = _acceptance_in_done_window(
                        decided_offer,
                        as_of,
                        tz_offset_minutes,
                        active_day=today_local,
                        done_48h_cutoff=done_48h_cutoff,
                    )
                else:
                    cand_ts = float(ask.closed_at or ask.updated_at)
                    if cand_ts >= done_48h_cutoff:
                        done_ts = cand_ts
                if done_ts is not None:
                    counts["done_48h"] += 1
                    done_entries.append(
                        (
                            (0, -done_ts, ask.ask_id),
                            {
                                "ask_id": ask.ask_id,
                                "title": ask.title,
                                "summary_text": ask.summary_text,
                                "status": "done",
                                "outcome_code": classified.outcome_code,
                                "reason_text": classified.reason_text,
                                "closed_at": utc_text(done_ts),
                                "origin_url": ask.origin_url,
                            },
                        )
                    )

        # Standalone ungrouped items
        for row, summary in (*open_pairs, *closed_pending_standalone):
            ref = (row.source_id, row.uid)
            if ref in ask_for_confirmed_item:
                continue
            ref_key = f"{row.source_id}/{row.uid}"
            pending_offer = pending_offer_by_item.get(ref)
            decided_offer = decided_offer_by_item.get(ref)
            classified = classify_progress_status(
                is_ask=False,
                ask_shelved=False,
                ask_closed=False,
                pending_offer=pending_offer,
                latest_decided_offer=decided_offer,
                has_open_followup=False,
                item_rows=(row,),
                item_summaries=(summary,),
                current_session_ids=item_cur_sids.get(ref, ()),
                archived_sessions=archived_sessions,
                linked_liveness=linked_liveness,
                child_liveness=child_liveness,
                actionable_prompts=prompts,
                active_marks=marks,
                dependency_open_by_ref=dep_open_titles,
                now=as_of,
                tz_offset_minutes=tz_offset_minutes,
            )
            step = _extract_plan_step(row.body if isinstance(row.body, Mapping) else None) or (
                (1, 1, "已完成 1/1 步") if classified.status == "done" else (0, 1, "未归入需求")
            )
            card = {
                "kind": "unlinked_item",
                "ask_id": None,
                "source": row.source_id,
                "uid": row.uid,
                "key": row.key_text,
                "title": summary.title,
                "quote": None,
                "origin_url": None,
                "summary_text": None,
                "status": classified.status,
                "outcome_code": classified.outcome_code,
                "reason_code": classified.reason_code,
                "reason_text": classified.reason_text,
                "waiting_note": classified.waiting_note,
                "blocker_title": classified.blocker_title,
                "step": {"completed": step[0], "total": step[1], "label": step[2]},
                "items": [
                    {
                        "source": row.source_id,
                        "uid": row.uid,
                        "key": row.key_text,
                        "title": summary.title,
                        "progress": row.progress,
                        "closed": classified.status == "done",
                    }
                ],
                "current_sessions": list(classified.current_session_ids),
                "pending_offer": _offer_payload(pending_offer, as_of, tz_offset_minutes)
                if pending_offer is not None
                and _effective_offer_state(pending_offer, as_of, tz_offset_minutes)[0] == "pending"
                else None,
                "updated_at": utc_text(summary.changed_at),
            }
            if classified.status in counts:
                counts[classified.status] += 1
            if classified.status in {"awaiting_acceptance", "needs_you"}:
                wait_rank = 0 if classified.status == "awaiting_acceptance" else 1
                waiting_entries.append(((wait_rank, -summary.changed_at, ref_key), card))
            if classified.status in in_progress_rank:
                in_progress_entries.append(
                    ((in_progress_rank[classified.status], -summary.changed_at, ref_key), card)
                )
            elif classified.status == "shelved":
                sh_ts = _extract_item_shelved_at(row) or summary.changed_at
                marked_shelved = _active_board_mark(row, summary, marks) == "shelved"
                can_restore = (row.source_id == NATIVE_SOURCE) or (
                    marked_shelved and not summary.shelved
                )
                shelved_raw.append(
                    (
                        sh_ts,
                        summary.title,
                        row.group_id or None,
                        group_names.get(row.group_id) if row.group_id else None,
                        ref_key,
                        None,
                        can_restore,
                    )
                )
            elif classified.status == "done" and ref not in decided_offer_by_item:
                c_ts = float(row.closed_key or summary.changed_at)
                if c_ts >= done_48h_cutoff:
                    counts["done_48h"] += 1
                    done_entries.append(
                        (
                            (0, -c_ts, ref_key),
                            {
                                "ask_id": None,
                                "source": row.source_id,
                                "uid": row.uid,
                                "title": summary.title,
                                "summary_text": None,
                                "status": "done",
                                "outcome_code": classified.outcome_code,
                                "reason_text": classified.reason_text,
                                "closed_at": utc_text(c_ts),
                                "origin_url": None,
                            },
                        )
                    )

        visible_set = set(visible_ids)
        real_ask_ids = {a.ask_id for a in real_asks}
        for ref, dec_offer in decided_offer_by_item.items():
            if ref in ask_for_confirmed_item or ref[0] not in visible_set:
                continue
            if dec_offer.ask_id is not None and dec_offer.ask_id in real_ask_ids:
                continue
            dec_ts = _acceptance_in_done_window(
                dec_offer,
                as_of,
                tz_offset_minutes,
                active_day=today_local,
                done_48h_cutoff=done_48h_cutoff,
            )
            if dec_ts is None:
                continue
            row = _get_item(ref) or session.get(SqlTaskBoardItem, (ws, owner, ref[0], ref[1]))
            if row is None or row.gone_at is not None:
                continue
            body = row.body if isinstance(row.body, Mapping) else {}
            title = str(body.get("title") or row.uid)
            eff_s, _, _ = _effective_offer_state(dec_offer, as_of, tz_offset_minutes)
            outcome_dec: OutcomeCode = "accepted" if eff_s == "accepted" else "auto_accepted"
            label_dec = "你已验收通过" if outcome_dec == "accepted" else "满 3 天未提异议自动验收"
            counts["done_48h"] += 1
            done_entries.append(
                (
                    (0, -dec_ts, f"{row.source_id}/{row.uid}"),
                    {
                        "ask_id": None,
                        "source": row.source_id,
                        "uid": row.uid,
                        "title": title,
                        "summary_text": None,
                        "status": "done",
                        "outcome_code": outcome_dec,
                        "reason_text": label_dec,
                        "closed_at": utc_text(dec_ts),
                        "origin_url": None,
                    },
                )
            )

        for row in recent_closed_rows:
            ref = (row.source_id, row.uid)
            if (
                ref in ask_for_confirmed_item
                or ref in open_row_by_key
                or ref in pending_offer_by_item
                or ref in decided_offer_by_item
            ):
                continue
            ref_key = f"{row.source_id}/{row.uid}"
            c_ts = float(row.closed_key or row.changed_at)
            body = row.body if isinstance(row.body, Mapping) else {}
            title = str(body.get("title") or row.uid)
            if c_ts >= done_48h_cutoff:
                counts["done_48h"] += 1
                outcome: OutcomeCode = (
                    "failed"
                    if row.progress == "failed"
                    else "cancelled"
                    if row.progress == "cancelled"
                    else "completed"
                )
                done_entries.append(
                    (
                        (0, -c_ts, ref_key),
                        {
                            "ask_id": None,
                            "source": row.source_id,
                            "uid": row.uid,
                            "title": title,
                            "summary_text": None,
                            "status": "done",
                            "outcome_code": outcome,
                            "reason_text": "已结束" if outcome != "completed" else "已完成",
                            "closed_at": utc_text(c_ts),
                            "origin_url": None,
                        },
                    )
                )

        # Build durable daily journal groups from append-only events inside [win_start, win_end).
        day_groups_map: dict[str, dict[str, Any]] = {}

        def _ensure_day_group(
            key: str, *, ask_id: str | None, item_ref: tuple[str, str] | None, ts: float
        ) -> dict[str, Any]:
            group = day_groups_map.get(key)
            if group is not None:
                group["_sort_ts"] = max(group["_sort_ts"], ts)
                return group
            base: dict[str, Any]
            if ask_id is not None and ask_id in ask_cards_by_id:
                base = dict(ask_cards_by_id[ask_id])
            elif ask_id is not None and ask_id in asks_by_id:
                ask_obj = asks_by_id[ask_id]
                base = {
                    "kind": "ask",
                    "ask_id": ask_obj.ask_id,
                    "title": ask_obj.title,
                    "quote": ask_obj.quote,
                    "origin_url": ask_obj.origin_url,
                    "summary_text": ask_obj.summary_text,
                    "status": "done" if ask_obj.closed_at is not None else "not_moving",
                    "outcome_code": "closed_mark" if ask_obj.closed_at is not None else None,
                    "reason_code": None,
                    "reason_text": "已完成" if ask_obj.closed_at is not None else "记录",
                }
            elif item_ref is not None:
                item_obj = _get_item(item_ref)
                b = (
                    item_obj.body
                    if item_obj is not None and isinstance(item_obj.body, Mapping)
                    else {}
                )
                base = {
                    "kind": "unlinked_item",
                    "ask_id": None,
                    "source": item_ref[0],
                    "uid": item_ref[1],
                    "title": str(b.get("title") or item_ref[1]),
                    "status": "done"
                    if (item_obj and item_obj.closed_key is not None)
                    else "not_moving",
                    "outcome_code": None,
                    "reason_code": None,
                    "reason_text": "当天记录",
                }
            else:
                base = {"kind": "ask", "ask_id": ask_id, "title": ask_id or ""}
            base["events"] = []
            base["landed_notice"] = False
            base["_sort_ts"] = ts
            day_groups_map[key] = base
            return base

        for ask in real_asks:
            if win_start <= float(ask.created_at) < win_end:
                g = _ensure_day_group(
                    f"ask:{ask.ask_id}", ask_id=ask.ask_id, item_ref=None, ts=float(ask.created_at)
                )
                g["events"].append(
                    {"time": utc_text(ask.created_at), "kind": "ask_created", "label": "提出需求"}
                )

        for hist in window_history:
            ref = (hist.source_id, hist.uid)
            item_obj = _get_item(ref)
            if (
                item_obj is None
                or item_obj.project_key != norm_project
                or item_obj.source_id not in visible_ids
            ):
                continue
            ask_id = ask_for_confirmed_item.get(ref)
            group_key = f"ask:{ask_id}" if ask_id else f"item:{ref[0]}/{ref[1]}"
            g = _ensure_day_group(group_key, ask_id=ask_id, item_ref=ref, ts=float(hist.time))
            g["events"].append(
                {
                    "time": utc_text(hist.time),
                    "kind": hist.kind,
                    "label": _describe_history_kind(hist.kind, hist.entry),
                    "source": ref[0],
                    "uid": ref[1],
                }
            )

        for ev, ref in att_item_refs:
            item_obj = _get_item(ref)
            if (
                item_obj is None
                or item_obj.project_key != norm_project
                or item_obj.source_id not in visible_ids
            ):
                continue
            ask_id = ask_for_confirmed_item.get(ref)
            group_key = f"ask:{ask_id}" if ask_id else f"item:{ref[0]}/{ref[1]}"
            g = _ensure_day_group(group_key, ask_id=ask_id, item_ref=ref, ts=float(ev.time))
            g["events"].append(
                {"time": utc_text(ev.time), "kind": f"attention:{ev.kind}", "label": ev.kind}
            )

        landed_once_keys: set[str] = set()
        for offer in offers:
            eff_state, eff_decided, eff_notice = _effective_offer_state(
                offer, as_of, tz_offset_minutes
            )
            group_key = (
                f"ask:{offer.ask_id}"
                if offer.ask_id
                else f"item:{offer.source_id}/{offer.uid or offer.offer_id}"
            )
            ref = (offer.source_id, offer.uid) if offer.uid else None
            if win_start <= float(offer.offered_at) < win_end:
                g = _ensure_day_group(
                    group_key, ask_id=offer.ask_id, item_ref=ref, ts=float(offer.offered_at)
                )
                g["events"].append(
                    {
                        "time": utc_text(offer.offered_at),
                        "kind": "offer_created",
                        "label": offer.delivery_summary or "提交待验收成果",
                    }
                )
            if (
                eff_state in {"accepted", "auto_accepted"}
                and eff_notice == window_day
                and group_key not in landed_once_keys
            ):
                landed_once_keys.add(group_key)
                notice_ts = float(eff_decided or offer.offered_at)
                g = _ensure_day_group(group_key, ask_id=offer.ask_id, item_ref=ref, ts=notice_ts)
                g["landed_notice"] = True
                g["landed_offer_id"] = offer.offer_id
                g["events"].append(
                    {
                        "time": utc_text(notice_ts),
                        "kind": f"offer_{eff_state}",
                        "label": "你已验收通过"
                        if eff_state == "accepted"
                        else "满 3 天自动验收通过",
                    }
                )

        day_entries: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
        for gk, g in day_groups_map.items():
            sort_ts = float(g.pop("_sort_ts", 0.0))
            g["event_at"] = utc_text(sort_ts)
            day_entries.append(((0 if g["landed_notice"] else 1, -sort_ts, gk), g))

        waiting_page, waiting_total, waiting_has_more, waiting_next = _paginate_ranked(
            waiting_entries, cursor=wait_cursor, param_name="wait_cursor", limit=cap
        )
        day_page, day_total, day_has_more, day_next = _paginate_ranked(
            day_entries, cursor=day_cursor, param_name="day_cursor", limit=cap
        )
        open_limit = cap if open_cursor is not None else in_prog_cap
        in_progress_page, in_progress_total, open_has_more, open_next = _paginate_ranked(
            in_progress_entries, cursor=open_cursor, param_name="open_cursor", limit=open_limit
        )
        done_page, done_total, done_has_more, done_next = _paginate_ranked(
            done_entries, cursor=done_cursor, param_name="done_cursor", limit=cap
        )

        # Possible related ("link_state == suggested" on cand_* clusters or real Asks)
        possible_related: list[dict[str, Any]] = []
        for cand_id, cand in cand_asks.items():
            cand_links = [
                lnk for lnk in links_by_ask.get(cand_id, []) if lnk.link_state == "suggested"
            ]
            if len(cand_links) < 2:
                continue
            items_detail = []
            for lnk in cand_links:
                ref = (lnk.source_id, lnk.uid)
                item_obj = _get_item(ref)
                b = (
                    item_obj.body
                    if item_obj is not None and isinstance(item_obj.body, Mapping)
                    else {}
                )
                items_detail.append(
                    {
                        "source": lnk.source_id,
                        "uid": lnk.uid,
                        "title": str(b.get("title") or lnk.uid),
                        "confidence": lnk.confidence,
                        "reason": lnk.reason,
                    }
                )
            possible_related.append(
                {
                    "kind": "suggested_group",
                    "candidate_ask_id": cand_id,
                    "suggested_title": cand.title,
                    "reason": cand.summary_text,
                    "items": items_detail,
                }
            )
            counts["possible_related"] += 1

        for ask in real_asks:
            sug_links = [
                lnk for lnk in links_by_ask.get(ask.ask_id, []) if lnk.link_state == "suggested"
            ]
            if not sug_links:
                continue
            items_detail = []
            for lnk in sug_links:
                ref = (lnk.source_id, lnk.uid)
                item_obj = _get_item(ref)
                b = (
                    item_obj.body
                    if item_obj is not None and isinstance(item_obj.body, Mapping)
                    else {}
                )
                items_detail.append(
                    {
                        "source": lnk.source_id,
                        "uid": lnk.uid,
                        "title": str(b.get("title") or lnk.uid),
                        "confidence": lnk.confidence,
                        "reason": lnk.reason,
                    }
                )
            possible_related.append(
                {
                    "kind": "suggested_links",
                    "ask_id": ask.ask_id,
                    "ask_title": ask.title,
                    "items": items_detail,
                }
            )
            counts["possible_related"] += len(items_detail)

        # Tiered shelved breakdown using _WEEK_SECONDS / _MONTH_SECONDS
        tier_7d: list[dict[str, Any]] = []
        tier_30d_meta: dict[str, tuple[str | None, str]] = {}
        tier_30d_counts: dict[str, int] = {}
        tier_30d_latest: dict[str, float] = {}
        tier_30d_titles: dict[str, list[str]] = {}
        older_30d_items: list[dict[str, Any]] = []
        older_30d_count = 0
        for sh_ts, sh_title, ser_id, ser_name, ref_id, origin_url, can_restore in shelved_raw:
            age_seconds = max(0.0, as_of - sh_ts)
            age_days = round(age_seconds / DAY_SECONDS, 1)
            if age_seconds <= _WEEK_SECONDS:
                tier_7d.append(
                    {
                        "ref_id": ref_id,
                        "title": sh_title,
                        "shelved_at": utc_text(sh_ts),
                        "age_days": age_days,
                        "series_name": ser_name or ser_id,
                        "origin_url": origin_url,
                        "can_restore": can_restore,
                        "_sort_ts": sh_ts,
                    }
                )
            elif age_seconds <= _MONTH_SECONDS:
                key = ser_id or ""
                if key not in tier_30d_meta:
                    tier_30d_meta[key] = (ser_id or None, ser_name or ser_id or "未分系列")
                    tier_30d_counts[key] = 0
                    tier_30d_latest[key] = sh_ts
                    tier_30d_titles[key] = []
                tier_30d_counts[key] += 1
                tier_30d_latest[key] = max(tier_30d_latest[key], sh_ts)
                if len(tier_30d_titles[key]) < 3:
                    tier_30d_titles[key].append(sh_title)
            else:
                older_30d_count += 1
                if shelved_open and len(older_30d_items) < cap:
                    older_30d_items.append(
                        {
                            "ref_id": ref_id,
                            "title": sh_title,
                            "shelved_at": utc_text(sh_ts),
                            "age_days": age_days,
                        }
                    )

        tier_7d.sort(key=lambda r: -float(r["_sort_ts"]))
        for entry in tier_7d:
            entry.pop("_sort_ts", None)
        tier_30d = sorted(
            [
                {
                    "series_id": tier_30d_meta[k][0],
                    "series_name": tier_30d_meta[k][1],
                    "count": tier_30d_counts[k],
                    "latest_shelved_at": utc_text(tier_30d_latest[k]),
                    "sample_titles": tier_30d_titles[k],
                }
                for k in tier_30d_meta
            ],
            key=lambda b: -int(b["count"]),
        )

        queue_row = session.get(SqlTaskBoardOrganizerQueue, (ws, owner, norm_project))
        resolved_names = _resolve_project_names(
            session,
            [norm_project],
            project_owner=owner if project_owner is None else project_owner,
            include_unowned_projects=include_unowned_projects,
        )
        day_dt = datetime.strptime(window_day, "%Y-%m-%d").replace(tzinfo=UTC)

        return {
            "as_of": utc_text(as_of),
            "project_key": norm_project,
            "project_name": resolved_names.get(norm_project) or norm_project or "未归类项目",
            "top_line": {
                "counts": counts,
                "summary_line": _build_overview_headline(counts),
                "organizer_summary": queue_row.last_summary if queue_row is not None else None,
                "organizer_last_run_at": utc_text(queue_row.last_run_at)
                if queue_row is not None and queue_row.last_run_at is not None
                else None,
                "organizer_dirty": bool(
                    queue_row is not None
                    and (
                        queue_row.dirty_rev > queue_row.processed_rev
                        or queue_row.remaining_backlog > 0
                    )
                ),
            },
            "waiting_you": {
                "items": waiting_page,
                "total": waiting_total,
                "has_more": waiting_has_more,
                "next_cursor": waiting_next,
            },
            "recent_undoable_decisions": recent_undoable,
            "recent_24h": {
                "window": {
                    "day": window_day,
                    "tz_offset_minutes": tz_offset_minutes,
                    "start_at": utc_text(win_start),
                    "end_at": utc_text(win_end),
                    "prev_day": (day_dt - timedelta(days=1)).date().isoformat(),
                    "next_day": (day_dt + timedelta(days=1)).date().isoformat()
                    if window_day < today_local
                    else None,
                    "has_older": True,
                },
                "groups": day_page,
                "total": day_total,
                "has_more": day_has_more,
                "next_cursor": day_next,
            },
            "in_progress": {
                "items": in_progress_page,
                "total": in_progress_total,
                "remaining_count": max(0, in_progress_total - len(in_progress_page)),
                "has_more": open_has_more,
                "next_cursor": open_next,
            },
            "recent_done_48h": {
                "items": done_page,
                "total": done_total,
                "has_more": done_has_more,
                "next_cursor": done_next,
            },
            "shelved": {
                "total": len(shelved_raw),
                "shelved_open": shelved_open,
                "within_7d": tier_7d[:cap],
                "days_7_to_30_by_series": tier_30d[:cap],
                "older_than_30d_count": older_30d_count,
                **({"older_than_30d_items": older_30d_items} if shelved_open else {}),
            },
            "possible_related": {
                "items": possible_related[:cap],
                "total": len(possible_related),
            },
        }

    return store._read("read_project_digest", _run)
