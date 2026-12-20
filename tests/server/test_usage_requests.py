"""Tests for the per-request usage proxy and usage.request_source server config."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.server.server_config import UsageRequestSource, usage_request_source
from omnigent.server.usage_evidence import UsageEvidenceService
from omnigent.server.usage_requests import UsageRequestsError
from omnigent.stores.usage_hours_store import _ACTIVITY_MAX_AGE_S, hours_of
from omnigent.usage.contract import UsageReportV2
from tests.server import test_usage_activity
from tests.server.test_usage_activity import HOUR, NOW

OWNER = RESERVED_USER_LOCAL
service = test_usage_activity.service


class _FakeGateway:
    """In-process loopback HTTP upstream mirroring the gateway response list read."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.requests: list[tuple[str, dict[str, list[str]], str | None]] = []
        self.delay_s: float = 0.0
        self.redirect_to: str | None = None
        self.status_override: tuple[int, dict[str, Any]] | None = None
        self.known_accounts: set[str] | None = None

        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query, keep_blank_values=True)
                gateway.requests.append((parsed.path, query, self.headers.get("Authorization")))
                if gateway.delay_s > 0:
                    time.sleep(gateway.delay_s)
                if gateway.redirect_to is not None:
                    self.send_response(302)
                    self.send_header("Location", gateway.redirect_to)
                    self.end_headers()
                    return
                if gateway.status_override is not None:
                    code, payload = gateway.status_override
                    body = json.dumps(payload).encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                hour = int(query["hour"][0])
                limit = int(query.get("limit", ["20"])[0])
                accounts = sorted(set(query.get("account", [])))
                if gateway.known_accounts is not None and (set(accounts) - gateway.known_accounts):
                    self._reply(404, {"error": "unknown-account"})
                    return
                hosts = set(query.get("host", []))
                agents = set(query.get("agent", []))
                models = set(query.get("model", []))
                scope_doc = {
                    "hour": hour,
                    "account": accounts,
                    "host": sorted(hosts),
                    "agent": sorted(agents),
                    "model": sorted(models),
                }
                scope = hashlib.sha256(
                    json.dumps(scope_doc, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()[:16]

                offset = 0
                raw_cursor = query.get("cursor", [None])[0]
                if raw_cursor is not None:
                    try:
                        decoded = json.loads(
                            base64.urlsafe_b64decode(
                                raw_cursor + "=" * (-len(raw_cursor) % 4)
                            ).decode()
                        )
                    except Exception:
                        self._reply(422, {"error": "invalid-cursor"})
                        return
                    if decoded.get("scope") != scope:
                        self._reply(422, {"error": "cursor-scope-mismatch"})
                        return
                    offset = int(decoded["offset"])

                matched = []
                for row in gateway.rows:
                    if row["account"] not in accounts:
                        continue
                    if hosts and (row.get("host") or "") not in hosts:
                        continue
                    if agents:
                        row_agent = row.get("agent")
                        untagged = "" in agents and row_agent in (None, "")
                        if not untagged and row_agent not in agents:
                            continue
                    if models and (row.get("model") or "") not in models:
                        continue
                    matched.append(row)

                page = matched[offset : offset + limit]
                next_cursor = None
                if offset + limit < len(matched):
                    cursor_doc = {"v": 1, "scope": scope, "offset": offset + limit}
                    next_cursor = (
                        base64.urlsafe_b64encode(
                            json.dumps(cursor_doc, separators=(",", ":")).encode()
                        )
                        .rstrip(b"=")
                        .decode()
                    )
                self._reply(
                    200,
                    {
                        "schema": "response-page/1",
                        "hour": hour,
                        "retained_from": hour - 86400,
                        "rows": page,
                        "next_cursor": next_cursor,
                        "sections": {
                            "litellm": {"state": "ok", "reason": None},
                            "relay": {"state": "ok", "reason": None},
                        },
                    },
                )

            def _reply(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def _sample_rows(count: int = 12) -> list[dict[str, Any]]:
    return [
        {
            "id": f"req-{index:02d}",
            "source": "relay" if index % 2 == 0 else "litellm",
            "at": f"2026-11-05T11:{59 - index:02d}:12.345Z",
            "host": "host-a" if index % 2 == 0 else None,
            "agent": "codex" if index % 3 == 0 else (None if index % 3 == 1 else "claude"),
            "account": "acct-alpha" if index < 10 else "acct-beta",
            "group": "shared",
            "model": "model-alpha" if index % 2 == 0 else "model-beta",
            "model_requested": "model-alias",
            "tokens": {
                "input": 100 + index,
                "cache_read": 20,
                "cache_write": 5,
                "output": 40,
                "reasoning": 0,
            },
            "cost_usd": "0.0125",
            "cost_basis": "litellm",
            "ttft_ms": 180,
            "duration_ms": 950 + index * 10,
            "tps": 51.2,
            "status": "error" if index == 2 else "ok",
            "http_status": 429 if index == 2 else 200,
            "error_class": "rate-limit" if index == 2 else None,
            "fallback": False,
            # Simulated leaky fields that must never reach the browser.
            "prompt": "do-not-leak-prompt-body",
            "messages": [{"role": "user", "content": "secret prompt"}],
            "completion": "secret answer",
        }
        for index in range(count)
    ]


class _TestAuthProvider(AuthProvider):
    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-owner")


def _make_app(
    service,
    request_source: UsageRequestSource | None,
    auth_provider: AuthProvider | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(
            service,
            auth_provider=auth_provider,
            host_store=None,
            request_source=request_source,
        ),
        prefix="/v1",
    )
    return app


def _bound_source(base_url: str, owner: str = OWNER, **credential: str) -> UsageRequestSource:
    source = usage_request_source(
        {
            "usage": {
                "request_source": {
                    "base_url": base_url,
                    "owners": [owner],
                    "account_ids": {owner: ["acct-alpha", "not-reported"]},
                    **credential,
                }
            }
        }
    )
    assert source is not None
    return source


@pytest.mark.asyncio
async def test_requests_owner_allowlist_blocks_colliding_account(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    report = UsageReportV2(schema_version=2, observed_at=NOW)
    for owner in ("listed-owner", "other-owner"):
        service.report_account(owner, "acct-alpha", report, now=NOW)
    gateway = _FakeGateway(_sample_rows(1))
    try:
        source = _bound_source(gateway.base_url, owner="listed-owner")
        app = _make_app(service, source, _TestAuthProvider())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            request_path = f"/v1/me/usage/requests?hour={HOUR}&account=acct-alpha"
            allowed = {"x-test-owner": "listed-owner"}
            denied = {"x-test-owner": "other-owner"}
            response = await client.get(request_path, headers=allowed)
            assert response.status_code == 200
            assert [row["id"] for row in response.json()["rows"]] == ["req-00"]
            response = await client.get(request_path, headers=denied)
            assert response.status_code == 403
            assert (
                response.json()["detail"] == "Usage request records are unavailable for this owner"
            )
            assert len(gateway.requests) == 1

            for path in (
                "/v1/me/usage/analysis?group=account&range=d7",
                "/v1/me/usage/analysis/hours?group=account&range=d7&day=2026-11-05",
            ):
                for headers, configured in ((allowed, True), (denied, False)):
                    response = await client.get(path, headers=headers)
                    assert response.status_code == 200
                    assert response.json()["requests_configured"] is configured
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_requests_all_only_forwards_bound_accounts(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    report = UsageReportV2(schema_version=2, observed_at=NOW)
    for account_id in ("acct-alpha", "local-only"):
        service.report_account(OWNER, account_id, report, now=NOW)
    gateway = _FakeGateway(_sample_rows(1))
    gateway.known_accounts = {"acct-alpha"}
    try:
        source = _bound_source(gateway.base_url)
        app = _make_app(service, source)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            request_path = f"/v1/me/usage/requests?hour={HOUR}"
            response = await client.get(request_path)
            assert response.status_code == 200
            assert [row["id"] for row in response.json()["rows"]] == ["req-00"]
            assert gateway.requests[-1][1]["account"] == ["acct-alpha"]

            response = await client.get(f"{request_path}&account=local-only")
            assert response.status_code == 404
            assert response.json()["detail"] == "no_gateway_binding"
            assert len(gateway.requests) == 1
    finally:
        gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("litellm", "relay", "upstream_state", "state"),
    [
        ("expired", "expired", None, "expired"),
        ("partial", "ok", None, "partial"),
        ("unavailable", "ok", None, "partial"),
        ("over-cap", "ok", None, "partial"),
        ("ok", "ok", "partial", "partial"),
        ("ok", "ok", None, "ok"),
    ],
)
async def test_requests_reports_gateway_page_state(
    service, monkeypatch, litellm, relay, upstream_state, state
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway([])
    gateway.status_override = (
        200,
        {
            "rows": [],
            "state": upstream_state,
            "sections": {"litellm": {"state": litellm}, "relay": {"state": relay}},
        },
    )
    try:
        app = _make_app(service, _bound_source(gateway.base_url))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert response.status_code == 200
            data = response.json()
            assert data["state"] == state
            assert data["sections"]["litellm"]["state"] == litellm
            assert data["sections"]["relay"]["state"] == relay
    finally:
        gateway.close()


def test_usage_request_source_config_validation() -> None:
    assert usage_request_source({}) is None
    assert usage_request_source({"usage": {}}) is None
    assert usage_request_source({"usage": {"request_source": None}}) is None

    parsed = usage_request_source(
        {"usage": {"request_source": {"base_url": "http://127.0.0.1:18405/"}}}
    )
    assert parsed == UsageRequestSource(base_url="http://127.0.0.1:18405")
    bound = _bound_source("https://board.example.test")
    assert bound.owners == {OWNER}
    assert bound.account_ids == {OWNER: {"acct-alpha", "not-reported"}}

    with_env = usage_request_source(
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test/prefix/",
                    "credential_env": "USAGE_REQUEST_TOKEN",
                }
            }
        }
    )
    assert with_env == UsageRequestSource(
        base_url="https://board.example.test/prefix",
        credential_env="USAGE_REQUEST_TOKEN",
    )

    with_file = usage_request_source(
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test",
                    "credential_file": "/opt/work/secrets/request-token",
                }
            }
        }
    )
    assert with_file == UsageRequestSource(
        base_url="https://board.example.test",
        credential_file="/opt/work/secrets/request-token",
    )

    for bad in (
        {"usage": "bad"},
        {"usage": {"request_source": "http://127.0.0.1:18405"}},
        {"usage": {"request_source": {}}},
        {"usage": {"request_source": {"base_url": "ftp://board.example.test"}}},
        {"usage": {"request_source": {"base_url": "https://user:pass@board.example.test"}}},
        {"usage": {"request_source": {"base_url": "https://board.example.test?a=1"}}},
        {"usage": {"request_source": {"base_url": "https://board.example.test#frag"}}},
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test",
                    "token": "literal-secret-must-fail",
                }
            }
        },
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test",
                    "credential_env": "not-an-env-var",
                }
            }
        },
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test",
                    "credential_file": "relative/path",
                }
            }
        },
        {
            "usage": {
                "request_source": {
                    "base_url": "https://board.example.test",
                    "credential_env": "A_TOKEN",
                    "credential_file": "/opt/work/token",
                }
            }
        },
    ):
        with pytest.raises(ValueError) as exc:
            usage_request_source(bad)
        assert "literal-secret-must-fail" not in str(exc.value)
        assert "pass" not in str(exc.value)


@pytest.mark.parametrize(
    "invalid",
    [
        {"owners": "local"},
        {"owners": [None]},
        {"owners": [""]},
        {"owners": [" local"]},
        {"account_ids": ["acct-alpha"]},
        {"account_ids": {"other-owner": ["acct-alpha"]}},
        {"account_ids": {OWNER: "acct-alpha"}},
        {"account_ids": {OWNER: ["bad/account"]}},
    ],
)
def test_usage_request_source_rejects_invalid_owner_bindings(invalid) -> None:
    config = {"base_url": "https://board.example.test", "owners": [OWNER], **invalid}
    with pytest.raises(ValueError, match=r"usage\.request_source\.(owners|account_ids)"):
        usage_request_source({"usage": {"request_source": config}})


def test_usage_request_source_rejects_shared_account_id() -> None:
    config = {
        "base_url": "https://board.example.test",
        "owners": ["first-owner", "second-owner"],
        "account_ids": {"first-owner": ["acct-alpha"], "second-owner": ["acct-alpha"]},
        "credential_env": "TEST_USAGE_REQUEST_CREDENTIAL",
    }
    with pytest.raises(ValueError, match=r"account_ids.*acct-alpha.*multiple owners") as exc:
        usage_request_source({"usage": {"request_source": config}})
    assert config["credential_env"] not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("bindings", [{}, {"account_ids": {OWNER: []}}])
@pytest.mark.parametrize(
    "path",
    [
        "/v1/me/usage/analysis?group=account&range=d7",
        "/v1/me/usage/analysis/hours?group=account&range=d7&day=2026-11-05",
    ],
)
async def test_requests_entry_hidden_without_binding(service, monkeypatch, bindings, path) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    config = {"base_url": "https://board.example.test", "owners": [OWNER], **bindings}
    app = _make_app(service, usage_request_source({"usage": {"request_source": config}}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(path)
        assert response.status_code == 200
        assert response.json()["requests_configured"] is False


@pytest.mark.asyncio
async def test_requests_unset_returns_404_not_configured_and_flags_analysis(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    app = _make_app(service, request_source=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "not_configured"

        analysis = await client.get("/v1/me/usage/analysis?group=account&range=d7")
        assert analysis.status_code == 200
        assert analysis.json()["requests_configured"] is False

        hours = await client.get(
            "/v1/me/usage/analysis/hours?group=account&range=d7&day=2026-11-05"
        )
        assert hours.status_code == 200
        assert hours.json()["requests_configured"] is False


@pytest.mark.asyncio
async def test_requests_proxy_paging_scope_cursor_and_no_prompt_text(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    service.report_account(
        "other-user", "acct-beta", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(12))
    try:
        source = _bound_source(gateway.base_url)
        app = _make_app(service, request_source=source)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Analysis reports requests_configured=True when configured.
            hours = await client.get(
                "/v1/me/usage/analysis/hours?group=account&range=d7&day=2026-11-05"
            )
            assert hours.status_code == 200
            assert hours.json()["requests_configured"] is True

            # Page 1: 8 rows, next_cursor set, server resolved scope to OWNER's acct-alpha only.
            page1 = await client.get(f"/v1/me/usage/requests?hour={HOUR}&limit=8&tz=UTC")
            assert page1.status_code == 200, page1.text
            assert page1.headers.get("cache-control") == "private, no-store"
            body1 = page1.json()
            assert len(body1["rows"]) == 8
            assert body1["next_cursor"] is not None
            assert all(row["account"] == "acct-alpha" for row in body1["rows"])
            assert "prompt" not in page1.text
            assert "secret prompt" not in page1.text
            assert "completion" not in page1.text
            assert gateway.requests[-1][0] == "/api/v2/responses"
            assert gateway.requests[-1][1]["account"] == ["acct-alpha"]

            # Page 2 via cursor: remaining 2 rows of acct-alpha, no next_cursor.
            cursor = body1["next_cursor"]
            page2 = await client.get(
                f"/v1/me/usage/requests?hour={HOUR}&limit=8&tz=UTC&cursor={cursor}"
            )
            assert page2.status_code == 200
            body2 = page2.json()
            assert [row["id"] for row in body2["rows"]] == ["req-08", "req-09"]
            assert body2["next_cursor"] is None
            assert gateway.requests[-1][1]["account"] == ["acct-alpha"]

            # Cursor minted for unfiltered scope cannot be reused on a different filter/hour.
            mismatch = await client.get(
                f"/v1/me/usage/requests?hour={HOUR}&limit=8&host=host-a&cursor={cursor}"
            )
            assert mismatch.status_code == 422
            assert mismatch.json()["detail"] == "cursor-scope-mismatch"

            # Forged cursor for another scope fails closed under server scope.
            forged_doc = {"v": 1, "scope": "0123456789abcdef", "offset": 0}
            forged_cursor = (
                base64.urlsafe_b64encode(json.dumps(forged_doc).encode()).rstrip(b"=").decode()
            )
            forged = await client.get(
                f"/v1/me/usage/requests?hour={HOUR}&limit=8&cursor={forged_cursor}"
            )
            assert forged.status_code == 422
            assert forged.json()["detail"] == "cursor-scope-mismatch"

            # Foreign account is refused with 403 before touching upstream.
            before = len(gateway.requests)
            forbidden = await client.get(
                f"/v1/me/usage/requests?hour={HOUR}&account=acct-beta&limit=8"
            )
            assert forbidden.status_code == 403
            assert len(gateway.requests) == before

            # Empty agent= selects untagged rows and passes through cleanly.
            untagged = await client.get(f"/v1/me/usage/requests?hour={HOUR}&agent=&limit=8")
            assert untagged.status_code == 200
            assert gateway.requests[-1][1]["agent"] == [""]
            assert all(row["agent"] is None for row in untagged.json()["rows"])
            assert len(untagged.json()["rows"]) > 0
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_requests_validation_422_and_hour_bounds(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway([])
    try:
        app = _make_app(service, request_source=_bound_source(gateway.base_url))
        future_hour = hours_of(NOW) + 3600
        expired_hour = hours_of(NOW - _ACTIVITY_MAX_AGE_S) - 3600
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for query in (
                "",
                f"hour={HOUR + 1}",
                f"hour={future_hour}",
                f"hour={expired_hour}",
                f"hour={HOUR}&hour={HOUR}",
                f"hour={HOUR}&tz=Not/A_Zone",
                f"hour={HOUR}&limit=0",
                f"hour={HOUR}&limit=51",
                f"hour={HOUR}&agent=INVALID",
                f"hour={HOUR}&account=",
                f"hour={HOUR}&cursor=",
                f"hour={HOUR}&upstream=https://evil.example.test",
            ):
                resp = await client.get(f"/v1/me/usage/requests?{query}")
                assert resp.status_code == 422, (query, resp.status_code, resp.text)
            assert len(gateway.requests) == 0
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_requests_timeout_504_redirects_and_unknown_account(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(3))
    try:
        app = _make_app(service, request_source=_bound_source(gateway.base_url))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Timeout -> 504.
            gateway.delay_s = 0.25
            with monkeypatch.context() as timeout_patch:
                timeout_patch.setattr(
                    "omnigent.server.usage_requests.REQUEST_SOURCE_TIMEOUT_S", 0.08
                )
                timed_out = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert timed_out.status_code == 504
            assert timed_out.json()["detail"] == "request_source_timeout"

            # Redirect -> 502 (never followed).
            gateway.delay_s = 0.0
            gateway.redirect_to = "https://other.example.test/secret"
            redirected = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert redirected.status_code == 502
            assert "other.example.test" not in redirected.text

            # A destination that the gateway no longer recognizes has no binding.
            gateway.redirect_to = None
            gateway.known_accounts = {"some-other-gateway-account"}
            unknown = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert unknown.status_code == 404
            assert unknown.json()["detail"] == "no_gateway_binding"
    finally:
        gateway.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("file_ending", ["", "\n", "\r\n"], ids=["no-newline", "lf", "crlf"])
async def test_requests_credential_refs_and_fail_closed(
    service, monkeypatch, tmp_path, caplog, file_ending
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(2))
    try:
        # Env var credential ref.
        env_name = "TEST_USAGE_REQUEST_CRED_REF"
        monkeypatch.setenv(env_name, "fake-test-bearer-value")
        app_env = _make_app(
            service,
            request_source=_bound_source(gateway.base_url, credential_env=env_name),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_env), base_url="http://test"
        ) as client:
            resp = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert resp.status_code == 200
            assert gateway.requests[-1][2] == "Bearer fake-test-bearer-value"
            assert "fake-test-bearer-value" not in resp.text

            monkeypatch.delenv(env_name)
            missing = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert missing.status_code == 503
            assert "credential is unset or invalid" in caplog.text
            assert env_name not in caplog.text

        # File credential ref.
        cred_file = tmp_path / "request-cred"
        cred_file.write_bytes(f"fake-file-bearer-value{file_ending}".encode())
        app_file = _make_app(
            service,
            request_source=_bound_source(gateway.base_url, credential_file=str(cred_file)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_file), base_url="http://test"
        ) as client:
            resp = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert resp.status_code == 200
            assert gateway.requests[-1][2] == "Bearer fake-file-bearer-value"
            assert "fake-file-bearer-value" not in resp.text
    finally:
        gateway.close()


def test_usage_requests_error_holds_status_and_detail() -> None:
    err = UsageRequestsError(504, "request_source_timeout")
    assert err.status_code == 504
    assert err.detail == "request_source_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "value"),
    [
        ("env", "fake-malformed token"),
        ("env", " fake-malformed"),
        ("env", "fake-malformed\x01token"),
        ("env", "fake-malformed\n"),
        ("file", "fake-malformed\ttoken"),
        ("file", "fake-malformed token"),
        ("file", "fake-malformed\n\n"),
        ("file", "fake-malformed\r"),
        ("file", "fake-malformed\x81token"),
    ],
)
async def test_requests_refuses_malformed_credential(
    service, monkeypatch, tmp_path, caplog, reference, value
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    env_name = "TEST_USAGE_REQUEST_BAD_CREDENTIAL"
    gateway = _FakeGateway([])
    try:
        if reference == "env":
            monkeypatch.setenv(env_name, value)
            source = _bound_source(gateway.base_url, credential_env=env_name)
        else:
            cred_file = tmp_path / "request-cred"
            cred_file.write_bytes(value.encode())
            source = _bound_source(gateway.base_url, credential_file=str(cred_file))
        app = _make_app(service, source)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            response = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
        assert response.status_code == 503
        assert response.json()["detail"] == "Usage request credential is unavailable"
        assert not gateway.requests
        assert "fake-malformed" not in caplog.text
        assert env_name not in caplog.text
    finally:
        gateway.close()


def test_requests_config_helpers_validate_bounds() -> None:
    from omnigent.server.server_config import (
        usage_requests_body_limit,
        usage_requests_max_rows,
        usage_requests_retention_days,
    )

    assert usage_requests_retention_days({}) == 90
    assert usage_requests_retention_days({"usage": {"requests": {"retention_days": 1}}}) == 1
    assert usage_requests_retention_days({"usage": {"requests": {"retention_days": 400}}}) == 400
    for bad_days in (0, -1, 401, True, "90", 90.0):
        with pytest.raises(ValueError, match="retention_days"):
            usage_requests_retention_days({"usage": {"requests": {"retention_days": bad_days}}})

    assert usage_requests_max_rows({}) == 5000
    assert usage_requests_max_rows({"usage": {"requests": {"max_rows": 25}}}) == 25
    for bad_rows in (0, -5, True, "5000", 1.5):
        with pytest.raises(ValueError, match="max_rows"):
            usage_requests_max_rows({"usage": {"requests": {"max_rows": bad_rows}}})

    assert usage_requests_body_limit({}) == 4 * 1024 * 1024
    assert (
        usage_requests_body_limit({"usage": {"ingest": {"max_body_bytes": {"requests": 512}}}})
        == 512
    )
    for bad_bytes in (0, -1, True, "1024"):
        with pytest.raises(ValueError, match="requests"):
            usage_requests_body_limit(
                {"usage": {"ingest": {"max_body_bytes": {"requests": bad_bytes}}}}
            )


def _local_row(
    request_id: str = "req-00",
    *,
    source: str = "relay",
    account: str = "acct-alpha",
    at: str = "2026-11-05T12:15:00Z",
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": request_id,
        "source": source,
        "account": account,
        "at": at,
        "status": "ok",
        "model": "model-alpha",
        "host": "host-a",
        "agent": "codex",
        "tokens": {"input": 100, "cache_read": 20, "cache_write": 5, "output": 40, "reasoning": 0},
        "cost_usd": "0.0125",
    }
    row.update(extra)
    return row


def _make_intake_app(
    service,
    *,
    request_source: UsageRequestSource | None = None,
    auth_provider: AuthProvider | None = None,
    retention_days: int = 90,
    max_rows: int = 5000,
    body_limit: int = 4 * 1024 * 1024,
) -> FastAPI:
    from omnigent.stores.usage_requests_store import UsageRequestsStore

    assert service.hours_store is not None
    store = UsageRequestsStore(service.hours_store._storage_location)
    service.requests_store = store
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(
            service,
            auth_provider=auth_provider,
            host_store=None,
            request_source=request_source,
            requests_store=store,
            requests_retention_days=retention_days,
            requests_max_rows=max_rows,
            requests_body_limit=body_limit,
        ),
        prefix="/v1",
    )
    return app


@pytest.mark.asyncio
async def test_requests_intake_happy_path_multi_source_and_hours(service, monkeypatch) -> None:
    """Scenarios 9, 9a, 9b, 9c, and 14: push intake, read, hours, readiness, and no usage_hours."""
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    app = _make_intake_app(service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Scenario 9c: readiness probe accepts empty batch, returns 200.
        probe = await client.post("/v1/me/usage/requests", json={"rows": []})
        assert probe.status_code == 200
        assert probe.json() == {
            "accepted": 0,
            "updated": 0,
            "unchanged": 0,
            "hours": 0,
            "rejected": [],
        }

        # Scenario 9 + 9a + 9b: accept accounts with no report yet, same id across two sources,
        # unknown extra fields ignored, and HourStatus sections stored per account/hour.
        rows = [
            _local_row(
                "req-1",
                source="relay",
                account="acct-alpha",
                at="2026-11-05T12:10:00Z",
                prompt="ignored",
            ),
            _local_row("req-2", source="relay", account="acct-beta", at="2026-11-05T12:20:00Z"),
            _local_row("req-1", source="litellm", account="acct-alpha", at="2026-11-05T12:30:00Z"),
        ]
        hours = [
            {
                "account": "acct-alpha",
                "hour": HOUR,
                "sections": {
                    "relay": {"state": "ok", "reason": None},
                    "litellm": {"state": "partial", "reason": "over-cap"},
                },
            },
            {
                "account": "acct-beta",
                "hour": HOUR,
                "sections": {"relay": {"state": "ok", "reason": None}},
            },
        ]
        push = await client.post("/v1/me/usage/requests", json={"rows": rows, "hours": hours})
        assert push.status_code == 200, push.text
        assert push.json() == {
            "accepted": 3,
            "updated": 0,
            "unchanged": 0,
            "hours": 2,
            "rejected": [],
        }

        # Read across both accounts -> ordered (at DESC, id DESC), sections <account>:<name>.
        read_all = await client.get(f"/v1/me/usage/requests?hour={HOUR}&tz=UTC&limit=10")
        assert read_all.status_code == 200, read_all.text
        body = read_all.json()
        assert body["state"] == "partial"
        assert [(r["account"], r["source"], r["id"]) for r in body["rows"]] == [
            ("acct-alpha", "litellm", "req-1"),
            ("acct-beta", "relay", "req-2"),
            ("acct-alpha", "relay", "req-1"),
        ]
        assert body["sections"] == {
            "acct-alpha:litellm": {"state": "partial", "reason": "over-cap"},
            "acct-alpha:relay": {"state": "ok", "reason": None},
            "acct-beta:relay": {"state": "ok", "reason": None},
        }
        assert "ignored" not in read_all.text

        # Single-account scope uses unprefixed section names.
        read_beta = await client.get(f"/v1/me/usage/requests?hour={HOUR}&account=acct-beta")
        assert read_beta.status_code == 200
        assert read_beta.json()["state"] == "ok"
        assert read_beta.json()["sections"] == {"relay": {"state": "ok", "reason": None}}

        rows[0]["cost_usd"] = "0.0300"
        replay = await client.post("/v1/me/usage/requests", json={"rows": rows})
        assert replay.json() == {
            "accepted": 0,
            "updated": 1,
            "unchanged": 2,
            "hours": 0,
            "rejected": [],
        }

        # Scenario 14: request intake never double-counts into usage_hours / analysis.
        assert service.hours_store.read(OWNER, HOUR, HOUR + 3600) == []


@pytest.mark.asyncio
async def test_requests_intake_idempotency_batch_dedupe_and_partial_rejections(
    service, monkeypatch
) -> None:
    """Scenarios 10, 11, and 13a: idempotency, batch last-wins, and per-row rejection codes."""
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    app = _make_intake_app(service, retention_days=90)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Scenario 13a: duplicate key within same batch -> last valid row wins, counted once.
        dup_batch = {
            "rows": [
                _local_row("dup-1", cost_usd="0.0100"),
                _local_row("dup-1", cost_usd="0.0200"),
            ]
        }
        res = await client.post("/v1/me/usage/requests", json=dup_batch)
        assert res.status_code == 200
        assert res.json() == {
            "accepted": 1,
            "updated": 0,
            "unchanged": 0,
            "hours": 0,
            "rejected": [],
        }

        # Scenario 10: re-push normalized offset for same UTC instant -> unchanged.
        replay = await client.post(
            "/v1/me/usage/requests",
            json={
                "rows": [
                    _local_row("dup-1", at="2026-11-05T20:15:00+08:00", cost_usd="0.0200"),
                    _local_row("dup-1", at="2026-11-05T20:15:00+08:00", cost_usd="0.0300"),
                ]
            },
        )
        # Same batch with unchanged + updated: last wins -> updated: 1.
        assert replay.json()["updated"] == 1
        replay_exact = await client.post(
            "/v1/me/usage/requests",
            json={
                "rows": [_local_row("dup-1", at="2026-11-05T20:15:00+08:00", cost_usd="0.0300")]
            },
        )
        assert replay_exact.json() == {
            "accepted": 0,
            "updated": 0,
            "unchanged": 1,
            "hours": 0,
            "rejected": [],
        }

        # Scenario 11: mixed valid + invalid rows; valid rows succeed, bad rows get stable codes.
        mixed = {
            "rows": [
                _local_row(
                    "good-1", tokens={"input": 2**63 - 1}, http_status=2**31 - 1, cost_usd="-0"
                ),
                _local_row(""),  # invalid_id
                _local_row("bad-acct", account="-bad"),  # invalid_account
                _local_row("naive-at", at="2026-11-05T12:15:00"),  # invalid_at (missing tz)
                _local_row("future-at", at="2026-11-05T12:46:00Z"),  # future_at (> NOW + 300)
                _local_row("old-at", at="2026-01-01T00:00:00Z"),  # skipped (> 90d old)
                _local_row("bad-source", source="x" * 65),  # invalid_field:source
                _local_row("bad-status", status="timeout"),  # invalid_field:status
                _local_row("bad-tokens", tokens={"input": -1}),  # invalid_field:tokens
                _local_row("bad-cost", cost_usd="-0.5"),  # invalid_field:cost_usd
                _local_row("bad-ttft", ttft_ms=-1),  # invalid_field:ttft_ms
                _local_row("bad-duration", duration_ms=True),  # invalid_field:duration_ms
                _local_row("bad-tps", tps="fast"),  # invalid_field:tps
                _local_row("bad-http", http_status=-1),  # invalid_field:http_status
                _local_row("bad-fallback", fallback="yes"),  # invalid_field:fallback
                _local_row("bad-model", model="m" * 257),  # invalid_field:model
                _local_row("overflow-tokens", tokens={"output": 2**63}),
                _local_row("overflow-http", http_status=2**31),
                _local_row("overflow-tps", tps=10**400),
            ],
            "hours": [
                {"account": "acct-alpha", "hour": HOUR - 120 * 86400, "sections": {}},
            ],
        }
        partial = await client.post("/v1/me/usage/requests", json=mixed)
        assert partial.status_code == 200, partial.text
        assert partial.json() == {
            "accepted": 1,
            "updated": 0,
            "unchanged": 1,
            "hours": 0,
            "rejected": [
                {"index": 1, "code": "invalid_id"},
                {"index": 2, "code": "invalid_account"},
                {"index": 3, "code": "invalid_at"},
                {"index": 4, "code": "future_at"},
                {"index": 6, "code": "invalid_field:source"},
                {"index": 7, "code": "invalid_field:status"},
                {"index": 8, "code": "invalid_field:tokens"},
                {"index": 9, "code": "invalid_field:cost_usd"},
                {"index": 10, "code": "invalid_field:ttft_ms"},
                {"index": 11, "code": "invalid_field:duration_ms"},
                {"index": 12, "code": "invalid_field:tps"},
                {"index": 13, "code": "invalid_field:http_status"},
                {"index": 14, "code": "invalid_field:fallback"},
                {"index": 15, "code": "invalid_field:model"},
                {"index": 16, "code": "invalid_field:tokens"},
                {"index": 17, "code": "invalid_field:http_status"},
                {"index": 18, "code": "invalid_field:tps"},
            ],
        }
        page = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
        rows = {row["id"]: row for row in page.json()["rows"]}
        assert set(rows) == {"dup-1", "good-1"}
        assert rows["good-1"]["cost_usd"] == "0"
        assert rows["good-1"]["tokens"]["input"] == 2**63 - 1
        assert rows["good-1"]["http_status"] == 2**31 - 1
        zero_replay = await client.post(
            "/v1/me/usage/requests",
            json={
                "rows": [
                    _local_row(
                        "good-1", tokens={"input": 2**63 - 1}, http_status=2**31 - 1, cost_usd="0"
                    )
                ]
            },
        )
        assert zero_replay.json()["unchanged"] == 1


@pytest.mark.asyncio
async def test_requests_intake_default_row_and_section_bytes_limits(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    app = _make_intake_app(service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        endpoint = "/v1/me/usage/requests"
        assert (await client.post(endpoint, json={"rows": [{}] * 5001})).status_code == 413
        sections = {str(i): {"state": "partial", "reason": "界" * 256} for i in range(32)}
        response = await client.post(
            endpoint,
            json={
                "rows": [],
                "hours": [{"account": "acct-alpha", "hour": HOUR, "sections": sections}],
            },
        )
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_requests_intake_limits_compression_and_error_statuses(service, monkeypatch) -> None:
    """Scenario 12: 404 disabled, 413 body/row limits, 415 media/encoding, 422 envelope, gzip."""
    import gzip

    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    app = _make_intake_app(service, max_rows=2, body_limit=2048)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Gzip compressed valid request succeeds.
        compressed = gzip.compress(json.dumps({"rows": [_local_row("gz-1")]}).encode())
        ok_gz = await client.post(
            "/v1/me/usage/requests",
            content=compressed,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
        )
        assert ok_gz.status_code == 200
        assert ok_gz.json()["accepted"] == 1

        # 415 for non-JSON content type or unsupported encoding.
        assert (
            await client.post(
                "/v1/me/usage/requests",
                content=b"{}",
                headers={"Content-Type": "text/plain"},
            )
        ).status_code == 415
        assert (
            await client.post(
                "/v1/me/usage/requests",
                content=b"{}",
                headers={"Content-Type": "application/json", "Content-Encoding": "br"},
            )
        ).status_code == 415

        # 422 for malformed JSON, missing/non-list rows, malformed hours, >32 sections.
        too_many_sections = {f"s{i}": {"state": "ok"} for i in range(33)}
        for bad in (
            b"not-json",
            b"{}",
            b'{"rows": "bad"}',
            b'{"rows": ["bad"]}',
            b'{"rows": [], "hours": [{"account": "a", "hour": 1, "sections": {}}]}',
            json.dumps(
                {
                    "rows": [],
                    "hours": [
                        {"account": "a", "hour": HOUR + 7200, "sections": {"r": {"state": "ok"}}}
                    ],
                }
            ).encode(),
            json.dumps(
                {
                    "rows": [],
                    "hours": [{"account": "a", "hour": HOUR, "sections": too_many_sections}],
                }
            ).encode(),
        ):
            assert (
                await client.post(
                    "/v1/me/usage/requests",
                    content=bad,
                    headers={"Content-Type": "application/json"},
                )
            ).status_code == 422

        # 413 when row count > max_rows (before inserting anything).
        assert (
            await client.post(
                "/v1/me/usage/requests",
                json={"rows": [_local_row("r1"), _local_row("r2"), {"id": "3"}]},
            )
        ).status_code == 413
        assert (
            await client.post(
                "/v1/me/usage/requests",
                json={"rows": [{"id": "1"}, {"id": "2"}, {"id": "3"}]},
            )
        ).status_code == 413
        stored = (await client.get(f"/v1/me/usage/requests?hour={HOUR}")).json()["rows"]
        assert [row["id"] for row in stored] == ["gz-1"]

        # 413 when raw body or decompressed gzip exceeds body_limit.
        oversized = b'{"rows": [], "pad": "' + b"a" * 2100 + b'"}'
        assert (
            await client.post(
                "/v1/me/usage/requests",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
        ).status_code == 413
        assert (
            await client.post(
                "/v1/me/usage/requests",
                content=gzip.compress(oversized),
                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            )
        ).status_code == 413

        # 404 when usage.enabled is false.
        service.usage_enabled = False
        assert (await client.post("/v1/me/usage/requests", json={"rows": []})).status_code == 404


@pytest.mark.asyncio
async def test_requests_transition_fallback_expired_hour_and_account_delete(
    service, monkeypatch
) -> None:
    """Scenarios 13b, 13c, 13d: expired hour, transition fallback, requests_configured, delete."""
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(2))
    try:
        # Step 1: intake enabled with request_source=None -> requests_configured is True.
        app_local_only = _make_intake_app(service, request_source=None, retention_days=90)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_local_only), base_url="http://test"
        ) as client:
            analysis = await client.get("/v1/me/usage/analysis?group=account&range=d7")
            assert analysis.status_code == 200
            assert analysis.json()["requests_configured"] is True

            # Scenario 13b: an hour 120 days ago has expired.
            old_hour = HOUR - 120 * 86400
            expected_retained_from = HOUR - 90 * 86400
            expired = await client.get(f"/v1/me/usage/requests?hour={old_hour}")
            assert expired.status_code == 200
            assert expired.json()["state"] == "expired"
            assert expired.json()["retained_from"] == expected_retained_from
            assert expired.json()["rows"] == []

        # Step 2 (Scenario 13c): transition when request_source IS configured alongside intake.
        app = _make_intake_app(service, request_source=_bound_source(gateway.base_url))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            expired = await client.get(f"/v1/me/usage/requests?hour={old_hour}")
            assert expired.json()["state"] == "expired"
            assert gateway.requests == []

            # Empty local store -> falls back to gateway proxy.
            proxied = await client.get(f"/v1/me/usage/requests?hour={HOUR}")
            assert proxied.status_code == 200
            assert [r["id"] for r in proxied.json()["rows"]] == ["req-00", "req-01"]
            assert len(gateway.requests) == 1

            # Push local rows -> local rows take over, gateway is no longer hit for that scope.
            push = await client.post(
                "/v1/me/usage/requests",
                json={
                    "rows": [
                        _local_row("local-1"),
                        _local_row("unreported-1", account="acct-new"),
                    ],
                    "hours": [
                        {
                            "account": "acct-new",
                            "hour": HOUR,
                            "sections": {"relay": {"state": "ok"}},
                        }
                    ],
                },
            )
            assert push.status_code == 200 and push.json()["accepted"] == 2
            local_read = await client.get(f"/v1/me/usage/requests?hour={HOUR}&account=acct-alpha")
            assert local_read.status_code == 200
            assert [r["id"] for r in local_read.json()["rows"]] == ["local-1"]
            assert len(gateway.requests) == 1

            # Foreign/unknown account -> 403.
            assert (
                await client.get(f"/v1/me/usage/requests?hour={HOUR}&account=foreign-acct")
            ).status_code == 403

            # Scenario 13d: deleting reported/request-only account clears its rows and hours.
            from omnigent.stores.usage_requests_store import UsageRequestsStore

            store = UsageRequestsStore(service.hours_store._storage_location)
            monkeypatch.setattr(service, "hours_store", None)
            assert (await client.delete("/v1/me/usage/accounts/acct-new")).status_code == 204
            assert (await client.delete("/v1/me/usage/accounts/acct-alpha")).status_code == 204
            assert (await client.delete("/v1/me/usage/accounts/never-seen")).status_code == 404
            assert (
                await client.get(f"/v1/me/usage/requests?hour={HOUR}&account=acct-new")
            ).status_code == 403
            remaining = store.read_page(OWNER, hour=HOUR, accounts=("acct-alpha", "acct-new"))
            assert remaining.rows == []
            assert remaining.sections is None
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_requests_intake_full_app_auth_and_api_key_scopes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full create_app wiring: 401 unauth, 403 scope, 200 session and API key."""
    from omnigent.db.utils import clear_engine_cache
    from tests.server.integration.test_accounts_auth_e2e import (
        _ADMIN_PASSWORD,
        _ADMIN_USERNAME,
        _build_app,
        _cookie_header,
        _login,
    )

    # Freeze usage time without expiring the real JWTs issued by the auth routes.
    monkeypatch.setattr(
        "omnigent.server.routes.agent_quota.time", SimpleNamespace(time=lambda: NOW)
    )
    app = _build_app(tmp_path, monkeypatch, init_admin_password=_ADMIN_PASSWORD)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000"
        ) as client:
            # Unauthenticated -> 401.
            assert (
                await client.post("/v1/me/usage/requests", json={"rows": [_local_row()]})
            ).status_code == 401

            cookies = await _login(client, _ADMIN_USERNAME, _ADMIN_PASSWORD)
            session_headers = _cookie_header(cookies)
            csrf = {**session_headers, "Origin": "http://localhost:8000"}

            # API keys: tasks scope -> 403 "Usage scope required"; usage scope -> 200.
            denied_key = await client.post(
                "/v1/me/api-keys",
                headers=csrf,
                json={"name": "tasks-only", "scopes": ["tasks"]},
            )
            assert denied_key.status_code == 201, denied_key.text
            client.cookies.clear()
            bad_key_headers = {"Authorization": f"Bearer {denied_key.json()['value']}"}
            denied_post = await client.post(
                "/v1/me/usage/requests",
                headers=bad_key_headers,
                json={"rows": []},
            )
            assert denied_post.status_code == 403
            assert denied_post.json()["detail"] == "Usage scope required"
            denied_get = await client.get(
                f"/v1/me/usage/requests?hour={HOUR}", headers=bad_key_headers
            )
            assert denied_get.status_code == 403
            assert denied_get.json()["detail"] == "Usage scope required"

            usage_key = await client.post(
                "/v1/me/api-keys",
                headers=csrf,
                json={"name": "usage-feeder", "scopes": ["usage"]},
            )
            assert usage_key.status_code == 201, usage_key.text
            client.cookies.clear()
            key_headers = {"Authorization": f"Bearer {usage_key.json()['value']}"}

            push = await client.post(
                "/v1/me/usage/requests",
                headers=key_headers,
                json={"rows": [_local_row("key-1")]},
            )
            assert push.status_code == 200, push.text
            assert push.json()["accepted"] == 1

            read = await client.get(f"/v1/me/usage/requests?hour={HOUR}", headers=key_headers)
            assert read.status_code == 200
            assert [row["id"] for row in read.json()["rows"]] == ["key-1"]

            # Browser session cookie also gets 200 on POST/GET and sees requests_configured=True.
            session_push = await client.post(
                "/v1/me/usage/requests",
                headers=session_headers,
                json={"rows": [_local_row("sess-1")]},
            )
            assert session_push.status_code == 200
            assert session_push.json()["accepted"] == 1
            analysis = await client.get(
                "/v1/me/usage/analysis?group=account&range=d7", headers=session_headers
            )
            assert analysis.status_code == 200
            assert analysis.json()["requests_configured"] is True

            # CLI/OAuth login JWT bearer grant also gets 200 on POST/GET.
            cli_login = await client.post(
                "/auth/login",
                json={
                    "username": _ADMIN_USERNAME,
                    "password": _ADMIN_PASSWORD,
                    "issue_refresh": True,
                },
            )
            assert cli_login.status_code == 200
            cli_headers = {"Authorization": f"Bearer {cli_login.json()['token']}"}
            cli_push = await client.post(
                "/v1/me/usage/requests",
                headers=cli_headers,
                json={"rows": [_local_row("cli-1")]},
            )
            assert cli_push.status_code == 200
            assert cli_push.json()["accepted"] == 1
    finally:
        clear_engine_cache()


@pytest.mark.asyncio
async def test_requests_local_pool_expansion_and_header_mode(db_uri, service, monkeypatch) -> None:
    """Pool parent expands to usage children locally; header mode allows local push."""
    from omnigent.stores.usage_pool_store import UsagePoolStore

    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.pool_store = UsagePoolStore(db_uri)
    service.report_account(
        OWNER, "pool-parent", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    service.report_account(
        OWNER,
        "child-usage",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "pool_relation": {
                    "parent_account_id": "pool-parent",
                    "pool_id": "ns:pool-1",
                    "channel": "usage",
                    "effective_from_hour": HOUR - 3600,
                },
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "child-quota",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "pool_relation": {
                    "parent_account_id": "pool-parent",
                    "pool_id": "ns:pool-1",
                    "channel": "quota",
                    "effective_from_hour": HOUR - 3600,
                },
            }
        ),
        now=NOW,
    )
    provider = UnifiedAuthProvider(source="header", local_single_user=True)
    app = _make_intake_app(service, auth_provider=provider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        push = await client.post(
            "/v1/me/usage/requests",
            json={
                "rows": [
                    _local_row("u-1", account="child-usage"),
                    _local_row("q-1", account="child-quota"),
                ]
            },
        )
        assert push.status_code == 200 and push.json()["accepted"] == 2
        res = await client.get(f"/v1/me/usage/requests?hour={HOUR}&account=pool-parent")
        assert res.status_code == 200
        assert [row["id"] for row in res.json()["rows"]] == ["u-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "headers", "code"),
    [
        pytest.param("192.0.2.20", {}, 401, id="remote"),
        pytest.param("127.0.0.1", {}, 200, id="direct-ipv4"),
        pytest.param("::1", {}, 200, id="direct-ipv6"),
        pytest.param("127.0.0.1", {"Forwarded": "for=192.0.2.20"}, 401, id="forwarded"),
        pytest.param("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}, 401, id="x-forwarded-for"),
        pytest.param("127.0.0.1", {"X-Real-IP": "192.0.2.20"}, 401, id="x-real-ip"),
    ],
)
async def test_credentialless_usage_push_requires_local_peer(service, peer, headers, code) -> None:
    provider = UnifiedAuthProvider(source="header", local_single_user=True)
    app = _make_intake_app(service, auth_provider=provider)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(peer, 8000)),
        base_url="http://usage.example.test",
    ) as client:
        response = await client.post("/v1/me/usage/requests", headers=headers, json={"rows": []})
    assert response.status_code == code


@pytest.mark.asyncio
async def test_requests_maximum_key_cursor_round_trip(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    account = "a" * 32
    request_id = "𐐀" * 128
    source = "𐐀" * 64
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_intake_app(service)), base_url="http://test"
    ) as client:
        push = await client.post(
            "/v1/me/usage/requests",
            json={
                "rows": [
                    _local_row(request_id, account=account, source=source),
                    _local_row(
                        "before", account=account, source=source, at="2026-11-05T12:00:00Z"
                    ),
                ]
            },
        )
        assert push.json()["accepted"] == 2
        path = "/v1/me/usage/requests"
        params = {"hour": HOUR, "account": account, "limit": 1}
        first = await client.get(path, params=params)
        assert [row["id"] for row in first.json()["rows"]] == [request_id]
        second = await client.get(path, params={**params, "cursor": first.json()["next_cursor"]})
        assert second.status_code == 200
        assert [row["id"] for row in second.json()["rows"]] == ["before"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["only-hour", "proxy-unavailable", "unbound-owned", "expired-proxy-cursor"]
)
async def test_requests_transition_without_local_rows(service, monkeypatch, scenario) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(2))
    try:
        app = _make_intake_app(service, request_source=_bound_source(gateway.base_url))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            endpoint = "/v1/me/usage/requests"
            if scenario in ("only-hour", "proxy-unavailable"):
                if scenario == "proxy-unavailable":
                    gateway.status_override = (503, {"error": "upstream-unavailable"})
                push = await client.post(
                    endpoint,
                    json={
                        "rows": [],
                        "hours": [
                            {
                                "account": "acct-alpha",
                                "hour": HOUR,
                                "sections": {"relay": {"state": "partial"}},
                            }
                        ],
                    },
                )
                assert push.status_code == 200
                response = await client.get(
                    endpoint, params={"hour": HOUR, "account": "acct-alpha"}
                )
                assert response.status_code == 200
                body = response.json()
                expected_ids = [] if scenario == "proxy-unavailable" else ["req-00", "req-01"]
                assert [row["id"] for row in body["rows"]] == expected_ids
                assert body["state"] == "partial"
                assert body["sections"]["relay"]["state"] == "partial"
                assert gateway.requests[0][1]["account"] == ["acct-alpha"]
            elif scenario == "unbound-owned":
                push = await client.post(
                    endpoint, json={"rows": [_local_row("local", account="acct-new")]}
                )
                assert push.status_code == 200
                response = await client.get(
                    endpoint, params={"hour": HOUR - 3600, "account": "acct-new"}
                )
                assert response.status_code == 200
                assert response.json()["rows"] == []
                assert gateway.requests == []
            else:
                response = await client.get(endpoint, params={"hour": HOUR, "limit": 1})
                cursor = response.json()["next_cursor"]
                assert cursor
                expired = await client.get(
                    endpoint, params={"hour": HOUR - 120 * 86400, "cursor": cursor, "limit": 1}
                )
                assert expired.status_code == 200
                assert expired.json()["state"] == "expired"
                assert expired.json()["retained_from"] == HOUR - 90 * 86400
                assert len(gateway.requests) == 1
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_requests_local_store_falls_back_to_empty_when_proxy_unavailable(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    monkeypatch.delenv("TEST_MISSING_USAGE_REQ_CRED", raising=False)
    service.report_account(
        OWNER, "acct-alpha", UsageReportV2(schema_version=2, observed_at=NOW), now=NOW
    )
    gateway = _FakeGateway(_sample_rows(2))
    try:
        missing_cred_app = _make_intake_app(
            service,
            request_source=_bound_source(
                gateway.base_url, credential_env="TEST_MISSING_USAGE_REQ_CRED"
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=missing_cred_app), base_url="http://test"
        ) as client:
            missing_cred = await client.get(
                "/v1/me/usage/requests", params={"hour": HOUR, "account": "acct-alpha"}
            )
            assert missing_cred.status_code == 200
            assert missing_cred.json()["rows"] == []
            assert missing_cred.json()["state"] == "ok"
            assert gateway.requests == []

        gateway.status_override = (503, {"error": "upstream-unavailable"})
        upstream_503_app = _make_intake_app(
            service, request_source=_bound_source(gateway.base_url)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=upstream_503_app), base_url="http://test"
        ) as client:
            upstream_down = await client.get(
                "/v1/me/usage/requests", params={"hour": HOUR, "account": "acct-alpha"}
            )
            assert upstream_down.status_code == 200
            assert upstream_down.json()["rows"] == []
            assert upstream_down.json()["state"] == "ok"
            assert len(gateway.requests) == 1
    finally:
        gateway.close()


@pytest.mark.asyncio
async def test_request_only_account_delete_keeps_committed_progress_after_retry(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    app = _make_intake_app(service)
    store = service.requests_store
    delete_batch = store._delete_batch
    batch_calls = 0

    def fail_first_confirmation(session, owner, account):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 2:
            raise RuntimeError("confirmation interrupted")
        return delete_batch(session, owner, account)

    monkeypatch.setattr(store, "_delete_batch", fail_first_confirmation)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        push = await client.post("/v1/me/usage/requests", json={"rows": [_local_row("delete-me")]})
        assert push.json()["accepted"] == 1
        response = await client.delete("/v1/me/usage/accounts/acct-alpha")
        assert response.status_code == 204
        assert batch_calls == 3
        assert (await client.delete("/v1/me/usage/accounts/acct-alpha")).status_code == 404


@pytest.mark.asyncio
async def test_usage_push_rejects_an_oversize_integer_per_row(service, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes.agent_quota.time.time", lambda: NOW)
    rows = [_local_row("valid"), _local_row("invalid", tokens={"input": 123456})]
    body = json.dumps({"rows": rows}).replace("123456", "9" * 5000)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_make_intake_app(service)), base_url="http://test"
    ) as client:
        response = await client.post(
            "/v1/me/usage/requests", content=body, headers={"Content-Type": "application/json"}
        )
    assert response.status_code == 200
    assert response.json()["accepted"] == 1
    assert response.json()["rejected"] == [{"index": 1, "code": "invalid_field:tokens"}]


@pytest.mark.parametrize("kind", ["retention", "account"])
@pytest.mark.parametrize("permanent", [False, True])
def test_usage_cleanup_retries_only_failed_stores(service, kind, permanent) -> None:
    calls = []

    def clean_hours(*args, **kwargs):
        calls.append("hours")
        if permanent or calls.count("hours") == 1:
            raise RuntimeError("hours failure")
        return 0

    def clean_requests(*args, **kwargs):
        calls.append("requests")
        if permanent:
            raise RuntimeError("requests failure")
        if kind == "retention":
            return SimpleNamespace(selected=0)
        return int(calls.count("requests") == 1)

    if kind == "retention":
        cleanup = UsageEvidenceService(
            Mock(),
            hours_store=SimpleNamespace(prune_hours=clean_hours),
            requests_store=SimpleNamespace(prune_requests=clean_requests),
        ).prune
    else:
        service.hours_store = SimpleNamespace(delete_account=clean_hours)
        service.requests_store = SimpleNamespace(delete_account_batch=clean_requests)

        def cleanup():
            return service.delete_account(OWNER, "acct-alpha")

    if permanent:
        with pytest.raises(ExceptionGroup) as error:
            cleanup()
        assert [str(exc) for exc in error.value.exceptions] == [
            "hours failure",
            "requests failure",
        ]
        assert calls == ["hours", "requests", "hours", "requests"]
    else:
        result = cleanup()
        assert result is (True if kind == "account" else None)
        expected_calls = (
            ["hours", "requests", "hours"]
            if kind == "retention"
            else ["hours", "requests", "requests", "hours"]
        )
        assert calls == expected_calls
