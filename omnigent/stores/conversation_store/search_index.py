"""Per-session search index: tokenizer, deterministic digest, incremental store, and CAS refresher.

Maintains ``session_search_index`` across SQLite, PostgreSQL, MySQL, and
CockroachDB using a single canonical 5-field indexing contract (``title``,
``project_name``, ``git_branch``, ``labels_text``, ``digest_text``). Split
conversation databases (``conversation_database_uri`` set) explicitly disable
writes and background refreshes so two databases never drift silently.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import (
    and_,
    case,
    delete,
    func,
    inspect,
    literal_column,
    or_,
    select,
    table,
    text,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlAgent,
    SqlConversation,
    SqlConversationItem,
    SqlConversationLabel,
    SqlConversationMetadata,
    SqlProject,
    SqlSessionPermission,
    SqlSessionSearchIndex,
    SqlUser,
)
from omnigent.db.enum_codecs import encode_conversation_kind, encode_item_type
from omnigent.db.utils import _is_hidden_archive_message_text, is_postgresql_family, now_epoch
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_logger = logging.getLogger(__name__)

STORAGE_TIER_HOT = 1
STORAGE_TIER_COLD = 2

DIGEST_MAX_CHARS = 2048
TITLE_TOKENS_MAX_CHARS = 512
META_TOKENS_MAX_CHARS = 768
BODY_TOKENS_MAX_CHARS = 2816
LABELS_TEXT_MAX_CHARS = 512
META_TEXT_MAX_CHARS = 1024

FIRST_SCAN_LIMIT = 50
LAST_SCAN_LIMIT = 100
REFRESHER_BATCH_LIMIT = 50
REFRESHER_INTERVAL_S = 30.0
BACKFILL_BATCH_LIMIT = 200
_MAX_SEARCH_OFFSET = 500
_MAX_SEARCH_CANDIDATES = 1000

_OPENING_INTENT_MAX_CHARS = 600
_LATEST_USER_MAX_CHARS = 250
_LATEST_ASSISTANT_MAX_CHARS = 550
_ANCHORS_MAX_CHARS = 648

# Match CJK runs (Han, Hiragana, Katakana, Hangul) and ASCII/alphanumeric compound runs.
_TOKEN_SEGMENT_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]+|"
    r"[a-z0-9]+(?:[._/-][a-z0-9]+)*"
)
_ALNUM_SPLIT_RE = re.compile(r"[._/-]+")
_LITERAL_META_RE = re.compile(r"[%_\\/]")

_ANCHOR_URL_RE = re.compile(r"https?://[^\s)>\]\"']+")
_ANCHOR_PATH_RE = re.compile(
    r"(?<![a-zA-Z0-9])(?:/[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+|"
    r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)+)"
)
_ANCHOR_TOKEN_RE = re.compile(r"\b(?:26[A-Z]{2,4}-\d{3,4}|[A-Z][A-Z0-9_]{2,24})\b|#[0-9]{3,6}\b")
_ANCHOR_HEADING_RE = re.compile(r"(?m)^#{1,3}\s+(.+?)\s*$")
_WHITESPACE_RE = re.compile(r"\s+")

_INTERNAL_LABEL_PREFIXES = (
    "omnigent.",
    "claude_",
    "codex_",
    "acp_",
)
_INTERNAL_LABEL_EXACT = frozenset(
    {
        PROJECT_LABEL_KEY,
        "omni_project",
        "closed",
    }
)


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
    )


def _collapse_ws(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _truncate_text(value: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip()


def tokenize_list_for_search(text: str) -> list[str]:
    """Return deduplicated lowercase ASCII tokens and overlapping CJK bigrams."""
    if not text:
        return []
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens: list[str] = []
    seen: set[str] = set()

    def _emit(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for match in _TOKEN_SEGMENT_RE.finditer(normalized):
        seg = match.group(0)
        if _is_cjk_char(seg[0]):
            if len(seg) == 1:
                _emit(seg)
            else:
                for idx in range(len(seg) - 1):
                    _emit(seg[idx : idx + 2])
        else:
            _emit(seg)
            if _ALNUM_SPLIT_RE.search(seg):
                for part in _ALNUM_SPLIT_RE.split(seg):
                    _emit(part)
    return tokens


def join_tokens_bounded(tokens: Sequence[str], max_chars: int) -> str:
    """Join *tokens* with spaces without splitting a token past *max_chars*."""
    if max_chars <= 0 or not tokens:
        return ""
    out: list[str] = []
    used = 0
    for tok in tokens:
        needed = len(tok) + (1 if out else 0)
        if used + needed > max_chars:
            if not out and len(tok) > max_chars:
                out.append(tok[:max_chars])
            break
        out.append(tok)
        used += needed
    return " ".join(out)


def tokenize_for_search(text: str, *, max_chars: int = BODY_TOKENS_MAX_CHARS) -> str:
    """Normalize *text* into deduplicated lowercase ASCII words and CJK bigrams."""
    return join_tokens_bounded(tokenize_list_for_search(text), max_chars)


def classify_search_query(query: str) -> Literal["literal", "fts"]:
    """Classify a search query before running native FTS.

    Literal wildcard characters (``%``, ``_``, ``\\``), path separators (``/``),
    or any standalone 1-char CJK token that cannot form a 2-gram route first to
    scoped ``LIKE``/``ILIKE`` fallback over ``session_search_index``.
    """
    if _LITERAL_META_RE.search(query):
        return "literal"
    normalized = unicodedata.normalize("NFKC", query).lower()
    for match in _TOKEN_SEGMENT_RE.finditer(normalized):
        seg = match.group(0)
        if _is_cjk_char(seg[0]) and len(seg) == 1:
            return "literal"
    if not tokenize_list_for_search(query):
        return "literal"
    return "fts"


def extract_query_fts_terms(query: str) -> list[str]:
    """Return deduplicated atomic FTS terms (splitting compound separators)."""
    if not query:
        return []
    normalized = unicodedata.normalize("NFKC", query).lower()
    terms: list[str] = []
    seen: set[str] = set()

    def _emit(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            terms.append(tok)

    for match in _TOKEN_SEGMENT_RE.finditer(normalized):
        seg = match.group(0)
        if _is_cjk_char(seg[0]):
            if len(seg) == 1:
                _emit(seg)
            else:
                for idx in range(len(seg) - 1):
                    _emit(seg[idx : idx + 2])
        else:
            for part in _ALNUM_SPLIT_RE.split(seg):
                _emit(part)
    return terms


def build_labels_text(
    labels: Mapping[str, str] | None, *, max_chars: int = LABELS_TEXT_MAX_CHARS
) -> str:
    """Render user-visible conversation labels into a bounded searchable string."""
    if not labels:
        return ""
    parts: list[str] = []
    for key in sorted(labels):
        if key in _INTERNAL_LABEL_EXACT or key.startswith(_INTERNAL_LABEL_PREFIXES):
            continue
        value = _collapse_ws(str(labels[key]))
        clean_key = _collapse_ws(str(key))
        if not clean_key:
            continue
        parts.append(f"{clean_key}={value}" if value else clean_key)
    return _truncate_text(" ".join(parts), max_chars)


def build_meta_text(
    project_name: str | None,
    git_branch: str | None,
    labels_text: str,
    *,
    max_chars: int = META_TEXT_MAX_CHARS,
) -> str:
    """Assemble canonical Surface 2 metadata text from project, branch, and labels."""
    parts = [
        _collapse_ws(part)
        for part in (project_name or "", git_branch or "", labels_text)
        if part and _collapse_ws(part)
    ]
    return _truncate_text(" ".join(parts), max_chars)


def _extract_visible_message_from_data(
    item_type: int | str,
    decoded_data: str | Mapping[str, Any],
    fallback_search_text: str | None = None,
) -> tuple[bool, str, str]:
    """Return ``(is_visible, role, plain_text)`` for one persisted item row."""
    msg_type_code = encode_item_type("message")
    if item_type != "message" and item_type != msg_type_code:
        return False, "", ""
    payload: Mapping[str, Any] | None
    if isinstance(decoded_data, Mapping):
        payload = decoded_data
    elif isinstance(decoded_data, str) and decoded_data:
        try:
            loaded = json.loads(decoded_data)
            payload = loaded if isinstance(loaded, Mapping) else None
        except ValueError:
            payload = None
    else:
        payload = None
    if payload is None:
        return False, "", ""
    if payload.get("is_meta") is True:
        return False, "", ""
    role = str(payload.get("role") or "")
    content = payload.get("content")
    text_blocks: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, Mapping):
                block_text = block.get("text")
                if isinstance(block_text, str) and block_text:
                    text_blocks.append(block_text)
    elif isinstance(content, str) and content:
        text_blocks.append(content)
    joined = " ".join(text_blocks) if text_blocks else (fallback_search_text or "")
    if not joined or not joined.strip():
        return False, "", ""
    if role == "user" and _is_hidden_archive_message_text(joined):
        return False, "", ""
    return True, role, joined


def _extract_anchors(
    texts: Sequence[str],
    *,
    labels: Sequence[str] = (),
    branch: str | None = None,
    pr_urls: Sequence[str] = (),
    max_chars: int = _ANCHORS_MAX_CHARS,
) -> str:
    anchors: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        clean = _collapse_ws(raw)
        if not clean or len(clean) < 2:
            return
        if clean not in seen:
            seen.add(clean)
            anchors.append(clean)

    if branch:
        _add(branch)
    for url in pr_urls:
        _add(url)
    for label in labels:
        _add(label)
    for text_val in texts:
        for match in _ANCHOR_URL_RE.finditer(text_val):
            _add(match.group(0))
        for match in _ANCHOR_PATH_RE.finditer(text_val):
            _add(match.group(0))
        for match in _ANCHOR_TOKEN_RE.finditer(text_val):
            _add(match.group(0))
        for match in _ANCHOR_HEADING_RE.finditer(text_val):
            _add(match.group(1)[:80])
    return join_tokens_bounded(anchors, max_chars)


def build_session_digest(
    visible_messages: Sequence[tuple[str, str]],
    *,
    labels: Sequence[str] = (),
    branch: str | None = None,
    pr_urls: Sequence[str] = (),
    max_chars: int = DIGEST_MAX_CHARS,
) -> str:
    """Deterministically build a bounded ≤2 KB digest from visible messages only."""
    cleaned: list[tuple[str, str]] = [
        (role, _collapse_ws(text_val))
        for role, text_val in visible_messages
        if text_val and _collapse_ws(text_val)
    ]
    user_msgs = [(idx, txt) for idx, (role, txt) in enumerate(cleaned) if role == "user"]
    asst_msgs = [(idx, txt) for idx, (role, txt) in enumerate(cleaned) if role == "assistant"]

    # 1. Opening intent (<=600 chars): first 1-2 visible user messages (or first visible).
    opening_indices: set[int] = set()
    opening_parts: list[str] = []
    if user_msgs:
        for idx, txt in user_msgs[:2]:
            opening_indices.add(idx)
            opening_parts.append(txt)
    elif cleaned:
        opening_indices.add(0)
        opening_parts.append(cleaned[0][1])
    opening = _truncate_text(" ".join(opening_parts), _OPENING_INTENT_MAX_CHARS)

    # 2. Latest outcome (<=800 chars): last user (<=250) + last assistant (<=550).
    outcome_parts: list[str] = []
    if user_msgs:
        last_u_idx, last_u_txt = user_msgs[-1]
        if last_u_idx not in opening_indices:
            outcome_parts.append(_truncate_text(last_u_txt, _LATEST_USER_MAX_CHARS))
    if asst_msgs:
        last_a_idx, last_a_txt = asst_msgs[-1]
        if last_a_idx not in opening_indices:
            outcome_parts.append(_truncate_text(last_a_txt, _LATEST_ASSISTANT_MAX_CHARS))
    outcome = _truncate_text(
        " ".join(outcome_parts),
        _LATEST_USER_MAX_CHARS + _LATEST_ASSISTANT_MAX_CHARS,
    )

    # 3. High-signal anchors (<=648 chars).
    anchors = _extract_anchors(
        [txt for _, txt in cleaned],
        labels=labels,
        branch=branch,
        pr_urls=pr_urls,
        max_chars=_ANCHORS_MAX_CHARS,
    )

    sections = [sec for sec in (opening, outcome, anchors) if sec]
    return _truncate_text("\n".join(sections), max_chars)


def _sample_visible_messages_from_rows(
    head_rows: Sequence[tuple[int, int, str, str]],
    tail_rows: Sequence[tuple[int, int, str, str]],
    decode_batch: Any,
) -> tuple[list[tuple[str, str]], int]:
    """Decode bounded opening + closing rows and return ``(visible_messages, max_pos)``."""
    by_pos: dict[int, tuple[int, str, str]] = {}
    max_pos = -1
    for pos, item_type, raw_data, search_text in (*head_rows, *tail_rows):
        if pos > max_pos:
            max_pos = pos
        by_pos[pos] = (item_type, raw_data, search_text)

    ordered_positions = sorted(by_pos)
    msg_type_code = encode_item_type("message")
    msg_positions = [pos for pos in ordered_positions if by_pos[pos][0] == msg_type_code]
    if not msg_positions:
        return [], max_pos

    decoded_list = decode_batch([by_pos[pos][1] for pos in msg_positions])
    decoded_by_pos = dict(zip(msg_positions, decoded_list, strict=True))

    visible_all: list[tuple[int, str, str]] = []
    for pos in msg_positions:
        is_vis, role, plain = _extract_visible_message_from_data(
            msg_type_code, decoded_by_pos[pos], by_pos[pos][2]
        )
        if is_vis:
            visible_all.append((pos, role, plain))

    if not visible_all:
        return [], max_pos

    # Keep up to 2 opening user messages + up to 4 closing visible messages.
    selected: dict[int, tuple[str, str]] = {}
    user_seen = 0
    for pos, role, plain in visible_all:
        if role == "user":
            selected[pos] = (role, plain)
            user_seen += 1
            if user_seen >= 2:
                break
    for pos, role, plain in visible_all[-4:]:
        selected[pos] = (role, plain)
    return [selected[pos] for pos in sorted(selected)], max_pos


@dataclass(frozen=True)
class MemberIndexSnapshot:
    """Precomputed ``session_search_index`` snapshot built from ``TreeRows`` before cold delete."""

    workspace_id: int
    session_id: str
    root_id: str
    parent_id: str | None
    kind: int
    owner_id: str | None
    title: str
    project_id: str | None
    project_name: str | None
    host_id: str | None
    agent_name: str | None
    workspace_path: str | None
    git_branch: str | None
    labels_text: str
    meta_text: str
    created_at: int
    updated_at: int
    archived_at: int | None
    archive_month: str
    packed_at: int
    item_count: int
    latest_visible_position: int
    indexed_position: int
    digest_text: str
    title_tokens: str
    meta_tokens: str
    body_tokens: str


def build_member_index_snapshots_from_raw_rows(
    workspace_id: int,
    raw_rows_by_table: Mapping[str, Sequence[Mapping[str, Any]]],
    member_ids: Sequence[str],
    *,
    archive_month: str,
    packed_at: int,
    decode_batch: Any,
    project_names: Mapping[str, str] = (),  # type: ignore[assignment]
    agent_names: Mapping[str, str] = (),  # type: ignore[assignment]
) -> dict[str, MemberIndexSnapshot]:
    """Build complete ``MemberIndexSnapshot`` records from extracted ``TreeRows`` or pack rows."""
    from omnigent.util.uuid import uuid_to_bytes

    def _norm(val: object) -> str:
        text_val = str(val or "")
        try:
            return uuid_to_bytes(text_val).hex()
        except ValueError:
            return text_val

    convs_by_id: dict[str, Mapping[str, Any]] = {
        _norm(r.get("id")): r for r in raw_rows_by_table.get("conversations", ())
    }
    meta_by_id: dict[str, Mapping[str, Any]] = {
        _norm(r.get("id")): r for r in raw_rows_by_table.get("omnigent_conversation_metadata", ())
    }
    labels_by_id: dict[str, dict[str, str]] = {}
    for row in raw_rows_by_table.get("conversation_labels", ()):
        cid = _norm(row.get("conversation_id"))
        labels_by_id.setdefault(cid, {})[str(row.get("key") or "")] = str(row.get("value") or "")

    owners_by_id: dict[str, str | None] = {}
    for row in raw_rows_by_table.get("session_permissions", ()):
        level = int(row.get("level") or 0)
        if level < LEVEL_OWNER:
            continue
        cid = _norm(row.get("conversation_id"))
        uid = str(row.get("user_id") or "")
        if not uid or uid == RESERVED_USER_LOCAL:
            continue
        if cid not in owners_by_id or uid < (owners_by_id[cid] or ""):
            owners_by_id[cid] = uid

    items_by_id: dict[str, list[tuple[int, int, str, str]]] = {}
    for row in raw_rows_by_table.get("conversation_items", ()):
        cid = _norm(row.get("conversation_id"))
        pos = int(row.get("position") or 0)
        itype = int(row.get("type") or 0)
        data = str(row.get("data") or "")
        stext = str(row.get("search_text") or "")
        items_by_id.setdefault(cid, []).append((pos, itype, data, stext))

    snapshots: dict[str, MemberIndexSnapshot] = {}
    for raw_sid in member_ids:
        sid = _norm(raw_sid)
        conv = convs_by_id.get(sid)
        if conv is None:
            continue
        meta = meta_by_id.get(sid)
        labels = labels_by_id.get(sid, {})
        project_id_raw = meta.get("project_id") if meta is not None else None
        project_id = _norm(project_id_raw) if project_id_raw else None
        project_name = (
            (project_names.get(project_id) if project_id else None)
            or labels.get(PROJECT_LABEL_KEY)
            or None
        )
        agent_id_raw = conv.get("agent_id")
        agent_id = _norm(agent_id_raw) if agent_id_raw else None
        agent_name = agent_names.get(agent_id) if agent_id else None
        git_branch = str(meta.get("git_branch")) if meta and meta.get("git_branch") else None
        host_id_raw = meta.get("host_id") if meta is not None else None
        host_id = _norm(host_id_raw) if host_id_raw else None
        workspace_path = (
            str(meta.get("worktree") or meta.get("workspace"))
            if meta and (meta.get("worktree") or meta.get("workspace"))
            else None
        )
        parent_raw = conv.get("parent_conversation_id")
        parent_id = _norm(parent_raw) if parent_raw else None
        root_id = _norm(conv.get("root_conversation_id") or sid)
        kind = (
            int(meta["kind"])
            if meta is not None and meta.get("kind") is not None
            else encode_conversation_kind("sub_agent" if parent_id else "default")
        )
        title = str(conv.get("title") or "")[:768]
        labels_text = build_labels_text(labels)
        meta_text = build_meta_text(project_name, git_branch, labels_text)
        title_tokens = tokenize_for_search(title, max_chars=TITLE_TOKENS_MAX_CHARS)
        meta_tokens = tokenize_for_search(meta_text, max_chars=META_TOKENS_MAX_CHARS)

        member_items = sorted(items_by_id.get(sid, ()), key=lambda r: r[0])
        head_rows = member_items[:FIRST_SCAN_LIMIT]
        tail_rows = member_items[-LAST_SCAN_LIMIT:] if member_items else []
        visible_messages, max_pos = _sample_visible_messages_from_rows(
            head_rows, tail_rows, decode_batch
        )
        digest = build_session_digest(visible_messages, branch=git_branch)
        body_tokens = tokenize_for_search(digest, max_chars=BODY_TOKENS_MAX_CHARS)

        archived_flag = bool(conv.get("archived"))
        raw_archived_at = conv.get("archived_at")
        archived_at = (
            int(raw_archived_at) if archived_flag and raw_archived_at is not None else None
        )
        snapshots[sid] = MemberIndexSnapshot(
            workspace_id=workspace_id,
            session_id=sid,
            root_id=root_id,
            parent_id=parent_id,
            kind=kind,
            owner_id=owners_by_id.get(sid),
            title=title,
            project_id=project_id,
            project_name=project_name[:255] if project_name else None,
            host_id=host_id,
            agent_name=agent_name[:128] if agent_name else None,
            workspace_path=workspace_path[:2048] if workspace_path else None,
            git_branch=git_branch[:255] if git_branch else None,
            labels_text=labels_text,
            meta_text=meta_text,
            created_at=int(conv.get("created_at") or 0),
            updated_at=int(conv.get("updated_at") or 0),
            archived_at=archived_at,
            archive_month=archive_month,
            packed_at=packed_at,
            item_count=len(member_items),
            latest_visible_position=max_pos,
            indexed_position=max_pos,
            digest_text=digest,
            title_tokens=title_tokens,
            meta_tokens=meta_tokens,
            body_tokens=body_tokens,
        )
    return snapshots


class SessionSearchStore:
    """Incremental maintenance, cold/restore hooks, and search queries on the index table."""

    def __init__(self, store: SqlAlchemyConversationStore) -> None:
        self._store = store

    @property
    def enabled(self) -> bool:
        """Index writes/reads require a single shared DB (``conversation_database_uri`` unset)."""
        return self._store._conv_engine is self._store._engine

    @staticmethod
    def _upsert_row_in_tx(
        session: Session,
        values: dict[str, Any],
        *,
        update_columns: Sequence[str],
    ) -> None:
        dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
        if dialect == "mysql":
            stmt = mysql_insert(SqlSessionSearchIndex).values(**values)
            updates = {col: stmt.inserted[col] for col in update_columns}
            session.execute(stmt.on_duplicate_key_update(**updates))
            return
        if dialect in {"postgresql", "cockroachdb"}:
            pg_stmt = pg_insert(SqlSessionSearchIndex).values(**values)
            pg_updates = {col: getattr(pg_stmt.excluded, col) for col in update_columns}
            session.execute(
                pg_stmt.on_conflict_do_update(
                    index_elements=["workspace_id", "session_id"],
                    set_=pg_updates,
                )
            )
            return
        sqlite_stmt = sqlite_insert(SqlSessionSearchIndex).values(**values)
        sqlite_updates = {col: getattr(sqlite_stmt.excluded, col) for col in update_columns}
        session.execute(
            sqlite_stmt.on_conflict_do_update(
                index_elements=["workspace_id", "session_id"],
                set_=sqlite_updates,
            )
        )

    def _resolve_owner_in_tx(
        self,
        session: Session,
        workspace_id: int,
        session_id: str,
        *,
        fallback_owner_id: str | None = None,
    ) -> str | None:
        owner = session.scalar(
            select(SqlSessionPermission.user_id)
            .where(
                SqlSessionPermission.workspace_id == workspace_id,
                SqlSessionPermission.conversation_id == session_id,
                SqlSessionPermission.level >= LEVEL_OWNER,
            )
            .order_by(SqlSessionPermission.user_id.asc())
            .limit(1)
        )
        if owner is not None:
            return None if owner == RESERVED_USER_LOCAL else owner
        return None if fallback_owner_id == RESERVED_USER_LOCAL else fallback_owner_id

    def sync_metadata_in_tx(
        self,
        session: Session,
        workspace_id: int,
        session_id: str,
        *,
        fallback_owner_id: str | None = None,
    ) -> None:
        """Upsert metadata & token projections for *session_id* inside an active DB transaction.

        Preserves existing ``digest_text``, ``body_tokens``, ``digest_version``,
        ``digest_dirty``, ``item_count``, and watermark columns when the index
        row already exists. New rows created from metadata-only paths keep
        ``digest_version = 0`` so backfill still populates their digest.
        """
        if not self.enabled:
            return
        dialect = session.bind.dialect.name if session.bind is not None else "sqlite"
        if dialect == "sqlite":
            conv = session.get(SqlConversation, (workspace_id, session_id))
        else:
            # Lock the conversation row so concurrent delete_ap cannot interleave.
            conv = session.scalars(
                select(SqlConversation)
                .where(
                    SqlConversation.workspace_id == workspace_id,
                    SqlConversation.id == session_id,
                )
                .with_for_update()
            ).first()
        if conv is None:
            return
        meta = session.get(SqlConversationMetadata, (workspace_id, session_id))
        label_rows = session.execute(
            select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                SqlConversationLabel.workspace_id == workspace_id,
                SqlConversationLabel.conversation_id == session_id,
            )
        ).all()
        labels = {str(k): str(v) for k, v in label_rows}
        project_id = meta.project_id if meta is not None else None
        project_name: str | None = None
        if project_id is not None:
            project_name = session.scalar(
                select(SqlProject.name).where(
                    SqlProject.workspace_id == workspace_id,
                    SqlProject.id == project_id,
                )
            )
        if not project_name:
            project_name = labels.get(PROJECT_LABEL_KEY) or None
        agent_name: str | None = None
        if conv.agent_id is not None:
            agent_name = session.scalar(
                select(SqlAgent.name).where(
                    SqlAgent.workspace_id == workspace_id,
                    SqlAgent.id == conv.agent_id,
                )
            )
        git_branch = meta.git_branch if meta is not None else None
        host_id = meta.host_id if meta is not None else None
        workspace_path = (meta.worktree or meta.workspace) if meta is not None else None
        kind = (
            meta.kind
            if meta is not None
            else encode_conversation_kind(
                "sub_agent" if conv.parent_conversation_id is not None else "default"
            )
        )
        owner_id = self._resolve_owner_in_tx(
            session, workspace_id, session_id, fallback_owner_id=fallback_owner_id
        )
        title = (conv.title or "")[:768]
        labels_text = build_labels_text(labels)
        meta_text = build_meta_text(project_name, git_branch, labels_text)
        title_tokens = tokenize_for_search(title, max_chars=TITLE_TOKENS_MAX_CHARS)
        meta_tokens = tokenize_for_search(meta_text, max_chars=META_TOKENS_MAX_CHARS)
        values: dict[str, Any] = {
            "workspace_id": workspace_id,
            "session_id": conv.id,
            "root_id": conv.root_conversation_id,
            "parent_id": conv.parent_conversation_id,
            "kind": kind,
            "owner_id": owner_id,
            "title": title,
            "project_id": project_id,
            "project_name": project_name[:255] if project_name else None,
            "host_id": host_id,
            "agent_name": agent_name[:128] if agent_name else None,
            "workspace_path": workspace_path[:2048] if workspace_path else None,
            "git_branch": git_branch[:255] if git_branch else None,
            "labels_text": labels_text,
            "meta_text": meta_text,
            "created_at": conv.created_at,
            "updated_at": conv.updated_at,
            "archived_at": conv.archived_at if conv.archived else None,
            "storage_tier": STORAGE_TIER_HOT,
            "archive_month": None,
            "packed_at": None,
            "item_count": 0,
            "latest_visible_position": -1,
            "indexed_position": -1,
            "digest_version": 0,
            "digest_dirty": False,
            "digest_text": "",
            "title_tokens": title_tokens,
            "meta_tokens": meta_tokens,
            "body_tokens": "",
        }
        update_cols = [
            "root_id",
            "parent_id",
            "kind",
            "title",
            "project_id",
            "project_name",
            "host_id",
            "agent_name",
            "workspace_path",
            "git_branch",
            "labels_text",
            "meta_text",
            "updated_at",
            "archived_at",
            "storage_tier",
            "archive_month",
            "packed_at",
            "title_tokens",
            "meta_tokens",
        ]
        if owner_id is not None:
            update_cols.append("owner_id")
        self._upsert_row_in_tx(session, values, update_columns=update_cols)

    def upsert_metadata(
        self,
        workspace_id: int,
        session_id: str,
        *,
        fallback_owner_id: str | None = None,
    ) -> None:
        """Public O(1) metadata upsert wrapper (runs in its own write transaction)."""
        if not self.enabled:
            return

        def _write(session: Session) -> None:
            self.sync_metadata_in_tx(
                session, workspace_id, session_id, fallback_owner_id=fallback_owner_id
            )

        with self._store._session_immediate("session_search_upsert_metadata") as sess:
            _write(sess)

    def record_append_in_tx(
        self,
        session: Session,
        workspace_id: int,
        session_id: str,
        *,
        item_delta: int,
        max_visible_position: int | None,
        initial_visible_messages: Sequence[tuple[str, str]] = (),
        updated_at: int | None = None,
    ) -> None:
        """Atomically bump ``item_count`` and watermark ``latest_visible_position`` on append.

        On a brand-new session (``item_count == 0``, ``digest_version == 0``,
        ``indexed_position < 0``) receiving its first visible messages,
        immediately populates ``digest_text``, ``body_tokens``, and sets
        ``digest_version = 1`` with ``digest_dirty = False``.
        """
        if not self.enabled or item_delta <= 0:
            return

        existing = session.execute(
            select(
                SqlSessionSearchIndex.item_count,
                SqlSessionSearchIndex.digest_version,
                SqlSessionSearchIndex.indexed_position,
                SqlSessionSearchIndex.git_branch,
            ).where(
                SqlSessionSearchIndex.workspace_id == workspace_id,
                SqlSessionSearchIndex.session_id == session_id,
            )
        ).first()
        if existing is None:
            self.sync_metadata_in_tx(session, workspace_id, session_id)
            existing = session.execute(
                select(
                    SqlSessionSearchIndex.item_count,
                    SqlSessionSearchIndex.digest_version,
                    SqlSessionSearchIndex.indexed_position,
                    SqlSessionSearchIndex.git_branch,
                ).where(
                    SqlSessionSearchIndex.workspace_id == workspace_id,
                    SqlSessionSearchIndex.session_id == session_id,
                )
            ).first()
            if existing is None:
                return

        prev_count, digest_version, indexed_pos, git_branch = existing
        dialect = session.bind.dialect.name if session.bind is not None else "sqlite"

        values: dict[str, Any] = {
            "item_count": SqlSessionSearchIndex.item_count + item_delta,
        }
        if updated_at is not None:
            values["updated_at"] = updated_at

        if max_visible_position is not None:
            is_fresh_session = False
            if (
                prev_count == 0
                and digest_version == 0
                and indexed_pos < 0
                and initial_visible_messages
            ):
                # Do not mark legacy unindexed conversations digest_version=1 from
                # a single new append batch; let backfill compute full history.
                has_prior = (
                    session.execute(
                        select(SqlConversationItem.id)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == session_id,
                        )
                        .offset(item_delta)
                        .limit(1)
                    ).first()
                    is not None
                )
                is_fresh_session = not has_prior

            if is_fresh_session:
                digest = build_session_digest(
                    initial_visible_messages,
                    branch=git_branch,
                )
                body_tokens = tokenize_for_search(digest, max_chars=BODY_TOKENS_MAX_CHARS)
                values["digest_text"] = digest
                values["body_tokens"] = body_tokens
                values["digest_version"] = 1
                values["indexed_position"] = max_visible_position
                values["latest_visible_position"] = max_visible_position
                values["digest_dirty"] = False
            else:
                if dialect == "sqlite":
                    values["latest_visible_position"] = func.max(
                        SqlSessionSearchIndex.latest_visible_position,
                        max_visible_position,
                    )
                else:
                    values["latest_visible_position"] = func.greatest(
                        SqlSessionSearchIndex.latest_visible_position,
                        max_visible_position,
                    )
                values["digest_dirty"] = True

        session.execute(
            update(SqlSessionSearchIndex)
            .where(
                SqlSessionSearchIndex.workspace_id == workspace_id,
                SqlSessionSearchIndex.session_id == session_id,
            )
            .values(**values)
        )

    def _compute_digest_for_session_in_tx(
        self,
        session: Session,
        workspace_id: int,
        session_id: str,
        *,
        git_branch: str | None,
    ) -> tuple[str, str, int]:
        """Read at most ``FIRST_SCAN_LIMIT + LAST_SCAN_LIMIT`` rows and return digest + tokens."""
        head_rows = session.execute(
            select(
                SqlConversationItem.position,
                SqlConversationItem.type,
                SqlConversationItem.data,
                SqlConversationItem.search_text,
            )
            .where(
                SqlConversationItem.workspace_id == workspace_id,
                SqlConversationItem.conversation_id == session_id,
            )
            .order_by(SqlConversationItem.position.asc())
            .limit(FIRST_SCAN_LIMIT)
        ).all()
        tail_rows = session.execute(
            select(
                SqlConversationItem.position,
                SqlConversationItem.type,
                SqlConversationItem.data,
                SqlConversationItem.search_text,
            )
            .where(
                SqlConversationItem.workspace_id == workspace_id,
                SqlConversationItem.conversation_id == session_id,
            )
            .order_by(SqlConversationItem.position.desc())
            .limit(LAST_SCAN_LIMIT)
        ).all()
        visible_messages, max_pos = _sample_visible_messages_from_rows(
            cast(Sequence[tuple[int, int, str, str]], head_rows),
            cast(Sequence[tuple[int, int, str, str]], tail_rows),
            self._store._decode_item_data_batch,
        )
        digest = build_session_digest(visible_messages, branch=git_branch)
        body_tokens = tokenize_for_search(digest, max_chars=BODY_TOKENS_MAX_CHARS)
        return digest, body_tokens, max_pos

    def refresh_dirty_batch(
        self, limit: int = REFRESHER_BATCH_LIMIT, *, workspace_id: int | None = None
    ) -> int:
        """Refresh up to *limit* dirty hot rows using bounded scans and CAS watermark clear."""
        if not self.enabled or limit <= 0:
            return 0
        with self._store._session("session_search_select_dirty") as read_sess:
            stmt = select(
                SqlSessionSearchIndex.workspace_id,
                SqlSessionSearchIndex.session_id,
                SqlSessionSearchIndex.latest_visible_position,
                SqlSessionSearchIndex.indexed_position,
                SqlSessionSearchIndex.git_branch,
            ).where(
                SqlSessionSearchIndex.digest_dirty == True,  # noqa: E712 - matches partial index
                SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT,
            )
            if workspace_id is not None:
                stmt = stmt.where(SqlSessionSearchIndex.workspace_id == workspace_id)
            dirty_rows = read_sess.execute(
                stmt.order_by(SqlSessionSearchIndex.updated_at.asc()).limit(limit)
            ).all()
        if not dirty_rows:
            return 0

        refreshed = 0
        for ws_id, sid, snap_vis_pos, prev_indexed_pos, git_branch in dirty_rows:
            with self._store._session("session_search_read_bounds") as read_sess:
                digest, body_tokens, max_pos = self._compute_digest_for_session_in_tx(
                    read_sess, ws_id, sid, git_branch=git_branch
                )
            captured_pos = snap_vis_pos if snap_vis_pos >= 0 else max_pos
            with self._store._session_immediate("session_search_cas_refresh") as write_sess:
                dialect = write_sess.bind.dialect.name if write_sess.bind is not None else "sqlite"
                indexed_expr = (
                    func.max(SqlSessionSearchIndex.indexed_position, captured_pos)
                    if dialect == "sqlite"
                    else func.greatest(SqlSessionSearchIndex.indexed_position, captured_pos)
                )
                res = cast(
                    Any,
                    write_sess.execute(
                        update(SqlSessionSearchIndex)
                        .where(
                            SqlSessionSearchIndex.workspace_id == ws_id,
                            SqlSessionSearchIndex.session_id == sid,
                            SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT,
                            SqlSessionSearchIndex.indexed_position <= captured_pos,
                            or_(
                                SqlSessionSearchIndex.indexed_position < captured_pos,
                                and_(
                                    SqlSessionSearchIndex.indexed_position == prev_indexed_pos,
                                    SqlSessionSearchIndex.digest_dirty == True,  # noqa: E712
                                ),
                            ),
                        )
                        .values(
                            digest_text=digest,
                            body_tokens=body_tokens,
                            digest_version=1,
                            indexed_position=indexed_expr,
                            digest_dirty=case(
                                (
                                    SqlSessionSearchIndex.latest_visible_position > captured_pos,
                                    True,
                                ),
                                else_=False,
                            ),
                        )
                    ),
                )
                if res.rowcount:
                    refreshed += int(res.rowcount)
        return refreshed

    def backfill_batch(
        self, limit: int = BACKFILL_BATCH_LIMIT, *, workspace_id: int | None = None
    ) -> int:
        """Backfill up to *limit* missing or ``digest_version < 1`` live conversations."""
        if not self.enabled or limit <= 0:
            return 0
        with self._store._session("session_search_select_unindexed") as read_sess:
            missing_subq = select(SqlSessionSearchIndex.session_id).where(
                SqlSessionSearchIndex.workspace_id == SqlConversation.workspace_id,
                SqlSessionSearchIndex.session_id == SqlConversation.id,
                SqlSessionSearchIndex.digest_version >= 1,
            )
            stmt = select(SqlConversation.workspace_id, SqlConversation.id).where(
                ~missing_subq.exists()
            )
            if workspace_id is not None:
                stmt = stmt.where(SqlConversation.workspace_id == workspace_id)
            targets = read_sess.execute(
                stmt.order_by(SqlConversation.updated_at.desc(), SqlConversation.id.asc()).limit(
                    limit
                )
            ).all()
        if not targets:
            return 0

        processed = 0
        for ws_id, sid in targets:
            with self._store._session_immediate("session_search_backfill_one") as sess:
                conv = sess.get(SqlConversation, (ws_id, sid))
                if conv is None:
                    continue
                self.sync_metadata_in_tx(sess, ws_id, sid)
                idx_row = sess.get(SqlSessionSearchIndex, (ws_id, sid))
                if idx_row is None or idx_row.digest_version >= 1:
                    continue
                item_count = int(
                    sess.scalar(
                        select(func.count())
                        .select_from(SqlConversationItem)
                        .where(
                            SqlConversationItem.workspace_id == ws_id,
                            SqlConversationItem.conversation_id == sid,
                        )
                    )
                    or 0
                )
                digest, body_tokens, max_pos = self._compute_digest_for_session_in_tx(
                    sess, ws_id, sid, git_branch=idx_row.git_branch
                )
                idx_row.item_count = max(idx_row.item_count, item_count)
                idx_row.digest_text = digest
                idx_row.body_tokens = body_tokens
                idx_row.digest_version = 1
                idx_row.indexed_position = max(idx_row.indexed_position, max_pos)
                idx_row.latest_visible_position = max(idx_row.latest_visible_position, max_pos)
                idx_row.digest_dirty = False
                processed += 1
        return processed

    def count_unindexed(self, workspace_id: int | None = None) -> int:
        """Count live conversations lacking a ``digest_version >= 1`` search index row."""
        if not self.enabled:
            return 0
        with self._store._session("session_search_count_unindexed") as sess:
            indexed_subq = select(SqlSessionSearchIndex.session_id).where(
                SqlSessionSearchIndex.workspace_id == SqlConversation.workspace_id,
                SqlSessionSearchIndex.session_id == SqlConversation.id,
                SqlSessionSearchIndex.digest_version >= 1,
            )
            stmt = select(func.count()).select_from(SqlConversation).where(~indexed_subq.exists())
            if workspace_id is not None:
                stmt = stmt.where(SqlConversation.workspace_id == workspace_id)
            return int(sess.scalar(stmt) or 0)

    def mark_member_cold_in_tx(self, session: Session, snapshot: MemberIndexSnapshot) -> None:
        """Atomically upsert a deleted member's cold index row inside its delete transaction."""
        if not self.enabled:
            return
        values: dict[str, Any] = {
            "workspace_id": snapshot.workspace_id,
            "session_id": snapshot.session_id,
            "root_id": snapshot.root_id,
            "parent_id": snapshot.parent_id,
            "kind": snapshot.kind,
            "owner_id": snapshot.owner_id,
            "title": snapshot.title,
            "project_id": snapshot.project_id,
            "project_name": snapshot.project_name,
            "host_id": snapshot.host_id,
            "agent_name": snapshot.agent_name,
            "workspace_path": snapshot.workspace_path,
            "git_branch": snapshot.git_branch,
            "labels_text": snapshot.labels_text,
            "meta_text": snapshot.meta_text,
            "created_at": snapshot.created_at,
            "updated_at": snapshot.updated_at,
            "archived_at": snapshot.archived_at,
            "storage_tier": STORAGE_TIER_COLD,
            "archive_month": snapshot.archive_month,
            "packed_at": snapshot.packed_at,
            "item_count": snapshot.item_count,
            "latest_visible_position": snapshot.latest_visible_position,
            "indexed_position": snapshot.indexed_position,
            "digest_version": 1,
            "digest_dirty": False,
            "digest_text": snapshot.digest_text,
            "title_tokens": snapshot.title_tokens,
            "meta_tokens": snapshot.meta_tokens,
            "body_tokens": snapshot.body_tokens,
        }
        update_cols = [col for col in values if col not in {"workspace_id", "session_id"}]
        self._upsert_row_in_tx(session, values, update_columns=update_cols)

    def mark_members_hot_in_tx(
        self,
        session: Session,
        workspace_id: int,
        restored_rows: Sequence[SqlConversation],
    ) -> None:
        """Flip inserted restored members back to ``hot`` with restored ``archived_at``."""
        if not self.enabled or not restored_rows:
            return
        for conv in restored_rows:
            self.sync_metadata_in_tx(session, workspace_id, conv.id)
            session.execute(
                update(SqlSessionSearchIndex)
                .where(
                    SqlSessionSearchIndex.workspace_id == workspace_id,
                    SqlSessionSearchIndex.session_id == conv.id,
                )
                .values(
                    storage_tier=STORAGE_TIER_HOT,
                    archive_month=None,
                    packed_at=None,
                    archived_at=conv.archived_at if conv.archived else None,
                )
            )

    def delete_sessions_in_tx(
        self, session: Session, workspace_id: int, session_ids: Sequence[str]
    ) -> None:
        """Remove ``session_search_index`` rows for manually deleted sessions."""
        if not self.enabled or not session_ids:
            return
        session.execute(
            delete(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == workspace_id,
                SqlSessionSearchIndex.session_id.in_(list(session_ids)),
            )
        )

    def reconcile_cold_rows(
        self,
        workspace_id: int,
        live_cold_members: frozenset[tuple[str, str]],
        *,
        max_packed_at: int | None = None,
    ) -> int:
        """Retire cold index rows whose member/month packs no longer exist on disk."""
        if not self.enabled:
            return 0
        with self._store._session_immediate("session_search_reconcile_cold") as sess:
            cold_rows = sess.execute(
                select(
                    SqlSessionSearchIndex.session_id,
                    SqlSessionSearchIndex.archive_month,
                    SqlSessionSearchIndex.packed_at,
                ).where(
                    SqlSessionSearchIndex.workspace_id == workspace_id,
                    SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                )
            ).all()
            to_retire = [
                sid
                for sid, archive_month, packed_at in cold_rows
                if not (
                    max_packed_at is not None
                    and packed_at is not None
                    and packed_at > max_packed_at
                )
                and (archive_month is None or (sid, archive_month) not in live_cold_members)
            ]
            if not to_retire:
                return 0
            retired = 0
            for idx in range(0, len(to_retire), 500):
                batch = to_retire[idx : idx + 500]
                res = cast(
                    Any,
                    sess.execute(
                        delete(SqlSessionSearchIndex).where(
                            SqlSessionSearchIndex.workspace_id == workspace_id,
                            SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                            SqlSessionSearchIndex.session_id.in_(batch),
                        )
                    ),
                )
                retired += int(res.rowcount or 0)
            return retired

    def get_cold_session_detail(
        self,
        workspace_id: int,
        root_id: str,
        *,
        owner_id: str | None,
        is_admin: bool = False,
    ) -> ColdSessionDetail | None:
        """Return preserved index metadata and digest for a cold root visible to the caller."""
        if not self.enabled:
            raise SplitDbSearchUnavailableError("search_index_unavailable_split_db")
        with self._store._conv_session("session_search_cold_detail") as sess:
            if not is_admin and owner_id is not None:
                user_row = sess.get(SqlUser, (workspace_id, owner_id))
                if user_row is not None and user_row.deleted_at is not None:
                    return None
            stmt = select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == workspace_id,
                SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                or_(
                    SqlSessionSearchIndex.session_id == root_id,
                    SqlSessionSearchIndex.root_id == root_id,
                ),
            )
            if not is_admin and owner_id is not None:
                stmt = stmt.where(SqlSessionSearchIndex.owner_id == owner_id)
            rows = list(sess.scalars(stmt).all())
            if not rows:
                return None
            # Prefer the root row itself; fall back to the newest cold member row.
            chosen = next((r for r in rows if r.session_id == r.root_id), rows[0])
            return ColdSessionDetail(
                session_id=chosen.session_id,
                root_id=chosen.root_id,
                title=chosen.title,
                archive_month=chosen.archive_month,
                project=chosen.project_name,
                agent_name=chosen.agent_name,
                host_id=chosen.host_id,
                git_branch=chosen.git_branch,
                labels_text=chosen.labels_text,
                digest_text=chosen.digest_text,
                created_at=chosen.created_at,
                updated_at=chosen.updated_at,
                archived_at=chosen.archived_at,
                packed_at=chosen.packed_at,
                member_count=len(rows),
            )

    def search(
        self,
        workspace_id: int,
        *,
        query: str,
        scope: Literal["index", "title", "hot_content"] = "index",
        tier: Literal["all", "hot", "cold"] = "all",
        include_archived: bool = True,
        archived_only: bool = False,
        visibility: Literal["mine", "shared", "all"] = "mine",
        caller: str | None = None,
        project: str | None = None,
        agent_name: str | None = None,
        host_id: str | None = None,
        after: int | None = None,
        before: int | None = None,
        date_field: Literal["updated_at", "created_at", "archived_at"] = "updated_at",
        sort: Literal["relevance", "recent"] = "relevance",
        sort_field: (
            Literal["relevance", "updated_at", "created_at", "archived_at", "active_at", "title"]
            | None
        ) = None,
        sort_order: Literal["asc", "desc"] = "desc",
        limit: int = 10,
        cursor: str | None = None,
        retention_days: int = 0,
        now: int | None = None,
    ) -> SessionSearchPage:
        """Search hot + cold session index or live ``hot_content`` with ACL enforcement."""
        normalized_query = query.strip()
        if not normalized_query:
            raise ValueError("query must not be empty")
        if scope in ("index", "title") and not self.enabled:
            raise SplitDbSearchUnavailableError("search_index_unavailable_split_db")

        effective_visibility = (
            "all" if caller is None and visibility in ("mine", "shared") else visibility
        )
        effective_sort_field = "updated_at" if sort_field == "active_at" else sort_field
        current_ts = now_epoch() if now is None else now
        offset = _decode_search_cursor(
            cursor,
            query=normalized_query,
            scope=scope,
            tier=tier,
            include_archived=include_archived,
            archived_only=archived_only,
            visibility=effective_visibility,
            project=project,
            agent_name=agent_name,
            host_id=host_id,
            after=after,
            before=before,
            date_field=date_field,
            sort=sort,
            sort_field=effective_sort_field,
            sort_order=sort_order,
        )

        if scope == "hot_content":
            return self._search_hot_content(
                workspace_id,
                query=normalized_query,
                tier=tier,
                include_archived=include_archived,
                archived_only=archived_only,
                visibility=effective_visibility,
                caller=caller,
                project=project,
                agent_name=agent_name,
                host_id=host_id,
                after=after,
                before=before,
                date_field=date_field,
                sort=sort,
                sort_field=effective_sort_field,
                sort_order=sort_order,
                limit=limit,
                offset=offset,
                retention_days=retention_days,
                current_ts=current_ts,
            )

        return self._search_index_table(
            workspace_id,
            query=normalized_query,
            scope=scope,
            tier=tier,
            include_archived=include_archived,
            archived_only=archived_only,
            visibility=effective_visibility,
            caller=caller,
            project=project,
            agent_name=agent_name,
            host_id=host_id,
            after=after,
            before=before,
            date_field=date_field,
            sort=sort,
            sort_field=effective_sort_field,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
            current_ts=current_ts,
        )

    def _search_index_table(
        self,
        workspace_id: int,
        *,
        query: str,
        scope: Literal["index", "title"],
        tier: Literal["all", "hot", "cold"],
        include_archived: bool,
        archived_only: bool,
        visibility: Literal["mine", "shared", "all"],
        caller: str | None,
        project: str | None,
        agent_name: str | None,
        host_id: str | None,
        after: int | None,
        before: int | None,
        date_field: Literal["updated_at", "created_at", "archived_at"],
        sort: Literal["relevance", "recent"],
        sort_field: Literal["relevance", "updated_at", "created_at", "archived_at", "title"]
        | None,
        sort_order: Literal["asc", "desc"],
        limit: int,
        offset: int,
        current_ts: int,
    ) -> SessionSearchPage:
        """Execute native FTS or literal LIKE fallback over ``session_search_index``."""
        with self._store._conv_session("session_search_index_query") as sess:
            dialect = sess.bind.dialect.name if sess.bind is not None else "sqlite"
            if caller is not None:
                caller_row = sess.get(SqlUser, (workspace_id, caller))
                if caller_row is not None and caller_row.deleted_at is not None:
                    return SessionSearchPage(
                        hits=[],
                        total_returned=0,
                        has_more=False,
                        next_cursor=None,
                        search_mode="native_fts",
                        cold_included=(tier != "hot"),
                        hot_content_bounded_after=None,
                        timed_out=False,
                    )
            filters: list[Any] = [SqlSessionSearchIndex.workspace_id == workspace_id]
            if tier == "hot":
                filters.append(SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT)
            elif tier == "cold":
                filters.append(SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD)
            if archived_only:
                filters.append(
                    or_(
                        SqlSessionSearchIndex.archived_at.is_not(None),
                        SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                    )
                )
            elif not include_archived:
                filters.append(SqlSessionSearchIndex.archived_at.is_(None))
            if project is not None:
                if project == "":
                    filters.append(SqlSessionSearchIndex.project_name.is_(None))
                else:
                    filters.append(SqlSessionSearchIndex.project_name == project)
            if agent_name is not None:
                filters.append(SqlSessionSearchIndex.agent_name == agent_name)
            if host_id is not None:
                filters.append(SqlSessionSearchIndex.host_id == host_id)
            date_col = (
                SqlSessionSearchIndex.created_at
                if date_field == "created_at"
                else SqlSessionSearchIndex.archived_at
                if date_field == "archived_at"
                else SqlSessionSearchIndex.updated_at
            )
            if after is not None:
                filters.append(date_col >= after)
            if before is not None:
                filters.append(date_col < before)

            if caller is not None:
                owner_perm_exists = (
                    select(SqlSessionPermission.conversation_id)
                    .where(
                        SqlSessionPermission.workspace_id == SqlSessionSearchIndex.workspace_id,
                        SqlSessionPermission.conversation_id == SqlSessionSearchIndex.session_id,
                        SqlSessionPermission.user_id == caller,
                        SqlSessionPermission.level >= LEVEL_OWNER,
                    )
                    .exists()
                )
                shared_exists = (
                    select(SqlSessionPermission.conversation_id)
                    .where(
                        SqlSessionPermission.workspace_id == SqlSessionSearchIndex.workspace_id,
                        SqlSessionPermission.conversation_id == SqlSessionSearchIndex.session_id,
                        SqlSessionPermission.user_id == caller,
                    )
                    .exists()
                )
                if visibility == "mine":
                    filters.append(SqlSessionSearchIndex.owner_id == caller)
                    filters.append(
                        or_(
                            SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                            owner_perm_exists,
                        )
                    )
                elif visibility == "shared":
                    filters.append(SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT)
                    filters.append(
                        or_(
                            SqlSessionSearchIndex.owner_id.is_(None),
                            SqlSessionSearchIndex.owner_id != caller,
                        )
                    )
                    filters.append(shared_exists)
                else:
                    filters.append(
                        or_(
                            and_(
                                SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                                SqlSessionSearchIndex.owner_id == caller,
                            ),
                            and_(
                                SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT,
                                shared_exists,
                            ),
                        )
                    )

            fts_terms = extract_query_fts_terms(query)
            use_literal = classify_search_query(query) == "literal" or not _dialect_fts_ready(
                sess, dialect
            )
            mysql_extra_terms: list[str] = []
            mysql_bool_query = ""
            if not use_literal and dialect == "mysql":
                mysql_bool_terms: list[str] = []
                for term in fts_terms:
                    if len(term) >= 2 and term not in _MYSQL_STOPWORDS:
                        clean_tok = _MYSQL_QUOTE_RE.sub("", term)
                        if len(clean_tok) >= 2:
                            mysql_bool_terms.append(f'+"{clean_tok}"')
                        else:
                            mysql_extra_terms.append(term)
                    else:
                        mysql_extra_terms.append(term)
                if not mysql_bool_terms:
                    use_literal = True
                else:
                    mysql_bool_query = " ".join(mysql_bool_terms)

            candidate_cap = min(max(500, offset + limit + 50), _MAX_SEARCH_CANDIDATES)
            rows: list[SqlSessionSearchIndex]
            search_mode: Literal["native_fts", "index_like_fallback"]
            explicit_order_cols = _index_explicit_order_cols(
                sort=sort, sort_field=sort_field, sort_order=sort_order
            )

            if use_literal:
                search_mode = "index_like_fallback"
                pattern = _slash_like_pattern(query)
                if scope == "title":
                    filters.append(
                        func.lower(SqlSessionSearchIndex.title).like(pattern, escape="/")
                    )
                else:
                    filters.append(
                        or_(
                            func.lower(SqlSessionSearchIndex.title).like(pattern, escape="/"),
                            func.lower(SqlSessionSearchIndex.meta_text).like(pattern, escape="/"),
                            func.lower(SqlSessionSearchIndex.digest_text).like(
                                pattern, escape="/"
                            ),
                        )
                    )
                fallback_order = explicit_order_cols or (
                    SqlSessionSearchIndex.updated_at.desc(),
                    SqlSessionSearchIndex.session_id.asc(),
                )
                rows = list(
                    sess.scalars(
                        select(SqlSessionSearchIndex)
                        .where(*filters)
                        .order_by(*fallback_order)
                        .limit(candidate_cap)
                    ).all()
                )
            else:
                search_mode = "native_fts"
                if dialect in {"sqlite", "cloudflare_d1"}:
                    fts_expr = _sqlite_fts5_expr(fts_terms, scope=scope)
                    joined_from = SqlSessionSearchIndex.__table__.join(
                        table("session_search_index_fts"),
                        text("session_search_index.rowid = session_search_index_fts.rowid"),
                    )
                    order_cols: tuple[Any, ...] = explicit_order_cols or (
                        literal_column("bm25(session_search_index_fts, 3.0, 2.0, 1.0)"),
                        SqlSessionSearchIndex.updated_at.desc(),
                        SqlSessionSearchIndex.session_id.asc(),
                    )
                    fts_query = (
                        select(SqlSessionSearchIndex)
                        .select_from(joined_from)
                        .where(
                            text("session_search_index_fts MATCH :fts_expr"),
                            *filters,
                        )
                        .params(fts_expr=fts_expr)
                        .order_by(*order_cols)
                        .limit(candidate_cap)
                    )
                    rows = list(sess.scalars(fts_query).all())
                elif is_postgresql_family(dialect):
                    # Use literal 'simple' regconfig in SQL because SQLAlchemy's
                    # func.to_tsvector/plainto_tsquery emit ::REGCONFIG bind casts,
                    # which CockroachDB 23.2 rejects (type "regconfig" does not exist).
                    pg_q_val = " ".join(fts_terms)
                    if scope == "title":
                        tsv_expr = "to_tsvector('simple', COALESCE(title_tokens, ''))"
                    else:
                        tsv_expr = "search_tsv"
                    filters.append(
                        text(f"{tsv_expr} @@ plainto_tsquery('simple', :pg_q)").bindparams(
                            pg_q=pg_q_val
                        )
                    )
                    stmt = select(SqlSessionSearchIndex).where(*filters)
                    pg_order: tuple[Any, ...] = explicit_order_cols or (
                        text(
                            f"ts_rank({tsv_expr}, plainto_tsquery('simple', :pg_q_rank)) DESC"
                        ).bindparams(pg_q_rank=pg_q_val),
                        SqlSessionSearchIndex.updated_at.desc(),
                        SqlSessionSearchIndex.session_id.asc(),
                    )
                    rows = list(sess.scalars(stmt.order_by(*pg_order).limit(candidate_cap)).all())
                elif dialect == "mysql":
                    cols_sql = "title" if scope == "title" else "title, meta_text, digest_text"
                    match_expr = f"MATCH ({cols_sql}) AGAINST (:mysql_q IN BOOLEAN MODE)"
                    filters.append(text(match_expr).bindparams(mysql_q=mysql_bool_query))
                    for extra_tok in mysql_extra_terms:
                        extra_pat = _slash_like_pattern(extra_tok)
                        if scope == "title":
                            filters.append(
                                func.lower(SqlSessionSearchIndex.title).like(extra_pat, escape="/")
                            )
                        else:
                            filters.append(
                                or_(
                                    func.lower(SqlSessionSearchIndex.title).like(
                                        extra_pat, escape="/"
                                    ),
                                    func.lower(SqlSessionSearchIndex.meta_text).like(
                                        extra_pat, escape="/"
                                    ),
                                    func.lower(SqlSessionSearchIndex.digest_text).like(
                                        extra_pat, escape="/"
                                    ),
                                )
                            )
                    mysql_order: tuple[Any, ...] = explicit_order_cols or (
                        text(f"{match_expr} DESC").bindparams(mysql_q=mysql_bool_query),
                        SqlSessionSearchIndex.updated_at.desc(),
                        SqlSessionSearchIndex.session_id.asc(),
                    )
                    raw_rows = list(
                        sess.scalars(
                            select(SqlSessionSearchIndex)
                            .where(*filters)
                            .order_by(*mysql_order)
                            .limit(candidate_cap)
                        ).all()
                    )
                    rows = [
                        r for r in raw_rows if _row_matches_terms_exact(r, fts_terms, scope=scope)
                    ]
                else:
                    search_mode = "index_like_fallback"
                    pattern = _slash_like_pattern(query)
                    filters.append(
                        func.lower(SqlSessionSearchIndex.title).like(pattern, escape="/")
                    )
                    rows = list(sess.scalars(select(SqlSessionSearchIndex).where(*filters)).all())

        scored: list[tuple[float, int, str, SessionSearchHit]] = []
        match_terms = [query.lower()] if use_literal else fts_terms
        for row in rows:
            score, snippet = _score_and_snippet(
                row,
                terms=match_terms,
                scope=scope,
                now_ts=current_ts,
            )
            hit = SessionSearchHit(
                session_id=row.session_id,
                root_id=row.root_id,
                title=row.title,
                storage_tier="cold" if row.storage_tier == STORAGE_TIER_COLD else "hot",
                archived=row.archived_at is not None or row.storage_tier == STORAGE_TIER_COLD,
                archive_month=row.archive_month,
                project=row.project_name,
                agent_name=row.agent_name,
                host_id=row.host_id,
                git_branch=row.git_branch,
                created_at=row.created_at,
                updated_at=row.updated_at,
                archived_at=row.archived_at,
                digest_text=row.digest_text,
                score=score,
                snippet=snippet,
                next_action=(
                    "read_digest_or_restore_cold"
                    if row.storage_tier == STORAGE_TIER_COLD
                    else "open_or_history"
                ),
            )
            scored.append((score, row.updated_at, row.session_id, hit))

        if sort_field in ("updated_at", "created_at", "archived_at"):
            field_name = sort_field
            scored.sort(
                key=lambda item: (
                    int(getattr(item[3], field_name) or item[3].updated_at),
                    item[2],
                ),
            )
            if sort_order == "desc":
                scored.sort(
                    key=lambda item: (
                        -int(getattr(item[3], field_name) or item[3].updated_at),
                        item[2],
                    )
                )
        elif sort_field == "title":
            scored.sort(key=lambda item: item[2])
            scored.sort(key=lambda item: item[3].title.lower(), reverse=(sort_order == "desc"))
        elif sort == "recent":
            scored.sort(key=lambda item: (-item[1], item[2]))
        else:
            scored.sort(key=lambda item: (-item[0], -item[1], item[2]))

        next_offset = offset + limit
        page_items = [item[3] for item in scored[offset:next_offset]]
        has_more = len(scored) > next_offset and next_offset <= _MAX_SEARCH_OFFSET
        next_cursor = (
            _encode_search_cursor(
                query=query,
                scope=scope,
                tier=tier,
                include_archived=include_archived,
                archived_only=archived_only,
                visibility=visibility,
                project=project,
                agent_name=agent_name,
                host_id=host_id,
                after=after,
                before=before,
                date_field=date_field,
                sort=sort,
                sort_field=sort_field,
                sort_order=sort_order,
                offset=next_offset,
            )
            if has_more
            else None
        )
        return SessionSearchPage(
            hits=page_items,
            total_returned=len(page_items),
            has_more=has_more,
            next_cursor=next_cursor,
            search_mode=search_mode,
            cold_included=(tier != "hot"),
            hot_content_bounded_after=None,
            timed_out=False,
        )

    def _search_hot_content(
        self,
        workspace_id: int,
        *,
        query: str,
        tier: Literal["all", "hot", "cold"],
        include_archived: bool,
        archived_only: bool,
        visibility: Literal["mine", "shared", "all"],
        caller: str | None,
        project: str | None,
        agent_name: str | None,
        host_id: str | None,
        after: int | None,
        before: int | None,
        date_field: Literal["updated_at", "created_at", "archived_at"],
        sort: Literal["relevance", "recent"],
        sort_field: Literal["relevance", "updated_at", "created_at", "archived_at", "title"]
        | None,
        sort_order: Literal["asc", "desc"],
        limit: int,
        offset: int,
        retention_days: int,
        current_ts: int,
    ) -> SessionSearchPage:
        """Bounded live substring search over ``conversation_items`` (15 s timeout-safe)."""
        bounded_after: int | None = None
        if after is None:
            bounded_after = current_ts - max(retention_days, 30) * 86400
            effective_after = bounded_after
        else:
            effective_after = after

        if tier == "cold":
            return SessionSearchPage(
                hits=[],
                total_returned=0,
                has_more=False,
                next_cursor=None,
                search_mode="hot_content",
                cold_included=False,
                hot_content_bounded_after=bounded_after,
                timed_out=False,
            )

        from omnigent.stores.conversation_store.sqlalchemy_store import (
            _SEARCH_STATEMENT_TIMEOUT_MS,
            _literal_like_pattern,
            _visible_search_match_predicate,
        )

        same_db = self._store._conv_engine is self._store._engine
        acl_ids: set[str] | None = None
        matching_agent_ids: list[str] | None = None
        meta_by_id: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}
        with self._store._session("hot_content_search_meta") as meta_sess:
            if caller is not None:
                caller_row = meta_sess.get(SqlUser, (workspace_id, caller))
                if caller_row is not None and caller_row.deleted_at is not None:
                    return SessionSearchPage(
                        hits=[],
                        total_returned=0,
                        has_more=False,
                        next_cursor=None,
                        search_mode="hot_content",
                        cold_included=False,
                        hot_content_bounded_after=bounded_after,
                        timed_out=False,
                    )

            if agent_name is not None:
                matching_agent_ids = list(
                    meta_sess.scalars(
                        select(SqlAgent.id).where(
                            SqlAgent.workspace_id == workspace_id,
                            SqlAgent.name == agent_name,
                        )
                    ).all()
                )
                if not matching_agent_ids:
                    return SessionSearchPage(
                        hits=[],
                        total_returned=0,
                        has_more=False,
                        next_cursor=None,
                        search_mode="hot_content",
                        cold_included=False,
                        hot_content_bounded_after=bounded_after,
                        timed_out=False,
                    )

            if host_id is not None or project is not None:
                meta_stmt = (
                    select(
                        SqlConversationMetadata.id,
                        SqlConversationMetadata.host_id,
                        SqlConversationMetadata.git_branch,
                        SqlProject.name,
                    )
                    .outerjoin(
                        SqlProject,
                        and_(
                            SqlProject.workspace_id == SqlConversationMetadata.workspace_id,
                            SqlProject.id == SqlConversationMetadata.project_id,
                        ),
                    )
                    .where(SqlConversationMetadata.workspace_id == workspace_id)
                )
                if host_id is not None:
                    meta_stmt = meta_stmt.where(SqlConversationMetadata.host_id == host_id)
                if project is not None:
                    if project == "":
                        meta_stmt = meta_stmt.where(SqlConversationMetadata.project_id.is_(None))
                    else:
                        meta_stmt = meta_stmt.where(SqlProject.name == project)
                for cid, hid, branch, pname in meta_sess.execute(meta_stmt).all():
                    meta_by_id[cid] = (hid, branch, pname, None)
                if project == "":
                    # Unfiled sessions may also lack metadata rows unless project label was used.
                    project_filter_ids = set(meta_by_id)
                else:
                    project_filter_ids = set(meta_by_id)
                acl_ids = project_filter_ids

            if caller is not None and not same_db:
                perm_rows = meta_sess.execute(
                    select(
                        SqlSessionPermission.conversation_id,
                        SqlSessionPermission.level,
                    ).where(
                        SqlSessionPermission.workspace_id == workspace_id,
                        SqlSessionPermission.user_id == caller,
                    )
                ).all()
                if visibility == "mine":
                    perm_ids = {cid for cid, lvl in perm_rows if lvl >= LEVEL_OWNER}
                elif visibility == "shared":
                    perm_ids = {cid for cid, lvl in perm_rows if lvl < LEVEL_OWNER}
                else:
                    perm_ids = {cid for cid, _ in perm_rows}
                acl_ids = perm_ids if acl_ids is None else acl_ids & perm_ids

        if acl_ids is not None and not acl_ids:
            return SessionSearchPage(
                hits=[],
                total_returned=0,
                has_more=False,
                next_cursor=None,
                search_mode="hot_content",
                cold_included=False,
                hot_content_bounded_after=bounded_after,
                timed_out=False,
            )

        pattern = _literal_like_pattern(query)
        try:
            with self._store._conv_session("hot_content_search_query") as sess:
                dialect = sess.bind.dialect.name if sess.bind is not None else "sqlite"
                if is_postgresql_family(dialect):
                    sess.execute(
                        text(f"SET LOCAL statement_timeout = {int(_SEARCH_STATEMENT_TIMEOUT_MS)}")
                    )

                conv_date_col = (
                    SqlConversation.created_at
                    if date_field == "created_at"
                    else SqlConversation.archived_at
                    if date_field == "archived_at"
                    else SqlConversation.updated_at
                )
                conditions: list[Any] = [SqlConversation.workspace_id == workspace_id]
                if after is None:
                    conditions.append(SqlConversation.updated_at >= effective_after)
                else:
                    conditions.append(conv_date_col >= effective_after)
                if before is not None:
                    conditions.append(conv_date_col < before)
                if archived_only:
                    conditions.append(SqlConversation.archived.is_(True))
                elif not include_archived:
                    conditions.append(SqlConversation.archived.is_(False))
                if acl_ids is not None:
                    conditions.append(SqlConversation.id.in_(sorted(acl_ids)))
                if matching_agent_ids is not None:
                    conditions.append(SqlConversation.agent_id.in_(matching_agent_ids))
                if same_db and caller is not None:
                    if visibility == "mine":
                        conditions.append(
                            select(SqlSessionPermission.conversation_id)
                            .where(
                                SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                                SqlSessionPermission.conversation_id == SqlConversation.id,
                                SqlSessionPermission.user_id == caller,
                                SqlSessionPermission.level >= LEVEL_OWNER,
                            )
                            .exists()
                        )
                    elif visibility == "shared":
                        conditions.append(
                            select(SqlSessionPermission.conversation_id)
                            .where(
                                SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                                SqlSessionPermission.conversation_id == SqlConversation.id,
                                SqlSessionPermission.user_id == caller,
                            )
                            .exists()
                        )
                        conditions.append(
                            ~select(SqlSessionPermission.conversation_id)
                            .where(
                                SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                                SqlSessionPermission.conversation_id == SqlConversation.id,
                                SqlSessionPermission.user_id == caller,
                                SqlSessionPermission.level >= LEVEL_OWNER,
                            )
                            .exists()
                        )
                    else:
                        conditions.append(
                            select(SqlSessionPermission.conversation_id)
                            .where(
                                SqlSessionPermission.workspace_id == SqlConversation.workspace_id,
                                SqlSessionPermission.conversation_id == SqlConversation.id,
                                SqlSessionPermission.user_id == caller,
                            )
                            .exists()
                        )

                item_exists = (
                    select(SqlConversationItem.id)
                    .where(
                        SqlConversationItem.workspace_id == SqlConversation.workspace_id,
                        SqlConversationItem.conversation_id == SqlConversation.id,
                        _visible_search_match_predicate(pattern, dialect),
                    )
                    .correlate(SqlConversation)
                    .exists()
                )
                conditions.append(item_exists)

                hot_order = _hot_explicit_order_cols(sort_field=sort_field, sort_order=sort_order)
                convs = list(
                    sess.scalars(
                        select(SqlConversation)
                        .where(*conditions)
                        .order_by(*hot_order)
                        .limit(offset + limit + 1)
                    ).all()
                )

                next_offset = offset + limit
                has_more = len(convs) > next_offset and next_offset <= _MAX_SEARCH_OFFSET
                sliced = convs[offset:next_offset]
                snippets_by_id: dict[str, str] = {}
                for conv in sliced:
                    matched_text = sess.execute(
                        select(SqlConversationItem.search_text)
                        .where(
                            SqlConversationItem.workspace_id == workspace_id,
                            SqlConversationItem.conversation_id == conv.id,
                            _visible_search_match_predicate(pattern, dialect),
                        )
                        .order_by(SqlConversationItem.position.desc())
                        .limit(1)
                    ).scalar_one_or_none()
                    if matched_text:
                        snippets_by_id[conv.id] = _extract_snippet(matched_text, [query.lower()])

                agent_names: dict[str, str] = {}
                agent_ids = {c.agent_id for c in sliced if c.agent_id}
                missing_meta_ids = [c.id for c in sliced if c.id not in meta_by_id]
                if agent_ids or missing_meta_ids:
                    with self._store._session("hot_content_search_page_meta") as page_meta_sess:
                        if agent_ids:
                            for aid, aname in page_meta_sess.execute(
                                select(SqlAgent.id, SqlAgent.name).where(
                                    SqlAgent.workspace_id == workspace_id,
                                    SqlAgent.id.in_(sorted(agent_ids)),
                                )
                            ).all():
                                agent_names[aid] = aname
                        if missing_meta_ids:
                            for cid, hid, branch, pname in page_meta_sess.execute(
                                select(
                                    SqlConversationMetadata.id,
                                    SqlConversationMetadata.host_id,
                                    SqlConversationMetadata.git_branch,
                                    SqlProject.name,
                                )
                                .outerjoin(
                                    SqlProject,
                                    and_(
                                        SqlProject.workspace_id
                                        == SqlConversationMetadata.workspace_id,
                                        SqlProject.id == SqlConversationMetadata.project_id,
                                    ),
                                )
                                .where(
                                    SqlConversationMetadata.workspace_id == workspace_id,
                                    SqlConversationMetadata.id.in_(missing_meta_ids),
                                )
                            ).all():
                                meta_by_id[cid] = (hid, branch, pname, None)
        except DBAPIError as exc:
            if _is_statement_timeout_error(exc):
                return SessionSearchPage(
                    hits=[],
                    total_returned=0,
                    has_more=False,
                    next_cursor=None,
                    search_mode="hot_content",
                    cold_included=False,
                    hot_content_bounded_after=bounded_after,
                    timed_out=True,
                    hint=(
                        "Hot-content search timed out. Narrow `after`/`project` or use "
                        "scope='index' for fast indexed search across hot and cold sessions."
                    ),
                )
            raise

        hits: list[SessionSearchHit] = []
        for conv in sliced:
            hid, branch, pname, _ = meta_by_id.get(conv.id, (None, None, None, None))
            age_days = max(0.0, (current_ts - conv.updated_at) / 86400.0)
            score = round(1.0 / (1.0 + age_days / 30.0), 4)
            hits.append(
                SessionSearchHit(
                    session_id=conv.id,
                    root_id=conv.root_conversation_id,
                    title=conv.title,
                    storage_tier="hot",
                    archived=bool(conv.archived),
                    archive_month=None,
                    project=pname,
                    agent_name=agent_names.get(conv.agent_id or ""),
                    host_id=hid,
                    git_branch=branch,
                    created_at=conv.created_at,
                    updated_at=conv.updated_at,
                    archived_at=conv.archived_at,
                    digest_text="",
                    score=score,
                    snippet=snippets_by_id.get(conv.id, ""),
                    next_action="open_or_history",
                )
            )
        next_cursor = (
            _encode_search_cursor(
                query=query,
                scope="hot_content",
                tier=tier,
                include_archived=include_archived,
                archived_only=archived_only,
                visibility=visibility,
                project=project,
                agent_name=agent_name,
                host_id=host_id,
                after=after,
                before=before,
                date_field=date_field,
                sort=sort,
                sort_field=sort_field,
                sort_order=sort_order,
                offset=next_offset,
            )
            if has_more
            else None
        )
        return SessionSearchPage(
            hits=hits,
            total_returned=len(hits),
            has_more=has_more,
            next_cursor=next_cursor,
            search_mode="hot_content",
            cold_included=False,
            hot_content_bounded_after=bounded_after,
            timed_out=False,
        )


_MYSQL_QUOTE_RE = re.compile(r'["+\-><()~*@]+')
# Built-in InnoDB default stopwords that MySQL skips in FULLTEXT boolean queries.
_MYSQL_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "an",
        "are",
        "as",
        "at",
        "be",
        "by",
        "com",
        "de",
        "en",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "la",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "who",
        "will",
        "with",
        "und",
        "www",
    }
)


class SplitDbSearchUnavailableError(RuntimeError):
    """Raised when ``session_search_index`` is disabled on split conversation DBs."""


class SessionSearchCursorError(ValueError):
    """Raised when a search continuation cursor is malformed or mismatched."""


@dataclass(frozen=True)
class ColdSessionDetail:
    """Preserved cold-archive index detail rendered at ``/settings/cold-archive``."""

    session_id: str
    root_id: str
    title: str
    archive_month: str | None
    project: str | None
    agent_name: str | None
    host_id: str | None
    git_branch: str | None
    labels_text: str
    digest_text: str
    created_at: int
    updated_at: int
    archived_at: int | None
    packed_at: int | None
    member_count: int


@dataclass(frozen=True)
class SessionSearchHit:
    """Normalized search result row before HTTP/MCP URL decoration."""

    session_id: str
    root_id: str
    title: str
    storage_tier: Literal["hot", "cold"]
    archived: bool
    archive_month: str | None
    project: str | None
    agent_name: str | None
    host_id: str | None
    git_branch: str | None
    created_at: int
    updated_at: int
    archived_at: int | None
    digest_text: str
    score: float
    snippet: str
    next_action: Literal["open_or_history", "read_digest_or_restore_cold"]


@dataclass(frozen=True)
class SessionSearchPage:
    """Paginated response returned by ``SessionSearchStore.search``."""

    hits: list[SessionSearchHit]
    total_returned: int
    has_more: bool
    next_cursor: str | None
    search_mode: Literal["native_fts", "index_like_fallback", "hot_content"]
    cold_included: bool
    hot_content_bounded_after: int | None
    timed_out: bool
    hint: str | None = None


def _slash_like_pattern(value: str) -> str:
    escaped = value.lower().replace("/", "//").replace("%", "/%").replace("_", "/_")
    return f"%{escaped}%"


def _dialect_fts_ready(sess: Session, dialect: str) -> bool:
    conn = sess.connection()
    inspector = inspect(conn)
    if dialect in {"sqlite", "cloudflare_d1"}:
        row = sess.execute(
            text(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'session_search_index_fts'"
            )
        ).first()
        return row is not None
    if is_postgresql_family(dialect):
        cols = {c["name"] for c in inspector.get_columns("session_search_index")}
        idx_names = {idx["name"] for idx in inspector.get_indexes("session_search_index")}
        return "search_tsv" in cols and "ix_session_search_tsv" in idx_names
    if dialect == "mysql":
        idx_names = {idx["name"] for idx in inspector.get_indexes("session_search_index")}
        return "ix_session_search_index_ft" in idx_names
    return False


def _sqlite_fts5_expr(terms: Sequence[str], *, scope: Literal["index", "title"]) -> str:
    quoted = ['"' + term.replace('"', '""') + '"' for term in terms]
    joined = " ".join(quoted)
    if scope == "title":
        return f"title_tokens : ({joined})"
    return f"{{title_tokens meta_tokens body_tokens}} : ({joined})"


def _row_matches_terms_exact(
    row: SqlSessionSearchIndex,
    terms: Sequence[str],
    *,
    scope: Literal["index", "title"],
) -> bool:
    hay = (
        row.title_tokens
        if scope == "title"
        else f"{row.title_tokens} {row.meta_tokens} {row.body_tokens}"
    )
    tok_set = set(hay.split())
    raw_hay = (
        row.title.lower()
        if scope == "title"
        else f"{row.title} {row.meta_text} {row.digest_text}".lower()
    )
    return all(term in tok_set or term in raw_hay for term in terms)


def _count_term_hits(raw: str, tok_str: str, terms: Sequence[str]) -> int:
    raw_low = raw.lower()
    toks = set(tok_str.split())
    hits = 0
    for term in terms:
        if term in toks or term in raw_low:
            hits += 1
    return hits


def _extract_snippet(text_value: str, terms: Sequence[str], *, max_chars: int = 300) -> str:
    clean = _collapse_ws(text_value)
    if not clean:
        return ""
    if len(clean) <= max_chars:
        return clean
    low = clean.lower()
    first_pos = -1
    for term in terms:
        pos = low.find(term.lower())
        if pos != -1 and (first_pos == -1 or pos < first_pos):
            first_pos = pos
    if first_pos <= 60:
        return clean[: max_chars - 1].rstrip() + "…"
    start = max(0, first_pos - 60)
    end = min(len(clean), start + max_chars - 2)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end].strip()}{suffix}"[:max_chars]


def _score_and_snippet(
    row: SqlSessionSearchIndex,
    *,
    terms: Sequence[str],
    scope: Literal["index", "title"],
    now_ts: int,
) -> tuple[float, str]:
    t_hits = _count_term_hits(row.title, row.title_tokens, terms)
    if scope == "title":
        raw_weight = 3.0 * max(1, t_hits)
        snippet = _extract_snippet(row.digest_text or row.meta_text or row.title, terms)
    else:
        m_hits = _count_term_hits(row.meta_text, row.meta_tokens, terms)
        d_hits = _count_term_hits(row.digest_text, row.body_tokens, terms)
        raw_weight = max(1.0, 3.0 * t_hits + 2.0 * m_hits + 1.0 * d_hits)
        if d_hits > 0 and row.digest_text:
            snippet = _extract_snippet(row.digest_text, terms)
        elif m_hits > 0 and row.meta_text:
            snippet = _extract_snippet(row.meta_text, terms)
        else:
            snippet = _extract_snippet(row.digest_text or row.meta_text or row.title, terms)
    age_days = max(0.0, (now_ts - row.updated_at) / 86400.0)
    score = round(raw_weight / (1.0 + age_days / 30.0), 4)
    return score, snippet


def _index_explicit_order_cols(
    *,
    sort: Literal["relevance", "recent"],
    sort_field: Literal["relevance", "updated_at", "created_at", "archived_at", "title"] | None,
    sort_order: Literal["asc", "desc"],
) -> tuple[Any, ...] | None:
    if sort_field in ("updated_at", "created_at", "archived_at"):
        col: Any = (
            SqlSessionSearchIndex.created_at
            if sort_field == "created_at"
            else func.coalesce(SqlSessionSearchIndex.archived_at, SqlSessionSearchIndex.updated_at)
            if sort_field == "archived_at"
            else SqlSessionSearchIndex.updated_at
        )
        return (
            col.asc() if sort_order == "asc" else col.desc(),
            SqlSessionSearchIndex.session_id.asc(),
        )
    if sort_field == "title":
        title_col: Any = func.lower(SqlSessionSearchIndex.title)
        return (
            title_col.asc() if sort_order == "asc" else title_col.desc(),
            SqlSessionSearchIndex.session_id.asc(),
        )
    if sort == "recent":
        return (
            SqlSessionSearchIndex.updated_at.desc(),
            SqlSessionSearchIndex.session_id.asc(),
        )
    return None


def _hot_explicit_order_cols(
    *,
    sort_field: Literal["relevance", "updated_at", "created_at", "archived_at", "title"] | None,
    sort_order: Literal["asc", "desc"],
) -> tuple[Any, ...]:
    if sort_field == "created_at":
        col: Any = SqlConversation.created_at
    elif sort_field == "archived_at":
        col = func.coalesce(SqlConversation.archived_at, SqlConversation.updated_at)
    elif sort_field == "title":
        col = func.lower(SqlConversation.title)
    else:
        col = SqlConversation.updated_at
    return (
        col.asc() if sort_order == "asc" else col.desc(),
        SqlConversation.id.asc(),
    )


def _cursor_fingerprint(
    *,
    query: str,
    scope: str,
    tier: str,
    include_archived: bool,
    archived_only: bool = False,
    visibility: str,
    project: str | None,
    agent_name: str | None,
    host_id: str | None,
    after: int | None,
    before: int | None,
    date_field: str = "updated_at",
    sort: str,
    sort_field: str | None = None,
    sort_order: str = "desc",
) -> str:
    payload = json.dumps(
        [
            query,
            scope,
            tier,
            include_archived,
            archived_only,
            visibility,
            project,
            agent_name,
            host_id,
            after,
            before,
            date_field,
            sort,
            sort_field,
            sort_order,
        ],
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _encode_search_cursor(*, offset: int, **kwargs: Any) -> str:
    data = json.dumps({"v": 1, "fp": _cursor_fingerprint(**kwargs), "o": offset}).encode("utf-8")
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode_search_cursor(cursor: str | None, **kwargs: Any) -> int:
    if cursor is None:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        obj = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(obj, dict) or obj.get("v") != 1:
            raise SessionSearchCursorError("Invalid search cursor")
        if obj.get("fp") != _cursor_fingerprint(**kwargs):
            raise SessionSearchCursorError("Search cursor does not match query filters")
        offset = int(obj["o"])
        if offset < 0 or offset > _MAX_SEARCH_OFFSET:
            raise SessionSearchCursorError("Search pagination offset out of bounds")
        return offset
    except SessionSearchCursorError:
        raise
    except Exception as exc:
        raise SessionSearchCursorError("Malformed search cursor") from exc


def _is_statement_timeout_error(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if sqlstate == "57014":
        return True
    msg = f"{orig or ''} {exc}".lower()
    return "statement timeout" in msg or "canceling statement due to statement timeout" in msg


class SessionSearchRefresher:
    """In-process background worker running chunked backfill and 30 s dirty-digest refreshes."""

    def __init__(
        self,
        store: SqlAlchemyConversationStore,
        *,
        interval_s: float = REFRESHER_INTERVAL_S,
        backfill_batch_size: int = BACKFILL_BATCH_LIMIT,
        refresh_batch_size: int = REFRESHER_BATCH_LIMIT,
    ) -> None:
        self._search_store = SessionSearchStore(store)
        self._interval_s = interval_s
        self._backfill_batch_size = backfill_batch_size
        self._refresh_batch_size = refresh_batch_size
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if not self._search_store.enabled:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="session-search-refresher")

    async def shutdown(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def run_backfill(self) -> int:
        """Drain unindexed conversations in bounded chunks, yielding between batches."""
        if not self._search_store.enabled:
            return 0
        total = 0
        while True:
            done = await asyncio.to_thread(
                self._search_store.backfill_batch, self._backfill_batch_size
            )
            total += done
            if done < self._backfill_batch_size:
                break
            await asyncio.sleep(0)
        return total

    async def _run(self) -> None:
        try:
            await self.run_backfill()
        except Exception:
            _logger.exception("Initial session search index backfill failed")
        while True:
            await asyncio.sleep(self._interval_s)
            try:
                await asyncio.to_thread(
                    self._search_store.refresh_dirty_batch, self._refresh_batch_size
                )
            except Exception:
                _logger.exception("Session search index refresh tick failed")
