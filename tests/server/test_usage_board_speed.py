"""Stage A speed tests: read-only GET, cache invalidation, spend bundle, and price batching."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, event, insert

from omnigent.db.db_models import SqlUsageHour
from omnigent.db.utils import run_write_transaction
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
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
    now = int(time.time())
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
        for acct_id in ("api-payg", "sub-plan"):
            got = board["account_money"][acct_id]
            exp = analysis_body["pricing"]["account_money"][acct_id]
            assert got.keys() == exp.keys()
            for field in got:
                if isinstance(got[field], dict) and "as_of" in got[field]:
                    assert abs(got[field]["as_of"] - exp[field]["as_of"]) <= 5
                    assert {k: v for k, v in got[field].items() if k != "as_of"} == {
                        k: v for k, v in exp[field].items() if k != "as_of"
                    }
                else:
                    assert got[field] == exp[field]

        expected_period = {item["account"]: item["totals"] for item in activity_body["accounts"]}
        actual_period = {item["account"]: item["totals"] for item in board["period_accounts"]}
        assert actual_period == expected_period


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
