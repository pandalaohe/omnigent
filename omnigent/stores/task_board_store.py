"""Task body replacement and independent history append in one owner-scoped transaction."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, TypeVar

from sqlalchemy import (
    Numeric,
    and_,
    case,
    cast,
    delete,
    distinct,
    func,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.selectable import Join

from omnigent.db.db_models import (
    SqlProject,
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardAttention,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardCloseHour,
    SqlTaskBoardHistory,
    SqlTaskBoardItem,
    SqlTaskBoardItemWorkLabel,
    SqlTaskBoardOrganizerQueue,
    SqlTaskBoardProjectCount,
    SqlTaskBoardScopeCount,
    SqlTaskBoardSessionTask,
    SqlTaskBoardSource,
    SqlTaskBoardWorkLabel,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.task_board.files import (
    remove_source_files,
    sync_item_files,
    sync_source_files,
)
from omnigent.server.task_board.follows import reconcile_follows_after_write
from omnigent.server.task_board.models import (
    MAX_WORKED_BY_SPANS,
    NATIVE_SOURCE,
    OPEN_PROGRESS,
    WORKED_BY_DIGEST_KEY,
    Report,
    ReportError,
    TaskBoardLimits,
    WriteOutcome,
    compact_worked_by,
    extract_worked_by_sessions,
    normalize_task_body,
    normalize_worked_by_session,
    planned_timestamp,
    reject_reserved_source,
    task_progress,
    task_search_text,
    task_work_labels,
    utc_sort_key,
    utc_text,
    utc_timestamp,
    validate_display_width,
    validate_native_task,
)
from omnigent.server.task_board.references import ItemRef, SessionRef, parse_ref
from omnigent.stores.task_board_digest_ops import (
    LinkAction,
    bind_confirmed_link_in_tx,
    bump_item_asks_in_tx,
    bump_items_asks_in_tx,
    claim_organizer_lease_in_tx,
    cleanup_deleted_source_digest_in_tx,
    commit_organizer_result_in_tx,
    compute_item_digest_sha,
    confirm_ask_group_in_tx,
    create_acceptance_offer_in_tx,
    create_ask_in_tx,
    disable_organizer_queue_in_tx,
    get_ask_in_tx,
    mark_project_dirty_in_tx,
    native_close_offer_id,
    now_ts,
    read_organizer_inputs_in_tx,
    release_organizer_lease_in_tx,
    reopen_ask_in_tx,
    resolve_session_active_ask_in_tx,
    respond_acceptance_offer_in_tx,
    serialize_offer,
    settle_expired_offers_in_tx,
    shelve_ask_in_tx,
    sync_item_ask_and_offer_from_body_in_tx,
    sync_organizer_schedule_in_tx,
    undo_acceptance_offer_in_tx,
    update_ask_link_in_tx,
    withdraw_for_gone_items_in_tx,
)
from omnigent.stores.task_board_snapshots import (
    apply_snapshot,
    digest,
    guard_sources,
    is_counter_visible,
    is_shadow,
    source_pin,
)
from omnigent.util.uuid import InvalidUuidError, parse_uuid, uuid_to_bytes

_T = TypeVar("_T")


@dataclass(frozen=True)
class ItemQuery:
    source: str | None = None
    group: str | None = None
    project: str | None = None
    order: Literal["default", "closed", "scope"] = "default"
    state: str = "all"
    closed_after: str | None = None
    closed_before: str | None = None
    planned_before: str | None = None
    include_gone: bool = False
    include_history: bool = False
    changed_after: str | None = None
    read_at: float | None = None
    cursor: str | None = None
    limit: int = 1000
    snapshot: str | None = None
    source_generation: str | None = None


@dataclass(frozen=True)
class HistoryQuery:
    source: str | None = None
    after: str | None = None
    before: str | None = None
    cursor: str | None = None
    limit: int = 500
    snapshot: str | None = None
    source_generation: str | None = None
    uid: str | None = None
    changed_after: str | None = None


@dataclass(frozen=True)
class SessionTaskQuery:
    session: str
    include_gone: bool = False
    cursor: str | None = None
    limit: int = 20


SEARCH_STATES = ("closed", "done", "cancelled", "open")
SEARCH_SORTS = ("relevance", "end", "key", "project")
_SEARCH_DEFAULT_DIRECTION = {"relevance": "asc", "end": "desc", "key": "asc", "project": "desc"}
SEARCH_TEXT_LIMIT = 200


class _SqliteCrossJoin(Join):
    """Force SQLite to keep the left table outer while compiling to a plain JOIN elsewhere."""

    inherit_cache = True


@compiles(_SqliteCrossJoin, "sqlite")
def _compile_sqlite_cross_join(element: _SqliteCrossJoin, compiler: Any, **kw: Any) -> str:
    from_kw = {**kw, "asfrom": True}
    on_kw = {k: v for k, v in kw.items() if k != "asfrom"}
    return (
        compiler.process(element.left, **from_kw)
        + " CROSS JOIN "
        + compiler.process(element.right, **from_kw)
        + " ON "
        + compiler.process(element.onclause, **on_kw)
    )


@dataclass(frozen=True)
class SearchQuery:
    """History query; a text term needs at least one other filter to bound the read."""

    text: str | None = None
    project: str | None = None
    series: str | None = None
    state: str = "closed"
    after: str | None = None
    before: str | None = None
    host: str | None = None
    agent: str | None = None
    sort: str | None = None
    direction: str | None = None
    cursor: str | None = None
    limit: int = 20


def _read_cursor(
    owner: str, kind: str, query: Any, *, position_length: int | None = None
) -> tuple[str, dict[str, Any]]:
    filters = {
        key: value
        for key, value in asdict(query).items()
        if key not in {"cursor", "limit", "read_at"}
    }
    fingerprint = hashlib.sha256(
        json.dumps([current_workspace_id(), owner, kind, filters], sort_keys=True).encode()
    ).hexdigest()
    if not query.cursor:
        return fingerprint, {}
    if len(query.cursor) > 4096:
        raise ReportError("too_long", "cursor", "Cursor exceeds the length limit")
    try:
        cursor = json.loads(base64.b64decode(query.cursor, altchars=b"-_", validate=True))
        if not isinstance(cursor, dict) or cursor["query"] != fingerprint:
            raise ValueError
        position = cursor["position"]
        expected = (
            position_length
            if position_length is not None
            else 2
            if kind == "scope"
            else 3
            if kind in {"changes", "closed", "session_tasks"}
            else 4
        )
        if (
            not isinstance(position, list)
            or len(position) != expected
            or not all(isinstance(v, str) for v in position)
        ):
            raise ValueError
        if kind in {"items", "changes", "closed", "scope"}:
            utc_timestamp(cursor["through"])
        if kind in {"history", "changes"}:
            utc_timestamp(position[0] + "Z")
        if kind in {"closed", "session_tasks"}:
            parsed_num = float(position[0])
            if not math.isfinite(parsed_num):
                raise ValueError
        return fingerprint, cursor
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, RecursionError):
        raise ReportError("bad_value", "cursor", "Invalid cursor for this query") from None


def _next_cursor(fingerprint: str, position: tuple[str, ...], **metadata: Any) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(
            {"query": fingerprint, "position": position, **metadata},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).decode("ascii")


def _keyset(keys: Any, values: Any, *, descending: bool = False) -> Any:
    return or_(
        *(
            and_(
                *(keys[j] == values[j] for j in range(i)),
                keys[i] < values[i] if descending else keys[i] > values[i],
            )
            for i in range(len(keys))
        )
    )


def _relation_ref(key: str) -> ItemRef | SessionRef | None:
    try:
        ref = parse_ref(key)
    except ReportError:
        return None
    return ref if isinstance(ref, (ItemRef, SessionRef)) else None


def _work_span_end(start: str, archived_at: float) -> str:
    return max(start, utc_text(archived_at), key=utc_sort_key)


_SERIES_SLUG_RE = re.compile(r"[^a-z0-9]+")


_QUOTA_EXCEEDED = object()


def _series_slug(name: str) -> str:
    return _SERIES_SLUG_RE.sub("-", name.casefold()).strip("-")[:48]


def _default_series_id(name: str) -> str:
    slug = _series_slug(name)
    if slug:
        return slug
    return f"s-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:12]}"


def _set_series_alias(
    source: SqlTaskBoardSource,
    project_key: str,
    series_id: str,
    series_name: str,
    *,
    old_names: tuple[str, ...] = (),
) -> None:
    """Persist only non-default (name -> series_id) aliases; default-id series take 0 bytes."""
    if not series_id or not series_name:
        return
    needs_alias = series_id != _default_series_id(series_name)
    raw_state = source.snapshot_state or {"native": True}
    raw_aliases = raw_state.get("series_aliases")
    aliases = dict(raw_aliases) if isinstance(raw_aliases, dict) else {}
    raw_proj = aliases.get(project_key)
    proj_aliases = dict(raw_proj) if isinstance(raw_proj, dict) else {}
    changed = False
    for old_name in old_names:
        if old_name and old_name != series_name and proj_aliases.get(old_name) == series_id:
            del proj_aliases[old_name]
            changed = True
    if needs_alias:
        if proj_aliases.get(series_name) != series_id:
            proj_aliases[series_name] = series_id
            changed = True
    elif proj_aliases.get(series_name) == series_id:
        del proj_aliases[series_name]
        changed = True
    if not changed:
        return
    if proj_aliases:
        aliases[project_key] = proj_aliases
    else:
        aliases.pop(project_key, None)
    state = dict(raw_state)
    state["series_aliases"] = aliases
    source.snapshot_state = state


# Body fields a task card needs to name, place and state one related task.
_CARD_SUMMARY_FIELDS = (
    "title",
    "updated",
    "created",
    "progressUpdated",
    "omnigent.ai:key",
    "omnigent.ai:group",
    "omnigent.ai:waiting",
)


def _card_summary(row: Any, archived: dict[str, int | None]) -> dict[str, Any]:
    body = row.body
    item: dict[str, Any] = {key: body[key] for key in _CARD_SUMMARY_FIELDS if key in body}
    item.update({"uid": row.uid, "progress": row.progress, "omnigent.ai:source": row.source_id})
    if body.get("keywords", {}).get("shelved"):
        item["keywords"] = {"shelved": True}
    if row.project_key:
        item["omnigent.ai:project"] = row.project_key
    raw_group = body.get("omnigent.ai:group")
    body_group_id = raw_group.get("id", "") if isinstance(raw_group, dict) else ""
    if row.group_id != body_group_id:
        item["omnigent.ai:groupId"] = row.group_id
    spans = []
    for span in body.get("omnigent.ai:workedBy", []):
        end = span.get("to")
        if end is None and row.source_id == NATIVE_SOURCE:
            archived_at = archived.get(span["session"])
            if archived_at is not None:
                end = _work_span_end(span["from"], archived_at)
        spans.append(
            {"session": span["session"], "from": span["from"], **({"to": end} if end else {})}
        )
    if spans:
        item["omnigent.ai:workedBy"] = spans
    display = body.get("omnigent.ai:sourceDisplay")
    if isinstance(display, dict):
        slim = {
            key: display[key]
            for key in ("version", "state", "lastActivity", "historyState")
            if key in display
        }
        if isinstance(display.get("sessions"), list):
            slim["sessions"] = [
                {"id": entry.get("id"), "status": entry.get("status")}
                for entry in display["sessions"]
                if isinstance(entry, dict)
            ]
        if slim:
            item["omnigent.ai:sourceDisplay"] = slim
    if row.gone_at is not None:
        item["omnigent.ai:gone"] = {"at": utc_text(row.gone_at)}
    if row.closed_seen_at is not None and "progressUpdated" not in body:
        item["omnigent.ai:closedSeen"] = utc_text(row.closed_seen_at)
    return item


_NATIVE_FIELDS = {
    "title",
    "description",
    "progress",
    "keywords",
    "relatedTo",
    "links",
    "start",
    "due",
    "timeZone",
    "omnigent.ai:project",
    "omnigent.ai:key",
    "omnigent.ai:group",
    "omnigent.ai:owner",
    "omnigent.ai:waiting",
    "omnigent.ai:ask",
    "omnigent.ai:shelvedAt",
}


def _hour_bucket(timestamp: float) -> int:
    return math.floor(timestamp / 3600.0) * 3600


_COUNT_BUCKETS = ("hour", "day")


def _close_split(closed_n: int, done_n: int, failed_n: int) -> tuple[int, int, int]:
    """Clamp a counter row's outcome split to its closed total, done before failed."""
    closed = max(0, int(closed_n))
    done = max(0, min(int(done_n), closed))
    failed = max(0, min(int(failed_n), closed - done))
    return closed, done, failed


def _local_day_index(timestamp: float, offset_minutes: int) -> int:
    """The local day (epoch day number) holding *timestamp* at *offset_minutes*."""
    return math.floor((timestamp + offset_minutes * 60) / 86400.0)


def _local_day_text(day_index: int) -> str:
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=day_index)).date().isoformat()


def _created_timestamp(body: dict[str, Any], fallback: float) -> float:
    raw = body.get("created")
    if isinstance(raw, str) and raw:
        try:
            return utc_timestamp(raw)
        except ValueError:
            return fallback
    return fallback


def _source_project_key(source_id: str, project_id: str | None) -> str:
    if source_id == NATIVE_SOURCE:
        return ""
    return (project_id or f"src:{source_id}")[:72]


@dataclass(frozen=True)
class _ItemCounterState:
    project_key: str
    group_id: str
    is_open: bool
    opened_hour: int
    closed_hour: int | None
    done: bool
    failed: bool
    done_at: float | None


def _counter_state(row: SqlTaskBoardItem | None, *, visible: bool) -> _ItemCounterState | None:
    if row is None or not visible or row.gone_at is not None:
        return None
    is_open = row.progress in OPEN_PROGRESS
    opened_hour = _hour_bucket(_created_timestamp(row.body, row.source_updated))
    closed_hour = None if is_open or row.closed_key is None else _hour_bucket(row.closed_key)
    done = row.progress == "completed"
    failed = row.progress == "failed"
    return _ItemCounterState(
        project_key=row.project_key,
        group_id=row.group_id,
        is_open=is_open,
        opened_hour=opened_hour,
        closed_hour=closed_hour,
        done=done,
        failed=failed,
        done_at=row.closed_key if done else None,
    )


@dataclass
class _ProjectDelta:
    """Pending change to one project's totals; extremes kept as add / remove candidates."""

    open_n: int = 0
    done_n: int = 0
    cancelled_n: int = 0
    added_first: int | None = None
    removed_first: int | None = None
    added_done: float | None = None
    removed_done: float | None = None

    def count(self, state: _ItemCounterState, sign: int) -> None:
        if state.is_open:
            self.open_n += sign
        elif state.done:
            self.done_n += sign
        else:
            self.cancelled_n += sign
        if sign > 0:
            if self.added_first is None or state.opened_hour < self.added_first:
                self.added_first = state.opened_hour
            if state.done_at is not None and (
                self.added_done is None or state.done_at > self.added_done
            ):
                self.added_done = state.done_at
        else:
            if self.removed_first is None or state.opened_hour < self.removed_first:
                self.removed_first = state.opened_hour
            if state.done_at is not None and (
                self.removed_done is None or state.done_at > self.removed_done
            ):
                self.removed_done = state.done_at


def _bump_closed(bucket: list[int], state: _ItemCounterState, sign: int) -> None:
    """Move one closed item's slots of ``[closed, opened, done, failed]`` by *sign*."""
    bucket[0] += sign
    if state.done:
        bucket[2] += sign
    elif state.failed:
        bucket[3] += sign


def _record_counter_delta(
    scope_deltas: dict[tuple[str, str], int],
    hour_deltas: dict[tuple[str, int], list[int]],
    project_deltas: dict[str, _ProjectDelta],
    before: _ItemCounterState | None,
    after: _ItemCounterState | None,
) -> None:
    if before == after:
        return
    if before is not None:
        project_deltas.setdefault(before.project_key, _ProjectDelta()).count(before, -1)
    if after is not None:
        project_deltas.setdefault(after.project_key, _ProjectDelta()).count(after, 1)
    if before is not None:
        o_bucket = hour_deltas.setdefault((before.project_key, before.opened_hour), [0, 0, 0, 0])
        o_bucket[1] -= 1
        if before.is_open:
            s_key = (before.project_key, before.group_id)
            scope_deltas[s_key] = scope_deltas.get(s_key, 0) - 1
        elif before.closed_hour is not None:
            c_bucket = hour_deltas.setdefault(
                (before.project_key, before.closed_hour), [0, 0, 0, 0]
            )
            _bump_closed(c_bucket, before, -1)
    if after is not None:
        o_bucket = hour_deltas.setdefault((after.project_key, after.opened_hour), [0, 0, 0, 0])
        o_bucket[1] += 1
        if after.is_open:
            s_key = (after.project_key, after.group_id)
            scope_deltas[s_key] = scope_deltas.get(s_key, 0) + 1
        elif after.closed_hour is not None:
            c_bucket = hour_deltas.setdefault((after.project_key, after.closed_hour), [0, 0, 0, 0])
            _bump_closed(c_bucket, after, 1)


def _open_scope(row: SqlTaskBoardItem | None) -> tuple[str, str] | None:
    if row is None or row.gone_at is not None or row.progress not in OPEN_PROGRESS:
        return None
    return (row.project_key, row.group_id)


def _group_label(body: dict[str, Any] | None) -> str | None:
    if not isinstance(body, dict):
        return None
    group = body.get("omnigent.ai:group")
    if isinstance(group, dict):
        raw = group.get("name")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _record_follow_scope_change(
    opened_scopes: set[tuple[str, str]],
    closed_scopes: set[tuple[str, str]],
    group_labels: dict[tuple[str, str], str],
    before_scope: tuple[str, str] | None,
    after_scope: tuple[str, str] | None,
    label: str | None = None,
) -> None:
    if before_scope == after_scope:
        return
    if before_scope is not None:
        closed_scopes.add(before_scope)
        if label and before_scope not in group_labels:
            group_labels[before_scope] = label
    if after_scope is not None:
        opened_scopes.add(after_scope)


_StagedItemTransitions = dict[str, tuple[tuple[str, str] | None, tuple[str, str] | None]]


def _record_staged_follow_item(
    staged_items: _StagedItemTransitions,
    staged_labels: dict[tuple[str, str], str],
    uid: str,
    before_open: tuple[str, str] | None,
    after_open: tuple[str, str] | None,
    label: str | None = None,
) -> None:
    if before_open == after_open:
        return
    if uid in staged_items:
        first_before, _ = staged_items[uid]
        staged_items[uid] = (first_before, after_open)
    else:
        staged_items[uid] = (before_open, after_open)
    if label:
        if before_open is not None:
            staged_labels[before_open] = label
        if after_open is not None:
            staged_labels[after_open] = label


def _pair_from_json(raw: Any) -> tuple[str, str] | None:
    if isinstance(raw, list) and len(raw) == 2:
        return (str(raw[0]), str(raw[1]))
    return None


def _merge_snapshot_follow_pending(
    source: SqlTaskBoardSource,
    staged_items: _StagedItemTransitions,
    staged_labels: dict[tuple[str, str], str],
) -> None:
    if not staged_items:
        return
    state = dict(source.snapshot_state or {})
    existing = state.get("_follow_pending")
    items: _StagedItemTransitions = {}
    pending_labels: dict[str, str] = {}
    reassigned = False
    if isinstance(existing, dict):
        reassigned = bool(existing.get("reassigned"))
        raw_items = existing.get("items")
        if isinstance(raw_items, dict):
            for uid, pair in raw_items.items():
                if isinstance(pair, dict):
                    items[str(uid)] = (
                        _pair_from_json(pair.get("before")),
                        _pair_from_json(pair.get("after")),
                    )
        raw_labels = existing.get("labels")
        if isinstance(raw_labels, dict):
            pending_labels = {str(k): str(v) for k, v in raw_labels.items()}
    for uid, (before, after) in staged_items.items():
        if uid in items:
            first_before, _ = items[uid]
            net_before = first_before
        else:
            net_before = before
        if net_before == after:
            items.pop(uid, None)
        else:
            items[uid] = (net_before, after)
    for (pk, gid), label in staged_labels.items():
        pending_labels[f"{pk}|{gid}"] = label
    if items or reassigned:
        state["_follow_pending"] = {
            "items": {
                uid: {
                    "before": [b[0], b[1]] if b is not None else None,
                    "after": [a[0], a[1]] if a is not None else None,
                }
                for uid, (b, a) in sorted(items.items())
            },
            "labels": pending_labels,
            "reassigned": reassigned,
        }
    else:
        state.pop("_follow_pending", None)
    source.snapshot_state = state


def _reassign_snapshot_follow_pending(
    source: SqlTaskBoardSource, old_key: str, new_key: str
) -> None:
    """Rewrite staged follow tracking after a source changes projects mid-snapshot."""
    state = source.snapshot_state
    if not isinstance(state, dict) or state.get("phase") != "staging":
        return
    updated = dict(state)
    raw = state.get("_follow_pending")
    remapped_items: dict[str, dict[str, list[str] | None]] = {}
    remapped_labels: dict[str, str] = {}
    if isinstance(raw, dict):
        raw_items = raw.get("items")
        if isinstance(raw_items, dict):
            for uid, pair in raw_items.items():
                if not isinstance(pair, dict):
                    continue
                before = _pair_from_json(pair.get("before"))
                after = _pair_from_json(pair.get("after"))
                # Drop old-project pre-staging state so reassignment never fires a false close.
                if before is not None and before[0] == old_key:
                    before = None
                if after is not None and after[0] == old_key:
                    after = (new_key, after[1])
                if before != after:
                    remapped_items[str(uid)] = {
                        "before": [before[0], before[1]] if before is not None else None,
                        "after": [after[0], after[1]] if after is not None else None,
                    }
        raw_labels = raw.get("labels")
        if isinstance(raw_labels, dict):
            for key, value in raw_labels.items():
                pk, sep, gid = str(key).partition("|")
                if sep and isinstance(value, str) and value:
                    target_pk = new_key if pk == old_key else pk
                    remapped_labels[f"{target_pk}|{gid}"] = value
    updated["_follow_pending"] = {
        "items": remapped_items,
        "labels": remapped_labels,
        "reassigned": True,
    }
    source.snapshot_state = updated


def _pop_snapshot_follow_pending(
    source: SqlTaskBoardSource,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], dict[tuple[str, str], str], bool]:
    state = source.snapshot_state
    if not isinstance(state, dict) or "_follow_pending" not in state:
        return set(), set(), {}, False
    updated = dict(state)
    raw = updated.pop("_follow_pending", None)
    source.snapshot_state = updated or None
    if not isinstance(raw, dict):
        return set(), set(), {}, False
    opened: set[tuple[str, str]] = set()
    closed: set[tuple[str, str]] = set()
    raw_items = raw.get("items")
    if isinstance(raw_items, dict):
        for pair in raw_items.values():
            if not isinstance(pair, dict):
                continue
            before = _pair_from_json(pair.get("before"))
            after = _pair_from_json(pair.get("after"))
            if before == after:
                continue
            if before is not None:
                closed.add(before)
            if after is not None:
                opened.add(after)
    labels: dict[tuple[str, str], str] = {}
    raw_labels = raw.get("labels")
    if isinstance(raw_labels, dict):
        for key, value in raw_labels.items():
            pk, sep, gid = str(key).partition("|")
            if sep and isinstance(value, str) and value:
                labels[(pk, gid)] = value
    return opened, closed, labels, bool(raw.get("reassigned"))


def _merge_digest_flags(
    current: tuple[bool, bool, bool] | None,
    nxt: tuple[bool, bool, bool],
) -> tuple[bool, bool, bool]:
    if current is None:
        return nxt
    return (
        current[0] or nxt[0],
        current[1] or nxt[1],
        current[2] or nxt[2],
    )


def _decode_digest_flags(raw: Any) -> tuple[bool, bool, bool]:
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        return (bool(raw[0]), bool(raw[1]), bool(raw[2]))
    return (bool(raw), True, True)


def _native_close_marker(row: SqlTaskBoardItem) -> str:
    """Return the persisted close-transition marker, invariant across post-close edits."""
    progress_updated = row.body.get("progressUpdated")
    if isinstance(progress_updated, str) and progress_updated:
        return progress_updated
    if row.closed_at is not None:
        return utc_text(row.closed_at)
    return f"seq:{row.sequence}"


def _merge_snapshot_digest_pending(
    source: SqlTaskBoardSource,
    digest_candidates: Mapping[str, tuple[bool, bool, bool]],
    gone_rows: Sequence[SqlTaskBoardItem],
    *,
    full_resync: bool = False,
    dirty_projects: Sequence[str] = (),
) -> None:
    """Accumulate per-item digest/offer change flags across staging snapshot writes."""
    state = dict(source.snapshot_state or {})
    existing = state.get("_digest_pending")
    pending_full = bool(full_resync)
    uids: dict[str, tuple[bool, bool, bool]] = {}
    gone_uids: set[str] = set()
    pending_dirty_projects: set[str] = {str(p) for p in dirty_projects}
    if isinstance(existing, dict):
        pending_full = pending_full or bool(existing.get("full_resync"))
        raw_uids = existing.get("uids")
        if isinstance(raw_uids, dict):
            for uid, sub in raw_uids.items():
                uids[str(uid)] = _decode_digest_flags(sub)
        raw_gone = existing.get("gone_uids")
        if isinstance(raw_gone, list):
            gone_uids.update(str(uid) for uid in raw_gone)
        raw_dirty_projects = existing.get("dirty_projects")
        if isinstance(raw_dirty_projects, list):
            pending_dirty_projects.update(str(p) for p in raw_dirty_projects)
    for uid, flags in digest_candidates.items():
        uids[uid] = _merge_digest_flags(uids.get(uid), flags)
    for row in gone_rows:
        gone_uids.add(row.uid)
    state["_digest_pending"] = {
        "full_resync": pending_full,
        "uids": {uid: list(flags) for uid, flags in uids.items()},
        "gone_uids": sorted(gone_uids),
        "dirty_projects": sorted(pending_dirty_projects),
    }
    source.snapshot_state = state


def _pop_snapshot_digest_pending(
    source: SqlTaskBoardSource,
) -> tuple[bool, dict[str, tuple[bool, bool, bool]], list[str], list[str]]:
    """Pop staged digest/offer deltas on publish; defaults to full resync if missing."""
    state = source.snapshot_state
    if not isinstance(state, dict) or "_digest_pending" not in state:
        return True, {}, [], []
    updated = dict(state)
    raw = updated.pop("_digest_pending", None)
    source.snapshot_state = updated or None
    if not isinstance(raw, dict):
        return True, {}, [], []
    raw_uids = raw.get("uids")
    uids = (
        {str(uid): _decode_digest_flags(sub) for uid, sub in raw_uids.items()}
        if isinstance(raw_uids, dict)
        else {}
    )
    raw_gone = raw.get("gone_uids")
    gone_uids = [str(uid) for uid in raw_gone] if isinstance(raw_gone, list) else []
    raw_dirty_projects = raw.get("dirty_projects")
    dirty_projects = (
        [str(p) for p in raw_dirty_projects] if isinstance(raw_dirty_projects, list) else []
    )
    return bool(raw.get("full_resync")), uids, gone_uids, dirty_projects


def _apply_counter_deltas(
    session: Session,
    owner: str,
    scope_deltas: dict[tuple[str, str], int],
    hour_deltas: dict[tuple[str, int], list[int]],
    project_deltas: dict[str, _ProjectDelta],
    *,
    leaving_source: str | None = None,
) -> None:
    """Apply counter deltas; ``leaving_source`` names a source whose items stop counting."""
    ws = current_workspace_id()
    for (project_key, group_id), delta in scope_deltas.items():
        if not delta:
            continue
        row = session.get(SqlTaskBoardScopeCount, (ws, owner, project_key, group_id))
        new_open = (row.open_n if row is not None else 0) + delta
        if new_open <= 0:
            if row is not None:
                session.delete(row)
        elif row is None:
            session.add(
                SqlTaskBoardScopeCount(
                    workspace_id=ws,
                    owner_id=owner,
                    project_key=project_key,
                    group_id=group_id,
                    open_n=new_open,
                )
            )
        else:
            row.open_n = new_open

    for (project_key, hour_utc), (
        closed_delta,
        opened_delta,
        done_delta,
        failed_delta,
    ) in hour_deltas.items():
        if not (closed_delta or opened_delta or done_delta or failed_delta):
            continue
        row = session.get(SqlTaskBoardCloseHour, (ws, owner, project_key, hour_utc))
        new_closed = max(0, (row.closed_n if row is not None else 0) + closed_delta)
        new_opened = max(0, (row.opened_n if row is not None else 0) + opened_delta)
        new_done = max(0, (row.done_n if row is not None else 0) + done_delta)
        new_failed = max(0, (row.failed_n if row is not None else 0) + failed_delta)
        if new_closed == 0 and new_opened == 0:
            if row is not None:
                session.delete(row)
        elif row is None:
            session.add(
                SqlTaskBoardCloseHour(
                    workspace_id=ws,
                    owner_id=owner,
                    project_key=project_key,
                    hour_utc=hour_utc,
                    closed_n=new_closed,
                    opened_n=new_opened,
                    done_n=new_done,
                    failed_n=new_failed,
                )
            )
        else:
            row.closed_n = new_closed
            row.opened_n = new_opened
            row.done_n = new_done
            row.failed_n = new_failed

    for project_key, delta in project_deltas.items():
        _apply_project_delta(session, ws, owner, project_key, delta, leaving_source)


def _apply_project_delta(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    delta: _ProjectDelta,
    leaving_source: str | None,
) -> None:
    row = session.get(SqlTaskBoardProjectCount, (ws, owner, project_key))
    open_n = max(0, (row.open_n if row is not None else 0) + delta.open_n)
    done_n = max(0, (row.done_n if row is not None else 0) + delta.done_n)
    cancelled_n = max(0, (row.cancelled_n if row is not None else 0) + delta.cancelled_n)
    if not (open_n or done_n or cancelled_n):
        if row is not None:
            session.delete(row)
        return
    # An extreme is re-read only when the item holding it leaves and nothing added replaces it
    # (closing the earliest task keeps its opened hour; a series move keeps its done time).
    first_at = row.first_at if row is not None else None
    if (
        delta.removed_first is not None
        and (first_at is None or delta.removed_first <= first_at)
        and (delta.added_first is None or delta.added_first > delta.removed_first)
    ):
        first_at = _first_opened_hour(session, ws, owner, project_key)
    elif delta.added_first is not None and (first_at is None or delta.added_first < first_at):
        first_at = delta.added_first
    last_done_at = row.last_done_at if row is not None else None
    if not done_n:
        last_done_at = None
    elif (
        delta.removed_done is not None
        and (last_done_at is None or delta.removed_done >= last_done_at)
        and (delta.added_done is None or delta.added_done < delta.removed_done)
    ):
        last_done_at = _last_done_time(session, ws, owner, project_key, leaving_source)
    elif delta.added_done is not None and (
        last_done_at is None or delta.added_done > last_done_at
    ):
        last_done_at = delta.added_done
    if row is None:
        session.add(
            SqlTaskBoardProjectCount(
                workspace_id=ws,
                owner_id=owner,
                project_key=project_key,
                open_n=open_n,
                done_n=done_n,
                cancelled_n=cancelled_n,
                first_at=first_at,
                last_done_at=last_done_at,
            )
        )
        return
    row.open_n, row.done_n, row.cancelled_n = open_n, done_n, cancelled_n
    row.first_at, row.last_done_at = first_at, last_done_at


def _first_opened_hour(session: Session, ws: int, owner: str, project_key: str) -> int | None:
    """Earliest opened hour still counted, read from the close-hour primary key range."""
    session.flush()
    hours = SqlTaskBoardCloseHour
    value = session.scalar(
        select(hours.hour_utc)
        .where(
            hours.workspace_id == ws,
            hours.owner_id == owner,
            hours.project_key == project_key,
            hours.opened_n > 0,
        )
        .order_by(hours.hour_utc)
        .limit(1)
    )
    return int(value) if value is not None else None


def _last_done_time(
    session: Session, ws: int, owner: str, project_key: str, leaving_source: str | None
) -> float | None:
    """Latest done time among counted items, walking the project's closed-key index backwards."""
    session.flush()
    items = SqlTaskBoardItem
    visible: dict[str, bool] = {}
    after: tuple[float, str, str] | None = None
    while True:
        stmt = (
            select(items.closed_key, items.uid, items.source_id)
            .where(
                items.workspace_id == ws,
                items.owner_id == owner,
                items.project_key == project_key,
                items.closed_key.is_not(None),
                items.progress == "completed",
                items.gone_at.is_(None),
            )
            .order_by(items.closed_key.desc(), items.uid.desc(), items.source_id.desc())
            .limit(64)
        )
        if leaving_source is not None:
            stmt = stmt.where(items.source_id != leaving_source)
        if after is not None:
            stmt = stmt.where(
                _keyset((items.closed_key, items.uid, items.source_id), after, descending=True)
            )
        batch = session.execute(stmt).all()
        for closed_key, _uid, source_id in batch:
            if source_id not in visible:
                source = session.get(SqlTaskBoardSource, (ws, owner, source_id))
                visible[source_id] = source is not None and is_counter_visible(source)
            if visible[source_id]:
                return float(closed_key)
        if len(batch) < 64:
            return None
        last = batch[-1]
        after = (float(last[0]), str(last[1]), str(last[2]))


def _upsert_session_task(
    session: Session,
    owner: str,
    session_id: str,
    source_id: str,
    uid: str,
    first_at: float,
    last_at: float,
) -> None:
    ws = current_workspace_id()
    # An archive can have a MySQL snapshot older than the span it just locked.
    row = session.get(
        SqlTaskBoardSessionTask,
        (ws, owner, session_id, source_id, uid),
        with_for_update=True if session.get_bind().dialect.name == "mysql" else None,
    )
    if row is None:
        session.add(
            SqlTaskBoardSessionTask(
                workspace_id=ws,
                owner_id=owner,
                session_id=session_id,
                source_id=source_id,
                uid=uid,
                first_at=first_at,
                last_at=last_at,
            )
        )
    else:
        if first_at < row.first_at:
            row.first_at = first_at
        if last_at > row.last_at:
            row.last_at = last_at


def _set_search_fields(
    row: SqlTaskBoardItem,
    body: dict[str, Any],
    labels: set[tuple[str, str]],
    *,
    label_source: dict[str, Any] | None = None,
) -> set[tuple[str, str]]:
    hosts, agents = task_work_labels(label_source if label_source is not None else body)
    row.search_text = task_search_text(body)
    item_labels = {("host", host) for host in hosts} | {("agent", agent) for agent in agents}
    labels.update(item_labels)
    if row.group_id:
        labels.add(("series", row.group_id[:128]))
    return item_labels


def _record_work_labels(session: Session, owner: str, labels: set[tuple[str, str]]) -> None:
    """Insert labels this owner has not used before; lookups are bounded by incoming labels."""
    if not labels:
        return
    ws = current_workspace_id()
    by_kind: dict[str, list[str]] = {}
    for kind, value in labels:
        by_kind.setdefault(kind, []).append(value)
    known: set[tuple[str, str]] = set()
    for kind, values in by_kind.items():
        for offset in range(0, len(values), 200):
            chunk = values[offset : offset + 200]
            for value in session.scalars(
                select(SqlTaskBoardWorkLabel.value).where(
                    SqlTaskBoardWorkLabel.workspace_id == ws,
                    SqlTaskBoardWorkLabel.owner_id == owner,
                    SqlTaskBoardWorkLabel.kind == kind,
                    SqlTaskBoardWorkLabel.value.in_(chunk),
                )
            ):
                known.add((kind, value))
    for kind, value in sorted(labels - known):
        session.add(SqlTaskBoardWorkLabel(workspace_id=ws, owner_id=owner, kind=kind, value=value))


def _sync_item_work_labels(
    session: Session,
    owner: str,
    source_id: str,
    updates: dict[str, tuple[set[tuple[str, str]], bool]],
    preexisting_uids: set[str],
) -> None:
    """Maintain exact indexed host/agent membership per item without scanning unrelated rows."""
    if not updates:
        return
    ws = current_workspace_id()
    existing_by_uid: dict[str, dict[tuple[str, str], SqlTaskBoardItemWorkLabel]] = {}
    full_replace_uids = [
        uid
        for uid, (_desired, preserve) in updates.items()
        if not preserve and uid in preexisting_uids
    ]
    for offset in range(0, len(full_replace_uids), 500):
        chunk = full_replace_uids[offset : offset + 500]
        for lbl_row in session.scalars(
            select(SqlTaskBoardItemWorkLabel).where(
                SqlTaskBoardItemWorkLabel.workspace_id == ws,
                SqlTaskBoardItemWorkLabel.owner_id == owner,
                SqlTaskBoardItemWorkLabel.source_id == source_id,
                SqlTaskBoardItemWorkLabel.uid.in_(chunk),
            )
        ):
            existing_by_uid.setdefault(lbl_row.uid, {})[(lbl_row.kind, lbl_row.value)] = lbl_row

    preserve_triples = [
        (kind, value, uid)
        for uid, (desired, preserve) in updates.items()
        if preserve and uid in preexisting_uids
        for kind, value in desired
    ]
    for offset in range(0, len(preserve_triples), 200):
        chunk = preserve_triples[offset : offset + 200]
        for lbl_row in session.scalars(
            select(SqlTaskBoardItemWorkLabel).where(
                SqlTaskBoardItemWorkLabel.workspace_id == ws,
                SqlTaskBoardItemWorkLabel.owner_id == owner,
                SqlTaskBoardItemWorkLabel.source_id == source_id,
                tuple_(
                    SqlTaskBoardItemWorkLabel.kind,
                    SqlTaskBoardItemWorkLabel.value,
                    SqlTaskBoardItemWorkLabel.uid,
                ).in_(chunk),
            )
        ):
            existing_by_uid.setdefault(lbl_row.uid, {})[(lbl_row.kind, lbl_row.value)] = lbl_row

    for uid, (desired, preserve) in updates.items():
        existing = existing_by_uid.get(uid, {})
        for kind, value in sorted(desired - existing.keys()):
            session.add(
                SqlTaskBoardItemWorkLabel(
                    workspace_id=ws,
                    owner_id=owner,
                    kind=kind,
                    value=value,
                    source_id=source_id,
                    uid=uid,
                )
            )
        if not preserve:
            for key in existing.keys() - desired:
                session.delete(existing[key])


def _native_uid(timestamp: float) -> str:
    number = (int(timestamp * 1000) << 80) | int.from_bytes(secrets.token_bytes(10), "big")
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    return "n-" + "".join(alphabet[(number >> shift) & 31] for shift in range(125, -1, -5))


class TaskBoardStore:
    def __init__(self, storage_location: str, limits: TaskBoardLimits | None = None) -> None:
        engine = get_or_create_engine(storage_location)
        self.limits = limits or TaskBoardLimits()
        self.session_lookup: Callable[[Session, str, set[str]], dict[str, int | None]] | None = (
            None
        )
        self.session_fence: Callable[[Session, str], AbstractContextManager[bool]] | None = None
        self._reads = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.task_board"
        )
        self._writes = make_named_managed_session_maker(
            engine,
            query_name_prefix="omnigent.task_board",
            immediate=True,
        )

    def _read(self, name: str, callback: Callable[[Session], _T]) -> _T:
        def read(session: Session) -> _T:
            # Pins and rows must describe the same publication without blocking its writer.
            dialect = session.get_bind().dialect.name
            if dialect in {"postgresql", "mysql"}:
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            elif dialect == "cockroachdb":
                session.connection(
                    execution_options={"isolation_level": "SERIALIZABLE"}
                ).exec_driver_sql("SET TRANSACTION READ ONLY")
            elif dialect == "sqlite":
                connection = session.connection()
                if not getattr(connection.connection.driver_connection, "in_transaction", False):
                    connection.exec_driver_sql("BEGIN")
            return callback(session)

        return run_write_transaction(self._reads, name, read)

    @staticmethod
    def _scope(model: Any, owner: str) -> tuple[Any, ...]:
        return (model.workspace_id == current_workspace_id(), model.owner_id == owner)

    def _source(
        self, session: Session, owner: str, source_id: str, now: float | None
    ) -> SqlTaskBoardSource:
        self._lock_owner(session, owner)
        scope = (
            *self._scope(SqlTaskBoardSource, owner),
            SqlTaskBoardSource.source_id == source_id,
        )
        source = session.scalar(select(SqlTaskBoardSource).where(*scope).with_for_update())
        if source is not None:
            if source_id == NATIVE_SOURCE and not (source.snapshot_state or {}).get("native"):
                raise ReportError(
                    "reserved_source", "source", "Rename the legacy native source", status=409
                )
            return source
        count = session.scalar(
            select(func.count())
            .select_from(SqlTaskBoardSource)
            .where(
                *self._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id.not_in(("", NATIVE_SOURCE)),
            )
        )
        if source_id != NATIVE_SOURCE and count is not None and count >= self.limits.max_sources:
            raise ReportError("source_limit", "", "Source limit reached", status=409)
        values: dict[str, Any] = {
            "workspace_id": current_workspace_id(),
            "owner_id": owner,
            "source_id": source_id,
            "created_at": now if now is not None else datetime.now(UTC).timestamp(),
            "issues": [],
        }
        if source_id == NATIVE_SOURCE:
            values["snapshot_state"] = {"native": True, "item_count": 0, "series_aliases": {}}
        self._insert_source(session, values)
        return session.scalars(select(SqlTaskBoardSource).where(*scope).with_for_update()).one()

    @staticmethod
    def _insert_source(session: Session, values: dict[str, Any]) -> None:
        dialect = session.get_bind().dialect.name
        if dialect == "mysql":
            statement = (
                mysql_insert(SqlTaskBoardSource)
                .values(**values)
                .on_duplicate_key_update(source_id=values["source_id"])
            )
        elif dialect == "sqlite":
            statement = sqlite_insert(SqlTaskBoardSource).values(**values).on_conflict_do_nothing()
        else:
            statement = pg_insert(SqlTaskBoardSource).values(**values).on_conflict_do_nothing()
        session.execute(statement)

    def _lock_owner(self, session: Session, owner: str) -> None:
        # Empty source ids are reserved for the owner's transaction lock, never feeds.
        self._insert_source(
            session,
            {
                "workspace_id": current_workspace_id(),
                "owner_id": owner,
                "source_id": "",
                "created_at": 0,
                "issues": [],
            },
        )
        session.scalars(
            select(SqlTaskBoardSource)
            .where(
                *self._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id == "",
            )
            .with_for_update()
        ).one()

    @staticmethod
    def _resolve_project_by_name(
        session: Session, owner: str, project_owner: str | None, name: str
    ) -> str | None:
        trimmed = name.strip()
        if not trimmed:
            return None
        ws = current_workspace_id()
        if project_owner is None or owner == RESERVED_USER_LOCAL:
            owner_filter = or_(SqlProject.user_id.is_(None), SqlProject.user_id == owner)
        else:
            owner_filter = SqlProject.user_id == project_owner
        return session.scalar(
            select(SqlProject.id)
            .where(
                SqlProject.workspace_id == ws,
                owner_filter,
                SqlProject.archived_at.is_(None),
                SqlProject.name == trimmed,
            )
            .order_by(SqlProject.created_at, SqlProject.id)
            .limit(1)
        )

    def _reassign_source_project_in_tx(
        self,
        session: Session,
        owner: str,
        source: SqlTaskBoardSource,
        project_id: str | None,
    ) -> None:
        old_key = _source_project_key(source.source_id, source.project_id)
        new_key = _source_project_key(source.source_id, project_id)
        source.project_id = project_id
        if old_key == new_key:
            return
        visible = is_counter_visible(source)
        scope_deltas: dict[tuple[str, str], int] = {}
        hour_deltas: dict[tuple[str, int], list[int]] = {}
        project_deltas: dict[str, _ProjectDelta] = {}
        last_uid: str | None = None
        while True:
            stmt = (
                select(SqlTaskBoardItem)
                .where(
                    *self._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == source.source_id,
                )
                .order_by(SqlTaskBoardItem.uid)
                .limit(500)
            )
            if last_uid is not None:
                stmt = stmt.where(SqlTaskBoardItem.uid > last_uid)
            batch = list(session.scalars(stmt))
            if not batch:
                break
            for row in batch:
                before = _counter_state(row, visible=visible)
                row.project_key = new_key
                after = _counter_state(row, visible=visible)
                _record_counter_delta(scope_deltas, hour_deltas, project_deltas, before, after)
            if visible:
                sync_item_files(session, owner, batch)
            last_uid = batch[-1].uid
        if visible:
            _apply_counter_deltas(session, owner, scope_deltas, hour_deltas, project_deltas)
            opened_new = {
                (pk, gid)
                for (pk, gid), delta in scope_deltas.items()
                if pk == new_key and delta > 0
            }
            if opened_new:
                reconcile_follows_after_write(
                    session,
                    owner,
                    opened_scopes=opened_new,
                    closed_scopes=(),
                    now=datetime.now(UTC).timestamp(),
                    actor=f"source:{source.source_id}",
                )
        else:
            _reassign_snapshot_follow_pending(source, old_key, new_key)
            if (source.snapshot_state or {}).get("phase") == "staging":
                _merge_snapshot_digest_pending(source, {}, (), dirty_projects=(old_key, new_key))
        ws = current_workspace_id()
        now = now_ts()
        session.execute(
            update(SqlTaskBoardAsk)
            .where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.source_id == source.source_id,
            )
            .values(project_key=new_key, updated_at=now)
        )
        session.execute(
            update(SqlTaskBoardAcceptanceOffer)
            .where(
                SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                SqlTaskBoardAcceptanceOffer.owner_id == owner,
                SqlTaskBoardAcceptanceOffer.source_id == source.source_id,
            )
            .values(project_key=new_key)
        )
        if visible:
            mark_project_dirty_in_tx(session, ws, owner, old_key, now)
            mark_project_dirty_in_tx(session, ws, owner, new_key, now, reset_item_cursor=True)

    def _adjust_source_visibility_counters(
        self,
        session: Session,
        owner: str,
        source_id: str,
        *,
        add: bool,
    ) -> dict[tuple[str, str], int]:
        scope_deltas: dict[tuple[str, str], int] = {}
        hour_deltas: dict[tuple[str, int], list[int]] = {}
        project_deltas: dict[str, _ProjectDelta] = {}
        last_uid: str | None = None
        while True:
            stmt = (
                select(SqlTaskBoardItem)
                .where(
                    *self._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == source_id,
                    SqlTaskBoardItem.gone_at.is_(None),
                )
                .order_by(SqlTaskBoardItem.uid)
                .limit(500)
            )
            if last_uid is not None:
                stmt = stmt.where(SqlTaskBoardItem.uid > last_uid)
            batch = list(session.scalars(stmt))
            if not batch:
                break
            for row in batch:
                state = _counter_state(row, visible=True)
                if add:
                    _record_counter_delta(scope_deltas, hour_deltas, project_deltas, None, state)
                else:
                    _record_counter_delta(scope_deltas, hour_deltas, project_deltas, state, None)
            last_uid = batch[-1].uid
        _apply_counter_deltas(
            session,
            owner,
            scope_deltas,
            hour_deltas,
            project_deltas,
            leaving_source=None if add else source_id,
        )
        if add:
            sync_source_files(session, owner, source_id)
        else:
            remove_source_files(session, owner, source_id)
        return scope_deltas

    def _record_source_work_labels(self, session: Session, owner: str, source_id: str) -> None:
        """Populate the owner's visible option catalog when a shadow/staging source publishes."""
        labels: set[tuple[str, str]] = set()
        for kind, value in session.execute(
            select(SqlTaskBoardItemWorkLabel.kind, SqlTaskBoardItemWorkLabel.value)
            .where(
                *self._scope(SqlTaskBoardItemWorkLabel, owner),
                SqlTaskBoardItemWorkLabel.source_id == source_id,
            )
            .distinct()
        ):
            labels.add((str(kind), str(value)))
        for group_id in session.scalars(
            select(SqlTaskBoardItem.group_id)
            .where(
                *self._scope(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.source_id == source_id,
                SqlTaskBoardItem.group_id != "",
            )
            .distinct()
        ):
            if group_id:
                labels.add(("series", str(group_id)[:128]))
        _record_work_labels(session, owner, labels)

    def write(
        self,
        owner: str,
        source_id: str,
        report: Report,
        now: datetime | None = None,
        *,
        project_owner: str | None = None,
        auto_accept_days: int = 3,
    ) -> WriteOutcome:

        reject_reserved_source(source_id)

        def apply(session: Session) -> WriteOutcome:
            self._lock_owner(session, owner)
            source = session.scalar(
                select(SqlTaskBoardSource)
                .where(
                    *self._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id == source_id,
                )
                .with_for_update()
            )
            display = (report.group or {}).get("omnigent.ai:sourceDisplay", {})
            header = display.get("snapshot")
            if source is None:
                if header and (header["operation"] != "begin" or header.get("sourceGeneration")):
                    raise ReportError(
                        "source_generation_changed",
                        "snapshot.sourceGeneration",
                        "Source no longer exists",
                        status=409,
                    )
                source = self._source(session, owner, source_id, now.timestamp() if now else None)
            if source.project_id is None and report.group is not None:
                project_hint = report.group.get("omnigent.ai:project")
                if isinstance(project_hint, str) and project_hint.strip():
                    resolved_project = self._resolve_project_by_name(
                        session, owner, project_owner, project_hint
                    )
                    if resolved_project is not None:
                        self._reassign_source_project_in_tx(
                            session, owner, source, resolved_project
                        )
            was_visible = is_counter_visible(source)
            was_shadow = bool((source.snapshot_state or {}).get("shadow"))
            timestamp = now.timestamp() if now is not None else datetime.now(UTC).timestamp()
            staged_items: _StagedItemTransitions = {}
            staged_labels: dict[tuple[str, str], str] = {}
            digest_candidates: dict[str, tuple[bool, bool, bool]] = {}
            digest_items: dict[str, SqlTaskBoardItem] = {}
            gone_rows: list[SqlTaskBoardItem] = []

            def remove_items(rows: list[SqlTaskBoardItem], as_of: float) -> None:
                gone_rows.extend(rows)
                scope_deltas: dict[tuple[str, str], int] = {}
                hour_deltas: dict[tuple[str, int], list[int]] = {}
                project_deltas: dict[str, _ProjectDelta] = {}
                removed_closed: set[tuple[str, str]] = set()
                removed_labels: dict[tuple[str, str], str] = {}
                for row in rows:
                    before = _counter_state(row, visible=was_visible)
                    before_open = _open_scope(row)
                    label = _group_label(row.body)
                    row.gone_at = row.changed_at = as_of
                    row.planned_key = None
                    after = _counter_state(row, visible=was_visible)
                    _record_counter_delta(scope_deltas, hour_deltas, project_deltas, before, after)
                    if was_visible:
                        _record_follow_scope_change(
                            set(), removed_closed, removed_labels, before_open, None, label
                        )
                    else:
                        _record_staged_follow_item(
                            staged_items, staged_labels, row.uid, before_open, None, label
                        )
                if was_visible:
                    _apply_counter_deltas(
                        session, owner, scope_deltas, hour_deltas, project_deltas
                    )
                    sync_item_files(session, owner, rows)
                    reconcile_follows_after_write(
                        session,
                        owner,
                        opened_scopes=(),
                        closed_scopes=removed_closed,
                        now=as_of,
                        actor=f"source:{source_id}",
                        group_labels=removed_labels,
                        source_label=source.name,
                    )

            pending_work_labels: set[tuple[str, str]] = set()
            outcome = apply_snapshot(
                session,
                source,
                report,
                lambda delta: self._apply_report(
                    session,
                    owner,
                    source_id,
                    source,
                    delta,
                    timestamp,
                    visible=was_visible,
                    staged_follow=(staged_items, staged_labels),
                    work_labels_out=pending_work_labels,
                    digest_candidates=digest_candidates,
                    digest_items=digest_items,
                    gone_rows=gone_rows,
                ),
                remove_items=remove_items,
                timestamp=timestamp,
            )
            now_visible = is_counter_visible(source)
            now_shadow = bool((source.snapshot_state or {}).get("shadow"))
            if not now_visible and (source.snapshot_state or {}).get("phase") == "staging":
                _merge_snapshot_follow_pending(source, staged_items, staged_labels)
                stage_op = header.get("operation") if isinstance(header, Mapping) else None
                _merge_snapshot_digest_pending(
                    source,
                    digest_candidates,
                    gone_rows,
                    full_resync=(now_shadow or (stage_op == "begin" and not was_visible)),
                )
            if was_visible != now_visible:
                session.flush()
                vis_deltas = self._adjust_source_visibility_counters(
                    session, owner, source_id, add=now_visible
                )
                if now_visible:
                    self._record_source_work_labels(session, owner, source_id)
                    pending_open, pending_close, pending_labels, pending_reassigned = (
                        _pop_snapshot_follow_pending(source)
                    )
                    if pending_reassigned or (was_shadow and not now_shadow):
                        for scope, delta in vis_deltas.items():
                            if delta > 0:
                                pending_open.add(scope)
                    if pending_open or pending_close:
                        reconcile_follows_after_write(
                            session,
                            owner,
                            opened_scopes=pending_open,
                            closed_scopes=pending_close,
                            now=timestamp,
                            actor=f"source:{source_id}",
                            group_labels=pending_labels,
                            source_label=source.name,
                        )
            elif now_visible and pending_work_labels:
                _record_work_labels(session, owner, pending_work_labels)
            if now_visible:
                ws = current_workspace_id()
                dirty_uids: set[str] = set()
                dirty_projects: set[str] = set()
                if not was_visible:
                    session.flush()
                    (
                        full_resync,
                        pending_uids,
                        pending_gone_uids,
                        pending_dirty_projects,
                    ) = _pop_snapshot_digest_pending(source)
                    dirty_projects.update(pending_dirty_projects)
                    unshadowed = was_shadow and not now_shadow
                    if full_resync or unshadowed:
                        all_rows = list(
                            session.scalars(
                                select(SqlTaskBoardItem)
                                .where(
                                    *self._scope(SqlTaskBoardItem, owner),
                                    SqlTaskBoardItem.source_id == source_id,
                                )
                                .order_by(SqlTaskBoardItem.uid)
                            )
                        )
                        gone_from_publish: list[SqlTaskBoardItem] = []
                        for row in all_rows:
                            if row.gone_at is not None:
                                gone_from_publish.append(row)
                            else:
                                flags = (
                                    (True, True, True)
                                    if unshadowed
                                    else pending_uids.get(row.uid, (True, True, True))
                                )
                                if sync_item_ask_and_offer_from_body_in_tx(
                                    session,
                                    ws,
                                    owner,
                                    row,
                                    auto_accept_days=auto_accept_days,
                                    now=timestamp,
                                    mark_dirty=flags[0],
                                    sync_ask=flags[1],
                                    sync_acceptance=flags[2],
                                    defer_dirty=True,
                                ):
                                    dirty_uids.add(row.uid)
                                    dirty_projects.add(row.project_key)
                        withdraw_for_gone_items_in_tx(
                            session, ws, owner, gone_from_publish, timestamp
                        )
                    else:
                        sorted_pending_uids = sorted(pending_uids)
                        for offset in range(0, len(sorted_pending_uids), 500):
                            chunk = sorted_pending_uids[offset : offset + 500]
                            for row in session.scalars(
                                select(SqlTaskBoardItem).where(
                                    *self._scope(SqlTaskBoardItem, owner),
                                    SqlTaskBoardItem.source_id == source_id,
                                    SqlTaskBoardItem.uid.in_(chunk),
                                )
                            ):
                                flags = pending_uids[row.uid]
                                if (
                                    any(flags)
                                    and row.gone_at is None
                                    and sync_item_ask_and_offer_from_body_in_tx(
                                        session,
                                        ws,
                                        owner,
                                        row,
                                        auto_accept_days=auto_accept_days,
                                        now=timestamp,
                                        mark_dirty=flags[0],
                                        sync_ask=flags[1],
                                        sync_acceptance=flags[2],
                                        defer_dirty=True,
                                    )
                                ):
                                    dirty_uids.add(row.uid)
                                    dirty_projects.add(row.project_key)
                        if pending_gone_uids:
                            gone_rows_pub: list[SqlTaskBoardItem] = []
                            sorted_gone_uids = sorted(pending_gone_uids)
                            for offset in range(0, len(sorted_gone_uids), 500):
                                chunk = sorted_gone_uids[offset : offset + 500]
                                for row in session.scalars(
                                    select(SqlTaskBoardItem).where(
                                        *self._scope(SqlTaskBoardItem, owner),
                                        SqlTaskBoardItem.source_id == source_id,
                                        SqlTaskBoardItem.uid.in_(chunk),
                                        SqlTaskBoardItem.gone_at.is_not(None),
                                    )
                                ):
                                    gone_rows_pub.append(row)
                            withdraw_for_gone_items_in_tx(
                                session, ws, owner, gone_rows_pub, timestamp
                            )
                else:
                    if digest_candidates:
                        for uid, flags in sorted(digest_candidates.items()):
                            if not any(flags):
                                continue
                            row = digest_items.get(uid) or session.get(
                                SqlTaskBoardItem,
                                (ws, owner, source_id, uid),
                                populate_existing=True,
                            )
                            if (
                                row is not None
                                and row.gone_at is None
                                and sync_item_ask_and_offer_from_body_in_tx(
                                    session,
                                    ws,
                                    owner,
                                    row,
                                    auto_accept_days=auto_accept_days,
                                    now=timestamp,
                                    mark_dirty=flags[0],
                                    sync_ask=flags[1],
                                    sync_acceptance=flags[2],
                                    defer_dirty=True,
                                )
                            ):
                                dirty_uids.add(row.uid)
                                dirty_projects.add(row.project_key)
                    if gone_rows:
                        withdraw_for_gone_items_in_tx(session, ws, owner, gone_rows, timestamp)
                if dirty_uids:
                    bump_items_asks_in_tx(
                        session, ws, owner, source_id, sorted(dirty_uids), timestamp
                    )
                for dirty_project in sorted(dirty_projects):
                    mark_project_dirty_in_tx(
                        session,
                        ws,
                        owner,
                        dirty_project,
                        timestamp,
                        reset_item_cursor=(not was_visible and now_visible),
                    )
            return outcome

        return run_write_transaction(self._writes, "report_tasks", apply)

    def _apply_report(
        self,
        session: Session,
        owner: str,
        source_id: str,
        source: SqlTaskBoardSource,
        report: Report,
        timestamp: float,
        *,
        visible: bool = True,
        staged_follow: tuple[_StagedItemTransitions, dict[tuple[str, str], str]] | None = None,
        work_labels_out: set[tuple[str, str]] | None = None,
        digest_candidates: dict[str, tuple[bool, bool, bool]] | None = None,
        digest_items: dict[str, SqlTaskBoardItem] | None = None,
        gone_rows: list[SqlTaskBoardItem] | None = None,
    ) -> WriteOutcome:
        if report.group is not None:
            if "title" in report.group:
                source.name = report.group["title"]
            if "source" in report.group:
                source.source = report.group["source"]
        complete = report.group.get("omnigent.ai:complete") if report.group is not None else None
        if complete:
            items = {
                row.uid: row
                for row in session.scalars(
                    select(SqlTaskBoardItem).where(
                        *self._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.source_id == source_id,
                    )
                )
            }
        else:
            incoming_uids = [task["uid"] for task in report.tasks]
            items = {}
            for offset in range(0, len(incoming_uids), 500):
                chunk = incoming_uids[offset : offset + 500]
                for row in session.scalars(
                    select(SqlTaskBoardItem).where(
                        *self._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.source_id == source_id,
                        SqlTaskBoardItem.uid.in_(chunk),
                    )
                ):
                    items[row.uid] = row
        history_uids = [task["uid"] for task in report.tasks if task.get("omnigent.ai:history")]
        history_ids: set[tuple[str, str]] = set()
        for offset in range(0, len(history_uids), 500):
            chunk = history_uids[offset : offset + 500]
            history_ids.update(
                session.execute(
                    select(SqlTaskBoardHistory.uid, SqlTaskBoardHistory.entry_id).where(
                        *self._scope(SqlTaskBoardHistory, owner),
                        SqlTaskBoardHistory.source_id == source_id,
                        SqlTaskBoardHistory.uid.in_(chunk),
                    )
                ).tuples()
            )
        project_key = _source_project_key(source_id, source.project_id)
        preexisting_uids = set(items)
        session_updates: dict[str, tuple[dict[str, tuple[float, float]], bool]] = {}
        scope_deltas: dict[tuple[str, str], int] = {}
        hour_deltas: dict[tuple[str, int], list[int]] = {}
        project_deltas: dict[str, _ProjectDelta] = {}
        opened_scopes: set[tuple[str, str]] = set()
        closed_scopes: set[tuple[str, str]] = set()
        group_labels: dict[tuple[str, str], str] = {}
        work_labels: set[tuple[str, str]] = set()
        item_label_updates: dict[str, tuple[set[tuple[str, str]], bool]] = {}
        file_items: dict[str, SqlTaskBoardItem] = {}
        changed_reported_uids: set[str] = set()
        outcome = WriteOutcome()
        for task in report.tasks:
            uid = task["uid"]
            body = normalize_task_body(task)
            updated, sequence = utc_timestamp(task["updated"]), task.get("sequence", 0)
            item = items.get(uid)
            before_state = _counter_state(item, visible=visible)
            before_open = _open_scope(item)
            before_label = _group_label(item.body) if item is not None else None
            incoming_version = (utc_sort_key(task["updated"]), sequence)
            stored_version = (
                (utc_sort_key(item.body["updated"]), item.sequence) if item else ("", -1)
            )
            if item is None or incoming_version > stored_version:
                was_new = item is None
                prev_digest_sha = "" if item is None else compute_item_digest_sha(item.body)
                prev_ask_payload = None if item is None else item.body.get("omnigent.ai:ask")
                prev_acc_payload = (
                    None if item is None else item.body.get("omnigent.ai:acceptance")
                )
                if item is None:
                    item = SqlTaskBoardItem(
                        workspace_id=current_workspace_id(),
                        owner_id=owner,
                        source_id=source_id,
                        uid=uid,
                    )
                    session.add(item)
                    items[uid] = item
                progress = task_progress(body)
                if progress in OPEN_PROGRESS:
                    item.closed_seen_at = None
                    item.closed_at = None
                    item.closed_key = None
                else:
                    item.closed_seen_at = item.closed_seen_at or timestamp
                    item.closed_at = (
                        utc_timestamp(body["progressUpdated"])
                        if "progressUpdated" in body
                        else None
                    )
                    item.closed_key = (
                        item.closed_at if item.closed_at is not None else item.closed_seen_at
                    )
                item.body, item.progress = body, progress
                item.group_id = body.get("omnigent.ai:group", {}).get("id", "")
                item.project_key = project_key
                raw_key = body.get("omnigent.ai:key")
                item.key_text = raw_key[:64] if isinstance(raw_key, str) else ""
                item_labels = _set_search_fields(item, body, work_labels, label_source=task)
                item.source_updated, item.sequence, item.changed_at = (
                    updated,
                    sequence,
                    timestamp,
                )
                raw_compacted = task.get("omnigent.ai:workedByCompacted")
                preserve_existing = type(raw_compacted) is int and raw_compacted > 0
                item_label_updates[uid] = (item_labels, preserve_existing)
                session_updates[uid] = (
                    extract_worked_by_sessions(task.get("omnigent.ai:workedBy")),
                    preserve_existing,
                )
                outcome.applied += 1
                file_items[uid] = item
                changed_reported_uids.add(uid)
                if digest_candidates is not None:
                    new_digest_sha = compute_item_digest_sha(body)
                    new_ask_payload = body.get("omnigent.ai:ask")
                    new_acc_payload = body.get("omnigent.ai:acceptance")
                    sync_ask = (was_new and new_ask_payload is not None) or (
                        not was_new and prev_ask_payload != new_ask_payload
                    )
                    sync_acceptance = (was_new and new_acc_payload is not None) or (
                        not was_new and prev_acc_payload != new_acc_payload
                    )
                    substantive = (
                        was_new or prev_digest_sha != new_digest_sha or sync_ask or sync_acceptance
                    )
                    flags = (substantive, sync_ask, sync_acceptance)
                    if any(flags):
                        digest_candidates[uid] = _merge_digest_flags(
                            digest_candidates.get(uid), flags
                        )
                        if digest_items is not None:
                            digest_items[uid] = item
            elif incoming_version == stored_version and body == item.body:
                outcome.unchanged += 1
            else:
                outcome.held.append({"uid": uid, "reason": "older"})
            if item.gone_at is not None:
                item.gone_at, item.changed_at = None, timestamp
                outcome.returned += 1
                file_items[uid] = item
                changed_reported_uids.add(uid)
                if digest_candidates is not None:
                    # Visibility return marks Ask/project dirty without stale payload replay.
                    digest_candidates[uid] = _merge_digest_flags(
                        digest_candidates.get(uid), (True, False, False)
                    )
                    if digest_items is not None:
                        digest_items[uid] = item
            item.planned_key = (
                planned_timestamp(item.body)
                if (item.progress in OPEN_PROGRESS and item.gone_at is None)
                else None
            )
            after_state = _counter_state(item, visible=visible)
            _record_counter_delta(
                scope_deltas, hour_deltas, project_deltas, before_state, after_state
            )
            after_open = _open_scope(item)
            item_label = _group_label(item.body) or before_label
            if visible:
                _record_follow_scope_change(
                    opened_scopes,
                    closed_scopes,
                    group_labels,
                    before_open,
                    after_open,
                    item_label,
                )
            elif staged_follow is not None:
                _record_staged_follow_item(
                    staged_follow[0], staged_follow[1], uid, before_open, after_open, item_label
                )
            for entry in task.get("omnigent.ai:history", []):
                identity = (uid, entry["id"])
                if identity in history_ids:
                    continue
                session.add(
                    SqlTaskBoardHistory(
                        workspace_id=current_workspace_id(),
                        owner_id=owner,
                        source_id=source_id,
                        uid=uid,
                        entry_id=entry["id"],
                        time=utc_timestamp(entry["time"]),
                        kind=entry["kind"],
                        entry=entry,
                    )
                )
                history_ids.add(identity)
                outcome.history_added += 1
                item.changed_at = timestamp
                changed_reported_uids.add(uid)
                if digest_candidates is not None and (
                    entry["kind"] != "field" or entry.get("field") != "omnigent.ai:workedBy"
                ):
                    digest_candidates[uid] = _merge_digest_flags(
                        digest_candidates.get(uid), (True, False, False)
                    )
        if session_updates:
            self._sync_report_session_tasks(
                session, owner, source_id, session_updates, preexisting_uids
            )
        if item_label_updates:
            _sync_item_work_labels(session, owner, source_id, item_label_updates, preexisting_uids)
        if work_labels_out is not None:
            work_labels_out.update(work_labels)
        elif visible:
            _record_work_labels(session, owner, work_labels)
        if report.group is not None and complete:
            version = report.group["updated"]
            if source.complete_version is not None and utc_sort_key(version) < utc_sort_key(
                source.complete_version
            ):
                outcome.complete = "skipped_older"
            else:
                present = {task["uid"] for task in report.tasks}
                for item in items.values():
                    if (
                        item.uid not in present
                        and item.gone_at is None
                        and (complete == "all" or item.progress in OPEN_PROGRESS)
                    ):
                        before_state = _counter_state(item, visible=visible)
                        before_gone_open = _open_scope(item)
                        gone_label = _group_label(item.body)
                        item.gone_at = item.changed_at = timestamp
                        item.planned_key = None
                        file_items[item.uid] = item
                        if gone_rows is not None:
                            gone_rows.append(item)
                        after_state = _counter_state(item, visible=visible)
                        _record_counter_delta(
                            scope_deltas, hour_deltas, project_deltas, before_state, after_state
                        )
                        if visible:
                            _record_follow_scope_change(
                                opened_scopes,
                                closed_scopes,
                                group_labels,
                                before_gone_open,
                                None,
                                gone_label,
                            )
                        elif staged_follow is not None:
                            _record_staged_follow_item(
                                staged_follow[0],
                                staged_follow[1],
                                item.uid,
                                before_gone_open,
                                None,
                                gone_label,
                            )
                        outcome.gone += 1
                source.complete_updated = utc_timestamp(version)
                source.complete_version = version
                outcome.complete = "applied"
        if visible:
            _apply_counter_deltas(session, owner, scope_deltas, hour_deltas, project_deltas)
            if file_items:
                sync_item_files(session, owner, file_items.values())
        if changed_reported_uids and source_id != NATIVE_SOURCE:
            mark_refs = [f"{source_id}/{uid}" for uid in sorted(changed_reported_uids)]
            for offset in range(0, len(mark_refs), 500):
                chunk = mark_refs[offset : offset + 500]
                session.execute(
                    update(SqlTaskBoardAttention)
                    .where(
                        *self._scope(SqlTaskBoardAttention, owner),
                        SqlTaskBoardAttention.ref.in_(chunk),
                        SqlTaskBoardAttention.board_mark.is_not(None),
                    )
                    .values(board_mark=None, board_mark_source_updated=None)
                )
        if visible:
            reconcile_follows_after_write(
                session,
                owner,
                opened_scopes=opened_scopes,
                closed_scopes=closed_scopes,
                now=timestamp,
                actor=f"source:{source_id}",
                group_labels=group_labels,
                source_label=source.name,
            )
        source.last_write = {"time": utc_text(timestamp), **asdict(outcome)}
        return outcome

    def _sync_report_session_tasks(
        self,
        session: Session,
        owner: str,
        source_id: str,
        updates: dict[str, tuple[dict[str, tuple[float, float]], bool]],
        preexisting_uids: set[str],
    ) -> None:
        ws = current_workspace_id()
        existing_by_uid: dict[str, dict[str, SqlTaskBoardSessionTask]] = {}
        full_replace_uids = [
            uid
            for uid, (_desired, preserve) in updates.items()
            if not preserve and uid in preexisting_uids
        ]
        for offset in range(0, len(full_replace_uids), 500):
            chunk = full_replace_uids[offset : offset + 500]
            for st_row in session.scalars(
                select(SqlTaskBoardSessionTask).where(
                    *self._scope(SqlTaskBoardSessionTask, owner),
                    SqlTaskBoardSessionTask.source_id == source_id,
                    SqlTaskBoardSessionTask.uid.in_(chunk),
                )
            ):
                existing_by_uid.setdefault(st_row.uid, {})[st_row.session_id] = st_row

        preserve_pairs = [
            (sid, uid)
            for uid, (desired, preserve_existing) in updates.items()
            if preserve_existing and uid in preexisting_uids
            for sid in desired
        ]
        for offset in range(0, len(preserve_pairs), 200):
            pair_chunk = preserve_pairs[offset : offset + 200]
            for st_row in session.scalars(
                select(SqlTaskBoardSessionTask).where(
                    *self._scope(SqlTaskBoardSessionTask, owner),
                    SqlTaskBoardSessionTask.source_id == source_id,
                    tuple_(
                        SqlTaskBoardSessionTask.session_id,
                        SqlTaskBoardSessionTask.uid,
                    ).in_(pair_chunk),
                )
            ):
                existing_by_uid.setdefault(st_row.uid, {})[st_row.session_id] = st_row

        for uid, (desired, preserve_existing) in updates.items():
            current = existing_by_uid.get(uid, {})
            for sid, (first_at, last_at) in desired.items():
                st_row = current.get(sid)
                if st_row is None:
                    session.add(
                        SqlTaskBoardSessionTask(
                            workspace_id=ws,
                            owner_id=owner,
                            session_id=sid,
                            source_id=source_id,
                            uid=uid,
                            first_at=first_at,
                            last_at=last_at,
                        )
                    )
                elif preserve_existing:
                    if first_at < st_row.first_at:
                        st_row.first_at = first_at
                    if last_at > st_row.last_at:
                        st_row.last_at = last_at
                elif st_row.first_at != first_at or st_row.last_at != last_at:
                    st_row.first_at = first_at
                    st_row.last_at = last_at
            if not preserve_existing:
                for sid, st_row in current.items():
                    if sid not in desired:
                        session.delete(st_row)

    def read_committed(
        self,
        owner: str,
        sources: set[str] | None = None,
        *,
        group: str | None = None,
        uid: str | None = None,
        refs: set[tuple[str, str]] | None = None,
        progress: set[str] | None = None,
        closed_after: float | None = None,
        changed_after: float | None = None,
        _changed_at: dict[str, float] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Read the available published sources in one consistent transaction."""

        def read(session: Session) -> tuple[list[dict[str, Any]], list[str]]:
            visible, partial = [], []
            for source in session.scalars(
                select(SqlTaskBoardSource).where(
                    *self._scope(SqlTaskBoardSource, owner), SqlTaskBoardSource.source_id != ""
                )
            ):
                if sources is not None and source.source_id not in sources:
                    continue
                if is_shadow(source) and sources is None:
                    continue
                if source_pin(source)["phase"] == "staging":
                    partial.append(source.source_id)
                else:
                    visible.append(source.source_id)
            statement = select(SqlTaskBoardItem).where(
                *self._scope(SqlTaskBoardItem, owner), SqlTaskBoardItem.source_id.in_(visible)
            )
            if group is not None:
                statement = statement.where(SqlTaskBoardItem.group_id == group)
            if uid is not None:
                statement = statement.where(SqlTaskBoardItem.uid == uid)
            if progress is not None:
                statement = statement.where(SqlTaskBoardItem.progress.in_(progress))
            if closed_after is not None:
                statement = statement.where(SqlTaskBoardItem.closed_at >= closed_after)
            if changed_after is not None:
                statement = statement.where(SqlTaskBoardItem.changed_at >= changed_after)
            if refs is None:
                rows = list(session.scalars(statement))
            else:
                rows = []
                identities = sorted(refs)
                for offset in range(0, len(identities), 250):
                    rows.extend(
                        session.scalars(
                            statement.where(
                                or_(
                                    *(
                                        and_(
                                            SqlTaskBoardItem.source_id == source_id,
                                            SqlTaskBoardItem.uid == item_uid,
                                        )
                                        for source_id, item_uid in identities[
                                            offset : offset + 250
                                        ]
                                    )
                                )
                            )
                        )
                    )
            if _changed_at is not None:
                for row in rows:
                    _changed_at[f"{row.source_id}/{row.uid}"] = float(row.changed_at)
            return self._entries(session, owner, rows, history=False), sorted(partial)

        return self._read("read_committed_tasks", read)

    def native_create(
        self,
        owner: str,
        actor: str,
        fields: dict[str, Any],
        *,
        label: str | None = None,
        host: str | None = None,
        auto_watch: bool = False,
    ) -> dict[str, Any]:
        return self._native_write(
            owner,
            actor,
            None,
            "created",
            fields=fields,
            label=label,
            host=host,
            watch_reason="created" if auto_watch else None,
        )

    def native_patch(
        self,
        owner: str,
        actor: str,
        uid: str,
        fields: dict[str, Any],
        expected_sequence: int | None = None,
        *,
        label: str | None = None,
        host: str | None = None,
        auto_watch: bool = False,
    ) -> dict[str, Any]:
        return self._native_write(
            owner,
            actor,
            uid,
            "field",
            fields=fields,
            expected_sequence=expected_sequence,
            label=label,
            host=host,
            watch_reason="dispatched" if auto_watch else None,
        )

    def native_comment(
        self,
        owner: str,
        actor: str,
        uid: str,
        text: str,
        *,
        label: str | None = None,
        host: str | None = None,
        auto_watch: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ReportError("bad_value", "text", "Comment must contain 1–2000 characters")
        return self._native_write(
            owner,
            actor,
            uid,
            "comment",
            note=text,
            label=label,
            host=host,
            watch_reason="replied" if auto_watch else None,
        )

    def native_close(
        self,
        owner: str,
        actor: str,
        uid: str,
        disposition: str,
        reason: str | None = None,
        *,
        close_gate: str = "remind",
        expected_sequence: int | None = None,
        label: str | None = None,
        host: str | None = None,
        offer_acceptance: bool = False,
        delivery_summary: str | None = None,
        delivery_ref: str | None = None,
        auto_accept_days: int = 3,
    ) -> dict[str, Any]:
        if disposition not in {"done", "cancelled", "duplicate"}:
            raise ReportError("bad_value", "disposition", "Invalid disposition")
        if close_gate not in {"off", "remind", "block"}:
            raise ReportError("bad_value", "close_gate", "Invalid close gate")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 2000):
            raise ReportError("bad_value", "reason", "Reason exceeds the length limit")
        if offer_acceptance and disposition != "done":
            raise ReportError(
                "bad_value", "offer_acceptance", "Acceptance offer requires disposition=done"
            )
        return self._native_write(
            owner,
            actor,
            uid,
            "closed",
            disposition=disposition,
            note=reason,
            close_gate=close_gate,
            expected_sequence=expected_sequence,
            label=label,
            host=host,
            offer_acceptance=offer_acceptance,
            delivery_summary=delivery_summary,
            delivery_ref=delivery_ref,
            auto_accept_days=auto_accept_days,
        )

    def native_reopen(
        self,
        owner: str,
        actor: str,
        uid: str,
        *,
        label: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        return self._native_write(owner, actor, uid, "reopened", label=label, host=host)

    def native_rename_series(
        self,
        owner: str,
        actor: str,
        series_id: str,
        name: str,
        *,
        project: str | None = None,
        label: str | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        del host  # Reserved for parity with other native write entry points.
        if not isinstance(series_id, str) or not series_id.strip() or len(series_id) > 64:
            raise ReportError("bad_value", "series_id", "Series id is required")
        trimmed_name = validate_display_width(
            name,
            path="name",
            field_label="Series name",
            require_nonblank=True,
            enforce_width=True,
        )
        project_key = (project or "")[:72]

        def write(session: Session) -> dict[str, Any]:
            now = datetime.now(UTC).timestamp()
            source = self._source(session, owner, NATIVE_SOURCE, now)
            if source.last_write:
                now = max(now, utc_timestamp(source.last_write["time"]) + 0.000001)
            rows = list(
                session.scalars(
                    select(SqlTaskBoardItem)
                    .where(
                        *self._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                        SqlTaskBoardItem.project_key == project_key,
                        SqlTaskBoardItem.group_id == series_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if not rows:
                raise ReportError("not_found", "series_id", "Series not found", status=404)
            uids = [row.uid for row in rows]
            history_counts = {
                str(row_uid): int(cnt)
                for row_uid, cnt in session.execute(
                    select(SqlTaskBoardHistory.uid, func.count())
                    .where(
                        *self._scope(SqlTaskBoardHistory, owner),
                        SqlTaskBoardHistory.source_id == NATIVE_SOURCE,
                        SqlTaskBoardHistory.uid.in_(uids),
                    )
                    .group_by(SqlTaskBoardHistory.uid)
                ).all()
            }
            updated = 0
            old_names: set[str] = set()
            for row in rows:
                raw_group = row.body.get("omnigent.ai:group")
                existing_group = dict(raw_group) if isinstance(raw_group, dict) else {}
                old_name = existing_group.get("name")
                if isinstance(old_name, str) and old_name:
                    old_names.add(old_name)
                if existing_group.get("id") == series_id and old_name == trimmed_name:
                    continue
                now = max(now, row.changed_at + 0.000001)
                stamp = utc_text(now)
                row.sequence += 1
                next_group = {**existing_group, "id": series_id, "name": trimmed_name}
                row.body = {
                    **row.body,
                    "omnigent.ai:group": next_group,
                    "updated": stamp,
                    "sequence": row.sequence,
                }
                row.changed_at = row.source_updated = now
                if int(history_counts.get(row.uid, 0)) < self.limits.max_history_per_task:
                    entry_id = uuid.uuid4().hex
                    entry: dict[str, Any] = {
                        "id": entry_id,
                        "time": stamp,
                        "kind": "field",
                        "actor": actor,
                        "field": "omnigent.ai:group",
                        "to": trimmed_name,
                    }
                    if isinstance(old_name, str) and old_name:
                        entry["from"] = old_name
                    if label:
                        entry["label"] = label
                    session.add(
                        SqlTaskBoardHistory(
                            owner_id=owner,
                            source_id=NATIVE_SOURCE,
                            uid=row.uid,
                            entry_id=entry_id,
                            time=now,
                            kind="field",
                            entry=entry,
                        )
                    )
                updated += 1
            _set_series_alias(
                source,
                project_key,
                series_id,
                trimmed_name,
                old_names=tuple(old_names),
            )
            if updated:
                source.last_write = {
                    "time": utc_text(now),
                    **asdict(WriteOutcome(applied=updated)),
                }
            return {
                "project": project_key or None,
                "series_id": series_id,
                "name": trimmed_name,
                "updated": updated,
            }

        return self._run_fenced_write("rename_native_series", actor, write)

    def _run_fenced_write(self, operation: str, actor: str, write: Callable[[Session], _T]) -> _T:
        def fenced(session: Session) -> _T:
            if self.session_fence is None or not actor.startswith("session:"):
                return write(session)
            with self.session_fence(session, actor.removeprefix("session:")) as split:
                result = write(session)
                if split:
                    # The separate conversation row lock must outlast the task commit.
                    session.commit()
                return result

        return run_write_transaction(self._writes, operation, fenced)

    def _ensure_series_aliases_backfilled(
        self,
        session: Session,
        source: SqlTaskBoardSource,
        owner: str,
    ) -> dict[str, dict[str, str]]:
        """Initialize non-default series aliases once for legacy native sources."""
        raw_state = source.snapshot_state or {"native": True}
        raw_aliases = raw_state.get("series_aliases")
        if isinstance(raw_aliases, dict):
            return raw_aliases
        aliases: dict[str, dict[str, str]] = {}
        pairs = session.execute(
            select(SqlTaskBoardItem.project_key, SqlTaskBoardItem.group_id)
            .where(
                *self._scope(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                SqlTaskBoardItem.group_id != "",
            )
            .distinct()
        ).all()
        for proj_key, gid in pairs:
            name = self._lookup_native_series_name(session, owner, str(proj_key), str(gid))
            if name and str(gid) != _default_series_id(name):
                aliases.setdefault(str(proj_key), {})[name] = str(gid)
        state = dict(raw_state)
        state["series_aliases"] = aliases
        source.snapshot_state = state
        return aliases

    def _lookup_native_series_name(
        self,
        session: Session,
        owner: str,
        project_key: str,
        series_id: str,
    ) -> str | None:
        """Return the canonical current name for an existing (project, series_id), or None."""
        sample_body = session.scalar(
            select(SqlTaskBoardItem.body)
            .where(
                *self._scope(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                SqlTaskBoardItem.project_key == project_key,
                SqlTaskBoardItem.group_id == series_id,
            )
            .limit(1)
        )
        if not isinstance(sample_body, dict):
            return None
        raw_group = sample_body.get("omnigent.ai:group")
        sample_name = raw_group.get("name") if isinstance(raw_group, dict) else None
        return sample_name if isinstance(sample_name, str) and sample_name else None

    def _resolve_native_series(
        self,
        session: Session,
        source: SqlTaskBoardSource,
        owner: str,
        project_key: str,
        series_name: str,
    ) -> dict[str, str]:
        aliases = self._ensure_series_aliases_backfilled(session, source, owner)
        proj_aliases = aliases.get(project_key)
        if isinstance(proj_aliases, dict):
            alias_id = proj_aliases.get(series_name)
            if isinstance(alias_id, str) and alias_id:
                return {"id": alias_id, "name": series_name}
        candidate = _default_series_id(series_name)
        existing_name = self._lookup_native_series_name(session, owner, project_key, candidate)
        if existing_name is None or existing_name == series_name:
            return {"id": candidate, "name": series_name}
        slug = _series_slug(series_name)
        prefix = slug[:48] if slug else "series"
        series_id = f"{prefix}-{uuid.uuid4().hex[:6]}"
        _set_series_alias(source, project_key, series_id, series_name)
        return {"id": series_id, "name": series_name}

    def close_worked_by(
        self,
        owner: str,
        session_ids: set[str],
        archived_at: float,
        *,
        transaction: Session | None = None,
    ) -> int:
        """End open workedBy spans when their sessions archive."""
        norm_ids = {
            sid for raw in session_ids if raw and (sid := normalize_worked_by_session(raw))
        }
        if not norm_ids:
            return 0

        def write(session: Session) -> int:
            self._lock_owner(session, owner)
            source = session.get(
                SqlTaskBoardSource,
                (current_workspace_id(), owner, NATIVE_SOURCE),
                with_for_update=True,
                populate_existing=True,
            )
            if source is None or not (source.snapshot_state or {}).get("native"):
                return 0
            sorted_sids = sorted(norm_ids)
            candidate_uids: set[str] = set()
            for offset in range(0, len(sorted_sids), 500):
                chunk = sorted_sids[offset : offset + 500]
                lookup = select(SqlTaskBoardSessionTask.uid).where(
                    *self._scope(SqlTaskBoardSessionTask, owner),
                    SqlTaskBoardSessionTask.session_id.in_(chunk),
                    SqlTaskBoardSessionTask.source_id == NATIVE_SOURCE,
                )
                if session.get_bind().dialect.name == "mysql":
                    # Ancestor discovery may have opened a REPEATABLE READ snapshot
                    # before a concurrent writer released the session fence.
                    lookup = lookup.with_for_update()
                candidate_uids.update(session.scalars(lookup))
            if not candidate_uids:
                return 0
            sorted_uids = sorted(candidate_uids)
            rows: list[SqlTaskBoardItem] = []
            for offset in range(0, len(sorted_uids), 500):
                chunk = sorted_uids[offset : offset + 500]
                rows.extend(
                    session.scalars(
                        select(SqlTaskBoardItem)
                        .where(
                            *self._scope(SqlTaskBoardItem, owner),
                            SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                            SqlTaskBoardItem.uid.in_(chunk),
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
            count = 0
            now = datetime.now(UTC).timestamp()
            if source.last_write:
                now = max(now, utc_timestamp(source.last_write["time"]) + 0.000001)
            for row in rows:
                spans = [dict(span) for span in row.body.get("omnigent.ai:workedBy", [])]
                active = [
                    span
                    for span in spans
                    if normalize_worked_by_session(span["session"]) in norm_ids
                    and "to" not in span
                ]
                if not active:
                    continue
                now = max(now, row.changed_at + 0.000001)
                stamp = utc_text(now)
                for span in active:
                    end_stamp = _work_span_end(span["from"], archived_at)
                    span["to"] = end_stamp
                    sid = normalize_worked_by_session(span["session"])
                    if sid:
                        _upsert_session_task(
                            session,
                            owner,
                            sid,
                            NATIVE_SOURCE,
                            row.uid,
                            utc_timestamp(span["from"]),
                            utc_timestamp(end_stamp),
                        )
                updated_body = {
                    **row.body,
                    "updated": stamp,
                    "sequence": row.sequence + 1,
                }
                if len(spans) > MAX_WORKED_BY_SPANS:
                    existing_compacted = updated_body.get("omnigent.ai:workedByCompacted")
                    existing_count = (
                        existing_compacted
                        if type(existing_compacted) is int and existing_compacted > 0
                        else 0
                    )
                    spans, folded = compact_worked_by(spans, existing_compacted=existing_count)
                    if folded > 0:
                        updated_body["omnigent.ai:workedByCompacted"] = folded
                updated_body["omnigent.ai:workedBy"] = spans
                row.sequence += 1
                row.body = updated_body
                row.changed_at = row.source_updated = now
                history_count = len(
                    list(
                        session.scalars(
                            select(SqlTaskBoardHistory.entry_id)
                            .where(
                                *self._scope(SqlTaskBoardHistory, owner),
                                SqlTaskBoardHistory.source_id == NATIVE_SOURCE,
                                SqlTaskBoardHistory.uid == row.uid,
                            )
                            .limit(self.limits.max_history_per_task)
                            .with_for_update()
                        )
                    )
                )
                if history_count < self.limits.max_history_per_task:
                    entry_id = uuid.uuid4().hex
                    entry = {
                        "id": entry_id,
                        "time": stamp,
                        "kind": "field",
                        "actor": f"session:{active[0]['session']}",
                        "field": "omnigent.ai:workedBy",
                        "note": "Work span archived",
                    }
                    session.add(
                        SqlTaskBoardHistory(
                            owner_id=owner,
                            source_id=NATIVE_SOURCE,
                            uid=row.uid,
                            entry_id=entry_id,
                            time=now,
                            kind="field",
                            entry=entry,
                        )
                    )
                count += 1
            if count:
                source.last_write = {"time": utc_text(now), **asdict(WriteOutcome(applied=count))}
            return count

        if transaction is not None:
            return write(transaction)
        return run_write_transaction(self._writes, "close_native_work_spans", write)

    def _native_write(
        self,
        owner: str,
        actor: str,
        uid: str | None,
        kind: str,
        *,
        fields: dict[str, Any] | None = None,
        expected_sequence: int | None = None,
        note: str | None = None,
        disposition: str | None = None,
        close_gate: str = "remind",
        label: str | None = None,
        host: str | None = None,
        watch_reason: str | None = None,
        offer_acceptance: bool = False,
        delivery_summary: str | None = None,
        delivery_ref: str | None = None,
        auto_accept_days: int = 3,
    ) -> dict[str, Any]:
        changes = dict(fields or {})
        series_provided = "series" in changes
        raw_series = changes.pop("series", None) if series_provided else None
        if series_provided and ("group" in changes or "omnigent.ai:group" in changes):
            raise ReportError("bad_value", "series", "Specify either series or group, not both")
        for alias, key in (
            ("group", "omnigent.ai:group"),
            ("owner", "omnigent.ai:owner"),
            ("project", "omnigent.ai:project"),
            ("key", "omnigent.ai:key"),
            ("waiting", "omnigent.ai:waiting"),
            ("shelved_at", "omnigent.ai:shelvedAt"),
        ):
            if alias in changes:
                changes[key] = changes.pop(alias)
        ask_id_provided = "ask_id" in changes
        requested_ask_id = changes.pop("ask_id", None) if ask_id_provided else None
        if requested_ask_id is not None:
            if (
                not isinstance(requested_ask_id, str)
                or not requested_ask_id.strip()
                or len(requested_ask_id) > 128
            ):
                raise ReportError("bad_value", "ask_id", "Ask id must contain 1–128 characters")
            requested_ask_id = requested_ask_id.strip()
        shelved_provided = "shelved" in changes
        shelved_flag = changes.pop("shelved", None)
        if shelved_provided:
            if shelved_flag is not None and type(shelved_flag) is not bool:
                raise ReportError("bad_type", "shelved", "Expected a boolean or null")
            if "keywords" in changes:
                raise ReportError(
                    "bad_value", "shelved", "Specify either shelved or keywords, not both"
                )
        if "\x00" in actor:
            raise ReportError("bad_value", "actor", "Session identifier cannot contain NUL bytes")
        if changes.keys() - _NATIVE_FIELDS:
            raise ReportError("bad_value", "fields", "Unknown native task field")
        if "omnigent.ai:key" in changes and changes["omnigent.ai:key"] is not None:
            raw_key_val = changes["omnigent.ai:key"]
            if not isinstance(raw_key_val, str):
                raise ReportError("bad_type", "omnigent.ai:key", "Expected a key string")
            changes["omnigent.ai:key"] = validate_display_width(
                raw_key_val,
                path="omnigent.ai:key",
                field_label="Key",
                require_nonblank=True,
                enforce_width=True,
            )
        if "omnigent.ai:group" in changes and isinstance(changes["omnigent.ai:group"], dict):
            group_copy = dict(changes["omnigent.ai:group"])
            if "name" in group_copy and group_copy["name"] is not None:
                if not isinstance(group_copy["name"], str):
                    raise ReportError(
                        "bad_type", "omnigent.ai:group.name", "Expected a series name string"
                    )
                group_copy["name"] = validate_display_width(
                    group_copy["name"],
                    path="omnigent.ai:group.name",
                    field_label="Series name",
                    require_nonblank=True,
                    enforce_width=True,
                )
            changes["omnigent.ai:group"] = group_copy
        resolved_series_name: str | None = None
        if series_provided:
            if raw_series is None:
                changes["omnigent.ai:group"] = None
            elif isinstance(raw_series, str):
                resolved_series_name = validate_display_width(
                    raw_series,
                    path="omnigent.ai:group.name",
                    field_label="Series name",
                    require_nonblank=True,
                    enforce_width=True,
                )
            else:
                raise ReportError("bad_type", "series", "Expected a series name string")
        new_owner_val = changes.get("omnigent.ai:owner")
        if isinstance(new_owner_val, str) and "\x00" in new_owner_val:
            raise ReportError("bad_value", "owner", "Session identifier cannot contain NUL bytes")
        if "progress" in changes and (
            not isinstance(changes["progress"], str) or changes["progress"] not in OPEN_PROGRESS
        ):
            raise ReportError("bad_value", "progress", "Use the close action to close a task")

        def write(session: Session) -> dict[str, Any] | object:
            now = datetime.now(UTC).timestamp()
            source = self._source(session, owner, NATIVE_SOURCE, now)
            if source.last_write:
                now = max(now, utc_timestamp(source.last_write["time"]) + 0.000001)
            item_id = uid or _native_uid(now)
            item_scope = (
                *self._scope(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                SqlTaskBoardItem.uid == item_id,
            )
            row = session.scalar(select(SqlTaskBoardItem).where(*item_scope))
            creating = kind == "created"
            ws = current_workspace_id()
            if ask_id_provided and requested_ask_id is not None:
                if session.get(SqlTaskBoardAsk, (ws, owner, requested_ask_id)) is None:
                    raise ReportError("not_found", "ask_id", "Ask not found", status=404)
            native_item_count = 0
            old_digest_sha = ""
            if creating:
                raw_count = (source.snapshot_state or {}).get("item_count")
                if (
                    isinstance(raw_count, int)
                    and not isinstance(raw_count, bool)
                    and raw_count >= 0
                ):
                    native_item_count = raw_count
                else:
                    native_item_count = (
                        session.scalar(
                            select(func.count())
                            .select_from(SqlTaskBoardItem)
                            .where(
                                *self._scope(SqlTaskBoardItem, owner),
                                SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                            )
                        )
                        or 0
                    )
                    if native_item_count >= self.limits.max_entries:
                        # Persist backfilled quota count so repeated rejected creates stay O(1).
                        state = dict(source.snapshot_state or {"native": True})
                        state["item_count"] = native_item_count
                        source.snapshot_state = state
                        return _QUOTA_EXCEEDED
                if native_item_count >= self.limits.max_entries:
                    raise ReportError("item_limit", "", "Native task limit reached", status=409)
                body: dict[str, Any] = {
                    "@type": "Task",
                    "uid": item_id,
                    "created": utc_text(now),
                    "sequence": 0,
                    "progress": "needs-action",
                }
                row = SqlTaskBoardItem(owner_id=owner, source_id=NATIVE_SOURCE, uid=item_id)
            else:
                if row is None:
                    raise ReportError("not_found", "uid", "Task not found", status=404)
                if kind == "closed":
                    target_progress = "completed" if disposition == "done" else "cancelled"
                    target_resolution = None if disposition == "done" else disposition
                    if (
                        row.body.get("progress") == target_progress
                        and row.body.get("omnigent.ai:resolution") == target_resolution
                    ):
                        entry_payload = self._entries(session, owner, [row], history=True)[0]
                        if disposition == "done" and offer_acceptance:
                            close_offer_id = native_close_offer_id(
                                item_id, _native_close_marker(row)
                            )
                            existing_offer = session.get(
                                SqlTaskBoardAcceptanceOffer,
                                (ws, owner, NATIVE_SOURCE, close_offer_id),
                                with_for_update=True,
                                populate_existing=True,
                            )
                            if existing_offer is not None:
                                if existing_offer.uid != item_id:
                                    raise ReportError(
                                        "bad_value",
                                        "offer_id",
                                        "Offer conflicts with another task",
                                        status=422,
                                    )
                                entry_payload["acceptance_offer"] = serialize_offer(existing_offer)
                            else:
                                confirmed_ask_id = session.scalar(
                                    select(SqlTaskBoardAskLink.ask_id).where(
                                        SqlTaskBoardAskLink.workspace_id == ws,
                                        SqlTaskBoardAskLink.owner_id == owner,
                                        SqlTaskBoardAskLink.source_id == NATIVE_SOURCE,
                                        SqlTaskBoardAskLink.uid == item_id,
                                        SqlTaskBoardAskLink.link_state == "confirmed",
                                    )
                                )
                                offer_row = create_acceptance_offer_in_tx(
                                    session,
                                    ws,
                                    owner,
                                    source_id=NATIVE_SOURCE,
                                    ask_id=confirmed_ask_id,
                                    uid=item_id,
                                    project_key=row.project_key,
                                    delivery_summary=delivery_summary,
                                    delivery_ref=delivery_ref,
                                    offer_id=close_offer_id,
                                    auto_accept_days=auto_accept_days,
                                    now=now,
                                    supersede_pending=True,
                                    allow_reserved_prefix=True,
                                )
                                entry_payload["acceptance_offer"] = serialize_offer(offer_row)
                        return entry_payload
                if expected_sequence is not None and row.sequence != expected_sequence:
                    raise ReportError(
                        "sequence_conflict", "expected_sequence", "Task changed", status=409
                    )
                old_digest_sha = compute_item_digest_sha(row.body)
                now = max(now, row.changed_at + 0.000001)
                body = dict(row.body)
                body.pop(WORKED_BY_DIGEST_KEY, None)
                body["sequence"] = row.sequence + 1
                history_count = (
                    session.scalar(
                        select(func.count())
                        .select_from(SqlTaskBoardHistory)
                        .where(
                            *self._scope(SqlTaskBoardHistory, owner),
                            SqlTaskBoardHistory.source_id == NATIVE_SOURCE,
                            SqlTaskBoardHistory.uid == item_id,
                        )
                    )
                    or 0
                )
                if history_count >= self.limits.max_history_per_task:
                    raise ReportError(
                        "history_limit", "", "Task history limit reached", status=409
                    )

            ref = f"{NATIVE_SOURCE}/{item_id}"
            attention = session.get(SqlTaskBoardAttention, (current_workspace_id(), owner, ref))
            previous_owner = body.get("omnigent.ai:owner")
            previous_progress = body["progress"]
            if "omnigent.ai:project" in changes:
                target_project_key = (
                    changes["omnigent.ai:project"][:72]
                    if isinstance(changes["omnigent.ai:project"], str)
                    and changes["omnigent.ai:project"]
                    else ""
                )
            else:
                target_project_key = "" if creating else (row.project_key or "")
            if resolved_series_name is not None:
                changes["omnigent.ai:group"] = self._resolve_native_series(
                    session, source, owner, target_project_key, resolved_series_name
                )
            elif isinstance(changes.get("omnigent.ai:group"), dict):
                group_val = dict(changes["omnigent.ai:group"])
                raw_gid = group_val.get("id")
                if isinstance(raw_gid, str) and raw_gid:
                    # Resolve existing series IDs under the lock so stale forms cannot undo rename.
                    lookup_project = target_project_key or (
                        raw_gid[:72] if creating and "omnigent.ai:project" not in changes else ""
                    )
                    canonical = self._lookup_native_series_name(
                        session, owner, lookup_project, raw_gid
                    )
                    if canonical is not None:
                        group_val["name"] = canonical
                        changes["omnigent.ai:group"] = group_val
            elif not creating and "omnigent.ai:project" in changes and not series_provided:
                # Reconcile retained series membership with destination project on project move.
                retained_group = body.get("omnigent.ai:group")
                if isinstance(retained_group, dict):
                    retained_gid = retained_group.get("id")
                    if isinstance(retained_gid, str) and retained_gid:
                        canonical = self._lookup_native_series_name(
                            session, owner, target_project_key, retained_gid
                        )
                        if canonical is not None and retained_group.get("name") != canonical:
                            body["omnigent.ai:group"] = {**retained_group, "name": canonical}
            for key, value in changes.items():
                if value is None:
                    body.pop(key, None)
                else:
                    body[key] = value
            if shelved_provided:
                keywords_map = dict(body.get("keywords") or {})
                if shelved_flag:
                    keywords_map["shelved"] = True
                else:
                    keywords_map.pop("shelved", None)
                if keywords_map:
                    body["keywords"] = keywords_map
                else:
                    body.pop("keywords", None)
            if not isinstance(body.get("title"), str) or not body["title"].strip():
                raise ReportError("bad_value", "title", "Task title is required")
            close_checklist: list[dict[str, Any]] | None = None
            if kind == "closed":
                unticked = attention is not None and any(
                    not line.get("done") for line in attention.checklist
                )
                if unticked and (
                    close_gate == "block" or (close_gate == "remind" and not (note or "").strip())
                ):
                    raise ReportError(
                        "checklist_incomplete",
                        "checklist" if close_gate == "block" else "reason",
                        "Checklist has unticked lines",
                        status=409,
                    )
                if unticked and close_gate == "remind":
                    session.add(
                        SqlTaskBoardAttentionEvent(
                            owner_id=owner,
                            ref=ref,
                            event_id=uuid.uuid4().hex,
                            time=now,
                            actor=actor,
                            kind="close_reason",
                            payload={"reason": note},
                        )
                    )
                close_checklist = [
                    {
                        "id": line.get("id"),
                        "text": line["text"],
                        "done": bool(line.get("done")),
                        "state": "done" if line.get("done") else "open",
                        "actor": line.get("actor"),
                        "at": line.get("at"),
                        "evidence": line.get("evidence"),
                    }
                    for line in (attention.checklist if attention is not None else [])
                    if isinstance(line, dict) and isinstance(line.get("text"), str)
                ]
                body["progress"] = "completed" if disposition == "done" else "cancelled"
                if disposition == "done":
                    body.pop("omnigent.ai:resolution", None)
                else:
                    assert disposition is not None
                    body["omnigent.ai:resolution"] = disposition
            elif kind == "reopened":
                body["progress"] = "in-process"
                body.pop("omnigent.ai:resolution", None)
            elif previous_progress not in OPEN_PROGRESS and "progress" in changes:
                raise ReportError("bad_value", "progress", "Use reopen to reopen a closed task")

            stamp = utc_text(now)
            body["updated"] = stamp
            if body.get("progress") != previous_progress:
                body["progressUpdated"] = stamp
            touched_sessions: dict[str, tuple[float, float]] = {}
            if previous_owner != body.get("omnigent.ai:owner") or actor.startswith("session:"):
                spans = [dict(span) for span in body.get("omnigent.ai:workedBy", [])]
                if previous_owner != body.get("omnigent.ai:owner"):
                    for span in spans:
                        if previous_owner == f"session:{span['session']}" and "to" not in span:
                            span["to"] = stamp
                            sid = normalize_worked_by_session(span["session"])
                            if sid:
                                start_ts = utc_timestamp(span["from"])
                                prev = touched_sessions.get(sid)
                                touched_sessions[sid] = (
                                    (min(prev[0], start_ts), max(prev[1], now))
                                    if prev
                                    else (start_ts, max(start_ts, now))
                                )
                if actor.startswith("session:") and not (
                    previous_owner == actor and previous_owner != body.get("omnigent.ai:owner")
                ):
                    actor_session = actor.removeprefix("session:")
                    if not any(
                        span["session"] == actor_session and "to" not in span for span in spans
                    ):
                        span = {"session": actor_session, "from": stamp}
                        if label:
                            span["agent"] = label
                        if host:
                            span["host"] = host
                        spans.append(span)
                        sid = normalize_worked_by_session(actor_session)
                        if sid:
                            prev = touched_sessions.get(sid)
                            touched_sessions[sid] = (
                                (min(prev[0], now), max(prev[1], now)) if prev else (now, now)
                            )
                if spans:
                    if len(spans) > MAX_WORKED_BY_SPANS:
                        existing_compacted = body.get("omnigent.ai:workedByCompacted")
                        existing_count = (
                            existing_compacted
                            if type(existing_compacted) is int and existing_compacted > 0
                            else 0
                        )
                        spans, folded = compact_worked_by(spans, existing_compacted=existing_count)
                        if folded > 0:
                            body["omnigent.ai:workedByCompacted"] = folded
                    body["omnigent.ai:workedBy"] = spans
            validate_native_task(
                body,
                check_planned_range=creating
                or bool({"start", "due", "timeZone"} & changes.keys()),
                check_key_width=creating or "omnigent.ai:key" in changes,
                check_group_name_width=creating
                or series_provided
                or "omnigent.ai:group" in changes,
            )
            before_state = None if creating else _counter_state(row, visible=True)
            before_open = None if creating else _open_scope(row)
            before_label = None if creating else _group_label(row.body)
            progress = task_progress(body)
            row.body, row.progress = body, progress
            row.sequence, row.source_updated, row.changed_at = body["sequence"], now, now
            row.group_id = body.get("omnigent.ai:group", {}).get("id", "")
            explicit_project = body.get("omnigent.ai:project")
            if isinstance(explicit_project, str) and explicit_project:
                row.project_key = explicit_project[:72]
            elif "omnigent.ai:project" in changes:
                row.project_key = ""
            elif creating and not series_provided:
                # Direct store native_create callers without explicit project use legacy group.id.
                row.project_key = row.group_id[:72]
            elif creating:
                row.project_key = ""
            raw_group = body.get("omnigent.ai:group")
            if (
                isinstance(raw_group, dict)
                and isinstance(raw_group.get("name"), str)
                and (
                    series_provided
                    or "omnigent.ai:group" in changes
                    or "omnigent.ai:project" in changes
                )
            ):
                _set_series_alias(source, row.project_key, row.group_id, raw_group["name"])
            raw_key = body.get("omnigent.ai:key")
            row.key_text = raw_key[:64] if isinstance(raw_key, str) else ""
            native_labels: set[tuple[str, str]] = set()
            native_item_labels = _set_search_fields(row, body, native_labels)
            _record_work_labels(session, owner, native_labels)
            native_compacted = body.get("omnigent.ai:workedByCompacted")
            _sync_item_work_labels(
                session,
                owner,
                NATIVE_SOURCE,
                {
                    item_id: (
                        native_item_labels,
                        type(native_compacted) is int and native_compacted > 0,
                    )
                },
                set() if creating else {item_id},
            )
            if progress in OPEN_PROGRESS:
                row.closed_at = None
                row.closed_seen_at = None
            else:
                if body.get("progress") != previous_progress or row.closed_at is None:
                    row.closed_at = now
                row.closed_seen_at = row.closed_seen_at or now
            row.closed_key = (
                None
                if progress in OPEN_PROGRESS
                else (row.closed_at if row.closed_at is not None else row.closed_seen_at)
            )
            row.planned_key = (
                planned_timestamp(body)
                if (progress in OPEN_PROGRESS and row.gone_at is None)
                else None
            )
            if creating:
                session.add(row)
                next_state = dict(source.snapshot_state or {"native": True})
                next_state["item_count"] = native_item_count + 1
                source.snapshot_state = next_state
            for sid, (first_at, last_at) in touched_sessions.items():
                _upsert_session_task(
                    session, owner, sid, NATIVE_SOURCE, item_id, first_at, last_at
                )
            after_state = _counter_state(row, visible=True)
            scope_deltas: dict[tuple[str, str], int] = {}
            hour_deltas: dict[tuple[str, int], list[int]] = {}
            project_deltas: dict[str, _ProjectDelta] = {}
            _record_counter_delta(
                scope_deltas, hour_deltas, project_deltas, before_state, after_state
            )
            _apply_counter_deltas(session, owner, scope_deltas, hour_deltas, project_deltas)
            sync_item_files(session, owner, [row])
            native_opened: set[tuple[str, str]] = set()
            native_closed: set[tuple[str, str]] = set()
            native_group_labels: dict[tuple[str, str], str] = {}
            _record_follow_scope_change(
                native_opened,
                native_closed,
                native_group_labels,
                before_open,
                _open_scope(row),
                _group_label(row.body) or before_label,
            )
            reconcile_follows_after_write(
                session,
                owner,
                opened_scopes=native_opened,
                closed_scopes=native_closed,
                now=now,
                actor=actor,
                group_labels=native_group_labels,
            )
            entry_id = uuid.uuid4().hex
            entry: dict[str, Any] = {"id": entry_id, "kind": kind, "time": stamp, "actor": actor}
            if label:
                entry["label"] = label
            if note:
                entry["note"] = note
            if close_checklist is not None:
                entry["checklist"] = close_checklist
            session.add(
                SqlTaskBoardHistory(
                    owner_id=owner,
                    source_id=NATIVE_SOURCE,
                    uid=item_id,
                    entry_id=entry_id,
                    time=now,
                    kind=kind,
                    entry=entry,
                )
            )
            if watch_reason and (
                watch_reason != "dispatched"
                or (
                    previous_owner != body.get("omnigent.ai:owner")
                    and body.get("omnigent.ai:owner", "").startswith("session:")
                )
            ):
                if attention is None:
                    attention = SqlTaskBoardAttention(owner_id=owner, ref=ref, updated_at=now)
                    session.add(attention)
                if not attention.watch:
                    attention.watch, attention.watch_reason, attention.updated_at = (
                        True,
                        watch_reason,
                        now,
                    )
                    session.add(
                        SqlTaskBoardAttentionEvent(
                            owner_id=owner,
                            ref=ref,
                            event_id=uuid.uuid4().hex,
                            time=now,
                            actor=actor,
                            kind="watch",
                            payload={"watch": True, "watch_reason": watch_reason},
                        )
                    )
            source.last_write = {"time": stamp, **asdict(WriteOutcome(applied=1, history_added=1))}
            session.flush()
            if ask_id_provided:
                if requested_ask_id is not None:
                    bind_confirmed_link_in_tx(
                        session,
                        ws,
                        owner,
                        requested_ask_id,
                        NATIVE_SOURCE,
                        item_id,
                        link_origin="native",
                        user_locked=False,
                        now=now,
                        force_override=True,
                    )
                elif not creating:
                    session.execute(
                        delete(SqlTaskBoardAskLink).where(
                            SqlTaskBoardAskLink.workspace_id == ws,
                            SqlTaskBoardAskLink.owner_id == owner,
                            SqlTaskBoardAskLink.source_id == NATIVE_SOURCE,
                            SqlTaskBoardAskLink.uid == item_id,
                            SqlTaskBoardAskLink.link_state == "confirmed",
                        )
                    )
            elif "omnigent.ai:ask" in body and (creating or "omnigent.ai:ask" in changes):
                sync_item_ask_and_offer_from_body_in_tx(
                    session,
                    ws,
                    owner,
                    row,
                    auto_accept_days=auto_accept_days,
                    now=now,
                    mark_dirty=False,
                )

            new_digest_sha = compute_item_digest_sha(row.body)
            if (
                creating
                or kind in ("closed", "reopened", "comment")
                or ask_id_provided
                or old_digest_sha != new_digest_sha
            ):
                bump_item_asks_in_tx(session, ws, owner, NATIVE_SOURCE, item_id, now)
                mark_project_dirty_in_tx(session, ws, owner, row.project_key, now)

            offer_payload: dict[str, Any] | None = None
            if kind == "closed" and disposition == "done" and offer_acceptance:
                confirmed_ask_id = session.scalar(
                    select(SqlTaskBoardAskLink.ask_id).where(
                        SqlTaskBoardAskLink.workspace_id == ws,
                        SqlTaskBoardAskLink.owner_id == owner,
                        SqlTaskBoardAskLink.source_id == NATIVE_SOURCE,
                        SqlTaskBoardAskLink.uid == item_id,
                        SqlTaskBoardAskLink.link_state == "confirmed",
                    )
                )
                offer_row = create_acceptance_offer_in_tx(
                    session,
                    ws,
                    owner,
                    source_id=NATIVE_SOURCE,
                    ask_id=confirmed_ask_id,
                    uid=item_id,
                    project_key=row.project_key,
                    delivery_summary=delivery_summary,
                    delivery_ref=delivery_ref,
                    offer_id=native_close_offer_id(item_id, _native_close_marker(row)),
                    auto_accept_days=auto_accept_days,
                    now=now,
                    supersede_pending=True,
                    allow_reserved_prefix=True,
                )
                offer_payload = serialize_offer(offer_row)

            session.flush()
            result_entry = self._entries(session, owner, [row], history=True)[0]
            if offer_payload is not None:
                result_entry["acceptance_offer"] = offer_payload
            return result_entry

        result = self._run_fenced_write("write_native_task", actor, write)
        if result is _QUOTA_EXCEEDED:
            raise ReportError("item_limit", "", "Native task limit reached", status=409)
        assert isinstance(result, dict)
        return result

    def list_items(self, owner: str, query: ItemQuery) -> tuple[list[dict[str, Any]], str | None]:
        changes = query.changed_after is not None
        if query.order not in {"default", "closed", "scope"}:
            raise ReportError("bad_value", "order", "Expected default, closed, or scope")
        if query.order == "closed" and changes:
            raise ReportError(
                "bad_value", "order", "order=closed cannot be combined with changed_after"
            )
        if query.order == "scope":
            if changes:
                raise ReportError(
                    "bad_value", "order", "order=scope cannot be combined with changed_after"
                )
            if query.project is None:
                raise ReportError("bad_value", "order", "order=scope requires project")
            if query.state != "open":
                raise ReportError("bad_value", "order", "order=scope requires state=open")
        cursor_kind = (
            "changes"
            if changes
            else (
                "closed"
                if query.order == "closed"
                else ("scope" if query.order == "scope" else "items")
            )
        )
        fingerprint, cursor = _read_cursor(owner, cursor_kind, query)
        through = cursor.get(
            "through",
            utc_text(
                query.read_at if query.read_at is not None else datetime.now(UTC).timestamp()
            ),
        )

        def read(session: Session) -> tuple[list[dict[str, Any]], str | None]:
            if query.order == "closed" and query.state == "open":
                return [], None
            pins = guard_sources(
                session,
                owner,
                query.source,
                snapshot=query.snapshot,
                source_generation=query.source_generation,
                cursor_pins=cursor.get("pins"),
                changed_after=query.changed_after,
            )
            statement = select(SqlTaskBoardItem).where(
                *self._scope(SqlTaskBoardItem, owner),
            )
            if query.source is not None:
                statement = statement.where(SqlTaskBoardItem.source_id == query.source)
            elif not pins:
                return [], None
            else:
                statement = statement.where(SqlTaskBoardItem.source_id.in_(pins))
            visible_since: dict[str, float] = {}
            if query.source is None and changes and pins:
                visible_since = {
                    src_id: float(vs)
                    for src_id, vs in session.execute(
                        select(
                            SqlTaskBoardSource.source_id,
                            SqlTaskBoardSource.snapshot_state["visible_since"].as_float(),
                        ).where(
                            *self._scope(SqlTaskBoardSource, owner),
                            SqlTaskBoardSource.source_id != "",
                            SqlTaskBoardSource.snapshot_state["visible_since"]
                            .as_float()
                            .is_not(None),
                        )
                    )
                    if src_id in pins and vs is not None
                }
            effective_changed_at: Any = SqlTaskBoardItem.changed_at
            if visible_since:
                visible_subq = (
                    select(SqlTaskBoardSource.snapshot_state["visible_since"].as_float())
                    .where(
                        SqlTaskBoardSource.workspace_id == SqlTaskBoardItem.workspace_id,
                        SqlTaskBoardSource.owner_id == SqlTaskBoardItem.owner_id,
                        SqlTaskBoardSource.source_id == SqlTaskBoardItem.source_id,
                    )
                    .scalar_subquery()
                )
                effective_changed_at = case(
                    (visible_subq > SqlTaskBoardItem.changed_at, visible_subq),
                    else_=SqlTaskBoardItem.changed_at,
                )
            legacy_ids = [key for key, pin in pins.items() if pin["phase"] == "legacy"]
            if legacy_ids:
                statement = statement.where(
                    or_(
                        SqlTaskBoardItem.source_id.not_in(legacy_ids),
                        effective_changed_at <= utc_timestamp(through),
                    )
                )
            if query.project is not None:
                statement = statement.where(SqlTaskBoardItem.project_key == query.project)
            if query.group is not None:
                if query.project is not None:
                    statement = statement.where(SqlTaskBoardItem.group_id == query.group)
                else:
                    statement = statement.where(
                        or_(
                            SqlTaskBoardItem.group_id == query.group,
                            and_(
                                SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                                SqlTaskBoardItem.project_key == query.group,
                            ),
                        )
                    )
            if not query.include_gone and not changes:
                statement = statement.where(SqlTaskBoardItem.gone_at.is_(None))
            if query.changed_after is not None:
                bound = utc_timestamp(query.changed_after)
                # A float timestamp cannot represent fractions finer than microseconds.
                inclusive = utc_sort_key(utc_text(bound)) >= utc_sort_key(query.changed_after)
                statement = statement.where(
                    effective_changed_at >= bound if inclusive else effective_changed_at > bound
                )
            if query.planned_before is not None:
                planned_bound = utc_timestamp(query.planned_before)
                statement = statement.where(
                    SqlTaskBoardItem.planned_key.is_not(None),
                    SqlTaskBoardItem.planned_key <= planned_bound,
                )
            if query.state != "all":
                is_open = SqlTaskBoardItem.progress.in_(OPEN_PROGRESS)
                statement = statement.where(is_open if query.state == "open" else ~is_open)
            if query.order == "scope" and query.state == "open":
                closed_mark = aliased(SqlTaskBoardAttention)
                # SqlTaskBoardAttention stores item refs as "<source_id>/<uid>" (never native).
                statement = statement.where(
                    ~select(closed_mark.ref)
                    .where(
                        *self._scope(closed_mark, owner),
                        closed_mark.board_mark == "closed",
                        SqlTaskBoardItem.source_id != NATIVE_SOURCE,
                        closed_mark.ref
                        == SqlTaskBoardItem.source_id.concat("/").concat(SqlTaskBoardItem.uid),
                        or_(
                            closed_mark.board_mark_source_updated.is_(None),
                            SqlTaskBoardItem.changed_at
                            <= closed_mark.board_mark_source_updated + 1e-6,
                        ),
                    )
                    .exists()
                )
            if query.order == "closed":
                statement = statement.where(
                    ~SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                    SqlTaskBoardItem.closed_key.is_not(None),
                )
            elif query.order == "scope":
                statement = statement.where(SqlTaskBoardItem.closed_key.is_(None))
            precise_closed = func.replace(
                SqlTaskBoardItem.body["progressUpdated"].as_string(), "Z", ""
            )
            for bound, lower in ((query.closed_after, True), (query.closed_before, False)):
                if bound is not None:
                    bound_ts = utc_timestamp(bound)
                    sargable = (
                        SqlTaskBoardItem.closed_key >= bound_ts - 1e-3
                        if lower
                        else SqlTaskBoardItem.closed_key <= bound_ts + 1e-3
                    )
                    numeric = (
                        SqlTaskBoardItem.closed_key >= bound_ts
                        if lower
                        else SqlTaskBoardItem.closed_key < bound_ts
                    )
                    exact = (
                        precise_closed >= utc_sort_key(bound)
                        if lower
                        else precise_closed < utc_sort_key(bound)
                    )
                    statement = statement.where(
                        ~SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                        SqlTaskBoardItem.closed_key.is_not(None),
                        sargable,
                        or_(
                            and_(precise_closed.is_not(None), exact),
                            and_(precise_closed.is_(None), numeric),
                        ),
                    )
            if query.order == "closed":
                keys: tuple[Any, ...] = (
                    SqlTaskBoardItem.closed_key,
                    SqlTaskBoardItem.uid,
                    SqlTaskBoardItem.source_id,
                )
                if cursor:
                    c_closed = float(cursor["position"][0])
                    c_values = [c_closed, cursor["position"][1], cursor["position"][2]]
                    statement = statement.where(
                        SqlTaskBoardItem.closed_key <= c_closed,
                        _keyset(keys, c_values, descending=True),
                    )
                order_exprs = tuple(key.desc() for key in keys)
            elif query.order == "scope":
                keys = (
                    SqlTaskBoardItem.uid,
                    SqlTaskBoardItem.source_id,
                )
                if cursor:
                    c_uid = cursor["position"][0]
                    statement = statement.where(
                        SqlTaskBoardItem.uid >= c_uid,
                        _keyset(keys, list(cursor["position"])),
                    )
                order_exprs = keys
            else:
                created = func.coalesce(
                    func.replace(SqlTaskBoardItem.body["created"].as_string(), "Z", ""), ""
                )
                keys = (
                    (effective_changed_at, SqlTaskBoardItem.source_id, SqlTaskBoardItem.uid)
                    if changes
                    else (
                        SqlTaskBoardItem.source_id,
                        SqlTaskBoardItem.group_id,
                        created,
                        SqlTaskBoardItem.uid,
                    )
                )
                if cursor:
                    values: list[Any] = list(cursor["position"])
                    if changes:
                        values[0] = utc_timestamp(values[0] + "Z")
                    statement = statement.where(_keyset(keys, values))
                order_exprs = keys
            rows = list(session.scalars(statement.order_by(*order_exprs).limit(query.limit + 1)))
            page = rows[: query.limit]

            def position(row: SqlTaskBoardItem) -> tuple[str, ...]:
                if changes:
                    changed_at = max(
                        row.changed_at, visible_since.get(row.source_id, row.changed_at)
                    )
                    return utc_sort_key(utc_text(changed_at)), row.source_id, row.uid
                if query.order == "closed":
                    assert row.closed_key is not None
                    return repr(row.closed_key), row.uid, row.source_id
                if query.order == "scope":
                    return row.uid, row.source_id
                return (
                    row.source_id,
                    row.group_id,
                    utc_sort_key(row.body.get("created", "")),
                    row.uid,
                )

            entries = self._entries(session, owner, page, history=query.include_history)
            next_cursor = None
            if len(rows) > query.limit:
                next_cursor = _next_cursor(
                    fingerprint, position(page[-1]), through=through, pins=digest(pins)
                )
            return entries, next_cursor

        return self._read("read_tasks", read)

    def list_tasks_by_session(
        self, owner: str, query: SessionTaskQuery
    ) -> tuple[list[dict[str, Any]], str | None]:
        """List visible tasks touched by one session, ordered newest-activity first."""
        norm_session = normalize_worked_by_session(query.session)
        if not norm_session:
            raise ReportError("bad_value", "session", "Invalid session id")
        norm_query = SessionTaskQuery(
            session=norm_session,
            include_gone=query.include_gone,
            cursor=query.cursor,
            limit=query.limit,
        )
        fingerprint, cursor = _read_cursor(owner, "session_tasks", norm_query)

        def read(session: Session) -> tuple[list[dict[str, Any]], str | None]:
            visible_sources = [
                src.source_id
                for src in session.scalars(
                    select(SqlTaskBoardSource).where(
                        *self._scope(SqlTaskBoardSource, owner),
                        SqlTaskBoardSource.source_id != "",
                    )
                )
                if not is_shadow(src) and source_pin(src)["phase"] != "staging"
            ]
            if not visible_sources:
                return [], None
            statement = (
                select(
                    SqlTaskBoardSessionTask.first_at,
                    SqlTaskBoardSessionTask.last_at,
                    SqlTaskBoardItem,
                )
                .join(
                    SqlTaskBoardItem,
                    and_(
                        SqlTaskBoardItem.workspace_id == SqlTaskBoardSessionTask.workspace_id,
                        SqlTaskBoardItem.owner_id == SqlTaskBoardSessionTask.owner_id,
                        SqlTaskBoardItem.source_id == SqlTaskBoardSessionTask.source_id,
                        SqlTaskBoardItem.uid == SqlTaskBoardSessionTask.uid,
                    ),
                )
                .where(
                    *self._scope(SqlTaskBoardSessionTask, owner),
                    SqlTaskBoardSessionTask.session_id == norm_session,
                    SqlTaskBoardSessionTask.source_id.in_(visible_sources),
                )
            )
            if not norm_query.include_gone:
                statement = statement.where(SqlTaskBoardItem.gone_at.is_(None))
            keys = (
                SqlTaskBoardSessionTask.last_at,
                SqlTaskBoardSessionTask.source_id,
                SqlTaskBoardSessionTask.uid,
            )
            if cursor:
                c_last = float(cursor["position"][0])
                c_source = cursor["position"][1]
                c_uid = cursor["position"][2]
                if session.get_bind().dialect.name == "mysql":
                    statement = statement.with_hint(
                        SqlTaskBoardSessionTask,
                        "USE INDEX (ix_task_board_session_tasks_session_last)",
                        "mysql",
                    ).where(_keyset(keys, (c_last, c_source, c_uid), descending=True))
                else:
                    statement = statement.where(tuple_(*keys) < (c_last, c_source, c_uid))
            elif session.get_bind().dialect.name == "mysql":
                statement = statement.with_hint(
                    SqlTaskBoardSessionTask,
                    "USE INDEX (ix_task_board_session_tasks_session_last)",
                    "mysql",
                )
            rows = list(
                session.execute(
                    statement.order_by(*(key.desc() for key in keys)).limit(norm_query.limit + 1)
                ).all()
            )
            page = rows[: norm_query.limit]
            if not page:
                return [], None
            entries = self._entries(session, owner, [row[2] for row in page], history=False)
            for entry, (first_at, last_at, _item) in zip(entries, page, strict=True):
                entry["omnigent.ai:sessionWork"] = {
                    "firstAt": utc_text(float(first_at)),
                    "lastAt": utc_text(float(last_at)),
                }
            next_cursor = None
            if len(rows) > norm_query.limit:
                last_row = page[-1]
                next_cursor = _next_cursor(
                    fingerprint,
                    (repr(float(last_row[1])), last_row[2].source_id, last_row[2].uid),
                )
            return entries, next_cursor

        return self._read("read_tasks_by_session", read)

    def latest_open_task_by_session(
        self, owner: str, session_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Read the newest visible open task for each session on a stopped page."""
        if not session_ids:
            return {}

        def read(session: Session) -> dict[str, dict[str, Any]]:
            visible_sources = [
                source.source_id
                for source in session.scalars(
                    select(SqlTaskBoardSource).where(*self._scope(SqlTaskBoardSource, owner))
                )
                if source.source_id
                and not is_shadow(source)
                and source_pin(source)["phase"] != "staging"
            ]
            if not visible_sources:
                return {}
            link, item = SqlTaskBoardSessionTask, SqlTaskBoardItem
            candidates = []
            for sid in session_ids:
                latest = (
                    select(link.session_id, item.source_id, item.uid, item.key_text, item.body)
                    .join(
                        item,
                        and_(
                            item.workspace_id == link.workspace_id,
                            item.owner_id == link.owner_id,
                            item.source_id == link.source_id,
                            item.uid == link.uid,
                        ),
                    )
                    .where(
                        *self._scope(link, owner),
                        link.session_id == sid,
                        link.source_id.in_(visible_sources),
                        item.gone_at.is_(None),
                        item.closed_key.is_(None),
                    )
                    .order_by(link.last_at.desc(), link.source_id.desc(), link.uid.desc())
                    .limit(1)
                    .subquery()
                )
                candidates.append(select(latest))
            output = {}
            for sid, source, uid, key, body in session.execute(union_all(*candidates)):
                waiting = body.get("omnigent.ai:waiting")
                waiting = (
                    waiting if isinstance(waiting, dict) and waiting.get("on") == "user" else {}
                )
                output[sid] = {
                    "source": source,
                    "uid": uid,
                    "key": key,
                    "title": body.get("title") or uid,
                    "waitingNote": waiting.get("note"),
                    "waitingSince": waiting.get("since"),
                }
            return output

        return self._read("latest_open_task_by_session", read)

    @staticmethod
    def _closed_time(row: SqlTaskBoardItem) -> str | None:
        if row.progress in OPEN_PROGRESS:
            return None
        if "progressUpdated" in row.body:
            return row.body["progressUpdated"]
        return utc_text(row.closed_seen_at) if row.closed_seen_at is not None else None

    def _entries(
        self,
        session: Session,
        owner: str,
        rows: list[SqlTaskBoardItem],
        *,
        history: bool,
        relation_states: bool = False,
    ) -> list[dict[str, Any]]:
        histories: dict[tuple[str, str], list[dict[str, Any]]] = {}
        identities = {(row.source_id, row.uid) for row in rows}
        if history and identities:
            identity_list = sorted(identities)
            for offset in range(0, len(identity_list), 250):
                for entry in session.scalars(
                    select(SqlTaskBoardHistory).where(
                        *self._scope(SqlTaskBoardHistory, owner),
                        or_(
                            *(
                                and_(
                                    SqlTaskBoardHistory.source_id == source,
                                    SqlTaskBoardHistory.uid == uid,
                                )
                                for source, uid in identity_list[offset : offset + 250]
                            )
                        ),
                    )
                ):
                    histories.setdefault((entry.source_id, entry.uid), []).append(entry.entry)
            for entries in histories.values():
                entries.sort(key=lambda entry: (utc_sort_key(entry["time"]), entry["id"]))
        related_keys = {key for row in rows for key in row.body.get("relatedTo", {})}
        qualified_by_key: dict[str, tuple[str, str]] = {}
        sessions_by_key: dict[str, str] = {}
        shadow_sources: set[str] = set()
        staging_sources: set[str] = set()
        found_qualified: set[tuple[str, str]] = set()
        bare_sources_by_uid: dict[str, set[str]] = {}
        owner_sources: set[str] = {NATIVE_SOURCE}
        # Progress and close time of each found target, so a card can order its relations.
        target_states: dict[tuple[str, str], tuple[str, float | None]] = {}
        target_columns = (
            SqlTaskBoardItem.source_id,
            SqlTaskBoardItem.uid,
            SqlTaskBoardItem.progress,
            SqlTaskBoardItem.closed_key,
        )
        if related_keys:
            for source_id, shadow, phase in session.execute(
                select(
                    SqlTaskBoardSource.source_id,
                    SqlTaskBoardSource.snapshot_state["shadow"].as_boolean(),
                    SqlTaskBoardSource.snapshot_state["phase"].as_string(),
                ).where(
                    *self._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id != "",
                )
            ):
                owner_sources.add(source_id)
                if shadow:
                    shadow_sources.add(source_id)
                if phase == "staging":
                    staging_sources.add(source_id)
            for key in related_keys:
                reference = _relation_ref(key)
                if isinstance(reference, ItemRef):
                    qualified_by_key[key] = (reference.source_id, reference.uid)
                elif isinstance(reference, SessionRef):
                    sessions_by_key[key] = reference.session_id

            qualified_list = sorted(
                {
                    target
                    for target in qualified_by_key.values()
                    if target[0] not in staging_sources
                }
            )
            for offset in range(0, len(qualified_list), 250):
                for target_source, target_uid, progress, closed_key in session.execute(
                    select(*target_columns).where(
                        *self._scope(SqlTaskBoardItem, owner),
                        or_(
                            *(
                                and_(
                                    SqlTaskBoardItem.source_id == source_id,
                                    SqlTaskBoardItem.uid == uid,
                                )
                                for source_id, uid in qualified_list[offset : offset + 250]
                            )
                        ),
                    )
                ):
                    found_qualified.add((target_source, target_uid))
                    target_states[(target_source, target_uid)] = (progress, closed_key)

            literal_list = sorted(
                key
                for key in related_keys
                if key not in sessions_by_key
                and (key not in qualified_by_key or qualified_by_key[key] not in found_qualified)
            )
            not_staging = (
                ~select(SqlTaskBoardSource.source_id)
                .where(
                    SqlTaskBoardSource.workspace_id == SqlTaskBoardItem.workspace_id,
                    SqlTaskBoardSource.owner_id == SqlTaskBoardItem.owner_id,
                    SqlTaskBoardSource.source_id == SqlTaskBoardItem.source_id,
                    SqlTaskBoardSource.snapshot_state["phase"].as_string() == "staging",
                )
                .exists()
            )
            # Bound IN lists for SQLite and database-driver parameter limits.
            for offset in range(0, len(literal_list), 500):
                literal_stmt = select(*target_columns).where(
                    *self._scope(SqlTaskBoardItem, owner),
                    # Naming the owner's few sources lets the primary key bound the read.
                    SqlTaskBoardItem.source_id.in_(sorted(owner_sources)),
                    SqlTaskBoardItem.uid.in_(literal_list[offset : offset + 500]),
                )
                if staging_sources:
                    literal_stmt = literal_stmt.where(not_staging)
                for target_source, target_uid, progress, closed_key in session.execute(
                    literal_stmt
                ):
                    bare_sources_by_uid.setdefault(target_uid, set()).add(target_source)
                    target_states[(target_source, target_uid)] = (progress, closed_key)

        session_ids = set(sessions_by_key.values())
        for row in rows:
            if row.source_id == NATIVE_SOURCE:
                session_ids.update(
                    span["session"]
                    for span in row.body.get("omnigent.ai:workedBy", [])
                    if "to" not in span
                )
        valid_ids = set()
        for session_id in session_ids:
            with suppress(InvalidUuidError):
                valid_ids.add(uuid_to_bytes(session_id).hex())
        sessions = (
            self.session_lookup(session, owner, valid_ids)
            if self.session_lookup is not None and valid_ids
            else {}
        )

        def is_resolved(row_source: str, key: str) -> bool:
            qualified = qualified_by_key.get(key)
            if qualified is not None and qualified in found_qualified:
                return True
            sources_with_uid = bare_sources_by_uid.get(key)
            if not sources_with_uid:
                return False
            return row_source in sources_with_uid or bool(sources_with_uid - shadow_sources)

        def resolve_target(row_source: str, key: str) -> tuple[str, str] | None:
            qualified = qualified_by_key.get(key)
            if qualified is not None and qualified in found_qualified:
                return qualified
            sources_with_uid = bare_sources_by_uid.get(key)
            if not sources_with_uid:
                return None
            if row_source in sources_with_uid:
                return (row_source, key)
            visible = sources_with_uid - shadow_sources
            if len(visible) == 1:
                return (next(iter(visible)), key)
            return None

        native_compat_project_ids = sorted(
            {
                parsed
                for row in rows
                if row.source_id == NATIVE_SOURCE
                and row.project_key
                and "omnigent.ai:group" not in row.body
                and (parsed := parse_uuid(row.project_key)) is not None
            }
        )
        native_project_names: dict[str, str] = {}
        if native_compat_project_ids:
            ws = current_workspace_id()
            for offset in range(0, len(native_compat_project_ids), 250):
                chunk = native_compat_project_ids[offset : offset + 250]
                for proj_id, proj_name in session.execute(
                    select(SqlProject.id, SqlProject.name).where(
                        SqlProject.workspace_id == ws,
                        SqlProject.id.in_(chunk),
                    )
                ):
                    if proj_id and proj_name:
                        native_project_names[str(proj_id)] = str(proj_name)

        result = []
        for row in rows:
            item = {
                **{k: v for k, v in row.body.items() if k != WORKED_BY_DIGEST_KEY},
                "progress": row.progress,
                "omnigent.ai:source": row.source_id,
            }
            if row.project_key:
                item["omnigent.ai:project"] = row.project_key
            if (
                row.source_id == NATIVE_SOURCE
                and row.project_key
                and "omnigent.ai:group" not in item
            ):
                compat_group: dict[str, str] = {"id": row.project_key}
                parsed_compat = parse_uuid(row.project_key)
                if parsed_compat is not None and parsed_compat in native_project_names:
                    compat_group["name"] = native_project_names[parsed_compat]
                item["omnigent.ai:group"] = compat_group
                # Preserve canonical empty series scope when compatibility group mirrors project.
                item["omnigent.ai:groupId"] = row.group_id
            item.pop("omnigent.ai:relatedSessions", None)
            work_spans = row.body.get("omnigent.ai:workedBy")
            if row.source_id == NATIVE_SOURCE and work_spans:
                spans = [
                    {**span, "to": _work_span_end(span["from"], archived_at)}
                    if "to" not in span
                    and (archived_at := sessions.get(span["session"])) is not None
                    else span
                    for span in work_spans
                ]
                item["omnigent.ai:workedBy"] = spans
            if row.gone_at is not None:
                item["omnigent.ai:gone"] = {"at": utc_text(row.gone_at)}
            if row.closed_seen_at is not None and "progressUpdated" not in row.body:
                item["omnigent.ai:closedSeen"] = utc_text(row.closed_seen_at)
            unresolved: list[str] = []
            related_targets: dict[str, dict[str, str]] = {}
            related_sessions: dict[str, str] = {}
            states: dict[str, dict[str, str]] = {}
            for key in row.body.get("relatedTo", {}):
                if key in sessions_by_key:
                    session_id = sessions_by_key.get(key)
                    if session_id is not None and session_id in sessions:
                        related_sessions[key] = session_id
                    else:
                        unresolved.append(key)
                elif not is_resolved(row.source_id, key):
                    unresolved.append(key)
                elif (target := resolve_target(row.source_id, key)) is not None:
                    related_targets[key] = {"source": target[0], "uid": target[1]}
                    if relation_states and target in target_states:
                        progress, closed_key = target_states[target]
                        states[key] = {"progress": progress}
                        if closed_key is not None:
                            states[key]["closed"] = utc_text(closed_key)
            if states:
                item["omnigent.ai:relationStates"] = states
            if unresolved:
                item["omnigent.ai:unresolved"] = unresolved
            if related_targets:
                item["omnigent.ai:relatedTargets"] = related_targets
            if related_sessions:
                item["omnigent.ai:relatedSessions"] = related_sessions
            if history:
                item["omnigent.ai:history"] = histories.get((row.source_id, row.uid), [])
            result.append(item)
        return result

    def get_native_scope(self, owner: str, uid: str) -> tuple[str, str] | None:
        """Return persisted (project_key, group_id) for one native item, or None."""

        def read(session: Session) -> tuple[str, str] | None:
            row = session.execute(
                select(SqlTaskBoardItem.project_key, SqlTaskBoardItem.group_id).where(
                    *self._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == NATIVE_SOURCE,
                    SqlTaskBoardItem.uid == uid,
                )
            ).one_or_none()
            return (str(row[0]), str(row[1])) if row is not None else None

        return self._read("read_native_scope", read)

    def get_item(
        self,
        owner: str,
        source: str,
        uid: str,
        *,
        snapshot: str | None = None,
        source_generation: str | None = None,
    ) -> dict[str, Any] | None:
        def read(session: Session) -> dict[str, Any] | None:
            guard_sources(
                session, owner, source, snapshot=snapshot, source_generation=source_generation
            )
            row = session.scalar(
                select(SqlTaskBoardItem).where(
                    *self._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id == source,
                    SqlTaskBoardItem.uid == uid,
                )
            )
            if row is None:
                return None
            return self._entries(session, owner, [row], history=True, relation_states=True)[0]

        return self._read("read_task", read)

    def lookup_items(self, owner: str, refs: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Read the card summary of each known (source, uid) by primary key; unknown refs drop."""
        wanted = sorted(set(refs))
        if not wanted:
            return []

        def read(session: Session) -> list[dict[str, Any]]:
            rows = list(
                session.execute(
                    select(
                        SqlTaskBoardItem.source_id,
                        SqlTaskBoardItem.uid,
                        SqlTaskBoardItem.progress,
                        SqlTaskBoardItem.project_key,
                        SqlTaskBoardItem.group_id,
                        SqlTaskBoardItem.closed_seen_at,
                        SqlTaskBoardItem.gone_at,
                        SqlTaskBoardItem.body,
                    ).where(
                        *self._scope(SqlTaskBoardItem, owner),
                        or_(
                            *(
                                and_(
                                    SqlTaskBoardItem.source_id == source_id,
                                    SqlTaskBoardItem.uid == uid,
                                )
                                for source_id, uid in wanted
                            )
                        ),
                        # A source mid-way through a staged snapshot has not published its rows.
                        ~select(SqlTaskBoardSource.source_id)
                        .where(
                            SqlTaskBoardSource.workspace_id == SqlTaskBoardItem.workspace_id,
                            SqlTaskBoardSource.owner_id == SqlTaskBoardItem.owner_id,
                            SqlTaskBoardSource.source_id == SqlTaskBoardItem.source_id,
                            SqlTaskBoardSource.snapshot_state["phase"].as_string() == "staging",
                        )
                        .exists(),
                    )
                )
            )
            open_sessions: set[str] = set()
            for row in rows:
                if row.source_id == NATIVE_SOURCE:
                    for span in row.body.get("omnigent.ai:workedBy", []):
                        if "to" not in span:
                            with suppress(InvalidUuidError):
                                open_sessions.add(uuid_to_bytes(span["session"]).hex())
            archived = (
                self.session_lookup(session, owner, open_sessions)
                if self.session_lookup is not None and open_sessions
                else {}
            )
            return [_card_summary(row, archived) for row in rows]

        return self._read("lookup_tasks", read)

    def list_history(
        self, owner: str, query: HistoryQuery
    ) -> tuple[list[dict[str, Any]], str | None]:
        fingerprint, cursor = _read_cursor(owner, "history", query)

        def read(session: Session) -> tuple[list[dict[str, Any]], str | None]:
            pins = guard_sources(
                session,
                owner,
                query.source,
                snapshot=query.snapshot,
                source_generation=query.source_generation,
                cursor_pins=cursor.get("pins"),
                changed_after=query.changed_after if query.source is None else None,
            )
            statement = select(SqlTaskBoardHistory).where(*self._scope(SqlTaskBoardHistory, owner))
            if query.source is not None:
                statement = statement.where(SqlTaskBoardHistory.source_id == query.source)
            elif not pins:
                return [], None
            else:
                statement = statement.where(SqlTaskBoardHistory.source_id.in_(pins))
            if query.uid is not None:
                statement = statement.where(SqlTaskBoardHistory.uid == query.uid)
            if query.changed_after is not None:
                bound = utc_timestamp(query.changed_after)
                item_changed: Any = SqlTaskBoardItem.changed_at >= bound
                if query.source is None:
                    visible_subq = (
                        select(SqlTaskBoardSource.snapshot_state["visible_since"].as_float())
                        .where(
                            SqlTaskBoardSource.workspace_id == SqlTaskBoardItem.workspace_id,
                            SqlTaskBoardSource.owner_id == SqlTaskBoardItem.owner_id,
                            SqlTaskBoardSource.source_id == SqlTaskBoardItem.source_id,
                        )
                        .scalar_subquery()
                    )
                    item_changed = or_(item_changed, visible_subq >= bound)
                statement = statement.where(
                    select(SqlTaskBoardItem.uid)
                    .where(
                        *self._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.source_id == SqlTaskBoardHistory.source_id,
                        SqlTaskBoardItem.uid == SqlTaskBoardHistory.uid,
                        item_changed,
                    )
                    .exists()
                )

            def position(row: SqlTaskBoardHistory) -> tuple[str, ...]:
                return utc_sort_key(row.entry["time"]), row.source_id, row.uid, row.entry_id

            time_key = func.replace(SqlTaskBoardHistory.entry["time"].as_string(), "Z", "")
            for bound, lower in ((query.after, True), (query.before, False)):
                if bound is not None:
                    # Use the timestamp index; the text predicate keeps full precision.
                    statement = statement.where(
                        SqlTaskBoardHistory.time >= utc_timestamp(bound)
                        if lower
                        else SqlTaskBoardHistory.time <= utc_timestamp(bound),
                        time_key >= utc_sort_key(bound)
                        if lower
                        else time_key < utc_sort_key(bound),
                    )
            keys = (
                time_key,
                SqlTaskBoardHistory.source_id,
                SqlTaskBoardHistory.uid,
                SqlTaskBoardHistory.entry_id,
            )
            if cursor:
                statement = statement.where(_keyset(keys, cursor["position"], descending=True))
            rows = list(
                session.scalars(
                    statement.order_by(
                        SqlTaskBoardHistory.time.desc(), *(key.desc() for key in keys)
                    ).limit(query.limit + 1)
                )
            )
            page = rows[: query.limit]
            return [
                {**row.entry, "source": row.source_id, "uid": row.uid} for row in page
            ], _next_cursor(fingerprint, position(page[-1]), pins=digest(pins)) if len(
                rows
            ) > query.limit else None

        return self._read("read_task_history", read)

    def delete_source(self, owner: str, source_id: str) -> bool:
        reject_reserved_source(source_id)
        if not source_id:
            return False

        def remove(session: Session) -> bool:
            self._lock_owner(session, owner)
            source = session.scalar(
                select(SqlTaskBoardSource)
                .where(
                    *self._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id == source_id,
                )
                .with_for_update()
            )
            if source is None:
                return False
            if is_counter_visible(source):
                self._adjust_source_visibility_counters(session, owner, source_id, add=False)
            cleanup_deleted_source_digest_in_tx(
                session, current_workspace_id(), owner, source_id, now_ts()
            )
            for model in (
                SqlTaskBoardItemWorkLabel,
                SqlTaskBoardSessionTask,
                SqlTaskBoardHistory,
                SqlTaskBoardItem,
                SqlTaskBoardSource,
            ):
                session.execute(
                    delete(model).where(*self._scope(model, owner), model.source_id == source_id)
                )
            return True

        return run_write_transaction(self._writes, "delete_task_source", remove)

    def assign_source_project(
        self, owner: str, source_id: str, project_id: str | None
    ) -> dict[str, Any] | None:
        reject_reserved_source(source_id)
        if not source_id:
            return None

        def assign(session: Session) -> dict[str, Any] | None:
            self._lock_owner(session, owner)
            source = session.scalar(
                select(SqlTaskBoardSource)
                .where(
                    *self._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id == source_id,
                )
                .with_for_update()
            )
            if source is None:
                return None
            self._reassign_source_project_in_tx(session, owner, source, project_id)
            return {
                "id": source.source_id,
                "name": source.name,
                "source": source.source,
                "created": utc_text(source.created_at),
                "last_write": source.last_write,
                "issues": source.issues,
                "snapshot": source_pin(source),
                "project_id": source.project_id,
                "project_key": _source_project_key(source.source_id, source.project_id),
            }

        return run_write_transaction(self._writes, "assign_source_project", assign)

    def search_items(
        self, owner: str, query: SearchQuery
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One keyset page of the owner's history; every sort but relevance walks an index."""
        term = (query.text or "").strip().lower()
        if len(term) > SEARCH_TEXT_LIMIT:
            raise ReportError("too_long", "q", "Search text exceeds the length limit")
        if query.state not in SEARCH_STATES:
            raise ReportError("bad_value", "state", "Unknown state filter")
        sort = query.sort or ("relevance" if term else "end")
        if sort not in SEARCH_SORTS:
            raise ReportError("bad_value", "sort", "Unknown sort column")
        if sort == "relevance" and not term:
            raise ReportError("bad_value", "sort", "Relevance needs a search term")
        direction = query.direction or _SEARCH_DEFAULT_DIRECTION[sort]
        if direction not in {"asc", "desc"}:
            raise ReportError("bad_value", "dir", "Expected asc or desc")
        if term and not any(
            (query.project, query.series, query.host, query.agent, query.after, query.before)
        ):
            raise ReportError(
                "filter_required",
                "q",
                "A search term needs a project, series, host, agent, or time range",
            )
        after_ts = utc_timestamp(query.after) if query.after is not None else None
        before_ts = utc_timestamp(query.before) if query.before is not None else None
        normalized = SearchQuery(
            text=term or None,
            project=query.project,
            series=query.series,
            state=query.state,
            after=query.after,
            before=query.before,
            host=query.host,
            agent=query.agent,
            sort=sort,
            direction=direction,
            cursor=query.cursor,
            limit=query.limit,
        )
        item = SqlTaskBoardItem
        is_open = query.state == "open"
        time_column: Any = item.changed_at if is_open else item.closed_key
        rank: Any = None
        bucket_predicates: dict[int, Any] = {}
        if term:
            key_lower = func.lower(item.key_text)
            title_lower = func.lower(func.coalesce(item.body["title"].as_string(), ""))
            exact_key = key_lower == term
            prefix_key = key_lower.startswith(term, autoescape=True)
            title_match = title_lower.contains(term, autoescape=True)
            rank = case(
                (exact_key, 0),
                (prefix_key, 1),
                (title_match, 2),
                else_=3,
            )
            bucket_predicates = {
                0: exact_key,
                1: and_(~exact_key, prefix_key),
                2: and_(~prefix_key, title_match),
                3: and_(~prefix_key, ~title_match),
            }
        keys: tuple[Any, ...]
        kinds: str
        if sort == "relevance":
            keys, kinds = (rank, -time_column, item.uid, item.source_id), "iFss"
        elif sort == "end":
            keys, kinds = (time_column, item.uid, item.source_id), "fss"
        elif sort == "key":
            keys, kinds = (item.key_text, item.uid, item.source_id), "sss"
        else:
            keys, kinds = (item.project_key, time_column, item.uid, item.source_id), "sfss"
        fingerprint, cursor = _read_cursor(owner, "search", normalized, position_length=len(keys))
        position: list[Any] = []
        if cursor:
            try:
                for kind, raw in zip(kinds, cursor["position"], strict=True):
                    value: Any = raw
                    if kind == "i":
                        value = int(raw)
                        if sort == "relevance" and value not in {0, 1, 2, 3}:
                            raise ValueError
                    elif kind in "fF":
                        value = float(raw)
                        if not math.isfinite(value):
                            raise ValueError
                    position.append(value)
            except ValueError:
                raise ReportError("bad_value", "cursor", "Invalid cursor for this query") from None
        descending = direction == "desc"

        def read(session: Session) -> tuple[list[dict[str, Any]], str | None]:
            visible_generations = {
                src.source_id: source_pin(src)["sourceGeneration"]
                for src in session.scalars(
                    select(SqlTaskBoardSource).where(
                        *self._scope(SqlTaskBoardSource, owner),
                        SqlTaskBoardSource.source_id != "",
                    )
                )
                if not is_shadow(src) and source_pin(src)["phase"] != "staging"
            }
            visible = list(visible_generations)
            if not visible:
                return [], None
            label_filters = [
                (kind, value)
                for kind, value in (("host", query.host), ("agent", query.agent))
                if value is not None
            ]
            label_driven = bool(label_filters) and query.project is None and query.series is None
            if label_driven:
                first_kind, first_value = label_filters[0]
                primary_lbl = aliased(SqlTaskBoardItemWorkLabel)
                join_cond = and_(
                    item.workspace_id == primary_lbl.workspace_id,
                    item.owner_id == primary_lbl.owner_id,
                    item.source_id == primary_lbl.source_id,
                    item.uid == primary_lbl.uid,
                )
                statement = (
                    select(item)
                    .select_from(_SqliteCrossJoin(primary_lbl, item, join_cond))
                    .where(
                        *self._scope(primary_lbl, owner),
                        primary_lbl.kind == first_kind,
                        primary_lbl.value == first_value,
                        item.source_id.in_(visible),
                    )
                )
                remaining_labels = label_filters[1:]
            else:
                statement = select(item).where(
                    *self._scope(item, owner), item.source_id.in_(visible)
                )
                remaining_labels = label_filters
            if is_open:
                statement = statement.where(item.progress.in_(OPEN_PROGRESS))
            else:
                statement = statement.where(item.closed_key.is_not(None))
                if query.state == "done":
                    statement = statement.where(item.progress == "completed")
                elif query.state == "cancelled":
                    statement = statement.where(item.progress.in_(("cancelled", "failed")))
                else:
                    statement = statement.where(~item.progress.in_(OPEN_PROGRESS))
            if query.project is not None:
                statement = statement.where(item.project_key == query.project)
            if query.series is not None:
                statement = statement.where(item.group_id == query.series)
            if after_ts is not None:
                statement = statement.where(time_column >= after_ts)
            if before_ts is not None:
                statement = statement.where(time_column < before_ts)
            for kind, value in remaining_labels:
                lbl = aliased(SqlTaskBoardItemWorkLabel)
                statement = statement.join(
                    lbl,
                    and_(
                        lbl.workspace_id == item.workspace_id,
                        lbl.owner_id == item.owner_id,
                        lbl.source_id == item.source_id,
                        lbl.uid == item.uid,
                    ),
                ).where(
                    *self._scope(lbl, owner),
                    lbl.kind == kind,
                    lbl.value == value,
                )
            if term:
                statement = statement.where(item.search_text.contains(term, autoescape=True))
            ordered = [key.desc() if descending else key.asc() for key in keys]
            rows: list[Any]
            if sort == "relevance":
                # Query the four discrete relevance tiers in order so exact/prefix key matches
                # are never displaced by newer title/next hits, with bounded keyset LIMIT per tier.
                bucket_order = (3, 2, 1, 0) if descending else (0, 1, 2, 3)
                start_idx = bucket_order.index(position[0]) if position else 0
                bucket_order_cols = (
                    (time_column.asc(), item.uid.desc(), item.source_id.desc())
                    if descending
                    else (time_column.desc(), item.uid.asc(), item.source_id.asc())
                )
                rows = []
                for bucket_rank in bucket_order[start_idx:]:
                    remaining = query.limit + 1 - len(rows)
                    if remaining <= 0:
                        break
                    bucket_stmt = statement.where(bucket_predicates[bucket_rank])
                    if position and bucket_rank == position[0]:
                        pos_time = -position[1]
                        pos_uid, pos_src = position[2], position[3]
                        if descending:
                            bucket_stmt = bucket_stmt.where(
                                time_column >= pos_time,
                                or_(
                                    time_column > pos_time,
                                    and_(time_column == pos_time, item.uid < pos_uid),
                                    and_(
                                        time_column == pos_time,
                                        item.uid == pos_uid,
                                        item.source_id < pos_src,
                                    ),
                                ),
                            )
                        else:
                            bucket_stmt = bucket_stmt.where(
                                time_column <= pos_time,
                                or_(
                                    time_column < pos_time,
                                    and_(time_column == pos_time, item.uid > pos_uid),
                                    and_(
                                        time_column == pos_time,
                                        item.uid == pos_uid,
                                        item.source_id > pos_src,
                                    ),
                                ),
                            )
                    for item_row in session.scalars(
                        bucket_stmt.order_by(*bucket_order_cols).limit(remaining)
                    ):
                        rows.append((item_row, bucket_rank))
            else:
                if position:
                    lead = keys[0]
                    statement = statement.where(
                        lead <= position[0] if descending else lead >= position[0]
                    )
                    statement = statement.where(_keyset(keys, position, descending=descending))
                select_rank = statement.add_columns(rank) if rank is not None else statement
                rows = list(session.execute(select_rank.order_by(*ordered).limit(query.limit + 1)))
            page = rows[: query.limit]
            entries = self._entries(session, owner, [row[0] for row in page], history=False)
            for entry, row in zip(entries, page, strict=True):
                source_gen = visible_generations.get(row[0].source_id)
                if source_gen:
                    entry["omnigent.ai:sourceGeneration"] = source_gen
                if rank is not None:
                    entry["omnigent.ai:relevance"] = int(row[1])
            next_cursor = None
            if len(rows) > query.limit:
                last = page[-1][0]
                last_time = last.changed_at if is_open else last.closed_key
                values: dict[str, tuple[str, ...]] = {
                    "relevance": (
                        str(int(page[-1][1])) if rank is not None else "",
                        repr(-float(last_time)),
                        last.uid,
                        last.source_id,
                    ),
                    "end": (repr(float(last_time)), last.uid, last.source_id),
                    "key": (last.key_text, last.uid, last.source_id),
                    "project": (
                        last.project_key,
                        repr(float(last_time)),
                        last.uid,
                        last.source_id,
                    ),
                }
                next_cursor = _next_cursor(fingerprint, values[sort])
            return entries, next_cursor

        return self._read("search_tasks", read)

    def read_search_options(self, owner: str) -> dict[str, list[str]]:
        """Hosts, agents, and series this owner's tasks have used, for history filters."""

        def read(session: Session) -> dict[str, list[str]]:
            options: dict[str, list[str]] = {"hosts": [], "agents": [], "series": []}
            buckets = {"host": "hosts", "agent": "agents", "series": "series"}
            for kind, value in session.execute(
                select(SqlTaskBoardWorkLabel.kind, SqlTaskBoardWorkLabel.value)
                .where(*self._scope(SqlTaskBoardWorkLabel, owner))
                .order_by(SqlTaskBoardWorkLabel.kind, SqlTaskBoardWorkLabel.value)
            ):
                bucket = buckets.get(kind)
                if bucket is not None:
                    options[bucket].append(value)
            return options

        return self._read("read_task_search_options", read)

    def read_project_summary(self, owner: str) -> dict[str, Any]:
        """Per-project task totals from the project counter rows, never the items."""

        def read(session: Session) -> dict[str, Any]:
            counts = SqlTaskBoardProjectCount
            rows = session.execute(
                select(
                    counts.project_key,
                    counts.open_n,
                    counts.done_n,
                    counts.cancelled_n,
                    counts.first_at,
                    counts.last_done_at,
                )
                .where(*self._scope(counts, owner))
                .order_by(counts.project_key)
            ).all()
            return {
                "projects": [
                    {
                        "project": str(project_key),
                        "open": int(open_n),
                        "done": int(done_n),
                        "cancelled": int(cancelled_n),
                        "firstAt": utc_text(float(first_at)) if first_at is not None else None,
                        "lastDoneAt": (
                            utc_text(float(last_done_at)) if last_done_at is not None else None
                        ),
                    }
                    for project_key, open_n, done_n, cancelled_n, first_at, last_done_at in rows
                ]
            }

        return self._read("read_task_project_summary", read)

    def read_counts(
        self,
        owner: str,
        *,
        project: str | None = None,
        after: str | None = None,
        before: str | None = None,
        bucket: str = "hour",
        tz_offset_minutes: int = 0,
        include_groups: bool = False,
    ) -> dict[str, Any]:
        """Close and open counts per hour, or per local day when *bucket* is ``day``.

        Day rows are whole local days at *tz_offset_minutes* (the browser offset at
        the range start, ``-new Date(from).getTimezoneOffset()``): a row exists only
        for a day with a counter hour in the window, and the day holding *before* is
        included whole. Counter hours are floored to the hour, so a close within the
        first hour straddling local midnight falls in the earlier day; a range that
        crosses a daylight-saving change is bucketed at its start offset, so up to
        one hour of a transition day can land in its neighbour.

        ``include_groups`` adds the number of distinct series closed in the window.
        It reads the items (one bounded statement over the window's closes), so it
        stays opt-in and needs both bounds.
        """
        if bucket not in _COUNT_BUCKETS:
            raise ReportError("bad_value", "bucket", "bucket must be hour or day")
        if not -1439 <= tz_offset_minutes <= 1439:
            raise ReportError("bad_value", "tz_offset_minutes", "Offset out of range")
        from_hour: int | None = None
        to_hour: int | None = None
        after_ts = utc_timestamp(after) if after is not None else None
        before_ts = utc_timestamp(before) if before is not None else None
        if after_ts is not None and before_ts is not None and before_ts < after_ts:
            raise ReportError("bad_value", "to", "to must be on or after from")
        if after_ts is not None:
            from_hour = _hour_bucket(after_ts)
        if before_ts is not None:
            to_hour = math.ceil(before_ts / 3600.0) * 3600
        day_from = _local_day_index(after_ts, tz_offset_minutes) if after_ts is not None else None
        # Whole days through the day holding *before*: a boundary computed at one offset
        # but landing an hour into the previous day (a DST-crossing range end) must not
        # drop that day.
        day_to = (
            math.ceil((before_ts + tz_offset_minutes * 60) / 86400.0)
            if before_ts is not None
            else None
        )

        def read(session: Session) -> dict[str, Any]:
            days: list[dict[str, Any]] = []
            hours: list[dict[str, Any]] = []
            by_project: dict[str, list[int]] = {}
            latest: dict[str, int] = {}
            total = [0, 0, 0, 0]  # closed, opened, done, failed

            def account(project_key: str, values: list[int]) -> None:
                for index, value in enumerate(values):
                    total[index] += value
                bucket_totals = by_project.setdefault(project_key, [0, 0, 0, 0])
                for index, value in enumerate(values):
                    bucket_totals[index] += value

            if bucket == "hour":
                statement = select(
                    SqlTaskBoardCloseHour.hour_utc,
                    SqlTaskBoardCloseHour.project_key,
                    SqlTaskBoardCloseHour.closed_n,
                    SqlTaskBoardCloseHour.opened_n,
                    SqlTaskBoardCloseHour.done_n,
                    SqlTaskBoardCloseHour.failed_n,
                ).where(*self._scope(SqlTaskBoardCloseHour, owner))
                if project is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.project_key == project)
                if from_hour is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.hour_utc >= from_hour)
                if to_hour is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.hour_utc < to_hour)
                rows = session.execute(
                    statement.order_by(
                        SqlTaskBoardCloseHour.hour_utc,
                        SqlTaskBoardCloseHour.project_key,
                    )
                ).all()
                for hour_utc, project_key, closed_n, opened_n, done_n, failed_n in rows:
                    closed, done, failed = _close_split(closed_n, done_n, failed_n)
                    opened = int(opened_n)
                    account(str(project_key), [closed, opened, done, failed])
                    if hour_utc > latest.get(str(project_key), -1):
                        latest[str(project_key)] = int(hour_utc)
                    hours.append(
                        {
                            "hour": utc_text(float(hour_utc)),
                            "project": str(project_key),
                            "closed": closed,
                            "opened": opened,
                        }
                    )
            else:
                # Whole local days: widen by an hour so the day buckets at the edges
                # are complete, then keep only the requested day numbers.
                offset_seconds = tz_offset_minutes * 60
                # Decimal, not float division: CockroachDB rejects int / float, and a
                # float boundary could floor a whole day one number down.
                day_expr = func.floor(
                    cast(SqlTaskBoardCloseHour.hour_utc + offset_seconds, Numeric(20, 4))
                    / cast(86400, Numeric(20, 4))
                )
                statement = select(
                    day_expr.label("day_index"),
                    SqlTaskBoardCloseHour.project_key,
                    func.sum(SqlTaskBoardCloseHour.closed_n),
                    func.sum(SqlTaskBoardCloseHour.opened_n),
                    func.sum(SqlTaskBoardCloseHour.done_n),
                    func.sum(SqlTaskBoardCloseHour.failed_n),
                    func.max(SqlTaskBoardCloseHour.hour_utc),
                ).where(*self._scope(SqlTaskBoardCloseHour, owner))
                if project is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.project_key == project)
                if from_hour is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.hour_utc >= from_hour - 3600)
                if to_hour is not None:
                    statement = statement.where(SqlTaskBoardCloseHour.hour_utc < to_hour)
                rows = session.execute(
                    statement.group_by(day_expr, SqlTaskBoardCloseHour.project_key).order_by(
                        day_expr,
                        SqlTaskBoardCloseHour.project_key,
                    )
                ).all()
                for (
                    day_index,
                    project_key,
                    closed_n,
                    opened_n,
                    done_n,
                    failed_n,
                    last_hour,
                ) in rows:
                    day_index = int(day_index)
                    if day_from is not None and day_index < day_from:
                        continue
                    if day_to is not None and day_index >= day_to:
                        continue
                    closed, done, failed = _close_split(closed_n, done_n, failed_n)
                    opened = int(opened_n or 0)
                    account(str(project_key), [closed, opened, done, failed])
                    if last_hour is not None and int(last_hour) > latest.get(str(project_key), -1):
                        latest[str(project_key)] = int(last_hour)
                    days.append(
                        {
                            "day": _local_day_text(day_index),
                            "project": str(project_key),
                            "closed": closed,
                            "opened": opened,
                            "done": done,
                            "failed": failed,
                            "cancelled": closed - done - failed,
                        }
                    )

            group_counts: dict[str, int] = {}
            visible = (
                tuple(guard_sources(session, owner, None))
                if include_groups and after_ts is not None and before_ts is not None
                else ()
            )
            if visible:
                group_statement = (
                    select(
                        SqlTaskBoardItem.project_key,
                        func.count(distinct(SqlTaskBoardItem.group_id)),
                    )
                    .where(
                        *self._scope(SqlTaskBoardItem, owner),
                        SqlTaskBoardItem.source_id.in_(visible),
                        SqlTaskBoardItem.gone_at.is_(None),
                        ~SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                        SqlTaskBoardItem.closed_key.is_not(None),
                    )
                    .group_by(SqlTaskBoardItem.project_key)
                )
                if project is not None:
                    group_statement = group_statement.where(
                        SqlTaskBoardItem.project_key == project
                    )
                if after_ts is not None:
                    group_statement = group_statement.where(
                        SqlTaskBoardItem.closed_key >= after_ts
                    )
                if before_ts is not None:
                    group_statement = group_statement.where(
                        SqlTaskBoardItem.closed_key < before_ts
                    )
                for project_key, count in session.execute(group_statement).all():
                    group_counts[str(project_key)] = int(count)

            closed_total, opened_total, done_total, failed_total = total
            payload: dict[str, Any] = {
                "closed": closed_total,
                "opened": opened_total,
                "done": done_total,
                "failed": failed_total,
                "cancelled": closed_total - done_total - failed_total,
                "projects": [
                    {
                        "project": proj,
                        "closed": totals[0],
                        "opened": totals[1],
                        "done": totals[2],
                        "failed": totals[3],
                        "cancelled": totals[0] - totals[2] - totals[3],
                        "groups": group_counts.get(proj, 0),
                        "latest": (utc_text(float(latest[proj])) if proj in latest else None),
                    }
                    for proj, totals in sorted(by_project.items())
                ],
                "groups": sum(group_counts.values()) if visible else None,
            }
            if bucket == "hour":
                payload["hours"] = hours
            else:
                payload["days"] = days
            return payload

        return self._read("read_task_counts", read)

    def read_project_groups(
        self,
        owner: str,
        project: str,
        *,
        after: str | None = None,
        before: str | None = None,
        tz_offset_minutes: int = 0,
    ) -> dict[str, Any]:
        """One project's closed tasks grouped by series, with per-day outcome counts.

        Reads that project's items in the window, on demand (the summary page
        expands one project at a time). Day rows are local days, as for
        :meth:`read_counts`.
        """
        if not -1439 <= tz_offset_minutes <= 1439:
            raise ReportError("bad_value", "tz_offset_minutes", "Offset out of range")
        after_ts = utc_timestamp(after) if after is not None else None
        before_ts = utc_timestamp(before) if before is not None else None
        if after_ts is not None and before_ts is not None and before_ts < after_ts:
            raise ReportError("bad_value", "to", "to must be on or after from")

        def read(session: Session) -> dict[str, Any]:
            visible = tuple(
                source_id for source_id, source in guard_sources(session, owner, None).items()
            )
            if not visible:
                return {"project": project, "groups": []}
            statement = select(
                SqlTaskBoardItem.group_id,
                SqlTaskBoardItem.body,
                SqlTaskBoardItem.progress,
                SqlTaskBoardItem.closed_key,
            ).where(
                *self._scope(SqlTaskBoardItem, owner),
                SqlTaskBoardItem.source_id.in_(visible),
                SqlTaskBoardItem.project_key == project,
                SqlTaskBoardItem.gone_at.is_(None),
                ~SqlTaskBoardItem.progress.in_(OPEN_PROGRESS),
                SqlTaskBoardItem.closed_key.is_not(None),
            )
            if after_ts is not None:
                statement = statement.where(SqlTaskBoardItem.closed_key >= after_ts)
            if before_ts is not None:
                statement = statement.where(SqlTaskBoardItem.closed_key < before_ts)
            labels: dict[str, str | None] = {}
            totals: dict[str, list[int]] = {}  # closed, done, failed
            latest: dict[str, float] = {}
            series_days: dict[str, dict[str, list[int]]] = {}
            for group_id, body, progress, closed_key in session.execute(statement).all():
                group_id = str(group_id or "")
                closed_at = float(closed_key)
                day_text = _local_day_text(_local_day_index(closed_at, tz_offset_minutes))
                if group_id not in totals:
                    totals[group_id] = [0, 0, 0]
                    labels[group_id] = _group_label(body)
                    series_days[group_id] = {}
                totals[group_id][0] += 1
                day_bucket = series_days[group_id].setdefault(day_text, [0, 0, 0])
                day_bucket[0] += 1
                if progress == "completed":
                    totals[group_id][1] += 1
                    day_bucket[1] += 1
                elif progress == "failed":
                    totals[group_id][2] += 1
                    day_bucket[2] += 1
                if group_id not in latest or closed_at > latest[group_id]:
                    latest[group_id] = closed_at
            return {
                "project": project,
                "groups": [
                    {
                        "group": group_id,
                        "label": labels[group_id],
                        "closed": totals[group_id][0],
                        "done": totals[group_id][1],
                        "failed": totals[group_id][2],
                        "cancelled": totals[group_id][0]
                        - totals[group_id][1]
                        - totals[group_id][2],
                        "latest": (utc_text(latest[group_id]) if group_id in latest else None),
                        "days": [
                            {
                                "day": day_text,
                                "closed": counts[0],
                                "done": counts[1],
                                "failed": counts[2],
                                "cancelled": counts[0] - counts[1] - counts[2],
                            }
                            for day_text, counts in sorted(series_days[group_id].items())
                        ],
                    }
                    for group_id in sorted(totals)
                ],
            }

        return self._read("read_task_project_groups", read)

    def read_item_sessions(
        self, owner: str, source: str, uid: str, *, limit: int = 200
    ) -> dict[str, Any]:
        """The sessions that worked one task: their spans only.

        Session metadata is deliberately not read here: the task's spans come from a
        report and authorize nothing, so titles/hosts/tokens stay behind the session
        routes' own access checks. The client joins its authorized session list.
        """
        if limit < 1 or limit > 500:
            raise ReportError("bad_value", "limit", "Limit out of range")

        def read(session: Session) -> dict[str, Any]:
            rows = session.execute(
                select(
                    SqlTaskBoardSessionTask.session_id,
                    SqlTaskBoardSessionTask.first_at,
                    SqlTaskBoardSessionTask.last_at,
                )
                .where(
                    *self._scope(SqlTaskBoardSessionTask, owner),
                    SqlTaskBoardSessionTask.source_id == source,
                    SqlTaskBoardSessionTask.uid == uid,
                )
                .order_by(SqlTaskBoardSessionTask.last_at.desc())
                .limit(limit + 1)
            ).all()
            page = rows[:limit]
            return {
                "source": source,
                "uid": uid,
                "sessions": [
                    {
                        "session": session_id,
                        "firstAt": utc_text(float(first_at)),
                        "lastAt": utc_text(float(last_at)),
                    }
                    for session_id, first_at, last_at in page
                ],
                "truncated": len(rows) > limit,
            }

        return self._read("read_task_item_sessions", read)

    def read_scope_counts(
        self,
        owner: str,
        *,
        project: str | None = None,
    ) -> dict[tuple[str, str], int]:
        def read(session: Session) -> dict[tuple[str, str], int]:
            statement = select(
                SqlTaskBoardScopeCount.project_key,
                SqlTaskBoardScopeCount.group_id,
                SqlTaskBoardScopeCount.open_n,
            ).where(*self._scope(SqlTaskBoardScopeCount, owner))
            if project is not None:
                statement = statement.where(SqlTaskBoardScopeCount.project_key == project)
            return {
                (str(project_key), str(group_id)): int(open_n)
                for project_key, group_id, open_n in session.execute(statement)
            }

        return self._read("read_task_scope_counts", read)

    def list_sources(self, owner: str, *, source: str | None = None) -> list[dict[str, Any]]:
        def read(session: Session) -> list[dict[str, Any]]:
            statement = select(SqlTaskBoardSource).where(
                *self._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id != "",
            )
            if source is not None:
                statement = statement.where(SqlTaskBoardSource.source_id == source)
            sources = [
                row
                for row in session.scalars(statement.order_by(SqlTaskBoardSource.source_id))
                if source is not None or not is_shadow(row)
            ]
            if not sources:
                return []
            source_ids = [row.source_id for row in sources]
            counts: dict[str, dict[str, int]] = {}
            for source_id, progress, gone_at, count in session.execute(
                select(
                    SqlTaskBoardItem.source_id,
                    SqlTaskBoardItem.progress,
                    SqlTaskBoardItem.gone_at,
                    func.count(),
                )
                .where(
                    *self._scope(SqlTaskBoardItem, owner),
                    SqlTaskBoardItem.source_id.in_(source_ids),
                )
                .group_by(
                    SqlTaskBoardItem.source_id,
                    SqlTaskBoardItem.progress,
                    SqlTaskBoardItem.gone_at,
                )
            ):
                totals = counts.setdefault(source_id, {"open": 0, "closed": 0, "gone": 0})
                totals[
                    "gone"
                    if gone_at is not None
                    else "open"
                    if progress in OPEN_PROGRESS
                    else "closed"
                ] += count
            return [
                {
                    "id": row.source_id,
                    "name": row.name,
                    "source": row.source,
                    "created": utc_text(row.created_at),
                    "last_write": row.last_write,
                    "counts": (row.snapshot_state or {}).get("counts")
                    if row.snapshot_state and row.snapshot_state.get("phase") == "staging"
                    else counts.get(row.source_id, {"open": 0, "closed": 0, "gone": 0}),
                    "issues": row.issues,
                    "snapshot": source_pin(row),
                    "project_id": row.project_id,
                    "project_key": _source_project_key(row.source_id, row.project_id),
                }
                for row in sources
            ]

        return self._read("read_task_sources", read)

    def read_display(
        self,
        owner: str,
        source_id: str,
        *,
        snapshot: str | None,
        source_generation: str | None,
        part: str,
        after: str | None,
        before: str | None,
        offset: int = 0,
        limit: int = 1000,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        def read(session: Session) -> dict[str, Any]:
            page_offset = offset
            pins = guard_sources(
                session, owner, source_id, snapshot=snapshot, source_generation=source_generation
            )
            source = session.scalar(
                select(SqlTaskBoardSource).where(
                    *self._scope(SqlTaskBoardSource, owner),
                    SqlTaskBoardSource.source_id == source_id,
                )
            )
            if source is None or source.source_display is None:
                raise ReportError("not_found", "source", "Source display unavailable", status=404)
            query_key = hashlib.sha256(
                json.dumps(
                    [
                        current_workspace_id(),
                        owner,
                        source_id,
                        pins[source_id],
                        part,
                        after,
                        before,
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            if cursor:
                try:
                    decoded = json.loads(base64.urlsafe_b64decode(cursor))
                    if (
                        decoded["query"] != query_key
                        or type(decoded["offset"]) is not int
                        or decoded["offset"] < 0
                    ):
                        raise ValueError
                    page_offset = decoded["offset"]
                except (ValueError, KeyError, TypeError, UnicodeError):
                    raise ReportError(
                        "bad_value", "cursor", "Invalid cursor for this display query"
                    ) from None
            display = source.source_display
            if part == "identity":
                return {
                    "snapshot": pins[source_id],
                    "display": {
                        key: value
                        for key, value in display.items()
                        if key
                        in {
                            "version",
                            "asOf",
                            "timeZone",
                            "identity",
                            "groups",
                            "checkHosts",
                            "accounts",
                        }
                    },
                }
            rows = display.get(part, [])
            key = "publishedAt" if part == "releases" else "at" if part == "future" else "date"
            rows = [
                row
                for row in rows
                if (after is None or utc_sort_key(row[key]) >= utc_sort_key(after))
                and (before is None or utc_sort_key(row[key]) < utc_sort_key(before))
            ]
            return {
                "snapshot": pins[source_id],
                "entries": rows[page_offset : page_offset + limit],
                "cursor": base64.urlsafe_b64encode(
                    json.dumps({"query": query_key, "offset": page_offset + limit}).encode()
                ).decode()
                if page_offset + limit < len(rows)
                else None,
            }

        return self._read("read_source_display", read)

    def record_issue(self, owner: str, source_id: str, error: ReportError, now: datetime) -> None:
        reject_reserved_source(source_id)

        def record(session: Session) -> None:
            source = self._source(session, owner, source_id, now.timestamp())
            source.issues = [
                *source.issues,
                {"time": utc_text(now.timestamp()), "status": error.status, **error.payload()},
            ][-20:]

        run_write_transaction(self._writes, "record_report_issue", record)

    def create_ask(
        self,
        owner: str,
        *,
        actor: str = "",
        project_key: str,
        title: str,
        quote: str | None = None,
        origin_session_id: str | None = None,
        origin_message_id: str | None = None,
        origin_url: str | None = None,
        origin_span: str | None = None,
        reopened_from_ask_id: str | None = None,
        source_kind: str = "native",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return create_ask_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key=project_key,
                title=title,
                quote=quote,
                origin_session_id=origin_session_id,
                origin_message_id=origin_message_id,
                origin_url=origin_url,
                origin_span=origin_span,
                reopened_from_ask_id=reopened_from_ask_id,
                source_kind=source_kind,
                now=ts,
            )

        return self._run_fenced_write("create_task_board_ask", actor, write)

    def get_ask(self, owner: str, ask_id: str) -> dict[str, Any] | None:
        def read(session: Session) -> dict[str, Any] | None:
            return get_ask_in_tx(session, current_workspace_id(), owner, ask_id)

        return self._read("get_task_board_ask", read)

    def update_ask_link(
        self,
        owner: str,
        ask_id: str,
        *,
        actor: str = "",
        source_id: str,
        uid: str,
        action: LinkAction,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return update_ask_link_in_tx(
                session,
                current_workspace_id(),
                owner,
                ask_id,
                source_id=source_id,
                uid=uid,
                action=action,
                now=ts,
            )

        return self._run_fenced_write("update_task_board_ask_link", actor, write)

    def confirm_ask_group(
        self,
        owner: str,
        *,
        actor: str = "",
        project_key: str,
        title: str | None = None,
        item_refs: Sequence[tuple[str, str]],
        ask_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return confirm_ask_group_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key=project_key,
                title=title,
                item_refs=item_refs,
                ask_id=ask_id,
                now=ts,
            )

        return self._run_fenced_write("confirm_task_board_ask_group", actor, write)

    def shelve_ask(
        self,
        owner: str,
        ask_id: str,
        *,
        actor: str = "",
        shelved: bool,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return shelve_ask_in_tx(
                session, current_workspace_id(), owner, ask_id, shelved=shelved, now=ts
            )

        return self._run_fenced_write("shelve_task_board_ask", actor, write)

    def reopen_ask(
        self,
        owner: str,
        ask_id: str,
        *,
        actor: str = "",
        title: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return reopen_ask_in_tx(
                session, current_workspace_id(), owner, ask_id, title=title, now=ts
            )

        return self._run_fenced_write("reopen_task_board_ask", actor, write)

    def create_acceptance_offer(
        self,
        owner: str,
        *,
        actor: str = "",
        source_id: str = NATIVE_SOURCE,
        ask_id: str | None = None,
        uid: str | None = None,
        project_key: str | None = None,
        delivery_summary: str | None = None,
        delivery_ref: str | None = None,
        offer_id: str | None = None,
        auto_accept_days: int = 3,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            offer = create_acceptance_offer_in_tx(
                session,
                current_workspace_id(),
                owner,
                source_id=source_id,
                ask_id=ask_id,
                uid=uid,
                project_key=project_key,
                delivery_summary=delivery_summary,
                delivery_ref=delivery_ref,
                offer_id=offer_id,
                auto_accept_days=auto_accept_days,
                now=ts,
            )
            session.flush()
            return serialize_offer(offer)

        return self._run_fenced_write("create_task_board_offer", actor, write)

    def resolve_session_active_ask(
        self,
        owner: str,
        session_ids: Sequence[str],
        *,
        project_key: str | None = None,
    ) -> str | None:
        def read(session: Session) -> str | None:
            return resolve_session_active_ask_in_tx(
                session,
                current_workspace_id(),
                owner,
                session_ids,
                project_key=project_key,
            )

        return self._read("resolve_session_active_ask", read)

    def settle_expired_offers(
        self,
        owner: str,
        *,
        actor: str = "",
        tz_offset_minutes: int = 0,
        now: datetime | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Transition expired pending acceptance offers for *owner* to ``auto_accepted``."""
        ts = now_ts(now)

        def write(session: Session) -> list[dict[str, Any]]:
            self._lock_owner(session, owner)
            return settle_expired_offers_in_tx(
                session,
                current_workspace_id(),
                owner,
                now=ts,
                limit=limit,
                tz_offset_minutes=tz_offset_minutes,
            )

        return self._run_fenced_write("settle_expired_offers", actor, write)

    def list_expired_offer_owners(
        self, *, now: datetime | None = None, limit: int = 100
    ) -> list[str]:
        """List distinct owners in the active workspace holding expired pending offers."""
        ts = now_ts(now)
        ws = current_workspace_id()

        def read(session: Session) -> list[str]:
            rows = session.scalars(
                select(SqlTaskBoardAcceptanceOffer.owner_id)
                .where(
                    SqlTaskBoardAcceptanceOffer.state == "pending",
                    SqlTaskBoardAcceptanceOffer.expires_at.is_not(None),
                    SqlTaskBoardAcceptanceOffer.expires_at <= ts,
                    SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                )
                .distinct()
                .limit(limit)
            )
            return [str(owner_id) for owner_id in rows]

        return self._read("list_expired_offer_owners", read)

    def settle_expired_offers_for_workspace(
        self,
        *,
        now: datetime | None = None,
        limit_owners: int = 100,
        limit_per_owner: int = 200,
        tz_offset_minutes: int = 0,
    ) -> int:
        """Sweep expired pending offers across owners in the active workspace."""
        ts = now_ts(now)
        dt = datetime.fromtimestamp(ts, tz=UTC)
        owners = self.list_expired_offer_owners(now=dt, limit=limit_owners)
        total = 0
        for owner in owners:
            total += len(
                self.settle_expired_offers(
                    owner,
                    now=dt,
                    limit=limit_per_owner,
                    tz_offset_minutes=tz_offset_minutes,
                )
            )
        return total

    def respond_acceptance_offer(
        self,
        owner: str,
        offer_id: str,
        *,
        decision: Literal["accept", "reject"],
        feedback: str | None = None,
        source_id: str | None = None,
        expected_rev: int | None = None,
        tz_offset_minutes: int = 0,
        actor: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically accept or reject a pending acceptance offer under owner CAS."""
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return respond_acceptance_offer_in_tx(
                session,
                current_workspace_id(),
                owner,
                offer_id,
                decision=decision,
                feedback=feedback,
                source_id=source_id,
                expected_rev=expected_rev,
                tz_offset_minutes=tz_offset_minutes,
                now=ts,
            )

        return self._run_fenced_write("respond_acceptance_offer", actor, write)

    def undo_acceptance_offer(
        self,
        owner: str,
        offer_id: str,
        *,
        source_id: str | None = None,
        expected_rev: int | None = None,
        actor: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Revert an offer's recent accept/reject decision within the 30-second undo window."""
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return undo_acceptance_offer_in_tx(
                session,
                current_workspace_id(),
                owner,
                offer_id,
                source_id=source_id,
                expected_rev=expected_rev,
                now=ts,
            )

        return self._run_fenced_write("undo_acceptance_offer", actor, write)

    def list_organizer_workspaces(self) -> list[int]:
        """Return workspace ids that currently hold organizer queue or pending offer rows."""

        def read(session: Session) -> list[int]:
            queue_ws = {
                int(ws)
                for ws in session.scalars(
                    select(SqlTaskBoardOrganizerQueue.workspace_id).distinct()
                )
            }
            offer_ws = {
                int(ws)
                for ws in session.scalars(
                    select(SqlTaskBoardAcceptanceOffer.workspace_id)
                    .where(SqlTaskBoardAcceptanceOffer.state == "pending")
                    .distinct()
                )
            }
            return sorted(queue_ws | offer_ws)

        return self._read("list_organizer_workspaces", read)

    def list_due_organizer_queues(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
        exclude: Collection[tuple[str, str]] = (),
    ) -> list[tuple[str, str]]:
        """List ``(owner_id, project_key)`` pairs due for organizer processing."""
        ts = now_ts(now)
        ws = current_workspace_id()

        def read(session: Session) -> list[tuple[str, str]]:
            stmt = select(
                SqlTaskBoardOrganizerQueue.owner_id,
                SqlTaskBoardOrganizerQueue.project_key,
            ).where(
                SqlTaskBoardOrganizerQueue.workspace_id == ws,
                or_(
                    SqlTaskBoardOrganizerQueue.dirty_rev
                    > SqlTaskBoardOrganizerQueue.processed_rev,
                    SqlTaskBoardOrganizerQueue.remaining_backlog > 0,
                ),
                SqlTaskBoardOrganizerQueue.next_due_at.is_not(None),
                SqlTaskBoardOrganizerQueue.next_due_at <= ts,
                or_(
                    SqlTaskBoardOrganizerQueue.lease_until.is_(None),
                    SqlTaskBoardOrganizerQueue.lease_until <= ts,
                ),
            )
            if exclude:
                stmt = stmt.where(
                    ~or_(
                        *(
                            and_(
                                SqlTaskBoardOrganizerQueue.owner_id == own,
                                SqlTaskBoardOrganizerQueue.project_key == pk,
                            )
                            for own, pk in exclude
                        )
                    )
                )
            rows = session.execute(
                stmt.order_by(
                    SqlTaskBoardOrganizerQueue.next_due_at.asc(),
                    SqlTaskBoardOrganizerQueue.updated_at.asc(),
                    SqlTaskBoardOrganizerQueue.owner_id.asc(),
                    SqlTaskBoardOrganizerQueue.project_key.asc(),
                ).limit(limit)
            ).all()
            return [(str(owner_id), str(proj_key)) for owner_id, proj_key in rows]

        return self._read("list_due_organizer_queues", read)

    def claim_organizer_lease(
        self,
        owner: str,
        project_key: str,
        *,
        lease_seconds: float = 120.0,
        force: bool = False,
        actor: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Acquire a lease on *(owner, project_key)* before running the organizer model."""
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any] | None:
            self._lock_owner(session, owner)
            return claim_organizer_lease_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key,
                lease_seconds=lease_seconds,
                force=force,
                now=ts,
            )

        return self._run_fenced_write("claim_organizer_lease", actor, write)

    def read_organizer_inputs(
        self,
        owner: str,
        project_key: str,
        *,
        project_owner: str | None = None,
        include_unowned_projects: bool = False,
        max_items: int = 30,
        max_asks: int = 20,
        backfill_days: int = 7,
        ignore_item_cursor: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Read bounded Ask, unlinked item, and rejection-history inputs for a project."""
        ts = now_ts(now)

        def read(session: Session) -> dict[str, Any]:
            return read_organizer_inputs_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key,
                project_owner=project_owner,
                include_unowned_projects=include_unowned_projects,
                max_items=max_items,
                max_asks=max_asks,
                backfill_days=backfill_days,
                ignore_item_cursor=ignore_item_cursor,
                now=ts,
            )

        return self._read("read_organizer_inputs", read)

    def release_organizer_lease(
        self,
        owner: str,
        project_key: str,
        *,
        lease_id: str,
        actor: str = "",
        now: datetime | None = None,
    ) -> bool:
        """Release an organizer lease on abort without advancing ``processed_rev``."""
        ts = now_ts(now)

        def write(session: Session) -> bool:
            self._lock_owner(session, owner)
            return release_organizer_lease_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key,
                lease_id=lease_id,
                now=ts,
            )

        return self._run_fenced_write("release_organizer_lease", actor, write)

    def commit_organizer_result(
        self,
        owner: str,
        project_key: str,
        *,
        lease_id: str,
        base_dirty_rev: int,
        next_due_at: float | None,
        summary_updates: Sequence[Mapping[str, Any]] = (),
        candidate_links: Sequence[Mapping[str, Any]] = (),
        candidate_groups: Sequence[Mapping[str, Any]] = (),
        project_summary: str | None = None,
        remaining_backlog: int = 0,
        item_cursor: str | None = None,
        error: str | None = None,
        actor: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Commit organizer summaries and candidate suggestions under lease fencing."""
        ts = now_ts(now)

        def write(session: Session) -> dict[str, Any]:
            self._lock_owner(session, owner)
            return commit_organizer_result_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key,
                lease_id=lease_id,
                base_dirty_rev=base_dirty_rev,
                next_due_at=next_due_at,
                summary_updates=summary_updates,
                candidate_links=candidate_links,
                candidate_groups=candidate_groups,
                project_summary=project_summary,
                remaining_backlog=remaining_backlog,
                item_cursor=item_cursor,
                error=error,
                now=ts,
            )

        return self._run_fenced_write("commit_organizer_result", actor, write)

    def disable_organizer_queue(
        self,
        owner: str,
        project_key: str,
        *,
        actor: str = "",
        now: datetime | None = None,
    ) -> bool:
        """Disable ``next_due_at`` on a single queue row without shifting sibling schedules."""
        ts = now_ts(now)

        def write(session: Session) -> bool:
            self._lock_owner(session, owner)
            return disable_organizer_queue_in_tx(
                session,
                current_workspace_id(),
                owner,
                project_key,
                now=ts,
            )

        return self._run_fenced_write("disable_organizer_queue", actor, write)

    def sync_organizer_schedule(
        self,
        owner: str,
        *,
        cadence_seconds_by_project: Mapping[str, int | None],
        default_cadence_seconds: int | None,
        actor: str = "",
        now: datetime | None = None,
    ) -> int:
        """Recompute organizer ``next_due_at`` across *owner*'s queued projects."""
        ts = now_ts(now)

        def write(session: Session) -> int:
            self._lock_owner(session, owner)
            return sync_organizer_schedule_in_tx(
                session,
                current_workspace_id(),
                owner,
                cadence_seconds_by_project=cadence_seconds_by_project,
                default_cadence_seconds=default_cadence_seconds,
                now=ts,
            )

        return self._run_fenced_write("sync_organizer_schedule", actor, write)

    def read_organizer_queue_statuses(self, owner: str) -> list[dict[str, Any]]:
        """Read per-project organizer queue status rows for settings inspection."""
        ws = current_workspace_id()

        def read(session: Session) -> list[dict[str, Any]]:
            rows = list(
                session.scalars(
                    select(SqlTaskBoardOrganizerQueue)
                    .where(
                        SqlTaskBoardOrganizerQueue.workspace_id == ws,
                        SqlTaskBoardOrganizerQueue.owner_id == owner,
                    )
                    .order_by(SqlTaskBoardOrganizerQueue.project_key.asc())
                )
            )
            return [
                {
                    "project_key": row.project_key,
                    "dirty_rev": int(row.dirty_rev),
                    "processed_rev": int(row.processed_rev),
                    "remaining_backlog": int(row.remaining_backlog),
                    "last_run_at": utc_text(row.last_run_at)
                    if row.last_run_at is not None
                    else None,
                    "next_due_at": utc_text(row.next_due_at)
                    if row.next_due_at is not None
                    else None,
                    "last_error": row.last_error,
                    "last_summary": row.last_summary,
                }
                for row in rows
            ]

        return self._read("read_organizer_queue_statuses", read)
