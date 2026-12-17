"""S3 and S5 acceptance tests for account_group, route claims, and resolve_quota_view."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.agent_quota import QuotaContext, UsageAccountLimitError
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.server.session_choice import Reserve, TileLimits, tile_line
from omnigent.stores.host_store import HostStore
from omnigent.usage.contract import UsageReport, UsageReportV2
from tests.server.test_agent_quota import (
    HOST,
    NOW,
    OWNER,
    _headers,
    _make_user,
    account,
    service_with_store,
    snapshot,
)


def _setup_app(db_uri, *, auth_provider=None):
    service = service_with_store(db_uri)
    host_store = HostStore(db_uri)
    owner = OWNER if auth_provider is not None else RESERVED_USER_LOCAL
    if auth_provider is not None:
        _make_user(db_uri, owner, is_admin=False)
        _make_user(db_uri, "other@example.test", is_admin=False)
    host_store.upsert_on_connect(HOST, "tmb", owner)
    host_store.upsert_on_connect("b" * 32, "other", "other@example.test")
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=auth_provider, host_store=host_store),
        prefix="/v1",
    )
    return app, service, host_store


@pytest.mark.asyncio
async def test_s3_validation_errors_and_host_ownership(db_uri):
    app, _, _ = _setup_app(
        db_uri, auth_provider=UnifiedAuthProvider(source="header", local_single_user=False)
    )
    now = int(time.time())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 422: duplicate member, pick outside members, >16 members, non-canonical endpoint
        for bad_payload in (
            {
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"members": [{"account_id": "a"}, {"account_id": "a"}]},
            },
            {
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"pick": "missing", "members": [{"account_id": "a"}]},
            },
            {
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"members": [{"account_id": f"m-{i}"} for i in range(17)]},
            },
            {
                "schema_version": 2,
                "observed_at": now,
                "route": {"product": "codex", "endpoint": "http://127.0.0.1:8080"},
            },
            {
                "schema_version": 2,
                "observed_at": now,
                "route": {"product": "unknown-tool"},
            },
            {
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"members": [{"inline_id": "g1", "label": "self"}]},
            },
        ):
            resp = await client.put(
                "/v1/me/usage/accounts/g1", json=bad_payload, headers=_headers(OWNER)
            )
            assert resp.status_code == 422, resp.text

        # 404: route.host_id missing or owned by another user
        for foreign_host in ("missing-host", "b" * 32):
            resp = await client.put(
                "/v1/me/usage/accounts/g1",
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "route": {"product": "antigravity", "launcher": True, "host_id": foreign_host},
                },
                headers=_headers(OWNER),
            )
            assert resp.status_code == 404, resp.text

        # 422: self-reference, cycle, depth > 2, and second catch-all bucket from one publisher
        assert (
            await client.put(
                "/v1/me/usage/accounts/g1",
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "account_group": {"members": [{"account_id": "g1"}]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 422

        # Depth 2 (g2 -> g1 -> leaf) is valid.
        assert (
            await client.put(
                "/v1/me/usage/accounts/g1",
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "account_group": {"members": [{"account_id": "leaf"}]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/g2",
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "account_group": {"members": [{"account_id": "g1"}]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 200

        # Depth 3 (g3 -> g2 -> g1) fails 422.
        assert (
            await client.put(
                "/v1/me/usage/accounts/g3",
                json={
                    "schema_version": 2,
                    "observed_at": now,
                    "account_group": {"members": [{"account_id": "g2"}]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 422

        # Cycle (g1 -> g2 while g2 -> g1) fails 422.
        assert (
            await client.put(
                "/v1/me/usage/accounts/g1",
                json={
                    "schema_version": 2,
                    "observed_at": now + 1,
                    "account_group": {"members": [{"account_id": "g2"}]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 422

        # Second catch-all bucket from one publisher -> 422 (incl. repeated prefixes).
        claim_body = {
            "schema_version": 2,
            "observed_at": now,
            "source": "ag-router",
            "route": {
                "product": "antigravity",
                "launcher": True,
                "host_id": HOST,
                "model_prefixes": ["gemini"],
                "models": [],
            },
        }
        assert (
            await client.put(
                "/v1/me/usage/accounts/ag-1", json=claim_body, headers=_headers(OWNER)
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/ag-2",
                json={
                    **claim_body,
                    "route": {**claim_body["route"], "model_prefixes": ["gemini", "gemini"]},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 422
        # Distinct publisher or non-empty model bucket succeeds.
        assert (
            await client.put(
                "/v1/me/usage/accounts/ag-2",
                json=claim_body | {"source": "other-router"},
                headers=_headers(OWNER),
            )
        ).status_code == 200
        # Two catch-all buckets on same route with omitted source also collide (422).
        unlabelled = {
            "schema_version": 2,
            "observed_at": now,
            "route": {"product": "codex", "host_id": HOST, "models": []},
        }
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-1", json=unlabelled, headers=_headers(OWNER)
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-2", json=unlabelled, headers=_headers(OWNER)
            )
        ).status_code == 422
        # Differing only in `launcher` for the same catch-all selectors also collides (422).
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-2",
                json={
                    **unlabelled,
                    "route": {**unlabelled["route"], "launcher": True},
                },
                headers=_headers(OWNER),
            )
        ).status_code == 422
        # A windows-only push changing source does not alter the stored route claim's publisher.
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-1",
                json={
                    "schema_version": 2,
                    "observed_at": now + 1,
                    "source": "later-src",
                    "windows": [],
                },
                headers=_headers(OWNER),
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-2", json=unlabelled, headers=_headers(OWNER)
            )
        ).status_code == 422
        assert (
            await client.put(
                "/v1/me/usage/accounts/unlabelled-3",
                json=unlabelled | {"source": "later-src"},
                headers=_headers(OWNER),
            )
        ).status_code == 200
        # Expired catch-all claim (observed + 600 < now) allows reassignment in either order.
        stale_claim = {
            "schema_version": 2,
            "observed_at": now - 601,
            "source": "exp-router",
            "route": {"product": "claude", "launcher": True, "host_id": HOST, "models": []},
        }
        assert (
            await client.put(
                "/v1/me/usage/accounts/exp-1", json=stale_claim, headers=_headers(OWNER)
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/exp-2",
                json=stale_claim | {"observed_at": now},
                headers=_headers(OWNER),
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/exp-3",
                json=stale_claim | {"account_group": {"members": [{"account_id": "m-exp"}]}},
                headers=_headers(OWNER),
            )
        ).status_code == 200


@pytest.mark.asyncio
async def test_s3_per_section_ordering_null_clear_and_multi_host(db_uri):
    app, service, _ = _setup_app(db_uri)
    now = int(time.time())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Newer report at t=now+200 from host-a
        resp_new = await client.put(
            "/v1/me/usage/accounts/pool-1",
            json={
                "schema_version": 2,
                "observed_at": now + 200,
                "host_id": HOST,
                "source": "ag-router",
                "account_group": {
                    "bucket": "gemini",
                    "pick": "stable-id-b",
                    "members": [{"account_id": "stable-id-a"}, {"account_id": "stable-id-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "launcher": True,
                    "host_id": HOST,
                    "models": ["gemini-"],
                },
            },
        )
        assert resp_new.status_code == 200
        assert resp_new.json()["older_sections"] == []

        # Delayed older report at t=now+100 from host-b (same stable member/group ids)
        resp_old = await client.put(
            "/v1/me/usage/accounts/pool-1",
            json={
                "schema_version": 2,
                "observed_at": now + 100,
                "host_id": "b" * 32,
                "source": "ag-router",
                "account_group": {
                    "bucket": "gemini",
                    "pick": "stable-id-a",
                    "members": [{"account_id": "stable-id-a"}, {"account_id": "stable-id-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "launcher": True,
                    "host_id": "b" * 32,
                    "models": ["gemini-"],
                },
            },
        )
        assert resp_old.status_code == 200
        assert set(resp_old.json()["older_sections"]) == {"account_group", "route"}
        service.flush(force=True)
        assert service.snapshot_store is not None
        stored = service.snapshot_store.read(RESERVED_USER_LOCAL)["usage.account.pool-1"]
        assert stored["report"]["account_group"]["pick"] == "stable-id-b"
        assert stored["report"]["route"]["host_id"] == HOST
        assert stored["host_id"] == HOST

        # Delayed windows from host-b updates sections["windows"]["host_id"] without re-homing,
        # and projects quotas to host-b rather than host-a.
        resp_old_win = await client.put(
            "/v1/me/usage/accounts/pool-1",
            json={
                "schema_version": 2,
                "observed_at": now + 150,
                "host_id": "b" * 32,
                "product": "claude",
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 100.0,
                        "window_minutes": 10080,
                        "resets_at": now + 3600,
                    }
                ],
            },
        )
        assert resp_old_win.status_code == 200
        service.flush(force=True)
        stored = service.snapshot_store.read(RESERVED_USER_LOCAL)["usage.account.pool-1"]
        assert stored["host_id"] == HOST
        assert stored["sections"]["windows"]["host_id"] == "b" * 32
        _, host_a_quotas = service.quotas(
            QuotaContext(RESERVED_USER_LOCAL, HOST, product="claude"), now=now + 200
        )
        _, host_b_quotas = service.quotas(
            QuotaContext(RESERVED_USER_LOCAL, "b" * 32, product="claude"), now=now + 200
        )
        assert "claude" not in host_a_quotas
        assert host_b_quotas["claude"].state == "exhausted"
        assert host_b_quotas["claude"].windows[0].remaining_pct == 0.0

        # Null dissolves both sections, and older or equal-timestamp report cannot resurrect them.
        resp_clear = await client.put(
            "/v1/me/usage/accounts/pool-1",
            json={
                "schema_version": 2,
                "observed_at": now + 250,
                "account_group": None,
                "route": None,
            },
        )
        assert resp_clear.status_code == 200
        for replay_ts in (now + 220, now + 250):
            resp_resurrect = await client.put(
                "/v1/me/usage/accounts/pool-1",
                json={
                    "schema_version": 2,
                    "observed_at": replay_ts,
                    "account_group": {"members": [{"account_id": "stable-id-a"}]},
                },
            )
            assert resp_resurrect.status_code == 200
            assert resp_resurrect.json()["older_sections"] == ["account_group"]
        service.flush(force=True)
        stored = service.snapshot_store.read(RESERVED_USER_LOCAL)["usage.account.pool-1"]
        assert "account_group" not in stored["report"]
        assert "route" not in stored["report"]


def test_s3_heartbeat_only_report_keeps_group_live_past_seven_days(db_uri):
    from omnigent.server.agent_quota import _silent_account

    now = 2_000_000.0
    service = service_with_store(db_uri)
    service.report_account(
        OWNER,
        "group-live",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"members": [{"account_id": "m-1"}]},
            }
        ),
        now=now,
    )
    later = now + 8 * 86400
    service.report_account(
        OWNER,
        "group-live",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "fresh_until": later + 300,
                "account_group": {"members": [{"account_id": "m-1"}]},
            }
        ),
        now=later,
    )
    service.flush(force=True)
    record = service.snapshot_store.read(OWNER)["usage.account.group-live"]
    assert _silent_account(record, later) is False


@pytest.mark.asyncio
async def test_s3_cap_refusal_keeps_member_absent_and_group_counts(db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    app, _, _ = _setup_app(
        db_uri, auth_provider=UnifiedAuthProvider(source="header", local_single_user=False)
    )
    now = int(time.time())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for index in range(31):
            resp = await client.put(
                f"/v1/me/usage/accounts/acct-{index}",
                json={"schema_version": 2, "observed_at": now, "windows": []},
                headers=_headers(OWNER),
            )
            assert resp.status_code == 200
        # 32nd slot goes to the group declaring a member that has not pushed yet.
        grp = await client.put(
            "/v1/me/usage/accounts/grp-32",
            json={
                "schema_version": 2,
                "observed_at": now,
                "account_group": {
                    "members": [{"account_id": "acct-0"}, {"account_id": "over-cap"}]
                },
            },
            headers=_headers(OWNER),
        )
        assert grp.status_code == 200
        # 33rd account is refused with 409; the group keeps listing it without creating an account.
        over = await client.put(
            "/v1/me/usage/accounts/over-cap",
            json={"schema_version": 2, "observed_at": now, "windows": []},
            headers=_headers(OWNER),
        )
        assert over.status_code == 409
        accounts = {
            item["id"]
            for item in (await client.get("/v1/me/usage", headers=_headers(OWNER))).json()[
                "accounts"
            ]
        }
        assert "grp-32" in accounts
        assert "over-cap" not in accounts
        # A 33rd push that is itself a new group id is also refused at the cap.
        grp_over = await client.put(
            "/v1/me/usage/accounts/grp-33",
            json={
                "schema_version": 2,
                "observed_at": now,
                "account_group": {"members": [{"account_id": "acct-0"}]},
            },
            headers=_headers(OWNER),
        )
        assert grp_over.status_code == 409


def test_s3_v1_write_preserves_v2_sections_and_clear_fences(db_uri):
    now = 2_000_000.0
    service = service_with_store(db_uri)
    service.report_account(
        OWNER,
        "mixed-1",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "ag-router",
                "account_group": {"members": [{"account_id": "m-1"}]},
                "route": {"product": "antigravity", "models": ["gemini-"]},
            }
        ),
        now=now,
    )
    # A newer schema-v1 report keeps both stored v2 sections intact.
    service.report_account(
        OWNER,
        "mixed-1",
        UsageReport.model_validate(
            {
                "schema_version": 1,
                "observed_at": now + 10,
                "windows": [{"id": "weekly", "kind": "weekly", "percent_used": 20.0}],
            }
        ),
        now=now + 10,
    )
    service.flush(force=True)
    stored = service.snapshot_store.read(OWNER)["usage.account.mixed-1"]
    assert "account_group" in stored["report"]
    assert "route" in stored["report"]

    # Clearing with v2, followed by v1 windows refreshes, must still block stale v2 resurrection.
    service.report_account(
        OWNER,
        "mixed-1",
        UsageReportV2.model_validate(
            {"schema_version": 2, "observed_at": now + 20, "account_group": None, "route": None}
        ),
        now=now + 20,
    )
    service.report_account(
        OWNER,
        "mixed-1",
        UsageReport.model_validate({"schema_version": 1, "observed_at": now + 30, "windows": []}),
        now=now + 30,
    )
    outcome = service.report_account(
        OWNER,
        "mixed-1",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 15,
                "source": "ag-router",
                "account_group": {"members": [{"account_id": "m-1"}]},
                "route": {"product": "antigravity", "models": ["gemini-"]},
            }
        ),
        now=now + 35,
    )
    assert set(outcome.older_sections) == {"account_group", "route"}
    service.flush(force=True)
    after = service.snapshot_store.read(OWNER)["usage.account.mixed-1"]
    assert "account_group" not in after["report"]
    assert "route" not in after["report"]


@pytest.mark.parametrize(
    ("used", "missing", "days", "pace", "state"),
    [
        ([100, 80, 10], False, 2, 70, "ok"),
        ([100, 100, 100], False, 1, 0, "exhausted"),
        ([100, 100, 100], True, None, None, "unknown"),
    ],
)
def test_s5_explicit_krill_group_matches_implicit_krill(db_uri, used, missing, days, pace, state):
    service = service_with_store(db_uri)
    member_ids = [f"gw-{index:028x}" for index in range(3)]
    for index, days_left in enumerate((1, 2, 5)):
        if missing and index == 2:
            continue
        service.report_account(
            OWNER,
            member_ids[index],
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "source": "krill",
                    "windows": [
                        {
                            "id": "card",
                            "kind": "weekly",
                            "used_value": used[index],
                            "limit_value": 100,
                            "unit": "USD",
                            "resets_at": NOW + days_left * 86400,
                        }
                    ],
                }
            ),
            now=NOW,
        )

    service.report_account(
        OWNER,
        "krill",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "source": "krill",
                "account_group": {"members": [{"account_id": mid} for mid in member_ids]},
            }
        ),
        now=NOW,
    )

    overview = service.overview(OWNER, now=NOW)
    view = account(overview, "krill")
    routing = service.pool_readings(QuotaContext(OWNER, None), now=NOW)["krill"]
    _, quotas = service.quotas(QuotaContext(OWNER, None, product="codex", pool="krill"), now=NOW)
    resolved = service.resolve_quota_view(OWNER, "krill", None, NOW)
    assert view.group is not None
    assert resolved is not None and resolved.group is not None
    assert account(overview, member_ids[0]).member_of == ["krill"]
    for reading in (view, routing, quotas["codex"], resolved):
        assert reading.state == state
        assert reading.pace_pct == pace
    if days is not None:
        assert routing.windows[0].resets_at == NOW + days * 86400
        assert routing.windows[0].window_minutes == 10080
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"krill": "krill"}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    limits = service.codex_rate_limits_for_session(
        owner_id=OWNER, host_id=HOST, model="krill/test", now=NOW
    )["provider_usage_limits"]
    if days is None:
        assert limits is None
    else:
        assert limits is not None
        assert limits["windows"][0]["resets_at"] == NOW + days * 86400
        assert limits["windows"][0]["duration_mins"] == 10080


def test_s5_resolve_quota_view_route_matching_and_fallbacks(db_uri):
    service = service_with_store(db_uri)
    ep = "ep-112233445566"

    # Bucket claim (models=["gemini-"]) vs catch-all, specificity, and source rejection.
    service.report_account(
        OWNER,
        "ag-gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "source": "ag-router",
                "account_group": {"bucket": "gemini", "members": [{"account_id": "m-gem"}]},
                "route": {
                    "product": "antigravity",
                    "launcher": True,
                    "host_id": HOST,
                    "models": ["gemini-"],
                },
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "ag-claude",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "source": "ag-router",
                "account_group": {"bucket": "claude-gpt", "members": [{"account_id": "m-cl"}]},
                "route": {
                    "product": "antigravity",
                    "launcher": True,
                    "host_id": HOST,
                    "models": [],
                },
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "m-gem",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "resets_at": NOW + 4 * 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "m-cl",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 65.0,
                        "resets_at": NOW + 4 * 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    gem_route = json.dumps(
        {"product": "antigravity", "host_id": HOST, "model": "gemini-2.5", "launcher": True}
    )
    cl_route = json.dumps(
        {"product": "antigravity", "host_id": HOST, "model": "claude-sonnet", "launcher": True}
    )
    assert service.resolve_quota_view(OWNER, "fallback", gem_route, NOW).id == "ag-gemini"  # type: ignore[union-attr]
    assert service.resolve_quota_view(OWNER, "fallback", cl_route, NOW).id == "ag-claude"  # type: ignore[union-attr]

    # Endpoint specificity beats broader product catch-all, and falls back to pool when expired.
    service.report_account(
        OWNER,
        "cx-broad",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 10,
                "fresh_until": NOW + 600,
                "source": "r-broad",
                "route": {"product": "codex", "models": []},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW + 10,
    )
    service.report_account(
        OWNER,
        "cx-specific",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 300,
                "source": "r-ep",
                "route": {"product": "codex", "endpoint": ep, "models": []},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 45.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "own-pool",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 5.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    ep_route = json.dumps({"product": "codex", "endpoint": ep, "model": "gpt-5"})
    assert service.resolve_quota_view(OWNER, "own-pool", ep_route, NOW + 50).id == "cx-specific"  # type: ignore[union-attr]
    assert service.resolve_quota_view(OWNER, "own-pool", ep_route, NOW + 650).id == "own-pool"  # type: ignore[union-attr]

    # Source-rejected member stays unread even in pool_readings (display_source_rejections=False).
    service.report_account(
        OWNER,
        "m-gem",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 20,
                "quota_source_rejection": {
                    "status": "rejected",
                    "reason": "bad",
                    "last_valid_at": NOW,
                },
            }
        ),
        now=NOW + 20,
    )
    reading = service.pool_readings(QuotaContext(OWNER, None), now=NOW + 20)["ag-gemini"]
    assert reading.state == "unknown"
    assert reading.reason == "no_member_reading"


def test_s5_nested_cx_over_krill_and_member_reserve(db_uri):
    service = service_with_store(db_uri)
    service.report_account(
        OWNER,
        "gw-1",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "source": "krill",
                "windows": [
                    {
                        "id": "card",
                        "kind": "weekly",
                        "percent_used": 97.0,
                        "resets_at": NOW + 5 * 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "krill",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "source": "krill",
                "account_group": {"members": [{"account_id": "gw-1"}]},
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 100.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "cx-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "source": "cx-router",
                "account_group": {
                    "pick": "krill",
                    "members": [{"account_id": "codex-pro"}, {"account_id": "krill"}],
                },
                "route": {"product": "codex", "endpoint": "ep-abcdef012345", "models": []},
            }
        ),
        now=NOW,
    )
    cx_route = json.dumps({"product": "codex", "endpoint": "ep-abcdef012345"})
    s8_view = service.resolve_quota_view(OWNER, "krill", cx_route, NOW)
    assert s8_view is not None and s8_view.group is not None
    assert s8_view.deciding_window == "card"
    assert s8_view.windows[0].remaining_pct == 3.0

    # Make codex-pro usable and set krill member reserve 4% on card -> krill held, codex-pro wins.
    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 10,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 40.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW + 10,
    )
    service.preferences.replace_session_choice(
        OWNER,
        {"limits": {"krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}}}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    s9_view = service.resolve_quota_view(OWNER, "krill", cx_route, NOW + 10)
    assert s9_view is not None and s9_view.group is not None
    assert s9_view.group.pick == "codex-pro"
    assert s9_view.group.pick_disagrees is True
    assert s9_view.deciding_window == "weekly"


def test_s5_metadata_only_group_heartbeat_in_codex_status(db_uri):
    service = service_with_store(db_uri)
    later = NOW + 8 * 86400
    service.report_account(
        OWNER,
        "cx-meta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "source": "cx-router",
                "account_group": {"members": [{"account_id": "m-codex"}]},
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "cx-meta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "fresh_until": later + 300,
                "source": "cx-router",
                "account_group": {"members": [{"account_id": "m-codex"}]},
            }
        ),
        now=later,
    )
    service.report_account(
        OWNER,
        "m-codex",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 25.0,
                        "window_minutes": 10080,
                        "resets_at": later + 3 * 86400,
                    }
                ],
            }
        ),
        now=later,
    )
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"cx": "cx-meta"}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    limits = service.codex_rate_limits_for_session(
        owner_id=OWNER, host_id=HOST, model="cx/gpt-5", now=later
    )["provider_usage_limits"]
    assert limits is not None
    assert limits["pool"] == "cx-meta"
    assert limits["windows"][0]["used_percent"] == 25.0
    assert limits["windows"][0]["duration_mins"] == 10080


def test_s5_review_guards_tile_line_sticky_liveness_and_tie_breaks(db_uri):
    service = service_with_store(db_uri)
    # 1. Usable group with full non-deciding monthly window + members_unread group in tile_line.
    service.report_account(
        OWNER,
        "m-pin",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "claude",
                "pinned_window": "weekly",
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 40.0,
                        "resets_at": NOW + 4 * 86400,
                    },
                    {
                        "id": "monthly",
                        "kind": "monthly",
                        "percent_used": 100.0,
                        "resets_at": NOW + 10 * 86400,
                    },
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "grp-pin",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "account_group": {"members": [{"account_id": "m-pin"}]},
            }
        ),
        now=NOW,
    )
    pin_reading = service.pool_readings(QuotaContext(OWNER, None), now=NOW)["grp-pin"]
    assert tile_line(TileLimits(), pin_reading, None, NOW).state == "ok"

    service.report_account(
        OWNER,
        "grp-unread-mix",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "account_group": {
                    "members": [{"account_id": "m-full"}, {"account_id": "missing"}]
                },
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "m-full",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 100.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    unread_mix = service.pool_readings(QuotaContext(OWNER, None), now=NOW)["grp-unread-mix"]
    assert tile_line(TileLimits(), unread_mix, None, NOW).state == "unknown"

    # 2 & 8. Sticky membership past 7d without group report + metadata heartbeat does not fake
    # fresh quota observations when member has no windows.
    service.report_account(
        OWNER,
        "grp-sticky",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "account_group": {"pick": "m-pin", "members": [{"account_id": "m-pin"}]},
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "grp-noquota",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 20,
                "account_group": {"members": [{"account_id": "never-pushed"}]},
            }
        ),
        now=NOW + 20,
    )
    noquota_tile = service.pool_readings(QuotaContext(OWNER, None), now=NOW + 20)["grp-noquota"]
    assert noquota_tile._pool_observations in (None, (False, None))

    # 1 (cont). Fresh router hold on all members with expired member quota still returns
    # exhausted in tile_line even when a reserve is configured; unknown keeps its reason.
    service.report_account(
        OWNER,
        "m-old-quota",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW - 3000,
                "fresh_until": NOW - 2400,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "grp-held-stale-quota",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "account_group": {
                    "members": [
                        {
                            "account_id": "m-old-quota",
                            "available": False,
                            "available_at": NOW + 1800,
                        }
                    ]
                },
            }
        ),
        now=NOW,
    )
    held_stale_tile = service.pool_readings(QuotaContext(OWNER, None), now=NOW)[
        "grp-held-stale-quota"
    ]
    res_limits = TileLimits(reserve=Reserve(mode="total", window="weekly", pct=10.0))
    held_line = tile_line(res_limits, held_stale_tile, None, NOW)
    assert held_line.state == "exhausted"
    assert held_line.clears_at == NOW + 1800
    assert tile_line(res_limits, unread_mix, None, NOW).reason == "members_unread"

    later = NOW + 8 * 86400
    service.report_account(
        OWNER,
        "m-pin",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "product": "claude",
                "pinned_window": "weekly",
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 25.0,
                        "resets_at": later + 4 * 86400,
                    }
                ],
            }
        ),
        now=later,
    )
    sticky_view = account(service.overview(OWNER, now=later), "grp-sticky")
    assert sticky_view.state == "ok"
    assert sticky_view.group is not None and sticky_view.group.pick_source == "soonest_reset"
    assert "grp-sticky" in account(service.overview(OWNER, now=later), "m-pin").member_of

    # 3. Rejected child group makes parent group classify child as unread.
    service.report_account(
        OWNER,
        "child-rej",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "account_group": {"members": [{"account_id": "m-pin"}]},
            }
        ),
        now=later,
    )
    service.report_account(
        OWNER,
        "child-rej",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later + 1,
                "fresh_until": later + 60,
                "quota_source_rejection": {"last_valid_at": later, "reason": "bad"},
            }
        ),
        now=later + 1,
    )
    service.report_account(
        OWNER,
        "parent-rej",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later + 1,
                "account_group": {"members": [{"account_id": "child-rej"}]},
            }
        ),
        now=later + 1,
    )
    parent_tile = service.pool_readings(QuotaContext(OWNER, None), now=later + 1)["parent-rej"]
    assert parent_tile.state == "unknown"
    assert parent_tile.reason == "no_member_reading"


def test_s5_route_strict_parsing_codex_parity_native_host_and_krill_tie(db_uri):
    service = service_with_store(db_uri)
    ep = "ep-112233445566"
    # 4 & 6. Product equality required, provider slot endpoint decoded, models matched on model id,
    # and native fallback respects host scoping + populates RouteView.
    service.report_account(
        OWNER,
        "cx-ep",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "route": {"product": "codex", "endpoint": ep, "models": []},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 30.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "ag-gem",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "route": {"product": "antigravity", "models": ["gemini-"]},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "ag-catch",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "route": {"product": "antigravity", "models": []},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 50.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    # Product-less route never wildcards a claim; [HOST, "codex", ep] matches ep;
    # gemini-relay/claude-sonnet matches catch-all instead of models=["gemini-"].
    assert service.resolve_quota_view(OWNER, "fallback", "gpt-5", NOW) is None
    assert (
        service.resolve_quota_view(OWNER, "fb", json.dumps([HOST, "codex", ep]), NOW).id == "cx-ep"
    )  # type: ignore[union-attr]
    ag_res = service.resolve_quota_view(
        OWNER, "fb", json.dumps([HOST, "antigravity", "gemini-relay/claude-sonnet"]), NOW
    )
    assert ag_res is not None and ag_res.id == "ag-catch"

    # Host B native claude snapshot must not satisfy a host A native or linked-account lookup.
    service.report(OWNER, "b" * 32, "claude", snapshot(used=15), now=NOW)
    service.report_account(
        OWNER,
        "cl-linked",
        UsageReportV2.model_validate(
            {"schema_version": 2, "observed_at": NOW, "product": "claude"}
        ),
        now=NOW,
    )
    assert (
        service.resolve_quota_view(
            OWNER, "claude", json.dumps({"product": "claude", "host_id": HOST}), NOW
        )
        is None
    )
    linked_host_a = service.resolve_quota_view(
        OWNER, "cl-linked", json.dumps({"product": "claude", "host_id": HOST}), NOW
    )
    assert linked_host_a is not None and linked_host_a.windows == []
    host_b_native = service.resolve_quota_view(
        OWNER, "claude", json.dumps({"product": "claude", "host_id": "b" * 32}), NOW
    )
    assert host_b_native is not None and host_b_native.route is not None
    assert host_b_native.windows[0].remaining_pct == 85

    # Explicit registered opencode product is preserved for route matching.
    service.report_account(
        OWNER,
        "oc-pool",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 600,
                "route": {"product": "opencode", "models": []},
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW,
    )
    oc_res = service.resolve_quota_view(OWNER, "fb", json.dumps({"product": "opencode"}), NOW)
    assert oc_res is not None and oc_res.id == "oc-pool"

    # 7. Equal-reset tie-breaker matches between implicit and explicit Krill (lowest used % wins).
    for prefix, use_group in (("imp", False), ("exp", True)):
        # Push into separate owners on the same migrated db_uri for isolation.
        own = f"{OWNER}-{prefix}"
        for idx, used_amt in enumerate((80, 10)):
            service.report_account(
                own,
                f"gw-{idx:028x}",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": NOW,
                        "source": "krill",
                        "windows": [
                            {
                                "id": "card",
                                "kind": "weekly",
                                "used_value": used_amt,
                                "limit_value": 100,
                                "unit": "USD",
                                "resets_at": NOW + 2 * 86400,
                            }
                        ],
                    }
                ),
                now=NOW,
            )
        payload: dict[str, object] = {
            "schema_version": 2,
            "observed_at": NOW,
            "source": "krill",
            "windows": [
                {
                    "id": "card",
                    "kind": "other",
                    "used_value": 90,
                    "limit_value": 200,
                    "unit": "USD",
                    "resets_at": NOW + 2 * 86400,
                }
            ],
        }
        if use_group:
            payload["account_group"] = {
                "members": [{"account_id": f"gw-{i:028x}"} for i in range(2)]
            }
        service.report_account(own, "krill", UsageReportV2.model_validate(payload), now=NOW)
        assert account(service.overview(own, now=NOW), "krill").windows[0].percent_used == 10.0

    # 5. Official Codex group (members_unread at T+20) vs native snapshot at T+20 (equal ts) agree.
    codex_own = f"{OWNER}-codex-group"
    service.report_account(
        codex_own,
        "codex-default",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 20,
                "product": "codex",
                "account_group": {
                    "members": [{"account_id": "m-exhausted"}, {"account_id": "m-missing"}]
                },
            }
        ),
        now=NOW + 20,
    )
    service.report_account(
        codex_own,
        "m-exhausted",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 20,
                "windows": [
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 100.0,
                        "resets_at": NOW + 86400,
                    }
                ],
            }
        ),
        now=NOW + 20,
    )
    native = {
        "captured_at": NOW + 20,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 10.0,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 1800,
                    }
                ],
            }
        ],
    }
    service.host_registry = SimpleNamespace(
        get=lambda *_, **__: SimpleNamespace(
            owner=codex_own, hello=SimpleNamespace(codex_rate_limits=native)
        )
    )
    _, q = service.quotas(QuotaContext(codex_own, HOST, product="codex"), now=NOW + 20)
    status = service.codex_rate_limits_for_session(
        owner_id=codex_own, host_id=HOST, native_snapshot=native, now=NOW + 20
    )
    assert q["codex"].state == "unknown"
    assert status["rate_limits"] is None
    assert status["provider_usage_limits"] is None


def test_s5_r2_sticky_cap_exhausted_krill_parity_and_inline_observations(db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    service = service_with_store(db_uri)
    later = NOW + 8 * 86400
    # 2. Sticky group (member active at day 8, group last pushed day 0) counts toward 32 cap.
    service.report_account(
        OWNER,
        "grp-cap",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "account_group": {"members": [{"account_id": "m-live"}]},
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "m-live",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": later,
                "windows": [
                    {"id": "w", "kind": "weekly", "percent_used": 10.0, "resets_at": later + 86400}
                ],
            }
        ),
        now=later,
    )
    for idx in range(30):
        service.report_account(
            OWNER,
            f"slot-{idx}",
            UsageReportV2.model_validate(
                {"schema_version": 2, "observed_at": later, "windows": []}
            ),
            now=later,
        )
    with pytest.raises(UsageAccountLimitError):
        service.report_account(
            OWNER,
            "slot-over",
            UsageReportV2.model_validate(
                {"schema_version": 2, "observed_at": later, "windows": []}
            ),
            now=later,
        )

    # 7. Equal-reset exhausted Krill cards pick identical window duration in both modes.
    for prefix, use_group in (("imp-exh", False), ("exp-exh", True)):
        own = f"{OWNER}-{prefix}"
        kinds = [("monthly", 120), ("weekly", 100)]
        for idx, (kind, used_amt) in enumerate(kinds):
            service.report_account(
                own,
                f"gw-{idx:028x}",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": NOW,
                        "source": "krill",
                        "windows": [
                            {
                                "id": "card",
                                "kind": kind,
                                "used_value": used_amt,
                                "limit_value": 100,
                                "unit": "USD",
                                "resets_at": NOW + 86400,
                            }
                        ],
                    }
                ),
                now=NOW,
            )
        payload: dict[str, object] = {
            "schema_version": 2,
            "observed_at": NOW,
            "source": "krill",
            "windows": [
                {
                    "id": "card",
                    "kind": "other",
                    "used_value": 220,
                    "limit_value": 200,
                    "unit": "USD",
                    "resets_at": NOW + 86400,
                }
            ],
        }
        if use_group:
            payload["account_group"] = {
                "members": [{"account_id": f"gw-{i:028x}"} for i in range(2)]
            }
        service.report_account(own, "krill", UsageReportV2.model_validate(payload), now=NOW)
        assert account(service.overview(own, now=NOW), "krill").windows[0].kind == "monthly"
        resolved_krill = service.resolve_quota_view(own, "krill", None, NOW)
        assert resolved_krill is not None and resolved_krill.windows[0].kind == "monthly"

    # 8. Inline member carrying windows records reserve observation time (and expires when stale).
    own_inline = f"{OWNER}-inline-obs"
    service.report_account(
        own_inline,
        "grp-inline",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 300,
                "account_group": {
                    "members": [
                        {
                            "inline_id": "il-1",
                            "windows": [
                                {
                                    "id": "weekly",
                                    "kind": "weekly",
                                    "percent_used": 25.0,
                                    "resets_at": NOW + 4 * 86400,
                                }
                            ],
                        }
                    ]
                },
            }
        ),
        now=NOW,
    )
    fresh_inline = service.pool_readings(QuotaContext(own_inline, None), now=NOW)["grp-inline"]
    assert fresh_inline._pool_observations == (True, float(NOW))
    stale_inline = service.pool_readings(QuotaContext(own_inline, None), now=NOW + 400)[
        "grp-inline"
    ]
    assert stale_inline._pool_observations == (False, float(NOW))


@pytest.mark.asyncio
async def test_s5_review_round2_fixes_mixed_admission_source_balance_and_scale(
    db_uri, monkeypatch
):
    from datetime import UTC, datetime

    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.server.session_choice import state_for as choice_state_for
    from omnigent.usage.contract import (
        GroupView,
        UsageAccountView,
        UsageBalance,
        UsageWindowView,
    )

    app, service, _ = _setup_app(db_uri)
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    obs_iso = datetime.fromtimestamp(NOW, tz=UTC).isoformat()
    valid_iso = datetime.fromtimestamp(NOW + 300, tz=UTC).isoformat()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Mixed Batch 73 report (account_group + excluded pool_admission) succeeds atomically.
        mixed = await client.put(
            "/v1/me/usage/accounts/mixed-grp",
            json={
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 300,
                "source": "ag-router",
                "account_group": {"members": [{"inline_id": "m-1"}]},
                "pool_admission": {
                    "schemaVersion": 1,
                    "observations": [
                        {
                            "host": HOST,
                            "pool": "gemini",
                            "admission": "ready",
                            "observedAt": obs_iso,
                            "validUntil": valid_iso,
                            "retryAt": None,
                        }
                    ],
                },
            },
        )
        assert mixed.status_code == 200, mixed.text
        recorded_adm = choice_state_for(app).pool_admission.active(
            RESERVED_USER_LOCAL, NOW + 10, host=HOST
        )
        assert len(recorded_adm) == 1 and recorded_adm[0].pool == "gemini"
        # Windows-only report from another source keeps group.source & source_at intact.
        win_only = await client.put(
            "/v1/me/usage/accounts/mixed-grp",
            json={
                "schema_version": 2,
                "observed_at": NOW + 10,
                "source": "native-reader",
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 10.0,
                        "resets_at": NOW + 3600,
                    }
                ],
            },
        )
        assert win_only.status_code == 200, win_only.text
        grp_view = account(service.overview(RESERVED_USER_LOCAL, now=NOW + 10), "mixed-grp")
        assert grp_view.source == "ag-router"
        assert grp_view.source_at == NOW
        assert grp_view.group is not None and grp_view.group.source == "ag-router"

        # Invalid mixed pool_admission (one valid + one invalid item) rejects atomically.
        bad = await client.put(
            "/v1/me/usage/accounts/mixed-bad",
            json={
                "schema_version": 2,
                "observed_at": NOW,
                "source": "ag-router",
                "account_group": {"members": [{"inline_id": "m-bad"}]},
                "pool_admission": {
                    "schemaVersion": 1,
                    "observations": [
                        {
                            "host": HOST,
                            "pool": "claude-gpt",
                            "admission": "unavailable",
                            "reason": "agrouter-exhausted",
                            "observedAt": obs_iso,
                            "validUntil": valid_iso,
                            "retryAt": None,
                        },
                        {
                            "host": "",
                            "pool": "gemini",
                            "admission": "ready",
                            "observedAt": obs_iso,
                            "validUntil": valid_iso,
                            "retryAt": None,
                        },
                    ],
                },
            },
        )
        assert bad.status_code == 422
        assert all(
            acc.id != "mixed-bad"
            for acc in service.overview(RESERVED_USER_LOCAL, now=NOW).accounts
        )
        assert (
            len(
                choice_state_for(app).pool_admission.active(
                    RESERVED_USER_LOCAL, NOW + 10, host=HOST
                )
            )
            == 1
        )

    # 2. model_prefixes compares route provider component by equality (relay != relay-other).
    service.report_account(
        OWNER,
        "relay-grp",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 300,
                "source": "relay-router",
                "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["relay"]},
                "account_group": {"members": [{"inline_id": "r-1"}]},
            }
        ),
        now=NOW,
    )
    assert (
        service.resolve_quota_view(
            OWNER, "fallback", json.dumps([HOST, "codex", "relay/gpt-5"]), NOW
        ).id  # type: ignore[union-attr]
        == "relay-grp"
    )
    assert (
        service.resolve_quota_view(
            OWNER, "fallback", json.dumps([HOST, "codex", "relay-other/gpt-5"]), NOW
        )
        is None
    )

    # 3. Exhausted group reading stays exhausted even with a stale legacy positive balance.
    exhausted_grp = UsageAccountView(
        id="grp-bal",
        kind="account",
        display_name="grp-bal",
        state="exhausted",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="5h",
                kind="session",
                percent_used=100.0,
                remaining_pct=0.0,
                resets_at=NOW + 600,
                state="exhausted",
            )
        ],
        balances=[UsageBalance(id="b1", label="Legacy", remaining=5.0, unit="USD")],
        balance_freshness="fresh",
        group=GroupView(declared_by="router", usable=0, total=1, next_available_at=NOW + 600),
    )
    line = tile_line(TileLimits(), exhausted_grp, None, NOW)
    assert line.state == "exhausted"
    assert line.clears_at == NOW + 600

    indefinite_grp = exhausted_grp.model_copy(
        update={
            "group": GroupView(declared_by="router", usable=0, total=1, next_available_at=None)
        }
    )
    indef_line = tile_line(TileLimits(), indefinite_grp, None, NOW)
    assert indef_line.state == "exhausted"
    assert indef_line.clears_at is None

    # 4. Single-pool resolve_quota_view stays O(selected) regardless of unrelated pools.
    scale_owner = f"{OWNER}-scale"
    service.report_account(
        scale_owner,
        "target-pool",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 20.0,
                        "resets_at": NOW + 3600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    calls = 0
    orig_reported = service._reported_account

    def counting_reported(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_reported(*args, **kwargs)

    monkeypatch.setattr(service, "_reported_account", counting_reported)
    assert service.resolve_quota_view(scale_owner, "target-pool", None, NOW) is not None
    assert calls == 1

    for idx in range(15):
        service.report_account(
            scale_owner,
            f"unrelated-{idx}",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "windows": [
                        {
                            "id": "5h",
                            "kind": "session",
                            "percent_used": 10.0,
                            "resets_at": NOW + 3600,
                        }
                    ],
                }
            ),
            now=NOW,
        )
    calls = 0
    assert service.resolve_quota_view(scale_owner, "target-pool", None, NOW) is not None
    assert calls == 1


def test_windows_for_model_tile_line_and_account_group_view_model_scoping():
    from omnigent.quota_pace import QuotaTiers
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.account_groups import account_group_view, windows_for_model
    from omnigent.usage.contract import (
        AccountGroupSection,
        GroupMember,
        UsageAccountView,
        UsageWindowView,
    )

    shared_7d = UsageWindowView(
        id="codex-secondary",
        kind="weekly",
        percent_used=40.0,
        remaining_pct=60.0,
        window_minutes=10080,
        resets_at=NOW + 86400,
        state="ok",
    )
    spark_5h = UsageWindowView(
        id="codex_spark-primary",
        kind="session",
        percent_used=100.0,
        remaining_pct=0.0,
        window_minutes=300,
        resets_at=NOW + 3600,
        state="exhausted",
        models=["codex-spark", "codex_spark"],
    )
    account = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Codex Pro",
        product="codex",
        state="exhausted",
        deciding_window="codex_spark-primary",
        freshness="fresh",
        read_at=NOW,
        windows=[shared_7d, spark_5h],
    )
    filtered, had_any = windows_for_model(account.windows, "cxrouter/gpt-6.2-sol")
    assert had_any is True
    assert [w.id for w in filtered] == ["codex-secondary"]

    limits = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "codex-secondary", "stopPct": 4.0}}
    )
    assert (
        tile_line(limits, account, None, NOW, candidate_model="cxrouter/gpt-6.2-sol").state == "ok"
    )
    assert (
        tile_line(limits, account, None, NOW, candidate_model="gpt-5.3-codex-spark").state
        == "exhausted"
    )

    decl = AccountGroupSection(members=[GroupMember(account_id="codex-pro")], pick="codex-pro")
    grp_other = account_group_view(
        "codex-router",
        decl,
        {"codex-pro": account},
        router_fresh=True,
        now=NOW,
        tiers=QuotaTiers(),
        model="gpt-6.2-sol",
    )
    assert grp_other.state == "ok"
    assert grp_other.group is not None and grp_other.group.members[0].status == "available"

    grp_spark = account_group_view(
        "codex-router",
        decl,
        {"codex-pro": account},
        router_fresh=True,
        now=NOW,
        tiers=QuotaTiers(),
        model="gpt-5.3-codex-spark",
    )
    assert grp_spark.state == "exhausted"
    assert grp_spark.group is not None and grp_spark.group.members[0].status == "exhausted"

    # Only spark window exists -> other model evaluates unknown, never exhausted.
    spark_only = account.model_copy(
        update={
            "state": "ok",
            "windows": [
                spark_5h.model_copy(
                    update={"percent_used": 0.0, "remaining_pct": 100.0, "state": "ok"}
                )
            ],
        }
    )
    empty_proj = tile_line(TileLimits(), spark_only, None, NOW, candidate_model="gpt-6.2-sol")
    assert (empty_proj.state, empty_proj.reason) == ("unknown", "no_matching_model_window")
    grp_empty = account_group_view(
        "codex-router",
        decl,
        {"codex-pro": spark_only},
        router_fresh=True,
        now=NOW,
        tiers=QuotaTiers(),
        model="gpt-6.2-sol",
    )
    assert grp_empty.group is not None and grp_empty.group.members[0].status == "unread"


def test_shared_reserve_helper_matches_floor_off_exempt_and_retained_grace():
    from omnigent.quota_pace import QuotaTiers
    from omnigent.server.session_choice import FloorOff, TileLimits
    from omnigent.usage.account_groups import account_group_view, evaluate_window_reserve
    from omnigent.usage.contract import (
        AccountGroupSection,
        GroupMember,
        UsageAccountView,
        UsageWindowView,
    )

    win_card = UsageWindowView(
        id="card",
        kind="other",
        percent_used=99.0,
        remaining_pct=1.0,
        state="low",
        window_minutes=10080,
        resets_at=NOW + 86400,
    )
    krill_view = UsageAccountView(
        id="krill",
        kind="account",
        display_name="Krill",
        state="low",
        freshness="fresh",
        read_at=NOW - 10,
        windows=[win_card],
    )
    limits = TileLimits.model_validate(
        {
            "reserve": {"mode": "total", "window": "card", "pct": 4.0},
            "reserveExempt": ["debug"],
        }
    )
    decl = AccountGroupSection(
        members=[GroupMember(account_id="krill"), GroupMember(account_id="official")],
        pick="official",
    )
    official_view = UsageAccountView(
        id="official",
        kind="account",
        display_name="Official",
        state="ok",
        freshness="fresh",
        read_at=NOW - 10,
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                percent_used=32.0,
                remaining_pct=68.0,
                state="ok",
                window_minutes=10080,
                resets_at=NOW + 86400,
            )
        ],
    )
    # 1. Normal mode: 1% <= 4% holds krill in both helper and account_group_view.
    res_held = evaluate_window_reserve(
        limits,
        krill_view,
        NOW,
        floor_off=None,
        work_type_id="work",
    )
    assert res_held.held is True
    assert res_held.clears_at == NOW + 86400
    grp_held = account_group_view(
        "codex-router",
        decl,
        {"krill": krill_view, "official": official_view},
        router_fresh=True,
        member_limits={"krill": limits},
        now=NOW,
        tiers=QuotaTiers(),
        work_type_id="work",
    )
    by_m = {m.id: m for m in grp_held.group.members}
    assert by_m["krill"].status == "held"
    assert by_m["krill"].available_at == NOW + 86400

    # 2. reserve_exempt work type releases warn-line hold on krill.
    grp_exempt = account_group_view(
        "codex-router",
        decl,
        {"krill": krill_view, "official": official_view},
        router_fresh=True,
        member_limits={"krill": limits},
        now=NOW,
        tiers=QuotaTiers(),
        work_type_id="debug",
    )
    by_m_ex = {m.id: m for m in grp_exempt.group.members}
    assert by_m_ex["krill"].status == "available"

    # 3. Active manual floor_off on krill releases warn-line hold too.
    floor_manual = FloorOff(until="manual")
    grp_floor = account_group_view(
        "codex-router",
        decl,
        {"krill": krill_view, "official": official_view},
        router_fresh=True,
        member_limits={"krill": limits},
        member_floors={"krill": floor_manual},
        now=NOW,
        tiers=QuotaTiers(),
        work_type_id="work",
    )
    by_m_fl = {m.id: m for m in grp_floor.group.members}
    assert by_m_fl["krill"].status == "available"


def test_f2_multihost_unified_group_host_picks_and_route_host_ids(db_uri):
    from pydantic import ValidationError

    from omnigent.usage.contract import AccountGroupSection, RouteClaim

    with pytest.raises(ValidationError):
        AccountGroupSection.model_validate(
            {
                "hosts": ["tmb", "hds"],
                "host_picks": {"tmb": "unknown-member"},
                "members": [{"account_id": "gw-tr1"}],
            }
        )
    with pytest.raises(ValidationError):
        AccountGroupSection.model_validate(
            {
                "hosts": ["tmb"],
                "host_picks": {"hds": "gw-tr1"},
                "members": [{"account_id": "gw-tr1"}],
            }
        )
    multi_claim = RouteClaim.model_validate(
        {"product": "antigravity", "host_ids": ["tmb", "hds", "tmb"], "launcher": True}
    )
    assert multi_claim.host_ids == ["tmb", "hds"]

    service = service_with_store(db_uri)
    win = [
        {
            "id": "weekly",
            "kind": "weekly",
            "percent_used": 25.0,
            "window_minutes": 10080,
            "resets_at": NOW + 86400,
        }
    ]
    for mid, host in (("gw-tr1", "tmb"), ("gw-tr2", "hds")):
        service.report_account(
            OWNER,
            mid,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "fresh_until": NOW + 3600,
                    "product": "antigravity",
                    "host_id": host,
                    "source": "ag-router",
                    "windows": win,
                }
            ),
            now=NOW,
        )
    service.report_account(
        OWNER,
        "gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "product": "antigravity",
                "host_id": "tmb",
                "source": "ag-router",
                "account_group": {
                    "bucket": "gemini",
                    "hosts": ["tmb", "hds"],
                    "host_picks": {"tmb": "gw-tr1", "hds": "gw-tr2"},
                    "members": [{"account_id": "gw-tr1"}, {"account_id": "gw-tr2"}],
                },
                "route": {
                    "product": "antigravity",
                    "host_ids": ["tmb", "hds"],
                    "launcher": True,
                    "models": ["gemini-"],
                },
            }
        ),
        now=NOW,
    )

    tmb_readings = service.pool_readings(QuotaContext(OWNER, "tmb"), now=NOW)
    hds_readings = service.pool_readings(QuotaContext(OWNER, "hds"), now=NOW)
    other_readings = service.pool_readings(QuotaContext(OWNER, "other-host"), now=NOW)
    assert tmb_readings["gemini"].group is not None
    assert tmb_readings["gemini"].group.pick == "gw-tr1"
    assert hds_readings["gemini"].group is not None
    assert hds_readings["gemini"].group.pick == "gw-tr2"
    assert hds_readings["gemini"].source_host is None
    assert "gemini" not in other_readings

    res_tmb = service.resolve_quota(
        OWNER,
        "gemini",
        None,
        NOW,
        host_id="tmb",
        product="antigravity",
        model="gemini-3-pro",
        is_launcher=True,
    )
    res_hds = service.resolve_quota(
        OWNER,
        "gemini",
        None,
        NOW,
        host_id="hds",
        product="antigravity",
        model="gemini-3-pro",
        is_launcher=True,
    )
    assert res_tmb.matched_claim is True and res_tmb.view is not None
    assert res_tmb.view.group is not None and res_tmb.view.group.pick == "gw-tr1"
    assert res_hds.matched_claim is True and res_hds.view is not None
    assert res_hds.view.group is not None and res_hds.view.group.pick == "gw-tr2"


def test_m4_retained_reserve_respects_model_and_period_filter():
    from omnigent.server.session_choice import TileLimits
    from omnigent.usage.account_groups import evaluate_window_reserve
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    limits = TileLimits.model_validate(
        {"reserve": {"mode": "total", "pct": 10, "stopPct": 5, "window": "7d"}}
    )
    spark_retained = UsageWindowView(
        id="7d",
        kind="weekly_model",
        label="GPT-5.3-Codex-Spark 7d",
        state="tight",
        remaining_pct=1.0,
        window_minutes=10080,
        resets_at=NOW + 86400,
        models=["gpt-5.3-codex-spark"],
    )
    reading = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Codex Pro",
        state="ok",
        freshness="old",
        read_at=NOW - 4000,
        windows=[
            UsageWindowView(
                id="5h",
                kind="session",
                label="5h",
                state="ok",
                remaining_pct=80.0,
                window_minutes=300,
                resets_at=NOW + 3600,
            )
        ],
    )
    reading._retained_windows["7d"] = (spark_retained, float(NOW - 3000))

    decision = evaluate_window_reserve(
        limits,
        reading,
        NOW,
        candidate_model="gpt-5",
    )
    assert decision.held is False


def test_ag_acp_target_matches_antigravity_route_claim_and_other_products_do_not(db_uri):
    service = service_with_store(db_uri)
    win_tmb = [
        {
            "id": "5h",
            "kind": "session",
            "percent_used": 25.0,
            "window_minutes": 300,
            "resets_at": NOW + 3600,
        }
    ]
    win_hds = [
        {
            "id": "5h",
            "kind": "session",
            "percent_used": 40.0,
            "window_minutes": 300,
            "resets_at": NOW + 3600,
        }
    ]
    for mid, host, windows in (
        ("gw-gem-a", "host-a", win_tmb),
        ("gw-gem-b", "host-b", win_hds),
        ("gw-cl-a", "host-a", win_tmb),
        ("gw-cl-b", "host-b", win_hds),
    ):
        service.report_account(
            OWNER,
            mid,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "fresh_until": NOW + 3600,
                    "product": "antigravity",
                    "host_id": host,
                    "source": "ag-router",
                    "windows": windows,
                }
            ),
            now=NOW,
        )
    service.report_account(
        OWNER,
        "gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "product": "antigravity",
                "host_id": "host-a",
                "source": "ag-router",
                "account_group": {
                    "bucket": "gemini",
                    "hosts": ["host-a", "host-b"],
                    "host_picks": {"host-a": "gw-gem-a", "host-b": "gw-gem-b"},
                    "members": [{"account_id": "gw-gem-a"}, {"account_id": "gw-gem-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "host_ids": ["host-a", "host-b"],
                    "launcher": True,
                    "models": ["gemini-"],
                },
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "claude-gpt",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "product": "antigravity",
                "host_id": "host-a",
                "source": "ag-router",
                "account_group": {
                    "bucket": "claude-gpt",
                    "hosts": ["host-a", "host-b"],
                    "host_picks": {"host-a": "gw-cl-a", "host-b": "gw-cl-b"},
                    "members": [{"account_id": "gw-cl-a"}, {"account_id": "gw-cl-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "host_ids": ["host-a", "host-b"],
                    "launcher": True,
                    "models": [],
                },
            }
        ),
        now=NOW,
    )

    for host, gem_pick, cl_pick, gem_rem in (
        ("host-a", "gw-gem-a", "gw-cl-a", 75.0),
        ("host-b", "gw-gem-b", "gw-cl-b", 60.0),
    ):
        gem_res = service.resolve_quota(
            OWNER,
            "gemini",
            json.dumps([host, "ag-acp", "launcher"]),
            NOW,
            host_id=host,
            product="ag-acp",
            model="gemini-3-pro",
            is_launcher=True,
        )
        assert gem_res.matched_claim is True
        assert gem_res.view is not None and gem_res.view.id == "gemini"
        assert gem_res.view.group is not None and gem_res.view.group.pick == gem_pick
        assert gem_res.view.windows[0].remaining_pct == pytest.approx(gem_rem)

        cl_res = service.resolve_quota(
            OWNER,
            "claude-gpt",
            json.dumps({"product": "ag-acp", "host_id": host, "launcher": True}),
            NOW,
            host_id=host,
            model="claude-sonnet-4-6",
            is_launcher=True,
        )
        assert cl_res.matched_claim is True
        assert cl_res.view is not None and cl_res.view.id == "claude-gpt"
        assert cl_res.view.group is not None and cl_res.view.group.pick == cl_pick

        array_only = service.resolve_quota(
            OWNER,
            "gemini",
            json.dumps([host, "ag-acp", "launcher"]),
            NOW,
            host_id=host,
            model="gemini-3-pro",
            is_launcher=True,
        )
        assert array_only.matched_claim is True
        assert array_only.view is not None and array_only.view.id == "gemini"

    for other_product in ("codex", "claude", "opencode", "acp:other"):
        miss = service.resolve_quota(
            OWNER,
            "unmatched-pool",
            json.dumps(["host-a", other_product, "launcher"]),
            NOW,
            host_id="host-a",
            product=other_product,
            model="gemini-3-pro",
            is_launcher=True,
        )
        assert miss.matched_claim is False, other_product
        assert miss.view is None, other_product

    # Dict route without inline host_id still uses effective_host capabilities,
    # and explicit host_id overrides inline host_id for capability checks.
    service.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(
                owner=OWNER,
                hello=SimpleNamespace(capabilities=("agy_acp_permissions:acp:custom-ag",)),
            )
            if hid == "host-a"
            else (
                SimpleNamespace(
                    owner=OWNER,
                    hello=SimpleNamespace(capabilities=()),
                )
                if hid == "host-b"
                else None
            )
        )
    )
    cap_dict_res = service.resolve_quota(
        OWNER,
        "gemini",
        json.dumps({"product": "acp:custom-ag", "launcher": True, "model": "gemini-3-pro"}),
        NOW,
        host_id="host-a",
    )
    assert cap_dict_res.matched_claim is True
    assert cap_dict_res.view is not None and cap_dict_res.view.id == "gemini"

    override_miss = service.resolve_quota(
        OWNER,
        "unmatched-pool",
        json.dumps(
            {
                "product": "acp:custom-ag",
                "host_id": "host-a",
                "launcher": True,
                "model": "gemini-3-pro",
            }
        ),
        NOW,
        host_id="host-b",
    )
    assert override_miss.matched_claim is False
    assert override_miss.view is None

    # Array route with remote non-AG ACP slug normalizes to stable "acp", matching claim.
    service.report_account(
        OWNER,
        "acp-pool",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "product": "acp",
                "host_id": "host-a",
                "route": {"product": "acp", "host_id": "host-a", "models": []},
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 10.0,
                        "window_minutes": 300,
                        "resets_at": NOW + 3600,
                    }
                ],
            }
        ),
        now=NOW,
    )
    remote_acp_agent = SimpleNamespace(
        id="remote-acp-agent-id",
        bundle_location="unused",
        operator_authored=False,
    )
    service.agent_store = SimpleNamespace(
        get=lambda aid: remote_acp_agent if aid == remote_acp_agent.id else None
    )
    service.agent_cache = SimpleNamespace(
        load_spec=lambda aid, *_a, **_kw: SimpleNamespace(
            executor=SimpleNamespace(type="omnigent", config={"harness": "acp:remotex"})
        )
    )
    remote_acp_res = service.resolve_quota(
        OWNER,
        "fallback",
        json.dumps(["host-a", remote_acp_agent.id, "default"]),
        NOW,
    )
    assert remote_acp_res.matched_claim is True
    assert remote_acp_res.view is not None and remote_acp_res.view.id == "acp-pool"
