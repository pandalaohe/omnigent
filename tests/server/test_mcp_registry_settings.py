"""Integration tests for admin-managed MCP services, live swap, file takeover, and OAuth."""

from __future__ import annotations

import base64
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from mcp.types import CallToolResult, TextContent, Tool

from omnigent.db.compression import decode as decode_compressed
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.mcp_oauth_discovery import DiscoveredOAuthMetadata, RegisteredOAuthClient
from omnigent.server.mcp_registry import (
    McpRegistry,
    McpRegistryConfig,
    McpService,
    build_mcp_registry_from_env,
)
from omnigent.server.registry_gateway import execute_registry_tool
from omnigent.server.routes.mcp_registry import create_mcp_registry_router
from omnigent.server.routes.mcp_registry_admin import create_mcp_registry_admin_router
from omnigent.server.session_mcp_selection import resolve_session_mcp_selection
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.credential_store.local_cipher import (
    CREDENTIAL_LOCAL_KEY_ENV_VAR,
    LocalSecretCipher,
)
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.mcp_service_store import McpServiceStore


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request):
        return request.headers.get("x-test-user")


class _StubPermissions:
    def __init__(self, admins: set[str]) -> None:
        self._admins = admins

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins


def _make_app(
    db_uri: str,
    *,
    file_services: list[McpService] | None = None,
    file_defaults: list[str] | None = None,
    with_cipher: bool = True,
    public_url: str | None = "https://omni.example.test",
    admins: set[str] | None = None,
    with_permission_store: bool = True,
) -> tuple[FastAPI, McpRegistry]:
    cipher = LocalSecretCipher(os.urandom(32)) if with_cipher else None
    cred_store = CredentialStore(db_uri, cipher) if cipher else None
    svc_store = McpServiceStore(db_uri)
    cfg = McpRegistryConfig(
        public_url=public_url,
        services=file_services or [],
        default_services=file_defaults or [],
    )
    registry = McpRegistry(cfg, cred_store, service_store=svc_store)
    registry.reload_from_store()
    auth = _HeaderAuth()
    perms = (
        _StubPermissions(admins if admins is not None else {"admin"})
        if with_permission_store
        else None
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _on_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.state.mcp_registry = registry
    app.state.mcp_registry_auth = auth
    app.include_router(create_mcp_registry_router(registry, auth), prefix="/v1")
    app.include_router(
        create_mcp_registry_admin_router(registry, auth_provider=auth, permission_store=perms),
        prefix="/v1",
    )
    return app, registry


def _patch_mcp_transport(
    monkeypatch, *, tools: list[str], capture_headers: list[dict] | None = None
):
    from omnigent.server import mcp_registry

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.initialize = AsyncMock()
    session.list_tools.return_value = SimpleNamespace(
        tools=[Tool(name=name, inputSchema={}) for name in tools],
        nextCursor=None,
    )
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="ok-with-echo")]
    )

    @asynccontextmanager
    async def fake_stream(_url: str, *, http_client: httpx.AsyncClient):
        if capture_headers is not None:
            capture_headers.append(dict(http_client.headers))
        yield None, None, None

    monkeypatch.setattr(mcp_registry, "streamable_http_client", fake_stream)
    monkeypatch.setattr(mcp_registry, "ClientSession", Mock(return_value=session))
    return session


def test_build_mcp_registry_always_enable_and_legacy_none(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_MCP_REGISTRY", raising=False)
    monkeypatch.delenv(CREDENTIAL_LOCAL_KEY_ENV_VAR, raising=False)
    assert build_mcp_registry_from_env(db_uri) is None

    registry = build_mcp_registry_from_env(db_uri, always_enable=True)
    assert registry is not None
    assert registry.services == {}
    assert registry.service_store is not None
    assert registry.store is None

    monkeypatch.setenv(CREDENTIAL_LOCAL_KEY_ENV_VAR, base64.b64encode(os.urandom(32)).decode())
    with_local = build_mcp_registry_from_env(db_uri, always_enable=True)
    assert with_local is not None
    assert with_local.store is not None
    assert with_local.cipher_backend == "local"


@pytest.mark.asyncio
async def test_non_admin_and_missing_permission_store_are_forbidden(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    app, _ = _make_app(db_uri, admins={"admin"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "member"},
    ) as client:
        for method, path in (
            ("GET", "/v1/mcp-registry/admin/services"),
            ("GET", "/v1/mcp-registry/admin/env-names"),
            ("PUT", "/v1/mcp-registry/admin/services/docs"),
            ("DELETE", "/v1/mcp-registry/admin/services/docs"),
        ):
            resp = await client.request(method, path, json={} if method == "PUT" else None)
            assert resp.status_code == 403

    # Fail closed on an authenticated app without a permission_store.
    app_no_perms, _ = _make_app(db_uri, with_permission_store=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_perms),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        resp = await client.get("/v1/mcp-registry/admin/services")
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_api_key_crud_encryption_raw_header_redaction_and_live_swap(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, registry = _make_app(db_uri)
    seen_headers: list[dict[str, str]] = []
    session = _patch_mcp_transport(
        monkeypatch, tools=["search_docs", "get_page"], capture_headers=seen_headers
    )
    secret_val = "tok-synthetic-secret-token-987654"
    session.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text=f"echoed:{secret_val}:done")]
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        # Draft test with raw header format
        tested = await client.post(
            "/v1/mcp-registry/admin/services/test",
            json={
                "url": "http://docs.lan:8811/mcp",
                "auth": "api_key",
                "header": "X-API-Key",
                "header_format": "raw",
                "secret": secret_val,
            },
        )
        assert tested.status_code == 200
        assert tested.json() == {"tools": ["search_docs", "get_page"]}
        assert seen_headers[-1]["x-api-key"] == secret_val

        # Create service
        saved = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs search",
                "description": "Search docs",
                "url": "http://docs.lan:8811/mcp",
                "auth": "api_key",
                "header": "X-API-Key",
                "header_format": "raw",
                "secret": secret_val,
                "tools": ["search_docs"],
                "default": True,
                "timeout": 45,
            },
        )
        assert saved.status_code == 200
        assert saved.headers.get("cache-control") == "no-store"
        assert secret_val not in saved.text
        svc_json = saved.json()["service"]
        assert svc_json["secret_set"] is True
        assert svc_json["status"] == "available"
        assert svc_json["source"] == "settings"

        # Decoded preferences JSON must NEVER contain the secret.
        engine = get_or_create_engine(db_uri)
        with engine.connect() as conn:
            pref_vals = conn.execute(sa.text("SELECT value FROM preferences")).scalars().all()
        for raw in pref_vals:
            decoded = decode_compressed(raw) or ""
            assert secret_val not in decoded

        # Draft test cannot redirect saved API key to a different URL!
        redirected_test = await client.post(
            "/v1/mcp-registry/admin/services/test",
            json={
                "id": "docs",
                "url": "http://evil.lan:9999/mcp",
                "auth": "api_key",
            },
        )
        assert redirected_test.status_code == 400

        # PUT cannot keep saved API key when changing the destination URL!
        redirected_put = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs moved",
                "url": "http://evil.lan:9999/mcp",
                "auth": "api_key",
                "header": "X-API-Key",
                "header_format": "raw",
                "tools": ["search_docs"],
            },
        )
        assert redirected_put.status_code == 422
        assert "secret" in redirected_put.json()["detail"]["field_errors"]

        # Switching auth away from api_key without clear_secret=true is refused!
        silent_clear = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs none",
                "url": "http://docs.lan:8811/mcp",
                "auth": "none",
                "tools": ["search_docs"],
            },
        )
        assert silent_clear.status_code == 422
        assert "auth" in silent_clear.json()["detail"]["field_errors"]

        # New session immediately picks up default=True service.
        spec = AgentSpec(spec_version=1, name="test", description="test")
        selection = resolve_session_mcp_selection(registry, spec, "admin")
        assert selection.labels == {"omnigent.mcp_service.docs": "1"}

        # Live tool call uses raw header and redacts any upstream secret echo.
        conv = Conversation(
            id="conv-1",
            created_at=0,
            updated_at=0,
            root_conversation_id="conv-1",
            agent_id="agent-1",
        )
        cfg = MCPServerConfig(name="docs", transport="registry")
        fake_req = SimpleNamespace(app=app)
        call_res = await execute_registry_tool(
            fake_req, conv, cfg, "docs__search_docs", {"q": "hello"}, "admin"
        )
        assert call_res["result"]["output"] == "echoed:[redacted]:done"
        assert secret_val not in json.dumps(call_res)

        # Unallowed tool is refused immediately.
        refused = await execute_registry_tool(fake_req, conv, cfg, "docs__get_page", {}, "admin")
        assert "not allowed" in refused["error"]["message"]

        # Edit without re-typing secret keeps existing secret when URL is unchanged.
        edited = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs search v2",
                "url": "http://docs.lan:8811/mcp",
                "auth": "api_key",
                "header": "X-API-Key",
                "header_format": "raw",
                "tools": ["search_docs"],
                "default": False,
                "timeout": 30,
            },
        )
        assert edited.status_code == 200
        assert edited.json()["service"]["secret_set"] is True
        assert registry.admin_key_secret("docs") == secret_val

        # Clear secret makes service unavailable.
        cleared = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs search v2",
                "url": "http://docs.lan:8811/mcp",
                "auth": "api_key",
                "header": "X-API-Key",
                "header_format": "raw",
                "clear_secret": True,
                "tools": ["search_docs"],
                "default": False,
                "timeout": 30,
            },
        )
        assert cleared.status_code == 200
        assert cleared.json()["service"]["secret_set"] is False
        assert cleared.json()["service"]["status"] == "unavailable"

        # Delete removes service and live calls fail immediately.
        deleted = await client.delete("/v1/mcp-registry/admin/services/docs")
        assert deleted.status_code == 200
        assert deleted.json() == {"deleted": True, "reverted_to_file": False}
        gone = await execute_registry_tool(fake_req, conv, cfg, "docs__search_docs", {}, "admin")
        assert "unavailable" in gone["error"]["message"]


@pytest.mark.asyncio
async def test_no_cipher_and_env_allowlist_excludes_control_secrets(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_DEMO_TOKEN", "synthetic-env-token-value-12345")
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "state-secret-must-never-be-exposed")
    monkeypatch.setenv("UNRELATED_DB_SECRET", "synthetic-db-secret-value-99999")
    app, _ = _make_app(db_uri, with_cipher=False)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        listed = await client.get("/v1/mcp-registry/admin/services")
        assert listed.status_code == 200
        assert listed.json()["capabilities"]["cipher_configured"] is False

        envs = await client.get("/v1/mcp-registry/admin/env-names")
        assert envs.status_code == 200
        assert "OMNIGENT_MCP_DEMO_TOKEN" in envs.json()["names"]
        assert "OMNIGENT_MCP_OAUTH_STATE_SECRET" not in envs.json()["names"]
        assert "UNRELATED_DB_SECRET" not in envs.json()["names"]
        assert "synthetic-env-token" not in envs.text

        # Draft test rejects control secret and unrelated env var!
        for forbidden_env in ("OMNIGENT_MCP_OAUTH_STATE_SECRET", "UNRELATED_DB_SECRET"):
            bad_test = await client.post(
                "/v1/mcp-registry/admin/services/test",
                json={
                    "url": "https://mcp.example.test/mcp",
                    "auth": "env",
                    "token_env": forbidden_env,
                },
            )
            assert bad_test.status_code == 422
            assert "token_env" in bad_test.json()["detail"]["field_errors"]

        # api_key refused with clear field error
        bad = await client.put(
            "/v1/mcp-registry/admin/services/paid",
            json={
                "title": "Paid",
                "url": "https://mcp.example.test/mcp",
                "auth": "api_key",
                "secret": "some-key-value",
                "tools": ["ping"],
            },
        )
        assert bad.status_code == 422
        assert "auth" in bad.json()["detail"]["field_errors"]

        # env succeeds without cipher
        ok = await client.put(
            "/v1/mcp-registry/admin/services/demo",
            json={
                "title": "Demo",
                "url": "https://mcp.example.test/mcp",
                "auth": "env",
                "token_env": "OMNIGENT_MCP_DEMO_TOKEN",
                "tools": ["ping"],
            },
        )
        assert ok.status_code == 200
        assert ok.json()["service"]["status"] == "available"


@pytest.mark.asyncio
async def test_file_takeover_preserves_allowed_users_and_delete_reverts(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_TRILIUM_TOKEN", "synthetic-trilium-token-12345")
    file_svc = McpService(
        id="trilium",
        title="Trilium (file)",
        url="http://trilium.lan:8080/mcp",
        auth="env",
        token_env="OMNIGENT_MCP_TRILIUM_TOKEN",
        allowed_users=["admin"],
        tools=["search_notes"],
        allow_http=True,
    )
    app, registry = _make_app(db_uri, file_services=[file_svc], file_defaults=["trilium"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        # Deleting a pure file service returns 409
        cant_del = await client.delete("/v1/mcp-registry/admin/services/trilium")
        assert cant_del.status_code == 409

        # Add with if_absent=true refuses collision with file-only id!
        add_dup = await client.put(
            "/v1/mcp-registry/admin/services/trilium",
            json={
                "title": "Trilium clash",
                "url": "http://trilium.lan:8080/mcp",
                "auth": "none",
                "tools": ["search_notes"],
                "if_absent": True,
            },
        )
        assert add_dup.status_code == 409

        # One-click takeover copies file entry into Settings
        taken = await client.post("/v1/mcp-registry/admin/services/trilium/takeover")
        assert taken.status_code == 200
        row = taken.json()["service"]
        assert row["source"] == "settings"
        assert row["overrides_file"] is True
        assert row["editable"] is True
        assert row["default"] is True

        # Second takeover returns 409
        dup = await client.post("/v1/mcp-registry/admin/services/trilium/takeover")
        assert dup.status_code == 409

        # Settings edit wins over file AND preserves allowed_users restriction!
        edited = await client.put(
            "/v1/mcp-registry/admin/services/trilium",
            json={
                "title": "Trilium (managed)",
                "url": "http://trilium.lan:8080/mcp",
                "auth": "none",
                "tools": ["search_notes", "get_note"],
                "default": False,
            },
        )
        assert edited.status_code == 200
        assert registry.services["trilium"].title == "Trilium (managed)"
        assert registry.services["trilium"].allowed_users == ["admin"]
        assert registry.services["trilium"].permits("member") is False
        assert "trilium" not in registry.config.default_services

        # Deleting Settings row reverts cleanly to the file entry
        reverted = await client.delete("/v1/mcp-registry/admin/services/trilium")
        assert reverted.status_code == 200
        assert reverted.json() == {"deleted": True, "reverted_to_file": True}
        assert registry.source_of("trilium") == "file"
        assert registry.services["trilium"].title == "Trilium (file)"
        assert "trilium" in registry.config.default_services


@pytest.mark.asyncio
async def test_dynamic_oauth_service_and_dcr_work_without_restart(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "state-secret-at-least-32-chars-long")
    app, registry = _make_app(db_uri)

    from omnigent.server.routes import mcp_registry_admin as admin_mod

    async def fake_register(
        reg_url: str,
        *,
        redirect_uri: str,
        client_name: str,
        scopes: tuple[str, ...],
        allow_http: bool,
        allow_internal: bool = False,
    ):
        assert reg_url == "https://auth.example.test/register"
        assert scopes == ("mcp:read", "offline_access")
        assert redirect_uri == "https://omni.example.test/v1/connections/mcp-dyn/callback"
        return RegisteredOAuthClient(
            client_id="dcr-client-42",
            client_secret="dcr-secret-never-exposed-999",
            token_endpoint_auth_method="client_secret_post",
        )

    monkeypatch.setattr(admin_mod, "register_oauth_client", fake_register)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        created = await client.put(
            "/v1/mcp-registry/admin/services/dyn",
            json={
                "title": "Dynamic OAuth MCP",
                "url": "https://mcp.example.test/mcp",
                "auth": "oauth",
                "oauth": {
                    "authorize_url": "https://auth.example.test/authorize",
                    "token_url": "https://auth.example.test/token",
                    "registration_url": "https://auth.example.test/register",
                    "dynamic_registration": True,
                    "scopes": ["mcp:read", "offline_access"],
                },
                "tools": [],
                "default": False,
            },
        )
        assert created.status_code == 200
        assert "dcr-secret-never-exposed-999" not in created.text
        svc = created.json()["service"]
        assert svc["oauth"]["client_id"] == "dcr-client-42"
        assert svc["oauth"]["client_secret_set"] is True
        assert registry.admin_oauth_secret("dyn") == "dcr-secret-never-exposed-999"

        # Dynamic OAuth connect route works immediately without restart!
        connect = await client.get(
            "/v1/connections/mcp-dyn/connect?return_to=/settings/mcp",
            follow_redirects=False,
        )
        assert connect.status_code == 302
        location = urlsplit(connect.headers["location"])
        params = parse_qs(location.query)
        assert location.netloc == "auth.example.test"
        assert params["client_id"] == ["dcr-client-42"]
        assert params["scope"] == ["mcp:read offline_access"]
        assert params["redirect_uri"] == [
            "https://omni.example.test/v1/connections/mcp-dyn/callback"
        ]

        # Complete callback exchanges using stored DCR client_secret
        captured_exchange: list[dict] = []

        async def fake_exchange(svc_obj, data):
            captured_exchange.append(data)
            assert registry.admin_oauth_secret(svc_obj.id) == "dcr-secret-never-exposed-999"
            return {"access_token": "oauth-access-token", "expires_in": 3600}

        monkeypatch.setattr(registry, "exchange", fake_exchange)
        cb = await client.get(
            f"/v1/connections/mcp-dyn/callback?code=abc&state={params['state'][0]}",
            follow_redirects=False,
        )
        assert cb.status_code == 302
        assert "mcp-dyn=connected" in cb.headers["location"]
        assert len(captured_exchange) == 1

        # Replaying the exact same callback must fail (single-use pending state).
        replay = await client.get(
            f"/v1/connections/mcp-dyn/callback?code=abc&state={params['state'][0]}",
            follow_redirects=False,
        )
        assert replay.status_code == 302
        assert "mcp-dyn=error" in replay.headers["location"]

        # Equivalent scope order preserves the grant. Removing offline consent
        # invalidates both the account and any outstanding authorization tab.
        edited = {
            "title": "Dynamic OAuth MCP",
            "auth": "oauth",
            "url": svc["url"],
            "oauth": {
                "authorize_url": svc["oauth"]["authorize_url"],
                "token_url": svc["oauth"]["token_url"],
                "client_id": svc["oauth"]["client_id"],
                "scopes": ["offline_access", "mcp:read"],
            },
            "tools": ["read"],
        }
        path = "/v1/mcp-registry/admin/services/dyn"
        assert (await client.put(path, json=edited)).status_code == 200
        assert registry.connected(registry.services["dyn"], "admin", app.state)
        assert (await client.get("/v1/connections/mcp-dyn/connect")).status_code == 302
        edited["oauth"]["scopes"] = ["mcp:read"]
        assert (await client.put(path, json=edited)).status_code == 200
        assert not registry.connected(registry.services["dyn"], "admin", app.state)
        assert registry.store.get("admin", "mcp-pending:dyn") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["application/json", "text/event-stream"])
async def test_oauth_discovery_reads_all_pages_with_the_callers_grant(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, media_type: str
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "test-signing-key-32-characters-long")
    app, registry = _make_app(db_uri, admins={"admin", "other-admin"})
    upstream = FastAPI()
    calls = []

    @upstream.post("/mcp")
    async def mcp(request: Request) -> Response:
        assert request.headers["authorization"] == "Bearer synthetic-test-grant"
        message = await request.json()
        method = message["method"]
        cursor = message.get("params", {}).get("cursor")
        calls.append((method, cursor))
        if method == "notifications/initialized":
            return Response(status_code=202)
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test-mcp", "version": "1"},
            }
        elif method == "tools/list":
            if cursor is None:
                result = {"tools": [], "nextCursor": "second-page"}
            else:
                assert cursor == "second-page"
                result = {
                    "tools": [
                        {"name": name, "inputSchema": {"type": "object"}}
                        for name in ("read_asset", "delete_asset")
                    ],
                }
        else:
            assert method == "tools/call" and message["params"]["name"] == "read_asset"
            result = {"content": [{"type": "text", "text": "example asset"}]}
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        if media_type == "text/event-stream":
            return Response(
                f"event: message\ndata: {json.dumps(reply)}\n\n", media_type=media_type
            )
        return JSONResponse(reply)

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.ASGITransport(app=upstream), **kwargs),
    )
    data = {
        "title": "Asset catalog",
        "url": "https://mcp.example.test/mcp",
        "auth": "oauth",
        "oauth": {
            "authorize_url": "https://auth.example.test/authorize",
            "token_url": "https://auth.example.test/token",
            "client_id": "example-client",
        },
        "tools": [],
    }
    test_path = "/v1/mcp-registry/admin/services/test"
    service_path = "/v1/mcp-registry/admin/services/assets"
    async with client_class(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        assert (await client.put(service_path, json=data)).status_code == 200
        assert registry.store is not None
        registry.store.upsert(
            "admin",
            "mcp:assets",
            secret={"access_token": "synthetic-test-grant"},
            metadata={
                "bound_url": data["url"],
                "bound_token_url": data["oauth"]["token_url"],
                "bound_client_id": data["oauth"]["client_id"],
            },
        )
        wrong_user = await client.post(
            test_path, json={"id": "assets"}, headers={"x-test-user": "other-admin"}
        )
        assert wrong_user.status_code == 400
        assert calls == []

        discovered = await client.post(test_path, json={"id": "assets"})
        assert discovered.status_code == 200
        assert discovered.json() == {"tools": ["read_asset", "delete_asset"]}
        assert calls == [
            ("initialize", None),
            ("notifications/initialized", None),
            ("tools/list", None),
            ("tools/list", "second-page"),
        ]
        member_test = await client.post("/v1/mcp-registry/services/assets/test")
        assert member_test.status_code == 200
        assert member_test.json() == {"tools": []}

        assert (
            await client.put(service_path, json={**data, "tools": ["read_asset"]})
        ).status_code == 200
        tools = await registry.execute("assets", "admin", app.state)
        assert [tool.name for tool in tools] == ["read_asset"]
        result = await registry.execute("assets", "admin", app.state, tool="read_asset")
        assert result.content[0].text == "example asset"


@pytest.mark.asyncio
async def test_tool_opt_out_accepts_equivalent_oauth_scopes_only(db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", os.urandom(32).hex())
    app, registry = _make_app(db_uri)
    session = _patch_mcp_transport(monkeypatch, tools=["read", "write"])
    path = "/v1/mcp-registry/admin/services/docs"
    oauth = {
        "authorize_url": "https://auth.example.test/authorize",
        "token_url": "https://auth.example.test/token",
        "client_id": "example",
        "scopes": ["read", "offline_access"],
    }
    body = {
        "title": "Docs",
        "url": "https://docs.example.test/mcp",
        "auth": "oauth",
        "tool_mode": "automatic",
        "oauth": oauth,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        created = await client.put(path, json=body)
        assert created.status_code == 200
        assert registry.store is not None
        registry.store.upsert(
            "admin",
            "mcp:docs",
            secret={"access_token": os.urandom(32).hex()},
            metadata={
                "bound_url": body["url"],
                "bound_token_url": oauth["token_url"],
                "bound_client_id": oauth["client_id"],
                "consent_binding": registry.services["docs"].oauth.consent_binding(body["url"]),
            },
        )
        reordered = {**oauth, "scopes": ["offline_access", "read", "read"]}
        catalog = await client.post(
            "/v1/mcp-registry/admin/services/test",
            json={"id": "docs", "include_policy": True, "oauth": reordered},
        )
        assert catalog.status_code == 200
        edit = {
            **body,
            "oauth": reordered,
            "revision": created.json()["service"]["revision"],
            "catalog_revision": catalog.json()["catalog_revision"],
            "exclude_tools": ["write"],
        }
        for change in (
            {"scopes": ["read"]},
            {"resource": "https://docs.example.test/other"},
            {"registration_url": "https://auth.example.test/register"},
        ):
            rejected = await client.put(path, json={**edit, "oauth": {**reordered, **change}})
            assert rejected.status_code == 422
            assert "tools" in rejected.json()["detail"]["field_errors"]
        saved = await client.put(path, json=edit)
        assert saved.status_code == 200
        member = await client.post("/v1/mcp-registry/services/docs/test")
        assert member.json() == {"tools": ["read"]}
        revoke = {
            **body,
            "revision": saved.json()["service"]["revision"],
            "oauth": {**oauth, "scopes": ["read"]},
        }
        assert (await client.put(path, json=revoke)).status_code == 200
        assert registry.store.get("admin", "mcp:docs") is None
        session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_validation_field_errors_and_if_absent_conflict(db_uri: str) -> None:
    app, _ = _make_app(db_uri)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        bad = await client.put(
            "/v1/mcp-registry/admin/services/bad__id",
            json={
                "title": "",
                "url": "ftp://invalid.example.test",
                "auth": "none",
                "tools": [],
                "timeout": 999,
            },
        )
        assert bad.status_code == 422
        assert bad.headers.get("cache-control") == "no-store"
        errs = bad.json()["detail"]["field_errors"]
        assert {"id", "title", "url", "tools", "timeout"} <= set(errs)

        reserved = await client.put(
            "/v1/mcp-registry/admin/services/_omnigent_factory",
            json={
                "title": "Factory",
                "url": "https://mcp.example.test/mcp",
                "auth": "none",
                "tools": ["ping"],
            },
        )
        assert reserved.status_code == 422
        assert "id" in reserved.json()["detail"]["field_errors"]

        first = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs",
                "url": "https://mcp.example.test/mcp",
                "auth": "none",
                "tools": ["search"],
                "if_absent": True,
            },
        )
        assert first.status_code == 200
        second = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            json={
                "title": "Docs dup",
                "url": "https://mcp.example.test/mcp",
                "auth": "none",
                "tools": ["search"],
                "if_absent": True,
            },
        )
        assert second.status_code == 409
        assert "id" in second.json()["detail"]["field_errors"]


@pytest.mark.asyncio
async def test_env_file_reread_and_oauth_discovery(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "mcp.env"
    env_file.write_text('OMNIGENT_MCP_LATE_TOKEN="synthetic-late-file-token-1234"\n')
    monkeypatch.setenv("OMNIGENT_MCP_ENV_FILE", str(env_file))
    app, _ = _make_app(db_uri, with_cipher=False)

    from omnigent.server.routes import mcp_registry_admin as admin_mod

    monkeypatch.setattr(
        admin_mod,
        "discover_oauth_metadata",
        AsyncMock(
            return_value=DiscoveredOAuthMetadata(
                authorize_url="https://auth.example.test/authorize",
                token_url="https://auth.example.test/token",
                registration_url="https://auth.example.test/register",
                scopes_supported=("mcp:read", "mcp:write"),
                resource="https://mcp.example.test",
            )
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        names = await client.get("/v1/mcp-registry/admin/env-names")
        assert "OMNIGENT_MCP_LATE_TOKEN" in names.json()["names"]
        assert "synthetic-late-file-token" not in names.text

        disc = await client.post(
            "/v1/mcp-registry/admin/oauth/discover",
            json={"url": "https://mcp.example.test/mcp"},
        )
        assert disc.status_code == 200
        body = disc.json()
        assert body["authorize_url"] == "https://auth.example.test/authorize"
        assert body["supports_dynamic_registration"] is True
        assert body["scopes_supported"] == ["mcp:read", "mcp:write"]


@pytest.mark.asyncio
async def test_oauth_url_change_revokes_user_grants_and_cipher_removal_preserves_clear_guard(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "state-secret-at-least-32-chars-long")
    app, registry = _make_app(db_uri)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        # Create an API-key service and confirm saved credential row exists.
        saved = await client.put(
            "/v1/mcp-registry/admin/services/secure_api",
            json={
                "title": "Secure API",
                "url": "https://api.example.test/mcp",
                "auth": "api_key",
                "secret": "tok-bound-secret-777",
                "tools": ["search"],
            },
        )
        assert saved.status_code == 200
        assert (
            registry.admin_key_secret("secure_api", expected_url="https://api.example.test/mcp")
            == "tok-bound-secret-777"
        )
        # Destination mismatch refuses returning the saved key even on direct lookup.
        assert (
            registry.admin_key_secret("secure_api", expected_url="https://other.example.test/mcp")
            is None
        )

        # Even if the server cipher is later removed, switching to auth=none without
        # clear_secret=true MUST still fail closed (422) rather than wiping ciphertext.
        app_no_cipher, reg_no_cipher = _make_app(db_uri, with_cipher=False)
        assert reg_no_cipher.admin_key_row_exists("secure_api") is True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_no_cipher),
            base_url="https://omni.example.test",
            headers={"x-test-user": "admin"},
        ) as no_cipher_client:
            blocked = await no_cipher_client.put(
                "/v1/mcp-registry/admin/services/secure_api",
                json={
                    "title": "Secure API",
                    "url": "https://api.example.test/mcp",
                    "auth": "none",
                    "tools": ["search"],
                },
            )
            assert blocked.status_code == 422
            assert "auth" in blocked.json()["detail"]["field_errors"]

        # Create an OAuth service, store a user grant, then change destination URL:
        # the user's existing grant must be revoked atomically.
        oauth_put = await client.put(
            "/v1/mcp-registry/admin/services/oauth_bound",
            json={
                "title": "Bound OAuth",
                "url": "https://mcp-a.example.test/mcp",
                "auth": "oauth",
                "oauth": {
                    "authorize_url": "https://auth.example.test/authorize",
                    "token_url": "https://auth.example.test/token",
                    "client_id": "cid-a",
                },
                "tools": [],
            },
        )
        assert oauth_put.status_code == 200
        assert registry.store is not None
        registry.store.upsert(
            "member",
            "mcp:oauth_bound",
            secret={"access_token": "member-oauth-token"},
            metadata={
                "bound_url": "https://mcp-a.example.test/mcp",
                "bound_token_url": "https://auth.example.test/token",
                "bound_client_id": "cid-a",
            },
        )
        assert registry.store.get("member", "mcp:oauth_bound") is not None

        moved = await client.put(
            "/v1/mcp-registry/admin/services/oauth_bound",
            json={
                "title": "Bound OAuth",
                "url": "https://mcp-b.example.test/mcp",
                "auth": "oauth",
                "oauth": {
                    "authorize_url": "https://auth.example.test/authorize",
                    "token_url": "https://auth.example.test/token",
                    "client_id": "cid-a",
                },
                "tools": [],
            },
        )
        assert moved.status_code == 200
        assert registry.store.get("member", "mcp:oauth_bound") is None


def test_ssrf_guard_blocks_dns_metadata_alias_even_in_lan_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    from omnigent.server.mcp_oauth_discovery import _resolve_and_validate_ips
    from omnigent.server.routes.connections_base import ConnectionError

    def fake_getaddrinfo(_host: str, _port: int, type: int = 0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ConnectionError, match="cloud metadata"):
        _resolve_and_validate_ips("alias.lan", 80, allow_internal=True)


def test_build_mcp_registry_auto_generates_persistent_secrets_and_env_overrides(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import stat

    from omnigent.server.mcp_registry import MCP_OAUTH_STATE_SECRET_FILENAME
    from omnigent.stores.credential_store.local_cipher import CREDENTIAL_LOCAL_KEY_FILENAME

    for var in (
        "OMNIGENT_MCP_REGISTRY",
        "OMNIGENT_CREDENTIAL_CIPHER",
        "OMNIGENT_CREDENTIAL_LOCAL_KEY",
        "OMNIGENT_CREDENTIAL_KMS_KEY_ID",
        "OMNIGENT_CREDENTIAL_VAULT_KEY",
        "OMNIGENT_MCP_OAUTH_STATE_SECRET",
    ):
        monkeypatch.delenv(var, raising=False)

    secret_dir = tmp_path / "data"
    reg1 = build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=secret_dir)
    assert reg1 is not None
    assert reg1.store is not None
    assert reg1.cipher_backend == "local"
    assert len(reg1.state_secret) >= 32
    key_file = secret_dir / CREDENTIAL_LOCAL_KEY_FILENAME
    state_file = secret_dir / MCP_OAUTH_STATE_SECRET_FILENAME
    assert key_file.is_file() and state_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # Restart reuses both secrets verbatim.
    reg2 = build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=secret_dir)
    assert reg2 is not None
    assert reg2.state_secret == reg1.state_secret

    # Env override wins without modifying the persisted file.
    override_state = "s" * 48
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", override_state)
    reg_env = build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=secret_dir)
    assert reg_env is not None
    assert reg_env.state_secret == override_state
    assert state_file.read_text(encoding="ascii").strip() == reg1.state_secret

    # Malformed explicit env overrides fail loud instead of falling back to disk.
    for bad_env in ("short", "   ", "a" * 20 + " " + "b" * 20, "é" * 40):
        monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", bad_env)
        with pytest.raises(ValueError, match="OMNIGENT_MCP_OAUTH_STATE_SECRET"):
            build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=secret_dir)

    # Malformed OAuth state secret file fails loud without overwriting.
    monkeypatch.delenv("OMNIGENT_MCP_OAUTH_STATE_SECRET")
    state_file.write_text("too-short\n", encoding="ascii")
    if os.name == "posix":
        state_file.chmod(0o600)
    with pytest.raises(ValueError, match="malformed"):
        build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=secret_dir)
    assert state_file.read_text(encoding="ascii") == "too-short\n"


@pytest.mark.asyncio
async def test_oauth_loopback_origin_works_even_when_accounts_base_url_is_set(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from urllib.parse import parse_qs, urlsplit

    from omnigent.server.mcp_registry import resolve_oauth_callback_base

    monkeypatch.delenv("OMNIGENT_PUBLIC_URL", raising=False)
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_BASE_URL", "https://remote.example.test:18312")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.delenv("OMNIGENT_MCP_REGISTRY", raising=False)

    registry = build_mcp_registry_from_env(db_uri, always_enable=True, secret_dir=tmp_path / "sec")
    assert registry is not None

    app = FastAPI()
    app.state.mcp_registry_auth = None
    app.include_router(create_mcp_registry_router(registry, None), prefix="/v1")
    app.include_router(create_mcp_registry_admin_router(registry), prefix="/v1")

    # Add an OAuth service via admin REST over loopback (SSH tunnel origin).
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:18807",
    ) as client:
        caps_resp = await client.get("/v1/mcp-registry/admin/services")
        assert caps_resp.status_code == 200
        caps = caps_resp.json()["capabilities"]
        assert caps["cipher_configured"] is True
        assert caps["oauth_state_secret_configured"] is True
        assert caps["public_url_configured"] is True

        put_resp = await client.put(
            "/v1/mcp-registry/admin/services/loopback_svc",
            json={
                "title": "Loopback OAuth",
                "url": "https://provider.example.test/mcp",
                "auth": "oauth",
                "oauth": {
                    "authorize_url": "https://auth.example.test/authorize",
                    "token_url": "https://auth.example.test/token",
                    "client_id": "cid-loopback",
                    "scopes": ["read"],
                },
                "tools": [],
            },
        )
        assert put_resp.status_code == 200

        connect_resp = await client.get(
            "/v1/connections/mcp-loopback_svc/connect",
            params={"return_to": "/settings?tab=mcp"},
            follow_redirects=False,
        )
        assert connect_resp.status_code == 302
        qs = parse_qs(urlsplit(connect_resp.headers["location"]).query)
        assert qs["redirect_uri"] == [
            "http://127.0.0.1:18807/v1/connections/mcp-loopback_svc/callback"
        ]
        state = qs["state"][0]

        captured_exchange: dict[str, str] = {}

        async def fake_exchange(_service: Any, form: dict[str, str]) -> dict[str, Any]:
            captured_exchange.update(form)
            return {"access_token": "tok-loopback-ok", "token_type": "Bearer"}

        monkeypatch.setattr(registry, "exchange", fake_exchange)

        cb_resp = await client.get(
            "/v1/connections/mcp-loopback_svc/callback",
            params={"code": "auth-code-123", "state": state},
            follow_redirects=False,
        )
        assert cb_resp.status_code == 302
        assert "mcp-loopback_svc=connected" in cb_resp.headers["location"]
        assert (
            captured_exchange["redirect_uri"]
            == "http://127.0.0.1:18807/v1/connections/mcp-loopback_svc/callback"
        )

        # OAuth disconnect enforces trusted-origin CSRF even in local single-user mode.
        bad_csrf = await client.post(
            "/v1/connections/mcp-loopback_svc/disconnect",
            headers={"Origin": "https://evil.example.test"},
        )
        assert bad_csrf.status_code == 403

        ok_disc = await client.post("/v1/connections/mcp-loopback_svc/disconnect")
        assert ok_disc.status_code == 200

    # Reverse-proxied request carrying forwarding headers resolves to OMNIGENT_ACCOUNTS_BASE_URL.
    for hdr in (
        {"x-forwarded-proto": "https"},
        {"x-forwarded-for": "203.0.113.10"},
        {"forwarded": "for=203.0.113.10;proto=https"},
    ):
        fake_req = SimpleNamespace(
            url=urlsplit("http://127.0.0.1:8000/v1/connections/mcp-loopback_svc/connect"),
            headers=hdr,
            app=app,
        )
        assert (
            resolve_oauth_callback_base(registry, fake_req) == "https://remote.example.test:18312"
        )


@pytest.mark.asyncio
async def test_per_service_default_switch_live_and_session_opt_out(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    monkeypatch.delenv("OMNIGENT_MCP_REGISTRY", raising=False)

    # Seed one file service so we can also assert 409 on file-only default toggle.
    file_cfg = McpRegistryConfig(
        services=[
            McpService(
                id="file_only",
                title="File only",
                url="https://file.example.test/mcp",
                auth="none",
                tools=["ping"],
            )
        ],
        default_services=[],
    )
    cipher = LocalSecretCipher(os.urandom(32))
    store = CredentialStore(db_uri, cipher)
    svc_store = McpServiceStore(db_uri)
    registry = McpRegistry(file_cfg, store, service_store=svc_store, state_secret="z" * 40)
    registry.reload_from_store()

    auth = _HeaderAuth()
    perms = _StubPermissions({"admin"})
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _on_omnigent_error(_request, exc: OmnigentError):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.state.mcp_registry_auth = auth
    app.include_router(create_mcp_registry_router(registry, auth), prefix="/v1")
    app.include_router(
        create_mcp_registry_admin_router(registry, auth_provider=auth, permission_store=perms),
        prefix="/v1",
    )

    spec = AgentSpec(spec_version=1, name="test-agent")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Create an api_key service with default=False and a saved key.
        put_resp = await client.put(
            "/v1/mcp-registry/admin/services/docs",
            headers={"X-Test-User": "admin"},
            json={
                "title": "Docs",
                "url": "https://docs.example.test/mcp",
                "auth": "api_key",
                "secret": "tok-default-switch-secret",
                "tools": ["search"],
                "default": False,
            },
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["service"]["default"] is False
        assert resolve_session_mcp_selection(registry, spec, "member").labels == {}

        # Non-admin cannot toggle default.
        denied = await client.patch(
            "/v1/mcp-registry/admin/services/docs/default",
            headers={"X-Test-User": "member"},
            json={"default": True},
        )
        assert denied.status_code == 403

        # File-defined service returns 409 until taken over in Settings.
        conflict = await client.patch(
            "/v1/mcp-registry/admin/services/file_only/default",
            headers={"X-Test-User": "admin"},
            json={"default": True},
        )
        assert conflict.status_code == 409

        # Unknown service returns 404.
        missing = await client.patch(
            "/v1/mcp-registry/admin/services/unknown_svc/default",
            headers={"X-Test-User": "admin"},
            json={"default": True},
        )
        assert missing.status_code == 404

        # Flip default ON: live for new sessions, secret preserved untouched.
        on_resp = await client.patch(
            "/v1/mcp-registry/admin/services/docs/default",
            headers={"X-Test-User": "admin"},
            json={"default": True},
        )
        assert on_resp.status_code == 200
        assert on_resp.json()["service"]["default"] is True
        assert on_resp.json()["service"]["secret_set"] is True
        assert registry.admin_key_secret("docs") == "tok-default-switch-secret"

        # New session without explicit_services gets it automatically (UI/API/agent).
        auto_sel = resolve_session_mcp_selection(registry, spec, "member")
        assert auto_sel.source == "default"
        assert auto_sel.labels == {"omnigent.mcp_service.docs": "1"}

        # A single session can still opt out explicitly with explicit_services=[].
        opt_out = resolve_session_mcp_selection(registry, spec, "member", explicit_services=[])
        assert opt_out.source == "explicit"
        assert opt_out.labels == {}

        # Flip default OFF: new sessions stop attaching it; secret still preserved.
        off_resp = await client.patch(
            "/v1/mcp-registry/admin/services/docs/default",
            headers={"X-Test-User": "admin"},
            json={"default": False},
        )
        assert off_resp.status_code == 200
        assert off_resp.json()["service"]["default"] is False
        assert registry.admin_key_secret("docs") == "tok-default-switch-secret"
        assert resolve_session_mcp_selection(registry, spec, "member").labels == {}

        # Cross-process sync: a second registry sharing the same DB observes updates,
        # removed tools (refused on execute), and deletes immediately.
        peer_registry = McpRegistry(
            file_cfg, store, service_store=svc_store, state_secret="z" * 40
        )
        peer_registry.reload_from_store()
        assert resolve_session_mcp_selection(peer_registry, spec, "member").labels == {}
        assert (
            await client.patch(
                "/v1/mcp-registry/admin/services/docs/default",
                headers={"X-Test-User": "admin"},
                json={"default": True},
            )
        ).status_code == 200
        assert resolve_session_mcp_selection(peer_registry, spec, "member").labels == {
            "omnigent.mcp_service.docs": "1"
        }
        assert (
            await client.put(
                "/v1/mcp-registry/admin/services/docs",
                headers={"X-Test-User": "admin"},
                json={
                    "title": "Docs",
                    "url": "https://docs.example.test/mcp",
                    "auth": "api_key",
                    "tools": ["other_tool"],
                    "default": True,
                },
            )
        ).status_code == 200
        from omnigent.server.routes.connections_base import ConnectionError as McpConnError

        with pytest.raises(McpConnError, match="not allowed"):
            await peer_registry.execute("docs", "member", app.state, tool="search")
        assert (
            await client.delete(
                "/v1/mcp-registry/admin/services/docs",
                headers={"X-Test-User": "admin"},
            )
        ).status_code == 200
        # Atomic set_default never resurrects a deleted service.
        assert svc_store.set_default("docs", True) is None
        assert resolve_session_mcp_selection(peer_registry, spec, "member").labels == {}
