"""Database-backend tests for cold-archive registry, identity, pack/delete, and restore.

Runs against whichever backend ``db_uri`` targets (SQLite, PostgreSQL, MySQL,
or CockroachDB) so column serialization, shared-row cleanup, DB-pinned archive
identity, and full pack -> delete -> restore round-trips are verified across all
supported engines.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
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


async def test_db_archive_discussion_pack_delete_and_foreign_seat_guard(
    db_uri: str, tmp_path: Path
) -> None:
    """Standards #3 / R2-5: pack/delete cleans discussion artifacts and blocks unsafe deletes."""
    import uuid

    import pytest

    from omnigent.db.discussion_models import SqlDiscussion
    from omnigent.server.discussions import (
        DiscussionSettings,
        DiscussionStatus,
        SqlAlchemyDiscussionStore,
    )
    from omnigent.server.session_archive_tables import RetentionDeleteGuard, RetentionGuardError

    store = SqlAlchemyConversationStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts_disc"))
    archive_dir = tmp_path / "cold_disc"
    archive_dir.mkdir()
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    engine = get_or_create_engine(db_uri)

    archive = ColdArchive(archive_dir, store, artifact_store=artifacts, min_free_bytes=0)
    archive.initialize()
    ts = _utc(2026, 9, 15)

    starter = store.create_conversation(title="starter")
    seat_b = store.create_conversation(title="seat_b")
    seat_c = store.create_conversation(title="seat_c")
    with engine.begin() as conn:
        for s in (starter, seat_b, seat_c):
            conn.execute(
                update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == s.id,
                )
                .values(archived=True, archived_at=ts, updated_at=ts)
            )

    did = uuid.uuid4().hex
    disc_store.create_discussion(
        discussion_id=did,
        starting_session_id=starter.id,
        owner_id="alice",
        question="Archive roundtrip",
        settings=DiscussionSettings(),
        seats=[
            {
                "letter": "A",
                "session_id": starter.id,
                "role": "moderator",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "B",
                "session_id": seat_b.id,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
            {
                "letter": "C",
                "session_id": seat_c.id,
                "role": "member",
                "origin": "reused",
                "state": "ready",
            },
        ],
        now_ms=100,
    )
    ev = disc_store.save_evidence(
        discussion_id=did,
        starting_session_id=starter.id,
        source_session_id=seat_b.id,
        kind="read",
        title="Pinned doc",
        excerpt="Excerpt",
        full_text_bytes=b"Full discussion archive payload",
        redacted=False,
        source="/opt/work/omnigent/fork/wt/doc.md:1-3",
        host="tmb",
        by_seat="B",
        round_num=1,
        source_item_id="item_arc",
        source_response_id="resp_arc",
        now_ms=101,
    )
    assert artifacts.exists(ev.full_artifact_key)

    # Deleting a foreign active seat BEFORE adjournment fails closed.
    rows_b = archive.extract_tree_rows(0, seat_b.id, [seat_b.id])
    rec_b = archive.write_pack(0, rows_b, packed_at=_utc(2026, 12, 7))
    _, _, snaps_b = archive.load_pack_digests_and_snapshots(rec_b)
    norm_b = normalize_root_id(seat_b.id)
    guard_b = RetentionDeleteGuard(
        root_id=seat_b.id,
        expected_subtree_ids=frozenset({norm_b}),
        remaining_member_ids=(seat_b.id,),
        expected_fences=dict(rec_b.member_fences),
        expected_archived_at=ts,
        cutoff=_utc(2026, 10, 1),
        expected_owned_digest=rec_b.member_owned_digests[norm_b],
        packed_row_hashes=rec_b.packed_row_hashes,
        io_lock_factory=archive.io_lock,
        member_index_snapshot=snaps_b[norm_b],
    )
    with pytest.raises(RetentionGuardError, match="active seat"):
        await store.delete_conversation(seat_b.id, retention_guard=guard_b)

    # Adjourn (with obligations ACTIVE) -> deleting starter STILL blocked by unreleased obligation!
    gen = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=200)
    assert gen is not None
    disc_store.apply_coordinator_transition(
        did,
        expected_lease_generation=gen,
        now_ms=201,
        discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 201},
        ensure_obligations=True,
        release_active_guards=True,
    )
    rows_a = archive.extract_tree_rows(0, starter.id, [starter.id])
    rec_a = archive.write_pack(0, rows_a, packed_at=_utc(2026, 12, 7))
    assert rec_a.table_counts["discussions"] == 1
    assert rec_a.blob_count == 1
    _, _, snaps_a = archive.load_pack_digests_and_snapshots(rec_a)
    norm_a = normalize_root_id(starter.id)
    guard_a_blocked = RetentionDeleteGuard(
        root_id=starter.id,
        expected_subtree_ids=frozenset({norm_a}),
        remaining_member_ids=(starter.id,),
        expected_fences=dict(rec_a.member_fences),
        expected_archived_at=ts,
        cutoff=_utc(2026, 10, 1),
        expected_owned_digest=rec_a.member_owned_digests[norm_a],
        packed_row_hashes=rec_a.packed_row_hashes,
        io_lock_factory=archive.io_lock,
        member_index_snapshot=snaps_a[norm_a],
    )
    with pytest.raises(RetentionGuardError, match="release obligations"):
        await store.delete_conversation(starter.id, retention_guard=guard_a_blocked)

    # Open obligations -> starter pack/delete removes discussion rows+blob; restore recovers both.
    for sid in (starter.id, seat_b.id, seat_c.id):
        draining_ob = disc_store.transition_obligation_draining(sid, discussion_id=did, now_ms=202)
        assert draining_ob is not None
        assert disc_store.atomic_open_obligation_if_empty(
            sid, expected_fence_generation=draining_ob.fence_generation, now_ms=202
        )
    guard_a_ok = RetentionDeleteGuard(
        root_id=starter.id,
        expected_subtree_ids=frozenset({norm_a}),
        remaining_member_ids=(starter.id,),
        expected_fences=dict(rec_a.member_fences),
        expected_archived_at=ts,
        cutoff=_utc(2026, 10, 1),
        expected_owned_digest=rec_a.member_owned_digests[norm_a],
        packed_row_hashes=rec_a.packed_row_hashes,
        io_lock_factory=archive.io_lock,
        member_index_snapshot=snaps_a[norm_a],
    )
    assert await store.delete_conversation(starter.id, retention_guard=guard_a_ok)
    for bkey in guard_a_ok.deleted_blob_keys:
        artifacts.delete(bkey)
    assert not artifacts.exists(ev.full_artifact_key)
    with engine.connect() as conn:
        assert conn.execute(select(SqlDiscussion)).all() == []

    archive.restore_tree(0, starter.id)
    assert artifacts.get(ev.full_artifact_key) == b"Full discussion archive payload"
    restored_ev = disc_store.get_evidence(did, 1)
    assert restored_ev is not None and restored_ev.title == "Pinned doc"


@pytest.mark.asyncio
async def test_unguarded_delete_blocks_before_conversation_loss_and_cleans_blobs(
    db_uri: str, tmp_path: Path
) -> None:
    """R2-5/R2-6: ordinary delete preflights before AP deletion and collects discussion blobs."""
    import asyncio
    import uuid

    import pytest

    from omnigent.db.discussion_models import SqlDiscussion
    from omnigent.server.discussions import (
        DiscussionSettings,
        DiscussionStatus,
        SqlAlchemyDiscussionStore,
    )
    from omnigent.server.session_archive_tables import RetentionGuardError

    store = SqlAlchemyConversationStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts_unguarded"))
    disc_store = SqlAlchemyDiscussionStore(db_uri, artifact_store=artifacts)
    engine = get_or_create_engine(db_uri)
    try:
        starter = await asyncio.to_thread(store.create_conversation, title="Starter")
        seat_b = await asyncio.to_thread(store.create_conversation, title="Member B")
        mod_c = await asyncio.to_thread(store.create_conversation, title="Moderator")
        did = uuid.uuid4().hex
        disc_store.create_discussion(
            discussion_id=did,
            starting_session_id=starter.id,
            owner_id="alice",
            question="Test unguarded delete",
            settings=DiscussionSettings(),
            seats=[
                {
                    "letter": "A",
                    "session_id": starter.id,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "B",
                    "session_id": seat_b.id,
                    "role": "member",
                    "origin": "reused",
                    "state": "ready",
                },
                {
                    "letter": "C",
                    "session_id": mod_c.id,
                    "role": "moderator",
                    "origin": "reused",
                    "state": "ready",
                },
            ],
            now_ms=100,
        )

        # Foreign active seat refuses BEFORE SqlConversation is destroyed.
        with pytest.raises(RetentionGuardError, match="active seat"):
            await store.delete_conversation(seat_b.id)
        assert await asyncio.to_thread(store.get_conversation, seat_b.id) is not None

        # Create committed evidence, then flip to WRITING to simulate an in-flight writer.
        ev_writing = disc_store.save_evidence(
            discussion_id=did,
            starting_session_id=starter.id,
            source_session_id=starter.id,
            kind="snippet",
            title="Pending upload",
            excerpt="stub",
            full_text_bytes=b"writing-payload",
            redacted=False,
            source="doc",
            host="tmb",
            by_seat="A",
            round_num=1,
            source_item_id="i1",
            source_response_id="r1",
            now_ms=101,
        )
        from omnigent.db.discussion_models import SqlDiscussionEvidence
        from omnigent.server.discussions.types import ArtifactState

        with engine.begin() as conn:
            conn.execute(
                update(SqlDiscussionEvidence)
                .where(
                    SqlDiscussionEvidence.discussion_id == did,
                    SqlDiscussionEvidence.ev_num == ev_writing.ev_num,
                )
                .values(artifact_state=int(ArtifactState.WRITING))
            )
        gen = disc_store.claim_or_renew_lease(did, owner="coord", ttl_s=60, now_ms=102)
        assert gen is not None
        disc_store.apply_coordinator_transition(
            did,
            expected_lease_generation=gen,
            now_ms=103,
            discussion_updates={"status": DiscussionStatus.ADJOURNED, "adjourned_at": 103},
            ensure_obligations=True,
            release_active_guards=True,
        )

        # Unresolved obligation blocks starter deletion BEFORE AP deletion.
        with pytest.raises(RetentionGuardError, match="release obligations"):
            await store.delete_conversation(starter.id)
        assert await asyncio.to_thread(store.get_conversation, starter.id) is not None

        # Open obligations -> in-flight WRITING evidence still blocks BEFORE AP deletion.
        for sid in (starter.id, seat_b.id, mod_c.id):
            draining = disc_store.transition_obligation_draining(
                sid, discussion_id=did, now_ms=104
            )
            assert draining is not None
            assert disc_store.atomic_open_obligation_if_empty(
                sid, expected_fence_generation=draining.fence_generation, now_ms=104
            )
        with pytest.raises(RetentionGuardError, match="upload still in progress"):
            await store.delete_conversation(starter.id)
        assert await asyncio.to_thread(store.get_conversation, starter.id) is not None

        # Settle WRITING evidence -> ordinary unguarded deletion succeeds and returns blob keys.
        with engine.begin() as conn:
            conn.execute(
                update(SqlDiscussionEvidence)
                .where(
                    SqlDiscussionEvidence.discussion_id == did,
                    SqlDiscussionEvidence.ev_num == ev_writing.ev_num,
                )
                .values(artifact_state=int(ArtifactState.COMMITTED))
            )
        deleted_blobs: set[str] = set()
        assert await store.delete_conversation(starter.id, deleted_blob_keys_out=deleted_blobs)
        assert ev_writing.full_artifact_key in deleted_blobs
        assert await asyncio.to_thread(store.get_conversation, starter.id) is None
        with engine.connect() as conn:
            assert conn.execute(select(SqlDiscussion)).all() == []
    finally:
        engine.dispose()
