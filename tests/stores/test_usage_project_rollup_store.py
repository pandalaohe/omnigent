"""Store tests and cost-per-trigger proofs for ``UsageProjectRollupStore``."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy import event, insert, select

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import (
    SqlUsageProjectDay,
    SqlUsageProjectDaySession,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore

_OWNER = "alice@example.test"
_OTHER_OWNER = "bob@example.test"
_PROJ_A = "11111111111111111111111111111111"
_PROJ_B = "22222222222222222222222222222222"


def _collect_plan_nodes(plan: dict) -> list[dict]:
    nodes = [plan]
    for child in plan.get("Plans") or ():
        nodes.extend(_collect_plan_nodes(child))
    return nodes


def test_add_turn_aggregates_and_deduplicates_sessions(db_uri: str) -> None:
    store = UsageProjectRollupStore(db_uri)
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "claude-sonnet-4-5",
        "s1",
        input_tokens=100,
        cached_tokens=30,
        cache_write_tokens=10,
        output_tokens=40,
        total_tokens=180,
        cost_usd=0.12,
    )
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "claude-sonnet-4-5",
        "s1",
        input_tokens=50,
        cached_tokens=10,
        cache_write_tokens=5,
        output_tokens=20,
        total_tokens=85,
        cost_usd=0.08,
    )
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "claude-sonnet-4-5",
        "s2",
        input_tokens=20,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=10,
        total_tokens=30,
        cost_usd=0.05,
    )
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "claude-haiku-4-5",
        "s1",
        input_tokens=15,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=5,
        total_tokens=20,
        cost_usd=0.01,
    )
    # Unfiled session uses empty project_id.
    store.add_turn(
        _OWNER,
        "",
        "2026-12-08",
        "gpt-5",
        "s3",
        input_tokens=200,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=50,
        total_tokens=250,
        cost_usd=0.30,
    )

    summaries, truncated = store.summarize_by_project(_OWNER)
    assert truncated is False
    by_project = {item.project_id: item for item in summaries}
    assert set(by_project) == {_PROJ_A, ""}

    proj_a = by_project[_PROJ_A]
    assert proj_a.cost_usd == pytest.approx(0.26)
    assert proj_a.input_tokens == 185
    assert proj_a.cached_tokens == 40
    assert proj_a.cache_write_tokens == 15
    assert proj_a.output_tokens == 75
    assert proj_a.total_tokens == 315
    assert proj_a.first_day == "2026-12-08"
    assert proj_a.last_day == "2026-12-08"
    assert proj_a.session_days == 2
    assert proj_a.models["claude-sonnet-4-5"].session_days == 2
    assert proj_a.models["claude-sonnet-4-5"].cost_usd == pytest.approx(0.25)
    assert proj_a.models["claude-haiku-4-5"].session_days == 1
    assert proj_a.models["claude-haiku-4-5"].cost_usd == pytest.approx(0.01)

    unfiled = by_project[""]
    assert unfiled.cost_usd == pytest.approx(0.30)
    assert unfiled.session_days == 1
    assert unfiled.total_tokens == 250


def test_summarize_deduplicates_sessions_across_models_within_a_day(db_uri: str) -> None:
    """One session using two models on one day counts once for the project that day."""
    store = UsageProjectRollupStore(db_uri)
    # Day 1: session s1 uses model-a and model-b; s2 uses model-b only.
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "model-a",
        "s1",
        input_tokens=100,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=20,
        total_tokens=120,
        cost_usd=0.10,
    )
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "model-b",
        "s1",
        input_tokens=50,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=10,
        total_tokens=60,
        cost_usd=0.05,
    )
    # Day 2: same session s1 uses model-a again (one additional session-day).
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-09",
        "model-a",
        "s1",
        input_tokens=80,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=20,
        total_tokens=100,
        cost_usd=0.08,
    )

    [day1], _ = store.summarize_by_project(
        _OWNER, project_id=_PROJ_A, from_day="2026-12-08", to_day="2026-12-08"
    )
    assert day1.session_days == 1
    assert day1.models["model-a"].session_days == 1
    assert day1.models["model-b"].session_days == 1

    [both_days], _ = store.summarize_by_project(
        _OWNER, project_id=_PROJ_A, from_day="2026-12-08", to_day="2026-12-09"
    )
    assert both_days.session_days == 2
    assert both_days.models["model-a"].session_days == 2
    assert both_days.models["model-b"].session_days == 1


def test_add_turn_ignores_empty_and_sanitizes_inputs(db_uri: str) -> None:
    store = UsageProjectRollupStore(db_uri)
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "model-x",
        "s1",
        input_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
        total_tokens=0,
        cost_usd=0.0,
    )
    rows, _ = store.list_days(_OWNER)
    assert rows == []

    # Non-finite or negative cost is clamped to 0.0 while positive tokens still record.
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "m" * 200,
        "s1",
        input_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=5,
        total_tokens=15,
        cost_usd=math.nan,
    )
    rows, _ = store.list_days(_OWNER)
    assert len(rows) == 1
    assert len(rows[0].model) == 128
    assert rows[0].cost_usd == 0.0
    assert rows[0].total_tokens == 15


def test_workspace_and_owner_isolation(db_uri: str) -> None:
    store = UsageProjectRollupStore(db_uri)
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "model-a",
        "s1",
        input_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=5,
        total_tokens=15,
        cost_usd=0.1,
    )
    store.add_turn(
        _OTHER_OWNER,
        _PROJ_A,
        "2026-12-08",
        "model-a",
        "s2",
        input_tokens=999,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=1,
        total_tokens=1000,
        cost_usd=9.9,
    )
    with workspace_scope(42):
        store.add_turn(
            _OWNER,
            _PROJ_A,
            "2026-12-08",
            "model-a",
            "s3",
            input_tokens=500,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=5,
            total_tokens=505,
            cost_usd=5.0,
        )

    rows, _ = store.list_days(_OWNER)
    assert len(rows) == 1
    assert rows[0].total_tokens == 15
    assert rows[0].cost_usd == pytest.approx(0.1)


def test_list_days_keyset_pagination_and_date_bounds(db_uri: str) -> None:
    store = UsageProjectRollupStore(db_uri)
    expected_keys = []
    for day in ("2026-12-06", "2026-12-07", "2026-12-08"):
        for proj in (_PROJ_A, _PROJ_B):
            for model in ("m1", "m2"):
                store.add_turn(
                    _OWNER,
                    proj,
                    day,
                    model,
                    f"s-{day}-{proj}-{model}",
                    input_tokens=10,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    output_tokens=2,
                    total_tokens=12,
                    cost_usd=0.01,
                )
                expected_keys.append((day, proj, model))

    collected: list[tuple[str, str, str]] = []
    after: tuple[str, str, str] | None = None
    while True:
        page, has_more = store.list_days(_OWNER, limit=5, after=after)
        collected.extend((r.day_utc, r.project_id, r.model) for r in page)
        if not has_more:
            break
        last = page[-1]
        after = (last.day_utc, last.project_id, last.model)
    assert collected == sorted(expected_keys)

    bounded, _ = store.list_days(
        _OWNER, project_id=_PROJ_A, from_day="2026-12-07", to_day="2026-12-08"
    )
    assert [(r.day_utc, r.model) for r in bounded] == [
        ("2026-12-07", "m1"),
        ("2026-12-07", "m2"),
        ("2026-12-08", "m1"),
        ("2026-12-08", "m2"),
    ]
    # Reversed range returns empty without error.
    empty, has_more = store.list_days(_OWNER, from_day="2026-12-09", to_day="2026-12-07")
    assert empty == [] and has_more is False


def test_account_deletion_clears_rollup_and_rejects_stale_generation(db_uri: str) -> None:
    accounts = SqlAlchemyAccountStore(db_uri)
    store = UsageProjectRollupStore(db_uri)
    old = accounts.create_user_with_password("rollup-user", "test-password-hash")
    assert old.account_generation is not None

    with account_authority_scope("rollup-user", old.account_generation):
        store.add_turn(
            "rollup-user",
            _PROJ_A,
            "2026-12-08",
            "model-a",
            "s1",
            input_tokens=10,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=5,
            total_tokens=15,
            cost_usd=0.05,
        )
    assert len(store.list_days("rollup-user")[0]) == 1

    assert accounts.delete_user("rollup-user") is True
    engine = get_or_create_engine(db_uri)
    with sa.orm.Session(engine) as session:
        assert (
            session.scalars(
                select(SqlUsageProjectDay).where(SqlUsageProjectDay.owner_id == "rollup-user")
            ).all()
            == []
        )
        assert (
            session.scalars(
                select(SqlUsageProjectDaySession).where(
                    SqlUsageProjectDaySession.owner_id == "rollup-user"
                )
            ).all()
            == []
        )

    accounts.create_user_with_password("rollup-user", "replacement-password-hash")
    with (
        account_authority_scope("rollup-user", old.account_generation),
        pytest.raises(OmnigentError, match="revoked"),
    ):
        store.add_turn(
            "rollup-user",
            _PROJ_A,
            "2026-12-08",
            "model-a",
            "s2",
            input_tokens=10,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=5,
            total_tokens=15,
            cost_usd=0.05,
        )


def test_cost_per_trigger_flat_with_2000_unrelated_rows(db_uri: str) -> None:
    """Write and summary read stay O(1)/indexed when >= 2,000 unrelated rows exist."""
    store = UsageProjectRollupStore(db_uri)
    engine = get_or_create_engine(db_uri)
    target_project = "99999999999999999999999999999999"
    target_day = "2026-12-08"

    def _measure(fn) -> tuple[int, int, object]:
        all_statements: list[str] = []
        data_statements: list[str] = []

        def _before_cursor_execute(_conn, _cursor, statement, _params, _context, _many):
            all_statements.append(statement)
            head = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
            if head in {"SELECT", "INSERT", "UPDATE", "DELETE"}:
                data_statements.append(statement)

        event.listen(engine, "before_cursor_execute", _before_cursor_execute)
        try:
            result = fn()
        finally:
            event.remove(engine, "before_cursor_execute", _before_cursor_execute)
        return len(all_statements), len(data_statements), result

    # Baseline on an almost-empty table.
    write_all_small, write_data_small, _ = _measure(
        lambda: store.add_turn(
            _OWNER,
            target_project,
            target_day,
            "claude-sonnet-4-5",
            "sess-target-1",
            input_tokens=100,
            cached_tokens=10,
            cache_write_tokens=5,
            output_tokens=25,
            total_tokens=140,
            cost_usd=0.05,
        )
    )
    proj_all_small, proj_data_small, (proj_rows_small, _) = _measure(
        lambda: store.list_days(
            _OWNER, project_id=target_project, from_day="2026-12-01", to_day=target_day
        )
    )
    day_all_small, day_data_small, (day_rows_small, _) = _measure(
        lambda: store.list_days(_OWNER, from_day=target_day, to_day=target_day)
    )

    # Seed 2,100 unrelated rows (70 unrelated projects x 30 earlier days).
    base_day = datetime(2026, 1, 1, tzinfo=UTC)
    unrelated_rows = []
    ws_id = current_workspace_id()
    for proj_idx in range(70):
        proj_id = f"{proj_idx + 1:032x}"
        for day_idx in range(30):
            day_str = (base_day + timedelta(days=day_idx)).date().isoformat()
            unrelated_rows.append(
                {
                    "workspace_id": ws_id,
                    "owner_id": _OWNER,
                    "project_id": proj_id,
                    "day_utc": day_str,
                    "model": "claude-sonnet-4-5",
                    "input_tokens": 10,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 5,
                    "total_tokens": 15,
                    "cost_usd": 0.01,
                    "sessions": 1,
                    "project_sessions": 1,
                    "updated_at": 1_800_000_000,
                }
            )
    assert len(unrelated_rows) >= 2000
    with engine.begin() as conn:
        for start in range(0, len(unrelated_rows), 500):
            conn.execute(insert(SqlUsageProjectDay), unrelated_rows[start : start + 500])

    # Re-run the same write and reads after seeding >= 2,000 unrelated rows.
    write_all_large, write_data_large, _ = _measure(
        lambda: store.add_turn(
            _OWNER,
            target_project,
            target_day,
            "claude-sonnet-4-5",
            "sess-target-2",
            input_tokens=50,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=10,
            total_tokens=60,
            cost_usd=0.02,
        )
    )
    proj_all_large, proj_data_large, (proj_rows_large, _) = _measure(
        lambda: store.list_days(
            _OWNER, project_id=target_project, from_day="2026-12-01", to_day=target_day
        )
    )
    day_all_large, day_data_large, (day_rows_large, _) = _measure(
        lambda: store.list_days(_OWNER, from_day=target_day, to_day=target_day)
    )

    assert write_all_large == write_all_small
    assert write_data_large == write_data_small <= 4
    assert proj_all_large == proj_all_small
    assert proj_data_large == proj_data_small == 1
    assert day_all_large == day_all_small
    assert day_data_large == day_data_small == 1
    assert len(proj_rows_large) == len(proj_rows_small) == 1
    assert len(day_rows_large) == len(day_rows_small) == 1

    # On PostgreSQL, assert EXPLAIN of the actual store SQLAlchemy queries uses indexes.
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(sa.text("ANALYZE usage_project_days"))
        with engine.connect() as conn:
            proj_stmt = UsageProjectRollupStore._build_list_days_stmt(
                "postgresql",
                workspace_id=ws_id,
                owner=_OWNER,
                project_id=target_project,
                from_day="2026-12-01",
                to_day=target_day,
                limit=100,
            )
            proj_compiled = proj_stmt.compile(dialect=engine.dialect)
            proj_plan_raw = conn.exec_driver_sql(
                f"EXPLAIN (FORMAT JSON) {proj_compiled}",
                proj_compiled.params,
            ).scalar_one()
            proj_plan = (
                json.loads(proj_plan_raw)[0]["Plan"]
                if isinstance(proj_plan_raw, str)
                else proj_plan_raw[0]["Plan"]
            )
            proj_nodes = _collect_plan_nodes(proj_plan)
            assert all(node["Node Type"] != "Seq Scan" for node in proj_nodes), proj_nodes
            assert any(
                "Index" in node["Node Type"]
                and node.get("Index Name")
                in {"usage_project_days_pkey", "ix_usage_project_days_owner_day"}
                for node in proj_nodes
            ), proj_nodes

            day_stmt = UsageProjectRollupStore._build_list_days_stmt(
                "postgresql",
                workspace_id=ws_id,
                owner=_OWNER,
                from_day=target_day,
                to_day=target_day,
                limit=100,
            )
            day_compiled = day_stmt.compile(dialect=engine.dialect)
            day_plan_raw = conn.exec_driver_sql(
                f"EXPLAIN (FORMAT JSON) {day_compiled}",
                day_compiled.params,
            ).scalar_one()
            day_plan = (
                json.loads(day_plan_raw)[0]["Plan"]
                if isinstance(day_plan_raw, str)
                else day_plan_raw[0]["Plan"]
            )
            day_nodes = _collect_plan_nodes(day_plan)
            assert all(node["Node Type"] != "Seq Scan" for node in day_nodes), day_nodes
            assert any(
                "Index" in node["Node Type"]
                and node.get("Index Name") == "ix_usage_project_days_owner_day"
                for node in day_nodes
            ), day_nodes


def test_active_seconds_accumulate_per_project_day_outside_the_model_map(db_uri: str) -> None:
    """Turn-end running time adds to the project's day; activity-only rows add no model."""
    store = UsageProjectRollupStore(db_uri)
    store.add_turn(
        _OWNER,
        _PROJ_A,
        "2026-12-08",
        "claude-sonnet-4-5",
        "sess-1",
        input_tokens=100,
        cached_tokens=0,
        cache_write_tokens=0,
        output_tokens=50,
        total_tokens=150,
        cost_usd=0.25,
    )
    store.add_active_seconds(_OWNER, _PROJ_A, "2026-12-08", 600)
    store.add_active_seconds(_OWNER, _PROJ_A, "2026-12-08", 300)
    store.add_active_seconds(_OWNER, _PROJ_A, "2026-12-09", 120)
    store.add_active_seconds(_OWNER, _PROJ_B, "2026-12-09", 0)
    store.add_active_seconds(_OWNER, _PROJ_B, "2026-12-09", -5)

    summaries, truncated = store.summarize_by_project(_OWNER)
    assert not truncated
    by_project = {summary.project_id: summary for summary in summaries}
    assert set(by_project) == {_PROJ_A}
    project = by_project[_PROJ_A]
    assert project.active_seconds == 1020
    assert project.active_since == "2026-12-08"
    assert set(project.models) == {"claude-sonnet-4-5"}
    assert project.total_tokens == 150
    assert project.session_days == 1
    assert project.cost_usd == pytest.approx(0.25)

    rows, _ = store.list_days(_OWNER, project_id=_PROJ_A)
    assert sorted((row.day_utc, row.model, row.active_seconds) for row in rows) == [
        ("2026-12-08", "", 900),
        ("2026-12-08", "claude-sonnet-4-5", 0),
        ("2026-12-09", "", 120),
    ]


def test_active_seconds_write_is_one_upsert_with_2000_unrelated_rows(db_uri: str) -> None:
    store = UsageProjectRollupStore(db_uri)
    engine = get_or_create_engine(db_uri)

    def measure() -> int:
        statements: list[str] = []

        def record(_conn, _cursor, statement, _params, _context, _many):
            if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE")):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            store.add_active_seconds(_OWNER, _PROJ_A, "2026-12-08", 60)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len(statements)

    small = measure()
    ws_id = current_workspace_id()
    rows = [
        {
            "workspace_id": ws_id,
            "owner_id": _OWNER,
            "project_id": f"{index + 1:032x}",
            "day_utc": f"2026-01-{(index % 28) + 1:02d}",
            "model": "",
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost_usd": 0.0,
            "sessions": 0,
            "project_sessions": 0,
            "active_seconds": 30,
            "updated_at": 1_800_000_000,
        }
        for index in range(2100)
    ]
    with engine.begin() as conn:
        for start in range(0, len(rows), 500):
            conn.execute(insert(SqlUsageProjectDay), rows[start : start + 500])
    large = measure()
    assert large == small
    summaries, _ = store.summarize_by_project(_OWNER, project_id=_PROJ_A)
    assert summaries[0].active_seconds == 120
