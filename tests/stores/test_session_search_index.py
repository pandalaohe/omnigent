"""Tests for Task 2: tokenizer, digest, incremental hooks, CAS refresher, backfill."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy import select

from omnigent.db.db_models import SqlSessionSearchIndex, current_workspace_id
from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.entities import NewConversationItem
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store.search_index import (
    DIGEST_MAX_CHARS,
    FIRST_SCAN_LIMIT,
    LAST_SCAN_LIMIT,
    SessionSearchStore,
    build_session_digest,
    classify_search_query,
    tokenize_for_search,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


def test_tokenize_for_search_cjk_and_ascii() -> None:
    tokens = tokenize_for_search("归档会话检索 26SLM-013 pg_trgm /vol3/cold 冷")
    parts = tokens.split()
    assert "归档" in parts
    assert "档会" in parts
    assert "会话" in parts
    assert "话检" in parts
    assert "检索" in parts
    assert "26slm-013" in parts
    assert "26slm" in parts
    assert "013" in parts
    assert "pg_trgm" in parts
    assert "pg" in parts
    assert "trgm" in parts
    assert "冷" in parts
    # Deduplicated
    assert len(parts) == len(set(parts))

    # Bounded without splitting tokens mid-word
    bounded = tokenize_for_search("alpha beta gamma delta", max_chars=10)
    assert len(bounded) <= 10
    assert bounded == "alpha beta"


def test_classify_search_query_literal_precedence() -> None:
    assert classify_search_query("冷") == "literal"
    assert classify_search_query("会话 冷") == "literal"
    assert classify_search_query("50%_test\\path") == "literal"
    assert classify_search_query("/vol3/1000/ai/cold") == "literal"
    assert classify_search_query("冷存") == "fts"
    assert classify_search_query("26SLM-013") == "fts"
    assert classify_search_query("archive search") == "fts"


def test_build_session_digest_bounds_and_anchors() -> None:
    messages = [
        ("user", "Investigate omnigent/server/session_archive.py failure under 26SLM-013"),
        ("assistant", "Checked https://github.com/omnigent-ai/omnigent/pull/15589 and tests."),
        ("user", "Switch retention to 60 days."),
        ("assistant", "Updated session_retention_days=60 with ERR_TIMEOUT guard."),
    ]
    digest = build_session_digest(
        messages,
        labels=["priority=high"],
        branch="feature/slm013",
        pr_urls=["https://github.com/omnigent-ai/omnigent/pull/15589"],
    )
    assert len(digest) <= DIGEST_MAX_CHARS
    assert "Investigate omnigent/server/session_archive.py" in digest
    assert "Switch retention to 60 days." in digest
    assert "Updated session_retention_days=60" in digest
    assert "feature/slm013" in digest
    assert "26SLM-013" in digest


def test_incremental_hooks_and_bounded_scan(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'idx.db'}"
    try:
        store = SqlAlchemyConversationStore(uri)
        perms = SqlAlchemyPermissionStore(uri)
        conv = store.create_conversation(
            title="冷存索引设计",
            git_branch="feature/slm013-session-search",
            labels={"topic": "cold-search"},
        )
        perms.grant("alice", conv.id, LEVEL_OWNER)

        engine = get_or_create_engine(uri)
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == current_workspace_id(),
                    SqlSessionSearchIndex.session_id == conv.id,
                )
            ).one()
        assert row.owner_id == "alice"
        assert row.digest_version == 0
        assert "冷存" in row.title_tokens
        assert "feature/slm013-session-search" in row.meta_text

        # First visible user message immediately sets digest_version=1
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="resp_1",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "第一条可见需求"}],
                    },
                )
            ],
        )
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.item_count == 1
        assert row.digest_version == 1
        assert row.digest_dirty is False
        assert "第一条可见需求" in row.digest_text

        # Hidden is_meta message and function_call_output bump item_count without dirtying digest
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="resp_2",
                    data={
                        "role": "user",
                        "is_meta": True,
                        "content": [{"type": "input_text", "text": "hidden system meta"}],
                    },
                ),
                NewConversationItem(
                    type="function_call_output",
                    status="completed",
                    response_id="resp_2",
                    data={"call_id": "call_1", "output": "huge stdout blob"},
                ),
            ],
        )
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.item_count == 3
        assert row.digest_dirty is False
        assert "hidden system meta" not in row.digest_text
        assert "huge stdout blob" not in row.digest_text

        # Append 200 tool outputs and 1 closing visible assistant message -> dirty=True
        tool_items = [
            NewConversationItem(
                type="function_call_output",
                status="completed",
                response_id=f"resp_t_{i}",
                data={"call_id": f"c_{i}", "output": f"tool dump {i}"},
            )
            for i in range(200)
        ]
        tool_items.append(
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_end",
                data={
                    "role": "assistant",
                    "agent": "test-agent",
                    "content": [{"type": "output_text", "text": "最终结论：已切分四库索引"}],
                },
            )
        )
        store.append(conv.id, tool_items)

        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.item_count == 204
        assert row.digest_dirty is True

        # Verify bounded scan (<= 50 + 100 rows) and CAS refresher
        orig_compute = SessionSearchStore._compute_digest_for_session_in_tx
        observed_limits: list[int] = []

        def _spy_compute(self, sess, ws_id, sid, *, git_branch):
            res = orig_compute(self, sess, ws_id, sid, git_branch=git_branch)
            observed_limits.append(FIRST_SCAN_LIMIT + LAST_SCAN_LIMIT)
            return res

        with patch.object(SessionSearchStore, "_compute_digest_for_session_in_tx", _spy_compute):
            refreshed = store.search_index.refresh_dirty_batch(limit=50)
        assert refreshed == 1
        assert observed_limits == [150]

        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.digest_dirty is False
        assert "最终结论：已切分四库索引" in row.digest_text
        assert "tool dump" not in row.digest_text
    finally:
        clear_engine_cache()


def test_cas_refresher_keeps_dirty_on_concurrent_append_and_backfill(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'cas.db'}"
    try:
        store = SqlAlchemyConversationStore(uri)
        conv = store.create_conversation(title="CAS test")
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r1",
                    data={"role": "user", "content": [{"type": "input_text", "text": "msg 1"}]},
                )
            ],
        )
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r2",
                    data={
                        "role": "assistant",
                        "agent": "test-agent",
                        "content": [{"type": "output_text", "text": "msg 2"}],
                    },
                )
            ],
        )

        # Simulate concurrent append during _compute_digest_for_session_in_tx
        orig_compute = SessionSearchStore._compute_digest_for_session_in_tx
        injected = False

        def _append_mid_refresh(self, sess, ws_id, sid, *, git_branch):
            nonlocal injected
            res = orig_compute(self, sess, ws_id, sid, git_branch=git_branch)
            if not injected:
                injected = True
                store.append(
                    conv.id,
                    [
                        NewConversationItem(
                            type="message",
                            status="completed",
                            response_id="r3",
                            data={
                                "role": "assistant",
                                "agent": "test-agent",
                                "content": [{"type": "output_text", "text": "msg 3 mid-refresh"}],
                            },
                        )
                    ],
                )
            return res

        with patch.object(
            SessionSearchStore, "_compute_digest_for_session_in_tx", _append_mid_refresh
        ):
            assert store.search_index.refresh_dirty_batch(limit=50) == 1

        engine = get_or_create_engine(uri)
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.item_count == 3
        assert row.digest_dirty is True

        # Second tick picks up msg 3 and clears digest_dirty
        assert store.search_index.refresh_dirty_batch(limit=50) == 1
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.digest_dirty is False
        assert "msg 3 mid-refresh" in row.digest_text

        # Delete index row (simulate pre-migration row), rename (digest_version=0), backfill
        with engine.begin() as conn:
            conn.execute(
                sa.delete(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            )
        store.update_conversation(conv.id, title="Pre-backfill renamed")
        assert store.search_index.count_unindexed() == 1
        assert store.search_index.backfill_batch(limit=200) == 1
        assert store.search_index.backfill_batch(limit=200) == 0
        assert store.search_index.count_unindexed() == 0
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == conv.id)
            ).one()
        assert row.digest_version == 1
        assert row.item_count == 3
        assert row.title == "Pre-backfill renamed"
        assert "msg 3 mid-refresh" in row.digest_text
    finally:
        clear_engine_cache()


def test_split_db_disables_search_index_writes(tmp_path: Path) -> None:
    meta_uri = f"sqlite:///{tmp_path / 'meta.db'}"
    conv_uri = f"sqlite:///{tmp_path / 'conv.db'}"
    try:
        store = SqlAlchemyConversationStore(meta_uri, conversation_storage_location=conv_uri)
        assert store.search_index.enabled is False
        conv = store.create_conversation(title="Split DB session")
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r1",
                    data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                )
            ],
        )
        engine = get_or_create_engine(meta_uri)
        with engine.connect() as conn:
            count = conn.execute(
                select(sa.func.count()).select_from(SqlSessionSearchIndex)
            ).scalar_one()
        assert count == 0
    finally:
        clear_engine_cache()
