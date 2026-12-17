"""Evidence replay, isolation, deletion and retention on the selected backend."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier, local

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select, update

from omnigent.db.db_models import SqlUsageHour, SqlUsageSourceStatus, workspace_scope
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.stores.usage_evidence_store import UsageEvidenceStore
from omnigent.stores.usage_hours_store import UsageHoursStore
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.evidence import SourceEvent, SourceStatus

OWNER = "owner@example.test"


def event(id="one", **kwargs):
    return SourceEvent.model_validate(
        dict(
            specversion="1.0",
            id=id,
            source="/collector",
            type="usage.status",
            time=datetime.fromtimestamp(now_epoch(), UTC).isoformat(),
            data={"state": "ok"},
            **kwargs,
        )
    )


def test_replay_first_write_and_workspace_owner_scoping(db_uri):
    store = UsageEvidenceStore(db_uri)
    first = event()
    assert store.insert_events(OWNER, [first]) == {"accepted": 1, "duplicates": 0}
    changed = first.model_copy(update={"data": {"state": "unreachable"}})
    assert store.insert_events(OWNER, [changed, event("two")]) == {"accepted": 1, "duplicates": 1}
    service = UsageEvidenceService(store)
    assert service.read_events(OWNER)["events"][1]["data"] == {"state": "ok"}
    assert service.read_events("other@example.test")["stored"] == 0
    with workspace_scope(9):
        assert service.read_events(OWNER)["stored"] == 0
        assert store.insert_events(OWNER, [first])["accepted"] == 1
    assert service.read_events(OWNER)["stored"] == 2
    # Sidecars must never create activity or account reports.
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(select(SqlUsageHour)).first() is None
    assert not any(
        key.startswith("usage.account.") for key in UsageSnapshotStore(db_uri).read(OWNER)
    )


def test_status_replacement_source_wide_and_freshness(db_uri):
    store = UsageEvidenceStore(db_uri)
    now = now_epoch()
    store.upsert_status(
        OWNER,
        [
            SourceStatus(source="reader", state="ok", fresh_until=now - 1),
            SourceStatus(account="a", source="reader", state="unknown"),
        ],
    )
    service = UsageEvidenceService(store)
    rows = service.read_sources(OWNER)["sources"]
    assert rows[0]["account"] is None and rows[0]["current"] is False
    assert service.read_sources(OWNER, "a")["sources"][0]["current"] is None
    store.upsert_status(
        OWNER, [SourceStatus(account="a", source="reader", state="ok", fresh_until=now + 100)]
    )
    assert service.read_sources(OWNER, "a")["sources"][0]["current"] is True
    with workspace_scope(9):
        assert service.read_sources(OWNER)["sources"] == []
    assert service.read_sources("other@example.test")["sources"] == []


def test_stable_pagination_ties_filters_and_bad_cursor(db_uri):
    store = UsageEvidenceStore(db_uri)
    store.insert_events(
        OWNER, [event(str(index), subject="a" if index % 2 else "b") for index in range(7)]
    )
    service = UsageEvidenceService(store)
    cursor = None
    seen = []
    while True:
        page = service.read_events(OWNER, before=cursor, limit=2)
        seen.extend(row["id"] for row in page["events"])
        assert page["stored"] == 7 and page["history_complete"] is False
        cursor = page["next_before"]
        if cursor is None:
            break
    assert seen == ["6", "5", "4", "3", "2", "1", "0"]
    assert service.read_events(OWNER, account="a")["stored"] == 3
    assert service.read_events(OWNER, severity="warn")["stored"] == 0
    for cursor in ("bad", "e30=", "W251bGwsMSwyXQ=="):
        with pytest.raises(ValueError, match="cursor"):
            service.read_events(OWNER, before=cursor)


def test_account_owner_removal_and_retention(db_uri):
    store = UsageEvidenceStore(db_uri)
    store.insert_events(OWNER, [event("wide"), event("account", subject="a")])
    store.upsert_status(
        OWNER,
        [
            SourceStatus(source="wide", state="ok"),
            SourceStatus(account="a", source="reader", state="ok"),
        ],
    )
    UsageHoursStore(db_uri).delete_account(OWNER, "a")
    assert store.read_events(OWNER)[2] == 1
    assert len(store.read_sources(OWNER)) == 1
    cutoff = now_epoch() + 1
    assert store.prune({"usage_source_events": cutoff, "usage_source_status": cutoff}) == {
        "usage_source_events": 1,
        "usage_source_status": 1,
    }
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", "fixture-hash")
    store.insert_events("alice", [event()])
    store.upsert_status("alice", [SourceStatus(source="reader", state="ok")])
    assert accounts.delete_user("alice") is True
    assert store.read_events("alice")[2] == 0
    assert store.read_sources("alice") == []


def test_concurrent_replay_has_one_winner(db_uri):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: UsageEvidenceStore(db_uri).insert_events(OWNER, [event()]), range(2)
            )
        )
    assert sum(result["accepted"] for result in results) == 1
    assert sum(result["duplicates"] for result in results) == 1


def test_identity_case_is_significant(db_uri):
    store = UsageEvidenceStore(db_uri)
    assert store.insert_events(OWNER, [event("case"), event("CASE")])["accepted"] == 2


@pytest.mark.parametrize("confirmation_age_days", [0, 31], ids=["recently_confirmed", "expired"])
def test_daily_prune_covers_workspaces_and_last_confirmation(db_uri, confirmation_age_days):
    store = UsageEvidenceStore(db_uri)
    service = UsageEvidenceService(store, retention_days=30)
    old = now_epoch() - 31 * 86400
    for workspace in (0, 9):
        with workspace_scope(workspace):
            store.insert_events(
                OWNER,
                [
                    event("old").model_copy(
                        update={"time": datetime.fromtimestamp(old, UTC).isoformat()}
                    )
                ],
            )
            store.upsert_status(
                OWNER,
                [
                    SourceStatus(source="old", state="ok", observed_at=old),
                    SourceStatus(source="new", state="ok"),
                ],
            )
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    update(SqlUsageSourceStatus)
                    .where(
                        SqlUsageSourceStatus.workspace_id == workspace,
                        SqlUsageSourceStatus.owner_id == OWNER,
                        SqlUsageSourceStatus.source == "old",
                    )
                    .values(updated_at=now_epoch() - confirmation_age_days * 86400)
                )
    service.prune()
    for workspace in (0, 9):
        with workspace_scope(workspace):
            assert store.read_events(OWNER)[2] == 0
            expected = ["new", "old"] if confirmation_age_days == 0 else ["new"]
            assert [row["source"] for row in store.read_sources(OWNER)] == expected


def test_price_evidence_keys_are_batched_below_sqlite_bind_limit(db_uri):
    from sqlalchemy import event as sql_event
    from sqlalchemy import insert

    from omnigent.db.db_models import SqlUsagePriceEvidence
    from omnigent.db.utils import run_write_transaction

    store = UsageEvidenceStore(db_uri)
    engine = get_or_create_engine(db_uri)
    hour = int(now_epoch() // 3600) * 3600 - 3600
    keys = {("plan", hour, f"model-{index}") for index in range(11000)}
    values = [
        {
            "workspace_id": workspace,
            "owner_id": owner,
            "account_id": account,
            "hour_utc": stamp,
            "model": model,
            "updated_at": hour,
        }
        for workspace, owner in ((0, OWNER), (0, "other@example.test"), (7, OWNER))
        for account, stamp, model in keys
    ]

    def write(session):
        for start in range(0, len(values), 250):
            session.execute(insert(SqlUsagePriceEvidence), values[start : start + 250])

    run_write_transaction(store.sessions._write_session(), "test_bulk_price_keys", write)
    bind_counts = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "usage_price_evidence" in statement:
            bind_counts.append(len(parameters))

    sql_event.listen(engine, "before_cursor_execute", record)
    try:
        rows, aliases = store.read_prices(
            OWNER, hour, hour + 3600, keys=keys, include_aliases=False
        )
        assert {(r["account_id"], r["hour_utc"], r["model"]) for r in rows} == keys
        assert len(rows) == len(keys) and aliases == []
        assert all(r["owner_id"] == OWNER and r["workspace_id"] == 0 for r in rows)
        assert len(bind_counts) == 44 and max(bind_counts) < 999
        assert store.read_prices(OWNER, hour, hour + 3600, keys=set())[0] == []
        assert store.read_prices(OWNER, hour + 3600, hour + 7200, keys=keys)[0] == []
    finally:
        sql_event.remove(engine, "before_cursor_execute", record)


def test_episode_pairing_across_pages_and_out_of_order_arrival(db_uri):
    store = UsageEvidenceStore(db_uri)
    service = UsageEvidenceService(store)
    now = now_epoch()

    def change(id, at, severity, **values):
        return event(id).model_copy(
            update={
                "time": datetime.fromtimestamp(at, UTC).isoformat(),
                "severity": severity,
                "type": "connection",
                **values,
            }
        )

    recovery = change("recover", now, "recover")
    store.insert_events(OWNER, [recovery])
    assert service.read_events(OWNER)["events"][0]["episode"] is None
    fault = change("fault", now - 60, "error")
    others = [change(str(i), now - i - 1, "info") for i in range(5)]
    store.insert_events(OWNER, [fault, *others])
    page1 = service.read_events(OWNER, limit=6)
    assert len(page1["events"]) == 5
    assert "recover" not in {row["id"] for row in page1["events"]}
    page2 = service.read_events(OWNER, before=page1["next_before"], limit=6)
    assert page2["events"][0]["episode"] == {
        "recovered_at": now,
        "recover_event_id": "recover",
        "duration_s": 60,
    }
    assert page2["events"][0]["time"] == now - 60
    store.insert_events(
        OWNER,
        [
            change("other-type", now - 61, "error", type="tier_day"),
            change("other-account", now - 61, "error", subject="different"),
            change("other-source", now - 61, "error", source="/different"),
        ],
    )
    rows = {row["id"]: row for row in service.read_events(OWNER)["events"]}
    assert all(
        rows[key]["episode"] is None for key in ("other-type", "other-account", "other-source")
    )
    filtered = service.read_events(OWNER, kind="disconnect", limit=2)
    assert all(row["type"] == "connection" for row in filtered["events"])
    assert filtered["next_before"] is not None


@pytest.mark.parametrize("fault_type", ["connection", "Connection"])
def test_episode_types_preserve_case_and_matching_type_pairs_across_pages(db_uri, fault_type):
    store = UsageEvidenceStore(db_uri)
    service = UsageEvidenceService(store)
    now = now_epoch()
    fault = event("fault").model_copy(
        update={
            "type": fault_type,
            "severity": "error",
            "time": datetime.fromtimestamp(now - 60, UTC).isoformat(),
        }
    )
    other = event("other-case-recovery").model_copy(
        update={
            "type": "Connection" if fault_type == "connection" else "connection",
            "severity": "recover",
            "time": datetime.fromtimestamp(now - 30, UTC).isoformat(),
        }
    )
    store.insert_events(OWNER, [fault, other])
    rows = {row["id"]: row for row in service.read_events(OWNER)["events"]}
    assert set(rows) == {"fault", "other-case-recovery"}
    assert rows["fault"]["episode"] is None

    matching = event("matching-recovery").model_copy(
        update={
            "type": fault_type,
            "severity": "recover",
            "time": datetime.fromtimestamp(now, UTC).isoformat(),
        }
    )
    store.insert_events(OWNER, [matching])
    page1 = service.read_events(OWNER, limit=2)
    assert [row["id"] for row in page1["events"]] == ["other-case-recovery"]
    page2 = service.read_events(OWNER, before=page1["next_before"], limit=2)
    assert page2["events"][0]["id"] == "fault"
    assert page2["events"][0]["episode"] == {
        "recovered_at": now,
        "recover_event_id": "matching-recovery",
        "duration_s": 60,
    }


def test_report_log_import_replays_same_identity(db_uri):
    from omnigent.usage.source_events import report_log_event

    snapshots = UsageSnapshotStore(db_uri)
    entry = {"kind": "read_failed", "at": float(now_epoch()), "section": "windows"}
    snapshots.write(
        OWNER,
        "usage.account.a",
        {
            "schema_version": 1,
            "account_id": "a",
            "report_log": [
                *({"kind": "cloudevent", "at": entry["at"] - delta} for delta in (3, 2, 1)),
                entry,
            ],
        },
    )
    service = UsageEvidenceService(UsageEvidenceStore(db_uri))
    service.import_report_logs()
    service.import_report_logs()
    assert service.read_events(OWNER)["stored"] == 1
    row = service.read_events(OWNER)["events"][0]
    expected = report_log_event("a", entry)
    assert expected is not None
    assert row["id"] == expected.id
    assert row["severity"] == "error" and row["type"] == "read_failed"
    assert row["data"] == entry


def test_quota_tier_changes_are_durable_and_edge_triggered(db_uri):
    from omnigent.quota_pace import QuotaTiers
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    store = UsageEvidenceStore(db_uri)
    account = UsageAccountView(
        id="a", kind="account", display_name="A", state="ok", freshness="fresh"
    )
    now = now_epoch()
    for remaining in (60, 40, 40, 10, 10, 60, 60):
        account.windows = [
            UsageWindowView(
                id="day", label="Day", kind="rolling", state="ok", remaining_pct=remaining
            )
        ]
        store.record_quota_tiers(OWNER, [account], QuotaTiers(), now)
        now += 1
    rows = UsageEvidenceService(store).read_events(OWNER)["events"]
    assert [row["severity"] for row in rows] == ["error", "warn"]
    assert rows[0]["episode"] is not None
    assert store.read_events(OWNER)[2] == 3
    # A new store instance sees the committed normal state, so reload adds nothing.
    UsageEvidenceStore(db_uri).record_quota_tiers(OWNER, [account], QuotaTiers(), now)
    assert store.read_events(OWNER)[2] == 3


def test_quota_tiers_for_composite_account_ids_keep_the_id_in_source(db_uri):
    from omnigent.quota_pace import QuotaTiers
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    store = UsageEvidenceStore(db_uri)
    account_id = f"native:antigravity:{'a' * 32}:claude-gpt"
    account = UsageAccountView(
        id=account_id, kind="account", display_name="A", state="ok", freshness="fresh"
    )
    now = now_epoch()
    for remaining in (40, 10, 60):
        account.windows = [
            UsageWindowView(id="7d", kind="weekly", state="ok", remaining_pct=remaining)
        ]
        store.record_quota_tiers(OWNER, [account], QuotaTiers(), now)
        now += 1
    rows = UsageEvidenceService(store).read_events(OWNER)["events"]
    assert [row["severity"] for row in rows] == ["error", "warn"]
    assert {(row["account"], row["source"]) for row in rows} == {(None, f"quota:{account_id}")}
    assert rows[0]["episode"] is not None


def test_host_registry_disconnect_reconnect_archives_one_episode(db_uri):
    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.host_registry import HostRegistry

    service = UsageEvidenceService(UsageEvidenceStore(db_uri))
    registry = HostRegistry()
    registry.connection_observer = service.host_connection
    hello = HostHelloFrame(name="Workstation", version="0.1.0", frame_protocol_version=1)
    first = registry.register("a" * 32, None, hello, OWNER)
    assert registry.deregister(first.host_id, conn=first)
    second = registry.register("a" * 32, None, hello, OWNER)
    assert not registry.deregister(first.host_id, conn=first)
    # A live socket replacement is not another connectivity transition.
    registry.register("a" * 32, None, hello, OWNER)
    page = service.read_events(OWNER, kind="disconnect")
    assert page["stored"] == 3
    errors = [row for row in page["events"] if row["severity"] == "error"]
    assert len(errors) == 1 and errors[0]["episode"] is not None
    assert second.host_id == first.host_id


@pytest.mark.parametrize("kind", [None, "disconnect", "error", "warn", "update"])
def test_kind_filters_preserve_connection_type_case(db_uri, kind):
    store = UsageEvidenceStore(db_uri)
    events = [
        event(f"{name}-{severity}").model_copy(update={"type": name, "severity": severity})
        for name in ("connection", "Connection")
        for severity in ("error", "warn", "info")
    ]
    store.insert_events(OWNER, events)
    rows, _, stored = store.read_events(OWNER, kind=kind)
    expected = {
        row.id
        for row in events
        if kind is None
        or (kind == "disconnect" and row.type == "connection")
        or (
            kind in {"error", "warn", "update"}
            and row.type == "Connection"
            and row.severity == {"error": "error", "warn": "warn", "update": "info"}[kind]
        )
    }
    assert {row["id"] for row in rows} == expected
    assert stored == len(expected)


def test_legacy_report_receipts_are_hidden_without_hiding_changes(db_uri):
    store = UsageEvidenceStore(db_uri)
    store.insert_events(
        OWNER,
        [
            event("receipt").model_copy(update={"source": "report:a", "type": "cloudevent"}),
            event("fault").model_copy(
                update={"source": "report:a", "type": "read_failed", "severity": "error"}
            ),
            event("correction").model_copy(update={"source": "report:a", "type": "correction"}),
        ],
    )
    assert {row["id"] for row in store.read_events(OWNER)[0]} == {"fault", "correction"}


def test_unchanged_tiers_are_read_only_and_concurrent_changes_dedupe(db_uri):
    from omnigent.quota_pace import QuotaTiers
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    store = UsageEvidenceStore(db_uri)
    account = UsageAccountView(
        id="a",
        kind="account",
        display_name="A",
        state="ok",
        freshness="fresh",
        windows=[UsageWindowView(id="day", state="ok", kind="daily", remaining_pct=60)],
    )
    now = now_epoch()
    engine = get_or_create_engine(db_uri)
    dml = []
    gate = None
    worker = local()

    def observe(_conn, _cursor, statement, parameters, context, _many):
        if context.isinsert or context.isupdate or context.isdelete:
            dml.append(statement)
        values = parameters.values() if isinstance(parameters, dict) else parameters
        if (
            gate is not None
            and not getattr(worker, "checked", False)
            and context.compiled is not None
            and context.compiled.statement.is_select
            and "usage.events.tiers" in values
        ):
            worker.checked = True
            gate.wait(timeout=30)

    sql_event.listen(engine, "after_cursor_execute", observe)
    try:
        store.record_quota_tiers(OWNER, [account], QuotaTiers(), now)
        assert dml == []
        account.windows[0].remaining_pct = 40
        gate = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(
                pool.map(
                    lambda _: UsageEvidenceStore(db_uri).record_quota_tiers(
                        OWNER, [account], QuotaTiers(), now
                    ),
                    range(2),
                )
            )
        gate = None
        assert store.read_events(OWNER)[2] == 1
        dml.clear()
        for _ in range(10):
            UsageEvidenceStore(db_uri).record_quota_tiers(OWNER, [account], QuotaTiers(), now)
        assert dml == []
    finally:
        sql_event.remove(engine, "after_cursor_execute", observe)
