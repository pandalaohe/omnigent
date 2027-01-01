"""Hourly usage through reports, ranges, attribution and owner-scoped routes."""

from dataclasses import replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.agent_quota import AgentQuotaService, QuotaContext
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.usage_hours_store import HourRow, UsageHoursStore
from omnigent.stores.usage_pool_store import UsagePoolStore
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.activity import MarkSettings, attributed_rows, error_mark, summarize
from omnigent.usage.contract import ActivityEntryV2, UsagePeriodView, UsageReport, UsageReportV2
from omnigent.usage.ranges import Span, range_spans
from tests.server.helpers import create_test_agent
from tests.server.integration.test_global_instructions_routes import (
    _headers,
    _make_user,
    auth_app,  # noqa: F401
)

NOW = datetime(2026, 11, 5, 12, 40, tzinfo=UTC).timestamp()
HOUR = int(NOW // 3600) * 3600
OWNER = "owner@example.test"


def row(**changes):
    return replace(
        HourRow(
            0,
            OWNER,
            "native:pi",
            HOUR,
            "kimi",
            "host",
            "metered",
            True,
            80,
            0,
            0,
            20,
            100,
            None,
            None,
            None,
            1.0,
            HOUR,
        ),
        **changes,
    )


def test_v2_rows_keep_hosts_models_pages_and_bills(service):
    store = service.hours_store

    def write(entries):
        return store.replace_rows(
            OWNER, "gateway", [ActivityEntryV2(hour=HOUR, **entry) for entry in entries]
        )

    write(
        [
            {"model": "a", "host": "x", "tokens": 100},
            {"model": "b", "host": "x", "tokens": 50},
            {"model": "a", "host": "y", "tokens": 20},
        ]
    )
    write([{"model": "a", "host": "x", "tokens": 120}])
    write([{"model": "a", "host": "x", "cost_basis": "billed", "cost_usd": 3}])
    write([{"model": "b", "host": "x", "removed": True}])
    rows = store.read(OWNER, HOUR, HOUR + 3600)
    assert {(r.model, r.host_id, r.basis, r.total_tokens) for r in rows} == {
        ("a", "x", "metered", 120),
        ("a", "y", "metered", 20),
        ("a", "x", "billed", None),
    }
    assert (
        summarize(rows, Span.starting(HOUR, NOW), ZoneInfo("UTC"))["totals"]["counted_cost_usd"]
        == 3
    )


def test_v2_coverage_and_lower_reread_are_protected_and_logged(service):
    def push(**entry):
        service.report_account(
            OWNER,
            "gateway",
            UsageReportV2(
                schema_version=2,
                observed_at=NOW,
                source="reader",
                activity=[ActivityEntryV2(hour=HOUR, **entry)],
            ),
            now=NOW,
        )

    push(tokens=100, requests=10, cost_usd=2)
    push(tokens=70, requests=7, cost_usd=1, coverage="partial")
    assert service.hours_store.read(OWNER, HOUR, HOUR + 3600)[0].total_tokens == 100
    push(tokens=70, requests=7, cost_usd=1)
    assert service.hours_store.read(OWNER, HOUR, HOUR + 3600)[0].total_tokens == 100
    logs = service.issues(OWNER, now=NOW + 1)["source_reports"]
    assert any(log["kind"] == "lower_reread_held" and log["hour"] == HOUR for log in logs)
    push(tokens=70, requests=7, cost_usd=1, correction=True)
    assert service.hours_store.read(OWNER, HOUR, HOUR + 3600)[0].total_tokens == 70
    assert any(
        log["kind"] == "correction" and log["source"] == "reader"
        for log in service.issues(OWNER, now=NOW + 1)["source_reports"]
    )


def test_v2_unknown_tokens_and_external_price_fill(service):
    service.report_account(
        OWNER,
        "gateway",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            activity=[
                ActivityEntryV2(hour=HOUR, model="requests", requests=3),
                ActivityEntryV2(hour=HOUR, model="bill", cost_basis="billed", cost_usd=2),
                ActivityEntryV2(
                    hour=HOUR,
                    model="split",
                    uncached_input_tokens=10,
                    cache_read_input_tokens=2,
                    cache_creation_input_tokens=1,
                    output_tokens=3,
                    reasoning_tokens=1,
                ),
            ],
        ),
        now=NOW,
    )
    rows = {r.model: r for r in service.hours_store.read(OWNER, HOUR, HOUR + 3600)}
    assert rows["requests"].input_tokens is None
    assert rows["requests"].total_tokens is None
    assert rows["bill"].total_tokens is None
    assert rows["split"].total_tokens == 16
    assert rows["split"].reasoning_tokens == 1
    from omnigent.llms.context_window import ModelPricing

    assert (
        service.hours_store.fill_unpriced(
            lambda _: ModelPricing(input_per_token=1, output_per_token=1), HOUR + 3600
        )
        == 0
    )
    amounts = next(
        item
        for item in service.activity(OWNER, now=NOW)["accounts"]
        if item["account"] == "gateway"
    )
    assert amounts["totals"]["tokens"] is None
    assert amounts["totals"]["counted_cost_usd"] == 2
    assert service.issues(OWNER, now=NOW) is not None


def test_v2_reading_sections_age_independently_and_survive_restart(service, db_uri):
    service.report_account(
        OWNER,
        "gateway",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            fresh_until=NOW + 60,
            product="codex",
            source_type="subscription",
            windows=[{"id": "day", "kind": "daily", "percent_used": 30, "note": "held"}],
            balances=[{"id": "wallet", "remaining": 8, "unit": "CNY", "usd_per_unit": 0.14}],
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "gateway",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 120,
            fresh_until=NOW + 600,
            source="cron",
            balances=[{"id": "wallet", "remaining": 7, "unit": "CNY"}],
        ),
        now=NOW + 120,
    )
    service.report_account(
        OWNER,
        "gateway",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 130,
            activity=[ActivityEntryV2(hour=HOUR, cost_usd=1)],
        ),
        now=NOW + 130,
    )
    tile = next(a for a in service.overview(OWNER, now=NOW + 131).accounts if a.id == "gateway")
    assert tile.read_at == NOW and tile.freshness == "old"
    assert tile.windows[0].note == "held"
    assert tile.balance_read_at == NOW + 120 and tile.balance_freshness == "fresh"
    assert tile.balances[0].remaining == 7 and tile.source == "cron"
    assert service.hours_store.read(OWNER, HOUR, HOUR + 3600)[0].basis == "list"
    service.flush(now=NOW + 131, force=True)
    restarted = AgentQuotaService(
        SqlAlchemyConversationStore(db_uri), None, None, None, None, UsageSnapshotStore(db_uri)
    )
    again = next(a for a in restarted.overview(OWNER, now=NOW + 131).accounts if a.id == "gateway")
    assert again.model_dump() == tile.model_dump()
    service.report_account(
        OWNER,
        "gateway",
        UsageReportV2(schema_version=2, observed_at=NOW + 140, status="unavailable", balances=[]),
        now=NOW + 140,
    )
    tile = next(a for a in service.overview(OWNER, now=NOW + 141).accounts if a.id == "gateway")
    assert tile.balance_freshness == "old" and tile.balances[0].remaining == 7
    assert tile.read_at == NOW


def test_v2_outcome_names_held_skipped_removed_and_defaulted_basis(service):
    def push(entries):
        return service.report_account(
            OWNER,
            "plan",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "source_type": "subscription",
                    "activity": [{"hour": HOUR, **entry} for entry in entries],
                }
            ),
            now=NOW,
        )

    push(
        [
            {"model": "lower", "tokens": 100},
            {"model": "complete", "tokens": 50},
            {"model": "remove", "tokens": 20},
        ]
    )
    outcome = push(
        [
            {"model": "lower", "tokens": 70},
            {"model": "complete", "tokens": 30, "coverage": "partial"},
            {"hour": HOUR + 2 * 86400, "model": "future", "tokens": 1},
            {"hour": HOUR - 401 * 86400, "model": "old", "tokens": 1},
            {"model": "remove", "removed": True},
            {"model": "new", "host": "host-x", "tokens": 4},
        ]
    )
    assert outcome is not None
    assert outcome.model_dump() == {
        "applied": 2,
        "held": [
            {
                "hour": HOUR,
                "host": "",
                "model": "lower",
                "cost_basis": "list",
                "reason": "lower_reread",
            }
        ],
        "skipped": [
            {
                "hour": HOUR,
                "host": "",
                "model": "complete",
                "cost_basis": "list",
                "reason": "partial_over_complete",
            },
            {
                "hour": HOUR + 2 * 86400,
                "host": "",
                "model": "future",
                "cost_basis": "list",
                "reason": "out_of_range",
            },
            {
                "hour": HOUR - 401 * 86400,
                "host": "",
                "model": "old",
                "cost_basis": "list",
                "reason": "out_of_range",
            },
        ],
        "older_sections": [],
    }
    assert "remove" not in {r.model for r in service.hours_store.read(OWNER, HOUR, HOUR + 1)}


def test_v2_older_sections_keep_readings_but_apply_other_fields(service):
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [{"id": "day", "used_value": 10}],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 60,
                "balances": [{"id": "wallet", "remaining": 5, "unit": "USD"}],
            }
        ),
        now=NOW + 60,
    )
    outcome = service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 30,
                "display_name": "Arrived later",
                "windows": [{"id": "day", "used_value": 11}],
                "balances": [],
                "models": [{"id": "late-model"}],
                "activity": [{"hour": HOUR, "tokens": 7}],
            }
        ),
        now=NOW + 70,
    )
    assert outcome is not None
    assert outcome.model_dump() == {
        "applied": 1,
        "held": [],
        "skipped": [],
        "older_sections": ["balances"],
    }
    older = service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW - 1,
                "windows": [],
                "activity": [{"hour": HOUR, "tokens": 8}],
            }
        ),
        now=NOW + 71,
    )
    assert older.older_sections == ["windows"] and older.applied == 1
    tile = next(a for a in service.overview(OWNER, now=NOW + 71).accounts if a.id == "plan")
    assert tile.display_name == "Arrived later" and tile.models[0].id == "late-model"
    assert tile.windows[0].used_value == 11 and tile.read_at == NOW + 30
    assert tile.balances[0].remaining == 5 and tile.balance_read_at == NOW + 60
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 80,
                "status": "unavailable",
                "windows": [],
            }
        ),
        now=NOW + 80,
    )
    failed = service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 79,
                "windows": [],
            }
        ),
        now=NOW + 81,
    )
    assert failed.older_sections == ["windows"]


@pytest.mark.parametrize("source_type,mark", [("metered", "≥"), ("subscription", "~")])
def test_v2_missing_span_marker_counts_partial_until_replaced_or_removed(
    service, source_type, mark
):
    def push(entry):
        return service.report_account(
            OWNER,
            "plan",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "source_type": source_type,
                    "activity": [{"hour": HOUR, **entry}],
                }
            ),
            now=NOW,
        )

    push({"coverage": "partial"})
    item = next(a for a in service.activity(OWNER, now=NOW)["accounts"] if a["account"] == "plan")
    assert item["totals"]["partial_rows"] == 1
    assert item["totals"]["tokens"] is None and item["totals"]["requests"] is None
    assert item["mark"] == mark
    assert push({"coverage": "partial", "tokens": 9}).applied == 1
    assert service.hours_store.read(OWNER, HOUR, HOUR + 1)[0].total_tokens == 9
    assert push({"removed": True}).applied == 1
    assert service.hours_store.read(OWNER, HOUR, HOUR + 1) == []


@pytest.mark.asyncio
async def test_v2_http_outcome_and_marker_rejection(service):
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    observed = datetime.now(UTC).timestamp()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/plan"
        response = await client.put(
            path,
            json={
                "schema_version": 2,
                "observed_at": observed,
                "activity": [{"hour": HOUR, "tokens": 1}],
            },
        )
        assert response.status_code == 200
        assert response.json() == {"applied": 1, "held": [], "skipped": [], "older_sections": []}
        rejected = await client.put(
            path,
            json={
                "schema_version": 2,
                "observed_at": observed,
                "activity": [{"hour": HOUR, "model": "missing"}],
            },
        )
        assert rejected.status_code == 422
        assert (
            "activity[0]" in rejected.json()["detail"] and "partial" in rejected.json()["detail"]
        )
        legacy = await client.put(
            path,
            json={
                "observed_at": observed,
                "windows": [],
                "activity": [{"hour": HOUR, "tokens": 0}],
            },
        )
        assert legacy.status_code == 204 and legacy.content == b""


@pytest.mark.parametrize(
    "section,limit,entry",
    [
        ("windows", 16, {"id": "window", "used_value": 0}),
        ("balances", 16, {"id": "balance", "remaining": 0, "unit": "USD"}),
        ("activity", 500, {"hour": HOUR, "tokens": 0}),
        ("models", 128, {"id": "model"}),
    ],
)
async def test_v2_limits_name_section_and_leave_reading_unchanged(service, section, limit, entry):
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    observed = datetime.now(UTC).timestamp()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/plan"
        assert (
            await client.put(
                path,
                json={
                    "schema_version": 2,
                    "observed_at": observed,
                    "windows": [{"id": "kept", "used_value": 1}],
                },
            )
        ).status_code == 200
        entries = [
            dict(entry, id=f"entry-{i}") if "id" in entry else entry for i in range(limit + 1)
        ]
        rejected = await client.put(
            path, json={"schema_version": 2, "observed_at": observed, section: entries}
        )
        assert rejected.status_code == 422
        assert section in rejected.json()["detail"] and str(limit) in rejected.json()["detail"]
        tile = next(
            a for a in (await client.get("/v1/me/usage")).json()["accounts"] if a["id"] == "plan"
        )
        assert [window["id"] for window in tile["windows"]] == ["kept"]
        legacy = await client.put(
            path,
            json={
                "observed_at": observed,
                "windows": [{"id": f"window-{i}", "used_value": 0} for i in range(17)],
            },
        )
        assert legacy.status_code == 422 and legacy.json()["detail"] == "Invalid usage report"


@pytest.mark.parametrize("activity", [[], [{"hour": HOUR, "cost_basis": "billed", "cost_usd": 3}]])
def test_v2_only_hostless_figures_take_over_all_linked_native_rows(service, activity):
    service.hours_store.add_turn(
        OWNER, "native:codex", HOUR, "m", "native-host", "metered", True, 10, 0, 0, 2, 12, 1
    )
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "codex",
                "activity": activity,
            }
        ),
        now=NOW,
    )
    amounts = next(
        a for a in service.activity(OWNER, now=NOW)["accounts"] if a["account"] == "plan"
    )
    assert amounts["totals"]["counted_cost_usd"] == (3 if activity else 1)


@pytest.mark.parametrize(
    "entry,expected",
    [
        ({"host": "host-1", "tokens": 10}, 12),
        ({"host": "host-1", "coverage": "partial"}, 3),
        ({"host": "gateway-a", "tokens": 10}, 13),
    ],
)
def test_v2_native_takeover_matches_host_and_hour(service, entry, expected):
    for host, hour in [("host-1", HOUR - 3600), ("host-2", HOUR - 3600), ("host-1", HOUR)]:
        service.hours_store.add_turn(
            OWNER, "native:claude", hour, "m", host, "subscription", True, 1, 0, 0, 0, 1, 1
        )
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            product="claude",
            activity=[ActivityEntryV2(hour=HOUR - 3600, **entry)],
        ),
        now=NOW,
    )
    item = service.activity(OWNER, account="plan", now=NOW)["accounts"][0]
    assert item["totals"]["counted_cost_usd"] == 0
    if "tokens" in entry:
        assert item["totals"]["tokens"] == expected
    assert {h["host_id"]: h["cost_usd"] for h in item["hosts"] if h["cost_usd"] is not None} == {
        "host-1": 1 if entry.get("tokens") and entry["host"] == "host-1" else 2,
        "host-2": 1,
    }


def test_hostless_takeover_outside_range_reverts_after_removal(service):
    for host in ("host-1", "host-2"):
        service.hours_store.add_turn(
            OWNER, "native:claude", HOUR, "m", host, "metered", True, 1, 0, 0, 0, 1, 1
        )

    def push(entries):
        service.report_account(
            OWNER,
            "plan",
            UsageReportV2(schema_version=2, observed_at=NOW, product="claude", activity=entries),
            now=NOW,
        )

    old = HOUR - 90 * 86400
    push(
        [ActivityEntryV2(hour=old, tokens=0), ActivityEntryV2(hour=HOUR, host="host-1", tokens=10)]
    )
    assert service.hours_store.read(OWNER, HOUR - 3 * 86400, HOUR + 1)[0].host_id == "host-1"
    for range_key in ("today", "h24", "d7"):
        item = service.activity(OWNER, account="plan", range_key=range_key, now=NOW)["accounts"][0]
        assert item["totals"]["cost_usd"] is None
        assert item["totals"]["tokens"] == 10
    push([ActivityEntryV2(hour=old, removed=True)])
    item = service.activity(OWNER, account="plan", now=NOW)["accounts"][0]
    assert item["totals"]["cost_usd"] == 1
    assert item["totals"]["tokens"] == 11


@pytest.mark.parametrize("activity", [[], [{"hour": HOUR, "tokens": 0}]])
def test_v1_keeps_account_wide_native_takeover(service, activity):
    for host in ("host-1", "host-2"):
        service.hours_store.add_turn(
            OWNER, "native:codex", HOUR, "m", host, "metered", True, 1, 0, 0, 0, 1, 1
        )
    report(service, "plan", product="codex", activity=activity)
    item = service.activity(OWNER, account="plan", now=NOW)["accounts"][0]
    assert item["totals"]["cost_usd"] is None


def test_v1_empty_activity_keeps_takeover_after_v2_metadata_and_restart(service, db_uri):
    for host in ("host-1", "host-2"):
        service.hours_store.add_turn(
            OWNER, "native:codex", HOUR, "m", host, "metered", True, 1, 0, 0, 0, 1, 1
        )
    report(service, "plan", product="codex", activity=[])
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2(schema_version=2, observed_at=NOW + 1, display_name="Upgraded"),
        now=NOW + 1,
    )
    item = service.activity(OWNER, account="plan", now=NOW + 1)["accounts"][0]
    assert item["totals"]["cost_usd"] is None
    service.flush()
    restored = AgentQuotaService(
        service.conversations,
        None,
        service.preferences,
        None,
        None,
        UsageSnapshotStore(db_uri),
        hours_store=service.hours_store,
    )
    item = restored.activity(OWNER, account="plan", now=NOW + 1)["accounts"][0]
    assert item["totals"]["cost_usd"] is None
    restored.report_account(
        OWNER,
        "plan",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 2,
            activity=[ActivityEntryV2(hour=HOUR, host="host-1", tokens=10)],
        ),
        now=NOW + 2,
    )
    item = restored.activity(OWNER, account="plan", now=NOW + 2)["accounts"][0]
    assert item["totals"]["cost_usd"] == 1
    assert item["totals"]["tokens"] == 11


@pytest.mark.parametrize("writer", ["report", "import", "otlp"])
@pytest.mark.parametrize("host", ["host", ""])
def test_native_coverage_requires_non_otlp_figures(writer, host):
    source = row()
    marker = row(
        account_id="plan",
        host_id=host,
        priced=False,
        cost_usd=0,
        input_tokens=None,
        cached_tokens=None,
        cache_write_tokens=None,
        output_tokens=None,
        total_tokens=None,
        coverage="partial",
    )
    accounts = {
        "plan": {
            "product": "pi",
            "has_activity": True,
            "activity_writer": writer,
            "report": {"schema_version": 2},
        }
    }
    assert attributed_rows([source, marker], accounts, {})["plan"] == [source, marker]
    for figure in (
        "input_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "requests",
        "failed",
        "priced",
    ):
        evidence = replace(marker, **{figure: True if figure == "priced" else 0})
        result = attributed_rows(
            [source, evidence], accounts, {}, hostless={"plan"} if not host else set()
        )
        assert result["plan"] == ([source, evidence] if writer == "otlp" else [evidence])


def test_v2_activity_applies_even_when_reading_failed(service):
    outcome = service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "status": "unavailable",
                "activity": [{"hour": HOUR, "tokens": 3}],
            }
        ),
        now=NOW,
    )
    assert outcome.applied == 1 and outcome.held == [] and outcome.skipped == []
    assert service.hours_store.read(OWNER, HOUR, HOUR + 1)[0].total_tokens == 3


def test_v1_still_drops_whole_report_after_a_newer_v2_metadata_report(service):
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [{"id": "kept", "used_value": 1}],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 60,
                "display_name": "Newest",
            }
        ),
        now=NOW + 60,
    )
    legacy = service.report_account(
        OWNER,
        "plan",
        UsageReport.model_validate(
            {
                "observed_at": NOW + 30,
                "windows": [],
                "display_name": "Old",
                "activity": [{"hour": HOUR, "tokens": 100}],
            }
        ),
        now=NOW + 70,
    )
    assert legacy is None
    tile = next(a for a in service.overview(OWNER, now=NOW + 70).accounts if a.id == "plan")
    assert tile.display_name == "Newest" and tile.windows[0].id == "kept"
    assert service.hours_store.read(OWNER, HOUR, HOUR + 1) == []


def test_v1_figureless_activity_survives_v2_metadata_upgrade_and_restart(service):
    legacy = service.report_account(
        OWNER,
        "plan",
        UsageReport.model_validate(
            {
                "observed_at": NOW,
                "windows": [{"id": "kept", "used_value": 1}],
                "activity": [{"hour": HOUR}],
            }
        ),
        now=NOW,
    )
    assert legacy is None
    before = service.hours_store.read(OWNER, HOUR, HOUR + 1)
    assert before[0].total_tokens == 0
    upgraded = service.report_account(
        OWNER,
        "plan",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 1,
                "display_name": "Upgraded",
            }
        ),
        now=NOW + 1,
    )
    assert upgraded.model_dump() == {"applied": 0, "held": [], "skipped": [], "older_sections": []}
    assert service.hours_store.read(OWNER, HOUR, HOUR + 1) == before
    service.flush(force=True)
    restored = AgentQuotaService(
        service.conversations,
        None,
        service.preferences,
        None,
        None,
        service.snapshot_store,
        hours_store=service.hours_store,
    )
    tile = next(a for a in restored.overview(OWNER, now=NOW + 1).accounts if a.id == "plan")
    assert tile.display_name == "Upgraded" and tile.windows[0].id == "kept"
    assert tile.read_at == NOW


@pytest.fixture
def service(db_uri, monkeypatch):
    monkeypatch.setattr("omnigent.stores.usage_hours_store.now_epoch", lambda: int(NOW))
    return AgentQuotaService(
        SqlAlchemyConversationStore(db_uri),
        None,
        SqlAlchemyUserPreferencesStore(db_uri),
        None,
        None,
        UsageSnapshotStore(db_uri),
        hours_store=UsageHoursStore(db_uri),
    )


def report(service, account="gateway", owner=OWNER, **changes):
    service.report_account(
        owner,
        account,
        UsageReport.model_validate(
            {
                "observed_at": NOW,
                "windows": [],
                **changes,
            }
        ),
        now=NOW,
    )


@pytest.mark.parametrize("key,days", [("today", 0), ("d7", 6), ("d30", 29), ("d90", 89)])
def test_calendar_ranges_start_at_local_midnight(key, days):
    current, previous = range_spans(key, NOW, ZoneInfo("UTC"))
    assert current.requested_from == datetime(2026, 11, 5, tzinfo=UTC).timestamp() - days * 86400
    assert not current.approx
    if key == "today":
        assert previous.until == NOW - 86400
    else:
        assert previous.until == current.counted_from


def test_cutoff_reset_custom_and_half_hour_zone():
    span, previous = range_spans("h24", NOW, ZoneInfo("UTC"))
    assert span.requested_from == NOW - 86400
    assert span.counted_from == HOUR - 86400
    assert previous.until == span.counted_from
    assert previous.counted_from == span.counted_from - 25 * 3600
    assert span.approx
    period = UsagePeriodView(start=HOUR - 7200 + 2400, days=7)
    span, previous = range_spans("period", NOW, ZoneInfo("UTC"), period=period)
    assert span.counted_from == HOUR - 7200
    assert previous.until == HOUR - 7200
    half, _ = range_spans("today", NOW, ZoneInfo("Asia/Kolkata"))
    assert half.approx and half.requested_from - half.counted_from == 1800
    custom, _ = range_spans(
        "custom", NOW, ZoneInfo("UTC"), from_date=date(2026, 11, 3), to_date=date(2026, 11, 4)
    )
    assert custom.until == datetime(2026, 11, 5, tzinfo=UTC).timestamp()


def test_dst_day_and_local_clock_previous():
    zone = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 23, tzinfo=zone).timestamp()
    span, previous = range_spans("today", now, zone)
    assert span.until - span.counted_from == 24 * 3600
    assert datetime.fromtimestamp(previous.until, zone).hour == 23
    assert previous.until - previous.counted_from == 23 * 3600


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"from_date": date(2026, 11, 6), "to_date": date(2026, 11, 6)},
        {"from_date": date(2026, 11, 5), "to_date": date(2026, 11, 4)},
    ],
)
def test_custom_rejects_invalid_pairs(changes):
    with pytest.raises(ValueError):
        range_spans("custom", NOW, ZoneInfo("UTC"), **changes)


@pytest.mark.parametrize("first,second", [("a", "b"), ("b", "a"), ("z", "b")])
def test_shared_product_never_assigns_unmetered_hours_by_sort_order(first, second):
    accounts = {first: {"product": "codex"}, second: {"product": "codex"}, "empty": {}}
    one = row(account_id=first, total_tokens=12, cost_usd=0.12, hour_utc=HOUR - 86400)
    two = row(account_id=second, total_tokens=11, cost_usd=0.11, host_id="west")
    native = row(account_id="native:codex", total_tokens=27, cost_usd=0.27)
    rows = [one, two, native]
    for defaults in ({}, {"codex": "native:codex"}):
        generic = defaults.get("codex", "codex")
        assert attributed_rows(rows, accounts, {}, native_defaults=defaults) == {
            first: [one],
            second: [two],
            generic: [native],
        }
    _, models, _ = AgentQuotaService._usage_cohort({"codex"}, accounts, {}, {})
    assert models["codex"] == (True, set())
    _, models, _ = AgentQuotaService._usage_cohort({first, second}, accounts, {}, {})
    assert "codex" not in models
    meter = {("codex", native.model): {first}}
    assert attributed_rows(rows, accounts, meter)[first] == [one, native]
    zero = replace(native, account_id=first, total_tokens=0, cost_usd=0)
    assert attributed_rows([zero, native], accounts, meter) == {first: [zero]}
    assert attributed_rows([zero, native], accounts, {}) == {first: [zero], "codex": [native]}


def test_shared_product_keeps_generic_hours_when_plain_id_has_quota(service):
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"official": "codex"}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    for account, tokens in [("codex", 12), ("other", 11)]:
        service.report_account(
            OWNER,
            account,
            UsageReportV2(
                schema_version=2,
                observed_at=NOW,
                product="codex",
                activity=[
                    ActivityEntryV2(hour=HOUR, host="east", tokens=tokens, cost_usd=tokens / 100)
                ],
            ),
            now=NOW,
        )
    service.hours_store.add_turn(
        OWNER, "native:codex", HOUR, "m", "east", "metered", True, 27, 0, 0, 0, 27, 0.27
    )
    views = {a.id: a for a in service.overview(OWNER, now=NOW).accounts}
    assert views["native:codex"].kind == "native" and not views["native:codex"].windows
    for account, tokens in [("codex", 12), ("other", 11), ("native:codex", 27)]:
        result = service.activity(OWNER, account=account, now=NOW)["accounts"]
        assert len(result) == 1 and result[0]["account"] == account
        assert result[0]["totals"]["tokens"] == tokens
        assert result[0]["totals"]["counted_cost_usd"] == tokens / 100
    assert service.archive_account(OWNER, "other", now=NOW + 1)
    visible = {a.id for a in service.overview(OWNER, now=NOW + 1).accounts}
    assert "other" not in visible and "native:codex" in visible
    generic = service.activity(OWNER, account="native:codex", now=NOW + 1)["accounts"]
    assert generic[0]["totals"]["tokens"] == 27
    assert generic[0]["totals"]["counted_cost_usd"] == 0.27


def test_non_usage_pool_relation_keeps_native_ambiguity_across_reads(service, db_uri):
    service.pool_store = UsagePoolStore(db_uri)
    service.report_account(
        OWNER,
        "codex-main",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20,
                        "window_minutes": 10080,
                        "resets_at": NOW + 600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "codex-cost",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "codex",
                "pool_relation": {
                    "parent_account_id": "codex-main",
                    "pool_id": "source:codex",
                    "channel": "list_cost",
                    "effective_from_hour": HOUR,
                },
            }
        ),
        now=NOW,
    )
    service.hours_store.add_turn(
        OWNER, "native:codex", HOUR, "m", "host", "metered", True, 27, 0, 0, 0, 27, 0.27
    )
    views = {item.id: item for item in service.overview(OWNER, now=NOW).accounts}
    assert views["codex"].kind == "native"
    activity = {
        item["account"]: item["totals"]["tokens"]
        for item in service.activity(OWNER, now=NOW)["accounts"]
        if item["totals"]["tokens"]
    }
    assert activity == {"codex": 27}
    analysis = service.analysis(OWNER, now=NOW)
    analysis_tokens = {row.account_id: row.tokens for row in analysis.rows if row.tokens}
    assert analysis_tokens == {"codex": 27}


def test_compact_label_is_scoped_and_survives_partial_reports(service, db_uri):
    def update(account, offset, **fields):
        service.report_account(
            OWNER,
            account,
            UsageReportV2.model_validate(
                {"schema_version": 2, "observed_at": NOW + offset, **fields}
            ),
            now=NOW + 10,
        )

    def views():
        return {a.id: a for a in service.overview(OWNER, now=NOW + 10).accounts}

    update("first", 0, display_name="Example one", compact_label=" EX·A ")
    quiet = views()["first"]
    assert quiet.compact_label == "EX·A" and quiet.display_name == "Example one"
    assert quiet.read_at is None and quiet.last_activity_at is None and not quiet.windows
    service.report_account(
        "another",
        "first",
        UsageReportV2(schema_version=2, observed_at=NOW, compact_label="Other"),
        now=NOW,
    )
    other = next(a for a in service.overview("another", now=NOW).accounts if a.id == "first")
    assert other.compact_label == "Other" and views()["first"].compact_label == "EX·A"
    update("first", 2, windows=[{"id": "week", "used_value": 0}])
    update("first", 1, compact_label=None)
    update("first", 3, display_name="Updated")
    tile = views()["first"]
    assert tile.compact_label == "EX·A" and tile.display_name == "Updated"
    assert tile.read_at == NOW + 2 and tile.windows[0].used_value == 0
    update("second", 4, display_name="Example two", compact_label="ex·a")
    assert all(views()[key].compact_label is None for key in ("first", "second"))
    update("second", 5, compact_label="   ")
    assert views()["second"].compact_label is None and views()["first"].compact_label == "EX·A"
    update("second", 6, compact_label="Updated")
    assert views()["second"].compact_label is None
    update("second", 7, compact_label="EX·B")
    update("second", 8, compact_label=None)
    update("second", 7, compact_label="EX·B")
    assert views()["second"].compact_label is None
    service.flush(force=True)
    restored = AgentQuotaService(
        SqlAlchemyConversationStore(db_uri), None, None, None, None, UsageSnapshotStore(db_uri)
    )
    labels = {a.id: a.compact_label for a in restored.overview(OWNER, now=NOW + 10).accounts}
    assert labels["first"] == "EX·A" and labels["second"] is None
    assert labels["codex"] is None
    service.report_account(
        OWNER, "first", UsageReport(observed_at=NOW + 11, windows=[]), now=NOW + 11
    )
    assert views()["first"].compact_label == "EX·A"


def test_quiet_metadata_is_owner_scoped_without_a_reading(service):
    service.report_account(
        OWNER,
        "quiet",
        UsageReportV2(schema_version=2, observed_at=NOW, display_name="Quiet"),
        now=NOW,
    )
    tile = next(a for a in service.overview(OWNER, now=NOW).accounts if a.id == "quiet")
    assert tile.display_name == "Quiet"
    assert not tile.windows and tile.read_at is None and tile.last_activity_at is None
    assert all(a.id != "quiet" for a in service.overview("another", now=NOW).accounts)


def test_attribution_requires_all_links_to_agree_and_own_activity_wins():
    accounts = {"kimi-code": {}, "linked": {"product": "pi"}}
    source = row()
    assert attributed_rows([source], accounts, {}) == {"linked": [source]}
    meters = {("pi", "kimi"): {"kimi-code"}}
    assert attributed_rows([source], accounts, meters) == {"kimi-code": [source]}
    for conflict in [{"kimi-code", None}, {"kimi-code", "linked"}]:
        assert attributed_rows([source], accounts, {("pi", "kimi"): conflict}) == {"pi": [source]}
    accounts["kimi-code"]["has_activity"] = True
    assert attributed_rows([source], accounts, meters) == {}


@pytest.mark.asyncio
async def test_real_choice_links_attribute_once_and_keep_conflicting_hours_whole(
    client, app, db_uri, monkeypatch
):
    monkeypatch.setattr("omnigent.stores.usage_hours_store.now_epoch", lambda: int(NOW))
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "pi"}}
    )
    service = app.state.agent_quota_service
    service.preferences = SqlAlchemyUserPreferencesStore(db_uri)
    owner = "local"
    report(service, "linked", owner=owner, product="pi")
    report(service, "kimi-code", owner=owner)
    link = {"agent": agent["id"], "model": "kimi", "meter": "kimi-code"}
    settings = {
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [{"id": "kimi", "name": "Kimi", "links": [link]}],
        "hosts": {"host": {"work": [[{"links": [dict(link)]}]]}},
    }

    def save_choice():
        service.preferences.replace_session_choice(
            owner, settings, service.preferences.session_choice(owner)["revision"]
        )

    save_choice()
    service.hours_store.add_turn(
        owner, "native:pi", HOUR, "kimi", "host", "metered", True, 80, 0, 0, 20, 100, 1
    )
    amounts = {item["account"]: item for item in service.activity(owner, now=NOW)["accounts"]}
    assert amounts["kimi-code"]["totals"]["cost_usd"] == 1
    assert amounts["linked"]["totals"]["cost_usd"] is None
    assert "pi" not in amounts
    settings["hosts"]["host"]["work"][0][0]["links"][0]["meter"] = None
    save_choice()
    amounts = {item["account"]: item for item in service.activity(owner, now=NOW)["accounts"]}
    assert amounts["pi"]["totals"]["cost_usd"] == 1
    assert amounts["kimi-code"]["totals"]["cost_usd"] is None
    settings["hosts"]["host"]["work"][0][0]["links"][0]["meter"] = "kimi-code"
    save_choice()
    report(service, "kimi-code", owner=owner, activity=[])
    report(service, "kimi-code", owner=owner, observed_at=NOW + 1)
    amounts = service.activity(owner, now=NOW + 1)["accounts"]
    assert all(item["totals"]["cost_usd"] is None for item in amounts)


def test_marks_coverage_and_hour_boundaries():
    span = Span.starting(HOUR - 3600 + 30, NOW)
    rows = [row(), row(total_tokens=0, cost_usd=3), row(priced=False, cost_usd=0)]
    value = summarize(rows, span, ZoneInfo("UTC"))
    assert value["totals"]["cost_usd"] == 4
    assert value["totals"]["tokens"] == 200
    assert value["totals"]["per_million"] == 10000
    assert value["totals"]["cost_coverage_pct"] == 25
    assert value["totals"]["covered_tokens"] == 100
    assert value["totals"]["covered_cost_usd"] == 1
    assert value["mark"] == "≥"
    assert summarize([row(basis="subscription")], span, ZoneInfo("UTC"))["mark"] == "~"
    assert summarize([row()], span, ZoneInfo("UTC"))["mark"] == "≈"


def test_metered_projection_keeps_coverage_and_estimates_separate():
    rows = [
        row(total_tokens=1000, cost_usd=2),
        row(basis="subscription", total_tokens=9000, cost_usd=90),
        row(total_tokens=0, cost_usd=3),
        row(total_tokens=500, cost_usd=0, priced=False),
    ]
    result = summarize(rows, Span.starting(HOUR, NOW), ZoneInfo("UTC"))
    assert result["mark"] == "~"
    assert result["totals"]["cost_usd"] == 95
    metered = result["totals"]["metered"]
    assert metered["cost_usd"] == 5
    assert metered["covered_cost_usd"] == 2
    assert metered["covered_tokens"] == 1000
    assert metered["per_million"] == 2000
    assert metered["cost_coverage_pct"] == 40
    assert metered["tokens"] == 1500
    assert metered["unpriced"] == 1
    assert result["series"][0]["metered"] == metered


@pytest.mark.parametrize("failed,level", [(1, "notice"), (4, "serious"), (10, "down"), (0, None)])
def test_error_thresholds_and_expiry(failed, level):
    rows = [row(requests=20, failed=failed)]
    mark = error_mark(rows, NOW, True, MarkSettings())
    assert (mark["level"] if mark else None) == level
    assert error_mark(rows, NOW, False, MarkSettings()) is None
    assert error_mark(rows, HOUR + 7200, True, MarkSettings()) is None
    assert error_mark([row(requests=19, failed=10)], NOW, True, MarkSettings()) is None
    assert error_mark([row()], NOW, True, MarkSettings()) is None


def test_board_marks_fold_once_and_selection_skips_them(service, monkeypatch):
    windows = [
        {
            "id": "7d",
            "kind": "weekly",
            "percent_used": 10,
            "window_minutes": 10080,
            "resets_at": NOW + 86400,
        }
    ]
    activity = [{"hour": HOUR, "model": "m", "requests": 20, "failed": 4, "tokens": 100}]
    report(service, windows=windows, activity=activity)
    calls = {"overview": 0, "activity": 0}
    for name in calls:
        original = getattr(service, name)

        def counted(*args, _name=name, _original=original, **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(service, name, counted)

    tile = next(a for a in service.overview(OWNER, now=NOW).accounts if a.id == "gateway")
    assert tile.mark is not None and tile.mark["level"] == "serious"
    assert calls == {"overview": 1, "activity": 1}

    calls.update(overview=0, activity=0)
    service.pool_readings(QuotaContext(OWNER, None), now=NOW)
    assert calls == {"overview": 1, "activity": 0}


def test_report_replaces_activity_keeps_ownership_and_reports_issues(service):
    activity = [
        {
            "hour": HOUR,
            "model": "m",
            "requests": 20,
            "failed": 4,
            "reasons": {"timeout": 4},
            "tokens": 100,
            "cost_usd": 2,
        }
    ]
    report(service, activity=activity)
    activity[0]["cost_usd"] = 3
    report(service, activity=activity)
    report(service, owner="other@example.test", activity=[{**activity[0], "cost_usd": 99}])
    item = next(item for item in service.activity(OWNER, account="gateway", now=NOW)["accounts"])
    assert item["totals"]["cost_usd"] == 3
    assert item["totals"]["requests"] == 20
    assert item["error_mark"]["level"] == "serious"
    issues = service.issues(OWNER, now=NOW, include_models=True)
    assert issues["failures"][0]["reasons"] == {"timeout": 4}
    assert service.usage_issues(OWNER, now=NOW)[0]["what"] == "failures"
    assert service.usage_issues(OWNER, now=HOUR + 7200)[0]["what"] == "silent"
    service.flush(now=NOW, force=True)
    restored = AgentQuotaService(
        service.conversations,
        None,
        service.preferences,
        None,
        None,
        service.snapshot_store,
        hours_store=service.hours_store,
    )
    assert (
        restored.activity(OWNER, now=NOW, account="gateway")["accounts"][0]["totals"]["cost_usd"]
        == 3
    )


def test_unavailable_and_rejected_source_log_is_bounded_and_resolved(service):
    report(service)
    report(service, observed_at=NOW + 1, status="unavailable")
    assert service.usage_issues(OWNER, now=NOW + 2)[0]["what"] == "read_failed"
    for index in range(201):
        service.note_rejected(OWNER, "gateway", now=NOW + 2 + index)
    sources = service.issues(OWNER, now=NOW + 300)["source_reports"]
    assert len(sources) == 200
    assert all(source["kind"] == "rejected" for source in sources)
    report(service, observed_at=NOW + 400)
    assert service.usage_issues(OWNER, now=NOW + 401) == []


def test_silent_source_follows_the_requested_custom_range(service):
    read_at = NOW - 86400
    report(service, observed_at=read_at)
    past = service.issues(
        OWNER,
        now=NOW,
        range_key="custom",
        from_date=date(2026, 10, 29),
        to_date=date(2026, 10, 29),
    )
    assert past["source_reports"] == []
    reported_day = service.issues(
        OWNER,
        now=NOW,
        range_key="custom",
        from_date=date(2026, 11, 4),
        to_date=date(2026, 11, 4),
    )
    assert reported_day["source_reports"] == [
        {"account": "gateway", "kind": "silent", "at": read_at}
    ]


@pytest.mark.parametrize("range_key", ["d7", "custom"])
def test_current_silence_older_than_the_range_remains_visible(service, range_key):
    read_at = datetime(2026, 10, 28, 12, 40, tzinfo=UTC).timestamp()
    report(service, observed_at=read_at)
    options = (
        {"from_date": date(2026, 11, 5), "to_date": date(2026, 11, 5)}
        if range_key == "custom"
        else {}
    )
    current = service.issues(OWNER, now=NOW, range_key=range_key, **options)
    assert current["source_reports"] == [{"account": "gateway", "kind": "silent", "at": read_at}]
    assert service.usage_issues(OWNER, now=NOW) == [
        {"account": "gateway", "level": "notice", "what": "silent", "last_at": read_at}
    ]


def test_store_failure_keeps_readings_and_advisory_payload_available(service, monkeypatch):
    report(service, product="codex")
    conversation = service.conversations.create_conversation()

    def failed(*args, **kwargs):
        raise RuntimeError("unavailable test store")

    monkeypatch.setattr(service.hours_store, "read", failed)
    assert service.overview(OWNER, now=NOW).accounts
    assert "usage_issues" not in service.payload(conversation, requester_id="local")


def test_future_old_rows_are_dropped_and_hours_are_normalized(service):
    report(
        service,
        activity=[
            {"hour": HOUR + 1, "tokens": 100},
            {"hour": int(NOW) + 1, "tokens": 200},
            {"hour": HOUR - 401 * 86400, "tokens": 300},
        ],
    )
    value = service.activity(OWNER, account="gateway", range_key="h24", now=NOW)["accounts"][0]
    assert value["totals"]["tokens"] == 100
    assert value["series"][0]["at"] == HOUR


@pytest.mark.asyncio
async def test_authenticated_routes_isolate_amounts_and_open_issues(request, db_uri, monkeypatch):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    _make_user(db_uri, OWNER, is_admin=False)
    _make_user(db_uri, "other@example.test", is_admin=False)
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW)
    monkeypatch.setattr("omnigent.stores.usage_hours_store.now_epoch", lambda: int(NOW))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        body = {
            "observed_at": NOW,
            "windows": [],
            "activity": [
                {"hour": HOUR, "model": "unpriced", "tokens": 100},
            ],
        }
        pushed = await client.put(
            "/v1/me/usage/accounts/gateway", json=body, headers=_headers(OWNER)
        )
        assert pushed.status_code == 204
        for path in ("/v1/me/usage/activity", "/v1/me/usage/issues"):
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=_headers(OWNER))).status_code == 200
        mine = await client.get("/v1/me/usage/activity", headers=_headers(OWNER))
        assert (
            next(item for item in mine.json()["accounts"] if item["account"] == "gateway")[
                "totals"
            ]["tokens"]
            == 100
        )
        other = await client.get("/v1/me/usage/activity", headers=_headers("other@example.test"))
        assert all(item["account"] != "gateway" for item in other.json()["accounts"])
        issues = await client.get("/v1/me/usage/issues", headers=_headers(OWNER))
        assert issues.json()["unpriced_models"][0]["model"] == "unpriced"
        other_issues = await client.get(
            "/v1/me/usage/issues", headers=_headers("other@example.test")
        )
        assert other_issues.json() == {"failures": [], "unpriced_models": [], "source_reports": []}
        root = service.conversations.create_conversation()
        service.permissions.grant(OWNER, root.id, 4)
        service.permissions.grant("other@example.test", root.id, 1)
        quota = await client.get(f"/v1/sessions/{root.id}/agent-quota", headers=_headers(OWNER))
        assert quota.json()["usage_issues"][0]["what"] == "unpriced"
        shared_quota = await client.get(
            f"/v1/sessions/{root.id}/agent-quota", headers=_headers("other@example.test")
        )
        assert shared_quota.status_code == 200
        assert "usage_issues" not in shared_quota.json()
        service.usage_enabled = False
        quota = await client.get(f"/v1/sessions/{root.id}/agent-quota", headers=_headers(OWNER))
        assert "usage_issues" not in quota.json()


@pytest.mark.asyncio
async def test_routes_validate_dates_zones_scope_and_deployment_gate(service, monkeypatch):
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW)
    report(service, owner="local", activity=[{"hour": HOUR, "tokens": 100, "cost_usd": 1}])
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/me/usage/activity", params={"account": "gateway"})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        assert response.json()["accounts"][0]["totals"]["cost_usd"] == 1
        for params in [
            {"tz": "unknown"},
            {"range": "wrong"},
            {"range": "custom"},
            {"range": "custom", "from": "2026-11-06", "to": "2026-11-06"},
        ]:
            assert (await client.get("/v1/me/usage/activity", params=params)).status_code == 422
        assert (await client.get("/v1/me/usage/issues")).status_code == 200
        service.usage_enabled = False
        assert (await client.get("/v1/me/usage/activity")).status_code == 404
        assert (await client.get("/v1/me/usage/issues")).status_code == 404


def test_ten_reads_without_reports_keep_cost_receipt_time(service):
    report(service)
    service.hours_store.replace_rows(OWNER, "gateway", [ActivityEntryV2(hour=HOUR, tokens=100)])
    readings = [service.activity(OWNER, now=NOW + delta)["accounts"] for delta in range(10)]
    assert all(accounts for accounts in readings)
    stamps = [
        next(item for item in accounts if item["account"] == "gateway")["totals"]["last_at"]
        for accounts in readings
    ]
    assert stamps == [int(NOW)] * 10


@pytest.mark.asyncio
async def test_activity_chart_is_optional_and_projects_both_units(service, monkeypatch):
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW)
    service.report_account(
        "local",
        "gateway",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            windows=[
                {
                    "id": "week",
                    "kind": "weekly",
                    "window_minutes": 10080,
                    "resets_at": HOUR + 6 * 86400,
                    "percent_used": 10,
                }
            ],
            activity=[
                ActivityEntryV2(hour=HOUR - 3600, model="m", tokens=20, cost_usd=1.25),
                ActivityEntryV2(hour=HOUR, model="m", tokens=30),
                ActivityEntryV2(hour=HOUR - 86400, model="m", tokens=40, cost_usd=2),
            ],
        ),
        now=NOW,
    )
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        read = {"account": "gateway", "range": "today"}
        plain = await client.get("/v1/me/usage/activity", params=read)
        projected = await client.get("/v1/me/usage/activity", params={**read, "chart": "true"})
        period = await client.get(
            "/v1/me/usage/activity", params={**read, "range": "period", "chart": "true"}
        )
        unscoped = await client.get("/v1/me/usage/activity", params={"chart": "true"})
    assert plain.status_code == projected.status_code == 200
    item = projected.json()["accounts"][0]
    chart = item.pop("chart")
    assert item == plain.json()["accounts"][0]
    assert chart["bucket_unit"] == "hour"
    assert chart["mark"] == "≥"
    assert chart["money"][-1] == {"at": HOUR, "now": 1.25, "previous": 2, "bucket": None}
    assert chart["tokens"][-1] == {"at": HOUR, "now": 50, "previous": 40, "bucket": 30}
    assert unscoped.status_code == 422
    assert period.status_code == 200
    own_period = period.json()["accounts"][0]
    assert own_period["span"]["requested_from"] == HOUR - 86400
    assert own_period["chart"]["bucket_unit"] == "day"
    assert own_period["chart"]["tokens"][-1]["now"] == 90
    assert item["hosts"][0]["share_pct"] == 100
    schema = app.openapi()
    issues = schema["paths"]["/v1/me/usage/issues"]["get"]
    assert issues["operationId"] == "read_activity_v1_me_usage_issues_get"
    assert "chart" not in {parameter["name"] for parameter in issues["parameters"]}
    assert (
        schema["paths"]["/v1/me/usage/activity"]["get"]["responses"]["200"]["content"][
            "application/json"
        ]["schema"]["$ref"]
        == "#/components/schemas/UsageActivityView"
    )


@pytest.mark.asyncio
async def test_board_activity_returns_selected_totals_and_host_shares(service, monkeypatch):
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW)
    east, west = "east", "west"
    first = [
        ActivityEntryV2(
            hour=HOUR - 3600,
            model="model-a",
            host=east,
            tokens=1_000_000,
            cost_usd=4,
            requests=10,
            failed=1,
        ),
        ActivityEntryV2(hour=HOUR, host=east, tokens=0, cost_usd=6, coverage="partial"),
        ActivityEntryV2(hour=HOUR - 86400, host=east, tokens=400, cost_usd=1),
    ]
    second = [
        ActivityEntryV2(
            hour=HOUR,
            model="model-a",
            host=east,
            tokens=1_000_000,
            cost_usd=0,
            requests=30,
            failed=3,
        ),
        ActivityEntryV2(
            hour=HOUR,
            model="model-b",
            host=west,
            tokens=1_000_000,
            cost_usd=90,
            cost_basis="list",
            requests=10,
            failed=0,
        ),
        ActivityEntryV2(hour=HOUR - 86400, host=west, tokens=300, cost_usd=2),
    ]
    excluded = [ActivityEntryV2(hour=HOUR, host=east, tokens=20_000_000, cost_usd=99)]
    for owner, key, rows in [
        ("local", "first", first),
        ("local", "second", second),
        ("local", "hidden", excluded),
        ("another-owner", "foreign", excluded),
    ]:
        service.report_account(
            owner, key, UsageReportV2(schema_version=2, observed_at=NOW, activity=rows), now=NOW
        )
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        params = {"range": "today", "board_account": ["first", "second", "foreign"]}
        response = await client.get("/v1/me/usage/activity", params={**params, "chart": "true"})
        assert response.status_code == 200
        conflict = await client.get("/v1/me/usage/activity", params={**params, "account": "first"})
        assert conflict.status_code == 422
        own = await client.get(
            "/v1/me/usage/activity", params={"range": "today", "account": "first"}
        )
        assert own.status_code == 200
    result = response.json()
    assert {item["account"] for item in result["accounts"]} == {"first", "second"}
    board = result["board"]
    assert board["totals"]["tokens"] == 3_000_000
    assert board["totals"]["cost_usd"] == 100
    assert board["totals"]["failure_pct"] == 8
    metered = board["totals"]["metered"]
    assert metered["cost_usd"] == 10
    assert metered["tokens"] == 2_000_000
    assert metered["covered_cost_usd"] == 4
    assert metered["per_million"] == 2
    assert metered["cost_coverage_pct"] == 40
    assert metered["partial_rows"] == 1
    assert (metered["requests"], metered["failed"], metered["failure_pct"]) == (40, 4, 10)
    assert {host["host_id"]: (host["tokens"], host["share_pct"]) for host in board["hosts"]} == {
        east: (2_000_000, 67),
        west: (1_000_000, 33),
    }
    assert board["chart"]["money"][-1]["now"] == 10
    assert board["chart"]["money"][-1]["previous"] == 3
    assert board["chart"]["tokens"][-1]["now"] == 3_000_000
    assert board["chart"]["tokens"][-1]["previous"] == 700
    host = own.json()["accounts"][0]["hosts"][0]
    assert (host["tokens"], host["share_pct"]) == (1_000_000, 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("unset_meter", [False, True], ids=["no-link", "unset-meter"])
async def test_pool_spend_uses_visible_accounts_and_four_local_windows(
    service, db_uri, monkeypatch, unset_meter
):
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW)
    monkeypatch.setattr("omnigent.usage.analysis_v2.time.time", lambda: NOW)

    service.pool_store = UsagePoolStore(db_uri)
    settings = {"codexRoutePools": {"gateway-route": "codex", "other-route": "native:codex"}}
    if unset_meter:
        monkeypatch.setattr(
            "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
            lambda *args, **kwargs: "codex-native",
        )
        settings["presets"] = [
            {
                "id": "native",
                "name": "Native",
                "links": [{"agent": "native-agent", "model": "native-model", "meter": None}],
            }
        ]
    service.preferences.replace_session_choice(
        "local",
        settings,
        service.preferences.session_choice("local")["revision"],
    )
    if unset_meter:
        assert service._activity_meters("local") == {("codex", "native-model"): {None}}
    service.hours_store.add_turn(
        "local",
        "native:codex",
        HOUR,
        "native-model",
        "native-host",
        "metered",
        True,
        10,
        0,
        0,
        2,
        12,
        4,
    )

    def entry(hour, price, *, coverage="complete", model="example-model"):
        return ActivityEntryV2(
            hour=hour,
            model=model,
            tokens=100,
            cost_basis="list",
            cost_usd=price,
            coverage=coverage,
        )

    for owner, account, rows in [
        (
            "local",
            "visible",
            [
                entry(HOUR, 2, coverage="partial"),
                entry(HOUR - 23 * 3600, 3),
                entry(HOUR - 24 * 3600, 7),
                entry(HOUR - 5 * 86400, 11),
                entry(HOUR - 8 * 86400, 13),
                entry(HOUR - 31 * 86400, 17),
            ],
        ),
        ("local", "hidden", [entry(HOUR, 99)]),
        ("another-owner", "visible", [entry(HOUR, 99)]),
    ]:
        service.report_account(
            owner,
            account,
            UsageReportV2(schema_version=2, observed_at=NOW, activity=rows),
            now=NOW,
        )
    app = FastAPI()
    service.report_account(
        "local",
        "codex",
        UsageReportV2(
            schema_version=2, observed_at=NOW, product="codex", activity=[entry(HOUR, 99)]
        ),
        now=NOW,
    )
    service.report_account(
        "local",
        "hidden-linked",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "pool_relation": {
                    "parent_account_id": "visible",
                    "pool_id": "example:linked",
                    "channel": "usage",
                    "effective_from_hour": HOUR,
                },
                "activity": [entry(HOUR, 99, model="linked-model")],
            }
        ),
        now=NOW,
    )
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/me/usage/activity/spend",
            params={"tz": "Asia/Taipei", "board_account": ["visible", "native:codex:2"]},
        )
        assert response.status_code == 200
        amounts = response.json()
        assert {key: amount["formatted"]["low"] for key, amount in amounts.items()} == {
            "today": "6.00",
            "h24": "9.00",
            "d7": "27.00",
            "d30": "40.00",
        }
        assert all(amount["state"] == "partial" for amount in amounts.values())
        analysis = await client.get(
            "/v1/me/usage/analysis",
            params={"tz": "Asia/Taipei", "range": "h24", "group": "account"},
        )
        assert analysis.status_code == 200
        payload = analysis.json()
        assert payload["filter"]["range"] == "h24"
        assert {item["key"] for item in payload["groups"]} >= {"visible", "hidden"}


@pytest.mark.asyncio
async def test_pool_spend_preserves_known_subtotal_when_tokens_are_missing(service, monkeypatch):
    monkeypatch.setattr("omnigent.usage.analysis_v2.time.time", lambda: NOW)
    service.report_account(
        "local",
        "plan",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            activity=[
                ActivityEntryV2(
                    hour=HOUR, model="priced", tokens=100, cost_basis="list", cost_usd=2
                ),
                ActivityEntryV2(
                    hour=HOUR,
                    model="incomplete",
                    coverage="partial",
                    cost_basis="list",
                    cost_usd=2,
                ),
            ],
        ),
        now=NOW,
    )
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/me/usage/activity/spend", params={"board_account": "plan"}
        )
        assert response.status_code == 200
        assert response.json()["today"] == {
            "state": "partial",
            "currency": "USD",
            "formatted": {"low": "4.00", "high": None},
        }
        analysis = await client.get(
            "/v1/me/usage/analysis",
            params={"group": "account", "range": "today", "account": "plan"},
        )
        assert analysis.status_code == 200
        assert analysis.json()["totals"]["api_value"]["state"] == "unknown"


def test_activity_returns_fee_and_metered_efficiency_for_the_owner(service):
    service.preferences.patch_namespace(OWNER, "usage_context", {"board": {"fees": {"fee": 20}}})
    service.report_account(
        OWNER,
        "fee",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            activity=[
                ActivityEntryV2(
                    hour=HOUR, model="m", tokens=2_000_000, cost_usd=8, requests=10, failed=3
                )
            ],
        ),
        now=NOW,
    )
    (amount,) = service.activity(OWNER, range_key="d30", account="fee", now=NOW)["accounts"]
    assert amount["fee_per_million"] == 10
    assert amount["totals"]["failure_pct"] == 30
    assert amount["totals"]["metered"]["per_million"] == 4
