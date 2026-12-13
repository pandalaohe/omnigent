"""Database-backend tests for cold-archive registry, identity, pack/delete, and restore.

Runs against whichever backend ``db_uri`` targets (SQLite, PostgreSQL, MySQL,
or CockroachDB) so column serialization, shared-row cleanup, DB-pinned archive
identity, and full pack -> delete -> restore round-trips are verified across all
supported engines.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import insert, select, update

from omnigent.db.db_models import (
    SqlComment,
    SqlConversation,
    SqlDetachedCard,
    SqlInboxItem,
    SqlPolicy,
    SqlSessionJournalEntry,
    SqlSessionJournalHead,
    SqlSessionPeerMessage,
    SqlSessionSuccession,
    SqlUsageTurnAdmission,
    SqlWorkflow,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import NewConversationItem
from omnigent.server.session_archive import ColdArchive, normalize_root_id
from omnigent.server.session_archive_tables import (
    NOT_SESSION_SCOPED,
    SESSION_TABLES,
    all_base_tables,
)
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore


def _utc(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, 0, 0, 0, tzinfo=UTC).timestamp())


def test_db_registry_covers_all_tables() -> None:
    all_tables = set(all_base_tables())
    assert all_tables == set(SESSION_TABLES) | set(NOT_SESSION_SCOPED)
    assert not (set(SESSION_TABLES) & set(NOT_SESSION_SCOPED))


async def test_db_archive_identity_pack_delete_shared_and_restore(
    db_uri: str, tmp_path: Path
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    archive_dir = tmp_path / "cold"
    archive_dir.mkdir()
    engine = get_or_create_engine(db_uri)

    archive = ColdArchive(archive_dir, store, artifact_store=artifacts, min_free_bytes=0)
    assert archive.state().status == "blocked"
    assert archive.state().reason == "not_initialized"

    archive_id = archive.initialize()
    ready = archive.state()
    assert ready.status == "ready" and ready.archive_id == archive_id

    ts = _utc(2026, 9, 15)
    root = store.create_conversation(title="DB roundtrip root")
    child = store.create_conversation(parent_conversation_id=root.id, title="DB roundtrip child")
    peer_live = store.create_conversation(title="Live peer session")
    store.append(
        root.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_db_1",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "db search token"}],
                },
            )
        ],
    )
    frow = files.create(
        session_id=root.id,
        filename="data.bin",
        bytes=4,
        content_type="application/octet-stream",
    )
    blob_key = frow.blob_key or frow.id
    artifacts.put(blob_key, b"\xaa\xbb\xcc\xdd")

    with engine.begin() as conn:
        for sid in (root.id, child.id):
            conn.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == sid,
                )
                .values(archived=True, archived_at=ts, updated_at=ts)
            )
        conn.execute(
            insert(SqlDetachedCard).values(
                workspace_id=0,
                elicitation_id="card-db-1",
                session_id=root.id,
                kind="question",
                state="pending",
                mirror=False,
                params="{}",
                payload="{}",
                created_at=ts,
                expires_at=ts + 86400,
            )
        )
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=root.id,
                id="1a" * 16,
                path="/opt/work/omnigent/fork/wt/app.py",
                start_index=1,
                end_index=3,
                body="compressed comment payload " * 4,
                status=1,
                created_at=ts,
                updated_at=ts,
            )
        )
        conn.execute(
            insert(SqlPolicy).values(
                workspace_id=0,
                id="2b" * 16,
                name="db-policy",
                name_cksum=b"\x01\x02\x03\x04" * 8,
                session_id=root.id,
                created_at=ts,
                type=1,
                handler="allow",
                enabled=True,
                scope=1,
            )
        )
        conn.execute(
            insert(SqlSessionJournalHead).values(
                workspace_id=0, conversation_id=root.id, next_position=1
            )
        )
        conn.execute(
            insert(SqlSessionJournalEntry).values(
                workspace_id=0,
                conversation_id=root.id,
                position=0,
                created_at=ts,
                id="3c" * 16,
                kind=1,
                idempotency_key="idem-db-1",
                content=b"\xfe\xed\xfa\xce",
            )
        )
        conn.execute(
            insert(SqlInboxItem).values(
                workspace_id=0,
                id="4d" * 16,
                user_id="owner@example.com",
                source_session_id=root.id,
                agent_id="5e" * 16,
                dedupe_key="dedupe-db-1",
                status=1,
                content={"msg": "hello", "count": 2},
                created_at=ts,
            )
        )
        conn.execute(
            insert(SqlUsageTurnAdmission).values(
                workspace_id=0,
                owner_digest=b"digest0123456789",
                admission_id="adm-db-1",
                session_id=root.id,
                admitted_at=float(ts),
                source="web",
            )
        )
        conn.execute(
            insert(SqlSessionPeerMessage).values(
                workspace_id=0,
                id="6f" * 16,
                sender_session_id=root.id,
                receiver_session_id=peer_live.id,
                ref="peer-ref-1",
                text="cross-session message",
                state="delivered",
                created_at=ts,
                expires_at=ts + 86400,
                relay_depth=0,
            )
        )
        conn.execute(
            insert(SqlSessionSuccession).values(
                workspace_id=0,
                id="succ-db-1",
                old_id=root.id,
                new_id=peer_live.id,
                phase="done",
                direct_ids="[]",
                moved_ids="[]",
                created_at=ts,
                updated_at=ts,
            )
        )
        conn.execute(
            insert(SqlWorkflow).values(
                workspace_id=0,
                id="7a" * 16,
                user_id="owner@example.com",
                name="wf-db",
                description=b"d",
                plan=b"p",
                created_at=ts,
                updated_at=ts,
                planning_session_id=root.id,
            )
        )

    # Extract & pack
    rows = archive.extract_tree_rows(0, root.id, [child.id, root.id])
    record = archive.write_pack(0, rows, packed_at=_utc(2026, 12, 7))
    assert record.table_counts["conversations"] == 2
    assert record.table_counts["session_peer_messages"] == 1
    assert record.table_counts["session_successions"] == 1
    assert record.blob_count == 1

    # Delete subtree via guarded conversation_store path (atomically cleans files rows too)
    from omnigent.server.session_archive_tables import RetentionDeleteGuard

    cutoff = _utc(2026, 10, 1)
    _, _, snapshots = archive.load_pack_digests_and_snapshots(record)
    for remaining in ([child.id, root.id], [root.id]):
        target_id = remaining[0]
        norm_target = normalize_root_id(target_id)
        guard = RetentionDeleteGuard(
            root_id=root.id,
            expected_subtree_ids=frozenset({norm_target}),
            remaining_member_ids=tuple(remaining),
            expected_fences=dict(record.member_fences),
            expected_archived_at=ts,
            cutoff=cutoff,
            expected_owned_digest=record.member_owned_digests[norm_target],
            packed_row_hashes=record.packed_row_hashes,
            io_lock_factory=archive.io_lock,
            member_index_snapshot=snapshots[norm_target],
        )
        assert await store.delete_conversation(target_id, retention_guard=guard)
        for bkey in guard.deleted_blob_keys:
            if files.is_blob_key_orphaned(bkey):
                artifacts.delete(bkey)
    assert not artifacts.exists(blob_key)
    archive.append_event(
        record,
        "deleted",
        {"deleted_member_ids": [normalize_root_id(child.id), normalize_root_id(root.id)]},
    )

    # Verify owned rows gone, shared rows kept while peer_live exists, reference kept
    with engine.connect() as conn:
        assert conn.execute(select(SqlDetachedCard)).all() == []
        assert conn.execute(select(SqlInboxItem)).all() == []
        assert conn.execute(select(SqlUsageTurnAdmission)).all() == []
        assert conn.execute(select(SqlSessionPeerMessage)).all() != []
        assert conn.execute(select(SqlSessionSuccession)).all() != []
        assert conn.execute(select(SqlWorkflow)).all() != []

    # Restore from pack
    restored = archive.restore_tree(0, root.id)
    assert set(restored.inserted) == {normalize_root_id(root.id), normalize_root_id(child.id)}
    assert artifacts.get(blob_key) == b"\xaa\xbb\xcc\xdd"
    live_root = store.get_conversation(root.id)
    assert live_root is not None and live_root.archived is False
    with engine.connect() as conn:
        pol = conn.execute(select(SqlPolicy)).first()
        assert pol is not None and pol.name_cksum == b"\x01\x02\x03\x04" * 8
        jrow = conn.execute(select(SqlSessionJournalEntry)).first()
        assert jrow is not None and jrow.content == b"\xfe\xed\xfa\xce"
        irow = conn.execute(select(SqlInboxItem)).first()
        assert irow is not None and irow.content == {"msg": "hello", "count": 2}
