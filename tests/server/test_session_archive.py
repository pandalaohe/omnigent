"""Comprehensive tests for monthly cold-archive retention, registry, restore, and routes."""

from __future__ import annotations

import errno
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete as sa_delete
from sqlalchemy import insert, inspect, select, update

from omnigent.db.db_models import (
    SqlComment,
    SqlConversation,
    SqlInboxItem,
    SqlPolicy,
    SqlSessionJournalEntry,
    SqlSessionJournalHead,
    SqlSessionPeerMessage,
    SqlSessionSuccession,
    SqlSubtreeCancelOp,
    SqlSubtreeCancelTarget,
    SqlUsageTurnAdmission,
    SqlWorkflow,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.session_archive import (
    MANIFEST_FILENAME,
    MARKER_FILENAME,
    ColdArchive,
    ColdArchiveVerificationError,
    day_cutoff_epoch,
    normalize_root_id,
)
from omnigent.server.session_archive_tables import (
    NOT_SESSION_SCOPED,
    SESSION_TABLES,
    all_base_tables,
    table_for_name,
)
from omnigent.server.session_retention import SessionRetention
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

_FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "session_archive"


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp())


@pytest.fixture
def env(
    app: FastAPI, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    archive_dir = tmp_path / "cold-archive"
    archive_dir.mkdir()
    config: dict[str, object] = {
        "session_retention_days": 60,
        "session_archive_dir": str(archive_dir),
    }
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    monkeypatch.setattr("omnigent.server.server_config.load_server_config", lambda: config)
    monkeypatch.setattr("omnigent.server.session_retention.DELETE_DELAY_S", 0)
    store = SqlAlchemyConversationStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    archive = ColdArchive(archive_dir, store, artifact_store=artifacts, min_free_bytes=0)
    job = SessionRetention(
        store,
        app.state.delete_session_authorized,
        session_tree_idle=app.state.session_tree_idle,
        data_dir=tmp_path,
        artifact_store=artifacts,
        archive_factory=lambda root: ColdArchive(
            root, store, artifact_store=artifacts, min_free_bytes=0
        ),
    )
    app.state.session_retention._artifact_store = artifacts
    app.state.session_retention._archive_factory = lambda root: ColdArchive(
        root, store, artifact_store=artifacts, min_free_bytes=0
    )
    return SimpleNamespace(
        app=app,
        store=store,
        files=SqlAlchemyFileStore(db_uri),
        artifacts=artifacts,
        archive_dir=archive_dir,
        archive=archive,
        job=job,
        config=config,
        engine=get_or_create_engine(db_uri),
        tmp_path=tmp_path,
    )


def _age(env: SimpleNamespace, session_id: str, **values: object) -> None:
    with env.engine.begin() as connection:
        connection.execute(
            update(SqlConversation)
            .where(
                SqlConversation.workspace_id == current_workspace_id(),
                SqlConversation.id == session_id,
            )
            .values(**values)
        )


def _make_tree(
    env: SimpleNamespace,
    *,
    title: str = "Archived tree",
    activity_ts: int,
    archived_ts: int,
) -> tuple[str, str]:
    root = env.store.create_conversation(title=title)
    child = env.store.create_conversation(parent_conversation_id=root.id, title=f"{title} child")
    env.store.append(
        root.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"hello {title}"}],
                },
            )
        ],
    )
    for sid in (root.id, child.id):
        _age(env, sid, archived=True, archived_at=archived_ts, updated_at=activity_ts)
    return root.id, child.id


# ── Idle auto-archive provenance survives a restore as a fresh window ─────────


async def test_restore_of_an_idle_archived_root_restarts_its_idle_clock(
    env: SimpleNamespace,
) -> None:
    """A restore is an unarchive: no auto-archive provenance, fresh idle clock.

    The packed rows carry the root's last activity, which for an idle-archived
    tree is already past the idle window. Restoring it unchanged would hand the
    next sweep a row it archives again immediately.
    """
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Idle archived",
        activity_ts=_utc(2026, 9, 20, 10, 0),
        archived_ts=_utc(2026, 9, 21, 10, 0),
    )
    env.store.set_labels(
        root,
        {
            "omnigent.archive_reason": "idle_auto_archive",
            "omnigent.archived_by": "auto_archive",
        },
    )

    summary = await env.job.sweep_once(now=_utc(2026, 12, 7, 12, 0))
    assert summary.trees_deleted == 1 and summary.errors == 0

    restored = env.archive.restore_tree(0, root)

    assert normalize_root_id(root) in restored.inserted
    conversation = env.store.get_conversation(root)
    assert conversation is not None
    assert conversation.archived is False
    assert "omnigent.archive_reason" not in conversation.labels
    assert "omnigent.archived_by" not in conversation.labels
    assert conversation.updated_at > _utc(2026, 9, 20, 10, 0)
    # The child keeps its packed clock: only the restored root gets the window.
    child_conversation = env.store.get_conversation(child)
    assert child_conversation is not None
    assert child_conversation.updated_at == _utc(2026, 9, 20, 10, 0)


async def test_restore_of_a_manually_archived_root_also_restarts_its_clock(
    env: SimpleNamespace,
) -> None:
    """Any restore is an unarchive: no packed timestamp can pre-age it."""
    env.archive.initialize()
    root, _child = _make_tree(
        env,
        title="Manually archived",
        activity_ts=_utc(2026, 9, 20, 10, 0),
        archived_ts=_utc(2026, 9, 21, 10, 0),
    )
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7, 12, 0))
    assert summary.trees_deleted == 1 and summary.errors == 0

    env.archive.restore_tree(0, root)

    conversation = env.store.get_conversation(root)
    assert conversation is not None
    assert conversation.archived is False
    assert conversation.updated_at > _utc(2026, 9, 20, 10, 0)


# ── Scenario 17: Ownership registry all-tables guard ──────────────────────────


def test_registry_covers_every_table_on_both_bases() -> None:
    all_tables = all_base_tables()
    declared = set(SESSION_TABLES) | set(NOT_SESSION_SCOPED)
    assert not (set(SESSION_TABLES) & set(NOT_SESSION_SCOPED))
    assert set(all_tables) == declared
    for name, rule in SESSION_TABLES.items():
        table = table_for_name(name)
        for col in rule.selectors:
            assert col in table.c, f"Missing selector column {name}.{col}"
        if rule.disposition in ("owned", "shared"):
            assert "workspace_id" in table.c
            assert rule.selectors


def test_registry_guard_catches_unregistered_table(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tables = {**all_base_tables(), "brand_new_unregistered_table": object()}
    monkeypatch.setattr(
        "omnigent.server.session_archive_tables.all_base_tables", lambda: fake_tables
    )
    missing = set(fake_tables) - (set(SESSION_TABLES) | set(NOT_SESSION_SCOPED))
    assert missing == {"brand_new_unregistered_table"}


# ── Scenarios 1, 2, 3: Cutoff arithmetic, boundary, late archive, pacing ───


def test_day_cutoff_arithmetic() -> None:
    assert day_cutoff_epoch(60, now=_utc(2026, 12, 7, 15, 30)) == _utc(2026, 10, 8, 15, 30)
    assert day_cutoff_epoch(60, now=_utc(2026, 12, 1, 0, 0)) == _utc(2026, 10, 2, 0, 0)
    assert day_cutoff_epoch(60, now=_utc(2027, 1, 15, 8, 0)) == _utc(2026, 11, 16, 8, 0)
    assert day_cutoff_epoch(0, now=_utc(2027, 2, 1, 0, 0)) == _utc(2027, 2, 1, 0, 0)


async def test_happy_path_order_and_single_pause_per_tree(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="September work",
        activity_ts=_utc(2026, 9, 20, 10, 0),
        archived_ts=_utc(2026, 9, 21, 10, 0),
    )
    events_order: list[str] = []
    manifest_path = env.archive_dir / "w0" / "2026-09" / MANIFEST_FILENAME
    orig_delete = env.app.state.delete_session_authorized

    async def tracked_delete(session_id: str) -> object:
        # Must already have a durable packed manifest line before ANY delete starts.
        assert manifest_path.is_file()
        lines = [json.loads(ln) for ln in manifest_path.read_text(encoding="utf-8").splitlines()]
        assert any(ln["event"] == "packed" for ln in lines)
        events_order.append(f"delete:{normalize_root_id(session_id)}")
        return await orig_delete(session_id)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("omnigent.server.session_retention.DELETE_DELAY_S", 0.2)
    monkeypatch.setattr("omnigent.server.session_retention._sleep", fake_sleep)
    env.job._delete_session = tracked_delete

    summary = await env.job.sweep_once(now=_utc(2026, 12, 7, 12, 0))

    assert summary.mode == "on"
    assert summary.trees_packed == 1
    assert summary.trees_deleted == 1
    assert summary.sessions_deleted == 2
    assert sleeps == [0.2]  # One pause per tree, not per session.
    assert events_order == [
        f"delete:{normalize_root_id(child)}",
        f"delete:{normalize_root_id(root)}",
    ]
    manifest_lines = [
        json.loads(ln) for ln in manifest_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [ln["event"] for ln in manifest_lines] == ["packed", "deleted"]


async def test_boundary_and_late_archive(env: SimpleNamespace) -> None:
    env.archive.initialize()
    leaves, _ = _make_tree(
        env,
        title="Boundary leaves",
        activity_ts=_utc(2026, 10, 1, 23, 59, 59),
        archived_ts=_utc(2026, 10, 1, 23, 59, 59),
    )
    stays, _ = _make_tree(
        env,
        title="Boundary stays",
        activity_ts=_utc(2026, 10, 2, 0, 0, 0),
        archived_ts=_utc(2026, 10, 1, 23, 59, 59),
    )
    late, _ = _make_tree(
        env,
        title="Late archive",
        activity_ts=_utc(2026, 9, 15, 0, 0, 0),
        archived_ts=_utc(2026, 11, 20, 0, 0, 0),
    )

    first = await env.job.sweep_once(now=_utc(2026, 12, 1, 0, 0, 0))
    assert first.trees_deleted == 1
    assert env.store.get_conversation(leaves) is None
    assert env.store.get_conversation(stays) is not None
    assert env.store.get_conversation(late) is not None

    # On 2026-12-03, cutoff is 2026-10-04: late (archived Nov 20) still stays.
    dec3 = await env.job.sweep_once(now=_utc(2026, 12, 3, 0, 0, 0))
    assert env.store.get_conversation(stays) is None
    assert env.store.get_conversation(late) is not None
    assert dec3.trees_deleted == 1

    # On 2027-01-20, cutoff is 2026-11-21: late finally leaves.
    jan20 = await env.job.sweep_once(now=_utc(2027, 1, 20, 0, 0, 0))
    assert jan20.trees_deleted == 1
    assert env.store.get_conversation(late) is None


# ── Scenarios 4, 5, 6: Blocked states delete nothing ────────────────────────


async def test_blocked_states_delete_nothing(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _ = _make_tree(
        env,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    now = _utc(2026, 12, 7)

    # 4: Unset folder
    env.config.pop("session_archive_dir", None)
    s_unset = await env.job.sweep_once(now=now)
    assert s_unset.mode == "blocked" and s_unset.blocked_reason == "archive_dir_unset"
    assert s_unset.sessions_deleted == 0 and env.store.get_conversation(root) is not None

    # 5a: Not initialized
    env.config["session_archive_dir"] = str(env.archive_dir)
    s_uninit = await env.job.sweep_once(now=now)
    assert s_uninit.mode == "blocked" and s_uninit.blocked_reason == "not_initialized"
    assert s_uninit.sessions_deleted == 0

    # Initialize, then simulate wrong disk (marker missing and id mismatch)
    pinned_id = env.archive.initialize()
    marker = env.archive_dir / MARKER_FILENAME
    marker.unlink()
    s_missing = await env.job.sweep_once(now=now)
    assert s_missing.mode == "blocked" and s_missing.blocked_reason == "marker_missing"
    assert s_missing.sessions_deleted == 0
    with pytest.raises(OmnigentError) as exc_info:
        env.archive.initialize()
    assert exc_info.value.code == ErrorCode.CONFLICT

    marker.write_text(json.dumps({"archive_id": "wrong-disk-id"}), encoding="utf-8")
    s_mismatch = await env.job.sweep_once(now=now)
    assert s_mismatch.mode == "blocked" and s_mismatch.blocked_reason == "archive_id_mismatch"
    assert s_mismatch.sessions_deleted == 0

    # Restore valid marker, test split DB (Scenario 6)
    marker.write_text(json.dumps({"archive_id": pinned_id}), encoding="utf-8")
    monkeypatch.setattr(
        SqlAlchemyConversationStore, "is_split_conversation_db", property(lambda self: True)
    )
    s_split = await env.job.sweep_once(now=now)
    assert s_split.mode == "blocked" and s_split.blocked_reason == "split_database"
    assert s_split.sessions_deleted == 0
    assert env.store.get_conversation(root) is not None


# ── Scenarios 7 & 8: Disk full (ENOSPC) and counter mismatch ──────────────


async def test_enospc_removes_tmp_and_deletes_nothing(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.archive.initialize()
    root, _ = _make_tree(
        env,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )

    def fail_write(_self: object, _b: object) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr("omnigent.server.session_archive._HashingWriter.write", fail_write)
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.errors == 1 and summary.sessions_deleted == 0
    assert env.store.get_conversation(root) is not None
    month_dir = env.archive_dir / "w0" / "2026-09"
    assert list(month_dir.glob("*.tmp")) == []
    assert not (month_dir / MANIFEST_FILENAME).exists()


async def test_counter_mismatch_raises_and_deletes_nothing(env: SimpleNamespace) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    tree_rows = env.archive.extract_tree_rows(0, root, [child, root])
    # Drop one conversation row to simulate a silent serializer/extractor mismatch.
    tree_rows.table_rows["conversations"].pop()
    with pytest.raises(ColdArchiveVerificationError):
        env.archive.write_pack(0, tree_rows, packed_at=_utc(2026, 12, 7))
    assert env.store.get_conversation(root) is not None
    assert not (env.archive_dir / "w0" / "2026-09" / MANIFEST_FILENAME).exists()


# ── Scenarios 10 & 11: Fence mismatch (next_position) and crash resume ────


async def test_fence_stops_delete_when_next_position_moves_without_updated_at(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    orig_delete = env.app.state.delete_session_authorized

    async def mutate_root_position_after_child(session_id: str) -> object:
        res = await orig_delete(session_id)
        if session_id == child:
            # Bump next_position on root WITHOUT touching updated_at!
            _age(env, root, next_position=999)
        return res

    env.job._delete_session = mutate_root_position_after_child
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))

    assert summary.sessions_deleted == 1 and summary.skipped == 1
    assert env.store.get_conversation(child) is None
    assert env.store.get_conversation(root) is not None
    gens = env.archive.generations(0, root)
    assert len(gens) == 1 and gens[0].status == "interrupted"


async def test_crash_after_packed_resumes_without_second_generation(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    # Simulate a crash right after durable pack + manifest `packed` line.
    tree_rows = env.archive.extract_tree_rows(0, root, [child, root])
    first_rec = env.archive.write_pack(0, tree_rows, packed_at=_utc(2026, 12, 7))
    assert first_rec.status == "packed"

    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_packed == 0
    assert summary.trees_deleted == 1
    assert summary.sessions_deleted == 2
    assert env.store.get_conversations([root, child]) == {}
    gens = env.archive.generations(0, root)
    assert len(gens) == 1 and gens[0].generation == first_rec.generation
    assert gens[0].status == "deleted"


# ── Scenarios 12, 13, 14, 15, 16, 18: Restore, FTS, older fixture, shared ─


async def test_restore_same_revision_roundtrip_fts_and_duplicate_409(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Full roundtrip",
        activity_ts=_utc(2026, 9, 20),
        archived_ts=_utc(2026, 9, 21),
    )
    env.store.append(
        root,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_search",
                data={
                    "role": "assistant",
                    "agent": "assistant",
                    "content": [
                        {"type": "output_text", "text": "unique xylophone telemetry marker"}
                    ],
                },
            )
        ],
    )
    # Add blob attachment + purged blob attachment + binary/JSON/compressed rows.
    f_present = env.files.create(
        session_id=root,
        filename="present.bin",
        bytes=5,
        content_type="application/octet-stream",
    )
    present_key = f_present.blob_key or f_present.id
    env.artifacts.put(present_key, b"\x00\x01\x02\x03\x04")
    f_purged = env.files.create(
        session_id=child,
        filename="purged.bin",
        bytes=99,
        content_type="application/octet-stream",
    )
    purged_key = f_purged.blob_key or f_purged.id

    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=root,
                id="a1" * 16,
                path="/opt/work/omnigent/fork/wt/main.py",
                start_index=1,
                end_index=5,
                body="compressed comment body " * 5,
                status=1,
                created_at=_utc(2026, 9, 20),
                updated_at=_utc(2026, 9, 20),
            )
        )
        conn.execute(
            insert(SqlPolicy).values(
                workspace_id=0,
                id="b2" * 16,
                name="session-policy",
                name_cksum=b"\xde\xad\xbe\xef" * 8,
                session_id=root,
                created_at=_utc(2026, 9, 20),
                type=1,
                handler="allow",
                enabled=True,
                scope=1,
            )
        )
        conn.execute(
            insert(SqlSessionJournalHead).values(
                workspace_id=0, conversation_id=root, next_position=1
            )
        )
        conn.execute(
            insert(SqlSessionJournalEntry).values(
                workspace_id=0,
                conversation_id=root,
                position=0,
                created_at=_utc(2026, 9, 20),
                id="c3" * 16,
                kind=1,
                idempotency_key="k1",
                content=b"\x10\x20\x30",
            )
        )
        conn.execute(
            insert(SqlInboxItem).values(
                workspace_id=0,
                id="d4" * 16,
                user_id="alice@example.com",
                source_session_id=root,
                agent_id="e5" * 16,
                dedupe_key="dk-1",
                status=1,
                content={"title": "Inbox envelope", "nested": [1, 2, 3]},
                created_at=_utc(2026, 9, 20),
            )
        )
        conn.execute(
            insert(SqlUsageTurnAdmission).values(
                workspace_id=0,
                owner_digest=b"ownerdigest12345",
                admission_id="adm-1",
                session_id=root,
                admitted_at=float(_utc(2026, 9, 20)),
                source="web",
            )
        )
        # Reference row pointing at root: must NOT be deleted.
        conn.execute(
            insert(SqlWorkflow).values(
                workspace_id=0,
                id="f6" * 16,
                user_id="alice@example.com",
                name="wf-1",
                description=b"desc",
                plan=b"plan",
                created_at=_utc(2026, 9, 20),
                updated_at=_utc(2026, 9, 20),
                planning_session_id=root,
            )
        )

    for sid in (root, child):
        _age(env, sid, archived=True, archived_at=_utc(2026, 9, 21), updated_at=_utc(2026, 9, 20))

    sweep = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert sweep.trees_deleted == 1 and sweep.sessions_deleted == 2
    assert not env.artifacts.exists(present_key)
    assert env.store.get_conversation(root) is None
    # Reference workflow row survived.
    with env.engine.connect() as conn:
        assert conn.execute(select(SqlWorkflow)).all() != []
        assert conn.execute(select(SqlInboxItem)).all() == []
        assert conn.execute(select(SqlUsageTurnAdmission)).all() == []

    # Restore!
    result = env.archive.restore_tree(0, root)
    assert set(result.inserted) == {normalize_root_id(root), normalize_root_id(child)}
    assert result.skipped_live == []
    assert purged_key in result.missing_blobs
    assert env.artifacts.get(present_key) == b"\x00\x01\x02\x03\x04"

    restored_root = env.store.get_conversation(root)
    assert restored_root is not None
    assert restored_root.archived is False
    assert restored_root.archived_at is None
    assert restored_root.title == "Full roundtrip"
    # SQLite FTS search finds the restored message!
    hits = env.store.list_conversations(search_query="xylophone", search_scope="content")
    assert any(normalize_root_id(c.id) == normalize_root_id(root) for c in hits.data)

    # Verify binary/compressed/enveloped rows came back intact.
    with env.engine.connect() as conn:
        pol = conn.execute(select(SqlPolicy)).first()
        assert pol is not None and pol.name_cksum == b"\xde\xad\xbe\xef" * 8
        inbox = conn.execute(select(SqlInboxItem)).first()
        assert inbox is not None and inbox.content == {
            "title": "Inbox envelope",
            "nested": [1, 2, 3],
        }
        jentry = conn.execute(select(SqlSessionJournalEntry)).first()
        assert jentry is not None and jentry.content == b"\x10\x20\x30"

    # Scenario 15: Duplicate restore -> 409 Conflict
    with pytest.raises(OmnigentError) as dup_exc:
        env.archive.restore_tree(0, root)
    assert dup_exc.value.code == ErrorCode.CONFLICT


async def test_restore_older_revision_committed_fixture_and_refuse_newer(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    meta = json.loads((_FIXTURE_DIR / "a78c20261127_manifest.json").read_text(encoding="utf-8"))
    fixture_pack = _FIXTURE_DIR / "a78c20261127_tree.jsonl.zst"
    month_dir = env.archive_dir / "w0" / meta["month"]
    month_dir.mkdir(parents=True, exist_ok=True)
    gen_name = f"{meta['root_id']}-20250920T020000Z.jsonl.zst"
    shutil.copyfile(fixture_pack, month_dir / gen_name)

    manifest_entry = {
        "event": "packed",
        "ts": 1758333600,
        "workspace_id": 0,
        "root_id": meta["root_id"],
        "month": meta["month"],
        "generation": gen_name,
        "sha256": meta["sha256"],
        "size_bytes": meta["size_bytes"],
        "title": "Legacy cold fixture root",
        "member_ids": [meta["child_id"], meta["root_id"]],
        "member_fences": {},
        "last_activity": 1758326400,
        "archived_at": 1758330000,
        "packed_at": 1758333600,
        "alembic_revision": meta["alembic_revision"],
        "table_counts": meta["table_counts"],
        "blob_count": 1,
        "missing_blob_count": 0,
    }
    deleted_entry = {
        "event": "deleted",
        "ts": 1758333601,
        "workspace_id": 0,
        "root_id": meta["root_id"],
        "month": meta["month"],
        "generation": gen_name,
        "deleted_member_ids": [meta["child_id"], meta["root_id"]],
    }
    (month_dir / MANIFEST_FILENAME).write_text(
        json.dumps(manifest_entry) + "\n" + json.dumps(deleted_entry) + "\n",
        encoding="utf-8",
    )

    result = env.archive.restore_tree(0, meta["root_id"])
    assert result.upgraded_from_revision == "a78c20261127"
    assert set(result.inserted) == {meta["root_id"], meta["child_id"]}
    restored = env.store.get_conversation(meta["root_id"])
    assert restored is not None and restored.title == "Legacy cold fixture root"
    assert restored.archived is False
    assert restored.cancel_generation == 0  # Upgraded default from a79c20261130
    assert env.artifacts.get(meta["blob_key"]) == b"fixture attachment bytes from a78c20261127\n"
    # The fixture's session_startups row is dropped by the retirement upgrade.
    with env.engine.connect() as conn:
        assert "session_startups" not in inspect(conn).get_table_names()
    # FTS finds the upgraded item!
    hits = env.store.list_conversations(
        search_query="legacy searchable phrase", search_scope="content"
    )
    assert any(normalize_root_id(c.id) == meta["root_id"] for c in hits.data)

    # Refuse a pack from a future/unknown Alembic revision.
    future_root = "99999999999999999999999999999999"
    future_tree = env.archive.extract_tree_rows(0, meta["root_id"], [meta["root_id"]])
    future_tree.root_id = future_root
    future_tree.alembic_revision = "zzzz_future_rev_9999"
    future_tree.members = []
    future_tree.table_rows["conversations"][0]["id"] = future_root
    future_tree.table_rows["conversations"][0]["root_conversation_id"] = future_root
    from omnigent.server.session_archive import MemberFence

    future_tree.members = [MemberFence(id=future_root, next_position=1, archive_revision=1)]
    future_rec = env.archive.write_pack(0, future_tree, packed_at=_utc(2026, 12, 7))
    env.archive.append_event(future_rec, "deleted", {"deleted_member_ids": [future_root]})
    with pytest.raises(OmnigentError) as fut_exc:
        env.archive.restore_tree(0, future_root)
    assert fut_exc.value.code == ErrorCode.CONFLICT


async def test_partial_restore_skips_live_members(env: SimpleNamespace) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Partial tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    orig_delete = env.app.state.delete_session_authorized

    async def wake_root_after_child(session_id: str) -> object:
        res = await orig_delete(session_id)
        if session_id == child:
            _age(env, root, updated_at=_utc(2026, 12, 7))
        return res

    env.job._delete_session = wake_root_after_child
    await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert env.store.get_conversation(child) is None
    assert env.store.get_conversation(root) is not None

    restored = env.archive.restore_tree(0, root)
    assert restored.inserted == [normalize_root_id(child)]
    assert restored.skipped_live == [normalize_root_id(root)]
    assert env.store.get_conversation(child) is not None


async def test_shared_rows_copied_not_deleted_while_peer_live(env: SimpleNamespace) -> None:
    env.archive.initialize()
    old_root, _ = _make_tree(
        env,
        title="Old peer",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    live = env.store.create_conversation(title="Live peer")
    peer_id = "aa" * 16
    succ_id = "succ-shared-1"
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlSessionPeerMessage).values(
                workspace_id=0,
                id=peer_id,
                sender_session_id=old_root,
                receiver_session_id=live.id,
                ref="ref-1",
                text="hello live peer",
                state="delivered",
                created_at=_utc(2026, 9, 10),
                expires_at=_utc(2026, 12, 31),
                relay_depth=0,
            )
        )
        conn.execute(
            insert(SqlSessionSuccession).values(
                workspace_id=0,
                id=succ_id,
                old_id=old_root,
                new_id=live.id,
                phase="done",
                direct_ids="[]",
                moved_ids="[]",
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
            )
        )

    await env.job.sweep_once(now=_utc(2026, 12, 7))
    # Shared rows MUST survive while `live` is still live.
    with env.engine.connect() as conn:
        assert conn.execute(select(SqlSessionPeerMessage)).all() != []
        assert conn.execute(select(SqlSessionSuccession)).all() != []
    # And the pack copied them!
    gen = env.archive.generations(0, old_root)[0]
    assert gen.table_counts.get("session_peer_messages") == 1
    assert gen.table_counts.get("session_successions") == 1

    # Once `live` is also deleted, the shared rows are cleaned up!
    assert await env.store.delete_conversation(live.id)
    with env.engine.connect() as conn:
        assert conn.execute(select(SqlSessionPeerMessage)).all() == []
        assert conn.execute(select(SqlSessionSuccession)).all() == []


# ── Scenarios 16 & 19: Workspace isolation, dry-run drill, mounted routes ──


async def test_workspace_isolation_and_mounted_routes_drill(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    # /v1/info advertises session_archive_available independently of other features.
    info_resp = await client.get("/v1/info")
    assert info_resp.status_code == 200
    assert info_resp.json()["session_archive_available"] is True

    # Start in dry-run, uninitialized.
    env.config["session_retention_dry_run"] = True
    t1_root, _ = _make_tree(
        env,
        title="Drill tree 1",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    t2_root, _ = _make_tree(
        env,
        title="Drill tree 2",
        activity_ts=_utc(2026, 9, 12),
        archived_ts=_utc(2026, 9, 13),
    )

    state_before = (await client.get("/v1/session-archive")).json()
    assert state_before["state"] == "blocked"
    assert state_before["can_initialize"] is True

    # Initialize via API
    init_resp = await client.post("/v1/session-archive/init")
    assert init_resp.status_code == 200
    init_data = init_resp.json()
    assert init_data["initialized"] is True
    assert init_data["state"] == "dry-run"
    assert init_data["folder_ready"] is True

    # Preview via API (always dry)
    prev_resp = await client.post("/v1/session-archive/preview", json={})
    assert prev_resp.status_code == 200
    assert prev_resp.json()["tree_count"] == 2
    assert prev_resp.json()["session_count"] == 4

    # Scheduled sweep in dry-run deletes nothing
    sched = await env.app.state.session_retention.sweep_once(now=_utc(2026, 12, 7))
    assert sched.mode == "dry-run" and sched.sessions_deleted == 0

    # Manual run {max_trees: 1} executes the real path for ONE tree even in dry-run!
    run_resp = await client.post("/v1/session-archive/run", json={"max_trees": 1})
    assert run_resp.status_code == 200
    run_data = run_resp.json()
    assert run_data["trees_packed"] == 1
    assert run_data["trees_deleted"] == 1
    assert run_data["sessions_deleted"] == 2
    assert env.store.get_conversation(t1_root) is None
    assert env.store.get_conversation(t2_root) is not None

    # List month & trees via API
    month_resp = await client.get("/v1/session-archive/months/2026-09")
    assert month_resp.status_code == 200
    trees = month_resp.json()["trees"]
    assert len(trees) == 1 and trees[0]["root_id"] == normalize_root_id(t1_root)

    # Scenario 16: Workspace isolation — workspace 7 gets 404 restoring workspace 0's root
    with pytest.raises(OmnigentError) as ws_exc:
        env.archive.restore_tree(7, t1_root)
    assert ws_exc.value.code == ErrorCode.NOT_FOUND

    # Restore via API in workspace 0
    restore_resp = await client.post("/v1/session-archive/restore", json={"root_id": t1_root})
    assert restore_resp.status_code == 200
    assert normalize_root_id(t1_root) in restore_resp.json()["inserted"]
    assert env.store.get_conversation(t1_root) is not None

    # Update retention days via PUT /v1/session-archive (override 0 disables)
    put_resp = await client.put("/v1/session-archive", json={"retention_days": 0})
    assert put_resp.status_code == 200
    assert put_resp.json()["retention_days"] == 0
    assert put_resp.json()["state"] == "off"


# ── Review hardening: durability, atomic boundary, identity, partial restore, HTTP ──


async def test_directory_fsync_failure_blocks_deletion(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Dir fsync fail",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )

    def _fail_fsync_dir(_path: Path) -> None:
        raise OSError(errno.EIO, "Simulated directory fsync failure")

    monkeypatch.setattr("omnigent.server.session_archive._fsync_dir", _fail_fsync_dir)
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.errors >= 1
    assert summary.trees_deleted == 0
    assert env.store.get_conversation(root) is not None
    assert env.store.get_conversation(child) is not None


async def test_torn_manifest_tail_repaired_before_packed_append(env: SimpleNamespace) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Torn tail tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    month_dir = env.archive_dir / "w0" / "2026-09"
    month_dir.mkdir(parents=True, exist_ok=True)
    manifest = month_dir / MANIFEST_FILENAME
    # Write a torn unterminated fragment as if a prior worker crashed mid-write.
    manifest.write_bytes(b'{"event":"packed","root_id":"deadbeef","truncated":')

    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_packed == 1
    assert summary.trees_deleted == 1
    assert env.store.get_conversation(root) is None

    # Every line in the repaired manifest must now decode cleanly and allow restore.
    lines = manifest.read_text(encoding="utf-8").splitlines()
    assert len(lines) >= 2
    for line in lines:
        assert isinstance(json.loads(line), dict)
    restored = env.archive.restore_tree(0, root)
    assert set(restored.inserted) == {normalize_root_id(root), normalize_root_id(child)}


async def test_omitted_non_conversation_row_trips_verification(env: SimpleNamespace) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Dropped comment row",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=root,
                id="c1" * 16,
                path="/opt/work/omnigent/fork/wt/a.py",
                start_index=1,
                end_index=2,
                body="must not vanish silently",
                status=1,
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
            )
        )

    from omnigent.server.session_archive import _encode_row

    def _drop_comments(table: object, row: object) -> dict[str, object] | None:
        if getattr(table, "name", "") == "comments":
            return None
        return _encode_row(table, row)  # type: ignore[arg-type]

    faulty = ColdArchive(
        env.archive_dir,
        env.store,
        artifact_store=env.artifacts,
        min_free_bytes=0,
        row_serializer=_drop_comments,
    )
    extracted = faulty.extract_tree_rows(0, root, [child, root])
    assert extracted.expected_table_counts.get("comments") == 1
    with pytest.raises(ColdArchiveVerificationError):
        faulty.write_pack(0, extracted, packed_at=_utc(2026, 12, 7))
    assert env.store.get_conversation(root) is not None


async def test_comment_edit_and_post_check_writes_abort_deletion_at_boundary(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()

    # Case A: Owned comment edited AFTER packing without changing conversation fences.
    r1, c1 = _make_tree(
        env,
        title="Edited comment tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=c1,
                id="c2" * 16,
                path="/opt/work/omnigent/fork/wt/b.py",
                start_index=1,
                end_index=2,
                body="before pack",
                status=1,
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
            )
        )

    orig_delete = env.app.state.delete_session_authorized
    edited_once = False

    async def edit_comment_at_boundary(session_id: str, **kwargs: object) -> object:
        nonlocal edited_once
        if session_id == c1 and not edited_once:
            edited_once = True
            with env.engine.begin() as conn:
                conn.execute(
                    update(SqlComment)
                    .where(SqlComment.id == "c2" * 16)
                    .values(body="edited after pack!")
                )
        return await orig_delete(session_id, **kwargs)

    env.job._delete_session = edit_comment_at_boundary
    s1 = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert s1.trees_deleted == 0
    assert s1.sessions_deleted == 0
    assert env.store.get_conversation(c1) is not None
    assert env.store.get_conversation(r1) is not None
    with env.engine.connect() as conn:
        comment_row = conn.execute(select(SqlComment).where(SqlComment.id == "c2" * 16)).first()
        assert comment_row is not None and comment_row.body == "edited after pack!"
    assert env.archive.generations(0, r1)[0].status == "interrupted"

    # Case B: Append commits between retention pre-check and claim_conversation_deletion.
    r2, c2 = _make_tree(
        env,
        title="Post-check append tree",
        activity_ts=_utc(2026, 9, 8),
        archived_ts=_utc(2026, 9, 9),
    )
    appended_once = False

    async def append_before_claim(session_id: str, **kwargs: object) -> object:
        nonlocal appended_once
        if session_id == c2 and not appended_once:
            appended_once = True
            env.store.append(
                c2,
                [
                    NewConversationItem(
                        type="message",
                        status="completed",
                        response_id="resp_race",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "racing turn"}],
                        },
                    )
                ],
            )
            _age(env, c2, archived=True, archived_at=_utc(2026, 9, 9), updated_at=_utc(2026, 9, 8))
        return await orig_delete(session_id, **kwargs)

    env.job._delete_session = append_before_claim
    await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert env.store.get_conversation(c2) is not None
    assert env.store.get_conversation(r2) is not None
    assert env.archive.generations(0, r2)[0].status == "interrupted"


async def test_max_trees_one_failure_after_first_delete_does_not_touch_second_tree(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    env.config["session_retention_dry_run"] = True
    r1, c1 = _make_tree(
        env,
        title="Drill failing tree 1",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    r2, c2 = _make_tree(
        env,
        title="Drill untouched tree 2",
        activity_ts=_utc(2026, 9, 12),
        archived_ts=_utc(2026, 9, 13),
    )
    orig_delete = env.app.state.delete_session_authorized

    async def fail_on_root(session_id: str, **kwargs: object) -> object:
        if session_id == r1:
            raise RuntimeError("Simulated mid-tree failure after child deletion")
        return await orig_delete(session_id, **kwargs)

    env.job._delete_session = fail_on_root
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7), max_trees=1, ignore_dry_run=True)
    assert summary.errors == 1
    assert env.store.get_conversation(c1) is None
    assert env.store.get_conversation(r1) is not None
    # Tree 2 must NOT have been packed or deleted!
    assert env.store.get_conversation(r2) is not None
    assert env.store.get_conversation(c2) is not None
    assert env.archive.generations(0, r2) == []


async def test_partial_restore_preserves_live_member_and_does_not_resurrect_comment(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Partial no-resurrect",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=root,
                id="d1" * 16,
                path="/opt/work/omnigent/fork/wt/root.py",
                start_index=1,
                end_index=2,
                body="root comment later deleted by user",
                status=1,
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
            )
        )
        conn.execute(
            insert(SqlComment).values(
                workspace_id=0,
                conversation_id=child,
                id="d2" * 16,
                path="/opt/work/omnigent/fork/wt/child.py",
                start_index=1,
                end_index=2,
                body="child comment to restore",
                status=1,
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
            )
        )

    orig_delete = env.app.state.delete_session_authorized

    async def wake_root_after_child(session_id: str, **kwargs: object) -> object:
        res = await orig_delete(session_id, **kwargs)
        if session_id == child:
            _age(env, root, updated_at=_utc(2026, 12, 7))
        return res

    env.job._delete_session = wake_root_after_child
    await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert env.store.get_conversation(child) is None
    assert env.store.get_conversation(root) is not None

    # Live root deliberately deletes its own comment before partial restore runs.
    with env.engine.begin() as conn:
        conn.execute(sa_delete(SqlComment).where(SqlComment.id == "d1" * 16))

    restored = env.archive.restore_tree(0, root)
    assert restored.inserted == [normalize_root_id(child)]
    assert restored.skipped_live == [normalize_root_id(root)]
    with env.engine.connect() as conn:
        root_comment = conn.execute(select(SqlComment).where(SqlComment.id == "d1" * 16)).first()
        child_comment = conn.execute(select(SqlComment).where(SqlComment.id == "d2" * 16)).first()
        assert root_comment is None
        assert child_comment is not None and child_comment.body == "child comment to restore"


async def test_settled_cancel_target_survives_when_referenced_session_is_live(
    env: SimpleNamespace,
) -> None:
    root = env.store.create_conversation(title="Settled cancel root")
    live_parent = env.store.create_conversation(title="Surviving referenced parent")
    target = env.store.create_conversation(title="Target session")
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlSubtreeCancelOp).values(
                workspace_id=0,
                root_id=root.id,
                root_generation=1,
                state="completed",
                created_at=_utc(2026, 9, 10),
                settled_at=_utc(2026, 9, 10),
            )
        )
        conn.execute(
            insert(SqlSubtreeCancelTarget).values(
                workspace_id=0,
                root_id=root.id,
                root_generation=1,
                target_id=target.id,
                parent_id=live_parent.id,
                depth=1,
                target_generation=1,
                state="completed",
                attempts=1,
                next_attempt_at=0,
                updated_at=_utc(2026, 9, 10),
            )
        )

    assert await env.store.delete_conversation(root.id)
    assert await env.store.delete_conversation(target.id)
    # live_parent is still referenced via parent_id -> settled target must survive!
    with env.engine.connect() as conn:
        assert conn.execute(select(SqlSubtreeCancelTarget)).all() != []
        assert conn.execute(select(SqlSubtreeCancelOp)).all() != []

    # Deleting live_parent removes the last live reference -> target & op cleaned up!
    assert await env.store.delete_conversation(live_parent.id)
    with env.engine.connect() as conn:
        assert conn.execute(select(SqlSubtreeCancelTarget)).all() == []
        assert conn.execute(select(SqlSubtreeCancelOp)).all() == []


async def test_browse_and_restore_enforce_pinned_identity_and_symlink_containment(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Identity guarded tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert env.store.get_conversation(root) is None

    # Inject a foreign-workspace record into w0's manifest; reader must ignore it.
    manifest = env.archive_dir / "w0" / "2026-09" / MANIFEST_FILENAME
    foreign_ev = {
        "event": "packed",
        "ts": 1758333600,
        "workspace_id": 99,
        "root_id": "ee" * 16,
        "month": "2026-09",
        "generation": "ee" * 16 + "-20260910T000000Z.jsonl.zst",
        "sha256": "0" * 64,
        "size_bytes": 10,
        "title": "Foreign tenant",
        "member_ids": ["ee" * 16],
        "last_activity": _utc(2026, 9, 10),
        "archived_at": _utc(2026, 9, 11),
        "packed_at": _utc(2026, 12, 7),
        "alembic_revision": "",
        "table_counts": {},
        "blob_count": 0,
        "missing_blob_count": 0,
    }
    with manifest.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(foreign_ev) + "\n")
    listed = env.archive.month_trees(0, "2026-09")
    assert all(t.root_id != "ee" * 16 for t in listed)

    # Create a symlinked workspace w7 pointing at w0; w7 must see nothing.
    symlink_ws = env.archive_dir / "w7"
    symlink_ws.symlink_to(env.archive_dir / "w0")
    assert env.archive.months(7) == []
    with pytest.raises(OmnigentError) as sym_exc:
        env.archive.restore_tree(7, root)
    assert sym_exc.value.code == ErrorCode.NOT_FOUND

    # Swap the marker to simulate mounting another installation's archive disk.
    marker = env.archive_dir / MARKER_FILENAME
    saved_marker = marker.read_text(encoding="utf-8")
    marker.write_text(json.dumps({"archive_id": "foreign-archive-id"}), encoding="utf-8")

    state_resp = await client.get("/v1/session-archive")
    assert state_resp.status_code == 200
    assert state_resp.json()["blocked_reason"] == "archive_id_mismatch"
    assert state_resp.json()["months"] == []
    with pytest.raises(OmnigentError) as id_exc:
        env.archive.months(0)
    assert id_exc.value.code == ErrorCode.CONFLICT
    with pytest.raises(OmnigentError) as res_exc:
        env.archive.restore_tree(0, root)
    assert res_exc.value.code == ErrorCode.CONFLICT

    # Restore valid marker, then verify browse & restore succeed even if archive dir is full/ro!
    marker.write_text(saved_marker, encoding="utf-8")
    high_floor_archive = ColdArchive(
        env.archive_dir,
        env.store,
        artifact_store=env.artifacts,
        min_free_bytes=10**18,  # Simulates full disk
    )
    assert high_floor_archive.state().reason == "insufficient_free_space"
    assert len(high_floor_archive.months(0)) == 1
    restored = high_floor_archive.restore_tree(0, root)
    assert set(restored.inserted) == {normalize_root_id(root), normalize_root_id(child)}


async def test_mounted_http_auth_workspace_isolation_and_malformed_inputs(
    env: SimpleNamespace,
) -> None:
    from omnigent.server.routes.session_archive import create_session_archive_router

    env.archive.initialize()
    root, _child = _make_tree(
        env,
        title="Auth & workspace test",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    await env.job.sweep_once(now=_utc(2026, 12, 7))

    class _FakeAuth:
        def __init__(self, user_id: str | None) -> None:
            self.user_id = user_id

        def get_user_id(self, _request: object) -> str | None:
            return self.user_id

    class _FakePerms:
        def __init__(self, admins: set[str]) -> None:
            self.admins = admins

        def is_admin(self, user_id: str) -> bool:
            return user_id in self.admins

    def _build_app(auth_user: str | None, admins: set[str]) -> FastAPI:
        sub = FastAPI()

        @sub.exception_handler(OmnigentError)
        async def _handle(_req: object, exc: OmnigentError) -> object:
            from fastapi.responses import JSONResponse

            status_map = {
                ErrorCode.UNAUTHORIZED: 401,
                ErrorCode.FORBIDDEN: 403,
                ErrorCode.NOT_FOUND: 404,
                ErrorCode.INVALID_INPUT: 400,
                ErrorCode.CONFLICT: 409,
            }
            return JSONResponse(
                status_code=status_map.get(exc.code, 400),
                content={"error": {"message": exc.message, "code": str(exc.code)}},
            )

        sub.include_router(
            create_session_archive_router(
                env.job,
                auth_provider=_FakeAuth(auth_user),  # type: ignore[arg-type]
                permission_store=_FakePerms(admins),  # type: ignore[arg-type]
            ),
            prefix="/v1",
        )
        return sub

    # Unauthenticated -> 401
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_build_app(None, {"admin@example.com"})),
        base_url="http://test",
    ) as unauth:
        assert (await unauth.get("/v1/session-archive")).status_code == 401
        assert (
            await unauth.post("/v1/session-archive/restore", json={"root_id": root})
        ).status_code == 401

    # Authenticated non-admin -> 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_build_app("user@example.com", {"admin@example.com"})),
        base_url="http://test",
    ) as non_admin:
        assert (await non_admin.get("/v1/session-archive")).status_code == 403
        assert (await non_admin.get("/v1/session-archive/months/2026-09")).status_code == 403
        assert (
            await non_admin.post("/v1/session-archive/restore", json={"root_id": root})
        ).status_code == 403

    # Authenticated admin -> malformed inputs 400 + cross-workspace isolation 404
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_build_app("admin@example.com", {"admin@example.com"})),
        base_url="http://test",
    ) as admin:
        assert (await admin.get("/v1/session-archive/months/2026-13")).status_code == 400
        assert (
            await admin.post("/v1/session-archive/restore", json={"root_id": "../etc/passwd"})
        ).status_code == 400
        with workspace_scope(7):
            ws7_months = await admin.get("/v1/session-archive/months/2026-09")
            assert ws7_months.status_code == 200
            assert ws7_months.json()["trees"] == []
            ws7_restore = await admin.post("/v1/session-archive/restore", json={"root_id": root})
            assert ws7_restore.status_code == 404


# ── Post-Round-2 hardening proofs ─────────────────────────────────────────


async def test_new_sibling_on_root_aborts_leaf_deletion_inside_transaction(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Sibling guard tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    orig_delete = env.app.state.delete_session_authorized
    added_sibling = False

    async def attach_sibling_before_leaf_delete(session_id: str, **kwargs: object) -> object:
        nonlocal added_sibling
        if session_id == child and not added_sibling:
            added_sibling = True
            sib = env.store.create_conversation(
                parent_conversation_id=root, title="New live sibling"
            )
            _age(env, sib.id, archived=False, updated_at=_utc(2026, 12, 7))
        return await orig_delete(session_id, **kwargs)

    env.job._delete_session = attach_sibling_before_leaf_delete
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_deleted == 0
    assert summary.sessions_deleted == 0
    assert env.store.get_conversation(child) is not None
    assert env.store.get_conversation(root) is not None


async def test_phantom_comment_insert_after_verify_rolls_back_guarded_delete(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import session_archive_tables

    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Phantom comment rollback",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    orig_verify = session_archive_tables.verify_session_rows_against_guard
    injected = False

    def _verify_then_phantom_insert(
        session: object, workspace_id: int, session_id: str, guard: object, *, lock_rows: bool
    ) -> dict[str, int]:
        nonlocal injected
        counts = orig_verify(
            session,  # type: ignore[arg-type]
            workspace_id,
            session_id,
            guard,  # type: ignore[arg-type]
            lock_rows=lock_rows,
        )
        if not injected and normalize_root_id(session_id) == normalize_root_id(child):
            injected = True
            # Simulate a phantom row becoming visible between scan and DELETE.
            session.execute(  # type: ignore[attr-defined]
                insert(SqlComment).values(
                    workspace_id=workspace_id,
                    conversation_id=session_id,
                    id="f9" * 16,
                    path="/opt/work/omnigent/fork/wt/phantom.py",
                    start_index=1,
                    end_index=2,
                    body="phantom comment",
                    status=1,
                    created_at=_utc(2026, 9, 10),
                    updated_at=_utc(2026, 9, 10),
                )
            )
        return counts

    monkeypatch.setattr(
        session_archive_tables, "verify_session_rows_against_guard", _verify_then_phantom_insert
    )
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_deleted == 0
    assert summary.sessions_deleted == 0
    # Transaction rolled back: both child and root survive!
    assert env.store.get_conversation(child) is not None
    assert env.store.get_conversation(root) is not None


async def test_restore_racing_blob_cleanup_preserves_restored_attachment(
    env: SimpleNamespace,
) -> None:
    from omnigent.server.session_archive_tables import RetentionDeleteGuard

    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Blob race safety",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    f_row = env.files.create(
        session_id=child,
        filename="keep.bin",
        bytes=4,
        content_type="application/octet-stream",
    )
    blob_key = f_row.blob_key or f_row.id
    env.artifacts.put(blob_key, b"KEEP")

    rows = env.archive.extract_tree_rows(0, root, [child, root])
    record = env.archive.write_pack(0, rows, packed_at=_utc(2026, 12, 7))
    norm_child = normalize_root_id(child)
    _, _, snapshots = env.archive.load_pack_digests_and_snapshots(record)
    guard = RetentionDeleteGuard(
        root_id=root,
        expected_subtree_ids=frozenset({norm_child}),
        remaining_member_ids=(child, root),
        expected_fences=dict(record.member_fences),
        expected_archived_at=_utc(2026, 9, 11),
        cutoff=day_cutoff_epoch(60, now=_utc(2026, 12, 7)),
        expected_owned_digest=record.member_owned_digests[norm_child],
        packed_row_hashes=record.packed_row_hashes,
        io_lock_factory=env.archive.io_lock,
        member_index_snapshot=snapshots[norm_child],
    )
    # Guarded delete removes child AND its SqlFile row atomically inside one DB transaction.
    assert await env.store.delete_conversation(child, retention_guard=guard)
    assert blob_key in guard.deleted_blob_keys
    assert env.files.is_blob_key_orphaned(blob_key)

    # Restore slips in before post-delete blob cleanup runs.
    restored = env.archive.restore_tree(0, root)
    assert restored.inserted == [norm_child]
    # Because restore recreated the SqlFile row, orphan check now protects the blob!
    assert not env.files.is_blob_key_orphaned(blob_key)
    assert env.artifacts.get(blob_key) == b"KEEP"


async def test_resume_requires_durable_fsync_before_deleting(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Resume durability gate",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    rows = env.archive.extract_tree_rows(0, root, [child, root])
    env.archive.write_pack(0, rows, packed_at=_utc(2026, 12, 7))

    def _fail_fsync(_path: Path) -> None:
        raise OSError(errno.EIO, "Simulated resume fsync failure")

    monkeypatch.setattr("omnigent.server.session_archive._fsync_file", _fail_fsync)
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.errors == 1
    assert summary.trees_deleted == 0
    assert env.store.get_conversation(child) is not None
    assert env.store.get_conversation(root) is not None


async def test_manifest_handles_unicode_line_separator_and_torn_multibyte_tail(
    env: SimpleNamespace,
) -> None:
    env.archive.initialize()
    tricky_title = "Line\u2028Separator\u2029Title"
    root, child = _make_tree(
        env,
        title=tricky_title,
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_deleted == 1

    # Append a torn multibyte UTF-8 sequence (incomplete 3-byte char) at EOF.
    manifest = env.archive_dir / "w0" / "2026-09" / MANIFEST_FILENAME
    with manifest.open("ab") as handle:
        handle.write(b'{"event":"packed","title":"\xe4\xb8')

    months = env.archive.months(0)
    assert len(months) == 1 and months[0].month == "2026-09"
    trees = env.archive.month_trees(0, "2026-09")
    assert len(trees) == 1 and trees[0].title == tricky_title
    restored = env.archive.restore_tree(0, root)
    assert set(restored.inserted) == {normalize_root_id(root), normalize_root_id(child)}


async def test_dangling_manifest_symlink_is_refused(env: SimpleNamespace) -> None:
    from omnigent.server.session_archive import ColdArchiveError

    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Dangling symlink test",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    month_dir = env.archive_dir / "w0" / "2026-09"
    month_dir.mkdir(parents=True, exist_ok=True)
    outside_target = env.tmp_path / "outside-manifest.jsonl"
    assert not outside_target.exists()
    (month_dir / MANIFEST_FILENAME).symlink_to(outside_target)

    rows = env.archive.extract_tree_rows(0, root, [child, root])
    with pytest.raises((ColdArchiveError, OSError)):
        env.archive.write_pack(0, rows, packed_at=_utc(2026, 12, 7))
    assert not outside_target.exists()


async def test_sqlite_extract_holds_consistent_read_snapshot(env: SimpleNamespace) -> None:
    if env.engine.dialect.name != "sqlite":
        pytest.skip("SQLite explicit BEGIN DEFERRED snapshot check")
    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="SQLite snapshot tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )

    from omnigent.server.session_archive import _encode_row

    committed_after_conv = False

    def _serialize_and_concurrently_insert(table: object, row: object) -> dict[str, object]:
        nonlocal committed_after_conv
        if not committed_after_conv and getattr(table, "name", "") == "conversations":
            committed_after_conv = True
            # Commit a new comment on a separate connection mid-extraction.
            with env.engine.begin() as other_conn:
                other_conn.execute(
                    insert(SqlComment).values(
                        workspace_id=0,
                        conversation_id=root,
                        id="a8" * 16,
                        path="/opt/work/omnigent/fork/wt/mid.py",
                        start_index=1,
                        end_index=2,
                        body="committed after snapshot began",
                        status=1,
                        created_at=_utc(2026, 9, 10),
                        updated_at=_utc(2026, 9, 10),
                    )
                )
        return _encode_row(table, row)  # type: ignore[arg-type]

    snap_archive = ColdArchive(
        env.archive_dir,
        env.store,
        artifact_store=env.artifacts,
        min_free_bytes=0,
        row_serializer=_serialize_and_concurrently_insert,
    )
    extracted = snap_archive.extract_tree_rows(0, root, [child, root])
    assert committed_after_conv
    # Snapshot isolation: comments table read in same tx must NOT see post-BEGIN commit!
    assert extracted.table_rows.get("comments", []) == []


async def test_guarded_retention_preserves_scheduled_task_retained_sandbox_marker(
    env: SimpleNamespace,
) -> None:
    from omnigent.db.db_models import (
        SqlConversationLabel,
        SqlConversationMetadata,
        SqlHost,
        SqlPreference,
        SqlScheduledTask,
    )
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    env.archive.initialize()
    root, _child = _make_tree(
        env,
        title="Scheduled sandbox tree",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    task_id = "ab" * 16
    host_id = continued_sandbox_host_id(task_id, 0)
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlScheduledTask).values(
                workspace_id=0,
                id=task_id,
                name="nightly",
                prompt="check status",
                rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                agent_id="cd" * 16,
                execution_target=2,
                timezone="UTC",
                state=1,
                session_mode=2,
                kind=1,
                created_at=_utc(2026, 9, 10),
            )
        )
        conn.execute(
            insert(SqlHost).values(
                workspace_id=0,
                host_id=host_id,
                user_id="owner@example.com",
                name="sandbox-retained",
                status=2,
                token_hash="0" * 64,
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 10),
                sandbox_provider="modal",
                sandbox_id="sb-retained-1",
            )
        )
        conn.execute(
            update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == 0,
                SqlConversationMetadata.id == root,
            )
            .values(host_id=host_id, workspace="/opt/work/omnigent/fork/wt")
        )
        conn.execute(
            insert(SqlConversationLabel).values(
                workspace_id=0,
                conversation_id=root,
                key=SCHEDULED_TASK_ORIGIN_LABEL_KEY,
                value=task_id,
                updated_at=_utc(2026, 9, 10),
            )
        )

    summary = await env.job.sweep_once(now=_utc(2026, 12, 7))
    assert summary.trees_deleted == 1
    assert env.store.get_conversation(root) is None
    with env.engine.connect() as conn:
        pref = conn.execute(
            select(SqlPreference).where(
                SqlPreference.workspace_id == 0,
                SqlPreference.user_id == "__host_lifecycle__",
                SqlPreference.key == "retained_sandbox:" + host_id,
            )
        ).first()
        assert pref is not None and pref.value == task_id
        host_row = conn.execute(select(SqlHost).where(SqlHost.host_id == host_id)).first()
        assert host_row is not None


async def test_cold_transition_and_restore_sync_search_index_atomically(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.db_models import SqlSessionSearchIndex

    env.archive.initialize()
    root, child = _make_tree(
        env,
        title="Quarterly budget audit",
        activity_ts=_utc(2026, 9, 10, 12, 0),
        archived_ts=_utc(2026, 9, 11, 12, 0),
    )

    # Simulate partial tree deletion stopped mid-tree after child succeeded.
    orig_delete = env.app.state.delete_session_authorized
    call_count = 0

    async def fail_on_root(session_id: str, **kwargs: object) -> object:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("mid-tree interruption")
        return await orig_delete(session_id, **kwargs)

    env.job._delete_session = fail_on_root
    first = await env.job.sweep_once(now=_utc(2026, 12, 7, 12, 0))
    assert first.errors == 1
    assert env.store.get_conversation(child) is None
    assert env.store.get_conversation(root) is not None

    norm_root = normalize_root_id(root)
    norm_child = normalize_root_id(child)
    with env.engine.connect() as conn:
        child_idx = conn.execute(
            select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == child,
            )
        ).first()
        root_idx = conn.execute(
            select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == root,
            )
        ).first()
        assert child_idx is not None
        assert child_idx.storage_tier == 2
        assert child_idx.archive_month == "2026-09"
        assert normalize_root_id(child_idx.root_id) == norm_root
        assert normalize_root_id(child_idx.session_id) == norm_child
        assert root_idx is not None and root_idx.storage_tier == 1

    # Resume deletes the remaining root and flips its search index row to cold too.
    env.job._delete_session = orig_delete
    resumed = await env.job.sweep_once(now=_utc(2026, 12, 7, 12, 5))
    assert resumed.errors == 0 and resumed.trees_deleted == 1
    assert env.store.get_conversation(root) is None
    with env.engine.connect() as conn:
        root_idx = conn.execute(
            select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == root,
            )
        ).first()
        assert root_idx is not None and root_idx.storage_tier == 2
        assert normalize_root_id(root_idx.root_id) == norm_root

    # Force partial restore (only child inserted), verifying archived_at restores.
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlConversation).values(
                workspace_id=0,
                id=root,
                root_conversation_id=root,
                title="Live root collision",
                archived_at=None,
                created_at=_utc(2026, 12, 7),
                updated_at=_utc(2026, 12, 7),
            )
        )
    restored = env.archive.restore_tree(0, root)
    assert restored.inserted == [norm_child]
    assert restored.skipped_live == [norm_root]
    child_live = env.store.get_conversation(child)
    assert child_live is not None
    assert child_live.archived_at == _utc(2026, 9, 11, 12, 0)
    with env.engine.connect() as conn:
        child_idx = conn.execute(
            select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == child,
            )
        ).first()
        root_idx = conn.execute(
            select(SqlSessionSearchIndex).where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == root,
            )
        ).first()
        assert child_idx is not None and child_idx.storage_tier == 1
        assert child_idx.archive_month is None and child_idx.packed_at is None
        assert child_idx.archived_at == _utc(2026, 9, 11, 12, 0)
        # Pre-existing root was skipped on restore, so its cold index row remains.
        assert root_idx is not None and root_idx.storage_tier == 2

    # Manual delete without retention_guard removes live session's search index row.
    assert await env.store.delete_conversation(child) is True
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.workspace_id == 0,
                    SqlSessionSearchIndex.session_id == child,
                )
            ).first()
            is None
        )


async def test_reconcile_index_endpoint_ready_vs_blocked(
    env: SimpleNamespace, client: httpx.AsyncClient
) -> None:
    from omnigent.db.db_models import SqlSessionSearchIndex

    # Blocked when folder marker is missing -> refuse 409 and remove zero cold rows.
    with env.engine.begin() as conn:
        conn.execute(
            insert(SqlSessionSearchIndex).values(
                workspace_id=0,
                session_id="a" * 32,
                root_id="a" * 32,
                title="Orphan cold session",
                created_at=_utc(2026, 8, 1),
                updated_at=_utc(2026, 8, 2),
                archived_at=_utc(2026, 8, 3),
                storage_tier=2,
                archive_month="2026-08",
                packed_at=_utc(2026, 11, 1),
                digest_text="orphan digest",
                title_tokens="orphan cold session",
                meta_tokens="",
                body_tokens="orphan digest",
                digest_version=1,
            )
        )
    blocked_resp = await client.post("/v1/session-archive/reconcile-index")
    assert blocked_resp.status_code == 409
    assert blocked_resp.json()["status"] == "blocked"
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == "a" * 32)
            ).first()
            is not None
        )

    # When initialized (folder_ready=True), reconcile removes orphan cold rows.
    env.archive.initialize()
    ok_resp = await client.post("/v1/session-archive/reconcile-index")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "ok"
    assert ok_resp.json()["retired_count"] == 1
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == "a" * 32)
            ).first()
            is None
        )


async def test_manual_delete_atomic_single_snapshot_and_reconcile_generation(
    env: SimpleNamespace, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RED regressions for Findings 3, 6, 7."""
    from omnigent.db.db_models import SqlSessionSearchIndex
    from omnigent.server.session_archive_tables import RetentionDeleteGuard, RetentionGuardError

    env.archive.initialize()

    # Finding 6: Manual delete removes colocated search index row atomically inside delete_ap.
    c_manual = env.store.create_conversation(title="Atomic manual delete")
    env.store.search_index.upsert_metadata(0, c_manual.id)
    from contextlib import suppress

    with (
        suppress(RuntimeError),
        patch(
            "omnigent.stores.conversation_store.sqlalchemy_store.SqlAlchemyConversationStore._delete_session_journals",
            side_effect=RuntimeError("simulated post-ap step"),
        ),
    ):
        await env.store.delete_conversation(c_manual.id)
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(
                    SqlSessionSearchIndex.session_id == c_manual.id
                )
            ).first()
            is None
        )

    # Finding 3: Guarded deletion requiring snapshot fails closed when snapshot is omitted.
    root, child = _make_tree(
        env,
        title="Guard snapshot req",
        activity_ts=_utc(2026, 9, 10),
        archived_ts=_utc(2026, 9, 11),
    )
    rows = env.archive.extract_tree_rows(0, root, [child, root])
    record = env.archive.write_pack(0, rows, packed_at=_utc(2026, 12, 7))
    norm_child = normalize_root_id(child)
    bad_guard = RetentionDeleteGuard(
        root_id=root,
        expected_subtree_ids=frozenset({norm_child}),
        remaining_member_ids=(child, root),
        expected_fences=dict(record.member_fences),
        expected_archived_at=_utc(2026, 9, 11),
        cutoff=day_cutoff_epoch(60, now=_utc(2026, 12, 7)),
        expected_owned_digest=record.member_owned_digests[norm_child],
        packed_row_hashes=record.packed_row_hashes,
        io_lock_factory=env.archive.io_lock,
        member_index_snapshot=None,
    )
    with pytest.raises(RetentionGuardError):
        await env.store.delete_conversation(child, retention_guard=bad_guard)

    # Finding 7a: Per-member reconcile retires member missing its pack even if root stays.
    norm_root = normalize_root_id(root)
    with env.engine.begin() as conn:
        conn.execute(
            update(SqlSessionSearchIndex)
            .where(
                SqlSessionSearchIndex.workspace_id == 0,
                SqlSessionSearchIndex.session_id == norm_root,
            )
            .values(
                storage_tier=2,
                archive_month="2026-09",
                packed_at=_utc(2026, 12, 7),
                digest_version=1,
            )
        )
        conn.execute(
            insert(SqlSessionSearchIndex).values(
                workspace_id=0,
                session_id="b" * 32,
                root_id=norm_root,
                title="Orphan member sharing root_id",
                created_at=_utc(2026, 9, 10),
                updated_at=_utc(2026, 9, 11),
                archived_at=_utc(2026, 9, 11),
                storage_tier=2,
                archive_month="2026-09",
                packed_at=_utc(2026, 12, 7),
                digest_text="orphan member",
                title_tokens="orphan member",
                meta_tokens="",
                body_tokens="orphan member",
                digest_version=1,
            )
        )
    ok_resp = await client.post("/v1/session-archive/reconcile-index")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["retired_count"] == 1
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == norm_root)
            ).first()
            is not None
        )
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == "b" * 32)
            ).first()
            is None
        )

    # Finding 7b: Corrupt manifest line AND unreadable manifest fail closed & keep cold rows.
    manifest_path = env.archive_dir / "w0" / "2026-09" / "manifest.jsonl"
    assert manifest_path.exists()
    orig_manifest = manifest_path.read_bytes()
    manifest_path.write_bytes(b"{corrupt-manifest-line\n")
    corrupt_resp = await client.post("/v1/session-archive/reconcile-index")
    assert corrupt_resp.status_code == 409
    assert corrupt_resp.json()["reason"] == "manifest_read_error"
    manifest_path.write_bytes(orig_manifest)

    monkeypatch.setattr(
        "omnigent.server.session_archive._open_nofollow",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.EACCES, "unreadable manifest")),
    )
    fail_resp = await client.post("/v1/session-archive/reconcile-index")
    assert fail_resp.status_code == 409
    assert fail_resp.json()["status"] == "blocked"
    with env.engine.connect() as conn:
        assert (
            conn.execute(
                select(SqlSessionSearchIndex).where(SqlSessionSearchIndex.session_id == norm_root)
            ).first()
            is not None
        )
