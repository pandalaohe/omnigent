"""Admin REST API for managing server-wide MCP services live in Settings.

Every route requires admin privileges (fail-closed when an authenticated server
has no ``permission_store``; local single-user servers are admin). State-changing
routes enforce trusted-origin CSRF checks, commit service definitions and
encrypted credentials atomically under the actor's account lock, and NEVER return
secret values in success or error responses.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, local_single_user_enabled
from omnigent.server.mcp_identity import matches_admin_dispatch, mcp_admin_actor
from omnigent.server.mcp_oauth_discovery import discover_oauth_metadata, register_oauth_client
from omnigent.server.mcp_registry import (
    ADMIN_KEY_PROVIDER_PREFIX,
    ADMIN_OAUTH_PROVIDER_PREFIX,
    CatalogSnapshot,
    McpRegistry,
    McpService,
    McpUpstreamError,
    OAuthConfig,
    is_allowed_admin_mcp_env_name,
    list_available_mcp_env_names,
    resolve_oauth_callback_base,
    service_to_stored_record,
    stored_record_to_service,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.server.schemas import MAX_MCP_REGISTRY_SERVICES
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError
from omnigent.stores.mcp_service_store import (
    CredentialClearRequiredError,
    CredentialWriteOp,
    ServiceCapacityError,
    ServiceConflictError,
    StoredMcpService,
    StoredOAuthConfig,
    mcp_service_revision,
)
from omnigent.util.ssrf import host_is_internal

_SERVICE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_MAX_TOOLS = 64
_MAX_SECRET_LEN = 16_000
_NO_STORE = {"Cache-Control": "no-store"}
_LEGACY_AUTH_MODES = frozenset({"bearer", "github", "databricks"})


class AdminOAuthInput(BaseModel):
    """OAuth configuration submitted by an admin on create/update/test."""

    model_config = ConfigDict(extra="forbid")
    authorize_url: str = ""
    token_url: str = ""
    client_id: str = ""
    client_secret: str | None = Field(default=None, repr=False)
    clear_client_secret: StrictBool = False
    client_secret_env: str | None = None
    scopes: list[str] = Field(default_factory=list)
    resource: str | None = None
    registration_url: str | None = None
    dynamic_registration: StrictBool = False


class AdminMcpServiceWrite(BaseModel):
    """Body of ``PUT /v1/mcp-registry/admin/services/{service_id}``."""

    model_config = ConfigDict(extra="forbid")
    title: str = ""
    description: str = ""
    url: str = ""
    auth: Literal["none", "api_key", "oauth", "env", "bearer", "github", "databricks"] = "none"
    header: str = "Authorization"
    header_format: Literal["bearer", "raw"] = "bearer"
    secret: str | None = Field(default=None, repr=False)
    clear_secret: StrictBool = False
    token_env: str | None = None
    oauth: AdminOAuthInput | None = None
    tools: list[str] = Field(default_factory=list)
    tool_mode: Literal["fixed", "automatic"] | None = None
    revision: str | None = Field(None, max_length=64)
    catalog_revision: str | None = Field(None, max_length=64)
    exclude_tools: list[str] = Field(default_factory=list, max_length=4096)
    restore_tools: list[str] = Field(default_factory=list, max_length=4096)
    confirm_destination: StrictBool = False
    disable_all: StrictBool = False
    default: StrictBool = False
    timeout: int = 60
    allow_http: StrictBool | None = None
    if_absent: StrictBool = False


class AdminMcpServiceTestInput(BaseModel):
    """Body of ``POST /v1/mcp-registry/admin/services/test``.

    Omitted fields inherit from the existing service when ``id`` is given.
    """

    model_config = ConfigDict(extra="forbid")
    include_policy: StrictBool = False
    id: str | None = None
    url: str | None = None
    auth: Literal["none", "api_key", "oauth", "env", "bearer", "github", "databricks"] | None = (
        None
    )
    header: str | None = None
    header_format: Literal["bearer", "raw"] | None = None
    secret: str | None = Field(default=None, repr=False)
    token_env: str | None = None
    oauth: AdminOAuthInput | None = None
    timeout: int | None = None
    allow_http: StrictBool | None = None


class AdminMcpServiceDefaultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default: StrictBool


class AdminOAuthDiscoverInput(BaseModel):
    """Body of ``POST /v1/mcp-registry/admin/oauth/discover``."""

    model_config = ConfigDict(extra="forbid")
    url: str
    allow_http: StrictBool | None = None


def _field_error(field_errors: dict[str, str], *, status_code: int = 422) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"field_errors": field_errors},
        headers=_NO_STORE,
    )


def _safe_urlsplit(raw: str):
    try:
        return urlsplit(raw)
    except ValueError:
        return None


def _valid_service_url(raw: str, *, allow_http: bool) -> str | None:
    cleaned = raw.strip()
    if not cleaned:
        return "Enter a URL."
    parsed = _safe_urlsplit(cleaned)
    if parsed is None:
        return "Use a valid http:// or https:// URL."
    schemes = {"http", "https"} if allow_http else {"https"}
    if parsed.scheme not in schemes or not parsed.hostname:
        return "Use an http:// or https:// URL." if allow_http else "Use an https:// URL."
    if parsed.username or parsed.password or parsed.fragment:
        return "URL must not include credentials or a fragment."
    return None


def _valid_secret_value(value: str) -> str | None:
    if not value.strip():
        return "Enter a non-empty key or token."
    if len(value) > _MAX_SECRET_LEN:
        return f"Secret exceeds the {_MAX_SECRET_LEN}-character limit."
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        return "Secret must be a single line without control characters."
    return None


def _resolve_callback_base(registry: McpRegistry, request: Request) -> str | None:
    return resolve_oauth_callback_base(
        registry, request, allow_direct_https=local_single_user_enabled()
    )


def _same_catalog_oauth(saved: StoredOAuthConfig | None, draft: StoredOAuthConfig | None) -> bool:
    if saved is None or draft is None:
        return saved is draft
    # Scope order is immaterial to consent. Keep every other stored field bound.
    return (
        set(saved.scopes) == set(draft.scopes)
        and saved.model_copy(update={"scopes": draft.scopes}) == draft
    )


def _catalog_revision(actor: str, url: str, names: list[str]) -> str:
    return hashlib.sha256(json.dumps([actor, url, sorted(names)]).encode()).hexdigest()


def _serialize_admin_service(
    registry: McpRegistry, entry: McpService, snap: CatalogSnapshot
) -> dict[str, Any]:
    """Serialize one service for admin views — NEVER includes any secret value."""
    source = snap.sources.get(entry.id, "file")
    reason = registry.unavailable_reason(entry, snap=snap)
    oauth_view: dict[str, Any] | None = None
    if entry.oauth is not None:
        stored_secret_set = registry.admin_oauth_row_exists(entry.id)
        oauth_view = {
            "authorize_url": entry.oauth.authorize_url,
            "token_url": entry.oauth.token_url,
            "client_id": entry.oauth.client_id,
            "client_secret_env": entry.oauth.client_secret_env,
            "client_secret_set": bool(entry.oauth.client_secret_env) or stored_secret_set,
            "client_secret_stored": stored_secret_set,
            "scopes": list(entry.oauth.scopes),
            "resource": entry.oauth.resource,
            "registration_url": entry.oauth.registration_url,
        }
    return {
        "id": entry.id,
        "title": entry.title,
        "description": entry.description,
        "url": entry.url,
        "auth": entry.auth,
        "header": entry.header,
        "header_format": entry.header_format,
        "token_env": entry.token_env,
        "secret_set": (entry.id in snap.api_key_available) if entry.auth == "api_key" else False,
        "oauth": oauth_view,
        "tools": list(entry.tools),
        "tool_mode": entry.tool_mode or "fixed",
        "revision": entry.revision,
        "default": entry.id in snap.config.default_services,
        "timeout": entry.timeout,
        "allow_http": entry.allow_http,
        "apps_enabled": entry.apps_enabled,
        "source": source,
        "overrides_file": entry.id in snap.overrides_file,
        "editable": source == "settings",
        "status": "available" if reason is None else "unavailable",
        "status_reason": reason,
    }


def _capabilities_payload(registry: McpRegistry, request: Request) -> dict[str, Any]:
    return {
        "cipher_configured": registry.store is not None,
        "cipher_backend": registry.cipher_backend,
        "oauth_state_secret_configured": len(registry.state_secret) >= 32,
        "public_url_configured": _resolve_callback_base(registry, request) is not None,
        "max_services": MAX_MCP_REGISTRY_SERVICES,
    }


def create_mcp_registry_admin_router(
    registry: McpRegistry,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
) -> APIRouter:
    """Build the admin MCP service management router (mounted under ``/v1``)."""

    async def _resolve_effective_caller(request: Request) -> str:
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if local_single_user_enabled() or auth_provider is None:
            return user_id
        # Runner-proxied agent tool calls identify their conversation so we enforce
        # admin authorization against the verified turn initiator, not the runner's
        # shared account.
        conv_id = request.headers.get("X-Omnigent-Conversation-Id", "").strip()
        if conv_id:
            if conversation_store is None:
                raise OmnigentError(
                    "Admin privileges required to manage MCP services",
                    code=ErrorCode.FORBIDDEN,
                )
            conv = await asyncio.to_thread(conversation_store.get_conversation, conv_id)
            actor_uid = await mcp_admin_actor(request, conv, conversation_store)
            if (
                not actor_uid
                or conv is None
                or not await matches_admin_dispatch(request, conv, actor_uid)
            ):
                raise OmnigentError(
                    "Admin privileges required to manage MCP services",
                    code=ErrorCode.FORBIDDEN,
                )
            return actor_uid
        return user_id

    async def require_admin(request: Request, response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        caller = await _resolve_effective_caller(request)
        if local_single_user_enabled() or auth_provider is None:
            return
        # Fail closed on authenticated deployments without a permission store.
        if permission_store is None or not await asyncio.to_thread(
            permission_store.is_admin, caller
        ):
            raise OmnigentError(
                "Admin privileges required to manage MCP services",
                code=ErrorCode.FORBIDDEN,
            )

    async def _actor(request: Request) -> str:
        return await _resolve_effective_caller(request)

    def _require_admin_in_store() -> bool:
        return permission_store is not None and not local_single_user_enabled()

    router = APIRouter(dependencies=[Depends(require_admin)])

    @router.get("/mcp-registry/admin/services")
    async def list_admin_services(request: Request) -> dict[str, Any]:
        await asyncio.to_thread(registry.sync_if_changed)
        await asyncio.to_thread(registry.refresh_env_tokens)
        snap = registry.snapshot()
        ids = sorted(snap.services)
        services = await asyncio.to_thread(
            lambda: [_serialize_admin_service(registry, snap.services[sid], snap) for sid in ids]
        )
        return {
            "services": services,
            "capabilities": _capabilities_payload(registry, request),
        }

    @router.get("/mcp-registry/admin/services/{service_id}")
    async def get_admin_service(service_id: str, request: Request) -> dict[str, Any]:
        await asyncio.to_thread(registry.sync_if_changed)
        await asyncio.to_thread(registry.refresh_env_tokens)
        snap = registry.snapshot()
        entry = snap.services.get(service_id)
        if entry is None:
            raise HTTPException(404, f"MCP service {service_id!r} not found", headers=_NO_STORE)
        payload = await asyncio.to_thread(_serialize_admin_service, registry, entry, snap)
        return {
            "service": payload,
            "capabilities": _capabilities_payload(registry, request),
        }

    @router.get("/mcp-registry/admin/env-names")
    async def list_env_names() -> dict[str, list[str]]:
        names = await asyncio.to_thread(list_available_mcp_env_names)
        return {"names": names}

    @router.post(
        "/mcp-registry/admin/oauth/discover",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def discover_oauth(body: AdminOAuthDiscoverInput) -> dict[str, Any]:
        url = body.url.strip()
        parsed = _safe_urlsplit(url)
        allow_http = (
            body.allow_http
            if body.allow_http is not None
            else bool(parsed and parsed.scheme == "http")
        )
        url_err = _valid_service_url(url, allow_http=allow_http)
        if url_err:
            raise _field_error({"url": url_err})
        try:
            meta = await discover_oauth_metadata(url, allow_http=allow_http)
        except ConnectionError as exc:
            raise HTTPException(502, str(exc), headers=_NO_STORE) from None
        return {
            "authorize_url": meta.authorize_url,
            "token_url": meta.token_url,
            "registration_url": meta.registration_url,
            "scopes_supported": list(meta.scopes_supported),
            "resource": meta.resource,
            "supports_dynamic_registration": meta.supports_dynamic_registration,
        }

    @router.post(
        "/mcp-registry/admin/services/test",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def test_draft_service(
        request: Request, body: AdminMcpServiceTestInput
    ) -> dict[str, Any]:
        await asyncio.to_thread(registry.sync_if_changed)
        errors: dict[str, str] = {}
        snap = registry.snapshot()
        existing = snap.services.get(body.id) if body.id else None

        # Inherit omitted fields from the saved service on ID-only tests.
        auth = body.auth if body.auth is not None else (existing.auth if existing else "none")
        url = (body.url if body.url is not None else (existing.url if existing else "")).strip()
        parsed_url = _safe_urlsplit(url)
        allow_http = (
            body.allow_http
            if body.allow_http is not None
            else (
                existing.allow_http
                if existing and body.url is None
                else bool(parsed_url and parsed_url.scheme == "http")
            )
        )
        timeout = (
            body.timeout if body.timeout is not None else (existing.timeout if existing else 60)
        )
        header = (
            body.header
            if body.header is not None
            else (existing.header if existing else "Authorization")
        ).strip() or "Authorization"
        header_format = (
            body.header_format
            if body.header_format is not None
            else (existing.header_format if existing else "bearer")
        )
        token_env = (
            body.token_env.strip()
            if body.token_env is not None
            else (existing.token_env if existing and auth == "env" else None)
        ) or None

        if err := _valid_service_url(url, allow_http=allow_http):
            errors["url"] = err
        if timeout < 1 or timeout > 300:
            errors["timeout"] = "Timeout must be between 1 and 300 seconds."
        if auth in {"env", "api_key"} and not _HEADER_NAME_RE.fullmatch(header):
            errors["header"] = "Enter a valid HTTP header name."
        if auth == "env":
            file_match = registry.file_service(body.id) if body.id else None
            legacy_file_ok = (
                file_match is not None
                and file_match.auth == "env"
                and file_match.token_env == token_env
                and file_match.url == url
            )
            if not token_env:
                errors["token_env"] = "Choose a token name that is set on the server."
            elif not is_allowed_admin_mcp_env_name(token_env) and not legacy_file_ok:
                errors["token_env"] = (
                    "Token name must be an operator-designated OMNIGENT_MCP_* variable."
                )
        if auth == "api_key" and body.secret is not None:
            if sec_err := _valid_secret_value(body.secret):
                errors["secret"] = sec_err
        if errors:
            raise _field_error(errors)

        draft_id = (
            body.id
            if body.id and _SERVICE_ID_RE.fullmatch(body.id) and "__" not in body.id
            else "draft"
        )
        oauth_cfg: OAuthConfig | None = None
        if auth == "oauth":
            if body.oauth and body.oauth.authorize_url and body.oauth.token_url:
                oauth_cfg = OAuthConfig(
                    authorize_url=body.oauth.authorize_url.strip(),
                    token_url=body.oauth.token_url.strip(),
                    client_id=body.oauth.client_id.strip() or "draft",
                    client_secret_env=None,
                    scopes=list(body.oauth.scopes),
                    resource=body.oauth.resource,
                    registration_url=body.oauth.registration_url,
                )
            elif existing and existing.oauth:
                oauth_cfg = existing.oauth
            else:
                raise _field_error(
                    {"oauth": "Save and connect this OAuth service before testing."}
                )

        try:
            draft = McpService(
                id=draft_id,
                title="Draft",
                url=url,
                auth=auth,
                oauth=oauth_cfg,
                token_env=token_env if auth == "env" else None,
                header=header if auth in {"env", "api_key"} else "Authorization",
                header_format=header_format if auth in {"env", "api_key"} else "bearer",
                tools=["_probe"],
                allow_http=allow_http,
                timeout=timeout,
            )
        except ValueError as exc:
            raise _field_error({"url": str(exc)}) from None

        actor_id = await _actor(request)
        if existing and not existing.permits(actor_id):
            raise HTTPException(403, "This service is unavailable for this account")
        saved_connection = existing is not None and (
            body.model_fields_set <= {"id", "include_policy"}
            or (
                body.include_policy
                and existing.url == url
                and existing.auth == auth
                and not body.secret
                and existing.token_env == draft.token_env
                and existing.header == draft.header
                and existing.header_format == draft.header_format
                and (
                    (not existing.oauth and not draft.oauth)
                    or (
                        existing.oauth
                        and draft.oauth
                        and existing.oauth.consent_binding(url) == draft.oauth.consent_binding(url)
                    )
                )
            )
        )
        try:
            if existing and saved_connection:
                tools = await registry.execute(
                    existing.id,
                    actor_id,
                    request.app.state,
                    expected_service=existing,
                    admin_catalog=True,
                )
            else:
                tools = await registry.test_draft(
                    draft,
                    actor_id,
                    request.app.state,
                    explicit_secret=body.secret,
                    stored_service_id=body.id if existing is not None else None,
                )
        except McpUpstreamError as exc:
            raise HTTPException(502, str(exc), headers=_NO_STORE) from None
        except ConnectionError as exc:
            raise HTTPException(400, str(exc), headers=_NO_STORE) from None
        except Exception:  # noqa: BLE001 — avoid leaking upstream transport exception details
            raise HTTPException(
                502,
                "MCP connection failed. Check the URL, credentials, and server connectivity.",
                headers=_NO_STORE,
            ) from None
        names = [t.name for t in tools]
        if existing and saved_connection:
            registry.subscribers.changed(
                getattr(request.app.state, "runner_router", None), existing.id, actor_id
            )
        if not body.include_policy:
            return {"tools": names}
        await asyncio.to_thread(registry.sync_if_changed)
        if existing is not None and registry.snapshot().services.get(existing.id) != existing:
            raise _field_error(
                {"tools": "Service changed. Reload before editing."}, status_code=409
            )
        exclusions = existing.excluded_tools if existing and saved_connection else frozenset()
        return {
            "tools": names,
            "excluded_tools": [name for name in names if name in exclusions],
            "catalog_revision": _catalog_revision(actor_id, url, names),
        }

    @router.post(
        "/mcp-registry/admin/services/{service_id}/takeover",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def takeover_file_service(service_id: str, request: Request) -> dict[str, Any]:
        if registry.service_store is None:
            raise HTTPException(
                503, "MCP service storage is not enabled on this server", headers=_NO_STORE
            )
        file_entry = registry.file_service(service_id)
        if file_entry is None:
            raise HTTPException(
                404, f"File-defined MCP service {service_id!r} not found", headers=_NO_STORE
            )
        record = service_to_stored_record(file_entry, default=registry.is_file_default(service_id))
        actor_id = await _actor(request)
        try:
            await asyncio.to_thread(
                lambda: registry.service_store.upsert_with_credentials(  # type: ignore[union-attr]
                    record,
                    actor=actor_id,
                    require_admin=_require_admin_in_store(),
                    if_absent=True,
                    file_service_ids=(),
                    max_services=MAX_MCP_REGISTRY_SERVICES,
                )
            )
        except ServiceConflictError:
            raise HTTPException(
                409,
                f"MCP service {service_id!r} is already managed in Settings",
                headers=_NO_STORE,
            ) from None
        except ServiceCapacityError as exc:
            raise HTTPException(422, str(exc), headers=_NO_STORE) from None

        await asyncio.to_thread(registry.reload_from_store)
        registry.subscribers.changed(getattr(request.app.state, "runner_router", None), service_id)
        snap = registry.snapshot()
        entry = snap.services[service_id]
        return {
            "service": await asyncio.to_thread(_serialize_admin_service, registry, entry, snap),
            "capabilities": _capabilities_payload(registry, request),
        }

    @router.put(
        "/mcp-registry/admin/services/{service_id}",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def upsert_admin_service(
        service_id: str,
        request: Request,
        body: AdminMcpServiceWrite,
    ) -> dict[str, Any]:
        if registry.service_store is None:
            raise HTTPException(
                503, "MCP service storage is not enabled on this server", headers=_NO_STORE
            )

        errors: dict[str, str] = {}
        if not _SERVICE_ID_RE.fullmatch(service_id) or "__" in service_id:
            errors["id"] = (
                "Start with a lowercase letter; use lowercase letters, digits, - and _ "
                "(up to 40 chars, no '__')."
            )
        elif service_id == FACTORY_MCP_SERVICE:
            errors["id"] = f"Service ID {FACTORY_MCP_SERVICE!r} is reserved."

        existing_settings = await asyncio.to_thread(registry.service_store.get, service_id)
        file_match = registry.file_service(service_id)
        existing_effective = existing_settings or (
            service_to_stored_record(file_match, default=registry.is_file_default(service_id))
            if file_match is not None
            else None
        )
        revision = mcp_service_revision(existing_settings)
        if (
            body.revision is not None
            or (
                existing_settings
                and (
                    body.tool_mode is not None
                    or existing_settings.tool_mode == "automatic"
                    or existing_settings.excluded_tools
                )
            )
        ) and body.revision != revision:
            raise _field_error(
                {"tools": "Settings changed. Reload before saving."}, status_code=409
            )
        if existing_effective and not existing_settings and body.tool_mode == "automatic":
            raise _field_error(
                {"tools": "Take over this file service before enabling automatic selection."}
            )
        if body.if_absent and (existing_settings is not None or file_match is not None):
            raise _field_error(
                {"id": f"A service with ID {service_id!r} already exists."},
                status_code=409,
            )

        title = body.title.strip()
        if not title or len(title) > 80:
            errors["title"] = "Enter a name (1–80 characters)."

        description = body.description.strip()
        if len(description) > 500:
            errors["description"] = "Description must be 500 characters or fewer."

        url = body.url.strip()
        parsed_url = _safe_urlsplit(url)
        allow_http = (
            body.allow_http
            if body.allow_http is not None
            else bool(parsed_url and parsed_url.scheme == "http")
        )
        if err := _valid_service_url(url, allow_http=allow_http):
            errors["url"] = err

        if body.timeout < 1 or body.timeout > 300:
            errors["timeout"] = "Timeout must be between 1 and 300 seconds."

        if body.auth in _LEGACY_AUTH_MODES:
            if existing_effective is None or existing_effective.auth != body.auth:
                errors["auth"] = (
                    f"Auth mode {body.auth!r} can only be preserved on an existing service."
                )
            elif existing_effective.url != url:
                errors["url"] = (
                    "Cannot change the URL of a legacy auth service without switching auth mode."
                )

        header = body.header.strip() or "Authorization"
        if body.auth in {"env", "api_key"} and not _HEADER_NAME_RE.fullmatch(header):
            errors["header"] = "Enter a valid HTTP header name."

        cleaned_tools = list(dict.fromkeys(t.strip() for t in body.tools if t.strip()))
        mode = body.tool_mode or "fixed"
        previous_mode = existing_effective.tool_mode if existing_effective else None
        switching = previous_mode is not None and previous_mode != mode
        changing_url = bool(existing_effective and existing_effective.url != url)
        if body.disable_all and (body.tool_mode != "fixed" or body.tools):
            errors["tools"] = "Disabling all tools requires an empty fixed list."
        elif previous_mode == "automatic" and body.tool_mode is None:
            errors["tools"] = "This service requires a policy-aware editor."
        elif changing_url and body.tool_mode and not body.confirm_destination:
            errors["tools"] = "Confirm the tool selection for the new destination."
        elif mode == "automatic" and body.tools:
            errors["tools"] = "Choose a fixed list or automatic selection, not both."
        elif mode == "fixed" and (body.exclude_tools or body.restore_tools):
            errors["tools"] = "Edit exclusions only in automatic mode."
        elif mode == "fixed" and body.tool_mode and "tools" not in body.model_fields_set:
            errors["tools"] = "Supply a fixed list. An empty list disables every tool."
        elif len(cleaned_tools) > _MAX_TOOLS:
            errors["tools"] = f"Select at most {_MAX_TOOLS} tools."
        elif body.tool_mode is None and body.auth != "oauth" and not cleaned_tools:
            errors["tools"] = "Choose at least one tool (run Test connection first)."

        has_stored_key = await asyncio.to_thread(registry.admin_key_row_exists, service_id)
        has_stored_oauth = await asyncio.to_thread(registry.admin_oauth_row_exists, service_id)

        # Structural secret-deletion guard: switching auth away from a stored
        # secret requires explicit clear_secret / oauth.clear_client_secret so
        # agent policy always intercepts credential removal.
        if has_stored_key and body.auth != "api_key" and not body.clear_secret:
            errors["auth"] = (
                "Pass clear_secret=true to remove the saved API key when changing auth mode."
            )
        if (
            has_stored_oauth
            and body.auth != "oauth"
            and not body.clear_secret
            and not (body.oauth and body.oauth.clear_client_secret)
        ):
            errors["auth"] = (
                "Pass clear_secret=true to remove the saved OAuth client secret when changing "
                "auth mode."
            )

        token_env: str | None = None
        stored_oauth: StoredOAuthConfig | None = None
        new_api_secret: str | None = None
        new_oauth_secret: str | None = None
        clear_oauth_after_dcr = False
        need_dcr = False
        dcr_reg_url: str | None = None

        if body.auth == "env":
            token_env = (body.token_env or "").strip() or None
            available_envs = await asyncio.to_thread(list_available_mcp_env_names)
            legacy_file_ok = (
                file_match is not None
                and file_match.auth == "env"
                and file_match.token_env == token_env
                and file_match.url == url
            )
            keep_existing_allowed = (
                existing_settings is not None
                and existing_settings.token_env == token_env
                and is_allowed_admin_mcp_env_name(token_env)
            )
            if not token_env:
                errors["token_env"] = "Choose a token name that is set on the server."
            elif not is_allowed_admin_mcp_env_name(token_env) and not legacy_file_ok:
                errors["token_env"] = (
                    "Token name must be an operator-designated OMNIGENT_MCP_* variable."
                )
            elif token_env not in available_envs and not (legacy_file_ok or keep_existing_allowed):
                errors["token_env"] = f"{token_env} is not set (or invalid) on the server."

        elif body.auth == "api_key":
            if registry.store is None:
                errors["auth"] = (
                    "Typed API keys require a server encryption key "
                    "(set OMNIGENT_CREDENTIAL_LOCAL_KEY, KMS, or Vault)."
                )
            else:
                url_changed = (
                    existing_effective is not None
                    and existing_effective.auth == "api_key"
                    and existing_effective.url != url
                )
                if body.secret is not None and body.secret != "":
                    if sec_err := _valid_secret_value(body.secret):
                        errors["secret"] = sec_err
                    else:
                        new_api_secret = body.secret
                elif not body.clear_secret:
                    existing_key_ok = await asyncio.to_thread(
                        registry.admin_key_secret, service_id, expected_url=url
                    )
                    if not existing_key_ok:
                        errors["secret"] = "Enter an API key or token."
                    elif url_changed:
                        errors["secret"] = (
                            "Re-enter the API key or token when changing the service URL."
                        )

        elif body.auth == "oauth":
            if registry.store is None:
                errors["auth"] = (
                    "OAuth sign-in requires a server encryption key "
                    "(set OMNIGENT_CREDENTIAL_LOCAL_KEY, KMS, or Vault)."
                )
            elif len(registry.state_secret) < 32:
                errors["auth"] = (
                    "OAuth sign-in requires OMNIGENT_MCP_OAUTH_STATE_SECRET "
                    "(at least 32 characters) on the server."
                )
            elif body.oauth is None:
                errors["oauth"] = "Enter OAuth authorize and token URLs."
            else:
                oa = body.oauth
                auth_url = oa.authorize_url.strip()
                tok_url = oa.token_url.strip()
                if err := _valid_service_url(auth_url, allow_http=allow_http):
                    errors["oauth.authorize_url"] = err
                if err := _valid_service_url(tok_url, allow_http=allow_http):
                    errors["oauth.token_url"] = err
                reg_url = (oa.registration_url or "").strip() or None
                if reg_url:
                    if err := _valid_service_url(reg_url, allow_http=allow_http):
                        errors["oauth.registration_url"] = err

                # Validate client_secret_env strictly (never arbitrary process env vars).
                cs_env = (oa.client_secret_env or "").strip() or None
                if cs_env is not None:
                    legacy_oauth_env_ok = (
                        file_match is not None
                        and file_match.oauth is not None
                        and file_match.oauth.client_secret_env == cs_env
                        and file_match.oauth.token_url == tok_url
                    )
                    if not is_allowed_admin_mcp_env_name(cs_env) and not legacy_oauth_env_ok:
                        errors["oauth.client_secret"] = (
                            "OAuth client_secret_env must be an operator-designated "
                            "OMNIGENT_MCP_* variable."
                        )

                client_id = oa.client_id.strip()
                if not client_id:
                    if oa.dynamic_registration and reg_url:
                        if _resolve_callback_base(registry, request) is None:
                            errors["oauth.client_id"] = (
                                "Dynamic registration needs an HTTPS public URL "
                                "(set OMNIGENT_PUBLIC_URL)."
                            )
                        else:
                            need_dcr = True
                            dcr_reg_url = reg_url
                    else:
                        errors["oauth.client_id"] = (
                            "Enter a client ID, or enable dynamic registration."
                        )

                if oa.client_secret is not None and oa.client_secret != "":
                    if sec_err := _valid_secret_value(oa.client_secret):
                        errors["oauth.client_secret"] = sec_err
                    else:
                        new_oauth_secret = oa.client_secret
                        # Replacing with a typed secret supersedes any inherited env reference.
                        cs_env = None
                elif oa.clear_client_secret:
                    cs_env = None
                elif (
                    has_stored_oauth
                    and existing_effective is not None
                    and existing_effective.oauth is not None
                    and (
                        existing_effective.oauth.token_url != tok_url
                        or (client_id and existing_effective.oauth.client_id != client_id)
                    )
                ):
                    errors["oauth.client_secret"] = (
                        "Re-enter or clear the OAuth client secret when changing "
                        "the token URL or client ID."
                    )

                if not errors:
                    preserved_redirect_uri = (
                        existing_settings.oauth.redirect_uri
                        if (
                            existing_settings is not None
                            and existing_settings.oauth is not None
                            and not need_dcr
                            and existing_settings.oauth.client_id == client_id
                            and existing_settings.oauth.token_url == tok_url
                        )
                        else None
                    )
                    stored_oauth = StoredOAuthConfig(
                        authorize_url=auth_url,
                        token_url=tok_url,
                        client_id=client_id,
                        client_secret_env=cs_env,
                        scopes=[s.strip() for s in oa.scopes if s.strip()],
                        resource=(oa.resource or "").strip() or None,
                        registration_url=reg_url,
                        redirect_uri=preserved_redirect_uri,
                    )

        if errors:
            raise _field_error(errors)

        # Perform server-side RFC 7591 dynamic client registration after local checks pass.
        if need_dcr and stored_oauth is not None and dcr_reg_url is not None:
            callback_base = _resolve_callback_base(registry, request)
            assert callback_base is not None
            redirect_uri = f"{callback_base}/v1/connections/mcp-{service_id}/callback"
            allow_internal_dcr = bool(
                parsed_url and parsed_url.hostname and host_is_internal(parsed_url.hostname)
            )
            try:
                registered = await register_oauth_client(
                    dcr_reg_url,
                    redirect_uri=redirect_uri,
                    client_name=f"Omnigent ({title})",
                    scopes=tuple(stored_oauth.scopes),
                    allow_http=allow_http,
                    allow_internal=allow_internal_dcr,
                )
            except ConnectionError as exc:
                raise HTTPException(502, str(exc), headers=_NO_STORE) from None
            stored_oauth = stored_oauth.model_copy(
                update={
                    "client_id": registered.client_id,
                    "client_secret_env": None,
                    "redirect_uri": redirect_uri,
                }
            )
            if registered.client_secret:
                new_oauth_secret = registered.client_secret
            else:
                new_oauth_secret = None
                clear_oauth_after_dcr = True

        # Preserve uneditable access restrictions and apps flag from existing / file seed.
        preserved_allowed_users = (
            existing_effective.allowed_users if existing_effective is not None else None
        )
        preserved_apps_enabled = (
            existing_effective.apps_enabled
            if existing_effective is not None and body.auth == "none"
            else False
        )

        record = StoredMcpService(
            id=service_id,
            title=title,
            description=description,
            url=url,
            auth=body.auth,
            token_env=token_env if body.auth == "env" else None,
            header=header if body.auth in {"env", "api_key"} else "Authorization",
            header_format=(body.header_format if body.auth in {"env", "api_key"} else "bearer"),
            oauth=stored_oauth if body.auth == "oauth" else None,
            allowed_users=preserved_allowed_users,
            tools=cleaned_tools,
            tool_mode=mode,
            policy_generation=secrets.token_hex(16) if body.tool_mode else "",
            default=body.default,
            allow_http=allow_http,
            apps_enabled=preserved_apps_enabled,
            timeout=body.timeout,
        )

        actor_id = await _actor(request)
        excluded = set(existing_effective.excluded_tools if existing_effective else ())
        additions = set(body.exclude_tools)
        restored = set(body.restore_tools)
        if (switching and not body.disable_all) or additions or restored:
            if preserved_allowed_users is not None and actor_id not in preserved_allowed_users:
                raise HTTPException(403, "This service is unavailable for this account")
            if not body.catalog_revision or additions & restored:
                raise _field_error(
                    {"tools": "Refresh the complete tool list before changing selection."}
                )
            try:
                if (
                    existing_settings
                    and not changing_url
                    and (
                        existing_settings.auth == record.auth
                        and not new_api_secret
                        and existing_settings.token_env == record.token_env
                        and existing_settings.header == record.header
                        and existing_settings.header_format == record.header_format
                        and _same_catalog_oauth(existing_settings.oauth, record.oauth)
                    )
                ):
                    discovered = await registry.execute(
                        service_id,
                        actor_id,
                        request.app.state,
                        admin_catalog=True,
                        expected_service=stored_record_to_service(existing_settings),
                    )
                else:
                    if existing_settings:
                        raise _field_error(
                            {"tools": "Save the changed connection before editing its catalog."}
                        )
                    discovered = await registry.test_draft(
                        stored_record_to_service(record),
                        actor_id,
                        request.app.state,
                        explicit_secret=new_api_secret,
                        stored_service_id=None,
                    )
            except ConnectionError as exc:
                raise _field_error({"tools": str(exc)}) from None
            names = [t.name for t in discovered]
            visible = set(names)
            if body.catalog_revision != _catalog_revision(actor_id, url, names) or (
                not (additions | restored) <= visible
            ):
                raise _field_error(
                    {"tools": "Catalog changed. Refresh tools before saving."}, status_code=409
                )
            if switching and mode == "automatic" and existing_effective:
                excluded.update(visible - set(existing_effective.tools))
            if switching and mode == "fixed" and not set(cleaned_tools) <= visible - excluded:
                raise _field_error(
                    {"tools": "Freeze only enabled tools from the current catalog."}
                )
            excluded.update(additions)
            excluded.difference_update(restored)
        record.excluded_tools = sorted(excluded)
        cred_ops: list[CredentialWriteOp] = []
        require_clear_for: list[str] = []
        revoke_user_providers: list[str] = []
        key_provider = f"{ADMIN_KEY_PROVIDER_PREFIX}{service_id}"
        oauth_provider = f"{ADMIN_OAUTH_PROVIDER_PREFIX}{service_id}"
        if body.auth == "api_key":
            if body.clear_secret:
                cred_ops.append(CredentialWriteOp(key_provider, "delete"))
            elif new_api_secret is not None:
                cred_ops.append(
                    CredentialWriteOp(
                        key_provider,
                        "upsert",
                        {"secret": new_api_secret},
                        metadata={"bound_url": url},
                    )
                )
            cred_ops.append(CredentialWriteOp(oauth_provider, "delete"))
            if not body.clear_secret and not (body.oauth and body.oauth.clear_client_secret):
                require_clear_for.append(oauth_provider)
        elif body.auth == "oauth":
            assert stored_oauth is not None
            if (body.oauth and body.oauth.clear_client_secret) or clear_oauth_after_dcr:
                cred_ops.append(CredentialWriteOp(oauth_provider, "delete"))
            elif new_oauth_secret is not None:
                cred_ops.append(
                    CredentialWriteOp(
                        oauth_provider,
                        "upsert",
                        {"client_secret": new_oauth_secret},
                        metadata={
                            "bound_token_url": stored_oauth.token_url,
                            "bound_client_id": stored_oauth.client_id,
                        },
                    )
                )
            cred_ops.append(CredentialWriteOp(key_provider, "delete"))
            if not body.clear_secret:
                require_clear_for.append(key_provider)
        else:
            cred_ops.append(CredentialWriteOp(key_provider, "delete"))
            cred_ops.append(CredentialWriteOp(oauth_provider, "delete"))
            if not body.clear_secret:
                require_clear_for.append(key_provider)
                if not (body.oauth and body.oauth.clear_client_secret):
                    require_clear_for.append(oauth_provider)

        # Revoke existing per-user grants whenever an OAuth/bearer service changes
        # destination, OAuth endpoints/client, or auth mode so user tokens can never
        # be redirected to a new endpoint.
        if existing_effective is not None and existing_effective.auth in {"oauth", "bearer"}:
            oauth_binding_changed = (
                existing_effective.auth == "oauth"
                and body.auth == "oauth"
                and existing_effective.oauth is not None
                and stored_oauth is not None
                and (
                    existing_effective.oauth.authorize_url != stored_oauth.authorize_url
                    or existing_effective.oauth.token_url != stored_oauth.token_url
                    or existing_effective.oauth.client_id != stored_oauth.client_id
                    or existing_effective.oauth.resource != stored_oauth.resource
                    or set(existing_effective.oauth.scopes) != set(stored_oauth.scopes)
                )
            )
            if (
                existing_effective.auth != body.auth
                or existing_effective.url != url
                or oauth_binding_changed
            ):
                revoke_user_providers.extend([f"mcp:{service_id}", f"mcp-pending:{service_id}"])

        cipher = registry.store._cipher if registry.store is not None else None
        try:
            await asyncio.to_thread(
                lambda: registry.service_store.upsert_with_credentials(  # type: ignore[union-attr]
                    record,
                    actor=actor_id,
                    require_admin=_require_admin_in_store(),
                    credential_ops=cred_ops,
                    cipher=cipher,
                    if_absent=body.if_absent,
                    expected_revision=revision,
                    file_service_ids=registry.file_service_ids(),
                    max_services=MAX_MCP_REGISTRY_SERVICES,
                    require_explicit_clear_for=require_clear_for,
                    revoke_user_providers=revoke_user_providers,
                )
            )
        except CredentialClearRequiredError as exc:
            raise _field_error({"auth": str(exc)}, status_code=422) from None
        except ServiceConflictError as exc:
            raise _field_error({"id": str(exc)}, status_code=409) from None
        except ServiceCapacityError as exc:
            raise _field_error({"id": str(exc)}, status_code=422) from None
        except SecretTooLargeError as exc:
            raise _field_error({"secret": str(exc)}, status_code=400) from None
        except ValueError as exc:
            raise _field_error({"id": str(exc)}) from None

        await asyncio.to_thread(registry.reload_from_store)
        registry.subscribers.changed(getattr(request.app.state, "runner_router", None), service_id)
        snap = registry.snapshot()
        entry = snap.services[service_id]
        return {
            "service": await asyncio.to_thread(_serialize_admin_service, registry, entry, snap),
            "capabilities": _capabilities_payload(registry, request),
        }

    @router.patch(
        "/mcp-registry/admin/services/{service_id}/default",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def set_admin_service_default(
        service_id: str, request: Request, body: AdminMcpServiceDefaultInput
    ) -> dict[str, Any]:
        if registry.service_store is None:
            raise HTTPException(
                503, "MCP service storage is not enabled on this server", headers=_NO_STORE
            )
        actor_id = await _actor(request)
        updated = await asyncio.to_thread(
            lambda: registry.service_store.set_default(  # type: ignore[union-attr]
                service_id,
                bool(body.default),
                actor=actor_id,
                require_admin=_require_admin_in_store(),
            )
        )
        if updated is None:
            if registry.file_service(service_id) is not None:
                raise HTTPException(
                    409,
                    f"MCP service {service_id!r} is defined in the server file; "
                    "take it over first to manage it in Settings.",
                    headers=_NO_STORE,
                )
            raise HTTPException(404, f"MCP service {service_id!r} not found", headers=_NO_STORE)

        await asyncio.to_thread(registry.reload_from_store)
        snap = registry.snapshot()
        entry = snap.services[service_id]
        return {
            "service": await asyncio.to_thread(_serialize_admin_service, registry, entry, snap),
            "capabilities": _capabilities_payload(registry, request),
        }

    @router.delete(
        "/mcp-registry/admin/services/{service_id}",
        dependencies=[Depends(require_trusted_origin)],
    )
    async def delete_admin_service(service_id: str, request: Request) -> dict[str, Any]:
        if registry.service_store is None:
            raise HTTPException(
                503, "MCP service storage is not enabled on this server", headers=_NO_STORE
            )
        actor_id = await _actor(request)
        deleted = await asyncio.to_thread(
            lambda: registry.service_store.delete_with_credentials(  # type: ignore[union-attr]
                service_id,
                actor=actor_id,
                require_admin=_require_admin_in_store(),
                credential_providers=(
                    f"{ADMIN_KEY_PROVIDER_PREFIX}{service_id}",
                    f"{ADMIN_OAUTH_PROVIDER_PREFIX}{service_id}",
                ),
                revoke_user_providers=(f"mcp:{service_id}", f"mcp-pending:{service_id}"),
            )
        )
        if not deleted:
            if registry.file_service(service_id) is not None:
                raise HTTPException(
                    409,
                    f"MCP service {service_id!r} is defined in the server file; "
                    "take it over first to manage it in Settings.",
                    headers=_NO_STORE,
                )
            raise HTTPException(404, f"MCP service {service_id!r} not found", headers=_NO_STORE)

        await asyncio.to_thread(registry.reload_from_store)
        registry.subscribers.changed(getattr(request.app.state, "runner_router", None), service_id)
        reverted = registry.file_service(service_id) is not None
        return {"deleted": True, "reverted_to_file": reverted}

    return router
