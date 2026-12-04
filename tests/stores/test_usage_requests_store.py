"""Storage, idempotency, pagination, deletion, and retention tests for UsageRequestsStore."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlUsageHour, SqlUsageRequestRow, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.server.usage_requests import (
    UsageRequestSection,
    UsageRequestsError,
    UsageRequestTokens,
)
from omnigent.stores.usage_evidence_store import UsageEvidenceStore
from omnigent.stores.usage_hours_store import UsageHoursStore
from omnigent.stores.usage_requests_store import (
    RequestRowRecord,
    UsageRequestsStore,
    parse_at_us,
)

OWNER = "owner@example.test"
OTHER = "other@example.test"
HOUR = int(datetime(2026, 11, 5, 12, 0, tzinfo=UTC).timestamp())


def _record(
    request_id: str = "req-1",
    *,
    source: str = "relay",
    account: str = "acct-alpha",
    at: str = "2026-11-05T12:15:00Z",
    host: str | None = "host-a",
    agent: str | None = "codex",
    group: str | None = "shared",
    model: str | None = "model-alpha",
    model_requested: str | None = "model-alias",
    tokens: dict[str, int | None] | None = None,
    tokens_present: bool = True,
    cost_usd: str | None = "0.0125",
    cost_basis: str | None = "metered",
    ttft_ms: float | None = 120.5,
    duration_ms: float | None = 950.0,
    tps: float | None = 42.25,
    status: str = "ok",
    http_status: int | None = 200,
    error_class: str | None = None,
    fallback: bool | None = False,
) -> RequestRowRecord:
    tok = (
        {"input": 100, "cache_read": 20, "cache_write": 5, "output": 40, "reasoning": 0}
        if tokens_present and tokens is None
        else tokens
    )
    return RequestRowRecord(
        id=request_id,
        source=source,
        account=account,
        at_us=parse_at_us(at),
        host=host,
        agent=agent,
        group=group,
        model=model,
        model_requested=model_requested,
        tokens_input=None if tok is None else tok.get("input"),
        tokens_cache_read=None if tok is None else tok.get("cache_read"),
        tokens_cache_write=None if tok is None else tok.get("cache_write"),
        tokens_output=None if tok is None else tok.get("output"),
        tokens_reasoning=None if tok is None else tok.get("reasoning"),
        cost_usd=cost_usd,
        cost_basis=cost_basis,
        ttft_ms=ttft_ms,
        duration_ms=duration_ms,
        tps=tps,
        status=status,
        http_status=http_status,
        error_class=error_class,
        fallback=fallback,
    )


def test_upsert_idempotency_update_null_and_workspace_scoping(db_uri: str) -> None:
    store = UsageRequestsStore(db_uri)
    row_utc = _record("req-1", at="2026-11-05T12:15:00Z")
    first = store.ingest(OWNER, [row_utc], [], now=HOUR + 900)
    assert first == {"accepted": 1, "updated": 0, "unchanged": 0, "hours": 0}

    # Same UTC instant formatted with an offset counts as unchanged.
    row_offset = _record("req-1", at="2026-11-05T20:15:00+08:00")
    replay = store.ingest(OWNER, [row_offset], [], now=HOUR + 900)
    assert replay == {"accepted": 0, "updated": 0, "unchanged": 1, "hours": 0}

    # Changing one nullable field updates the row and increments updated.
    changed = _record("req-1", cost_usd="0.0250", status="error", http_status=429)
    upd = store.ingest(OWNER, [changed], [], now=HOUR + 900)
    assert upd == {"accepted": 0, "updated": 1, "unchanged": 0, "hours": 0}

    # Same request id under two different sources stores both rows independently.
    second_source = _record("req-1", source="litellm")
    assert store.ingest(OWNER, [second_source], [], now=HOUR + 900) == {
        "accepted": 1,
        "updated": 0,
        "unchanged": 0,
        "hours": 0,
    }

    page = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",), limit=10)
    assert len(page.rows) == 2
    assert {(r.source, r.cost_usd, r.status) for r in page.rows} == {
        ("relay", "0.0250", "error"),
        ("litellm", "0.0125", "ok"),
    }

    # Other owners and other workspaces stay completely isolated.
    assert store.read_page(OTHER, hour=HOUR, accounts=("acct-alpha",), limit=10).rows == []
    with workspace_scope(9):
        assert store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",), limit=10).rows == []
        assert store.ingest(OWNER, [row_utc], [], now=HOUR + 900)["accepted"] == 1

    # Request rows must never write to usage_hours.
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(select(SqlUsageHour)).first() is None


def test_within_batch_dedupe_case_sensitivity_and_nullable_tokens(db_uri: str) -> None:
    store = UsageRequestsStore(db_uri)
    batch = [
        _record("Req-Case", cost_usd="0.01"),
        _record("req-case", cost_usd="0.02"),
        _record("Req-Case", cost_usd="0.09", tokens_present=False, host=None, agent=None),
    ]
    res = store.ingest(OWNER, batch, [], now=HOUR + 900)
    # Two distinct case-sensitive keys; last "Req-Case" wins within the batch.
    assert res == {"accepted": 2, "updated": 0, "unchanged": 0, "hours": 0}

    page = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",), limit=10)
    by_id = {row.id: row for row in page.rows}
    assert set(by_id) == {"Req-Case", "req-case"}
    assert by_id["Req-Case"].cost_usd == "0.09"
    assert by_id["Req-Case"].tokens == UsageRequestTokens()
    assert by_id["Req-Case"].host is None
    assert by_id["req-case"].cost_usd == "0.02"

    # Re-sending identical null-token row is unchanged.
    assert (
        store.ingest(
            OWNER,
            [_record("Req-Case", cost_usd="0.09", tokens_present=False, host=None, agent=None)],
            [],
            now=HOUR + 900,
        )["unchanged"]
        == 1
    )


def test_hour_status_sections_and_keyset_pagination(db_uri: str) -> None:
    store = UsageRequestsStore(db_uri)
    # Multiple rows sharing timestamps test deterministic tie-breaking on id DESC, source DESC.
    rows = [
        _record("req-a", at="2026-11-05T12:10:00Z", host="h1", agent="codex", model="m1"),
        _record("req-b", at="2026-11-05T12:10:00Z", host="h1", agent="codex", model="m1"),
        _record("req-c", at="2026-11-05T12:20:00Z", host="h2", agent=None, model="m2"),
        _record("req-d", source="s1", at="2026-11-05T12:30:00Z", account="acct-beta"),
        _record("req-d", source="s2", at="2026-11-05T12:30:00Z", account="acct-beta"),
    ]
    hours = [
        (
            "acct-alpha",
            HOUR,
            {
                "litellm": UsageRequestSection(state="partial", reason="timeout"),
                "relay": UsageRequestSection(state="ok", reason=None),
            },
        ),
        ("acct-beta", HOUR, {"litellm": UsageRequestSection(state="ok", reason=None)}),
    ]
    res = store.ingest(OWNER, rows, hours, now=HOUR + 900)
    assert res == {"accepted": 5, "updated": 0, "unchanged": 0, "hours": 2}

    seen: list[tuple[str | None, str | None, str]] = []
    cursor: str | None = None
    while True:
        page = store.read_page(
            OWNER, hour=HOUR, accounts=("acct-alpha", "acct-beta"), limit=2, cursor=cursor
        )
        assert page.state == "partial"
        assert set(page.sections or {}) == {
            "acct-alpha:litellm",
            "acct-alpha:relay",
            "acct-beta:litellm",
        }
        seen.extend((r.account, r.source, r.id) for r in page.rows)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == [
        ("acct-beta", "s2", "req-d"),
        ("acct-beta", "s1", "req-d"),
        ("acct-alpha", "relay", "req-c"),
        ("acct-alpha", "relay", "req-b"),
        ("acct-alpha", "relay", "req-a"),
    ]

    # Single-account scope uses unprefixed section names.
    beta_only = store.read_page(OWNER, hour=HOUR, accounts=("acct-beta",), limit=10)
    assert beta_only.state == "ok"
    assert beta_only.sections == {"litellm": UsageRequestSection(state="ok", reason=None)}

    # Untagged agent="" filter returns req-c only.
    untagged = store.read_page(
        OWNER, hour=HOUR, accounts=("acct-alpha",), agents=frozenset({""}), limit=10
    )
    assert [r.id for r in untagged.rows] == ["req-c"]

    # Cursor bound to scope raises UsageRequestsError(422, "cursor-scope-mismatch").
    first_page = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",), limit=2)
    assert first_page.next_cursor is not None
    with pytest.raises(UsageRequestsError) as exc:
        store.read_page(
            OWNER,
            hour=HOUR,
            accounts=("acct-alpha",),
            hosts=frozenset({"h1"}),
            cursor=first_page.next_cursor,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail == "cursor-scope-mismatch"


def test_preread_batches_below_sqlite_bind_limit(db_uri: str) -> None:
    store = UsageRequestsStore(db_uri)
    engine = get_or_create_engine(db_uri)
    rows = [_record(f"req-{index:04d}", at="2026-11-05T12:10:00Z") for index in range(320)]
    bind_counts: list[int] = []

    def record(connection, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "usage_request_rows" in statement:
            bind_counts.append(len(parameters))

    sql_event.listen(engine, "before_cursor_execute", record)
    try:
        res = store.ingest(OWNER, rows, [], now=HOUR + 900)
        assert res["accepted"] == 320
        assert bind_counts
        assert max(bind_counts) < 999
    finally:
        sql_event.remove(engine, "before_cursor_execute", record)


def test_account_and_user_deletion_removes_rows_and_hours(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.stores.usage_requests_store._DELETE_BATCH_SIZE", 1)
    store = UsageRequestsStore(db_uri)
    hours_store = UsageHoursStore(db_uri)
    rows = [
        _record("req-a", account="acct-a"),
        _record("req-a2", account="acct-a"),
        _record("req-b", account="acct-b"),
    ]
    hours = [
        ("acct-a", HOUR, {"relay": UsageRequestSection(state="ok")}),
        ("acct-b", HOUR, {"relay": UsageRequestSection(state="ok")}),
    ]
    store.ingest(OWNER, rows, hours, now=HOUR + 900)
    store.ingest(OTHER, [_record("req-other", account="acct-a")], [], now=HOUR + 900)

    hours_store.delete_account(OWNER, "acct-a")
    assert store.has_scope_rows(OWNER, hour=HOUR, accounts=("acct-a",))
    assert [store.delete_account_batch(OWNER, "acct-a") for _ in range(4)] == [1, 1, 1, 0]
    assert store.read_page(OWNER, hour=HOUR, accounts=("acct-a",), limit=10).rows == []
    assert store.read_page(OWNER, hour=HOUR, accounts=("acct-a",), limit=10).sections is None
    assert [
        r.id for r in store.read_page(OWNER, hour=HOUR, accounts=("acct-b",), limit=10).rows
    ] == ["req-b"]
    assert [
        r.id for r in store.read_page(OTHER, hour=HOUR, accounts=("acct-a",), limit=10).rows
    ] == ["req-other"]

    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", "fixture-hash")
    store.ingest(
        "alice",
        [_record("req-alice", account="acct-alice"), _record("req-2", account="acct-alice")],
        [("acct-alice", HOUR, {"relay": UsageRequestSection(state="ok")})],
        now=HOUR + 900,
    )
    assert accounts.delete_user("alice") is True
    assert store.read_page("alice", hour=HOUR, accounts=("acct-alice",), limit=10).rows == []
    assert store.read_page("alice", hour=HOUR, accounts=("acct-alice",), limit=10).sections is None

    # Re-registration resumes interrupted cleanup before activating the username.
    accounts.create_user_with_password("bob", "fixture-hash")
    store.ingest("bob", [_record("old")], [], now=HOUR + 900)
    with monkeypatch.context() as patch:

        def interrupt(_user_id: str) -> None:
            raise RuntimeError("interrupted")

        patch.setattr(accounts, "_delete_deleted_usage_requests", interrupt)
        assert accounts.delete_user("bob") is True
    accounts.create_user_with_password("bob", "fixture-hash")
    assert not store.has_scope_rows("bob", hour=HOUR, accounts=("acct-alpha",))


def test_prune_removes_expired_rows_and_hours_in_batches(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = UsageRequestsStore(db_uri)
    evidence = UsageEvidenceService(
        UsageEvidenceStore(db_uri),
        requests_store=store,
        requests_retention_days=30,
    )
    now = HOUR + 900
    old_at = "2026-10-01T10:00:00Z"  # > 30 days before 2026-11-05
    old_hour = int(datetime(2026, 10, 1, 10, 0, tzinfo=UTC).timestamp())
    fresh_at = "2026-11-05T12:15:00Z"

    for ws in (0, 9):
        with workspace_scope(ws):
            store.ingest(
                OWNER,
                [_record("old-1", at=old_at), _record("fresh-1", at=fresh_at)],
                [
                    ("acct-alpha", old_hour, {"relay": UsageRequestSection(state="ok")}),
                    ("acct-alpha", HOUR, {"relay": UsageRequestSection(state="partial")}),
                ],
                now=now,
            )

    # Batch size of 1 forces multi-batch loop inside prune().
    assert store.prune_requests(cutoff_epoch=now - 30 * 86400, limit=1).deleted == 1
    assert store.prune_requests(cutoff_epoch=now - 30 * 86400, limit=5000).deleted >= 1

    for ws in (0, 9):
        with workspace_scope(ws):
            store.ingest(
                OWNER,
                [_record("old-2", at=old_at)],
                [("acct-alpha", old_hour, {"relay": UsageRequestSection(state="ok")})],
                now=now,
            )

    monkeypatch.setattr("omnigent.server.usage_evidence.now_epoch", lambda: now)
    evidence.prune()
    for ws in (0, 9):
        with workspace_scope(ws):
            assert [
                r.id
                for r in store.read_page(
                    OWNER, hour=old_hour, accounts=("acct-alpha",), limit=10
                ).rows
            ] == []
            assert (
                store.read_page(OWNER, hour=old_hour, accounts=("acct-alpha",), limit=10).sections
                is None
            )
            fresh = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",), limit=10)
            assert [r.id for r in fresh.rows] == ["fresh-1"]
            assert fresh.state == "partial"


def test_prune_preserves_timestamp_refreshed_after_selection(db_uri: str) -> None:
    store = UsageRequestsStore(db_uri)
    old_at = "2026-10-01T10:00:00Z"
    fresh_at = "2026-11-05T12:15:00Z"
    store.ingest(
        OWNER, [_record("refreshed", at=old_at), _record("expired", at=old_at)], [], now=HOUR
    )

    # After selection, make the refreshed value visible to DELETE in the same
    # connection. This forces the interleaving even on SQLite's single writer.
    refreshes = []

    def refresh_before_delete(state) -> None:
        if state.is_delete and state.statement.table.name == SqlUsageRequestRow.__tablename__:
            state.session.connection().execute(
                update(SqlUsageRequestRow)
                .where(SqlUsageRequestRow.request_id == "refreshed")
                .values(at=parse_at_us(fresh_at))
            )
            refreshes.append(True)

    sql_event.listen(Session, "do_orm_execute", refresh_before_delete)
    try:
        removed = store.prune_requests(cutoff_epoch=HOUR)
    finally:
        sql_event.remove(Session, "do_orm_execute", refresh_before_delete)

    assert refreshes == [True]
    page = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",))
    assert [row.id for row in page.rows] == ["refreshed"]
    assert removed.selected == 2
    assert removed.deleted == 1


def test_retention_continues_after_entire_batch_is_refreshed(db_uri, monkeypatch) -> None:
    store = UsageRequestsStore(db_uri)
    evidence = UsageEvidenceService(UsageEvidenceStore(db_uri), requests_store=store)
    now = HOUR + 900
    old_hour = HOUR - 91 * 86400
    store.ingest(
        OWNER,
        [
            _record("refreshed", at="2026-08-01T10:00:00Z"),
            _record("expired", at="2026-08-01T11:00:00Z"),
        ],
        [("acct-alpha", old_hour, {"relay": UsageRequestSection(state="ok")})],
        now=now,
    )
    monkeypatch.setattr("omnigent.server.usage_evidence.now_epoch", lambda: now)
    prune_batch = store.prune_requests
    monkeypatch.setattr(
        store,
        "prune_requests",
        lambda *, cutoff_epoch: prune_batch(cutoff_epoch=cutoff_epoch, limit=1),
    )
    refreshed = False

    def refresh_first_candidate(state) -> None:
        nonlocal refreshed
        if (
            not refreshed
            and state.is_delete
            and state.statement.table.name == SqlUsageRequestRow.__tablename__
        ):
            state.session.connection().execute(
                update(SqlUsageRequestRow)
                .where(SqlUsageRequestRow.request_id == "refreshed")
                .values(at=parse_at_us("2026-11-05T12:15:00Z"))
            )
            refreshed = True

    sql_event.listen(Session, "do_orm_execute", refresh_first_candidate)
    try:
        evidence.prune()
    finally:
        sql_event.remove(Session, "do_orm_execute", refresh_first_candidate)

    assert refreshed
    assert store.prune_requests(cutoff_epoch=now - 90 * 86400).selected == 0
    page = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha",))
    assert [row.id for row in page.rows] == ["refreshed"]


def test_concurrent_replay_has_one_acceptor(db_uri: str) -> None:
    row = _record("req-race")

    def worker(_index: int) -> dict[str, int]:
        return UsageRequestsStore(db_uri).ingest(OWNER, [row], [], now=HOUR + 900)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, range(2)))
    assert sum(r["accepted"] for r in results) == 1
    assert sum(r["unchanged"] for r in results) == 1
