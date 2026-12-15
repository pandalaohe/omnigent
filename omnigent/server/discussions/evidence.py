"""Server-side evidence derivation, redaction, and Option A ACL checks."""

from __future__ import annotations

import json
from typing import Any

from omnigent.entities import (
    Conversation,
    ConversationItem,
    FunctionCallOutputData,
    NativeToolData,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.process_logging import redact_log_text_with_hits
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.discussions.types import ALLOWED_EVIDENCE_KINDS, DiscussionEvidenceRecord
from omnigent.server.permissions import effective_admin
from omnigent.server.routes._auth_helpers import check_session_access
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore, read_all_grants

EVIDENCE_EXCERPT_MAX_CHARS = 600
EVIDENCE_EXCERPT_MAX_BYTES = 2_400
EVIDENCE_FULL_MAX_BYTES = 65_536
_TRUNC_MARKER = "\n...[truncated at 64 KB]"
UNAUTHORIZED_EVIDENCE_PLACEHOLDER = "evidence from a private session you do not have access to"


def _truncate_utf8_with_marker(text: str, max_bytes: int, marker: str = "") -> bytes:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    marker_bytes = marker.encode("utf-8")
    budget = max(0, max_bytes - len(marker_bytes))
    trimmed = raw[:budget].decode("utf-8", errors="ignore").encode("utf-8")
    return trimmed + marker_bytes


def _truncate_excerpt(redacted_text: str) -> str:
    clipped_chars = redacted_text[:EVIDENCE_EXCERPT_MAX_CHARS]
    return _truncate_utf8_with_marker(clipped_chars, EVIDENCE_EXCERPT_MAX_BYTES, "").decode(
        "utf-8", errors="ignore"
    )


def _extract_item_text_and_meta(
    item: ConversationItem,
) -> tuple[str, str, str]:
    """Extract ``(raw_text, title, source)`` from a bound tool output item."""
    if item.type == "function_call_output":
        data = item.data
        if isinstance(data, FunctionCallOutputData):
            raw = data.output
            source = data.call_id or "tool"
        elif isinstance(data, dict):
            raw = str(data.get("output", ""))
            source = str(data.get("call_id") or "tool")
        else:
            raw = str(data)
            source = "tool"
        title = f"Tool output ({source})"[:256]
        return raw, title, source[:128]
    if item.type == "native_tool":
        data = item.data
        raw_dict: dict[str, Any]
        if isinstance(data, NativeToolData):
            raw_dict = data.item
        elif isinstance(data, dict):
            raw_dict = dict(data.get("item") or data)
        else:
            raw_dict = {"value": str(data)}
        source = str(raw_dict.get("type") or raw_dict.get("name") or "native_tool")[:128]
        title = str(raw_dict.get("title") or f"Native tool ({source})")[:256]
        raw = json.dumps(raw_dict, ensure_ascii=False)
        return raw, title, source
    raise OmnigentError(
        f"Referenced item {item.id!r} is not a tool result",
        code=ErrorCode.INVALID_INPUT,
    )


def derive_and_save_evidence(
    *,
    discussion_id: str,
    starting_session_id: str,
    seat_letter: str,
    seat_session_id: str,
    round_num: int,
    active_response_id: str,
    item_id: str,
    kind: str,
    now_ms: int,
    discussion_store: SqlAlchemyDiscussionStore,
    conversation_store: ConversationStore,
) -> DiscussionEvidenceRecord:
    """Resolve *item_id* server-side, verify *response_id*, redact before truncate, save."""
    if kind not in ALLOWED_EVIDENCE_KINDS:
        raise OmnigentError(f"Unsupported evidence kind: {kind!r}", code=ErrorCode.INVALID_INPUT)

    item = conversation_store.get_item(seat_session_id, item_id)
    if item is None:
        raise OmnigentError(
            f"Evidence item {item_id!r} not found in seat session",
            code=ErrorCode.NOT_FOUND,
        )
    if not active_response_id or item.response_id != active_response_id:
        raise OmnigentError(
            "Evidence item does not belong to the active discussion response",
            code=ErrorCode.FORBIDDEN,
        )

    raw_text, title, source = _extract_item_text_and_meta(item)
    redacted_text, hits = redact_log_text_with_hits(raw_text)
    redacted_title, title_hits = redact_log_text_with_hits(title)
    redacted_flag = bool(
        hits or title_hits or redacted_text != raw_text or redacted_title != title
    )

    excerpt = _truncate_excerpt(redacted_text)
    full_bytes = _truncate_utf8_with_marker(redacted_text, EVIDENCE_FULL_MAX_BYTES, _TRUNC_MARKER)

    conv = conversation_store.get_conversation(seat_session_id)
    host_label = (conv.host_id if conv is not None and conv.host_id else "unknown")[:128]

    return discussion_store.save_evidence(
        discussion_id=discussion_id,
        starting_session_id=starting_session_id,
        source_session_id=seat_session_id,
        kind=kind,
        title=redacted_title[:256],
        excerpt=excerpt,
        full_text_bytes=full_bytes,
        redacted=redacted_flag,
        source=source,
        host=host_label,
        by_seat=seat_letter,
        round_num=round_num,
        source_item_id=item_id[:128],
        source_response_id=active_response_id[:128],
        now_ms=now_ms,
    )


def _access_root_conversation(
    session_id: str,
    conversation_store: ConversationStore,
) -> Conversation | None:
    seen: set[str] = set()
    cur_id: str | None = session_id
    while cur_id is not None and cur_id not in seen:
        seen.add(cur_id)
        conv = conversation_store.get_conversation(cur_id)
        if conv is None:
            return None
        if conv.parent_conversation_id is None:
            return conv
        cur_id = conv.parent_conversation_id
    return None


def _canonical_reader_set(
    session_id: str,
    conversation_store: ConversationStore,
    permission_store: PermissionStore,
) -> tuple[frozenset[str], str | None] | None:
    root = _access_root_conversation(session_id, conversation_store)
    if root is None:
        return None
    grants = read_all_grants(permission_store.list_for_session, root.id)
    readers = frozenset(g.user_id for g in grants if int(g.level) >= LEVEL_READ)
    return readers, getattr(root, "project_id", None)


def canonical_effective_audience_matches(
    source_session_id: str,
    target_session_id: str,
    *,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> bool:
    """Return True only when *source* and *target* expose the exact same canonical readers."""
    if source_session_id == target_session_id:
        return True
    if permission_store is None:
        return True
    src_sig = _canonical_reader_set(source_session_id, conversation_store, permission_store)
    tgt_sig = _canonical_reader_set(target_session_id, conversation_store, permission_store)
    if src_sig is None or tgt_sig is None:
        return False
    src_readers, src_project = src_sig
    tgt_readers, tgt_project = tgt_sig
    if src_project != tgt_project:
        return False
    if src_readers != tgt_readers:
        return False
    if RESERVED_USER_PUBLIC in tgt_readers and RESERVED_USER_PUBLIC not in src_readers:
        return False
    return True


def can_read_evidence(
    user_id: str | None,
    *,
    source_session_id: str,
    discussion_owner_id: str | None,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> bool:
    """Option A reader check: canonical ``LEVEL_READ`` on source (or owner if deleted)."""
    if permission_store is None:
        return True
    if user_id is None:
        return False
    access = permission_store.resolve_access(user_id, source_session_id)
    if effective_admin(access.is_admin):
        return True
    src_conv = conversation_store.get_conversation(source_session_id)
    if src_conv is None:
        return discussion_owner_id is not None and user_id == discussion_owner_id
    return check_session_access(
        user_id,
        source_session_id,
        LEVEL_READ,
        permission_store,
        conversation_store,
    )
