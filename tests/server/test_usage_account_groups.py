"""S3 acceptance tests for account_group and route claim push contract."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.agent_quota import QuotaContext
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.stores.host_store import HostStore
from omnigent.usage.contract import UsageReport, UsageReportV2
from tests.server.test_agent_quota import HOST, OWNER, _headers, _make_user, service_with_store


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
async def test_s3_cap_refusal_keeps_member_absent_and_group_counts(db_uri):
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
