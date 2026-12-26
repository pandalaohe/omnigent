"""An in-process OAuth authorization server and Streamable HTTP MCP resource."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from omnigent.server import mcp_oauth_discovery as discovery
from omnigent.server import mcp_registry
from omnigent.server.routes.connections_base import ConnectionError
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.test_mcp_registry import oauth_app  # noqa: F401

CONNECT = "/v1/connections/mcp-tracker"
CATALOG = "/v1/mcp-registry/services"


def _clock(now: float) -> SimpleNamespace:
    """Freeze grant expiry while preserving real request deadlines."""
    return SimpleNamespace(time=lambda: now, monotonic=time.monotonic)


@pytest.mark.asyncio
async def test_offline_scope_is_advertised_but_requires_explicit_registration(monkeypatch):
    origin = "https://issuer.example.test"
    registrations = []

    def responder(request):
        if request.method == "POST":
            registrations.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "fixture"})
        if "protected-resource" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "scopes_supported": ["read", "bad offline_access"],
                    "authorization_servers": [origin],
                },
            )
        return httpx.Response(
            200,
            json={
                "issuer": origin,
                "token_endpoint": origin + "/token",
                "authorization_endpoint": origin + "/authorize",
                "scopes_supported": ["offline_access", "unrelated"],
                "registration_endpoint": origin + "/register",
            },
        )

    monkeypatch.setattr(discovery, "host_is_internal", lambda host: False)
    monkeypatch.setattr(
        discovery, "_build_ssrf_transport", lambda **kw: httpx.MockTransport(responder)
    )
    meta = await discovery.discover_oauth_metadata("https://api.example.test/mcp")
    assert meta.scopes_supported == ("read", "offline_access")
    for scopes in [("read",), meta.scopes_supported]:
        await discovery.register_oauth_client(
            meta.registration_url,
            redirect_uri="https://client.example.test/callback",
            client_name="Fixture",
            scopes=scopes,
        )
    assert [r["scope"] for r in registrations] == ["read", "read offline_access"]
    assert "refresh_token" in registrations[1]["grant_types"]


@pytest.fixture
async def provider(oauth_app, monkeypatch):  # noqa: F811
    app = FastAPI()
    calls = Counter()
    state = SimpleNamespace(calls=calls, ttl=10, renewal=True, failure=None, on_refresh=None)
    registry = oauth_app.state.mcp_registry
    state.registry = registry
    entry = registry.services["tracker"]
    entry.oauth.scopes = ["read", "offline_access"]
    state.entry = entry

    @app.post("/token")
    async def token(request: Request):
        form = parse_qs((await request.body()).decode())
        grant = form["grant_type"][0]
        calls[grant] += 1
        if grant == "refresh_token":
            if state.on_refresh:
                state.on_refresh()
            if state.failure:
                code, error = state.failure
                return JSONResponse({"error": error, "error_description": "private-marker"}, code)
            assert form["refresh_token"] == [f"renew-{calls[grant] - 1}"]
        body = {"access_token": "synthetic-access", "expires_in": state.ttl}
        if state.renewal:
            body["refresh_token"] = f"renew-{calls['refresh_token']}"
        return body

    @app.post("/redirect")
    async def redirect():
        return RedirectResponse(state.redirect, status_code=307)

    @app.post("/destination")
    async def foreign():
        calls["foreign"] += 1
        return Response(status_code=403)

    @app.post("/mcp")
    async def resource(request: Request):
        assert request.headers.get("authorization") == "Bearer synthetic-access"
        msg = await request.json()
        method = msg["method"]
        calls[method] += 1
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "initialize":
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {"name": t, "inputSchema": {"type": "object"}}
                    for t in ("read_ticket", "unselected")
                ]
            }
        else:
            assert method == "tools/call"
            result = {"content": [{"type": "text", "text": "job-42"}]}
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.ASGITransport(app=app), **kw)
    )
    async with client(
        transport=httpx.ASGITransport(app=oauth_app),
        base_url="https://test",
        headers={"x-test-user": "alice"},
    ) as browser:
        state.browser = browser
        yield state


async def _connect(provider):
    response = await provider.browser.get(CONNECT + "/connect")
    args = parse_qs(urlsplit(response.headers["location"]).query)
    assert args["scope"] == [" ".join(provider.entry.oauth.scopes)]
    response = await provider.browser.get(
        CONNECT + "/callback", params={"state": args["state"][0], "code": "synthetic"}
    )
    assert response.headers["location"].endswith("=connected")


async def _status(provider):
    row = (await provider.browser.get(CATALOG)).json()["data"][0]
    status = (await provider.browser.get(CONNECT + "/status")).json()
    assert status["connected"] == row["connected"]
    assert row["oauth_status"] == status["oauth_status"]
    assert "synthetic-access" not in str(row) + str(status)
    return row


async def _call(provider):
    return await provider.registry.execute("tracker", "alice", None, tool="read_ticket")


@pytest.mark.asyncio
async def test_completed_task_reference_survives_connection_close(provider, monkeypatch):
    await _connect(provider)
    transport = mcp_registry.streamable_http_client

    @asynccontextmanager
    async def interrupted(*args, **kwargs):
        async with transport(*args, **kwargs) as channel:
            yield channel
        raise TimeoutError

    monkeypatch.setattr(mcp_registry, "streamable_http_client", interrupted)
    result = await _call(provider)
    assert result.content[0].text == "job-42"
    assert provider.calls["tools/call"] == 1


@pytest.mark.asyncio
async def test_short_lived_grant_survives_until_expiry_then_renews_once(provider, monkeypatch):
    clock = _clock(1000.0)
    monkeypatch.setattr(mcp_registry, "time", clock)
    await _connect(provider)
    result = await _call(provider)
    assert result.content[0].text == "job-42"
    assert provider.calls["refresh_token"] == 0
    for cycle in (1, 2):
        clock.time = lambda cycle=cycle: 1000.0 + cycle * 11
        assert (await _status(provider))["oauth_status"] == "refresh_due"
        assert provider.calls["refresh_token"] == cycle - 1
        responses = await asyncio.gather(
            *(provider.browser.post(CATALOG + "/tracker/test") for _ in range(4))
        )
        assert all(r.json() == {"tools": ["read_ticket"]} for r in responses)
        assert provider.calls["refresh_token"] == cycle
        assert (await _status(provider))["oauth_status"] == "active"
    with pytest.raises(ConnectionError, match="not allowed"):
        await provider.registry.execute("tracker", "alice", None, tool="unselected")
    assert provider.calls["tools/call"] == 1


@pytest.mark.asyncio
async def test_real_short_ttl_and_no_idle_requests(provider):
    provider.ttl = 1
    await _connect(provider)
    expiry = (await _status(provider))["expires_at"]
    before = provider.calls.copy()
    await poll_until_async(lambda: time.time() >= expiry, timeout_s=budget(5))
    assert provider.calls == before
    await _call(provider)
    assert provider.calls["refresh_token"] == provider.calls["tools/call"] == 1


@pytest.mark.asyncio
async def test_nonrenewable_grant_and_reconnect(provider, monkeypatch):
    provider.renewal = False
    provider.entry.oauth.scopes = ["read"]
    await _connect(provider)
    row = await _status(provider)
    assert row["connected"] and row["oauth_status"] == "non_refreshable"
    await _call(provider)
    monkeypatch.setattr(mcp_registry, "time", _clock(row["expires_at"] + 1))
    assert (await _status(provider))["connected"] is False
    with pytest.raises(ConnectionError, match="Reconnect"):
        await _call(provider)
    assert provider.calls["refresh_token"] == 0
    provider.renewal = True
    provider.entry.oauth.scopes.append("offline_access")
    await _connect(provider)
    assert (await _status(provider))["oauth_status"] == "active"
    assert provider.calls["tools/call"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,reason",
    [(400, "invalid_grant"), (503, "invalid_grant"), (400, "invalid_client"), (429, "busy")],
)
async def test_failure_classification_and_no_replay(provider, monkeypatch, caplog, code, reason):
    await _connect(provider)
    now = time.time() + 12
    monkeypatch.setattr(mcp_registry, "time", _clock(now))
    provider.failure = code, reason
    with pytest.raises(ConnectionError) as error:
        await _call(provider)
    assert "private-marker" not in str(error.value) + caplog.text
    assert provider.calls["tools/call"] == 0
    row = await _status(provider)
    if code == 400 and reason == "invalid_grant":
        assert not row["connected"] and row["oauth_status"] == "reconnect"
        with pytest.raises(ConnectionError, match="Reconnect"):
            await _call(provider)
        assert provider.calls["refresh_token"] == 1
    else:
        assert row["connected"] and row["oauth_status"] == "refresh_due"
        assert "reconnect" not in str(error.value).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject", [True, False])
async def test_reconnect_during_renewal_wins(provider, monkeypatch, reject):
    await _connect(provider)
    now = time.time() + 12
    monkeypatch.setattr(mcp_registry, "time", _clock(now))
    store = provider.registry.store
    provider.on_refresh = lambda: store.upsert(
        "alice",
        "mcp:tracker",
        secret={"access_token": "replacement"},
        metadata={"expires_at": now + 3600},
    )
    if reject:
        provider.failure = 400, "invalid_grant"
    with pytest.raises(ConnectionError):
        await _call(provider)
    assert await provider.registry.token(provider.entry, "alice", None) == "replacement"
    assert provider.calls["tools/call"] == 0


@pytest.mark.asyncio
async def test_new_request_after_disconnect_never_joins_an_old_read(provider, monkeypatch):
    await _connect(provider)
    store = provider.registry.store
    read = store.get
    captured, release = threading.Event(), threading.Event()

    def slow_get(*args, **kwargs):
        conn = read(*args, **kwargs)
        if kwargs.get("with_secret") and not captured.is_set():
            captured.set()
            release.wait(timeout=budget(10))
        return conn

    monkeypatch.setattr(store, "get", slow_get)
    first = asyncio.create_task(provider.registry.token(provider.entry, "alice", None))
    try:
        assert await asyncio.to_thread(captured.wait, budget(5))
        store.delete("alice", "mcp:tracker")
        with pytest.raises(ConnectionError, match="Connect"):
            await provider.registry.token(provider.entry, "alice", None)
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_two_registries_use_one_renewal_after_a_catalog_reload(provider, monkeypatch):
    await _connect(provider)
    original = provider.registry
    peer = mcp_registry.McpRegistry(
        original.config, original.store, state_secret=original.state_secret
    )
    now = time.time() + 12
    monkeypatch.setattr(mcp_registry, "time", _clock(now))
    gate = asyncio.Event()
    started = asyncio.Event()
    exchange = original.exchange

    async def delayed_exchange(*args):
        started.set()
        await gate.wait()
        return await exchange(*args)

    monkeypatch.setattr(original, "exchange", delayed_exchange)
    waiting = asyncio.Event()
    await_rotation = peer._await_rotation

    async def observed_lease(*args):
        waiting.set()
        return await await_rotation(*args)

    monkeypatch.setattr(peer, "_await_rotation", observed_lease)
    first = asyncio.create_task(original.token(provider.entry, "alice", None))
    await asyncio.wait_for(started.wait(), timeout=budget(5))
    others = [
        asyncio.create_task(r.token(provider.entry.model_copy(deep=True), "alice", None))
        for r in (original, peer)
    ]
    try:
        await asyncio.wait_for(waiting.wait(), timeout=budget(5))
    finally:
        gate.set()
    assert await asyncio.gather(first, *others) == ["synthetic-access"] * 3
    assert provider.calls["refresh_token"] == 1


@pytest.mark.asyncio
async def test_slow_winning_exchange_stays_within_shared_budget(provider, monkeypatch):
    elapsed = 0.0

    def read(*args, **kwargs):
        if elapsed >= 18:
            return SimpleNamespace(
                metadata={"renewed_from": "first", "expires_at": 3600},
                secret={"access_token": "rotated"},
            )
        return SimpleNamespace(
            metadata={"grant_id": "first", "expires_at": 0, "refresh_until": 60},
            secret={"access_token": "expired"},
        )

    async def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(provider.registry.store, "get", read)
    monkeypatch.setattr(
        mcp_registry, "time", SimpleNamespace(time=lambda: elapsed, monotonic=lambda: elapsed)
    )
    monkeypatch.setattr(
        mcp_registry, "asyncio", SimpleNamespace(sleep=advance, to_thread=asyncio.to_thread)
    )
    assert (
        await provider.registry._await_rotation(provider.entry, "alice", {"grant_id": "first"})
        == "rotated"
    )
    assert not provider.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", ["oauth", "member"])
async def test_disconnect_during_grant_encryption_wins(provider, monkeypatch, disconnect):
    start = await provider.browser.get(CONNECT + "/connect")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    store = provider.registry.store
    entered, release = threading.Event(), threading.Event()
    encrypt = store._cipher.encrypt

    def held(*args, **kwargs):
        if kwargs["context"]["provider"] == "mcp:tracker":
            entered.set()
            assert release.wait(budget(15))
        return encrypt(*args, **kwargs)

    monkeypatch.setattr(store._cipher, "encrypt", held)
    result = asyncio.create_task(
        provider.browser.get(CONNECT + "/callback", params={"state": state, "code": "synthetic"})
    )
    try:
        assert await asyncio.to_thread(entered.wait, budget(10))
        if disconnect == "member":
            response = await provider.browser.delete(CATALOG + "/tracker/connection")
        else:
            response = await provider.browser.post(CONNECT + "/disconnect")
        assert response.status_code == 200
    finally:
        release.set()
    assert (await result).headers["location"].endswith("=error")
    assert store.get("alice", "mcp:tracker") is None
    assert store.get("alice", "mcp-pending:tracker") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before", "during", "after"])
async def test_consent_is_bound_to_current_scopes(provider, monkeypatch, phase):
    registry = provider.registry
    start = await provider.browser.get(CONNECT + "/connect")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]

    def narrow():
        provider.entry.oauth.scopes = ["read"]

    if phase == "before":
        narrow()
    if phase == "during":
        exchange = registry.exchange

        async def edit_while_signing_in(*args):
            result = await exchange(*args)
            narrow()
            return result

        monkeypatch.setattr(registry, "exchange", edit_while_signing_in)
    response = await provider.browser.get(
        CONNECT + "/callback", params={"state": state, "code": "synthetic"}
    )
    if phase == "after":
        assert response.headers["location"].endswith("=connected")
        narrow()
    else:
        assert response.headers["location"].endswith("=error")
        assert registry.store.get("alice", "mcp:tracker") is None
    assert not registry.connected(provider.entry, "alice", None)
    with pytest.raises(ConnectionError):
        await _call(provider)
    assert provider.calls["tools/call"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_origin", [False, True])
async def test_oauth_redirect_credentials_remain_origin_bound(provider, cross_origin):
    await _connect(provider)
    provider.redirect = "https://other.example.test/destination" if cross_origin else "/mcp"
    provider.entry.url = "https://mcp.example.test/redirect"
    # Rebind by consent to the fixture URL, not by reusing the prior grant.
    await _connect(provider)
    if cross_origin:
        with pytest.raises(ConnectionError):
            await _call(provider)
        assert provider.calls["tools/call"] == 0
        assert provider.calls["foreign"] == 0
    else:
        assert (await _call(provider)).content[0].text == "job-42"
        assert provider.calls["tools/call"] == 1
