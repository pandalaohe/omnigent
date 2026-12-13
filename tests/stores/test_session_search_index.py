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


def test_multi_dialect_five_field_parity_acl_and_literal_fallback(db_uri: str) -> None:
    """Verify 5-field FTS parity, weighted ranking, CJK bigrams, literals, and ACL on any DB."""
    from datetime import UTC, datetime

    from omnigent.db.db_models import SqlProject, SqlSessionPermission
    from omnigent.server.auth import LEVEL_READ

    store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    assert store.search_index.enabled is True
    ws_id = current_workspace_id()
    engine = get_or_create_engine(db_uri)

    # Create users + project owned by alice and 5 sessions matching ``orchid`` via each field.
    from omnigent.db.db_models import SqlUser

    proj_id = "11111111111111111111111111111111"
    with engine.begin() as conn:
        for uid in ("alice@example.com", "bob@example.com"):
            if conn.execute(select(SqlUser.id).where(SqlUser.id == uid)).first() is None:
                conn.execute(sa.insert(SqlUser).values(workspace_id=ws_id, id=uid, is_admin=False))
        now_ts = int(datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp())
        conn.execute(
            sa.insert(SqlProject).values(
                workspace_id=ws_id,
                id=proj_id,
                user_id="alice@example.com",
                name="orchid-project",
                created_at=now_ts,
                updated_at=now_ts,
            )
        )

    def _mk(title: str, *, owner: str = "alice@example.com") -> str:
        c = store.create_conversation(title=title)
        perms.grant(owner, c.id, LEVEL_OWNER)
        return c.id

    s_title = _mk("Orchid architecture review")
    s_project = _mk("Sprint kickoff")
    s_branch = _mk("Branch sync")
    s_label = _mk("Label triage")
    s_digest = _mk("General discussion")
    s_cjk = _mk("归档会话检索 冷存测试")
    s_bob = _mk("Orchid secret bob", owner="bob@example.com")

    with engine.begin() as conn:
        from omnigent.db.db_models import SqlConversationMetadata

        for sid in (s_title, s_project, s_branch, s_label, s_digest, s_cjk, s_bob):
            conn.execute(
                sa.update(SqlConversationMetadata)
                .where(
                    SqlConversationMetadata.workspace_id == ws_id,
                    SqlConversationMetadata.id == sid,
                )
                .values(
                    host_id="33" * 16,
                    workspace="/opt/work/omnigent/fork/wt",
                    liveness_root_id=sid,
                )
            )
        conn.execute(
            sa.update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == ws_id,
                SqlConversationMetadata.id == s_project,
            )
            .values(project_id=proj_id)
        )
        conn.execute(
            sa.update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == ws_id,
                SqlConversationMetadata.id == s_branch,
            )
            .values(git_branch="feature/orchid-branch")
        )

    store.search_index.upsert_metadata(ws_id, s_project)
    store.search_index.upsert_metadata(ws_id, s_branch)
    store.set_labels(s_label, {"topic": "orchid-label", "path": "50%_raw\\dir"})
    store.append(
        s_digest,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data={
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Investigate orchid latency spike"}
                    ],
                },
            )
        ],
    )
    store.append(
        s_cjk,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_cjk",
                data={
                    "role": "assistant",
                    "agent": "codex",
                    "content": [
                        {"type": "output_text", "text": "在冷存前完成 26SLM-013 索引验证"}
                    ],
                },
            )
        ],
    )
    # Refresh digests cleanly.
    store.search_index.refresh_dirty_batch(limit=50, workspace_id=ws_id)

    # Share s_digest (live hot) with bob@example.com for shared visibility test.
    perms.grant("bob@example.com", s_digest, LEVEL_READ)

    # 1. All 5 fields match under scope="index", title ranks above metadata above digest.
    page = store.search_index.search(
        ws_id, query="orchid", scope="index", visibility="mine", caller="alice@example.com"
    )
    assert page.search_mode == "native_fts"
    hit_ids = [h.session_id for h in page.hits]
    assert set(hit_ids) == {s_title, s_project, s_branch, s_label, s_digest}
    assert s_bob not in hit_ids
    assert hit_ids[0] == s_title

    # 2. scope="title" returns ONLY title match.
    title_only = store.search_index.search(
        ws_id, query="orchid", scope="title", visibility="mine", caller="alice@example.com"
    )
    assert [h.session_id for h in title_only.hits] == [s_title]

    # 3. 2-char CJK + mixed CJK & identifier search works cleanly across dialects.
    cjk_hits = store.search_index.search(
        ws_id, query="冷存", scope="index", visibility="mine", caller="alice@example.com"
    )
    assert [h.session_id for h in cjk_hits.hits] == [s_cjk]
    mixed_hits = store.search_index.search(
        ws_id, query="冷存 26SLM-013", scope="index", visibility="mine", caller="alice@example.com"
    )
    assert [h.session_id for h in mixed_hits.hits] == [s_cjk]

    # 4. Literal wildcards / slashes / 1-char CJK route to index_like_fallback safely.
    lit_pct = store.search_index.search(
        ws_id, query="50%_raw", scope="index", visibility="mine", caller="alice@example.com"
    )
    assert lit_pct.search_mode == "index_like_fallback"
    assert [h.session_id for h in lit_pct.hits] == [s_label]

    lit_1char = store.search_index.search(
        ws_id, query="冷", scope="index", visibility="mine", caller="alice@example.com"
    )
    assert lit_1char.search_mode == "index_like_fallback"
    assert [h.session_id for h in lit_1char.hits] == [s_cjk]

    # 5. Shared visibility sees only shared hot sessions, not bob's own or unshared alice rows.
    bob_shared = store.search_index.search(
        ws_id, query="orchid", scope="index", visibility="shared", caller="bob@example.com"
    )
    assert [h.session_id for h in bob_shared.hits] == [s_digest]
    bob_all = store.search_index.search(
        ws_id, query="orchid", scope="index", visibility="all", caller="bob@example.com"
    )
    assert {h.session_id for h in bob_all.hits} == {s_bob, s_digest}

    # Verify SqlSessionPermission count stayed intact for s_digest.
    with engine.connect() as conn:
        perm_cnt = conn.execute(
            select(sa.func.count())
            .select_from(SqlSessionPermission)
            .where(SqlSessionPermission.conversation_id == s_digest)
        ).scalar_one()
        assert perm_cnt == 2


def test_legacy_append_stale_worker_idle_plan_acl_and_sqlite_cap(tmp_path: Path) -> None:
    """RED regressions for Findings 5, 8, 9, 10."""
    from datetime import UTC, datetime

    from omnigent.db.db_models import SqlSessionPermission, SqlUser
    from omnigent.stores.conversation_store.search_index import STORAGE_TIER_HOT

    uri = f"sqlite:///{tmp_path / 'review_store_fixes.db'}"
    store = SqlAlchemyConversationStore(uri)
    perms = SqlAlchemyPermissionStore(uri)
    engine = get_or_create_engine(uri)
    ws_id = current_workspace_id()

    try:
        with engine.begin() as conn:
            for uid in ("alice@example.com", "bob@example.com"):
                conn.execute(sa.insert(SqlUser).values(workspace_id=ws_id, id=uid, is_admin=False))

        # Finding 8a: Existing conversation lacking search index row gets a new append ->
        # must NOT falsely set digest_version=1 from the append batch alone; backfill finishes it.
        legacy = store.create_conversation(title="Legacy session")
        perms.grant("alice@example.com", legacy.id, LEVEL_OWNER)
        store.append(
            legacy.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="resp_old",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "legacyalpha"}],
                    },
                )
            ],
        )
        with engine.begin() as conn:
            conn.execute(
                sa.delete(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == ws_id,
                    SqlSessionSearchIndex.session_id == legacy.id,
                )
            )
        store.append(
            legacy.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="resp_new",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "appendbeta"}],
                    },
                )
            ],
        )
        with engine.connect() as conn:
            idx_row = conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == ws_id,
                    SqlSessionSearchIndex.session_id == legacy.id,
                )
            ).first()
            assert idx_row is not None
            assert idx_row.digest_version == 0
            assert idx_row.digest_dirty is True
        assert store.search_index.count_unindexed(ws_id) == 1
        assert store.search_index.backfill_batch(limit=10, workspace_id=ws_id) == 1
        with engine.connect() as conn:
            idx_row = conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == ws_id,
                    SqlSessionSearchIndex.session_id == legacy.id,
                )
            ).first()
            assert idx_row is not None
            assert idx_row.digest_version == 1
            assert idx_row.item_count == 2
            assert "legacyalpha" in idx_row.digest_text
            assert "appendbeta" in idx_row.digest_text

        # Finding 8b: Slower refresh worker must NOT overwrite a newer indexed_position digest.
        concurrent = store.create_conversation(title="Concurrent refresh")
        perms.grant("alice@example.com", concurrent.id, LEVEL_OWNER)
        store.append(
            concurrent.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r0",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "firstturn"}],
                    },
                ),
            ],
        )
        store.append(
            concurrent.id,
            [
                NewConversationItem(
                    type="message",
                    status="completed",
                    response_id="r1",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "secondturn"}],
                    },
                ),
            ],
        )
        orig_compute = store.search_index._compute_digest_for_session_in_tx

        def _slow_compute(*args: object, **kwargs: object) -> tuple[str, str, int]:
            # Simulate newer refresh landing at higher indexed_position before slow worker commits.
            with engine.begin() as conn:
                conn.execute(
                    sa.update(SqlSessionSearchIndex)
                    .where(
                        SqlSessionSearchIndex.workspace_id == ws_id,
                        SqlSessionSearchIndex.session_id == concurrent.id,
                    )
                    .values(
                        digest_text="User: newer_digest_winner",
                        body_tokens="newer_digest_winner",
                        indexed_position=99,
                        latest_visible_position=99,
                        digest_dirty=False,
                        digest_version=1,
                    )
                )
            return orig_compute(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(
            store.search_index, "_compute_digest_for_session_in_tx", side_effect=_slow_compute
        ):
            store.search_index.refresh_dirty_batch(limit=10, workspace_id=ws_id)
        with engine.connect() as conn:
            row = conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == ws_id,
                    SqlSessionSearchIndex.session_id == concurrent.id,
                )
            ).first()
            assert row is not None
            assert row.digest_text == "User: newer_digest_winner"

        # Finding 9: Idle SQLite worker query uses ix_session_search_dirty partial index.
        with engine.connect() as conn:
            plan_rows = conn.execute(
                sa.text(
                    "EXPLAIN QUERY PLAN "
                    "SELECT workspace_id, session_id FROM session_search_index "
                    f"WHERE digest_dirty = 1 AND storage_tier = {STORAGE_TIER_HOT} "
                    "ORDER BY updated_at ASC LIMIT 50"
                )
            ).all()
            plan_text = " ".join(str(r[-1]) for r in plan_rows)
            assert "ix_session_search_dirty" in plan_text

        # Finding 5: Revoking hot SqlSessionPermission denies mine/all search for hot rows.
        with engine.begin() as conn:
            conn.execute(
                sa.delete(SqlSessionPermission).where(
                    SqlSessionPermission.workspace_id == ws_id,
                    SqlSessionPermission.conversation_id == concurrent.id,
                    SqlSessionPermission.user_id == "alice@example.com",
                )
            )
        assert (
            store.search_index.search(
                ws_id, query="newer_digest_winner", caller="alice@example.com", visibility="mine"
            ).hits
            == []
        )
        assert (
            store.search_index.search(
                ws_id, query="newer_digest_winner", caller="alice@example.com", visibility="all"
            ).hits
            == []
        )

        # Finding 10: 550 noise matches in workspace 99 cannot crowd out caller hit in workspace 0.
        now_ts = int(datetime(2026, 12, 10, 12, 0, tzinfo=UTC).timestamp())
        noise_rows = [
            {
                "workspace_id": 99,
                "session_id": f"{i + 1:032x}",
                "root_id": f"{i + 1:032x}",
                "kind": 1,
                "owner_id": "other",
                "title": f"crowdedtopic #{i}",
                "created_at": now_ts,
                "updated_at": now_ts + i,
                "storage_tier": STORAGE_TIER_HOT,
                "digest_version": 1,
                "digest_text": "crowdedtopic",
                "title_tokens": "crowdedtopic",
                "meta_tokens": "",
                "body_tokens": "crowdedtopic",
            }
            for i in range(550)
        ]
        with engine.begin() as conn:
            conn.execute(sa.insert(SqlSessionSearchIndex), noise_rows)
        alice_hit = store.create_conversation(title="My crowdedtopic needle")
        perms.grant("alice@example.com", alice_hit.id, LEVEL_OWNER)
        res = store.search_index.search(
            ws_id, query="crowdedtopic", caller="alice@example.com", visibility="mine", limit=10
        )
        assert [h.session_id for h in res.hits] == [alice_hit.id]
    finally:
        clear_engine_cache()
