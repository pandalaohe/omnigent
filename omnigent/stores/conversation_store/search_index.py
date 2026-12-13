"""Per-session search index: tokenizer, deterministic digest, incremental store, and CAS refresher.

Maintains ``session_search_index`` across SQLite, PostgreSQL, MySQL, and
CockroachDB using a single canonical 5-field indexing contract (``title``,
``project_name``, ``git_branch``, ``labels_text``, ``digest_text``). Split
conversation databases (``conversation_database_uri`` set) explicitly disable
writes and background refreshes so two databases never drift silently.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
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
)
from omnigent.db.enum_codecs import encode_conversation_kind, encode_item_type
from omnigent.db.utils import _is_hidden_archive_message_text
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
        conv = session.get(SqlConversation, (workspace_id, session_id))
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
            if (
                prev_count == 0
                and digest_version == 0
                and indexed_pos < 0
                and initial_visible_messages
            ):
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
                SqlSessionSearchIndex.git_branch,
            ).where(
                SqlSessionSearchIndex.digest_dirty.is_(True),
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
        for ws_id, sid, snap_vis_pos, git_branch in dirty_rows:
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
                write_sess.execute(
                    update(SqlSessionSearchIndex)
                    .where(
                        SqlSessionSearchIndex.workspace_id == ws_id,
                        SqlSessionSearchIndex.session_id == sid,
                        SqlSessionSearchIndex.storage_tier == STORAGE_TIER_HOT,
                    )
                    .values(
                        digest_text=digest,
                        body_tokens=body_tokens,
                        digest_version=1,
                        indexed_position=indexed_expr,
                        digest_dirty=case(
                            (SqlSessionSearchIndex.latest_visible_position > captured_pos, True),
                            else_=False,
                        ),
                    )
                )
                refreshed += 1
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

    def reconcile_cold_rows(self, workspace_id: int, live_cold_root_ids: frozenset[str]) -> int:
        """Retire cold index rows whose root packs no longer exist on a verified ready archive."""
        if not self.enabled:
            return 0
        with self._store._session_immediate("session_search_reconcile_cold") as sess:
            cold_rows = sess.execute(
                select(SqlSessionSearchIndex.session_id, SqlSessionSearchIndex.root_id).where(
                    SqlSessionSearchIndex.workspace_id == workspace_id,
                    SqlSessionSearchIndex.storage_tier == STORAGE_TIER_COLD,
                )
            ).all()
            to_retire = [sid for sid, root_id in cold_rows if root_id not in live_cold_root_ids]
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
