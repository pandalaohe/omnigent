"""Attention digests: committed-source rendering, unseen logic, and scheduled delivery."""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAttention,
    SqlTaskBoardAttentionEvent,
    SqlTaskBoardItem,
    SqlTaskBoardSource,
    workspace_scope,
)
from omnigent.entities import Conversation
from omnigent.server.attention.hub import (
    MAX_DELIVERY_TEXT_LEN,
    AttentionHub,
    in_quiet_hours,
    window_slot,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes._sessions.helpers import (
    Placement,
    _effective_placement,
    _inherited_placement,
)
from omnigent.server.routes.sessions.routes_peer import (
    _SUCCESSOR_MAX_HOPS,
    SUCCEEDED_BY_LABEL_KEY,
    effective_owner_id,
)
from omnigent.server.scheduled.rrule import RRuleSearchError
from omnigent.server.scheduled.schedule import host_ownership_key
from omnigent.server.task_board.models import OPEN_PROGRESS, utc_timestamp
from omnigent.server.task_board.references import ItemRef, SessionRef, parse_ref
from omnigent.server.task_board.settings import (
    DigestSettings,
    PersonalAttentionSettings,
    ProjectAttentionSettings,
    compute_next_digest_run,
    digest_config_snapshot,
    personal_delivery_snapshot,
    rrule_has_count,
    scan_counted_digest_occurrences,
)
from omnigent.stores import ConversationStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_snapshots import is_shadow, source_pin
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

MAX_DIGEST_INBOX_BODY_BYTES = 12 * 1024
MAX_DIGEST_SESSION_TEXT_LEN = MAX_DELIVERY_TEXT_LEN
_MAX_OCCURRENCE_SEARCH_STEPS = 64
_MAX_OCCURRENCE_TAIL_STEPS = 16
_MAX_DEDUPE_KEY_BYTES = 128

OwnedHostsFn = Callable[[Sequence[str]], Awaitable[Collection[str]]]

_REASON_LABELS = {
    "starred": "starred",
    "watched": "watched",
    "stalled": "stalled",
    "overdue": "overdue",
    "waiting_on_me": "waiting on you",
    "closed": "closed",
    "stuck": "stuck",
}


@dataclass(frozen=True)
class DigestEntry:
    ref: str
    title: str
    progress: str | None
    star: int
    reasons: tuple[str, ...]
    reason_since: float | None
    project_id: str | None
    source: str | None
    gone: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "title": self.title,
            "progress": self.progress,
            "star": self.star,
            "reasons": list(self.reasons),
            "reason_since": self.reason_since,
            "project_id": self.project_id,
            "source": self.source,
            "gone": self.gone,
        }


@dataclass(frozen=True)
class RenderedDigest:
    digest_id: str
    name: str
    target: str
    resolved_target: str | None
    would_send: bool
    empty: bool
    items: tuple[DigestEntry, ...]
    total_matched: int
    truncated_count: int
    partial: tuple[str, ...]
    title: str
    body_md: str
    session_text: str
    next_run_at: float | None
    published_sources: frozenset[str] = frozenset()
    digest_reminder_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "digest_id": self.digest_id,
            "name": self.name,
            "target": self.target,
            "resolved_target": self.resolved_target,
            "would_send": self.would_send,
            "empty": self.empty,
            "item_count": len(self.items),
            "total_matched": self.total_matched,
            "truncated_count": self.truncated_count,
            "partial": list(self.partial),
            "title": self.title,
            "body_md": self.body_md,
            "session_text": self.session_text,
            "items": [entry.to_dict() for entry in self.items],
            "next_run_at": self.next_run_at,
        }


def _safe_uuid(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        return None


def _digest_dedupe_key(prefix: str, digest_id: str, occurrence: float) -> str:
    """Return a deterministic occurrence dedupe key within the 128-byte column limit."""
    occ_int = int(occurrence)
    raw = f"{prefix}:{digest_id}:{occ_int}"
    if len(raw.encode("utf-8")) <= _MAX_DEDUPE_KEY_BYTES:
        return raw
    hashed = hashlib.sha256(digest_id.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}#sha256:{hashed}:{occ_int}"


def _is_live_session(conv: Conversation | None) -> bool:
    return (
        conv is not None
        and not conv.archived
        and conv.archived_at is None
        and not is_session_closed(conv.labels, conv.title)
    )


def _is_owned_session(
    owner: str,
    conv: Conversation | None,
    conversation_store: ConversationStore | None,
    permission_store: PermissionStore | None,
) -> bool:
    if conv is None or conversation_store is None:
        return False
    if permission_store is None:
        return owner == RESERVED_USER_LOCAL
    actual = effective_owner_id(conv, conversation_store, permission_store)
    if actual is None:
        return owner == RESERVED_USER_LOCAL
    return actual == owner


def _owned_live_session(
    owner: str,
    session_id: str,
    conversation_store: ConversationStore | None,
    permission_store: PermissionStore | None,
) -> Conversation | None:
    if conversation_store is None:
        return None
    normalized = _safe_uuid(session_id)
    if normalized is None:
        return None
    conv = conversation_store.get_conversation(normalized)
    if not _is_live_session(conv):
        return None
    if not _is_owned_session(owner, conv, conversation_store, permission_store):
        return None
    return conv


def _follow_owned_successor(
    owner: str,
    session_id: str,
    conversation_store: ConversationStore | None,
    permission_store: PermissionStore | None,
) -> str | None:
    """Follow ``omnigent.succeeded_by`` only across sessions owned by ``owner``."""
    if conversation_store is None:
        return None
    current = _safe_uuid(session_id)
    if current is None:
        return None
    seen = {current}
    for _ in range(_SUCCESSOR_MAX_HOPS + 1):
        conv = conversation_store.get_conversation(current)
        if conv is None or not _is_owned_session(
            owner, conv, conversation_store, permission_store
        ):
            return None
        successor_raw = (conv.labels or {}).get(SUCCEEDED_BY_LABEL_KEY)
        if not isinstance(successor_raw, str) or not successor_raw:
            return conv.id if _is_live_session(conv) else None
        successor = _safe_uuid(successor_raw)
        if successor is None or successor in seen:
            return None
        seen.add(successor)
        current = successor
    return None


def _effective_host_id(
    conversation_store: ConversationStore | None, conv: Conversation | None
) -> str | None:
    if conv is None or conversation_store is None:
        return None
    inherited = (
        _inherited_placement(conversation_store, conv.parent_conversation_id)
        if conv.parent_conversation_id is not None
        else Placement(None, None, None)
    )
    return _effective_placement(conv, inherited).host_id


def _project_for_owner(
    owner: str,
    project_id: str,
    project_store: ProjectStore | None,
) -> Any | None:
    if project_store is None:
        return None
    normalized = _safe_uuid(project_id)
    if normalized is None:
        return None
    project = project_store.get(normalized, user_id=owner)
    if project is None and owner == RESERVED_USER_LOCAL:
        project = project_store.get(normalized, user_id=None)
    return project


def resolve_digest_target(
    owner: str,
    target: str,
    *,
    conversation_store: ConversationStore | None,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
) -> tuple[str | None, str | None, bool]:
    """Resolve a digest target to ``(resolved_target, moved_target, is_dead)``."""
    if target == "user":
        return "user", None, False
    if target.startswith("session:"):
        sid = target.removeprefix("session:")
        live = _owned_live_session(owner, sid, conversation_store, permission_store)
        if live is not None:
            return f"session:{live.id}", None, False
        successor = _follow_owned_successor(owner, sid, conversation_store, permission_store)
        if successor is not None and successor != sid:
            moved = f"session:{successor}"
            return moved, moved, False
        return None, None, True
    if target.startswith("coordinator:"):
        project_id = target.removeprefix("coordinator:")
        project = _project_for_owner(owner, project_id, project_store)
        if project is None:
            return None, None, True
        raw_att = (project.config or {}).get("orchestration", {}).get("attention") or {}
        settings = ProjectAttentionSettings.model_validate(raw_att)
        if not settings.coordinator_session_id:
            return None, None, True
        live_coord = _follow_owned_successor(
            owner, settings.coordinator_session_id, conversation_store, permission_store
        )
        if live_coord is None:
            return None, None, True
        return f"session:{live_coord}", None, False
    return None, None, True


def _effective_anchor(digest: DigestSettings) -> float | None:
    if digest.schedule_anchor_at is not None:
        return digest.schedule_anchor_at
    if digest.next_run_at is not None:
        # Legacy COUNT rules with a queued slot but no anchor must count that slot.
        if rrule_has_count(digest.schedule.rrule):
            return max(0.0, digest.next_run_at - 1.0)
        return digest.next_run_at
    return digest.last_run_at


def _needs_arming(digest: DigestSettings) -> bool:
    if digest.paused or digest.next_run_at is not None:
        return False
    if digest.last_run_at is None:
        return True
    return (
        digest.schedule_anchor_at is not None and digest.schedule_anchor_at >= digest.last_run_at
    )


def due_occurrence(
    digest: DigestSettings,
    now: float,
    *,
    raise_on_search_error: bool = False,
) -> float | None:
    """Return the latest scheduled occurrence ``<= now`` when ``digest`` is due, else ``None``."""
    if digest.paused:
        return None
    anchor = _effective_anchor(digest)
    if digest.next_run_at is not None:
        occ = digest.next_run_at
        if occ > now:
            return None
    elif digest.last_run_at is not None:
        search_after = (
            max(digest.last_run_at, digest.schedule_anchor_at)
            if digest.schedule_anchor_at is not None
            else digest.last_run_at
        )
        nxt = compute_next_digest_run(
            digest.schedule,
            after=search_after,
            anchor=anchor,
            raise_on_search_error=raise_on_search_error,
        )
        if nxt is None or nxt > now:
            return None
        occ = nxt
    else:
        return None

    if rrule_has_count(digest.schedule.rrule) and anchor is not None:
        scan = scan_counted_digest_occurrences(
            digest.schedule,
            now=now,
            anchor=anchor,
            cursor_at=digest.schedule_cursor_at,
            count_consumed=digest.schedule_count_consumed,
        )
        if not scan.completed:
            if raise_on_search_error:
                raise RRuleSearchError("Counted RRULE scan requires chunked checkpointing")
            return None
        return scan.latest_due if scan.latest_due is not None else occ

    # Fast path when no extra occurrences were missed during downtime.
    nxt = compute_next_digest_run(
        digest.schedule,
        after=occ,
        anchor=anchor,
        raise_on_search_error=raise_on_search_error,
    )
    if nxt is None or nxt > now:
        return occ

    # Bounded binary search finds the exact latest occurrence <= now across arbitrary downtime.
    lo = nxt
    hi = now
    for _ in range(_MAX_OCCURRENCE_SEARCH_STEPS):
        if hi - lo < 1.0:
            break
        mid = lo + (hi - lo) / 2.0
        cand = compute_next_digest_run(
            digest.schedule,
            after=mid,
            anchor=anchor,
            raise_on_search_error=raise_on_search_error,
        )
        if cand is not None and cand <= now:
            lo = cand
        else:
            hi = mid

    for _ in range(_MAX_OCCURRENCE_TAIL_STEPS):
        step = compute_next_digest_run(
            digest.schedule,
            after=lo,
            anchor=anchor,
            raise_on_search_error=raise_on_search_error,
        )
        if step is None or step > now:
            return lo
        lo = step
    if raise_on_search_error:
        raise RRuleSearchError("Could not establish latest due digest occurrence")
    return lo


def _max_non_none(*values: float | None) -> float | None:
    present = [val for val in values if val is not None]
    return max(present) if present else None


def _item_closed_at(item: dict[str, Any]) -> float | None:
    for key in ("progressUpdated", "omnigent.ai:closedSeen"):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            try:
                return utc_timestamp(raw)
            except ValueError:
                continue
    return None


def _item_waiting_since(item: dict[str, Any]) -> float | None:
    waiting = item.get("omnigent.ai:waiting")
    if isinstance(waiting, dict):
        since = waiting.get("since")
        if isinstance(since, str) and since:
            try:
                return utc_timestamp(since)
            except ValueError:
                return None
    return None


def _span_session_id(entry: dict[str, Any]) -> str | None:
    raw = entry.get("session") or entry.get("session_id")
    if not isinstance(raw, str) or not raw:
        return None
    return raw.removeprefix("session:")


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    if max_bytes <= 3:
        return encoded[:max_bytes].decode("utf-8", errors="ignore")
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "…"


def _truncate_chars(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return text[:max_chars]
    return text[: max_chars - 1] + "…"


def _format_entry_md(entry: DigestEntry) -> str:
    reasons_text = ", ".join(_REASON_LABELS.get(r, r) for r in entry.reasons)
    star_prefix = "★ " if entry.star > 0 else ("(muted) " if entry.star < 0 else "")
    title = entry.title.replace("\n", " ").strip()
    if len(title) > 160:
        title = title[:157] + "..."
    return f"- {star_prefix}`{entry.ref}` {title} ({reasons_text})"


def _format_entry_short(entry: DigestEntry) -> str:
    reasons_text = ",".join(entry.reasons)
    title = entry.title.replace("\n", " ").strip()
    if len(title) > 64:
        title = title[:61] + "..."
    return f"{entry.ref} {title} [{reasons_text}]"


def _render_body_md(
    name: str,
    entries: Sequence[DigestEntry],
    *,
    total_matched: int,
    partial: Sequence[str],
    max_bytes: int = MAX_DIGEST_INBOX_BODY_BYTES,
) -> tuple[str, int]:
    """Render Markdown digest strictly within ``max_bytes`` UTF-8 bytes with ``+N more``."""
    header_lines = [f"# {name}"]
    if partial:
        header_lines.append(f"> Partial: skipped sources: {', '.join(partial)}")
    header = "\n".join(header_lines)
    if not entries:
        body = f"{header}\n\nNo matching items."
        return _truncate_utf8(body, max_bytes), 0

    header_bytes = len(header.encode("utf-8"))
    if header_bytes >= max_bytes:
        return _truncate_utf8(header, max_bytes), total_matched

    lines: list[str] = []
    used = header_bytes + 2  # "\n\n"
    included = 0
    for idx, entry in enumerate(entries):
        line = _format_entry_md(entry)
        line_bytes = len(line.encode("utf-8"))
        sep = 1 if lines else 0
        remaining_after = total_matched - (idx + 1)
        footer_reserve = len(f"\n\n+{remaining_after} more".encode()) if remaining_after > 0 else 0
        if used + sep + line_bytes + footer_reserve > max_bytes:
            if not lines:
                # Guarantee room for at least the footer and a truncated first line when possible.
                avail = max_bytes - used - footer_reserve
                if avail >= 16:
                    lines.append(_truncate_utf8(line, avail))
                    included += 1
            break
        lines.append(line)
        used += sep + line_bytes
        included += 1

    omitted = max(0, total_matched - included)
    parts = [header]
    if lines:
        parts.append("\n".join(lines))
    if omitted > 0:
        parts.append(f"+{omitted} more")
    rendered = "\n\n".join(parts)
    if len(rendered.encode("utf-8")) > max_bytes:
        rendered = _truncate_utf8(rendered, max_bytes)
    return rendered, omitted


def _render_session_text(
    name: str,
    entries: Sequence[DigestEntry],
    *,
    total_matched: int,
    partial: Sequence[str],
    max_chars: int = MAX_DIGEST_SESSION_TEXT_LEN,
) -> str:
    """Render concise wake delivery text within ``MAX_DELIVERY_TEXT_LEN`` characters."""
    prefix = f"Digest '{name}'"
    if partial:
        prefix += f" (partial: skipped {', '.join(partial)})"
    if not entries:
        return _truncate_chars(f"{prefix}: no matching items.", max_chars)

    header = f"{prefix} ({total_matched}):"
    if len(header) >= max_chars:
        return _truncate_chars(header, max_chars)

    parts: list[str] = [header]
    used = len(header)
    included = 0
    for idx, entry in enumerate(entries):
        item_str = _format_entry_short(entry)
        sep = " | " if included > 0 else " "
        remaining_after = total_matched - (idx + 1)
        footer = f" (+{remaining_after} more)" if remaining_after > 0 else ""
        if used + len(sep) + len(item_str) + len(footer) > max_chars:
            if included == 0:
                avail = max_chars - used - len(sep) - len(footer)
                if avail >= 16:
                    parts.append(sep + _truncate_chars(item_str, avail))
                    included += 1
            break
        parts.append(sep + item_str)
        used += len(sep) + len(item_str)
        included += 1

    omitted = max(0, total_matched - included)
    if omitted > 0:
        parts.append(f" (+{omitted} more)")
    return _truncate_chars("".join(parts), max_chars)


def render_digest(
    owner: str,
    digest: DigestSettings,
    *,
    task_board_store: TaskBoardStore,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
    hub: AttentionHub | None = None,
    now: float | None = None,
) -> RenderedDigest:
    """Render ``digest`` from committed sources without mutating run state or sending."""
    ts = time.time() if now is None else float(now)
    include_set = set(digest.include)
    scope_sources = set(digest.scope.sources) if digest.scope.sources else None
    scope_projects = set(digest.scope.projects) if digest.scope.projects else None

    def read_snapshot(
        session: Session,
    ) -> tuple[
        dict[str, dict[str, Any]],
        dict[str, float],
        dict[tuple[str, str], float],
        list[dict[str, Any]],
        list[str],
        frozenset[str],
    ]:
        att_rows = session.scalars(
            select(SqlTaskBoardAttention).where(
                *task_board_store._scope(SqlTaskBoardAttention, owner)
            )
        )
        annotations: dict[str, dict[str, Any]] = {}
        for row in att_rows:
            annotations[row.ref] = {
                "ref": row.ref,
                "star": row.star,
                "star_actor": row.star_actor,
                "star_at": row.star_at,
                "watch": row.watch,
                "watch_reason": row.watch_reason,
                "expected_by": row.expected_by,
                "snooze_until": row.snooze_until,
                "snooze_on_activity": row.snooze_on_activity,
                "pinned_note": row.pinned_note,
                "pinned_actor": row.pinned_actor,
                "checklist": row.checklist,
                "updated_at": row.updated_at,
            }
        event_rows = session.execute(
            select(
                SqlTaskBoardAttentionEvent.ref,
                SqlTaskBoardAttentionEvent.kind,
                func.max(SqlTaskBoardAttentionEvent.time),
            )
            .where(*task_board_store._scope(SqlTaskBoardAttentionEvent, owner))
            .group_by(SqlTaskBoardAttentionEvent.ref, SqlTaskBoardAttentionEvent.kind)
        ).all()
        latest_any: dict[str, float] = {}
        latest_by_kind: dict[tuple[str, str], float] = {}
        for ref_key, kind, max_time in event_rows:
            if max_time is None:
                continue
            ftime = float(max_time)
            latest_by_kind[(ref_key, kind)] = ftime
            prev = latest_any.get(ref_key)
            if prev is None or ftime > prev:
                latest_any[ref_key] = ftime

        # Read sources and committed items in the exact same transaction snapshot so
        # source presence and publication state cannot drift between queries.
        visible: list[str] = []
        partial_ids: set[str] = set()
        seen_sources: set[str] = set()
        for source in session.scalars(
            select(SqlTaskBoardSource).where(
                *task_board_store._scope(SqlTaskBoardSource, owner),
                SqlTaskBoardSource.source_id != "",
            )
        ):
            if scope_sources is not None and source.source_id not in scope_sources:
                continue
            if is_shadow(source) and scope_sources is None:
                continue
            seen_sources.add(source.source_id)
            if source_pin(source)["phase"] == "staging":
                partial_ids.add(source.source_id)
            else:
                visible.append(source.source_id)
        if scope_sources is not None:
            partial_ids.update(scope_sources - seen_sources)

        annotation_only = bool(include_set) and include_set <= {"starred", "watched"}
        statement = select(SqlTaskBoardItem).where(
            *task_board_store._scope(SqlTaskBoardItem, owner),
            SqlTaskBoardItem.source_id.in_(visible),
        )
        if annotation_only:
            item_refs: set[tuple[str, str]] = set()
            for ref_key, att in annotations.items():
                if not (att["star"] > 0 or att["watch"]):
                    continue
                parsed = parse_ref(ref_key)
                if isinstance(parsed, ItemRef):
                    if scope_sources is None or parsed.source_id in scope_sources:
                        item_refs.add((parsed.source_id, parsed.uid))
            rows = []
            identities = sorted(item_refs)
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
                                    for source_id, item_uid in identities[offset : offset + 250]
                                )
                            )
                        )
                    )
                )
        else:
            if "closed" not in include_set and not (include_set & {"starred", "watched"}):
                statement = statement.where(SqlTaskBoardItem.progress.in_(set(OPEN_PROGRESS)))
            rows = list(session.scalars(statement))

        entries = task_board_store._entries(session, owner, rows, history=False)
        return (
            annotations,
            latest_any,
            latest_by_kind,
            entries,
            sorted(partial_ids),
            frozenset(visible),
        )

    (
        annotations,
        latest_any_event,
        latest_event_by_kind,
        committed_items,
        partial,
        published_sources,
    ) = task_board_store._read("read_digest_snapshot", read_snapshot)

    partial_set = set(partial)
    by_ref = {f"{item['omnigent.ai:source']}/{item['uid']}": item for item in committed_items}

    project_settings_cache: dict[str | None, dict[str, Any]] = {}
    session_cache: dict[str, Conversation | None] = {}

    def lookup_session(sid: str) -> Conversation | None:
        normalized = _safe_uuid(sid)
        if normalized is None:
            return None
        if normalized not in session_cache:
            if conversation_store is None:
                session_cache[normalized] = None
            else:
                conv = conversation_store.get_conversation(normalized)
                session_cache[normalized] = (
                    conv
                    if _is_owned_session(owner, conv, conversation_store, permission_store)
                    else None
                )
        return session_cache[normalized]

    def lookup_project_settings(project_id: str | None) -> dict[str, Any]:
        if project_id not in project_settings_cache:
            proj = _project_for_owner(owner, project_id, project_store) if project_id else None
            raw_att = (
                (proj.config or {}).get("orchestration", {}).get("attention") if proj else None
            )
            project_settings_cache[project_id] = ProjectAttentionSettings.model_validate(
                raw_att or {}
            ).model_dump()
        return project_settings_cache[project_id]

    def default_att(ref_key: str) -> dict[str, Any]:
        return {
            "ref": ref_key,
            "star": 0,
            "star_actor": None,
            "star_at": None,
            "watch": False,
            "watch_reason": None,
            "expected_by": None,
            "snooze_until": None,
            "snooze_on_activity": False,
            "pinned_note": None,
            "pinned_actor": None,
            "checklist": [],
            "updated_at": None,
        }

    cutoff = digest.last_run_at if digest.unseen_only else None
    matched_entries: list[DigestEntry] = []

    for ref_key in sorted(set(by_ref) | set(annotations)):
        parsed = parse_ref(ref_key)
        if isinstance(parsed, ItemRef):
            if parsed.source_id in partial_set:
                continue
            if scope_sources is not None and parsed.source_id not in scope_sources:
                continue
        elif isinstance(parsed, SessionRef):
            if scope_sources is not None:
                continue
        else:
            continue

        item = by_ref.get(ref_key)
        conversation = (
            lookup_session(parsed.session_id) if isinstance(parsed, SessionRef) else None
        )
        group: str | None = None
        if item is not None:
            raw_project = item.get("omnigent.ai:project")
            if isinstance(raw_project, str) and raw_project and not raw_project.startswith("src:"):
                group = raw_project
            else:
                raw_group = item.get("omnigent.ai:group")
                if isinstance(raw_group, dict) and isinstance(raw_group.get("id"), str):
                    group = raw_group["id"] or None
        elif conversation is not None:
            group = conversation.project_id

        if scope_projects is not None and group not in scope_projects:
            continue

        # Determine the responsible session for session_kind filtering and stall evaluation.
        worker: Conversation | None = None
        if item is not None:
            item_owner = item.get("omnigent.ai:owner")
            if isinstance(item_owner, str) and item_owner.startswith("session:"):
                worker = lookup_session(item_owner.removeprefix("session:"))
        responsible_session = worker or conversation
        if responsible_session is None and item is not None:
            worked_by = item.get("omnigent.ai:workedBy")
            if isinstance(worked_by, list):
                for span in reversed(worked_by):
                    if not isinstance(span, dict):
                        continue
                    sid = _span_session_id(span)
                    if sid:
                        cand = lookup_session(sid)
                        if cand is not None:
                            responsible_session = cand
                            break

        if digest.session_kind != "all":
            if responsible_session is None:
                continue
            is_child = responsible_session.parent_conversation_id is not None
            if digest.session_kind == "root" and is_child:
                continue
            if digest.session_kind == "child" and not is_child:
                continue

        data = annotations.get(ref_key) or default_att(ref_key)
        settings = lookup_project_settings(group)
        expected = AttentionStore.effective_expected_by(data, item, settings)
        gone = (
            (item is None)
            if isinstance(parsed, ItemRef)
            else bool(conversation_store is not None and conversation is None)
        ) or bool(item and item.get("omnigent.ai:gone"))
        opened = bool(item and item["progress"] in OPEN_PROGRESS and not gone) or bool(
            conversation and not conversation.archived
        )

        item_updated = 0.0
        if item is not None and isinstance(item.get("updated"), str):
            try:
                item_updated = utc_timestamp(item["updated"])
            except ValueError:
                item_updated = 0.0
        last_activity = max(
            item_updated,
            worker.updated_at if worker is not None else 0.0,
            conversation.updated_at if conversation is not None else 0.0,
        )

        snooze_until = data["snooze_until"]
        snoozed = snooze_until is not None and snooze_until > ts
        if snoozed and data["snooze_on_activity"]:
            snooze_event_time = latest_event_by_kind.get((ref_key, "snooze"), 0.0)
            if last_activity > snooze_event_time:
                snoozed = False

        reason_times: dict[str, float | None] = {}

        if "starred" in include_set and data["star"] > 0:
            reason_times["starred"] = _max_non_none(
                data["star_at"],
                latest_event_by_kind.get((ref_key, "star")),
            )

        if "watched" in include_set and data["watch"]:
            reason_times["watched"] = _max_non_none(
                latest_any_event.get(ref_key),
                data["updated_at"],
            )

        overdue = opened and not snoozed and expected is not None and expected < ts
        if "overdue" in include_set and overdue:
            reason_times["overdue"] = _max_non_none(
                expected, latest_event_by_kind.get((ref_key, "expect"))
            )

        item_waiting = bool(
            item
            and isinstance(item.get("omnigent.ai:waiting"), dict)
            and item["omnigent.ai:waiting"].get("on") == "user"
            and opened
        )
        session_waiting = bool(conversation and conversation.pending_elicitation_count and opened)
        if "waiting_on_me" in include_set and not snoozed and (item_waiting or session_waiting):
            reason_times["waiting_on_me"] = (
                _item_waiting_since(item) if item_waiting and item is not None else None
            )

        interval = settings.get("stall_after_minutes", 120) * 60
        active_session = worker or conversation
        elapsed = ts - last_activity
        stalled = (
            opened
            and not snoozed
            and data["star"] != -1
            and bool(
                interval
                and (elapsed >= interval or overdue)
                and active_session is not None
                and not active_session.archived
                and active_session.live_status not in {"running", "waiting"}
                and not active_session.background_work_running
                and not active_session.pending_elicitation_count
                and not (item and item.get("omnigent.ai:waiting"))
            )
        )
        if stalled:
            stall_starts: list[float] = []
            if elapsed >= interval:
                stall_starts.append(last_activity + interval)
            if overdue and expected is not None:
                stall_starts.append(expected)
            if "stalled" in include_set and stall_starts:
                reason_times["stalled"] = min(stall_starts)
            stuck_threshold = interval * max(1, settings.get("max_nudges", 2))
            if "stuck" in include_set and elapsed >= stuck_threshold:
                reason_times["stuck"] = last_activity + stuck_threshold

        if (
            "closed" in include_set
            and item is not None
            and not gone
            and item["progress"] not in OPEN_PROGRESS
        ):
            reason_times["closed"] = _item_closed_at(item)

        if not reason_times:
            continue

        if not digest.unseen_only:
            item_cutoff = None
        elif isinstance(parsed, ItemRef) and parsed.source_id in digest.partial_cutoffs:
            item_cutoff = digest.partial_cutoffs[parsed.source_id]
        else:
            item_cutoff = cutoff

        if item_cutoff is not None:
            qualifying = {
                reason: since
                for reason, since in reason_times.items()
                if since is not None and since > item_cutoff
            }
            if not qualifying:
                continue
        else:
            qualifying = reason_times

        ordered_reasons = tuple(r for r in digest.include if r in qualifying)
        reason_since = _max_non_none(*qualifying.values())
        title = (
            str(item.get("title") or ref_key)
            if item is not None
            else (
                conversation.title if conversation is not None and conversation.title else ref_key
            )
        )
        matched_entries.append(
            DigestEntry(
                ref=ref_key,
                title=title,
                progress=str(item["progress"]) if item is not None else None,
                star=int(data["star"]),
                reasons=ordered_reasons,
                reason_since=reason_since,
                project_id=group,
                source=parsed.source_id if isinstance(parsed, ItemRef) else None,
                gone=gone,
            )
        )

    matched_entries.sort(key=lambda e: (-e.star, -(e.reason_since or 0.0), e.ref))
    total_matched = len(matched_entries)
    capped = tuple(matched_entries[: digest.max_items])
    body_md, omitted_md = _render_body_md(
        digest.name, capped, total_matched=total_matched, partial=partial
    )
    session_text = _render_session_text(
        digest.name, capped, total_matched=total_matched, partial=partial
    )
    resolved_target, _moved, _dead = resolve_digest_target(
        owner,
        digest.target,
        conversation_store=conversation_store,
        permission_store=permission_store,
        project_store=project_store,
    )
    digest_reminders = (
        hub.list_pending_digest_deliveries(owner, resolved_target, now=ts)
        if hub is not None and resolved_target is not None
        else []
    )
    included_reminder_ids: list[str] = []
    if digest_reminders:
        if resolved_target == "user":
            rem_header = "\n\n### Reminders"
            base_body = body_md
            fitted_lines: list[str] = []
            included_items: list[Any] = []
            for d in digest_reminders:
                raw_line = f"- `{d.ref}`: {d.text}" if d.ref else f"- {d.text}"
                prefix_block = (
                    base_body
                    + rem_header
                    + "\n"
                    + ("\n".join(fitted_lines) + "\n" if fitted_lines else "")
                )
                remaining_bytes = MAX_DIGEST_INBOX_BODY_BYTES - len(prefix_block.encode("utf-8"))
                if remaining_bytes < 24:
                    break
                line = raw_line
                if len(line.encode("utf-8")) > remaining_bytes:
                    if fitted_lines:
                        continue
                    line = _truncate_utf8(raw_line, remaining_bytes)
                fitted_lines.append(line)
                included_items.append(d)
                included_reminder_ids.append(d.id)
            if fitted_lines:
                body_md = base_body + rem_header + "\n" + "\n".join(fitted_lines)
                rem_summary = " | Reminders: " + "; ".join(
                    f"{d.ref}: {d.text}" if d.ref else d.text for d in included_items
                )
                session_text = _truncate_chars(
                    session_text + rem_summary, MAX_DIGEST_SESSION_TEXT_LEN
                )
        else:
            prefix = " | Reminders: "
            base_text = session_text
            fitted_parts: list[str] = []
            included_items = []
            max_single_part = 240
            for d in digest_reminders:
                raw_part = f"{d.ref}: {d.text}" if d.ref else d.text
                sep = "; " if fitted_parts else ""
                used = len(base_text) + len(prefix) + len("; ".join(fitted_parts)) + len(sep)
                remaining = MAX_DIGEST_SESSION_TEXT_LEN - used
                if remaining < 16:
                    break
                part = (
                    _truncate_chars(raw_part, min(remaining, max_single_part))
                    if len(raw_part) > max_single_part or len(raw_part) > remaining
                    else raw_part
                )
                if len(part) > remaining:
                    if fitted_parts:
                        continue
                    part = _truncate_chars(raw_part, remaining)
                fitted_parts.append(part)
                included_items.append(d)
                included_reminder_ids.append(d.id)
            if fitted_parts:
                session_text = base_text + prefix + "; ".join(fitted_parts)
                rem_lines = [
                    f"- `{d.ref}`: {d.text}" if d.ref else f"- {d.text}" for d in included_items
                ]
                body_md = _truncate_utf8(
                    body_md + "\n\n### Reminders\n" + "\n".join(rem_lines),
                    MAX_DIGEST_INBOX_BODY_BYTES,
                )
    empty = total_matched == 0 and not included_reminder_ids
    would_send = (not empty) or (not digest.skip_empty)
    return RenderedDigest(
        digest_id=digest.id,
        name=digest.name,
        target=digest.target,
        resolved_target=resolved_target,
        would_send=would_send,
        empty=empty,
        items=capped,
        total_matched=total_matched,
        truncated_count=omitted_md,
        partial=tuple(partial),
        title=digest.name,
        body_md=body_md,
        session_text=session_text,
        next_run_at=digest.next_run_at
        if digest.next_run_at is not None
        else compute_next_digest_run(
            digest.schedule,
            after=ts,
            anchor=digest.schedule_anchor_at if digest.schedule_anchor_at is not None else ts,
        ),
        published_sources=published_sources,
        digest_reminder_ids=tuple(included_reminder_ids),
    )


def _digest_host_key(
    workspace_id: int,
    owner: str,
    target: str,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    project_store: ProjectStore | None,
) -> str:
    if target == "user":
        return host_ownership_key(workspace_id, None)
    with workspace_scope(workspace_id):
        resolved, _, _ = resolve_digest_target(
            owner,
            target,
            conversation_store=conversation_store,
            permission_store=permission_store,
            project_store=project_store,
        )
        if resolved is None or not resolved.startswith("session:"):
            return host_ownership_key(workspace_id, None)
        sid = _safe_uuid(resolved.removeprefix("session:"))
        conv = conversation_store.get_conversation(sid) if sid is not None else None
        host = _effective_host_id(conversation_store, conv)
    return host_ownership_key(workspace_id, host)


def _pause_dead_digest(
    *,
    owner: str,
    personal: PersonalAttentionSettings,
    digest: DigestSettings,
    occurrence: float,
    user_preferences_store: Any,
    inbox_item_store: InboxItemStore | None,
) -> bool:
    title = "Digest paused: target unavailable"
    body_md = (
        f"Digest `{digest.name}` (`{digest.id}`) for `{digest.target}` was paused because "
        "its target session or project coordinator is archived or unavailable with no successor."
    )
    dedupe_key = _digest_dedupe_key("dead-target:digest", digest.id, occurrence)
    pref_engine = getattr(user_preferences_store, "_engine", None)
    same_engine_inbox = (
        inbox_item_store
        if isinstance(inbox_item_store, SqlAlchemyInboxItemStore)
        and pref_engine is not None
        and inbox_item_store._engine is pref_engine
        else None
    )
    if same_engine_inbox is None:
        _logger.warning(
            "Transactional Inbox store unavailable; deferring dead-target pause for digest %s",
            digest.id,
        )
        return False

    def _write_notice(session: Session) -> None:
        same_engine_inbox.create_system_in_transaction(
            session,
            user_id=owner,
            title=title,
            body_md=body_md,
            dedupe_key=dedupe_key,
        )

    return bool(
        user_preferences_store.update_digest_runtime(
            owner,
            digest.id,
            expected_last_run_at=digest.last_run_at,
            expected_next_run_at=digest.next_run_at,
            expected_schedule_anchor_at=digest.schedule_anchor_at,
            expected_target=digest.target,
            expected_paused=False,
            expected_digest_config=digest_config_snapshot(digest),
            expected_personal_delivery=personal_delivery_snapshot(personal),
            paused=True,
            on_change=_write_notice,
        )
    )


def _run_one_digest(
    *,
    owner: str,
    personal: PersonalAttentionSettings,
    digest: DigestSettings,
    now: float,
    hub: AttentionHub,
    task_board_store: TaskBoardStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    project_store: ProjectStore | None,
    inbox_item_store: InboxItemStore | None,
    user_preferences_store: Any,
) -> bool:
    expected_config = digest_config_snapshot(digest)
    expected_delivery = personal_delivery_snapshot(personal)

    # Arm legacy or search-deferred digests without next_run_at so they fire at their next slot.
    if _needs_arming(digest):
        anchor = digest.schedule_anchor_at if digest.schedule_anchor_at is not None else now
        search_after = max(now, anchor)
        arm_cursor = digest.schedule_cursor_at
        arm_consumed = digest.schedule_count_consumed
        try:
            if rrule_has_count(digest.schedule.rrule):
                scan = scan_counted_digest_occurrences(
                    digest.schedule,
                    now=search_after,
                    anchor=anchor,
                    cursor_at=arm_cursor,
                    count_consumed=arm_consumed,
                )
                arm_cursor = scan.cursor_at
                arm_consumed = scan.count_consumed
                if not scan.completed:
                    user_preferences_store.update_digest_runtime(
                        owner,
                        digest.id,
                        expected_last_run_at=digest.last_run_at,
                        expected_next_run_at=None,
                        expected_schedule_anchor_at=digest.schedule_anchor_at,
                        expected_schedule_cursor_at=digest.schedule_cursor_at,
                        expected_schedule_count_consumed=digest.schedule_count_consumed,
                        expected_paused=False,
                        expected_digest_config=expected_config,
                        expected_personal_delivery=expected_delivery,
                        schedule_anchor_at=anchor,
                        schedule_cursor_at=arm_cursor,
                        schedule_count_consumed=arm_consumed,
                    )
                    return False
                armed_next = scan.next_after
            else:
                armed_next = compute_next_digest_run(
                    digest.schedule, after=search_after, anchor=anchor, raise_on_search_error=True
                )
        except RRuleSearchError:
            _logger.warning("RRULE search limit while arming digest %s; retrying later", digest.id)
            return False
        arm_kwargs: dict[str, Any] = {
            "expected_last_run_at": digest.last_run_at,
            "expected_next_run_at": None,
            "expected_schedule_anchor_at": digest.schedule_anchor_at,
            "expected_schedule_cursor_at": digest.schedule_cursor_at,
            "expected_schedule_count_consumed": digest.schedule_count_consumed,
            "expected_paused": False,
            "expected_digest_config": expected_config,
            "expected_personal_delivery": expected_delivery,
            "next_run_at": armed_next,
            "schedule_anchor_at": anchor,
            "schedule_cursor_at": arm_cursor,
            "schedule_count_consumed": arm_consumed,
        }
        if armed_next is None:
            arm_kwargs["paused"] = True
        user_preferences_store.update_digest_runtime(owner, digest.id, **arm_kwargs)
        return False

    anchor = _effective_anchor(digest)
    if anchor is None:
        anchor = now

    new_cursor = digest.schedule_cursor_at
    new_consumed = digest.schedule_count_consumed
    if rrule_has_count(digest.schedule.rrule):
        if digest.next_run_at is not None and digest.next_run_at > now:
            return False
        try:
            scan = scan_counted_digest_occurrences(
                digest.schedule,
                now=now,
                anchor=anchor,
                cursor_at=digest.schedule_cursor_at,
                count_consumed=digest.schedule_count_consumed,
            )
        except RRuleSearchError:
            _logger.warning("RRULE search limit scanning counted digest %s; deferring", digest.id)
            return False
        if not scan.completed:
            user_preferences_store.update_digest_runtime(
                owner,
                digest.id,
                expected_last_run_at=digest.last_run_at,
                expected_next_run_at=digest.next_run_at,
                expected_schedule_anchor_at=digest.schedule_anchor_at,
                expected_schedule_cursor_at=digest.schedule_cursor_at,
                expected_schedule_count_consumed=digest.schedule_count_consumed,
                expected_paused=False,
                expected_digest_config=expected_config,
                expected_personal_delivery=expected_delivery,
                schedule_anchor_at=anchor,
                schedule_cursor_at=scan.cursor_at,
                schedule_count_consumed=scan.count_consumed,
            )
            return False
        occ = scan.latest_due
        if occ is None:
            if digest.next_run_at is not None and digest.next_run_at <= now:
                # Rule is already exhausted; pause without firing an extra run.
                user_preferences_store.update_digest_runtime(
                    owner,
                    digest.id,
                    expected_last_run_at=digest.last_run_at,
                    expected_next_run_at=digest.next_run_at,
                    expected_schedule_anchor_at=digest.schedule_anchor_at,
                    expected_schedule_cursor_at=digest.schedule_cursor_at,
                    expected_schedule_count_consumed=digest.schedule_count_consumed,
                    expected_paused=False,
                    expected_digest_config=expected_config,
                    expected_personal_delivery=expected_delivery,
                    next_run_at=scan.next_after,
                    schedule_anchor_at=anchor,
                    schedule_cursor_at=scan.cursor_at,
                    schedule_count_consumed=scan.count_consumed,
                    paused=scan.next_after is None,
                )
            return False
        new_next = scan.next_after
        new_cursor = scan.cursor_at
        new_consumed = scan.count_consumed
    else:
        try:
            occ = due_occurrence(digest, now, raise_on_search_error=True)
        except RRuleSearchError:
            _logger.warning(
                "RRULE search limit while finding due occurrence for digest %s; deferring",
                digest.id,
            )
            return False
        if occ is None:
            return False
        try:
            new_next = compute_next_digest_run(
                digest.schedule, after=now, anchor=anchor, raise_on_search_error=True
            )
        except RRuleSearchError:
            _logger.warning(
                "RRULE search limit computing next occurrence for digest %s; deferring",
                digest.id,
            )
            return False

    # User digests respect quiet hours: hold without advancing until quiet hours end.
    if digest.target == "user" and in_quiet_hours(now, personal):
        return False

    resolved_target, moved_target, is_dead = resolve_digest_target(
        owner,
        digest.target,
        conversation_store=conversation_store,
        permission_store=permission_store,
        project_store=project_store,
    )
    if is_dead or resolved_target is None:
        try:
            _pause_dead_digest(
                owner=owner,
                personal=personal,
                digest=digest,
                occurrence=occ,
                user_preferences_store=user_preferences_store,
                inbox_item_store=inbox_item_store,
            )
        except Exception:
            _logger.warning(
                "Could not pause dead-target digest %s for %s with Inbox notice",
                digest.id,
                owner,
                exc_info=True,
            )
        return False

    rendered = render_digest(
        owner,
        digest,
        task_board_store=task_board_store,
        conversation_store=conversation_store,
        permission_store=permission_store,
        project_store=project_store,
        hub=hub,
        now=now,
    )
    dedupe_key = _digest_dedupe_key("digest", digest.id, occ)
    pref_engine = getattr(user_preferences_store, "_engine", None)
    new_partial_cutoffs: dict[str, float | None] = {}
    if digest.unseen_only:
        # Retain previously tracked cutoffs until this snapshot confirms publication.
        for source_id, prev_cutoff in digest.partial_cutoffs.items():
            if (
                source_id not in rendered.published_sources
                and isinstance(source_id, str)
                and 1 <= len(source_id) <= 64
            ):
                new_partial_cutoffs[source_id] = prev_cutoff
        for source_id in rendered.partial:
            if not isinstance(source_id, str) or not 1 <= len(source_id) <= 64:
                continue
            if source_id not in new_partial_cutoffs:
                new_partial_cutoffs[source_id] = digest.partial_cutoffs.get(
                    source_id, digest.last_run_at
                )
        if len(new_partial_cutoffs) > 64:
            _logger.warning(
                "Partial source cutoffs exceed cap (%d) for digest %s; deferring advancement",
                len(new_partial_cutoffs),
                digest.id,
            )
            return False
    update_kwargs: dict[str, Any] = {
        "expected_last_run_at": digest.last_run_at,
        "expected_next_run_at": digest.next_run_at,
        "expected_schedule_anchor_at": digest.schedule_anchor_at,
        "expected_schedule_cursor_at": digest.schedule_cursor_at,
        "expected_schedule_count_consumed": digest.schedule_count_consumed,
        "expected_paused": False,
        "expected_digest_config": expected_config,
        "expected_personal_delivery": expected_delivery,
        "last_run_at": now,
        "next_run_at": new_next,
        "schedule_anchor_at": anchor,
        "schedule_cursor_at": new_cursor,
        "schedule_count_consumed": new_consumed,
        "partial_cutoffs": new_partial_cutoffs,
    }
    if moved_target is not None:
        update_kwargs["target"] = moved_target
    if new_next is None:
        update_kwargs["paused"] = True

    if not rendered.would_send:
        return bool(
            user_preferences_store.update_digest_runtime(owner, digest.id, **update_kwargs)
        )

    if resolved_target == "user":
        if inbox_item_store is None:
            _logger.warning("Inbox store unavailable; deferring user digest %s", digest.id)
            return False
        same_engine_inbox = (
            inbox_item_store
            if isinstance(inbox_item_store, SqlAlchemyInboxItemStore)
            and pref_engine is not None
            and inbox_item_store._engine is pref_engine
            else None
        )
        if same_engine_inbox is None:
            _logger.warning(
                "Transactional Inbox store mismatch; deferring user digest %s", digest.id
            )
            return False

        def write_inbox(session: Session) -> None:
            same_engine_inbox.create_system_in_transaction(
                session,
                user_id=owner,
                title=rendered.title,
                body_md=rendered.body_md,
                dedupe_key=dedupe_key,
            )
            if rendered.digest_reminder_ids and hub._engine is pref_engine:
                delivered = hub.mark_digest_deliveries_delivered_in_session(
                    session,
                    owner,
                    rendered.digest_reminder_ids,
                    batch_id=dedupe_key,
                    now=now,
                )
                if delivered:
                    from omnigent.server.attention.reminders import ReminderStore

                    rem_store = ReminderStore(hub.storage_location, hub=hub)
                    rem_store.on_deliveries_finalized_in_session(session, delivered, now=now)

        return bool(
            user_preferences_store.update_digest_runtime(
                owner, digest.id, on_change=write_inbox, **update_kwargs
            )
        )

    # Session-targeted delivery goes through the schedule hub (windowed & capped).
    slot = window_slot(occ, personal.window_minutes)
    same_engine_hub = pref_engine is not None and hub._engine is pref_engine
    if not same_engine_hub:
        _logger.warning("Transactional hub store mismatch; deferring session digest %s", digest.id)
        return False

    def write_delivery(session: Session) -> None:
        digest_deliv = hub.enqueue_in_session(
            session,
            owner=owner,
            target=resolved_target,
            kind="digest",
            text=rendered.session_text,
            due_at=occ,
            window_at=slot,
            urgency="normal",
            mode="wake",
            dedupe_key=dedupe_key,
            created_actor="system",
            now=now,
        )
        if rendered.digest_reminder_ids:
            reserved = hub.reserve_digest_deliveries_in_session(
                session,
                owner,
                rendered.digest_reminder_ids,
                batch_id=digest_deliv.id,
                now=now,
            )
            if reserved:
                from omnigent.server.attention.reminders import ReminderStore

                rem_store = ReminderStore(hub.storage_location, hub=hub)
                rem_store.record_digest_batch_items_in_session(
                    session,
                    workspace_id=digest_deliv.workspace_id,
                    owner=owner,
                    digest_delivery_id=digest_deliv.id,
                    reminder_delivery_ids=[d.id for d in reserved],
                    now=now,
                )

    return bool(
        user_preferences_store.update_digest_runtime(
            owner, digest.id, on_change=write_delivery, **update_kwargs
        )
    )


async def process_due_digests(
    now: float,
    *,
    hub: AttentionHub,
    task_board_store: TaskBoardStore | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    project_store: ProjectStore | None,
    inbox_item_store: InboxItemStore | None,
    user_preferences_store: Any | None,
    owned_hosts: OwnedHostsFn,
    all_workspaces: bool = True,
) -> int:
    """Evaluate all due digests owned by this replica and enqueue or post them."""
    import asyncio

    if user_preferences_store is None or task_board_store is None:
        return 0
    if not hasattr(user_preferences_store, "attention_digest_owners"):
        return 0

    owners = await asyncio.to_thread(
        user_preferences_store.attention_digest_owners, all_workspaces=all_workspaces
    )
    if not owners:
        return 0

    candidates: list[tuple[int, str, PersonalAttentionSettings, DigestSettings]] = []
    for workspace_id, owner_id, personal in owners:
        for digest in personal.digests:
            if digest.paused:
                continue
            needs_arm = _needs_arming(digest)
            try:
                if needs_arm:
                    is_due = True
                elif digest.next_run_at is not None:
                    is_due = digest.next_run_at <= now
                else:
                    is_due = due_occurrence(digest, now) is not None
            except Exception:
                _logger.warning(
                    "Digest schedule check failed for owner=%s digest=%s",
                    owner_id,
                    digest.id,
                    exc_info=True,
                )
                continue
            if is_due:
                candidates.append((workspace_id, owner_id, personal, digest))
    if not candidates:
        return 0

    def _resolve_host_keys(
        rows: list[tuple[int, str, PersonalAttentionSettings, DigestSettings]],
    ) -> dict[int, str]:
        resolved_keys: dict[int, str] = {}
        for idx, (ws_id, owner_id, _personal, digest) in enumerate(rows):
            try:
                resolved_keys[idx] = _digest_host_key(
                    ws_id,
                    owner_id,
                    digest.target,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    project_store=project_store,
                )
            except Exception:
                _logger.warning(
                    "Digest host key resolution failed for owner=%s digest=%s",
                    owner_id,
                    digest.id,
                    exc_info=True,
                )
        return resolved_keys

    key_by_idx = await asyncio.to_thread(_resolve_host_keys, candidates)
    if not key_by_idx:
        return 0
    owned = set(await owned_hosts(sorted(set(key_by_idx.values()))))

    ran = 0
    for idx, (workspace_id, owner_id, personal, digest) in enumerate(candidates):
        if idx not in key_by_idx or key_by_idx[idx] not in owned:
            continue
        with workspace_scope(workspace_id):
            try:
                did_run = await asyncio.to_thread(
                    _run_one_digest,
                    owner=owner_id,
                    personal=personal,
                    digest=digest,
                    now=now,
                    hub=hub,
                    task_board_store=task_board_store,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                    project_store=project_store,
                    inbox_item_store=inbox_item_store,
                    user_preferences_store=user_preferences_store,
                )
                if did_run:
                    ran += 1
            except Exception:
                _logger.warning(
                    "Digest run failed for owner=%s digest=%s",
                    owner_id,
                    digest.id,
                    exc_info=True,
                )
    return ran
