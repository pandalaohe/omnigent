"""S3 acceptance tests for account_group and route claim push contract."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.stores.host_store import HostStore
from omnigent.usage.contract import UsageReportV2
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

        # Second catch-all bucket for same route from one publisher -> 422.
        claim_body = {
            "schema_version": 2,
            "observed_at": now,
            "source": "ag-router",
            "route": {"product": "antigravity", "launcher": True, "host_id": HOST, "models": []},
        }
        assert (
            await client.put(
                "/v1/me/usage/accounts/ag-1", json=claim_body, headers=_headers(OWNER)
            )
        ).status_code == 200
        assert (
            await client.put(
                "/v1/me/usage/accounts/ag-2", json=claim_body, headers=_headers(OWNER)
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

        # Null dissolves both sections, and older report cannot resurrect them.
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
        resp_resurrect = await client.put(
            "/v1/me/usage/accounts/pool-1",
            json={
                "schema_version": 2,
                "observed_at": now + 220,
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
