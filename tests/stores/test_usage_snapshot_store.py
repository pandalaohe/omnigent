"""Usage snapshots share preference rows without entering the settings envelope."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore


def test_snapshot_round_trip_is_owner_scoped_and_delete_is_exact(db_uri):
    store = UsageSnapshotStore(db_uri)
    first = {"schema_version": 1, "report": {"windows": []}}
    store.write("owner@example.test", "usage.account.gw", first)
    store.write("owner@example.test", "usage.account.other", {"schema_version": 1})
    store.write("other@example.test", "usage.account.gw", {"schema_version": 1})
    store.write("owner@example.test", "usage;account.gw", {"schema_version": 1})
    store.write("owner@example.test", "usageXaccount.gw", {"schema_version": 1})

    assert store.read("owner@example.test") == {
        "usage.account.gw": first,
        "usage.account.other": {"schema_version": 1},
    }
    store.delete("owner@example.test", "usage.account.gw")
    assert "usage.account.gw" not in store.read("owner@example.test")
    assert "usage.account.other" in store.read("owner@example.test")
    assert "usage.account.gw" in store.read("other@example.test")


def test_usage_rows_do_not_become_user_settings(db_uri):
    store = UsageSnapshotStore(db_uri)
    store.write("owner@example.test", "usage.account.gw", {"schema_version": 1})
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        rows = session.scalars(
            select(SqlPreference).where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == "owner@example.test",
            )
        ).all()
    assert [(row.key, row.value) for row in rows] == [("usage.account.gw", '{"schema_version":1}')]


def test_conditional_snapshot_update_has_one_winner(db_uri):
    owner, key = "owner@example.test", "usage.route.example"
    first = UsageSnapshotStore(db_uri)
    second = UsageSnapshotStore(db_uri)
    first.write(owner, key, {"available": True})
    start = Barrier(2)

    def claim(store):
        start.wait(timeout=10)
        return store.update_existing(
            owner, key, lambda row: {"available": False} if row["available"] else None
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, (first, second)))
    assert sorted(claimed for _, claimed in results) == [False, True]
    assert all(row == {"available": False} for row, _ in results)
    assert first.update_existing("other@example.test", key, lambda _row: {}) == (None, False)


def test_conditional_snapshot_delete_leaves_replaced_rows_intact(db_uri):
    owner, key = "owner@example.test", "usage.route.stale"
    store = UsageSnapshotStore(db_uri)
    store.write(owner, key, {"observed_at": 100})

    assert not store.delete_if(owner, key, lambda row: row.get("observed_at") == 50)
    assert store.read(owner)[key] == {"observed_at": 100}

    assert store.delete_if(owner, key, lambda row: row.get("observed_at") == 100)
    assert key not in store.read(owner)
    assert not store.delete_if(owner, key, lambda _row: True)
