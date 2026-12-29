"""Store tests for durable ``PendingOpenStore`` across SQLite and server DB backends."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock

import pytest
from sqlalchemy import LargeBinary, select, type_coerce, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.pending_open_store import (
    PendingOpenRecord,
    PendingOpenStore,
    pending_open_key,
)
from tests._helpers.statements import recorded_statements


def _make_record(
    sid: str,
    *,
    workspace_id: int = 0,
    owner: str = "owner-a",
    sender_id: str = "11111111111111111111111111111111",
    host_id: str = "host-1",
    state: str = "waiting",
    created_at: float | None = None,
    expires_at: float | None = None,
    updated_at: float | None = None,
) -> PendingOpenRecord:
    now = time.time() if created_at is None else created_at
    return PendingOpenRecord(
        sid=sid,
        workspace_id=workspace_id,
        owner=owner,
        create_user_id=owner,
        sender_id=sender_id,
        host_id=host_id,
        host_name="sample-host",
        project_id="proj-1",
        root_workspace="/opt/work/project",
        agent_id=None,
        body_json='{"project":"p","host":"sample-host"}',
        choice_protocol=False,
        state=state,  # type: ignore[arg-type]
        created_at=now,
        expires_at=(now + 3600.0) if expires_at is None else expires_at,
        updated_at=now if updated_at is None else updated_at,
    )


@pytest.mark.asyncio
async def test_pending_open_restores_valid_rows_and_leaves_invalid_body_alone(db_uri: str) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from omnigent.server.routes.sessions.routes_open import PendingOpens

    store = PendingOpenStore(db_uri)
    corrupt = replace(_make_record("a" * 32), body_json="{")
    valid = _make_record("b" * 32)
    for row in (corrupt, valid):
        assert store.insert(row) == "inserted"
    open_entry = AsyncMock(return_value={"state": "opened"})
    pending = PendingOpens(SimpleNamespace(), open_entry=open_entry, store=store)
    try:
        await pending.start(None)
        assert corrupt.sid not in pending._entries
        assert valid.sid in pending._entries
        await pending._claim_and_open(corrupt.sid, record=corrupt)
        assert store.get(0, corrupt.owner, corrupt.sid) == corrupt
        assert corrupt.sid in pending._retry_tasks
        for state in ("waiting", "opening"):
            row = replace(
                corrupt,
                sid=("c" if state == "waiting" else "d") * 32,
                state=state,
                expires_at=time.time() - 1,
                cancel_requested=state == "opening",
            )
            assert store.insert(row, owner_cap=3) == "inserted"
            await pending._claim_and_open(row.sid, record=row)
            terminal = store.get(0, row.owner, row.sid)
            assert terminal and terminal.state == (
                "expired" if state == "waiting" else "cancelled"
            )
        open_entry.assert_not_awaited()
    finally:
        await pending.shutdown()


@pytest.mark.parametrize("observed,locked", [("opening", "waiting"), ("waiting", "opening")])
@pytest.mark.asyncio
async def test_cancel_uses_locked_state_after_concurrent_retry(
    db_uri, monkeypatch, observed, locked
):
    from omnigent.server.routes.sessions.routes_open import PendingOpens

    store = PendingOpenStore(db_uri)
    row = _make_record("b" * 32, state=observed)
    assert store.insert(row) == "inserted"
    pending = PendingOpens(None, open_entry=None, store=store)

    def read_before_retry(workspace_id, sender_id, sid):
        assert store.transition(
            workspace_id, row.owner, sid, expected=observed, updates={"state": locked}
        )
        return row

    monkeypatch.setattr(store, "get_by_sender", read_before_retry)
    result = await pending.cancel_for_sender_sid(0, row.sender_id, row.sid)
    current = store.get(0, row.owner, row.sid)
    assert current and current.cancel_requested
    assert current.state == ("cancelled" if locked == "waiting" else "opening")
    assert result == {"cancelled": locked == "waiting", "state": current.state}


def test_insert_tri_state_duplicate_and_owner_cap(db_uri: str) -> None:
    store = PendingOpenStore(db_uri)
    first = _make_record("a" * 32)
    second = _make_record("b" * 32)
    third = _make_record("c" * 32)
    other_owner = _make_record("d" * 32, owner="owner-b")

    assert store.insert(first, owner_cap=2) == "inserted"
    assert store.insert(first, owner_cap=2) == "duplicate"
    assert store.insert(second, owner_cap=2) == "inserted"
    assert store.insert(third, owner_cap=2) == "owner_cap_exceeded"
    # Cap is per-owner so owner-b stays unaffected.
    assert store.insert(other_owner, owner_cap=2) == "inserted"


@pytest.mark.parametrize("server_inserted", [True, False], ids=["inserted", "conflict"])
def test_postgresql_insert_checks_returned_row_when_rowcount_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, server_inserted: bool
) -> None:
    dialect = postgresql.dialect()
    session = Mock(spec=Session)
    session.get_bind.return_value = Mock(dialect=dialect)
    session.scalar.return_value = None
    active_rows = Mock()
    active_rows.all.return_value = []
    record = _make_record("a" * 32)

    def execute(statement):
        sql = str(statement.compile(dialect=dialect))
        if "ON CONFLICT" not in sql:
            return active_rows
        if "DO NOTHING" not in sql:
            return None  # Owner lock upsert.
        returned_key = (
            f"pending_open.{record.sid}" if server_inserted and "RETURNING" in sql else None
        )
        return Mock(rowcount=-1, scalar_one_or_none=Mock(return_value=returned_key))

    session.execute.side_effect = execute
    store = PendingOpenStore("postgresql://example.test/example")
    session_maker = Mock(engine=session.get_bind.return_value, return_value=nullcontext(session))
    monkeypatch.setattr(store, "_write_session", lambda: session_maker)

    assert store.insert(record) == ("inserted" if server_inserted else "duplicate")


def test_concurrent_cas_claim_has_single_winner(db_uri: str) -> None:
    store = PendingOpenStore(db_uri)
    sid = "e" * 32
    assert store.insert(_make_record(sid), owner_cap=8) == "inserted"

    barrier = threading.Barrier(2)
    winners: list[PendingOpenRecord | None] = []
    lock = threading.Lock()

    def claim() -> None:
        barrier.wait()
        result = store.transition(
            0, "owner-a", sid, expected="waiting", updates={"state": "opening"}
        )
        with lock:
            winners.append(result)

    threads = [threading.Thread(target=claim), threading.Thread(target=claim)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    non_null = [w for w in winners if w is not None]
    assert len(non_null) == 1
    assert non_null[0].state == "opening"


def test_concurrent_owner_cap_with_no_existing_rows(db_uri: str) -> None:
    store = PendingOpenStore(db_uri)
    barrier = threading.Barrier(2)

    def insert(sid: str) -> str:
        barrier.wait(timeout=10)
        return store.insert(_make_record(sid), owner_cap=1)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(insert, ("a" * 32, "b" * 32)))

    assert sorted(outcomes) == ["inserted", "owner_cap_exceeded"]


def test_open_claim_honors_backoff_and_fences_stale_completion(db_uri: str) -> None:
    store = PendingOpenStore(db_uri)
    now = time.time()
    record = _make_record("e" * 32, created_at=now)
    key = (record.workspace_id, record.owner, record.sid)
    assert store.insert(record) == "inserted"
    assert (
        store.transition(*key, expected="waiting", updates={"next_retry_at": now + 10}) is not None
    )
    first_claim = {"state": "opening", "claim_id": "first", "claim_until": now + 30}
    assert (
        store.transition(*key, expected="waiting", claim_at=now + 9, updates=first_claim) is None
    )
    assert (
        store.transition(*key, expected="waiting", claim_at=now + 10, updates=first_claim)
        is not None
    )
    next_claim = {"state": "opening", "claim_id": "next", "claim_until": now + 60}
    for claim_at in (now + 29, now + 30):
        reclaimed = store.transition(
            *key,
            expected="opening",
            expected_claim_id="first",
            claim_at=claim_at,
            updates=next_claim,
        )
        assert (reclaimed is not None) == (claim_at == now + 30)
    assert (
        store.transition(
            *key, expected="opening", expected_claim_id="first", updates={"state": "opened"}
        )
        is None
    )
    finished = store.transition(
        *key, expected="opening", expected_claim_id="next", updates={"state": "opened"}
    )
    assert finished is not None and finished.state == "opened"
    assert finished.body_json == ""


def test_workspace_filter_all_active_cancel_and_prune(db_uri: str) -> None:
    store = PendingOpenStore(db_uri)
    now = time.time()
    sender_a = "11111111111111111111111111111111"
    sender_b = "22222222222222222222222222222222"

    r1 = _make_record("1" * 32, workspace_id=0, sender_id=sender_a, host_id="h1", created_at=now)
    r2 = _make_record("2" * 32, workspace_id=1, sender_id=sender_b, host_id="h1", created_at=now)
    r3 = _make_record(
        "3" * 32,
        workspace_id=0,
        sender_id=sender_a,
        host_id="h1",
        state="opening",
        created_at=now,
    )
    old_done = _make_record(
        "4" * 32,
        workspace_id=0,
        sender_id=sender_a,
        host_id="h1",
        state="failed",
        created_at=now - 100000.0,
        updated_at=now - 100000.0,
    )

    for rec in (r1, r2, r3, old_done):
        assert store.insert(rec, owner_cap=16) == "inserted"

    assert [r.sid for r in store.list_active_for_host(0, "h1")] == [r1.sid, r3.sid]
    assert [r.sid for r in store.list_active_for_host(1, "h1")] == [r2.sid]
    assert {r.sid for r in store.list_all_active()} == {r1.sid, r2.sid, r3.sid}

    found = store.get_by_sender(0, sender_a, r1.sid)
    assert found is not None and found.sid == r1.sid
    assert store.get_by_sender(1, sender_a, r1.sid) is None

    with recorded_statements(db_uri) as statements:
        changed = store.cancel_for_sender(0, sender_a, archive_revision=1)
    assert changed == 2
    reads = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    discovery, locked_read = reads
    assert "FOR UPDATE" not in discovery
    assert " LIKE " in discovery
    assert "(preferences.user_id, preferences.key) IN" in locked_read.replace('"', "").replace(
        "`", ""
    )
    assert store.get(0, "owner-a", r1.sid).state == "cancelled"  # type: ignore[union-attr]
    r3_after = store.get(0, "owner-a", r3.sid)
    assert r3_after is not None and r3_after.state == "opening" and r3_after.cancel_requested

    with recorded_statements(db_uri) as statements:
        pruned = store.prune_terminal(now - 86400.0)
    discovery, recheck = [s for s in statements if s.lstrip().startswith("SELECT")]
    assert " LIKE " in discovery and "FOR UPDATE" not in discovery
    assert " LIKE " not in recheck
    normalized = " ".join(recheck.replace('"', "").replace("`", "").split())
    assert (
        "WHERE (preferences.workspace_id, preferences.user_id, preferences.key) IN" in normalized
    )
    if get_or_create_engine(db_uri).dialect.name != "sqlite":
        assert "FOR UPDATE" in recheck
    assert pruned == 1
    assert store.get(0, "owner-a", old_done.sid) is None
    assert store.get(0, "owner-a", r1.sid) is not None


def test_prune_preserves_corrupt_and_concurrently_refreshed_rows(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PendingOpenStore(db_uri)
    old = _make_record("a" * 32, state="failed", updated_at=1)
    refreshed = replace(old, sid="b" * 32)
    broken = replace(old, sid="c" * 32)
    active = _make_record("d" * 32)
    for record in (old, refreshed, broken, active):
        assert store.insert(record) == "inserted"
    where = (
        SqlPreference.workspace_id == broken.workspace_id,
        SqlPreference.user_id == broken.owner,
        SqlPreference.key == pending_open_key(broken.sid),
    )
    engine = get_or_create_engine(db_uri)
    invalid = b"\x00\x01broken"
    with engine.begin() as db:
        db.execute(
            update(SqlPreference).where(*where).values(value=type_coerce(invalid, LargeBinary))
        )

    original_write = store._write_session

    def write_session():
        assert PendingOpenStore(db_uri).transition(
            0, refreshed.owner, refreshed.sid, expected="failed", updates={"updated_at": 3}
        )
        return original_write()

    monkeypatch.setattr(store, "_write_session", write_session)
    assert store.prune_terminal(2) == 1
    assert store.get(0, old.owner, old.sid) is None
    assert store.get(0, refreshed.owner, refreshed.sid) is not None
    assert store.list_all_active() == [active]
    with engine.connect() as db:
        assert (
            db.scalar(select(type_coerce(SqlPreference.value, LargeBinary)).where(*where))
            == invalid
        )
    monkeypatch.setattr(store, "_write_session", Mock(side_effect=AssertionError))
    assert store.prune_terminal(2) == 0


def test_archiving_unrelated_sender_does_not_open_write_transaction(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PendingOpenStore(db_uri)
    other_sender = _make_record("a" * 32, sender_id="2" * 32)
    assert store.insert(other_sender) == "inserted"
    write_session = Mock(wraps=store._write_session)
    monkeypatch.setattr(store, "_write_session", write_session)

    with recorded_statements(db_uri) as statements:
        assert store.cancel_for_sender(0, "1" * 32, archive_revision=1) == 0

    reads = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    assert len(reads) == 1
    assert "FOR UPDATE" not in reads[0]
    write_session.assert_not_called()
    assert store.get(0, other_sender.owner, other_sender.sid) == other_sender


def test_archive_rechecks_matched_records_after_unlocked_discovery(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PendingOpenStore(db_uri)
    record = _make_record("a" * 32, state="opening", owner="previous-owner")
    waiting = _make_record("b" * 32)
    restored_wait = replace(_make_record("c" * 32), sender_archive_revision=2)
    assert store.insert(record) == "inserted"
    assert store.insert(waiting) == "inserted"
    assert store.insert(restored_wait) == "inserted"
    concurrent_store = PendingOpenStore(db_uri)
    original_write_session = store._write_session

    def write_session():
        # The opener can settle after discovery and before the canceller locks the row.
        assert (
            concurrent_store.transition(
                record.workspace_id,
                record.owner,
                record.sid,
                expected="opening",
                updates={"state": "opened"},
            )
            is not None
        )
        return original_write_session()

    monkeypatch.setattr(store, "_write_session", write_session)
    assert store.cancel_for_sender(record.workspace_id, record.sender_id, archive_revision=1) == 1
    settled = store.get(record.workspace_id, record.owner, record.sid)
    cancelled = store.get(waiting.workspace_id, waiting.owner, waiting.sid)
    assert settled is not None and settled.state == "opened" and not settled.cancel_requested
    assert cancelled is not None and cancelled.state == "cancelled" and cancelled.body_json == ""
    assert (
        store.get(restored_wait.workspace_id, restored_wait.owner, restored_wait.sid)
        == restored_wait
    )
