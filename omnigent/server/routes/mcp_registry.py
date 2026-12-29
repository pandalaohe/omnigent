"""Catalog and per-user account management for server-side MCP services."""

from __future__ import annotations

import asyncio
import logging
import time
from bisect import bisect_right
from typing import Any

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from starlette.responses import RedirectResponse

from omnigent.db.account_authority import account_generation
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.mcp_registry import McpOAuthHooks, McpRegistry, McpUpstreamError
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.connections_base import (
    _DEFAULT_RETURN_TO,
    _STATE_ALG,
    _STATE_TTL_S,
    ConnectionError,
    redirect_with_status,
    sanitize_return_to,
)
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError

_logger = logging.getLogger(__name__)
_MCP_SETTINGS_PATH = "/settings/mcp"


class ConnectMcpToken(BaseModel):
    token: str = Field(min_length=1, max_length=16000, repr=False)


def create_mcp_registry_router(
    registry: McpRegistry, auth_provider: AuthProvider | None
) -> APIRouter:
    router = APIRouter()

    def user(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    def refresh(request: Request, service_id: str) -> None:
        registry.subscribers.changed(
            getattr(request.app.state, "runner_router", None), service_id, user(request)
        )

    def service(request: Request, service_id: str):
        registry.sync_if_changed()
        try:
            return registry.service(service_id, user(request))
        except ConnectionError as exc:
            raise HTTPException(404, str(exc)) from exc

    def _oauth_hooks(service_id: str) -> McpOAuthHooks:
        registry.sync_if_changed()
        entry = registry.snapshot().services.get(service_id)
        if (
            entry is None
            or not entry.oauth
            or registry.store is None
            or len(registry.state_secret) < 32
        ):
            raise HTTPException(404, "MCP OAuth service is not configured")
        return McpOAuthHooks(registry, entry)

    @router.get("/mcp-registry/services")
    async def catalog(
        request: Request,
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
        after: str = Query(default="", max_length=64),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        await asyncio.to_thread(registry.sync_if_changed)
        user_id = user(request)
        snap = registry.snapshot()
        # Capture one coherent snapshot across awaits so concurrent edits never cross revisions.
        services_map = snap.services
        default_ids = set(snap.config.default_services)
        data = []
        ids = sorted(entry.id for entry in services_map.values() if entry.permits(user_id))
        start = bisect_right(ids, after)
        page = ids[start : start + limit]
        defaults = set()
        for service_id in page:
            entry = services_map[service_id]
            available = registry.is_available(entry, snap=snap)
            if service_id in default_ids and available:
                try:
                    registry.service(service_id, user_id)
                except ConnectionError:
                    pass
                else:
                    defaults.add(service_id)
            account = {}
            if entry.oauth and available and registry.store is not None:
                connection = await asyncio.to_thread(
                    registry.store.get, user_id, f"mcp:{entry.id}"
                )
                account = registry.oauth_status(entry, connection)
                connected = account["connected"]
            else:
                connected = await asyncio.to_thread(
                    registry.connected, entry, user_id, request.app.state, snap=snap
                )
            row: dict[str, Any] = {
                "id": entry.id,
                "title": entry.title,
                "description": entry.description,
                "auth": entry.auth,
                "source": snap.sources.get(entry.id, "file"),
                "connected": connected,
                **account,
                "tools": entry.tools,
                "tool_mode": entry.tool_mode or "fixed",
                "connect_provider": (
                    f"mcp-{entry.id}" if (entry.oauth and available) else entry.auth
                ),
            }
            if entry.auth in {"env", "api_key"}:
                row.update(
                    status="configured" if connected else "unavailable", connect_provider=None
                )
            elif not available:
                row.update(status="unavailable", connect_provider=None)
            data.append(row)
        return {
            "data": [{**row, "default": row["id"] in defaults} for row in data],
            "next_cursor": page[-1] if start + len(page) < len(ids) else None,
        }

    @router.put("/mcp-registry/services/{service_id}/connection")
    async def connect_token(
        request: Request, service_id: str, body: ConnectMcpToken
    ) -> dict[str, bool]:
        entry = service(request, service_id)
        if entry.auth != "bearer" or registry.store is None:
            raise HTTPException(400, "This service does not accept a personal bearer token")
        if any(c.isspace() for c in body.token):
            raise HTTPException(400, "Bearer tokens must not contain whitespace")
        try:
            await asyncio.to_thread(
                registry.store.upsert,
                user(request),
                f"mcp:{entry.id}",
                secret={"access_token": body.token},
                metadata={"bound_url": entry.url},
            )
        except SecretTooLargeError as exc:
            raise HTTPException(400, str(exc)) from None
        refresh(request, service_id)
        return {"connected": True}

    @router.delete("/mcp-registry/services/{service_id}/connection")
    async def disconnect(request: Request, service_id: str) -> dict[str, bool]:
        entry = service(request, service_id)
        if entry.auth not in {"oauth", "bearer"} or registry.store is None:
            raise HTTPException(
                400, "Manage the shared provider connection in Sandbox Integrations"
            )
        user_id = user(request)
        await asyncio.to_thread(
            registry.store.delete,
            user_id,
            f"mcp:{entry.id}",
            pending_provider=f"mcp-pending:{entry.id}",
        )
        refresh(request, service_id)
        return {"disconnected": True}

    @router.post("/mcp-registry/services/{service_id}/test")
    async def test_connection(request: Request, service_id: str) -> dict[str, Any]:
        entry = service(request, service_id)
        try:
            tools = await registry.execute(entry.id, user(request), request.app.state)
        except McpUpstreamError as exc:
            raise HTTPException(502, str(exc)) from None
        except ConnectionError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                502, "MCP connection failed. Check the account and server configuration."
            ) from exc
        refresh(request, service_id)
        return {"tools": [t.name for t in tools]}

    # ── Dynamic per-service OAuth connection routes ───────────
    # Resolves ``registry.services`` live per request so OAuth services added in
    # Settings work immediately without restarting the server, while the literal
    # ``mcp-`` prefix guarantees zero overlap with ``github`` or ``databricks``.

    @router.get("/connections/mcp-{service_id}/status")
    async def oauth_status(request: Request, service_id: str) -> dict[str, object]:
        hooks = _oauth_hooks(service_id)
        user_id = user(request)
        connection = await asyncio.to_thread(hooks.store.get, user_id)
        return {
            "enabled": True,
            "connected_at": connection.created_at if connection is not None else None,
            **hooks.status_fields(connection),
        }

    @router.get("/connections/mcp-{service_id}/connect")
    async def oauth_connect(
        request: Request, service_id: str, return_to: str | None = None
    ) -> RedirectResponse:
        hooks = _oauth_hooks(service_id)
        provider = hooks.provider
        user_id = user(request)
        clamped = sanitize_return_to(return_to)
        if clamped == _DEFAULT_RETURN_TO:
            clamped = f"{getattr(request.app.state, 'base_path', '')}{_MCP_SETTINGS_PATH}"
        key = hooks.signing_key()

        def build_state(extra_claims: dict[str, Any]) -> str:
            payload = {
                "sub": user_id,
                "return_to": clamped,
                "exp": int(time.time()) + _STATE_TTL_S,
                **extra_claims,
            }
            payload["account_generation"] = account_generation(user_id)
            return jwt.encode(payload, key, algorithm=_STATE_ALG)

        try:
            start = await asyncio.to_thread(hooks.begin, request, build_state)
        except ConnectionError as exc:
            _logger.warning("%s connect failed for %s: %s", provider, user_id, exc)
            return redirect_with_status(provider, clamped, "error")
        return RedirectResponse(url=start.authorize_url, status_code=302)

    @router.get("/connections/mcp-{service_id}/callback")
    async def oauth_callback(
        request: Request,
        service_id: str,
        code: str | None = None,
        state: str | None = None,
    ) -> RedirectResponse:
        hooks = _oauth_hooks(service_id)
        provider = hooks.provider
        user_id = user(request)
        base_path = getattr(request.app.state, "base_path", "")
        default_return_to = f"{base_path}{_MCP_SETTINGS_PATH}"
        if not code or not state:
            return redirect_with_status(provider, default_return_to, "error")
        try:
            claims = jwt.decode(state, hooks.signing_key(), algorithms=[_STATE_ALG])
        except jwt.PyJWTError as exc:
            outcome = "expired" if isinstance(exc, jwt.ExpiredSignatureError) else "invalid"
            _logger.warning("%s callback with %s state", provider, outcome)
            return redirect_with_status(provider, default_return_to, "error")
        return_to = sanitize_return_to(claims.get("return_to"))
        if return_to == _DEFAULT_RETURN_TO:
            return_to = default_return_to
        if claims.get("sub") != user_id or claims.get("account_generation") != account_generation(
            user_id
        ):
            _logger.warning("%s callback state/user mismatch", provider)
            return redirect_with_status(provider, return_to, "error")
        try:
            await hooks.complete(user_id, code, claims, request=request)
        except ConnectionError as exc:
            _logger.warning("%s connect failed for %s: %s", provider, user_id, exc)
            return redirect_with_status(provider, return_to, "error")
        refresh(request, service_id)
        return redirect_with_status(provider, return_to, "connected")

    @router.post(
        "/connections/mcp-{service_id}/disconnect",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def oauth_disconnect(request: Request, service_id: str) -> dict[str, bool]:
        hooks = _oauth_hooks(service_id)
        user_id = user(request)
        removed = await asyncio.to_thread(hooks.store.delete, user_id)
        if removed:
            refresh(request, service_id)
        return {"disconnected": removed}

    return router
