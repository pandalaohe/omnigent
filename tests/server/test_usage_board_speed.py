"""Stage A speed tests: read-only GET, cache invalidation, spend bundle, and price batching."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, event, insert

from omnigent.db.db_models import SqlPreference, SqlUsageHour
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.errors import OmnigentError
from omnigent.host.frames import AntigravityQuotaWindow, AntigravityUsageBuckets
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.server.usage_price_source import PriceSourceSelection, UsagePriceSource
from omnigent.server.user_preferences_store import (
    CollabSettings,
    SqlAlchemyUserPreferencesStore,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.usage_evidence_store import UsageEvidenceStore
from omnigent.usage.analysis_v2 import (
    prewarm_owner_usage_caches,
    read_pool_spend,
    resolve_prewarm_tzs,
)
from omnigent.usage.read_cache import UsageReadCache
from tests.server.integration.test_global_instructions_routes import _headers, _make_user
from tests.server.integration.test_global_instructions_routes import (
    auth_app as authenticated_app,  # noqa: F401
)
from tests.server.routes.test_usage_pricing import card


def _capture_queries(statements: list[str]):
    def _before_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", _before_execute)
    return _before_execute


@pytest.fixture()
def speed_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """Auth-enabled app with user_preferences_store wired for preference invalidation checks."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts-speed"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache-speed",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


@pytest.mark.asyncio
async def test_overview_get_is_read_only_while_write_records_tiers(request, db_uri, monkeypatch):
    """GET /v1/me/usage does no DML or tier recording; account reports record tiers."""
    tier_calls: list[str] = []
    orig_record_tiers = UsageEvidenceStore.record_quota_tiers

    def spy_record_tiers(self, owner, accounts, tiers, now):
        tier_calls.append(owner)
        return orig_record_tiers(self, owner, accounts, tiers, now)

    monkeypatch.setattr(UsageEvidenceStore, "record_quota_tiers", spy_record_tiers)

    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    hour = (now // 3600) * 3600 - 3600

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        put_res = await client.put(
            "/v1/me/usage/accounts/sub-alpha",
            headers=headers,
            json={
                "schema_version": 2,
                "observed_at": now,
                "product": "codex",
                "windows": [
                    {
                        "id": "five_hour",
                        "kind": "session",
                        "percent_used": 25,
                        "window_minutes": 300,
                        "resets_at": now + 3600,
                    }
                ],
                "activity": [
                    {
                        "hour": hour,
                        "model": "gpt-5",
                        "host": "workstation-1",
                        "uncached_input_tokens": 1000,
                        "output_tokens": 200,
                        "tokens": 1200,
                    }
                ],
            },
        )
        assert put_res.status_code == 200, put_res.text
        assert tier_calls == [owner]

        # The overview needs collaboration and provider settings once each,
        # even when it also returns the account tiles for a specific host.
        service = app.state.agent_quota_service
        for scope in (None, "workstation-1"):
            with patch.object(service.preferences, "get", wraps=service.preferences.get) as reads:
                view = service.overview(
                    owner, now=now, include_marks=False, record_evidence=False, host_id=scope
                )
                tile = next(account for account in view.accounts if account.id == "sub-alpha")
                assert tile.windows[0].remaining_pct == 75
                assert reads.call_count <= 2

        tier_calls.clear()
        queries: list[str] = []
        listener = _capture_queries(queries)
        try:
            r1 = await client.get("/v1/me/usage", headers=headers)
            r2 = await client.get("/v1/me/usage", headers=headers)
        finally:
            event.remove(Engine, "before_cursor_execute", listener)

        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert tier_calls == []
        dml = [
            stmt
            for stmt in queries
            if stmt.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        ]
        assert dml == [], f"Unexpected write SQL on GET /v1/me/usage: {dml}"


@pytest.mark.asyncio
async def test_spend_include_board_matches_separate_endpoints_and_rejects_custom(
    request, db_uri, monkeypatch
):
    """?include=board matches /analysis and /activity period data; plain spend stays 4-key."""
    from omnigent.llms.context_window import ModelPricing

    # Both cold reads must price the same interval. Its end is part of the cohort ID.
    now = int(datetime(2026, 11, 5, 12, 15, 30, tzinfo=UTC).timestamp())
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time", clock)
    monkeypatch.setattr("omnigent.server.agent_quota.time", clock)
    monkeypatch.setattr("omnigent.usage.analysis_v2.time", clock)

    monkeypatch.setattr(
        "omnigent.usage.price_resolution.selected_price",
        lambda model: ModelPricing(2e-6, 6e-6, None, 0),
    )
    monkeypatch.setattr(
        "omnigent.usage.price_resolution.fetch_model_pricing", lambda *a, **k: None
    )

    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    hour = (now // 3600) * 3600 - 3600

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for account_id, product, model, tokens in (
            ("api-payg", None, "gpt-5", 10000),
            ("sub-plan", "claude", "claude-sonnet", 6000),
        ):
            payload = {
                "schema_version": 2,
                "observed_at": now,
                "windows": [
                    {
                        "id": "five_hour",
                        "kind": "session",
                        "percent_used": 10,
                        "window_minutes": 300,
                        "resets_at": now + 3600,
                    }
                ]
                if account_id == "sub-plan"
                else [],
                "activity": [
                    {
                        "hour": hour,
                        "model": model,
                        "host": "host-a",
                        "uncached_input_tokens": tokens // 2,
                        "output_tokens": tokens // 2,
                        "tokens": tokens,
                        "cost_usd": 0.05 if account_id == "api-payg" else 0.0,
                        "cost_basis": "list",
                    }
                ],
            }
            if product is not None:
                payload["product"] = product
            r = await client.put(
                f"/v1/me/usage/accounts/{account_id}",
                headers=headers,
                json=payload,
            )
            assert r.status_code == 200, r.text

        baseline = await client.put(
            "/v1/me/usage/pricing-baseline",
            headers=headers,
            json={
                "revision": 0,
                "cards": [card(target_id="sub-plan").model_dump(mode="json")],
                "account_classes": {"api-payg": "metered", "sub-plan": "subscription"},
            },
        )
        assert baseline.status_code == 200, baseline.text

        plain = await client.get(
            "/v1/me/usage/activity/spend",
            headers=headers,
            params=[("tz", "UTC"), ("board_account", "api-payg"), ("board_account", "sub-plan")],
        )
        assert plain.status_code == 200, plain.text
        plain_body = plain.json()
        assert set(plain_body.keys()) == {"today", "h24", "d7", "d30"}

        bad_range = await client.get(
            "/v1/me/usage/activity/spend",
            headers=headers,
            params=[
                ("tz", "UTC"),
                ("board_account", "api-payg"),
                ("include", "board"),
                ("money_range", "custom"),
            ],
        )
        assert bad_range.status_code == 422

        bundled = await client.get(
            "/v1/me/usage/activity/spend",
            headers=headers,
            params=[
                ("tz", "UTC"),
                ("board_account", "api-payg"),
                ("board_account", "sub-plan"),
                ("include", "board"),
                ("money_range", "d7"),
            ],
        )
        assert bundled.status_code == 200, bundled.text
        bundled_body = bundled.json()
        assert {k: bundled_body[k] for k in ("today", "h24", "d7", "d30")} == plain_body

        analysis = await client.get(
            "/v1/me/usage/analysis",
            headers=headers,
            params={"range": "d7", "tz": "UTC"},
        )
        assert analysis.status_code == 200, analysis.text
        analysis_body = analysis.json()

        activity_period = await client.get(
            "/v1/me/usage/activity",
            headers=headers,
            params=[
                ("range", "period"),
                ("tz", "UTC"),
                ("board_account", "api-payg"),
                ("board_account", "sub-plan"),
            ],
        )
        assert activity_period.status_code == 200, activity_period.text
        activity_body = activity_period.json()

        board = bundled_body["board"]
        assert board["account_classes"] == {"api-payg": "metered", "sub-plan": "subscription"}
        assert set(board["account_money"]) == {"api-payg", "sub-plan"}
        for acct_id in ("api-payg", "sub-plan"):
            assert (
                board["account_money"][acct_id]
                == analysis_body["pricing"]["account_money"][acct_id]
            )
        start = int(datetime(2026, 10, 30, tzinfo=UTC).timestamp())
        assert analysis_body["span"]["counted_from"] == start
        assert analysis_body["span"]["until"] == now
        spend = board["account_money"]["api-payg"]["spend"]
        assert spend["as_of"] == now
        assert spend["cohort_id"] == f"{start}:{now}:sub-plan:None:None:None"
        assert (spend["low"], spend["high"], spend["currency"]) == ("0.05", "0.05", "USD")

        expected_period = {item["account"]: item["totals"] for item in activity_body["accounts"]}
        actual_period = {item["account"]: item["totals"] for item in board["period_accounts"]}
        assert actual_period == expected_period

        # A fresh analysis a second later has the same charge but a different cohort.
        clock.time = lambda: now + 1
        app.state.agent_quota_service.invalidate_read_cache(owner)
        later = await client.get(
            "/v1/me/usage/analysis", headers=headers, params={"range": "d7", "tz": "UTC"}
        )
        assert later.status_code == 200, later.text
        later_body = later.json()
        assert later_body["span"] == {**analysis_body["span"], "until": now + 1}
        assert later_body["pricing"]["account_money"]["api-payg"]["spend"] == {
            **spend,
            "as_of": now + 1,
            "cohort_id": f"{start}:{now + 1}:sub-plan:None:None:None",
        }


def test_read_cache_single_flight_and_copy_isolation():
    """Concurrent identical misses run compute once and hand back isolated copies."""
    cache = UsageReadCache()
    calls = 0
    lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def compute():
        nonlocal calls
        with lock:
            calls += 1
        entered.set()
        assert release.wait(timeout=2.0)
        return {"nested": [1, 2, 3]}

    def worker():
        res = cache.get_or_compute(
            ("k", 0, "owner"),
            version_token=(0, 0),
            ttl_s=60.0,
            compute=compute,
        )
        res["nested"].append(99)
        return res

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(worker) for _ in range(4)]
        assert entered.wait(timeout=2.0)
        release.set()
        results = [f.result(timeout=2.0) for f in futures]

    assert calls == 1
    assert all(r["nested"] == [1, 2, 3, 99] for r in results)
    fresh = cache.get_or_compute(
        ("k", 0, "owner"), version_token=(0, 0), ttl_s=60.0, compute=compute
    )
    assert fresh == {"nested": [1, 2, 3]}
    assert calls == 1


@pytest.mark.asyncio
async def test_warm_hits_avoid_heavy_sql_and_invalidate_on_all_mutators(
    request, db_uri, monkeypatch
):
    """Warm GETs execute zero usage_hours/price_evidence SQL and bust on mutators."""
    from omnigent.llms.context_window import ModelPricing

    monkeypatch.setattr(
        "omnigent.usage.price_resolution.selected_price",
        lambda model: ModelPricing(1e-6, 2e-6, None, 0),
    )
    monkeypatch.setattr(
        "omnigent.usage.price_resolution.fetch_model_pricing", lambda *a, **k: None
    )

    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    hour = (now // 3600) * 3600 - 3600

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        put_api = await client.put(
            "/v1/me/usage/accounts/api-a",
            headers=headers,
            json={
                "schema_version": 2,
                "observed_at": now,
                "activity": [
                    {
                        "hour": hour,
                        "model": "gpt-5",
                        "host": "host-a",
                        "uncached_input_tokens": 200,
                        "output_tokens": 100,
                        "tokens": 300,
                    }
                ],
            },
        )
        assert put_api.status_code == 200, put_api.text

        urls = [
            ("/v1/me/usage", None),
            (
                "/v1/me/usage/activity/spend",
                [
                    ("tz", "UTC"),
                    ("board_account", "api-a"),
                    ("include", "board"),
                    ("money_range", "d7"),
                ],
            ),
            (
                "/v1/me/usage/activity",
                [("range", "today"), ("tz", "UTC"), ("board_account", "api-a")],
            ),
            ("/v1/me/usage/analysis", [("range", "d7"), ("tz", "UTC"), ("group", "model")]),
            ("/v1/me/usage/pricing-baseline", None),
        ]

        cold_responses = {}
        for url, params in urls:
            resp = await client.get(url, headers=headers, params=params)
            assert resp.status_code == 200, resp.text
            cold_responses[url] = resp.json()

        warm_queries: list[str] = []
        listener = _capture_queries(warm_queries)
        try:
            for url, params in urls:
                resp = await client.get(url, headers=headers, params=params)
                assert resp.status_code == 200, resp.text
                if url == "/v1/me/usage":
                    assert {k: v for k, v in resp.json().items() if k != "generated_at"} == {
                        k: v for k, v in cold_responses[url].items() if k != "generated_at"
                    }
                else:
                    assert resp.json() == cold_responses[url]
        finally:
            event.remove(Engine, "before_cursor_execute", listener)

        heavy_tables = ("FROM usage_hours", "FROM usage_price_evidence")
        heavy_sql = [q for q in warm_queries if any(t in q for t in heavy_tables)]
        assert heavy_sql == [], f"Expected zero heavy SQL on warm cache hits, got: {heavy_sql}"

        service = app.state.agent_quota_service
        baseline_ver = service.read_cache.version(owner)

        # Unrelated preference namespace must not invalidate usage cache.
        r_other = await client.patch(
            "/v1/me/preferences/host_colors", headers=headers, json={"value": {"host-1": "teal"}}
        )
        assert r_other.status_code == 200, r_other.text
        assert service.read_cache.version(owner) == baseline_ver

        # 1. PATCH usage_context invalidates.
        r_ctx = await client.patch(
            "/v1/me/preferences/usage_context",
            headers=headers,
            json={"value": {"visible": True}},
        )
        assert r_ctx.status_code == 200, r_ctx.text
        assert service.read_cache.version(owner) > baseline_ver
        v1 = service.read_cache.version(owner)

        # 2. PUT pricing-baseline invalidates.
        r_base = await client.put(
            "/v1/me/usage/pricing-baseline",
            headers=headers,
            json={"revision": 0, "cards": [card(target_id="api-a").model_dump(mode="json")]},
        )
        assert r_base.status_code == 200, r_base.text
        assert service.read_cache.version(owner) > v1
        v2 = service.read_cache.version(owner)

        # 3. PUT account report invalidates.
        r_rep = await client.put(
            "/v1/me/usage/accounts/api-a",
            headers=headers,
            json={"schema_version": 2, "observed_at": now + 10, "windows": []},
        )
        assert r_rep.status_code == 200, r_rep.text
        assert service.read_cache.version(owner) > v2
        v3 = service.read_cache.version(owner)

        # 4. PUT usage/evidence invalidates via on_prices_changed hook.
        r_ev = await client.put(
            "/v1/me/usage/evidence",
            headers=headers,
            json={
                "schema_version": 1,
                "prices": [
                    {
                        "account": "api-a",
                        "hour": hour,
                        "model": "gpt-5",
                        "estimate": {
                            "state": "exact",
                            "low_usd": "0.10",
                            "high_usd": "0.10",
                            "priced_units": 300,
                            "usage_units": 300,
                            "price_source": "public",
                            "price_version": "v1",
                            "fetched_at": hour,
                        },
                    }
                ],
            },
        )
        assert r_ev.status_code == 200, r_ev.text
        assert service.read_cache.version(owner) > v3
        v4 = service.read_cache.version(owner)

        # 5. DELETE account invalidates.
        r_del = await client.delete("/v1/me/usage/accounts/api-a", headers=headers)
        assert r_del.status_code == 204, r_del.text
        assert service.read_cache.version(owner) > v4


@pytest.mark.asyncio
async def test_load_price_index_batches_chunks_and_keeps_cohort_ambiguity(
    request, db_uri, monkeypatch
):
    """Single preloaded price_index SQL serves multiple chunks and preserves cohort ambiguity."""
    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    closed_hour = (now // 3600) * 3600 - 7200

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        acct_res = await client.put(
            "/v1/me/usage/accounts/mixed-acct",
            headers=headers,
            json={"schema_version": 2, "observed_at": now},
        )
        assert acct_res.status_code == 200, acct_res.text
        ev_res = await client.put(
            "/v1/me/usage/evidence",
            headers=headers,
            json={
                "schema_version": 1,
                "prices": [
                    {
                        "account": "mixed-acct",
                        "hour": closed_hour,
                        "model": "gpt-5",
                        "estimate": {
                            "state": "exact",
                            "low_usd": "0.10",
                            "high_usd": "0.10",
                            "priced_units": 1500,
                            "usage_units": 1500,
                            "price_source": "public",
                            "price_version": "v1",
                            "fetched_at": closed_hour,
                        },
                    },
                    {
                        "account": "mixed-acct",
                        "hour": closed_hour - 3600,
                        "model": "gpt-5",
                        "estimate": {
                            "state": "exact",
                            "low_usd": "0.05",
                            "high_usd": "0.05",
                            "priced_units": 1500,
                            "usage_units": 1500,
                            "price_source": "public",
                            "price_version": "v1",
                            "fetched_at": closed_hour - 3600,
                        },
                    },
                ],
            },
        )
        assert ev_res.status_code == 200, ev_res.text

    service = app.state.agent_quota_service
    evidence = UsageEvidenceService(UsageEvidenceStore(db_uri))

    # Two rows on the exact same (account_id, hour_utc, model): one list and one subscription
    # so cohort ambiguity detection still triggers across the full chunk, plus closed_hour - 3600
    # with an exact price so multi-chunk preloading stays exact when unambiguous.
    rows = [
        {
            "workspace_id": 0,
            "owner_id": owner,
            "account_id": "mixed-acct",
            "hour_utc": closed_hour,
            "model": "gpt-5",
            "host_id": "host-a",
            "basis": "list",
            "priced": 0,
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 500,
            "total_tokens": 1500,
            "requests": 1,
            "failed": 0,
            "cost_usd": 0.0,
            "coverage": "complete",
            "updated_at": closed_hour + 1,
        },
        {
            "workspace_id": 0,
            "owner_id": owner,
            "account_id": "mixed-acct",
            "hour_utc": closed_hour,
            "model": "gpt-5",
            "host_id": "host-b",
            "basis": "subscription",
            "priced": 0,
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 500,
            "total_tokens": 1500,
            "requests": 1,
            "failed": 0,
            "cost_usd": 0.0,
            "coverage": "complete",
            "updated_at": closed_hour + 1,
        },
        {
            "workspace_id": 0,
            "owner_id": owner,
            "account_id": "mixed-acct",
            "hour_utc": closed_hour - 3600,
            "model": "gpt-5",
            "host_id": "host-a",
            "basis": "list",
            "priced": 0,
            "input_tokens": 1000,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 500,
            "total_tokens": 1500,
            "requests": 1,
            "failed": 0,
            "cost_usd": 0.0,
            "coverage": "complete",
            "updated_at": closed_hour + 1,
        },
    ]
    run_write_transaction(
        service.hours_store._write_session(),
        "test_price_index_cohort",
        lambda session: session.execute(insert(SqlUsageHour), rows),
    )

    orig_read_chunks = service.hours_store.read_chunks

    def one_row_chunks(*args, **kwargs):
        # Yield one hour at a time across chunks (keeping both closed_hour rows together)
        # so attach_prices still runs across multiple chunks while preserving hour cohort.
        grouped: dict[int, list] = {}
        for chunk in orig_read_chunks(*args, **kwargs):
            for row in chunk:
                grouped.setdefault(row.hour_utc, []).append(row)
        for hour_key in sorted(grouped):
            yield grouped[hour_key]

    monkeypatch.setattr(service.hours_store, "read_chunks", one_row_chunks)
    service.invalidate_read_cache(owner)
    queries: list[str] = []
    listener = _capture_queries(queries)
    try:
        spend = read_pool_spend(service, owner, {"mixed-acct"}, "UTC", evidence=evidence)
    finally:
        event.remove(Engine, "before_cursor_execute", listener)

    price_selects = [q for q in queries if "FROM usage_price_evidence" in q]
    assert len(price_selects) == 1, f"Expected 1 price_evidence SELECT, got {len(price_selects)}"
    assert spend.d7.state == "partial"


@pytest.mark.asyncio
async def test_prewarm_uses_persisted_recent_user_tzs_not_server_local_tz(
    request, db_uri, monkeypatch
):
    """Prewarm honors user's persisted MRU TZs (capped at 3) and never guesses server TZ."""
    monkeypatch.setenv("TZ", "UTC")
    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    hour = (now // 3600) * 3600 - 3600

    service = app.state.agent_quota_service
    assert resolve_prewarm_tzs(service, owner) == []

    class _FakeTaskStore:
        def get_default_timezone(self, user_id: str) -> str | None:
            return "Asia/Shanghai" if user_id == owner else None

    assert resolve_prewarm_tzs(service, owner, scheduled_task_store=_FakeTaskStore()) == [
        "Asia/Shanghai"
    ]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (
            await client.put(
                "/v1/me/usage/accounts/api-a",
                headers=headers,
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "activity": [
                        {
                            "hour": hour,
                            "model": "gpt-5",
                            "host": "host-a",
                            "uncached_input_tokens": 200,
                            "output_tokens": 100,
                            "tokens": 300,
                        }
                    ],
                },
            )
        ).status_code == 200

        # 1. Recording first requested TZ persists into usage_meta.prewarm_tz.
        ov = await client.get("/v1/me/usage", headers=headers)
        assert ov.status_code == 200, ov.text
        board_account_params = [("board_account", item["id"]) for item in ov.json()["accounts"]]
        params = [("tz", "Asia/Shanghai"), ("include", "board"), *board_account_params]
        assert (
            await client.get("/v1/me/usage/activity/spend", headers=headers, params=params)
        ).status_code == 200
        stored = service.snapshot_store.read(owner, prefix="usage_meta.")
        assert stored["usage_meta.prewarm_tz"]["tzs"] == ["Asia/Shanghai"]

        # 2. Steady-state repeat in the same TZ executes zero DML SQL.
        repeat_queries: list[str] = []
        listener = _capture_queries(repeat_queries)
        try:
            assert (
                await client.get("/v1/me/usage/activity/spend", headers=headers, params=params)
            ).status_code == 200
        finally:
            event.remove(Engine, "before_cursor_execute", listener)
        dml = [
            q
            for q in repeat_queries
            if q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        ]
        assert dml == [], f"Steady-state same-TZ read should not write DB: {dml}"

        # 3. Four distinct TZs cap MRU at 3 with most-recent first.
        for tz_name in ("America/New_York", "Europe/London", "Asia/Tokyo", "Asia/Shanghai"):
            r = await client.get(
                "/v1/me/usage/activity/spend",
                headers=headers,
                params=[("tz", tz_name), ("include", "board"), *board_account_params],
            )
            assert r.status_code == 200, r.text
        stored = service.snapshot_store.read(owner, prefix="usage_meta.")
        assert stored["usage_meta.prewarm_tz"]["tzs"] == [
            "Asia/Shanghai",
            "Asia/Tokyo",
            "Europe/London",
        ]

        # 4. Simulate server restart in a TZ=UTC container with fresh in-memory cache.
        service.read_cache = UsageReadCache()
        evidence = UsageEvidenceService(UsageEvidenceStore(db_uri))
        prewarm_owner_usage_caches(
            service,
            owner,
            evidence=evidence,
            include_board=True,
            include_analysis=True,
            yield_interval_s=0.0,
        )

        hit_queries: list[str] = []
        hit_listener = _capture_queries(hit_queries)
        try:
            r_spend = await client.get(
                "/v1/me/usage/activity/spend", headers=headers, params=params
            )
            r_an = await client.get(
                "/v1/me/usage/analysis",
                headers=headers,
                params=[
                    ("range", "d30"),
                    ("group", "account"),
                    ("tz", "Asia/Shanghai"),
                    ("include", "previous"),
                ],
            )
        finally:
            event.remove(Engine, "before_cursor_execute", hit_listener)

        assert r_spend.status_code == 200, r_spend.text
        assert r_an.status_code == 200, r_an.text
        hour_sql = [q for q in hit_queries if "FROM usage_hours" in q]
        assert hour_sql == [], f"Expected prewarmed Asia/Shanghai cache hit, got SQL: {hour_sql}"


def test_read_cache_superseded_leader_bump_all_and_bounded_owners():
    """Superseded leaders never overwrite fresher entries; bump_all and owner caps work."""
    cache = UsageReadCache(max_entries=16, max_owners=32)
    old_entered = threading.Event()
    old_release = threading.Event()

    def old_compute():
        old_entered.set()
        assert old_release.wait(timeout=5.0)
        return {"gen": 1}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_old = pool.submit(
            cache.get_or_compute,
            ("spend", 0, "owner-a", "d7"),
            version_token=(cache.version("owner-a"), 0),
            ttl_s=60.0,
            compute=old_compute,
        )
        assert old_entered.wait(timeout=5.0)
        bumped_scopes: list[tuple[int, str]] = []
        cache.set_on_bump(lambda ws, owner: bumped_scopes.append((ws, owner)))
        cache.bump("owner-a")
        fresh = cache.get_or_compute(
            ("spend", 0, "owner-a", "d7"),
            version_token=(cache.version("owner-a"), 0),
            ttl_s=60.0,
            compute=lambda: {"gen": 2},
        )
        assert fresh == {"gen": 2}
        old_release.set()
        assert f_old.result(timeout=5.0) == {"gen": 1}

    v_now = cache.version("owner-a")
    after_old = cache.get_or_compute(
        ("spend", 0, "owner-a", "d7"),
        version_token=(v_now, 0),
        ttl_s=60.0,
        compute=lambda: {"gen": 3},
    )
    assert after_old == {"gen": 2}

    # Replacing an inflight leader via a new version_token without bump() prevents overwrite.
    tok_entered = threading.Event()
    tok_release = threading.Event()

    def tok_old_compute():
        tok_entered.set()
        assert tok_release.wait(timeout=5.0)
        return {"tok": 1}

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_tok_old = pool.submit(
            cache.get_or_compute,
            ("spend", 0, "owner-tok", "d7"),
            version_token=(1, 0),
            ttl_s=60.0,
            compute=tok_old_compute,
        )
        assert tok_entered.wait(timeout=5.0)
        assert cache.get_or_compute(
            ("spend", 0, "owner-tok", "d7"),
            version_token=(2, 0),
            ttl_s=60.0,
            compute=lambda: {"tok": 2},
        ) == {"tok": 2}
        tok_release.set()
        assert f_tok_old.result(timeout=5.0) == {"tok": 1}
    assert cache.get_or_compute(
        ("spend", 0, "owner-tok", "d7"),
        version_token=(2, 0),
        ttl_s=60.0,
        compute=lambda: {"tok": 3},
    ) == {"tok": 2}

    cache.seed_recent_tzs("owner-b", ["Asia/Shanghai"])
    bumped_scopes.clear()
    cache.bump_all()
    assert cache.version("owner-a") > v_now
    assert cache.version("owner-b") >= 1
    assert (0, "owner-a") in bumped_scopes
    assert (0, "owner-b") in bumped_scopes
    assert cache.get_or_compute(
        ("spend", 0, "owner-a", "d7"),
        version_token=(cache.version("owner-a"), 0),
        ttl_s=60.0,
        compute=lambda: {"gen": 4},
    ) == {"gen": 4}

    # Owner metadata maps stay bounded at max_owners=32 and evict oldest owner's entries.
    cache.set_on_bump(None)
    for idx in range(40):
        name = f"owner-{idx:02d}"
        cache.record_recent_tz(name, "UTC")
        cache.bump(name)
        cache.get_or_compute(
            ("spend", 0, name, "d7"),
            version_token=(cache.version(name), 0),
            ttl_s=60.0,
            compute=lambda idx=idx: {"idx": idx},
        )
    assert len(cache._versions) <= 32
    assert len(cache._recent_tzs) <= 32
    assert len(cache._tz_seeded) <= 32
    assert (0, "owner-00") not in cache._versions
    assert ("spend", 0, "owner-00", "d7") not in cache._entries


@pytest.mark.asyncio
async def test_marks_h24_isolates_include_archived_and_explicit_settings(request, db_uri):
    """Warm marks_h24 keeps archived marks isolated and bypasses cache for custom settings."""
    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    cur_hour = (now // 3600) * 3600

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for acct in ("acct-active", "acct-arch"):
            res = await client.put(
                f"/v1/me/usage/accounts/{acct}",
                headers=headers,
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "windows": [
                        {
                            "id": "5h",
                            "kind": "session",
                            "percent_used": 10,
                            "window_minutes": 300,
                            "resets_at": now + 3600,
                        }
                    ],
                },
            )
            assert res.status_code == 200, res.text
        arch = await client.post("/v1/me/usage/accounts/acct-arch/archive", headers=headers)
        assert arch.status_code == 204, arch.text

    def _seed_hours(session):
        for acct in ("acct-active", "acct-arch"):
            session.execute(
                insert(SqlUsageHour).values(
                    workspace_id=0,
                    owner_id=owner,
                    account_id=acct,
                    hour_utc=cur_hour,
                    model="gpt-5",
                    host_id="host-a",
                    basis="list",
                    priced=1,
                    input_tokens=100,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    output_tokens=50,
                    total_tokens=150,
                    requests=30,
                    failed=20,
                    cost_usd=0.1,
                    coverage="complete",
                    updated_at=now,
                )
            )

    maker = make_named_managed_session_maker(
        get_or_create_engine(db_uri), query_name_prefix="test.speed.marks", immediate=True
    )
    run_write_transaction(maker, "seed_archived_marks_hours", _seed_hours)

    service = app.state.agent_quota_service
    default_ov = service.overview(owner, now=now, include_archived=False, record_evidence=False)
    default_by_id = {a.id: a for a in default_ov.accounts}
    assert "acct-active" in default_by_id
    assert "acct-arch" not in default_by_id
    assert default_by_id["acct-active"].mark is not None
    assert default_by_id["acct-active"].mark["level"] == "down"

    # Repeat default overview hits warm marks_h24 with zero usage_hours SQL.
    warm_queries: list[str] = []
    warm_listener = _capture_queries(warm_queries)
    try:
        warm_ov = service.overview(owner, now=now, include_archived=False, record_evidence=False)
    finally:
        event.remove(Engine, "before_cursor_execute", warm_listener)
    assert "acct-active" in {a.id for a in warm_ov.accounts}
    assert [q for q in warm_queries if "FROM usage_hours" in q] == []

    # include_archived=True uses a distinct marks_h24 cache key and hits warm on repeat.
    arch_cold_queries: list[str] = []
    arch_cold_listener = _capture_queries(arch_cold_queries)
    try:
        with_arch = service.overview(owner, now=now, include_archived=True, record_evidence=False)
    finally:
        event.remove(Engine, "before_cursor_execute", arch_cold_listener)
    by_id = {a.id: a for a in with_arch.accounts}
    assert "acct-arch" in by_id
    assert by_id["acct-active"].mark is not None
    assert by_id["acct-active"].mark["level"] == "down"
    assert any("FROM usage_hours" in q for q in arch_cold_queries)

    arch_warm_queries: list[str] = []
    arch_warm_listener = _capture_queries(arch_warm_queries)
    try:
        with_arch_2 = service.overview(
            owner, now=now, include_archived=True, record_evidence=False
        )
    finally:
        event.remove(Engine, "before_cursor_execute", arch_warm_listener)
    assert "acct-arch" in {a.id for a in with_arch_2.accounts}
    assert [q for q in arch_warm_queries if "FROM usage_hours" in q] == []

    marks_keys = {
        k
        for k in service.read_cache._entries
        if isinstance(k, tuple) and k[:3] == ("marks_h24", 0, owner)
    }
    assert {k[-1] for k in marks_keys} == {False, True}

    # Explicit settings bypasses marks_h24 cache and computes marks freshly.
    custom_queries: list[str] = []
    custom_listener = _capture_queries(custom_queries)
    try:
        custom = service.overview(
            owner,
            now=now,
            include_archived=False,
            record_evidence=False,
            settings=CollabSettings(),
        )
    finally:
        event.remove(Engine, "before_cursor_execute", custom_listener)
    assert "acct-active" in {a.id for a in custom.accounts}
    assert any("FROM usage_hours" in q for q in custom_queries)


@pytest.mark.asyncio
async def test_display_mutations_and_price_source_refresh_invalidate_cache(
    request, db_uri, tmp_path, monkeypatch
):
    """Display updates and PriceSource select/refresh_if_due invalidate read_cache."""
    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    service = app.state.agent_quota_service
    now = time.time()

    v0 = service.read_cache.version(owner)
    service.note_reading(
        owner,
        "host-1",
        "codex",
        {"captured_at": now, "windows": [{"id": "5h", "used_percent": 10}]},
        now=now,
    )
    v1 = service.read_cache.version(owner)
    assert v1 > v0

    # Rejected stale captured_at leaves cache version untouched.
    service.note_reading(
        owner,
        "host-1",
        "codex",
        {"captured_at": now - 60, "windows": [{"id": "5h", "used_percent": 5}]},
        now=now,
    )
    assert service.read_cache.version(owner) == v1

    service.note_claude_usage(
        owner,
        "host-1",
        {
            "status": "available",
            "observed_at": now + 1,
            "windows": [{"id": "5h", "kind": "session", "percent_used": 20}],
        },
        now=now + 1,
    )
    v2 = service.read_cache.version(owner)
    assert v2 > v1

    buckets = AntigravityUsageBuckets.model_validate(
        {
            "gemini": {"5h": AntigravityQuotaWindow(percent_used=15.0, resets_at=now + 3600)},
            "claude-gpt": {"5h": AntigravityQuotaWindow(percent_used=25.0, resets_at=now + 3600)},
        }
    )
    service.note_antigravity_usage(owner, "host-1", buckets)
    v3 = service.read_cache.version(owner)
    assert v3 > v2

    from omnigent.llms.context_window import ModelPricing
    from omnigent.llms.price_source import PriceMap

    src = UsagePriceSource(
        service.snapshot_store,
        service.hours_store,
        tmp_path / "price-cache",
        on_prices_changed=lambda: service.invalidate_read_cache(None),
    )

    async def _fake_fetch(_selection):
        return PriceMap({"gpt-5": ModelPricing(1e-6, 2e-6, None, 0)}), "v-new"

    monkeypatch.setattr(
        "omnigent.server.usage_price_source.fetch_prices",
        _fake_fetch,
    )
    await src.select(PriceSourceSelection(source="litellm"))
    v4 = service.read_cache.version(owner)
    assert v4 > v3

    src.last_attempt_at = now - 90000
    await src.refresh_if_due()
    v5 = service.read_cache.version(owner)
    assert v5 > v4


@pytest.mark.asyncio
async def test_corrupt_prewarm_tz_row_and_updated_board_prefs_prewarm(
    request, db_uri, monkeypatch
):
    """Corrupt prewarm_tz rows degrade cleanly; prewarm tracks updated board hidden/range."""
    import zstandard

    app = request.getfixturevalue("speed_app")
    owner = "owner@example.test"
    _make_user(db_uri, owner, is_admin=False)
    headers = _headers(owner)
    now = int(time.time())
    hour = (now // 3600) * 3600 - 3600
    service = app.state.agent_quota_service

    # Write malformed non-JSON preference under usage_meta.prewarm_tz.
    maker = make_named_managed_session_maker(
        get_or_create_engine(db_uri), query_name_prefix="test.speed.corrupt", immediate=True
    )
    run_write_transaction(
        maker,
        "seed_bad_prewarm_tz",
        lambda s: s.execute(
            insert(SqlPreference).values(
                workspace_id=0, user_id=owner, key="usage_meta.prewarm_tz", value="not-json"
            )
        ),
    )
    assert resolve_prewarm_tzs(service, owner) == []

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for acct in ("acct-1", "acct-2"):
            assert (
                await client.put(
                    f"/v1/me/usage/accounts/{acct}",
                    headers=headers,
                    json={
                        "schema_version": 2,
                        "observed_at": now,
                        "activity": [
                            {
                                "hour": hour,
                                "model": "gpt-5",
                                "host": "h1",
                                "uncached_input_tokens": 100,
                                "output_tokens": 50,
                                "tokens": 150,
                            }
                        ],
                    },
                )
            ).status_code == 200

        # Simulate ZstdError / OmnigentError on usage_meta. reads during GET /analysis.
        orig_read = service.snapshot_store.read
        meta_read_calls: list[str] = []

        def _read_zstd_fail(req_owner, *, prefix=None, **kwargs):
            if prefix == "usage_meta.":
                meta_read_calls.append("zstd")
                raise zstandard.ZstdError("corrupt frame")
            return orig_read(req_owner, prefix=prefix, **kwargs)

        service.read_cache = UsageReadCache()
        monkeypatch.setattr(service.snapshot_store, "read", _read_zstd_fail)
        assert resolve_prewarm_tzs(service, owner) == []
        assert meta_read_calls == ["zstd"]

        def _read_omnigent_fail(req_owner, *, prefix=None, **kwargs):
            if prefix == "usage_meta.":
                meta_read_calls.append("omnigent")
                raise OmnigentError("decode boom")
            return orig_read(req_owner, prefix=prefix, **kwargs)

        service.read_cache = UsageReadCache()
        monkeypatch.setattr(service.snapshot_store, "read", _read_omnigent_fail)
        res = await client.get(
            "/v1/me/usage/analysis",
            headers=headers,
            params=[("range", "d7"), ("group", "account"), ("tz", "Asia/Shanghai")],
        )
        assert res.status_code == 200, res.text
        assert "omnigent" in meta_read_calls

        monkeypatch.undo()
        assert (
            await client.patch(
                "/v1/me/preferences/usage_context",
                headers=headers,
                json={"value": {"board": {"hidden": {"acct-2": False}, "range": {"key": "d30"}}}},
            )
        ).status_code == 200

    prefs = app.state.user_preferences_store.get(owner) or {}
    board_pref = prefs.get("settings", {}).get("usage_context", {}).get("board", {})
    assert board_pref.get("hidden") == ["acct-2"]
    assert board_pref.get("range") == {"key": "d30"}

    evidence = UsageEvidenceService(UsageEvidenceStore(db_uri))
    prewarm_owner_usage_caches(
        service,
        owner,
        evidence=evidence,
        preferences_store=app.state.user_preferences_store,
        include_board=True,
        include_analysis=False,
        yield_interval_s=0.0,
    )
    visible_ids = sorted(
        a.id
        for a in service.overview(owner, include_marks=False, record_evidence=False).accounts
        if a.id != "acct-2"
    )
    assert "acct-1" in visible_ids and "acct-2" not in visible_ids
    # Warm hit for updated hidden=['acct-2'] and money_range='d30' runs zero usage_hours SQL.
    hit_queries: list[str] = []
    listener = _capture_queries(hit_queries)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            res_spend = await client.get(
                "/v1/me/usage/activity/spend",
                headers=headers,
                params=[
                    ("tz", "Asia/Shanghai"),
                    ("include", "board"),
                    ("money_range", "d30"),
                    *[("board_account", aid) for aid in visible_ids],
                ],
            )
            assert res_spend.status_code == 200, res_spend.text
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
    assert [q for q in hit_queries if "FROM usage_hours" in q] == []
