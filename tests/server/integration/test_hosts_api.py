"""Integration tests for the host REST API endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import (
    CAP_HARNESS_ACCOUNTS,
    CAP_HARNESS_LOGIN,
    CAP_LONG_SESSION_MESSAGES,
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    WORKSPACE_MISSING_ERROR_CODE,
    HostClaudeUsageFrame,
    HostCodexRateLimitsFrame,
    HostHelloFrame,
    HostLaunchRunnerResultFrame,
    HostProbeAccountsFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.agent_quota import AgentQuotaService, QuotaContext
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._host_launch import HostLaunchTarget, resolve_host_launch
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.routes.skills import create_skills_router
from omnigent.server.sharing_settings import SiblingSessionDestinations
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.sandbox_profile_store import SandboxProfileStore
from omnigent.usage.contract import UsageReport, UsageWindow
from tests.budgets import budget
from tests.server.helpers import websocket_scope as _websocket_scope

pytestmark = pytest.mark.asyncio

_HOST_ID = "33296f9b15e02671c34e013dd711407e"
# Binding persistence can exceed two seconds under parallel CI load.
# A receive timeout cancels the ASGI app and disconnects the fake host.
_LAUNCH_FRAME_TIMEOUT_S = 10.0


def _make_hello(
    name: str = "test-laptop",
    configured_harnesses: dict[str, bool | str] | None = None,
    platform: str | None = None,
    gateway_inference: dict[str, bool] | None = None,
    filesystem_roots: bool = False,
    harness_accounts: dict[str, dict[str, object]] | None = None,
    capabilities: list[str] | None = None,
    supervised: str | None = None,
    started_at: int | None = None,
) -> str:
    """Encode a HostHelloFrame for tests.

    :param name: Human-readable host name.
    :param configured_harnesses: Per-harness readiness map to report,
        e.g. ``{"claude-sdk": True}``; ``None`` mimics an older host
        that doesn't report it.
    :param gateway_inference: Per-harness AI-Gateway-backed inference map to
        report, e.g. ``{"claude-native": True}``; ``None`` mimics a host that
        doesn't report it.
    :returns: JSON-encoded hello frame.
    """
    return encode_host_frame(
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name=name,
            configured_harnesses=configured_harnesses,
            platform=platform,
            gateway_inference=gateway_inference,
            filesystem_roots=filesystem_roots,
            harness_accounts=harness_accounts,
            capabilities=capabilities or [],
            supervised=supervised,
            started_at=started_at,
        )
    )


@pytest.fixture()
def host_api_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """FastAPI app with host tunnel + REST routes and stores.

    :param db_uri: SQLite URI from the shared fixture.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    return _build_host_api_app(db_uri)


def _build_host_api_app(
    db_uri: str,
    *,
    harness_install: bool | Callable[[], bool] | None = None,
    agent_quota_service: AgentQuotaService | None = None,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """Build one replica's app over *db_uri*.

    Separate from the fixture so a test can stand up a SECOND replica on the
    same database — a server restart, which keeps every host row but starts with
    an empty registry.

    :param db_uri: SQLite URI from the shared fixture.
    :param harness_install: Optional harness-repair feature override.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    from omnigent.server.routes._host_launch import configure_host_sharding

    configure_host_sharding(False)
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    registry.launch_authorizer = host_store.admit_launch
    conv_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry,
            host_store,
            agent_quota_service=agent_quota_service,
            harness_install=False if harness_install is None else harness_install,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            harness_install=harness_install,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """Convert application errors to structured JSON responses."""
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app, registry, host_store, conv_store


async def _connect_host(
    app: FastAPI,
    registry: HostRegistry,
    host_id: str = _HOST_ID,
    name: str = "test-laptop",
    configured_harnesses: dict[str, bool | str] | None = None,
    platform: str | None = None,
    gateway_inference: dict[str, bool] | None = None,
    filesystem_roots: bool = False,
    harness_accounts: dict[str, dict[str, object]] | None = None,
    capabilities: list[str] | None = None,
    supervised: str | None = None,
    started_at: int | None = None,
) -> ApplicationCommunicator:
    """Connect a mock host via WebSocket tunnel.

    :param app: FastAPI app with host tunnel route.
    :param registry: Host registry to poll for registration.
    :param host_id: Host identifier.
    :param name: Host name for the hello frame.
    :param configured_harnesses: Readiness map for the hello frame,
        e.g. ``{"codex": False}``; ``None`` mimics an older host.
    :param gateway_inference: Gateway-inference map for the hello frame,
        e.g. ``{"codex": True}``; ``None`` mimics a host that doesn't report it.
    :returns: Connected ASGI communicator.
    """
    path = f"/v1/hosts/{host_id}/tunnel"
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(1.0))
    assert accepted["type"] == "websocket.accept"

    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": _make_hello(
                name=name,
                configured_harnesses=configured_harnesses,
                platform=platform,
                gateway_inference=gateway_inference,
                filesystem_roots=filesystem_roots,
                harness_accounts=harness_accounts,
                capabilities=capabilities,
                supervised=supervised,
                started_at=started_at,
            ),
        },
    )
    # Registration precedes the async online write and gateway report.
    while registry.get(host_id) is None or (
        gateway_inference is not None and registry.gateway_inference(host_id) != gateway_inference
    ):
        await asyncio.sleep(0.01)

    return comm


async def test_list_hosts_empty(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify list_hosts returns empty when no hosts are connected.

    If a non-empty list is returned, the owner filter is broken
    or stale data leaked.
    """
    app, _reg, _hs, _cs = host_api_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")
    assert resp.status_code == 200
    assert resp.json()["hosts"] == []


async def test_list_hosts_returns_connected_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a connected host appears in the list with status 'online'.

    If status is 'offline' or the host is missing, the DB upsert
    or registry enrichment is broken.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    hosts = resp.json()["hosts"]
    # Exactly one host should be listed.
    assert len(hosts) == 1, (
        f"Expected 1 host, got {len(hosts)}. "
        "Either the upsert didn't write or the owner filter excluded it."
    )
    assert hosts[0]["host_id"] == _HOST_ID
    assert hosts[0]["name"] == "test-laptop"
    assert hosts[0]["status"] == "online"
    # A tunnel-connected (user-owned) host is not sandbox-backed; the
    # field must be present and None so clients can tell it apart from
    # server-managed hosts without a schema sniff.
    assert hosts[0]["sandbox_provider"] is None


async def test_codex_rate_limits_refresh_is_available_only_from_live_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """A Host refresh becomes a sanitized REST snapshot and vanishes offline."""
    app, registry, _hs, _cs = host_api_app
    comm = await _connect_host(app, registry)
    snapshot = {
        "captured_at": int(time.time()),
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 11.0,
                        "window_duration_mins": 300,
                    },
                    {
                        "kind": "secondary",
                        "used_percent": 6.0,
                        "window_duration_mins": 10_080,
                    },
                ],
            }
        ],
    }
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(HostCodexRateLimitsFrame(codex_rate_limits=snapshot)),
        }
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(50):
            response = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits")
            if response.json()["rate_limits"] is not None:
                break
            await asyncio.sleep(0.01)
        assert response.status_code == 200
        assert response.json() == {"rate_limits": snapshot}
        assert response.headers["cache-control"] == "private, no-store"

        conn = registry.get(_HOST_ID)
        assert conn is not None
        stale_snapshot = {**snapshot, "captured_at": int(time.time()) - 3601}
        conn.hello.codex_rate_limits = stale_snapshot
        response = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits")
        assert response.json() == {"rate_limits": None}

        future_snapshot = {**snapshot, "captured_at": int(time.time()) + 301}
        conn.hello.codex_rate_limits = future_snapshot
        response = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits")
        assert response.json() == {"rate_limits": None}

        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        for _ in range(50):
            if registry.get(_HOST_ID) is None:
                break
            await asyncio.sleep(0.01)
        response = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits")
        assert response.status_code == 200
        assert response.json() == {"rate_limits": None}


async def test_codex_reading_outlives_disconnect_for_display_only(db_uri: str) -> None:
    conversation_store = SqlAlchemyConversationStore(db_uri)
    service = AgentQuotaService(conversation_store, None, None, None, HostStore(db_uri))
    app, registry, _hs, _cs = _build_host_api_app(db_uri, agent_quota_service=service)
    comm = await _connect_host(app, registry)
    snapshot = {
        "captured_at": int(time.time()),
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 25,
                        "window_duration_mins": 300,
                        "resets_at": int(time.time()) + 1000,
                    }
                ],
            }
        ],
    }
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(HostCodexRateLimitsFrame(codex_rate_limits=snapshot)),
        }
    )
    for _ in range(50):
        overview = service.overview(RESERVED_USER_LOCAL)
        codex = next(item for item in overview.accounts if item.id == "codex")
        if codex.windows:
            break
        await asyncio.sleep(0.01)
    assert codex.windows[0].percent_used == 25

    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    for _ in range(50):
        if registry.get(_HOST_ID) is None:
            break
        await asyncio.sleep(0.01)
    assert "codex" not in service.quotas(QuotaContext(RESERVED_USER_LOCAL, _HOST_ID))[1]
    codex = next(
        item for item in service.overview(RESERVED_USER_LOCAL).accounts if item.id == "codex"
    )
    assert codex.windows[0].percent_used == 25


async def test_codex_rate_limits_follow_session_route_pool(db_uri: str) -> None:
    """Session-scoped Codex rate limits return the route's pool and never leak official."""
    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.usage.contract import UsageReportV2, UsageWindow

    now = int(time.time())
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    host_store = HostStore(db_uri)
    app, registry, _hs, conv_store = _build_host_api_app(db_uri)
    service = AgentQuotaService(
        conv_store,
        None,
        prefs,
        registry,
        host_store,
    )
    app.state.agent_quota_service = service
    comm = await _connect_host(app, registry)

    official_snapshot = {
        "captured_at": now,
        "limits": [
            {
                "limit_id": "codex",
                "limit_name": "Codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 91.0,
                        "window_duration_mins": 300,
                        "resets_at": now + 3600,
                    },
                    {
                        "kind": "secondary",
                        "used_percent": 98.0,
                        "window_duration_mins": 10_080,
                        "resets_at": now + 86_400,
                    },
                ],
            }
        ],
    }
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostCodexRateLimitsFrame(codex_rate_limits=official_snapshot)
            ),
        }
    )

    prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        {
            "codexRoutePools": {
                "official": "pool-a",
                "route-b": "pool-b",
            },
        },
        prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    routed_conv = conv_store.create_conversation(
        title="route-b",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="route-b/model-x",
    )
    official_conv = conv_store.create_conversation(
        title="official",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="model-x",
    )
    unmapped_conv = conv_store.create_conversation(
        title="unmapped",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="other-route/model-x",
    )
    pinned_conv = conv_store.create_conversation(
        title="pinned-pool-b",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="model-x",
        labels={CHOICE_LABEL: '{"pool":"pool-b","model":"model-x"}'},
    )
    stale_pin_unmapped_conv = conv_store.create_conversation(
        title="stale-official-pin-now-unmapped",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="other-route/model-x",
        labels={CHOICE_LABEL: '{"pool":"pool-a","model":"model-x"}'},
    )
    conflicting_report_conv = conv_store.create_conversation(
        title="unmapped-override-over-official-report",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="other-route/model-x",
    )
    conv_store.update_conversation(conflicting_report_conv.id, reported_model="official/model-x")
    other_host_conv = conv_store.create_conversation(
        title="other-host",
        harness_override="codex-native",
        host_id="3" * 32,
        workspace="/opt/work/project",
        model_override="model-x",
    )
    inherited_other_host_child = conv_store.create_conversation(
        title="inherited-other-host-child",
        harness_override="codex-native",
        parent_conversation_id=other_host_conv.id,
        model_override="model-x",
    )
    ag_conv = conv_store.create_conversation(
        title="ag-acp",
        harness_override="ag-acp",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(50):
            legacy = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits")
            if legacy.json()["rate_limits"] is not None:
                break
            await asyncio.sleep(0.01)
        assert legacy.json() == {"rate_limits": official_snapshot}

        # Routed session without any pool-b report must NOT fall back to official.
        routed_empty = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": routed_conv.id, "model": "route-b/model-x"},
        )
        assert routed_empty.status_code == 200
        assert routed_empty.json() == {
            "rate_limits": None,
            "provider_usage_limits": None,
            "pool": "pool-b",
        }

        # Report a fresh pool-b reading; routed and CHOICE_LABEL-pinned sessions see it.
        service.report_account(
            RESERVED_USER_LOCAL,
            "pool-b",
            UsageReportV2(
                schema_version=2,
                observed_at=float(now),
                display_name="Pool B",
                product="codex",
                windows=[
                    UsageWindow(
                        id="5h",
                        kind="session",
                        label="5h",
                        percent_used=14.0,
                        window_minutes=300,
                        resets_at=float(now + 7200),
                    ),
                    UsageWindow(
                        id="7d",
                        kind="weekly",
                        label="7d",
                        percent_used=27.0,
                        window_minutes=10_080,
                        resets_at=float(now + 86_400),
                    ),
                ],
            ),
            now=float(now),
        )

        routed_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": routed_conv.id, "model": "route-b/model-x"},
        )
        assert routed_res.status_code == 200
        routed_body = routed_res.json()
        assert routed_body["rate_limits"] is None
        assert routed_body["pool"] == "pool-b"
        assert routed_body["provider_usage_limits"] == {
            "provider": "Codex",
            "scope": "Pool B",
            "pool": "pool-b",
            "captured_at": now,
            "windows": [
                {
                    "label": "5h",
                    "aria_label": "5 hour",
                    "used_percent": 14.0,
                    "duration_mins": 300,
                    "resets_at": now + 7200,
                },
                {
                    "label": "w",
                    "aria_label": "weekly",
                    "used_percent": 27.0,
                    "duration_mins": 10_080,
                    "resets_at": now + 86_400,
                },
            ],
        }

        pinned_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": pinned_conv.id, "model": "model-x"},
        )
        assert pinned_res.status_code == 200
        assert pinned_res.json()["pool"] == "pool-b"
        assert pinned_res.json()["rate_limits"] is None
        assert pinned_res.json()["provider_usage_limits"]["scope"] == "Pool B"

        # Official session still gets the native Codex snapshot tagged with its pool.
        official_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": official_conv.id, "model": "model-x"},
        )
        assert official_res.status_code == 200
        assert official_res.json() == {
            "rate_limits": official_snapshot,
            "provider_usage_limits": None,
            "pool": "pool-a",
        }

        # Incomplete routed query model (e.g. "route-b/") must preserve the session's
        # persisted route pool rather than overwriting it and falling back to official.
        malformed_query_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": routed_conv.id, "model": "route-b/"},
        )
        assert malformed_query_res.status_code == 200
        assert malformed_query_res.json()["pool"] == "pool-b"
        assert malformed_query_res.json()["rate_limits"] is None

        # Unmapped external route, stale official pin on unmapped route, conflicting
        # override/report or query model, other-host (direct + inherited child)
        # sessions, and non-Codex sessions stay isolated from official.
        for sid, query_model in (
            (unmapped_conv.id, "other-route/model-x"),
            (stale_pin_unmapped_conv.id, "other-route/model-x"),
            (conflicting_report_conv.id, None),
            (routed_conv.id, "other-route/model-x"),
            (other_host_conv.id, "model-x"),
            (inherited_other_host_child.id, "model-x"),
            (ag_conv.id, None),
        ):
            params = {"session_id": sid}
            if query_model is not None:
                params["model"] = query_model
            res = await client.get(f"/v1/hosts/{_HOST_ID}/codex-rate-limits", params=params)
            assert res.status_code == 200
            assert res.json() == {
                "rate_limits": None,
                "provider_usage_limits": None,
                "pool": None,
            }

        for missing_id in ("f" * 32, "nonexistent_session_id"):
            missing_res = await client.get(
                f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
                params={"session_id": missing_id, "model": "model-x"},
            )
            assert missing_res.status_code == 404

        # Non-UUID database failures must propagate rather than turn into 404.
        from unittest.mock import patch

        from sqlalchemy.exc import OperationalError

        with patch.object(
            conv_store,
            "get_conversation",
            side_effect=OperationalError("SELECT 1", {}, Exception("db down")),
        ):
            with pytest.raises(OperationalError):
                await client.get(
                    f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
                    params={"session_id": official_conv.id, "model": "model-x"},
                )


async def test_codex_rate_limits_denies_missing_and_private_sessions_identically(
    db_uri: str,
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """Missing and unauthorized sessions return identical 404s (no existence oracle)."""
    from unittest.mock import MagicMock

    from omnigent.server.auth import LEVEL_OWNER

    app, registry, _host_store, conv_store = multi_user_app

    @app.exception_handler(OmnigentError)
    async def _handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        status = 404 if exc.code == ErrorCode.NOT_FOUND else 403
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    app.state.agent_quota_service = AgentQuotaService(
        conv_store, None, None, registry, _host_store
    )
    _host_store.upsert_on_connect(_HOST_ID, "bob-host", "bob")
    registry.register(
        _HOST_ID,
        MagicMock(),
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name="bob-host",
            codex_rate_limits={"captured_at": int(time.time()), "limits": []},
        ),
        owner="bob",
    )

    alice_conv = conv_store.create_conversation(
        title="alice-private",
        harness_override="codex-native",
        host_id=_HOST_ID,
        workspace="/opt/work/project",
        model_override="model-x",
    )
    app.state.permission_store.grant("alice", alice_conv.id, LEVEL_OWNER)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        headers = {"X-Test-User": "bob"}
        private_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": alice_conv.id, "model": "model-x"},
            headers=headers,
        )
        missing_uuid_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": "f" * 32, "model": "model-x"},
            headers=headers,
        )
        missing_bad_res = await client.get(
            f"/v1/hosts/{_HOST_ID}/codex-rate-limits",
            params={"session_id": "missing_session_id", "model": "model-x"},
            headers=headers,
        )
        assert private_res.status_code == 404
        assert missing_uuid_res.status_code == 404
        assert missing_bad_res.status_code == 404
        assert private_res.json() == missing_uuid_res.json() == missing_bad_res.json()


async def test_claude_usage_frame_becomes_a_host_tagged_claude_reading(db_uri: str) -> None:
    conversation_store = SqlAlchemyConversationStore(db_uri)
    service = AgentQuotaService(conversation_store, None, None, None, HostStore(db_uri))
    app, registry, _hs, _cs = _build_host_api_app(db_uri, agent_quota_service=service)
    comm = await _connect_host(app, registry)
    # A statusLine reading already exists for the same host.
    service.note_reading(
        RESERVED_USER_LOCAL,
        _HOST_ID,
        "claude",
        {
            "captured_at": int(time.time()) - 60,
            "windows": [
                {
                    "label": "w",
                    "aria_label": "weekly",
                    "used_percent": 10.0,
                    "duration_mins": 10_080,
                }
            ],
        },
    )
    # The host clock is an hour ahead; the server stamps the report on receipt.
    report = {
        "schema_version": 1,
        "observed_at": time.time() + 3600,
        "status": "available",
        "windows": [
            {
                "id": "w",
                "kind": "weekly",
                "label": "Weekly",
                "percent_used": 53.0,
                "window_minutes": 10_080,
                "resets_at": time.time() + 86_400,
            }
        ],
    }
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(HostClaudeUsageFrame(claude_usage=report)),
        }
    )
    for _ in range(50):
        claude = next(
            (a for a in service.overview(RESERVED_USER_LOCAL).accounts if a.id == "claude"), None
        )
        if claude is not None and claude.windows and claude.windows[0].percent_used == 53.0:
            break
        await asyncio.sleep(0.01)
    assert claude is not None
    assert claude.windows[0].percent_used == 53.0
    assert claude.read_at is not None and claude.read_at < time.time() + 60
    assert [host.host_id for host in claude.hosts] == [_HOST_ID]


async def test_antigravity_usage_frame_shows_two_native_accounts(db_uri: str) -> None:
    service = AgentQuotaService(
        SqlAlchemyConversationStore(db_uri), None, None, None, HostStore(db_uri)
    )
    app, registry, _hs, _cs = _build_host_api_app(db_uri, agent_quota_service=service)
    comm = await _connect_host(app, registry)
    resets = int(time.time()) + 3600
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": json.dumps(
                {
                    "kind": "host.antigravity_usage",
                    "buckets": {
                        "gemini": {
                            "5h": {
                                "percent_used": 12,
                                "resets_at": resets,
                                "account": "private@example.invalid",
                            }
                        },
                        "claude-gpt": {"7d": {"percent_used": 47, "resets_at": resets}},
                    },
                    "host_id": "untrusted-host",
                }
            ),
        }
    )
    for _ in range(50):
        accounts = [
            a for a in service.overview(RESERVED_USER_LOCAL).accounts if a.product == "antigravity"
        ]
        if len(accounts) == 2:
            break
        await asyncio.sleep(0.01)
    assert {a.id: a.windows[0].percent_used for a in accounts} == {
        f"native:antigravity:{_HOST_ID}:gemini": 12,
        f"native:antigravity:{_HOST_ID}:claude-gpt": 47,
    }
    assert all(a.kind == "native" and a.windows[0].resets_at == resets for a in accounts)
    assert all([host.host_id for host in a.hosts] == [_HOST_ID] for a in accounts)
    assert all("private@example.invalid" not in a.model_dump_json() for a in accounts)


async def test_claude_usage_frame_at_the_account_cap_keeps_the_tunnel_up(db_uri: str) -> None:
    conversation_store = SqlAlchemyConversationStore(db_uri)
    service = AgentQuotaService(conversation_store, None, None, None, HostStore(db_uri))
    app, registry, _hs, _cs = _build_host_api_app(db_uri, agent_quota_service=service)
    comm = await _connect_host(app, registry)
    filler = UsageReport(
        observed_at=time.time(),
        windows=[UsageWindow(id="w", kind="weekly", percent_used=1.0)],
    )
    for index in range(32):
        service.report_account(RESERVED_USER_LOCAL, f"acct{index}", filler)
    await comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(HostClaudeUsageFrame(claude_usage=filler.stored())),
        }
    )
    await asyncio.sleep(0.2)  # custom-lint: disable=sleep-then-assert -- observe tunnel survival
    assert registry.get(_HOST_ID) is not None
    claude = next(a for a in service.overview(RESERVED_USER_LOCAL).accounts if a.id == "claude")
    assert claude.windows[0].percent_used == 1.0


async def test_two_hosts_claude_usage_frames_stay_isolated_by_host(db_uri: str) -> None:
    from omnigent.server.agent_quota import QuotaContext

    conversation_store = SqlAlchemyConversationStore(db_uri)
    service = AgentQuotaService(conversation_store, None, None, None, HostStore(db_uri))
    app, registry, _hs, _cs = _build_host_api_app(db_uri, agent_quota_service=service)
    comm_a = await _connect_host(app, registry)
    host_b = "22222222222222222222222222222222"

    report_a = {
        "schema_version": 1,
        "observed_at": time.time(),
        "status": "available",
        "windows": [
            {
                "id": "w",
                "kind": "weekly",
                "label": "Weekly",
                "percent_used": 50.0,
                "window_minutes": 10_080,
                "resets_at": time.time() + 86_400,
            }
        ],
    }
    await comm_a.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(HostClaudeUsageFrame(claude_usage=report_a)),
        }
    )
    for _ in range(50):
        ov = service.overview(RESERVED_USER_LOCAL)
        claude = next((a for a in ov.accounts if a.id == "claude"), None)
        if claude is not None and claude.windows and claude.windows[0].percent_used == 50.0:
            break
        await asyncio.sleep(0.01)

    tmb_readings = service.pool_readings(QuotaContext(RESERVED_USER_LOCAL, _HOST_ID))
    assert tmb_readings["claude"].windows[0].percent_used == pytest.approx(50.0)
    hds_before = service.pool_readings(QuotaContext(RESERVED_USER_LOCAL, host_b))
    assert hds_before["claude"].state == "unknown"

    report_b = {
        **report_a,
        "windows": [{**report_a["windows"][0], "percent_used": 20.0}],
    }
    service.note_claude_usage(RESERVED_USER_LOCAL, host_b, report_b)
    hds_after = service.pool_readings(QuotaContext(RESERVED_USER_LOCAL, host_b))
    assert hds_after["claude"].windows[0].percent_used == pytest.approx(20.0)
    tmb_after = service.pool_readings(QuotaContext(RESERVED_USER_LOCAL, _HOST_ID))
    assert tmb_after["claude"].windows[0].percent_used == pytest.approx(50.0)


async def test_list_hosts_reports_sandbox_provider_for_managed_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a server-managed sandbox host carries its provider in the list.

    Clients (the web UI host pickers) hide sandbox-backed hosts based
    on this field. If it comes back None or missing for a managed
    host, sandbox hosts reappear in the pickers as if they were
    user-connectable machines.
    """
    app, _reg, host_store, _cs = host_api_app
    host_store.register_managed_host(
        host_id="b8a8862c405a01143b4373e2b155b02a",
        name="sandbox-host",
        # Auth is disabled in this fixture, so list_hosts resolves the
        # caller to the reserved "local" owner — the managed host must
        # belong to it to be visible.
        user_id="local",
        token="launch-token-secret",
        provider="modal",
        sandbox_id="sb-12345",
        token_expires_at=int(time.time()) + 3600,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    hosts = resp.json()["hosts"]
    assert len(hosts) == 1, (
        f"Expected exactly the managed host, got {len(hosts)} hosts. "
        "Either register_managed_host didn't persist or the owner "
        "filter excluded it."
    )
    assert hosts[0]["host_id"] == "b8a8862c405a01143b4373e2b155b02a"
    # Pre-registered managed hosts start offline until the in-sandbox
    # host process dials the tunnel.
    assert hosts[0]["status"] == "offline"
    assert hosts[0]["sandbox_provider"] == "modal"


async def test_get_host_returns_details(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify get_host returns the correct details for a connected host.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert resp.status_code == 200
    data = resp.json()
    assert data["host_id"] == _HOST_ID
    assert data["name"] == "test-laptop"
    assert data["status"] == "online"
    # Detail endpoint mirrors list_hosts: a tunnel-connected host is
    # not sandbox-backed, so the field is present and None.
    assert data["sandbox_provider"] is None


async def test_patch_host_default_workspace_persists_and_surfaces(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        patched = await client.patch(
            f"/v1/hosts/{_HOST_ID}",
            json={"default_workspace": "D:\\work\\Projects"},
        )
        listed = await client.get("/v1/hosts")

    assert patched.status_code == 200
    assert patched.json()["default_workspace"] == "D:\\work\\Projects"
    assert listed.json()["hosts"][0]["default_workspace"] == "D:\\work\\Projects"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        missing = await client.patch(f"/v1/hosts/{_HOST_ID}", json={})
        cleared = await client.patch(f"/v1/hosts/{_HOST_ID}", json={"default_workspace": None})
    assert missing.status_code == 422
    assert cleared.status_code == 200
    assert cleared.json()["default_workspace"] is None


@pytest.mark.parametrize(
    "value",
    ["relative/path", "~", "\\\\", "\\\\server", "ä:\\folder", "bad\x00path", "/" + "a" * 2048],
)
async def test_patch_host_default_workspace_rejects_invalid_paths(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    value: str,
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/v1/hosts/{_HOST_ID}", json={"default_workspace": value})

    assert response.status_code == 400


@pytest.mark.parametrize("value", ["\\\\server\\share", "/tmp/project "])
async def test_patch_host_default_workspace_preserves_valid_native_paths(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    value: str,
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(f"/v1/hosts/{_HOST_ID}", json={"default_workspace": value})

    assert response.status_code == 200
    assert response.json()["default_workspace"] == value


async def test_patch_host_default_workspace_reports_concurrent_owner_change(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, registry, host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)
    monkeypatch.setattr(host_store, "set_default_workspace", lambda *args, **kwargs: None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/v1/hosts/{_HOST_ID}", json={"default_workspace": "D:\\Projects"}
        )

    assert response.status_code == 409


async def test_hosts_api_surfaces_configured_harnesses(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    db_uri: str,
) -> None:
    """
    Verify the readiness map a host reports in its hello is persisted
    and surfaced by both GET /v1/hosts and GET /v1/hosts/{id}.

    This is the data path the web agent picker's "not configured"
    warning reads. If the map is dropped anywhere along
    hello → upsert_on_connect → hosts route, the picker silently
    stops warning (None reads as unknown).
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"claude-sdk": True, "codex": "needs-auth"},
        platform="win32",
    )
    other_app, other_registry, _other_hs, _other_cs = _build_host_api_app(db_uri)
    assert other_registry.get(_HOST_ID) is None

    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    # Exact map equality end-to-end: the False bit is what drives the
    # picker warning; a lossy encode/persist would drop it.
    assert listing.json()["hosts"][0]["configured_harnesses"] == {
        "claude-sdk": True,
        "codex": "needs-auth",
    }
    assert single.status_code == 200
    assert single.json()["configured_harnesses"] == {"claude-sdk": True, "codex": "needs-auth"}
    assert listing.json()["hosts"][0]["platform"] == "win32"
    assert single.json()["platform"] == "win32"


async def test_hosts_api_configured_harnesses_null_for_older_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that doesn't report readiness (older build) lists
    with configured_harnesses null — unknown, not {}.

    An empty dict would read as "explicitly reported, nothing
    configured" only if a key were looked up — but null is the
    contract the web helper keys on to suppress warnings entirely.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts")

    assert resp.status_code == 200
    assert resp.json()["hosts"][0]["configured_harnesses"] is None
    assert resp.json()["hosts"][0]["platform"] is None


async def test_hosts_api_gates_filesystem_roots_on_host_capability(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry, filesystem_roots=True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.json()["hosts"][0]["filesystem_roots"] is True
    assert single.json()["filesystem_roots"] is True


async def test_hosts_api_hides_filesystem_roots_for_older_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.json()["hosts"][0]["filesystem_roots"] is False
    assert single.json()["filesystem_roots"] is False


async def test_harness_accounts_are_live_only_and_login_support_is_explicit(
    db_uri: str,
) -> None:
    """Account PII follows the local tunnel and is never read from the host row."""
    app, registry, _hs, _cs = _build_host_api_app(db_uri, harness_install=True)
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"codex": True},
        harness_accounts={"codex": {"kind": "chatgpt", "email": "person@example.test"}},
        capabilities=[CAP_HARNESS_ACCOUNTS, CAP_HARNESS_LOGIN],
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        connected = (await client.get("/v1/hosts")).json()["hosts"][0]
    assert connected["harness_accounts"] == {
        "codex": {"kind": "chatgpt", "email": "person@example.test"}
    }
    assert connected["harness_accounts_supported"] is True
    assert connected["harness_login_supported"] is True

    other_app, _other_registry, _other_store, _other_conversations = _build_host_api_app(
        db_uri, harness_install=True
    )
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        disconnected = (await client.get("/v1/hosts")).json()["hosts"][0]
        detail = (await client.get(f"/v1/hosts/{_HOST_ID}")).json()
    assert "harness_accounts" not in disconnected
    assert "harness_accounts" not in detail
    assert disconnected["harness_accounts_supported"] is False
    assert detail["harness_accounts_supported"] is False
    assert disconnected["harness_login_supported"] is False
    assert detail["harness_login_supported"] is False


@pytest.mark.parametrize(
    ("capabilities", "supported"),
    [([CAP_LONG_SESSION_MESSAGES], True), ([], False)],
    ids=["current-host", "older-host"],
)
async def test_long_session_message_support_follows_the_live_host(
    db_uri: str, capabilities: list[str], supported: bool
) -> None:
    """Automation forms size instructions by what the polling host's runners accept."""
    app, registry, _hs, _cs = _build_host_api_app(db_uri)
    _comm = await _connect_host(app, registry, capabilities=capabilities)
    other_app, _other_registry, _other_store, _other_conversations = _build_host_api_app(db_uri)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = (await client.get("/v1/hosts")).json()["hosts"][0]
        detail = (await client.get(f"/v1/hosts/{_HOST_ID}")).json()
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        unverified = (await client.get("/v1/hosts")).json()["hosts"][0]

    assert listed["long_session_messages_supported"] is supported
    assert detail["long_session_messages_supported"] is supported
    # A replica without the tunnel can't confirm support.
    assert unverified["long_session_messages_supported"] is False


@pytest.mark.parametrize(
    ("harness_install", "capabilities", "expects_probe"),
    [
        (True, [CAP_HARNESS_ACCOUNTS], True),
        (lambda: True, [CAP_HARNESS_ACCOUNTS], True),
        (False, [CAP_HARNESS_ACCOUNTS], False),
        (lambda: False, [CAP_HARNESS_ACCOUNTS], False),
        (True, [], False),
    ],
    ids=["on", "callable-on", "off", "callable-off", "old-host"],
)
async def test_connect_requests_accounts_only_when_enabled_and_supported(
    db_uri: str,
    harness_install: bool | Callable[[], bool],
    capabilities: list[str],
    expects_probe: bool,
) -> None:
    """Registration stays non-blocking and only enabled capable hosts are probed."""
    app, registry, _host_store, _conversations = _build_host_api_app(
        db_uri,
        harness_install=harness_install,
    )
    comm = await _connect_host(app, registry, capabilities=capabilities)
    conn = registry.get(_HOST_ID)
    assert conn is not None
    for _ in range(20):
        if conn.pending_harness_account_probes:
            break
        await asyncio.sleep(0.01)

    assert bool(conn.pending_harness_account_probes) is expects_probe
    if expects_probe:
        output = await comm.receive_output(timeout=1)
        assert output["type"] == "websocket.send"
        assert isinstance(decode_host_frame(output["text"]), HostProbeAccountsFrame)


async def test_hosts_api_surfaces_gateway_inference(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify the gateway-inference map a host reports in its hello is held in
    memory and surfaced by both GET /v1/hosts and GET /v1/hosts/{id}.

    This is the signal the web UI gates Smart Routing on. If it is dropped
    anywhere along hello → host registry → hosts route, the UI would offer
    Smart Routing on a host whose apply layer cannot work.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(
        app,
        registry,
        configured_harnesses={"claude-native": True, "codex": True},
        gateway_inference={"claude-native": True, "codex": False},
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    assert listing.json()["hosts"][0]["gateway_inference"] == {
        "claude-native": True,
        "codex": False,
    }
    assert single.status_code == 200
    assert single.json()["gateway_inference"] == {"claude-native": True, "codex": False}


async def test_hosts_api_gateway_inference_null_for_older_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that never reported gateway inference lists with
    ``gateway_inference`` null — unknown, never ``{}``.

    ``{}`` would gate Smart Routing away from every old host; ``null`` is the
    contract the web helper keys on to leave it enabled.
    """
    app, registry, _hs, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get("/v1/hosts")
        single = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert listing.status_code == 200
    assert listing.json()["hosts"][0]["gateway_inference"] is None
    assert single.status_code == 200
    assert single.json()["gateway_inference"] is None


async def test_gateway_inference_reconverges_after_a_server_restart(
    db_uri: str,
) -> None:
    """
    Verify a restarted server re-learns gateway backing from the reconnect, with
    no database state behind it, and that router selection follows.

    The restart→unknown window is the cost of holding the map in memory, so it
    has to be bounded by the handshake: while the fresh replica has no report,
    the unknown-is-backed rule keeps the external router in play; the moment the
    host reconnects and re-reports "claude is off-gateway", selection drops back
    to the built-in judge — permanently, with nothing to migrate or backfill.
    """
    from omnigent.server.routes._sessions.common import set_server_host_registry
    from omnigent.server.routing_backend import RoutingBackends, gateway_backs_all, select_router

    external = object()
    local = object()
    backends = RoutingBackends(external=external, local=local)  # type: ignore[arg-type]

    def _source(host: object) -> str | None:
        choice = select_router(
            backends, gateway_backed=gateway_backs_all(host, ("claude-native",))
        )
        return choice.source if choice is not None else None

    app, registry, host_store, _cs = _build_host_api_app(db_uri)
    set_server_host_registry(registry)
    try:
        comm = await _connect_host(app, registry, gateway_inference={"claude-native": False})
        host = host_store.get_host(_HOST_ID)
        assert host is not None
        assert _source(host) == "oss-llm"

        # Restart: the hosts row survives, every in-memory report is gone.
        with contextlib.suppress(Exception):
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        restarted_app, restarted_registry, restarted_store, _cs2 = _build_host_api_app(db_uri)
        set_server_host_registry(restarted_registry)
        restarted_host = restarted_store.get_host(_HOST_ID)
        assert restarted_host is not None
        assert restarted_registry.gateway_inference(_HOST_ID) is None
        assert _source(restarted_host) == "databricks-aigw"

        # The host reconnects and re-reports; the replica converges.
        _recomm = await _connect_host(
            restarted_app,
            restarted_registry,
            gateway_inference={"claude-native": False},
        )
        assert restarted_registry.gateway_inference(_HOST_ID) == {"claude-native": False}
        assert _source(restarted_host) == "oss-llm"

        async with AsyncClient(
            transport=ASGITransport(app=restarted_app), base_url="http://test"
        ) as client:
            single = await client.get(f"/v1/hosts/{_HOST_ID}")
        assert single.json()["gateway_inference"] == {"claude-native": False}
    finally:
        set_server_host_registry(None)


async def test_get_host_404(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify get_host returns 404 for an unknown host_id.
    """
    app, _reg, _hs, _cs = host_api_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/aababcc3941edb738172734a9ab7bb8c")
    assert resp.status_code == 404


async def test_list_and_get_host_report_online_from_other_replica(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    db_uri: str,
) -> None:
    """
    Verify a host connected to replica B is reported as ``online``
    when ``GET /v1/hosts`` and ``GET /v1/hosts/{host_id}`` are
    served by replica A.

    The hosts table is the cross-replica source of truth for
    ``status``; if either endpoint instead reads from its own
    in-memory :class:`HostRegistry`, the host will incorrectly
    appear as ``offline`` on every replica except the one that
    owns the WebSocket. This test simulates that topology with
    two routers backed by the same DB but distinct registries.
    """
    app, registry_b, _hs, _cs = host_api_app
    # Replica B owns the WebSocket connection.
    _comm = await _connect_host(app, registry_b)

    # Replica A: fresh app, fresh registry, same DB. It never sees
    # the host's WebSocket — only the persisted row.
    registry_a = HostRegistry()
    host_store_a = HostStore(db_uri)
    conv_store_a = SqlAlchemyConversationStore(db_uri)
    app_a = FastAPI()
    app_a.include_router(
        create_hosts_router(registry_a, host_store_a, conv_store_a),
        prefix="/v1",
    )
    assert registry_a.get(_HOST_ID) is None, (
        "Test setup is broken: replica A's registry should be empty."
    )

    async with AsyncClient(
        transport=ASGITransport(app=app_a),
        base_url="http://test",
    ) as client:
        list_resp = await client.get("/v1/hosts")
        get_resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert list_resp.status_code == 200
    hosts = list_resp.json()["hosts"]
    assert len(hosts) == 1, f"Replica A should see 1 host via the shared DB, got {len(hosts)}."
    assert hosts[0]["status"] == "online", (
        "Replica A reported offline for a host connected to replica B — "
        "the read path is consulting the local registry instead of the DB."
    )

    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "online", (
        "GET /v1/hosts/{id} reported offline for a host connected to "
        "replica B — same bug as list_hosts."
    )


async def test_list_hosts_reports_offline_after_disconnect(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a host that has disconnected is reported as ``offline``.

    After the tunnel close callback runs ``set_offline``, the DB
    row's ``status`` flips to ``"offline"`` and the API must
    reflect that.
    """
    app, registry, host_store, _cs = host_api_app
    comm = await _connect_host(app, registry)

    # Close the tunnel; the disconnect callback writes
    # status="offline" to the DB.
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    for _ in range(200):
        row = host_store.get_host(_HOST_ID)
        if row is not None and row.status == "offline":
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("host did not transition to offline within 2s")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/v1/hosts")
        get_resp = await client.get(f"/v1/hosts/{_HOST_ID}")

    assert list_resp.status_code == 200
    assert list_resp.json()["hosts"][0]["status"] == "offline"
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "offline"


@pytest.mark.parametrize(
    "nested,enabled,policy,previous_host,expected_status",
    [
        (False, True, "current_host", None, 200),
        (False, True, "current_host", "3" * 32, 200),
        (True, True, "current_host", _HOST_ID, 200),
        (True, True, "any_host", "3" * 32, 200),
        (True, True, "current_host", "3" * 32, 403),
        (True, True, "current_host_or_new_sandbox", "3" * 32, 403),
        (True, False, "current_host", "3" * 32, 200),
    ],
)
async def test_launch_runner_happy_path(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
    enabled: bool,
    policy: str,
    previous_host: str | None,
    expected_status: int,
) -> None:
    """
    Verify the full launch flow: host receives launch frame, responds
    with 'launched', endpoint returns runner_id.

    If the host never receives the frame, the send_text path is broken.
    If the future doesn't resolve, the receive loop routing is broken.
    """
    monkeypatch.setenv("OMNIGENT_FEATURES", "sibling_sessions" if enabled else "-sibling_sessions")
    app, registry, _hs, conv_store = _build_host_api_app(db_uri)
    app.state.sibling_session_destinations = lambda: SiblingSessionDestinations(policy)
    comm = await _connect_host(app, registry)

    conv = conv_store.create_conversation(
        agent_id=None, host_id=previous_host, workspace="/tmp/source" if previous_host else None
    )
    if nested:
        source = conv_store.create_conversation(
            agent_id=None, host_id=previous_host, workspace="/tmp/source"
        )
        conv_store.add_new_sibling(source.id, conv.id, user_id=None)

    for title in ("shared-a", "shared-b"):
        conv_store.create_conversation(
            title=title, runner_id="1" * 32, host_id=_HOST_ID, workspace="/opt/work/shared"
        )

    async def _respond_to_launch() -> None:
        """Read the launch frame from the host's outbound queue and respond."""
        conn = registry.get(_HOST_ID)
        assert conn is not None
        # Drain until we find the launch frame (skip pings).

        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

        for _ in range(20):
            output = await comm.receive_output(timeout=budget(_LAUNCH_FRAME_TIMEOUT_S))
            if output["type"] != "websocket.send":
                continue
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostLaunchRunnerFrame):
                assert frame.retain_runner_ids == ["1" * 32]
                result = encode_host_frame(
                    HostLaunchRunnerResultFrame(
                        request_id=frame.request_id,
                        status="launched",
                        runner_id="runner_token_abc",
                    )
                )
                await comm.send_input(
                    {"type": "websocket.receive", "text": result},
                )
                return
        raise AssertionError("Host never received launch frame")

    responder = asyncio.create_task(_respond_to_launch()) if expected_status == 200 else None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={
                "session_id": conv.id,
                "workspace": "/tmp/test-workspace",
            },
        )

    if responder is not None:
        await responder

    assert resp.status_code == expected_status, resp.text
    if expected_status == 403:
        unchanged = conv_store.get_conversation(conv.id)
        assert unchanged is not None and unchanged.runner_id is None
        assert unchanged.host_id == previous_host
        assert unchanged.family_id == source.id
        assert "server policy" in resp.text
        assert registry.get(_HOST_ID).outbound_queue.empty()
        return

    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["status"] == "launching"
    # runner_id should be a deterministic hash of the binding token.
    assert data["runner_id"].startswith("runner_token_")

    # Session row should have runner_id and host_id set.
    updated_conv = conv_store.get_conversation(conv.id)
    assert updated_conv is not None
    assert updated_conv.runner_id == data["runner_id"], (
        "runner_id should be written to the session row before sending the launch frame"
    )
    assert updated_conv.host_id == _HOST_ID, "host_id should be written to the session row"


@pytest.mark.parametrize(
    (
        "wire_error_code",
        "launch_error",
        "expected_status",
        "expected_error_code",
        "expected_fragment",
    ),
    [
        (
            HARNESS_NOT_CONFIGURED_ERROR_CODE,
            "harness 'codex' is not configured — run `omnigent setup`",
            412,
            HARNESS_NOT_CONFIGURED_ERROR_CODE,
            "omnigent setup",
        ),
        (
            WORKSPACE_MISSING_ERROR_CODE,
            "runner log tail: SECRET_TOKEN\nforged workspace failure",
            410,
            WORKSPACE_MISSING_ERROR_CODE,
            "workspace path does not exist: /tmp/test-workspace",
        ),
        (
            None,
            "workspace path does not exist: /tmp/test-workspace",
            410,
            WORKSPACE_MISSING_ERROR_CODE,
            "workspace path does not exist: /tmp/test-workspace",
        ),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
async def test_launch_runner_categorical_failure_returns_specific_status(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    nested: bool,
    wire_error_code: str | None,
    launch_error: str,
    expected_status: int,
    expected_error_code: str,
    expected_fragment: str,
) -> None:
    """
    Verify the dedicated endpoint maps safe categorical host refusals
    to a specific status and code, after rolling back the runner bind.

    If this degrades to the generic 502, the client loses the
    machine-readable cause on the fork-resume relaunch path. For a
    missing workspace, the message must be rebuilt from the authorized
    request path rather than reflecting arbitrary host output.
    """
    from omnigent.errors import OmnigentError

    monkeypatch.setenv("OMNIGENT_FEATURES", "sibling_sessions")
    app, registry, _hs, conv_store = _build_host_api_app(db_uri)
    app.state.sibling_session_destinations = lambda: SiblingSessionDestinations.CURRENT_HOST

    # The bare test app has no exception handlers; register the same
    # OmnigentError → JSON handler create_app installs (app.py), so the
    # route's raise surfaces exactly as it would in production wiring.
    @app.exception_handler(OmnigentError)
    async def _handle(request: object, exc: OmnigentError) -> JSONResponse:
        """Convert OmnigentError to the production JSON error shape.

        :param request: The incoming request (unused).
        :param exc: The application error raised by the route.
        :returns: The same JSON body create_app's handler produces.
        """
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    comm = await _connect_host(app, registry)
    conv = conv_store.create_conversation(agent_id=None)
    if nested:
        conv_store.set_host_id(conv.id, _HOST_ID, workspace="/tmp/source")
        source = conv_store.create_conversation(agent_id=None)
        conv_store.add_new_sibling(source.id, conv.id, user_id=None)
        profiles = SandboxProfileStore(conv_store)
        snapshot = {
            "provider": "test",
            "id": "build",
            "revision": "v1",
            "name": "Build",
            "description": "",
            "user_id": RESERVED_USER_LOCAL,
            "workspace_id": 0,
        }
        profiles.bind_session(conv.id, snapshot)

    async def _refuse_launch() -> None:
        """Reply ``failed`` with the parameterized structured code."""
        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

        for _ in range(20):
            output = await comm.receive_output(timeout=budget(_LAUNCH_FRAME_TIMEOUT_S))
            if output["type"] != "websocket.send":
                continue
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostLaunchRunnerFrame):
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostLaunchRunnerResultFrame(
                                request_id=frame.request_id,
                                status="failed",
                                error=launch_error,
                                error_code=wire_error_code,
                            )
                        ),
                    },
                )
                return
        raise AssertionError("Host never received launch frame")

    responder = asyncio.create_task(_refuse_launch())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp/test-workspace"},
        )
    await responder

    # A specific client status with the machine-readable code, not the generic 502.
    assert resp.status_code == expected_status, (
        f"Expected {expected_status}, got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body["error"]["code"] == expected_error_code
    assert expected_fragment in body["error"]["message"]
    if expected_error_code == WORKSPACE_MISSING_ERROR_CODE:
        assert body["error"]["message"] == (
            "host failed to launch runner: workspace path does not exist: /tmp/test-workspace"
        )
        assert "SECRET_TOKEN" not in body["error"]["message"]
        assert "forged workspace failure" not in body["error"]["message"]

    updated = conv_store.get_conversation(conv.id)
    assert updated is not None
    assert updated.runner_id is None, "failed launch must unbind runner_id"
    assert updated.host_id == (_HOST_ID if nested else None)
    if nested:
        assert updated.workspace == "/tmp/source"
        assert profiles.get_session_snapshot(conv.id) == snapshot
        responder = asyncio.create_task(_refuse_launch())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            retry = await client.post(
                f"/v1/hosts/{_HOST_ID}/runners",
                json={"session_id": conv.id, "workspace": "/tmp/test-workspace"},
            )
        await responder
        assert retry.status_code == expected_status, retry.text


async def test_launch_runner_409_host_offline(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify launch returns 409 when the host is in the DB but not
    connected.

    If it returns 200, the offline check is missing.
    """
    app, _reg, host_store, conv_store = host_api_app
    host_store.upsert_on_connect(_HOST_ID, "laptop", "local")
    host_store.set_offline(_HOST_ID)

    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 409


@pytest.mark.parametrize("cross_host", [False, True])
async def test_launch_runner_400_already_bound(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    cross_host: bool,
) -> None:
    """
    Verify launch returns 400 when the session already has a runner.

    If it returns 200, a second runner would be spawned for the
    same session, causing routing confusion.
    """
    app, registry, _hs, conv_store = host_api_app
    _comm = await _connect_host(app, registry)

    conv = conv_store.create_conversation(
        agent_id=None,
        runner_id="runner_existing",
    )
    if cross_host:
        conv_store.set_host_id(conv.id, "3" * 32, workspace="/tmp/source")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 400
    unchanged = conv_store.get_conversation(conv.id)
    assert unchanged.runner_id == "runner_existing"
    assert unchanged.host_id == ("3" * 32 if cross_host else None)


async def test_launch_runner_404_unknown_host(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify launch returns 404 when the host doesn't exist.
    """
    app, _reg, _hs, conv_store = host_api_app
    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/aababcc3941edb738172734a9ab7bb8c/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
        )
    assert resp.status_code == 404


@pytest.mark.parametrize("launcher_failed", [False, True])
async def test_restart_round_trip_over_fake_tunnel(host_api_app, launcher_failed):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_HOST_RESTART, HostRestartFrame, HostRestartResultFrame
    from omnigent.runner.host_restart import HOST_RESTART_TOOL_HEADER

    app, registry, _store, conversations = host_api_app
    requester = conversations.create_conversation(
        agent_id=None, host_id=_HOST_ID, workspace="/opt/work/project"
    )
    comm = await _connect_host(
        app, registry, capabilities=[CAP_HOST_RESTART], supervised="launchd", started_at=1
    )
    options = {"requested_by_session_id": requester.id}
    app.state.host_restart_post_event = post_event = AsyncMock(return_value={"forwarded": True})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def request(body, headers=None):
            task = asyncio.create_task(
                client.post(f"/v1/hosts/{_HOST_ID}/restart", json=body, headers=headers)
            )
            while True:
                output = await comm.receive_output(timeout=budget(2))
                try:
                    frame = decode_host_frame(output["text"])
                except ValueError:
                    continue
                if isinstance(frame, HostRestartFrame):
                    break
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(
                        HostRestartResultFrame(
                            frame.request_id,
                            True,
                            supervisor="launchd",
                            running_sessions=[requester.id],
                            runner_count=1,
                        )
                    ),
                }
            )
            return frame, await task

        frame, preview = await request(options)
        assert frame.dry_run is True
        assert preview.status_code == 200
        assert preview.json()["caller_on_host"] is True
        assert registry.restarts.active == {}
        headers = {HOST_RESTART_TOOL_HEADER: "1"}
        missing = await client.post(
            f"/v1/hosts/{_HOST_ID}/restart", json={"dry_run": False}, headers=headers
        )
        assert missing.status_code == 409
        registry.restarts.previews[preview.json()["preview_id"]].tool_approved = True
        frame, response = await request(
            {**options, "dry_run": False, "preview_id": preview.json()["preview_id"]},
            headers=headers,
        )
        assert frame.dry_run is False
        assert response.status_code == 200
        request_id = response.json()["request_id"]
        status_path = f"/v1/hosts/{_HOST_ID}/restart/{request_id}"
        assert (await client.get(status_path)).json()["phase"] == "draining"
        phase = "failed" if launcher_failed else "stopping"
        reason = (
            "host.service_launcher executable is missing or not executable: /opt/work/launcher"
            if launcher_failed
            else None
        )
        await comm.send_input(
            {
                "type": "websocket.receive",
                "text": encode_host_frame(
                    HostRestartResultFrame(
                        frame.request_id, not launcher_failed, reason, phase=phase
                    )
                ),
            }
        )
        for _ in range(100):
            if (await client.get(status_path)).json()["phase"] == phase:
                break
            await asyncio.sleep(0.01)
        status = (await client.get(status_path)).json()
        assert status["phase"] == phase
        if launcher_failed:
            assert status["reason"] == reason
            assert status["offline_seconds"] is None
            assert status["cut_sessions"] == []
            assert registry.restarts.active == {}
        else:
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=budget(2))
            assert (await client.get(status_path)).json()["phase"] == "waiting_reconnect"
            comm = await _connect_host(
                app, registry, capabilities=[CAP_HOST_RESTART], supervised="launchd", started_at=2
            )
            assert (await client.get(status_path)).json()["phase"] == "done"
        for _ in range(100):
            if post_event.await_count:
                break
            await asyncio.sleep(0.01)
        assert post_event.await_args.kwargs["acting_user_id"] is None
        assert post_event.await_args.args[1] == requester.id
        assert (reason or "done") in post_event.await_args.args[2].data["content"][0]["text"]
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=budget(2))
    await registry.restarts.shutdown()


async def test_restart_owner_offline_supervisor_and_requester_guards(multi_user_app):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_HOST_RESTART

    app, registry, hosts, conversations = multi_user_app

    @app.exception_handler(OmnigentError)
    async def restart_error_response(_request, error):
        return JSONResponse(
            status_code=error.http_status,
            content={"error": {"code": error.code, "message": error.message}},
        )

    hosts.upsert_on_connect(_HOST_ID, "test", "owner@example.test")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = f"/v1/hosts/{_HOST_ID}/restart"
        response = await client.post(path, json={}, headers={"x-test-user": "other@example.test"})
        assert response.status_code == 403
        headers = {"x-test-user": "owner@example.test"}
        assert (await client.post(path, json={}, headers=headers)).status_code == 409
        conn = registry.register(
            _HOST_ID, AsyncMock(), HostHelloFrame("test", 1, "test"), "owner@example.test"
        )
        assert (await client.post(path, json={}, headers=headers)).status_code == 409
        conn.hello.capabilities = [CAP_HOST_RESTART]
        conn.hello.supervised = "launchd"
        foreign = conversations.create_conversation(agent_id=None)
        assert (
            await client.post(path, json={"requested_by_session_id": foreign.id}, headers=headers)
        ).status_code == 403
        assert (
            await client.post(path, json={"dry_run": False}, headers=headers)
        ).status_code == 403


@pytest.mark.parametrize(
    "credential", ["runner", "forged-tool", "browser", "missing-origin", "untrusted-origin"]
)
async def test_restart_execution_requires_browser_or_approved_tool(
    auth_app, auth_client, db_uri, monkeypatch, credential
):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_HOST_RESTART, HostRestartResultFrame
    from omnigent.runner.host_restart import HOST_RESTART_TOOL_HEADER
    from omnigent.server.accounts_config import AccountsConfig
    from omnigent.server.oidc import mint_session_cookie

    owner = "owner@example.test"
    provider = auth_app.state.mcp_registry_auth
    config = AccountsConfig(b"a" * 32, 8, "http://test", None, 3600, 300)
    monkeypatch.setattr(provider, "_source", "accounts")
    monkeypatch.setattr(provider, "_accounts_config", config)
    registry = auth_app.state.host_registry
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(_HOST_ID, "test", owner)
    auth_app.include_router(
        create_hosts_router(
            registry, hosts, SqlAlchemyConversationStore(db_uri), auth_provider=provider
        ),
        prefix="/v1",
    )
    registry.register(
        _HOST_ID,
        AsyncMock(),
        HostHelloFrame("test", 1, "test", capabilities=[CAP_HOST_RESTART], supervised="launchd"),
        owner,
    )
    frames = []

    def reply(connection, raw):
        frame = decode_host_frame(raw)
        frames.append(frame)
        connection.pending_restarts[frame.request_id].set_result(
            HostRestartResultFrame(frame.request_id, True, supervisor="launchd")
        )

    monkeypatch.setattr(registry, "send_text", reply)
    runner_token = provider.mint_runner_token(owner, 60)
    assert runner_token is not None
    bearer = {"Authorization": f"Bearer {runner_token}"}
    path = f"/v1/hosts/{_HOST_ID}/restart"
    try:
        preview = await auth_client.post(path, json={"dry_run": True}, headers=bearer)
        assert preview.status_code == 200, preview.text
        assert len(frames) == 1 and frames[0].dry_run
        preview_id = preview.json()["preview_id"]
        registry.restarts.previews[preview_id].tool_approval_id = "elicit_unanswered_restart"
        frames.clear()
        if credential in ("runner", "forged-tool"):
            headers = {**bearer, "Origin": "http://test"}
            if credential == "forged-tool":
                headers[HOST_RESTART_TOOL_HEADER] = "1"
        else:
            auth_client.cookies.set(
                config.session_cookie_name,
                mint_session_cookie(
                    owner, config.cookie_secret, 8, "accounts", browser_session=True
                ),
            )
            headers = (
                {}
                if credential == "missing-origin"
                else {
                    "Origin": "https://untrusted.example.test"
                    if credential == "untrusted-origin"
                    else "http://test"
                }
            )
        response = await auth_client.post(
            path, json={"dry_run": False, "preview_id": preview_id}, headers=headers
        )
        if credential == "browser":
            assert response.status_code == 200, response.text
            assert len(registry.restarts.records) == 1
            assert len(frames) == 1 and not frames[0].dry_run
            auth_client.cookies.clear()
            status = await auth_client.get(
                f"{path}/{response.json()['request_id']}", headers=bearer
            )
            assert status.status_code == 200 and status.json()["phase"] == "draining"
        else:
            assert response.status_code == (409 if credential == "forged-tool" else 403), (
                response.text
            )
            assert not registry.restarts.records and not registry.restarts.active
            assert not frames
            assert preview_id in registry.restarts.previews
    finally:
        await registry.restarts.shutdown()


async def test_restart_tool_requires_approved_preview_and_never_refreshes_it(
    host_api_app, monkeypatch
):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_HOST_RESTART, HostRestartResultFrame
    from omnigent.runner.host_restart import HOST_RESTART_TOOL_HEADER

    app, registry, hosts, conversations = host_api_app
    hosts.upsert_on_connect(_HOST_ID, "test", "local")
    requester = conversations.create_conversation(agent_id=None)
    registry.register(
        _HOST_ID,
        AsyncMock(),
        HostHelloFrame("test", 1, "test", capabilities=[CAP_HOST_RESTART], supervised="launchd"),
        None,
    )
    frames = []

    def reply(connection, raw):
        frame = decode_host_frame(raw)
        frames.append(frame)
        connection.pending_restarts[frame.request_id].set_result(
            HostRestartResultFrame(frame.request_id, True, supervisor="launchd")
        )

    monkeypatch.setattr(registry, "send_text", reply)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = f"/v1/hosts/{_HOST_ID}/restart"
        body = {"requested_by_session_id": requester.id}
        preview = (await client.post(path, json=body)).json()
        headers = {HOST_RESTART_TOOL_HEADER: "1"}
        assert (await client.post(path, json=body, headers=headers)).status_code == 409
        assert (
            await client.post(
                path,
                json={**body, "dry_run": False, "preview_id": preview["preview_id"]},
                headers=headers,
            )
        ).status_code == 409
        stored = registry.restarts.previews[preview["preview_id"]]
        stored.tool_approved = True
        claimed = await client.post(path, json=body, headers=headers)
        assert claimed.json() == preview
        assert len(frames) == 1
        stored.expires = registry.restarts.clock() - 1
        assert (await client.post(path, json=body, headers=headers)).status_code == 409
        assert len(frames) == 1


# ── Multi-user ownership tests ────────────────────────


class _StubAuthProvider:
    """Auth provider that returns a user ID from a request header.

    Lets tests simulate multiple users by setting ``X-Test-User``.

    :param header: Header name to read.
    """

    def __init__(self, header: str = "x-test-user") -> None:
        """Initialize with a header name.

        :param header: HTTP header carrying the user identity.
        """
        self._header = header

    def get_user_id(self, request: object) -> str | None:
        """Extract user ID from the request header.

        :param request: FastAPI Request or WebSocket.
        :returns: User ID string, or ``None`` if absent.
        """
        headers = getattr(request, "headers", {})
        return headers.get(self._header)


@pytest.fixture()
def multi_user_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """App with auth provider for multi-user ownership tests.

    :param db_uri: SQLite URI.
    :returns: Tuple of (app, registry, host_store, conv_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    auth = _StubAuthProvider()
    app = FastAPI()
    # Stash the permission store so tests can set up session grants.
    app.state.permission_store = permission_store
    app.include_router(
        # local_single_user=False: this fixture models a deployed
        # multi-user server, so host_id re-own must be refused (the
        # behavior under test). Override the suite-wide single-user
        # default from tests/conftest.py (OMNIGENT_LOCAL_SINGLE_USER=1),
        # which create_host_tunnel_router would otherwise read from env.
        create_host_tunnel_router(
            registry, host_store, auth_provider=auth, local_single_user=False
        ),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=permission_store,
            harness_install=True,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_skills_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    return app, registry, host_store, conv_store


async def test_list_hosts_filters_by_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that GET /v1/hosts only returns hosts owned by the
    requesting user.

    If alice sees bob's host, the owner filter is broken and
    host enumeration is possible across users.
    """
    _app, _reg, host_store, _cs = multi_user_app
    host_store.upsert_on_connect(
        "f54bb9272002938a3a934bfcb6bb228a", "alice-laptop", "alice@test.com"
    )
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        # Alice sees only her host.
        resp = await client.get(
            "/v1/hosts",
            headers={"x-test-user": "alice@test.com"},
        )
        assert resp.status_code == 200
        host_ids = {h["host_id"] for h in resp.json()["hosts"]}
        assert host_ids == {"f54bb9272002938a3a934bfcb6bb228a"}, (
            f"Alice should only see f54bb9272002938a3a934bfcb6bb228a, got {host_ids}. "
            "Owner filtering on GET /v1/hosts is broken."
        )

        # Bob sees only his host.
        resp = await client.get(
            "/v1/hosts",
            headers={"x-test-user": "bob@test.com"},
        )
        host_ids = {h["host_id"] for h in resp.json()["hosts"]}
        assert host_ids == {"774d8c150c0060ddb61a91b23b64a0d0"}, (
            f"Bob should only see 774d8c150c0060ddb61a91b23b64a0d0, got {host_ids}."
        )


async def test_get_host_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that GET /v1/hosts/{id} returns 403 when the requesting
    user doesn't own the host.

    If it returns 200, a user can read another user's host details,
    which is an information leak.
    """
    _app, _reg, host_store, _cs = multi_user_app
    host_store.upsert_on_connect(
        "294391bc835cde1130ef2a02dcd2b7b3", "alice-laptop", "alice@test.com"
    )

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        resp = await client.get(
            "/v1/hosts/294391bc835cde1130ef2a02dcd2b7b3",
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 403, (
        f"Expected 403 for wrong owner, got {resp.status_code}. "
        "Owner check on GET /v1/hosts/{{id}} is missing."
    )


async def test_patch_host_default_workspace_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """A user cannot change another user's picker starting directory."""
    app, _registry, host_store, _cs = multi_user_app
    host_id = "6a4670481346725470e480959336424b"
    host_store.upsert_on_connect(host_id, "alice-laptop", "alice@test.com")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.patch(
            f"/v1/hosts/{host_id}",
            headers={"x-test-user": "bob@test.com"},
            json={"default_workspace": "D:\\Bob"},
        )

    assert response.status_code == 403
    stored = host_store.get_host(host_id)
    assert stored is not None
    assert stored.default_workspace is None


async def test_refresh_harness_accounts_requires_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """Account probing cannot be triggered on another user's machine."""
    app, registry, host_store, _conversations = multi_user_app
    host_id = "294391bc835cde1130ef2a02dcd2b7b3"
    host_store.upsert_on_connect(host_id, "alice-laptop", "alice@test.com")
    _register_fake_host(registry, host_id, "alice@test.com")
    conn = registry.get(host_id)
    assert conn is not None
    conn.hello.capabilities = [CAP_HARNESS_ACCOUNTS]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            f"/v1/hosts/{host_id}/harnesses/accounts/refresh",
            headers={"x-test-user": "bob@test.com"},
        )

    assert response.status_code == 403


@pytest.mark.parametrize("user,status", [(None, 401), ("bob@test.com", 403)])
async def test_host_skills_requires_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    user: str | None,
    status: int,
) -> None:
    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError

    app, registry, host_store, _cs = multi_user_app

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    host_id = "294391bc835cde1130ef2a02dcd2b7b3"
    host_store.upsert_on_connect(host_id, "alice-laptop", "alice@test.com")
    _register_fake_host(registry, host_id, "alice@test.com")
    conn = registry.get(host_id)
    assert conn is not None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": host_id, "harness": "claude-native", "path": "~"},
            headers={"x-test-user": user} if user else {},
        )
    assert response.status_code == status, response.text
    assert conn.outbound_queue.empty()
    assert conn.pending_skills == {}


async def test_launch_runner_403_wrong_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify that POST /v1/hosts/{id}/runners returns 403 when the
    requesting user doesn't own the host.

    If it returns 200, a user can launch runners on another user's
    machine — a critical security violation.
    """
    _app, registry, host_store, conv_store = multi_user_app
    host_store.upsert_on_connect(
        "a20f57f124c33161e2e17a8998af5b1f", "alice-laptop", "alice@test.com"
    )
    from omnigent.host.frames import HostHelloFrame

    registry.register(
        "a20f57f124c33161e2e17a8998af5b1f",
        type(
            "FakeWS",
            (),
            {
                "send_text": lambda self, d: None,
                "receive_text": lambda self: "",
            },
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="alice-laptop"),
        owner="alice@test.com",
    )
    conv = conv_store.create_conversation(agent_id=None)

    async with AsyncClient(transport=ASGITransport(app=_app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/a20f57f124c33161e2e17a8998af5b1f/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 403, (
        f"Expected 403 for wrong owner on launch, got {resp.status_code}. "
        "Owner check on POST /v1/hosts/{{id}}/runners is missing."
    )


async def test_launch_runner_validates_workspace_boundary(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST /v1/hosts/{id}/runners validates the requested workspace against
    the agent's ``os_env.cwd`` sandbox boundary (W6) and rejects an
    out-of-boundary path with 400, leaving the session unbound.

    Without this, an owner could bind an arbitrary workspace via this
    bind-existing-session-to-host shortcut and escape the agent's declared
    sandbox — the boundary check ``POST /v1/sessions`` enforces would be
    skipped. ``validate_workspace`` itself (with its host.stat round-trip)
    is covered by the session-create + e2e suites; here we assert the
    endpoint wires it in and maps failures to 400 before binding.
    """
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.routes import _workspace_validation
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")

    # Single-user wiring (no auth_provider): resolve_host_launch authorizes
    # against the local owner so we reach the workspace validation directly.
    app = FastAPI()
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
        ),
        prefix="/v1",
    )

    host_store.upsert_on_connect(_HOST_ID, "laptop", "local")
    registry.register(
        _HOST_ID,
        type(
            "FakeWS",
            (),
            {"send_text": lambda self, d: None, "receive_text": lambda self: ""},
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="laptop"),
        owner="local",
    )
    conv = conv_store.create_conversation(agent_id=None)

    seen: dict[str, object] = {}

    async def _fake_validate_workspace(
        *,
        host_registry: object,
        host_id: str,
        workspace: str,
        spec_cwd: str | None,
        host_name_for_errors: str | None = None,
    ) -> str:
        """Stand in for validate_workspace; record input and reject."""
        seen["workspace"] = workspace
        raise _workspace_validation.WorkspaceValidationError(
            f"workspace '{workspace}' is outside the agent's required path"
        )

    monkeypatch.setattr(_workspace_validation, "validate_workspace", _fake_validate_workspace)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": conv.id, "workspace": "/etc"},
        )

    assert resp.status_code == 400, (
        f"out-of-boundary workspace must be rejected with 400, got {resp.status_code}: {resp.text}"
    )
    assert "outside the agent's required path" in resp.json()["detail"]
    # The endpoint validated exactly the caller-supplied workspace.
    assert seen.get("workspace") == "/etc"
    # Rejected BEFORE binding: a failed validation must not leave a runner.
    refetched = conv_store.get_conversation(conv.id)
    assert refetched is not None
    assert refetched.runner_id is None, "a rejected launch must not bind a runner"


async def test_tunnel_rejects_unauthenticated_when_auth_enabled(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    With an auth provider configured, a tunnel connection carrying no
    identity is closed (4004), not silently granted RESERVED_USER_LOCAL.

    Regression for the fail-closed fix: if the tunnel fell back to
    ``local`` on missing identity, an unauthenticated peer would be
    treated as the admin-equivalent local user and could
    hijack or enumerate other users' hosts.
    """
    app, registry, host_store, _cs = multi_user_app
    host_id = "3eeb18892635b9ed8ba2d060c8f58dd4"
    path = f"/v1/hosts/{host_id}/tunnel"
    # No x-test-user header -> stub auth returns None -> unauthenticated.
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})

    # Unauthenticated peers are refused BEFORE the WS upgrade, so the
    # first (and only) output is the close — no accept, no frame exchange.
    closed = await comm.receive_output(timeout=budget(1.0))
    assert closed["type"] == "websocket.close", (
        f"expected the tunnel to close on missing identity before accept, got {closed!r}"
    )
    # 4004 = our "unauthenticated" close code.
    assert closed.get("code") == 4004, f"expected close code 4004, got {closed.get('code')!r}"
    # Fail-closed: nothing registered in-memory and nothing persisted, so
    # RESERVED_USER_LOCAL was never written as the host owner.
    assert registry.get(host_id) is None
    assert host_store.get_host(host_id) is None


async def test_tunnel_accepts_authenticated_owner(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    With auth configured, a tunnel carrying a valid identity registers
    the host owned by that user — the fail-closed check must not break
    the authenticated happy path.
    """
    app, registry, host_store, _cs = multi_user_app
    host_id = "d66146fe4cc6b0dc1d342f6a89475046"
    path = f"/v1/hosts/{host_id}/tunnel"
    scope = _websocket_scope(path)
    # Authenticated as alice via the stub's x-test-user header.
    scope["headers"] = [(b"x-test-user", b"alice@test.com")]
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(1.0))
    assert accepted["type"] == "websocket.accept"
    await comm.send_input(
        {"type": "websocket.receive", "text": _make_hello()},
    )
    while registry.get(host_id) is None:
        await asyncio.sleep(0.01)

    conn = registry.get(host_id)
    assert conn is not None
    # Owner comes from the authenticated identity, not the local fallback.
    assert conn.owner == "alice@test.com"
    stored = host_store.get_host(host_id)
    assert stored is not None
    assert stored.user_id == "alice@test.com"


def _register_fake_host(registry: HostRegistry, host_id: str, owner: str) -> None:
    """Register an online host with a no-op WebSocket for ownership tests."""
    registry.register(
        host_id,
        type(
            "FakeWS",
            (),
            {
                "send_text": lambda self, d: None,
                "receive_text": lambda self: "",
            },
        )(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host_id),
        owner=owner,
    )


async def test_resolve_host_launch_enforces_host_and_session_ownership(
    db_uri: str,
) -> None:
    """
    The shared launch-authorization helper rejects every cross-user
    path and only succeeds when the caller owns BOTH the host and the
    session. This is the single chokepoint both launch routes use, so
    each branch here maps to a real exploit it blocks.
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm = SqlAlchemyPermissionStore(db_uri)

    # Alice owns an online host and a session.
    host_store.upsert_on_connect(
        "f54bb9272002938a3a934bfcb6bb228a", "alice-laptop", "alice@test.com"
    )
    _register_fake_host(registry, "f54bb9272002938a3a934bfcb6bb228a", "alice@test.com")
    conv = conv_store.create_conversation(agent_id=None)
    perm.ensure_user("alice@test.com")
    perm.grant("alice@test.com", conv.id, LEVEL_OWNER)

    stores = {
        "host_store": host_store,
        "host_registry": registry,
        "conversation_store": conv_store,
        "permission_store": perm,
    }

    # Happy path: Alice owns both → returns the resolved target.
    target = resolve_host_launch(
        user_id="alice@test.com",
        host_id="f54bb9272002938a3a934bfcb6bb228a",
        session_id=conv.id,
        **stores,
    )
    assert isinstance(target, HostLaunchTarget)
    assert target.host.user_id == "alice@test.com"
    assert target.conv.id == conv.id

    # Bob targets Alice's HOST → 403. Blocks the inline-launch RCE
    # (running a runner on someone else's machine).
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="bob@test.com",
            host_id="f54bb9272002938a3a934bfcb6bb228a",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.status_code == 403

    # Bob owns his own host but targets Alice's SESSION → 404. Blocks
    # the launch_runner session-hijack (binding her session to his runner).
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")
    _register_fake_host(registry, "774d8c150c0060ddb61a91b23b64a0d0", "bob@test.com")
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="bob@test.com",
            host_id="774d8c150c0060ddb61a91b23b64a0d0",
            session_id=conv.id,
            **stores,
        )
    # 404 (not 403) so other users' sessions aren't enumerable.
    assert exc.value.status_code == 404

    # Unknown host → 404.
    with pytest.raises(HTTPException) as exc:
        resolve_host_launch(
            user_id="alice@test.com",
            host_id="b76b800b737d646b3ae8e06071d622c3",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.status_code == 404

    # Host known but offline (in the store, no live connection) → 409.
    host_store.upsert_on_connect("3d9665477127e41f42de3f4109418173", "alice-old", "alice@test.com")
    host_store.set_offline("3d9665477127e41f42de3f4109418173")
    with pytest.raises(OmnigentError) as exc:
        resolve_host_launch(
            user_id="alice@test.com",
            host_id="3d9665477127e41f42de3f4109418173",
            session_id=conv.id,
            **stores,
        )
    assert exc.value.code == ErrorCode.CONFLICT


async def test_launch_runner_rejects_other_users_session(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Bob owns the host (host-owner check passes) but targets Alice's
    session → 404. Without the session-ownership check Bob could bind
    Alice's session to his runner and read her prompts / forge replies.
    """
    app, registry, host_store, conv_store = multi_user_app
    perm = app.state.permission_store

    # Bob's own, online host.
    host_store.upsert_on_connect("774d8c150c0060ddb61a91b23b64a0d0", "bob-laptop", "bob@test.com")
    _register_fake_host(registry, "774d8c150c0060ddb61a91b23b64a0d0", "bob@test.com")

    # Alice's session (owned by Alice).
    conv = conv_store.create_conversation(agent_id=None)
    perm.ensure_user("alice@test.com")
    perm.grant("alice@test.com", conv.id, LEVEL_OWNER)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/v1/hosts/774d8c150c0060ddb61a91b23b64a0d0/runners",
            json={"session_id": conv.id, "workspace": "/tmp"},
            headers={"x-test-user": "bob@test.com"},
        )
    assert resp.status_code == 404, (
        f"Expected 404 binding another user's session, got {resp.status_code}. "
        "Session-ownership check on POST /v1/hosts/{id}/runners is missing."
    )
    # And the session was not bound to Bob's runner.
    still = conv_store.get_conversation(conv.id)
    assert still is not None
    assert still.runner_id is None


async def test_failed_connect_does_not_offline_another_users_host(
    multi_user_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    A peer connecting to another owner's host_id is refused, and that
    refusal must NOT flip the existing owner's host offline.

    The cross-owner conflict is now caught before accept() and answered
    with a 409 (close fallback when the denial-response extension is
    absent, as in this raw scope). The DoS guarantee is unchanged and
    arguably stronger: the peer's connection is never accepted, so the
    broad except that once called set_offline(host_id) on a never-
    registered connection cannot run.
    """
    app, _registry, host_store, _cs = multi_user_app

    # Alice's host is registered and online.
    host_store.upsert_on_connect(
        "be2a05c6f9530d33276f7c4b34bc39ad", "alice-laptop", "alice@test.com"
    )
    before = host_store.get_host("be2a05c6f9530d33276f7c4b34bc39ad")
    assert before is not None
    assert before.status == "online"

    # Bob (a different authenticated user) connects to Alice's host_id.
    scope = _websocket_scope("/v1/hosts/be2a05c6f9530d33276f7c4b34bc39ad/tunnel")
    scope["headers"] = [(b"x-test-user", b"bob@test.com")]
    comm = ApplicationCommunicator(app, scope)
    await comm.send_input({"type": "websocket.connect"})
    # Refused before accept(); no denial extension in this scope, so the
    # server falls back to a pre-accept close (code 4009).
    closed = await comm.receive_output(timeout=budget(1.0))
    assert closed["type"] == "websocket.close"
    assert closed["code"] == 4009
    with contextlib.suppress(Exception):
        await comm.wait(timeout=budget(2.0))

    after = host_store.get_host("be2a05c6f9530d33276f7c4b34bc39ad")
    assert after is not None
    # Bob never claimed the host_id...
    assert after.user_id == "alice@test.com"
    # ...and crucially, Alice's host is still online: the pre-accept
    # refusal never runs set_offline on Bob's never-registered connection.
    assert after.status == "online", (
        "Bob's failed connect to Alice's host_id flipped her host offline "
        "(set_offline ran on a connection that never registered) - DoS."
    )


async def test_runner_exited_report_surfaces_in_runner_status(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A ``host.runner_exited`` frame from the daemon reaches the runner
    status endpoint as an ``error`` field.

    This is the end-to-end wire path of the fail-fast diagnostic: the
    daemon watches a spawned runner, reports its death over the host
    tunnel, and the client polling ``GET /v1/runners/{id}/status``
    must see the cause instead of plain ``online: false``. A failure
    here means crashed runners regress to the blind 60s timeout with
    "check the logs directory".
    """
    from omnigent.host.frames import HostRunnerExitedFrame
    from omnigent.server.host_registry import RunnerExitReports
    from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    reports = RunnerExitReports()
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, host_store, runner_exit_reports=reports),
        prefix="/v1",
    )
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry

    app.include_router(
        create_runner_tunnel_router(TunnelRegistry(), runner_exit_reports=reports),
        prefix="/v1",
    )

    daemon_error = (
        "runner process exited with code 1 (log on host: ~/x.log)\n"
        "--- runner log tail ---\nModuleNotFoundError: No module named 'claude_agent_sdk'"
    )
    caplog.set_level("WARNING", logger="omnigent.server.routes.host_tunnel")
    _comm = await _connect_host(app, registry)
    await _comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostRunnerExitedFrame(runner_id="runner_dead", error=daemon_error)
            ),
        }
    )
    # The receive loop processes the frame asynchronously — wait until
    # the report lands (bounded; a hang here means the frame was
    # dropped by the tunnel's receive loop).
    async with asyncio.timeout(2.0):
        while reports.get_visible("runner_dead", None) is None:
            await asyncio.sleep(0.01)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/runners/runner_dead/status")

    assert resp.status_code == 200
    body = resp.json()
    # The runner never connected a tunnel, so it reads offline...
    assert body["online"] is False
    # ...and the daemon's full cause — including the log tail naming
    # the actual failure — is surfaced verbatim for the waiting client.
    assert body["error"] == daemon_error

    # No callback wired, so the tunnel itself logs the session-less event.
    events = [r for r in caplog.records if getattr(r, "event_name", None) == "runner_exited"]
    assert len(events) == 1
    assert getattr(events[0], "session_id", None) is None
    assert events[0].attributes["host_id"] == _HOST_ID
    assert events[0].attributes["runner_id"] == "runner_dead"


async def test_runner_exited_invokes_callback_with_runner_and_error(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A ``host.runner_exited`` frame fires the ``on_runner_exited``
    callback with ``(host_id, runner_id, error)``.

    This callback is how the server marks the crashed runner's
    session(s) failed and pushes the cause to the open view (the
    runner never connected a tunnel, so the runner-tunnel disconnect
    path never fires). If the wiring breaks, a crashed runner's
    sessions stay stuck "starting" with no error — the exact desktop
    bug this fixes.
    """
    from omnigent.host.frames import HostRunnerExitedFrame

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    received: list[tuple[str, str, str]] = []

    async def _record(host_id: str, runner_id: str, error: str) -> None:
        received.append((host_id, runner_id, error))

    app = FastAPI()
    caplog.set_level("WARNING", logger="omnigent.server.routes.host_tunnel")
    app.include_router(
        create_host_tunnel_router(registry, host_store, on_runner_exited=_record),
        prefix="/v1",
    )

    _comm = await _connect_host(app, registry)
    await _comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostRunnerExitedFrame(runner_id="runner_x", error="exited with code 1")
            ),
        }
    )
    async with asyncio.timeout(2.0):
        while not received:
            await asyncio.sleep(0.01)

    # The callback got the reporting host plus the exact runner id and error.
    assert received == [(_HOST_ID, "runner_x", "exited with code 1")]
    # The callback owns the event; the tunnel must not log a session-less duplicate.
    assert not [r for r in caplog.records if getattr(r, "event_name", None) == "runner_exited"]


async def test_runner_log_runaway_frame_labels_bound_sessions(db_uri: str) -> None:
    """
    A ``host.runner_log_runaway`` frame flags every session on that runner.

    The host samples log growth; the server turns a report into session
    labels that the session-updates stream pushes to the web, which shows
    the warning banner. A failure here means a runaway runner stays silent
    until the user notices the disk filling. The frame also calls the
    configured hook with its detection instant, which the server uses to
    keep dismissals alive.
    """
    from omnigent.host.frames import HostRunnerLogRunawayFrame
    from omnigent.server.routes.host_tunnel import (
        RUNNER_LOG_RUNAWAY_LABEL_KEY,
        RUNNER_LOG_RUNAWAY_MB_LABEL_KEY,
        RUNNER_LOG_RUNAWAY_SEEN_LABEL_KEY,
    )

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    hot = conv_store.create_conversation(agent_id=None, runner_id="runner_hot")
    cool = conv_store.create_conversation(agent_id=None, runner_id="runner_cool")
    received: list[str] = []

    async def _record(observed_at: str) -> None:
        received.append(observed_at)

    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(
            registry,
            host_store,
            conversation_store=conv_store,
            on_runner_log_runaway=_record,
        ),
        prefix="/v1",
    )

    _comm = await _connect_host(app, registry)
    await _comm.send_input(
        {
            "type": "websocket.receive",
            "text": encode_host_frame(
                HostRunnerLogRunawayFrame(
                    runner_id="runner_hot",
                    session_id=hot.id,
                    bytes_last_hour=7 * 1024 * 1024,
                    observed_at="2026-09-23T09:25:00+00:00",
                )
            ),
        }
    )
    # The receive loop processes the frame asynchronously — wait until the
    # labels land (a hang here means the frame was dropped).
    async with asyncio.timeout(2.0):
        while RUNNER_LOG_RUNAWAY_LABEL_KEY not in (
            conv_store.get_conversation(hot.id).labels or {}
        ):
            await asyncio.sleep(0.01)
    async with asyncio.timeout(2.0):
        while not received:
            await asyncio.sleep(0.01)

    labels = conv_store.get_conversation(hot.id).labels
    assert labels[RUNNER_LOG_RUNAWAY_LABEL_KEY] == "2026-09-23T09:25:00+00:00"
    assert labels[RUNNER_LOG_RUNAWAY_MB_LABEL_KEY] == "7"
    # The seen label is the server's receive time, which the web ages out.
    seen = datetime.fromisoformat(labels[RUNNER_LOG_RUNAWAY_SEEN_LABEL_KEY])
    assert seen.tzinfo is not None
    assert abs((datetime.now(UTC) - seen).total_seconds()) < 300
    # The hook is awaited once with the frame's detection instant.
    assert received == ["2026-09-23T09:25:00+00:00"]
    # A session bound to another runner keeps none of the flags.
    cool_labels = conv_store.get_conversation(cool.id).labels or {}
    assert RUNNER_LOG_RUNAWAY_LABEL_KEY not in cool_labels
    assert RUNNER_LOG_RUNAWAY_MB_LABEL_KEY not in cool_labels
    assert RUNNER_LOG_RUNAWAY_SEEN_LABEL_KEY not in cool_labels


async def test_runner_log_runaway_hook_failure_does_not_stop_later_frames(
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising runaway hook is logged and the next frame still labels."""
    from omnigent.host.frames import HostRunnerLogRunawayFrame
    from omnigent.server.routes.host_tunnel import RUNNER_LOG_RUNAWAY_LABEL_KEY

    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    hot = conv_store.create_conversation(agent_id=None, runner_id="runner_hot")
    calls = 0

    async def _raise(observed_at: str) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("hook exploded")

    app = FastAPI()
    caplog.set_level("ERROR", logger="omnigent.server.routes.host_tunnel")
    app.include_router(
        create_host_tunnel_router(
            registry,
            host_store,
            conversation_store=conv_store,
            on_runner_log_runaway=_raise,
        ),
        prefix="/v1",
    )

    _comm = await _connect_host(app, registry)
    first = "2026-09-23T09:25:00+00:00"
    second = "2026-09-23T10:25:00+00:00"
    for observed_at in (first, second):
        await _comm.send_input(
            {
                "type": "websocket.receive",
                "text": encode_host_frame(
                    HostRunnerLogRunawayFrame(
                        runner_id="runner_hot",
                        session_id=hot.id,
                        bytes_last_hour=7 * 1024 * 1024,
                        observed_at=observed_at,
                    )
                ),
            }
        )
    # The second frame lands only if the receive loop survived the first
    # hook's exception; its hook runs just after its labels are written.
    async with asyncio.timeout(2.0):
        while (
            calls < 2
            or (conv_store.get_conversation(hot.id).labels or {}).get(RUNNER_LOG_RUNAWAY_LABEL_KEY)
            != second
        ):
            await asyncio.sleep(0.01)

    assert calls == 2
    assert any(
        "on_runner_log_runaway callback failed" in record.message for record in caplog.records
    )


async def test_host_cli_retention_policy_defaults_and_cas_update(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """A Host policy is opt-in, versioned, and replaced with compare-and-swap."""
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get(f"/v1/hosts/{_HOST_ID}/cli-retention")
        updated = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": False,
                },
            },
        )
        stale = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 30,
                    "max_idle_clis": 5,
                    "close_on_archive": True,
                },
            },
        )
        reread = await client.get(f"/v1/hosts/{_HOST_ID}/cli-retention")

    assert initial.status_code == 200
    assert initial.json() == {
        "contract_version": 1,
        "configured": False,
        "revision": 0,
        "policy": {
            "version": 1,
            "idle_threshold_minutes": 60,
            "max_idle_clis": None,
            "close_on_archive": True,
        },
        "runtime": None,
        "application": {
            "status": "legacy",
            "policy_revision": 0,
            "observed_at": None,
        },
    }
    assert updated.status_code == 200
    assert updated.json() == {
        "contract_version": 1,
        "configured": True,
        "revision": 1,
        "policy": {
            "version": 1,
            "idle_threshold_minutes": 60,
            "max_idle_clis": 10,
            "close_on_archive": False,
        },
        "runtime": None,
        "application": {
            "status": "pending",
            "policy_revision": 1,
            "observed_at": None,
        },
    }
    assert stale.status_code == 409
    assert reread.json() == updated.json()


async def test_host_cli_retention_policy_can_be_reset_with_cas(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        configured = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )
        reset = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )
        stale = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )

    assert configured.status_code == 200
    assert reset.status_code == 200
    assert reset.json()["configured"] is False
    assert reset.json()["revision"] == 2
    assert reset.json()["application"]["status"] == "pending"
    assert stale.status_code == 409


@pytest.mark.parametrize(
    ("reset_sessions", "unavailable_sessions", "expected_status"),
    [
        (["session-reset"], ["session-unavailable"], "partial"),
        ([], ["session-unavailable"], "pending"),
        (["session-reset"], [], "legacy"),
    ],
)
async def test_host_cli_retention_reset_reports_runtime_transition_status(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    reset_sessions: list[str],
    unavailable_sessions: list[str],
    expected_status: str,
) -> None:
    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        configured = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )
    assert configured.status_code == 200

    class _Coordinator:
        result: dict[str, object] | None = None

        class _Lease:
            token = "test-lease"

            async def ensure_owned(self):
                return None

        @contextlib.asynccontextmanager
        async def lease_for_host(self, host_id):
            assert host_id == _HOST_ID
            assert host_store.claim_cli_retention(
                host_id,
                self._Lease.token,
                claimed_at=100,
                stale_before=0,
            )
            try:
                yield self._Lease()
            finally:
                host_store.release_cli_retention(host_id, self._Lease.token)

        async def reset_host_under_lease(self, host_id, *, policy_revision, lease):
            assert host_id == _HOST_ID
            assert lease.token == "test-lease"
            self.result = {
                "configured": False,
                "policy_revision": policy_revision,
                "observed_at": 1_900_000_000,
                "reset": reset_sessions,
                "unavailable": unavailable_sessions,
            }
            return self.result

        def last_result(self, host_id):
            assert host_id == _HOST_ID
            return self.result

    coordinator = _Coordinator()
    reset_app = FastAPI()
    reset_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            cli_retention_coordinator=coordinator,
        ),
        prefix="/v1",
    )
    async with AsyncClient(
        transport=ASGITransport(app=reset_app), base_url="http://test"
    ) as client:
        reset = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )

    assert reset.status_code == 200
    assert reset.json()["configured"] is False
    assert reset.json()["revision"] == 2
    assert reset.json()["application"] == {
        "status": expected_status,
        "policy_revision": 2,
        "observed_at": 1_900_000_000,
    }
    assert reset.json()["runtime"]["reset"] == reset_sessions
    assert reset.json()["runtime"]["unavailable"] == unavailable_sessions


async def test_host_cli_retention_reset_lost_lease_after_commit_is_not_retryable(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease lost after the reset commit still cleans up and stays 200."""
    from types import SimpleNamespace

    from omnigent.server.cli_retention import (
        CliRetentionCoordinator,
        CliRetentionHostLease,
        CliRetentionHostLeaseLost,
    )

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        configured = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )
    assert configured.status_code == 200

    cancels: list[str] = []

    class _IntentStore:
        def cancel_pending_idle_for_host(self, host_id, *, max_policy_revision):
            cancels.append((host_id, max_policy_revision))
            return 1

    coordinator = CliRetentionCoordinator(
        host_store=host_store,
        conversation_store=conv_store,
        runner_router=SimpleNamespace(),
        intent_store=_IntentStore(),
    )
    reset_app = FastAPI()
    reset_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            cli_retention_coordinator=coordinator,
        ),
        prefix="/v1",
    )

    calls = 0
    original_ensure_owned = CliRetentionHostLease.ensure_owned

    async def _lose_lease_after_commit(self):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise CliRetentionHostLeaseLost(self.host_id)
        return await original_ensure_owned(self)

    monkeypatch.setattr(CliRetentionHostLease, "ensure_owned", _lose_lease_after_commit)
    async with AsyncClient(
        transport=ASGITransport(app=reset_app), base_url="http://test"
    ) as client:
        reset = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )

    assert reset.status_code == 200
    assert reset.json()["configured"] is False
    assert reset.json()["revision"] == 2
    assert (_HOST_ID, 2) in cancels


@pytest.mark.parametrize(
    "policy",
    [
        {"version": 1, "idle_threshold_minutes": 0, "max_idle_clis": 10, "close_on_archive": True},
        {
            "version": 1,
            "idle_threshold_minutes": 10081,
            "max_idle_clis": 10,
            "close_on_archive": True,
        },
        {
            "version": 1,
            "idle_threshold_minutes": 60,
            "max_idle_clis": 101,
            "close_on_archive": True,
        },
        {
            "version": 1,
            "idle_threshold_minutes": 60,
            "max_idle_clis": -1,
            "close_on_archive": True,
        },
    ],
)
async def test_host_cli_retention_policy_rejects_out_of_range_values(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    policy: dict[str, object],
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 0, "policy": policy},
        )

    assert response.status_code == 422


@pytest.mark.parametrize("missing_field", ["version", "max_idle_clis"])
async def test_host_cli_retention_policy_requires_complete_replacement_fields(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    missing_field: str,
) -> None:
    app, registry, _host_store, _cs = host_api_app
    _comm = await _connect_host(app, registry)
    policy: dict[str, object] = {
        "version": 1,
        "idle_threshold_minutes": 60,
        "max_idle_clis": None,
        "close_on_archive": True,
    }
    policy.pop(missing_field)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 0, "policy": policy},
        )

    assert response.status_code == 422


async def test_live_host_cli_retention_write_routes_to_tunnel_owner(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live Host policy mutation must execute on its tunnel-owning replica."""
    from omnigent.server.routes import _host_launch

    monkeypatch.setattr(_host_launch, "_deployment_is_sharded", lambda: True)
    owner_app, owner_registry, _owner_store, _owner_conversations = host_api_app
    _comm = await _connect_host(owner_app, owner_registry)

    other_app, other_registry, _other_store, _other_conversations = _build_host_api_app(db_uri)
    assert other_registry.get(_HOST_ID) is None
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        response = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == ErrorCode.WRONG_REPLICA


async def test_live_host_cli_retention_read_reports_other_replica(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    db_uri: str,
) -> None:
    """A policy read remains available on a replica without the Host tunnel."""
    owner_app, owner_registry, _owner_store, _owner_conversations = host_api_app
    _comm = await _connect_host(owner_app, owner_registry)
    async with AsyncClient(
        transport=ASGITransport(app=owner_app), base_url="http://test"
    ) as client:
        configured = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )
    assert configured.status_code == 200

    other_app, other_registry, _other_store, _other_conversations = _build_host_api_app(db_uri)
    assert other_registry.get(_HOST_ID) is None
    async with AsyncClient(
        transport=ASGITransport(app=other_app), base_url="http://test"
    ) as client:
        response = await client.get(f"/v1/hosts/{_HOST_ID}/cli-retention")

    assert response.status_code == 200
    assert response.json()["application"] == {
        "status": "other_replica",
        "policy_revision": 1,
        "observed_at": None,
    }


async def _put_cli_retention_policy_v1(app: FastAPI) -> None:
    """Install a revision-1 policy on the connected test host."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        configured = await client.put(
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={
                "expected_revision": 0,
                "policy": {
                    "version": 1,
                    "idle_threshold_minutes": 60,
                    "max_idle_clis": 10,
                    "close_on_archive": True,
                },
            },
        )
    assert configured.status_code == 200


def _heartbeat_cancel_coordinator(
    host_store: HostStore,
    conv_store: SqlAlchemyConversationStore,
    posts: list,
):
    """Real coordinator whose runner POSTs succeed and are recorded."""
    from types import SimpleNamespace

    from omnigent.server.cli_retention import CliRetentionCoordinator

    class _Client:
        async def post(self, url, *, json, timeout):
            del timeout
            posts.append((url, json))
            return SimpleNamespace(status_code=200)

    class _Router:
        def client_for_session_resources(self, session_id, *, conversation):
            return SimpleNamespace(client=_Client(), runner_id=conversation.runner_id)

    return CliRetentionCoordinator(
        host_store=host_store,
        conversation_store=conv_store,
        runner_router=_Router(),
    )


def _reset_app_for_coordinator(
    registry: HostRegistry,
    host_store: HostStore,
    conv_store: SqlAlchemyConversationStore,
    coordinator,
) -> FastAPI:
    reset_app = FastAPI()
    reset_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            cli_retention_coordinator=coordinator,
        ),
        prefix="/v1",
    )
    return reset_app


async def test_host_cli_retention_reset_heartbeat_cancel_runs_best_effort_cleanup(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heartbeat-driven lease loss still completes cleanup and stays 200."""
    from omnigent.server.cli_retention import CliRetentionHostLease

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    await _put_cli_retention_policy_v1(app)

    conv = await asyncio.to_thread(conv_store.create_conversation)
    await asyncio.to_thread(conv_store.set_host_id, conv.id, _HOST_ID, "/tmp/ws")
    await asyncio.to_thread(conv_store.set_runner_id, conv.id, "runner-1")

    posts: list = []
    coordinator = _heartbeat_cancel_coordinator(host_store, conv_store, posts)
    reset_app = _reset_app_for_coordinator(registry, host_store, conv_store, coordinator)

    calls = 0
    original_ensure_owned = CliRetentionHostLease.ensure_owned

    async def _heartbeat_cancel(self):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return await original_ensure_owned(self)
        # Mirror _renew_host_claim: mark the lease lost, set the heartbeat's
        # dedicated signal, then cancel the owner task — the fan-out sees
        # CancelledError, not LeaseLost.
        self.lost.set()
        self.heartbeat_cancelled.set()
        raise asyncio.CancelledError()

    monkeypatch.setattr(CliRetentionHostLease, "ensure_owned", _heartbeat_cancel)
    async with AsyncClient(
        transport=ASGITransport(app=reset_app), base_url="http://test"
    ) as client:
        reset = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )

    assert reset.status_code == 200
    assert reset.json()["configured"] is False
    assert reset.json()["revision"] == 2
    # The best-effort pass ran to completion: the orphan's reset POST went out.
    assert posts == [
        (
            f"/v1/sessions/{conv.id}/cli-retention/reset",
            {"host_id": _HOST_ID, "policy_revision": 2},
        )
    ]
    assert calls >= 3


async def test_host_cli_retention_reset_ordinary_cancel_still_propagates(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CancelledError without lease loss (shutdown) must keep propagating."""
    from omnigent.server.cli_retention import CliRetentionHostLease

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    await _put_cli_retention_policy_v1(app)

    conv = await asyncio.to_thread(conv_store.create_conversation)
    await asyncio.to_thread(conv_store.set_host_id, conv.id, _HOST_ID, "/tmp/ws")
    await asyncio.to_thread(conv_store.set_runner_id, conv.id, "runner-1")

    posts: list = []
    coordinator = _heartbeat_cancel_coordinator(host_store, conv_store, posts)
    reset_app = _reset_app_for_coordinator(registry, host_store, conv_store, coordinator)

    calls = 0
    original_ensure_owned = CliRetentionHostLease.ensure_owned

    async def _ordinary_cancel(self):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return await original_ensure_owned(self)
        # No lease loss: this is an ordinary shutdown cancellation.
        raise asyncio.CancelledError()

    monkeypatch.setattr(CliRetentionHostLease, "ensure_owned", _ordinary_cancel)
    with pytest.raises(asyncio.CancelledError):
        async with AsyncClient(
            transport=ASGITransport(app=reset_app), base_url="http://test"
        ) as client:
            await client.request(
                "DELETE",
                f"/v1/hosts/{_HOST_ID}/cli-retention",
                json={"expected_revision": 1},
            )

    # No best-effort pass ran: nothing was posted.
    assert posts == []


async def test_host_cli_retention_reset_real_heartbeat_cancel_absorbs_and_cleans_up(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real owner_task.cancel() mid-fan-out still returns 200 via uncancel()."""
    import threading
    from types import SimpleNamespace

    import omnigent.server.cli_retention as cli_retention_module
    from omnigent.server.cli_retention import CliRetentionCoordinator

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    await _put_cli_retention_policy_v1(app)

    conv = await asyncio.to_thread(conv_store.create_conversation)
    await asyncio.to_thread(conv_store.set_host_id, conv.id, _HOST_ID, "/tmp/ws")
    await asyncio.to_thread(conv_store.set_runner_id, conv.id, "runner-1")

    monkeypatch.setattr(cli_retention_module, "_LEASE_HEARTBEAT_INTERVAL_S", 0.01)

    fan_out_started = threading.Event()
    renew_failed_at: list[float] = []
    post_at: list[float] = []
    posts: list = []
    post_calls = 0
    original_renew = host_store.renew_cli_retention

    def _flaky_renew(host_id: str, token: str, *, claimed_at: int) -> bool:
        if fan_out_started.is_set():
            renew_failed_at.append(time.monotonic())
            return False
        return original_renew(host_id, token, claimed_at=claimed_at)

    monkeypatch.setattr(host_store, "renew_cli_retention", _flaky_renew)

    class _Client:
        async def post(self, url, *, json, timeout):
            nonlocal post_calls
            del timeout
            post_calls += 1
            if post_calls == 1:
                fan_out_started.set()
                await asyncio.sleep(0.5)
            posts.append((url, json))
            post_at.append(time.monotonic())
            return SimpleNamespace(status_code=200)

    class _Router:
        def client_for_session_resources(self, session_id, *, conversation):
            return SimpleNamespace(client=_Client(), runner_id=conversation.runner_id)

    coordinator = CliRetentionCoordinator(
        host_store=host_store,
        conversation_store=conv_store,
        runner_router=_Router(),
    )
    reset_app = _reset_app_for_coordinator(registry, host_store, conv_store, coordinator)

    async with AsyncClient(
        transport=ASGITransport(app=reset_app), base_url="http://test"
    ) as client:
        reset = await client.request(
            "DELETE",
            f"/v1/hosts/{_HOST_ID}/cli-retention",
            json={"expected_revision": 1},
        )

    assert reset.status_code == 200
    assert reset.json()["configured"] is False
    assert reset.json()["revision"] == 2
    # First POST was cancelled mid-flight (never recorded); the best-effort
    # pass re-issued it after uncancel() absorbed the real cancellation.
    assert post_calls == 2
    assert posts == [
        (
            f"/v1/sessions/{conv.id}/cli-retention/reset",
            {"host_id": _HOST_ID, "policy_revision": 2},
        )
    ]
    assert renew_failed_at, "heartbeat never observed the lost lease"
    assert post_at and post_at[0] > renew_failed_at[0]
    # The cancellation was genuinely delivered by Task.cancel() (not a bare
    # raise like the branch-pinning tests), so uncancel() cleared a pending
    # count: without it this task would still report cancelling() == 1 here.
    assert asyncio.current_task() is not None
    assert asyncio.current_task().cancelling() == 0  # type: ignore[union-attr]


async def test_host_cli_retention_reset_overlapping_external_cancel_propagates(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An external cancel overlapping the heartbeat's own cancel must survive.

    ``_renew_host_claim`` sets the heartbeat signal, then cancels the owner
    task. A client disconnect or enclosing timeout in the same step lands a
    second cancel on that task, so ``cancelling()`` reaches 2. The handler's
    single ``uncancel()`` only clears the heartbeat's request; the external
    cancel must keep propagating instead of being swallowed as a 200.
    """
    from omnigent.server.cli_retention import CliRetentionHostLease

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    await _put_cli_retention_policy_v1(app)

    conv = await asyncio.to_thread(conv_store.create_conversation)
    await asyncio.to_thread(conv_store.set_host_id, conv.id, _HOST_ID, "/tmp/ws")
    await asyncio.to_thread(conv_store.set_runner_id, conv.id, "runner-1")

    posts: list = []
    coordinator = _heartbeat_cancel_coordinator(host_store, conv_store, posts)
    reset_app = _reset_app_for_coordinator(registry, host_store, conv_store, coordinator)

    calls = 0
    request_task: asyncio.Task | None = None
    original_ensure_owned = CliRetentionHostLease.ensure_owned

    async def _heartbeat_plus_external_cancel(self):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return await original_ensure_owned(self)
        # Mirror _renew_host_claim's owner cancel, then deliver the
        # overlapping external cancel (shutdown, client disconnect) to the
        # same request task in the same step.
        self.lost.set()
        self.heartbeat_cancelled.set()
        assert request_task is not None
        request_task.cancel()
        request_task.cancel()
        await asyncio.sleep(0)
        return None

    monkeypatch.setattr(CliRetentionHostLease, "ensure_owned", _heartbeat_plus_external_cancel)
    async with AsyncClient(
        transport=ASGITransport(app=reset_app), base_url="http://test"
    ) as client:
        request_task = asyncio.create_task(
            client.request(
                "DELETE",
                f"/v1/hosts/{_HOST_ID}/cli-retention",
                json={"expected_revision": 1},
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await request_task

    # The external cancel won: the best-effort pass never ran.
    assert posts == []


async def test_host_cli_retention_reset_external_cancel_after_lease_loss_propagates(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An external cancel after an ensure_owned loss must NOT be absorbed.

    ``lease.lost`` is set by both the heartbeat and ``ensure_owned``, so a
    fan-out child that observes lease loss via ``ensure_owned`` must not
    cause a LATER external ``Task.cancel()`` to be mistaken for the
    heartbeat's own owner cancel. Only the heartbeat's dedicated signal
    absorbs; anything else keeps propagating.
    """
    from omnigent.server.cli_retention import CliRetentionHostLease

    app, registry, host_store, conv_store = host_api_app
    _comm = await _connect_host(app, registry)
    await _put_cli_retention_policy_v1(app)

    conv = await asyncio.to_thread(conv_store.create_conversation)
    await asyncio.to_thread(conv_store.set_host_id, conv.id, _HOST_ID, "/tmp/ws")
    await asyncio.to_thread(conv_store.set_runner_id, conv.id, "runner-1")

    posts: list = []
    coordinator = _heartbeat_cancel_coordinator(host_store, conv_store, posts)
    reset_app = _reset_app_for_coordinator(registry, host_store, conv_store, coordinator)

    calls = 0
    original_ensure_owned = CliRetentionHostLease.ensure_owned

    async def _external_cancel_after_loss(self):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return await original_ensure_owned(self)
        # A fan-out child already observed lease loss via ensure_owned
        # (which sets lost); now an EXTERNAL cancel lands here.
        self.lost.set()
        raise asyncio.CancelledError()

    monkeypatch.setattr(CliRetentionHostLease, "ensure_owned", _external_cancel_after_loss)
    with pytest.raises(asyncio.CancelledError):
        async with AsyncClient(
            transport=ASGITransport(app=reset_app), base_url="http://test"
        ) as client:
            await client.request(
                "DELETE",
                f"/v1/hosts/{_HOST_ID}/cli-retention",
                json={"expected_revision": 1},
            )

    # No best-effort pass ran: nothing was posted.
    assert posts == []


async def test_launch_runner_retention_failure_preserves_binding(
    host_api_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from omnigent.server.routes import hosts as host_routes

    app, registry, _host_store, store = host_api_app
    comm = await _connect_host(app, registry)
    conv = store.create_conversation(agent_id=None)
    monkeypatch.setattr(
        host_routes, "retained_runner_ids", Mock(side_effect=RuntimeError("read failed"))
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as requester:
            response = await requester.post(
                f"/v1/hosts/{_HOST_ID}/runners",
                json={"session_id": conv.id, "workspace": "/opt/work/app"},
            )
        assert response.status_code == 500
        assert store.get_conversation(conv.id).runner_id is None
        assert store.get_conversation(conv.id).host_id is None
        assert registry.get(_HOST_ID).pending_launches == {}
    finally:
        comm.stop()
