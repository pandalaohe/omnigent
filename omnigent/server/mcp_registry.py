"""Administrator-configured MCP services using the shared per-user credential store."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import logging
import math
import os
import re
import secrets
import ssl
import time
from builtins import ExceptionGroup
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, TypeVar, cast
from urllib.parse import urlencode, urlsplit
from weakref import WeakValueDictionary

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from omnigent.entities import ProviderConnection
from omnigent.server.mcp_apps import APP_READ_TIMEOUT, read_tool_app
from omnigent.server.routes.connections_base import ConnectionError, ConnectStart
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError, build_secret_cipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

_logger = logging.getLogger(__name__)


@functools.cache
def _bundled_tls_context(trust_env: bool) -> ssl.SSLContext:
    """The bundled CA store changes only with the package, so one context serves every client."""
    return httpx.create_ssl_context(trust_env=trust_env)


async def _tls_context(trust_env: bool) -> ssl.SSLContext:
    """A verifying context; an operator CA override is reread per client, off the event loop."""
    if trust_env and (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")):
        return await asyncio.to_thread(httpx.create_ssl_context, trust_env=True)
    return _bundled_tls_context(trust_env)


_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_BEARER_VALUE = re.compile(r"[!-~]{16,}")
_ENV_REQUEST = ContextVar("mcp_env_request", default=False)
_Model = TypeVar("_Model", bound=BaseModel)


@contextmanager
def _suppress_credential_transport_logs() -> Iterator[None]:
    # The SDK and HTTP stack can log unredacted bodies, headers and exceptions.
    loggers = tuple(
        logging.getLogger(name)
        for name in (
            None,  # mcp.shared.session logs directly to the root logger
            "client",  # mcp.client.session
            "mcp.client.streamable_http",
            "httpx",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.proxy",
            "httpcore.socks",
        )
    )

    def quiet(_record: logging.LogRecord) -> bool:
        return not _ENV_REQUEST.get()

    for logger in loggers:
        logger.addFilter(quiet)
    marker = _ENV_REQUEST.set(True)
    try:
        yield
    finally:
        _ENV_REQUEST.reset(marker)
        for logger in loggers:
            logger.removeFilter(quiet)


def _redact_upstream(model: _Model, token: str) -> _Model:
    def redact(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(token, "[redacted]")
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            return {redact(key): redact(item) for key, item in value.items()}
        return value

    # Revalidate so redaction cannot emit a malformed MCP response.
    model_type = cast("type[_Model]", type(model))
    return model_type.model_validate(redact(model.model_dump(mode="json", by_alias=True)))


class McpUpstreamError(ConnectionError):
    """Credential-safe diagnosis of an upstream request failure."""

    def __init__(self, message: str, *, kind: str, status_code: int | None = None) -> None:
        super().__init__(message + " The operation was not retried.")
        self.kind = kind
        self.status_code = status_code


def _upstream_error(exc: Exception) -> McpUpstreamError:
    # MCP's task groups wrap HTTP failures, sometimes alongside closed-stream errors.
    errors = [exc]
    for error in errors:
        if isinstance(error, ExceptionGroup):
            errors.extend(error.exceptions)
    for error in errors:
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            detail = {
                401: "MCP service rejected the credential (HTTP 401). Reconnect the account.",
                403: (
                    "MCP service denied access (HTTP 403). Check the account's scopes, app "
                    "permissions, and organization access; reconnect if the grant changes."
                ),
                429: "MCP service rate limit reached (HTTP 429). Wait before trying again.",
            }.get(
                status,
                f"MCP service returned HTTP {status}. "
                "Check service configuration and availability.",
            )
            return McpUpstreamError(detail, kind="http", status_code=status)
    if any(isinstance(error, (TimeoutError, httpx.TimeoutException)) for error in errors):
        return McpUpstreamError("MCP request timed out; completion is unknown.", kind="timeout")
    if any(isinstance(error, httpx.RequestError) for error in errors):
        return McpUpstreamError(
            "MCP transport failed; completion is unknown. Check service connectivity.",
            kind="transport",
        )
    return McpUpstreamError(
        "MCP request failed. Ask the server operator to check diagnostics.", kind="unexpected"
    )


class OAuthConfig(BaseModel):
    """Explicit OAuth configuration for an approved MCP resource."""

    model_config = ConfigDict(extra="forbid")
    authorize_url: str
    token_url: str
    client_id: str
    client_secret_env: str | None = None
    scopes: list[str] = Field(default_factory=list)
    resource: str | None = None


class McpService(BaseModel):
    """A catalog entry. Only the server operator can choose upstream destinations."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str
    description: str = ""
    url: str
    auth: Literal["none", "bearer", "oauth", "github", "databricks", "env"] = "bearer"
    oauth: OAuthConfig | None = None
    token_env: str | None = Field(default=None, repr=False)
    header: str = Field(
        default="Authorization", pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$", repr=False
    )
    allowed_users: list[str] | None = None
    tools: list[str] = Field(min_length=1)
    allow_http: bool = False
    apps_enabled: bool = False
    timeout: int = Field(default=60, ge=1, le=300)

    @model_validator(mode="after")
    def validate_service(self) -> McpService:
        if "__" in self.id:
            raise ValueError("MCP service ids cannot contain the tool namespace separator '__'")
        if (self.auth == "oauth") != (self.oauth is not None):
            raise ValueError("oauth configuration is required only for auth=oauth")
        if self.auth != "env" and (self.token_env is not None or self.header != "Authorization"):
            raise ValueError("token_env and header are only supported for auth=env")
        if self.apps_enabled and self.auth != "none":
            raise ValueError("The MCP Apps pilot requires auth=none")
        urls = [self.url]
        if self.oauth:
            urls += [self.oauth.authorize_url, self.oauth.token_url]
        for url in urls:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ({"http", "https"} if self.allow_http else {"https"})
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError(
                    "MCP/OAuth URLs require HTTPS (allow_http is for local development)"
                )
        return self

    def permits(self, user_id: str) -> bool:
        return self.allowed_users is None or user_id in self.allowed_users


class McpRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_url: str | None = None
    services: list[McpService]
    default_services: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_catalog(self) -> McpRegistryConfig:
        service_ids = {s.id for s in self.services}
        if len(service_ids) != len(self.services):
            raise ValueError("MCP service ids must be unique")
        unknown_defaults = set(self.default_services) - service_ids
        if unknown_defaults:
            raise ValueError(
                f"Unknown default MCP services: {', '.join(sorted(unknown_defaults))}"
            )
        from omnigent.mcp_selection import FACTORY_MCP_SERVICE

        if any(s.id == FACTORY_MCP_SERVICE for s in self.services):
            raise ValueError(f"MCP service id {FACTORY_MCP_SERVICE!r} is reserved")
        if any(s.oauth for s in self.services) and not self.public_url:
            raise ValueError("public_url is required for OAuth callbacks")
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
            ):
                raise ValueError("public_url must be an HTTPS base URL (HTTP only on localhost)")
        return self

    @classmethod
    def from_env(cls) -> McpRegistryConfig | None:
        path = os.environ.get("OMNIGENT_MCP_REGISTRY")
        return cls.model_validate(yaml.safe_load(Path(path).read_text())) if path else None


class McpConnectionStore:
    """Typed facade sharing the existing encrypted connections table."""

    def __init__(self, store: CredentialStore, service_id: str) -> None:
        self._store = store
        self.provider = f"mcp:{service_id}"

    def get(self, user_id: str, *, with_tokens: bool = False) -> ProviderConnection | None:
        return self._store.get(user_id, self.provider, with_secret=with_tokens)

    def delete(self, user_id: str) -> bool:
        return self._store.delete(user_id, self.provider)


class McpRegistry:
    """Resolve credentials and execute approved catalog tools on the server."""

    def __init__(self, config: McpRegistryConfig, store: CredentialStore | None) -> None:
        self.config = config
        self.services = {service.id: service for service in config.services}
        self.store = store
        self._locks: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        if any(s.auth in {"oauth", "bearer"} for s in config.services) and store is None:
            raise ValueError("MCP account connections require the existing KMS or Vault cipher")
        self.state_secret = os.environ.get("OMNIGENT_MCP_OAUTH_STATE_SECRET", "")
        if any(s.oauth for s in config.services) and len(self.state_secret) < 32:
            raise ValueError(
                "Set OMNIGENT_MCP_OAUTH_STATE_SECRET to at least 32 random characters"
            )
        self._env_tokens: dict[str, SecretStr] = {}
        for service in config.services:
            if service.auth != "env":
                continue
            name = service.token_env
            valid_name = name if name and _ENV_NAME.fullmatch(name) else None
            value = os.environ.get(valid_name, "") if valid_name else ""
            if _BEARER_VALUE.fullmatch(value) and any(char.isalpha() for char in value):
                self._env_tokens[service.id] = SecretStr(value)
            else:
                _logger.warning(
                    "Registry MCP service unavailable service=%s token_env=%s",
                    service.id,
                    valid_name or "<missing or invalid>",
                )

    def is_available(self, service: McpService) -> bool:
        return service.auth != "env" or service.id in self._env_tokens

    def service(self, service_id: str, user_id: str) -> McpService:
        service = self.services.get(service_id)
        if service is None or not service.permits(user_id) or not self.is_available(service):
            raise ConnectionError("MCP service is unavailable for this user")
        return service

    def connected(self, service: McpService, user_id: str, app_state: Any) -> bool:
        """Whether *user_id* has the account *service* needs; blocking store read."""
        if service.auth == "env":
            return self.is_available(service)
        if service.auth in {"github", "databricks"}:
            store = getattr(app_state, f"{service.auth}_store", None)
            return store is not None and store.get(user_id) is not None
        if service.auth in {"oauth", "bearer"}:
            return (
                self.store is not None and self.store.get(user_id, f"mcp:{service.id}") is not None
            )
        return service.auth == "none"

    async def token(self, service: McpService, user_id: str, app_state: Any) -> str | None:
        if service.auth == "none":
            return None
        if service.auth in {"github", "databricks"}:
            from omnigent.server.connections_registry import connection_providers

            provider = next(p for p in connection_providers() if p.name == service.auth)
            store = getattr(app_state, f"{provider.name}_store", None)
            client = getattr(app_state, f"{provider.name}_client", None)
            if store is None or provider.credential_resolver is None:
                raise ConnectionError(f"Connect {provider.name} in Sandbox Integrations")
            payload = await provider.credential_resolver(user_id, store=store, client=client)
            if not payload or not isinstance(payload.get("token"), str):
                raise ConnectionError(f"Reconnect {provider.name} in Sandbox Integrations")
            return payload["token"]
        from omnigent.db.db_models import current_workspace_id

        assert self.store is not None
        key = (current_workspace_id(), user_id, service.id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            conn = await asyncio.to_thread(
                self.store.get, user_id, f"mcp:{service.id}", with_secret=True
            )
            if conn is None or not conn.secret or not conn.secret.get("access_token"):
                raise ConnectionError("Connect this MCP account in Settings > MCP")
            expiry = conn.metadata.get("expires_at")
            if service.oauth and expiry is not None and float(expiry) <= time.time() + 30:
                refresh = conn.secret.get("refresh_token")
                if not refresh:
                    raise ConnectionError("Reconnect this MCP account in Settings > MCP")
                tokens = await self.exchange(
                    service, {"grant_type": "refresh_token", "refresh_token": refresh}
                )
                if tokens.get("refresh_token") is None:
                    tokens["refresh_token"] = refresh
                try:
                    updated = await asyncio.to_thread(
                        self.store.update_secret,
                        user_id,
                        f"mcp:{service.id}",
                        secret=tokens,
                        metadata=self.metadata(tokens),
                    )
                except SecretTooLargeError as exc:
                    raise ConnectionError(str(exc)) from None
                if not updated:
                    raise ConnectionError("MCP account disconnected")
                return str(tokens["access_token"])
            return str(conn.secret["access_token"])

    @staticmethod
    def metadata(tokens: dict[str, Any]) -> dict[str, Any]:
        expiry = tokens.get("expires_in")
        if expiry is None:
            return {"expires_at": None}
        try:
            seconds = float(expiry)
            if isinstance(expiry, bool) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ConnectionError("MCP provider returned an invalid token expiry") from None
        return {"expires_at": time.time() + seconds}

    async def exchange(self, service: McpService, data: dict[str, Any]) -> dict[str, Any]:
        oauth = service.oauth
        assert oauth is not None
        data = {**data, "client_id": oauth.client_id}
        if oauth.client_secret_env:
            secret = os.environ.get(oauth.client_secret_env)
            if not secret:
                raise ConnectionError("MCP OAuth client secret is not configured")
            data["client_secret"] = secret
        if oauth.resource:
            data["resource"] = oauth.resource
        try:
            async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
                response = await client.post(
                    oauth.token_url, data=data, headers={"Accept": "application/json"}
                )
        except httpx.RequestError:
            raise ConnectionError(
                "MCP authorization could not reach the provider; try again"
            ) from None
        if response.status_code != 200:
            raise ConnectionError("MCP authorization failed; reconnect the account")
        try:
            tokens = response.json()
        except ValueError:
            raise ConnectionError("MCP provider returned an invalid token response") from None
        if not isinstance(tokens, dict):
            raise ConnectionError("MCP provider returned an invalid token response")
        access_token = tokens.get("access_token")
        token_type = tokens.get("token_type", "Bearer")
        refresh_token = tokens.get("refresh_token")
        if (
            not isinstance(access_token, str)
            or not access_token
            or any(c.isspace() for c in access_token)
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or (
                refresh_token is not None
                and (not isinstance(refresh_token, str) or not refresh_token)
            )
        ):
            raise ConnectionError("MCP provider did not return a valid bearer grant")
        self.metadata(tokens)
        return tokens

    async def execute(
        self,
        service_id: str,
        user_id: str,
        app_state: Any,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        with_app: bool = False,
    ) -> Any:
        service = self.service(service_id, user_id)
        if tool is not None and tool not in service.tools:
            raise ConnectionError("Tool is not allowed by the MCP registry")
        env_credential = self._env_tokens.get(service.id)
        env_token = env_credential.get_secret_value() if env_credential is not None else None
        token = env_token or await self.token(service, user_id, app_state)
        headers = {service.header: f"Bearer {token}"} if token else {}
        log_scope = _suppress_credential_transport_logs() if env_token else nullcontext()
        # The MCP SDK follows same-origin redirects using its client's redirect budget.
        redirect_options: dict[str, Any] = {"max_redirects": 0} if env_token else {}
        trust_env = not (env_token and urlsplit(service.url).scheme == "http")
        clock = asyncio.get_running_loop().time
        deadline = clock() + service.timeout
        completed_app_call: CallToolResult | None = None
        try:
            tls = await _tls_context(trust_env)
            with log_scope:
                async with (
                    asyncio.timeout_at(deadline),
                    httpx.AsyncClient(
                        headers=headers,
                        follow_redirects=False,
                        timeout=service.timeout,
                        verify=tls,
                        trust_env=trust_env,
                        **redirect_options,
                    ) as client,
                    streamable_http_client(service.url, http_client=client) as (
                        read,
                        write,
                        _,
                    ),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    if tool is not None:
                        result = await session.call_tool(tool, arguments or {})
                        safe_result = _redact_upstream(result, env_token) if env_token else result
                        if with_app:
                            completed_app_call = safe_result
                            html = (
                                await read_tool_app(session, tool)
                                if service.apps_enabled
                                and token is None
                                and not result.isError
                                and deadline - clock() > APP_READ_TIMEOUT
                                else None
                            )
                            return safe_result, html
                        return safe_result
                    tools = []
                    cursor = None
                    for _ in range(100):
                        result = await session.list_tools(cursor=cursor)
                        tools.extend(t for t in result.tools if t.name in service.tools)
                        cursor = result.nextCursor
                        if not cursor:
                            return (
                                [_redact_upstream(tool, env_token) for tool in tools]
                                if env_token
                                else tools
                            )
                    raise ConnectionError("MCP tool catalog exceeded the pagination limit")
        except Exception as exc:
            if completed_app_call is not None:
                return completed_app_call, None
            if isinstance(exc, ConnectionError):
                raise
            failure = _upstream_error(exc)
            _logger.warning(
                "Registry MCP request failed service=%s tool=%s failure=%s http_status=%s",
                service.id,
                tool or "tools/list",
                failure.kind,
                failure.status_code,
            )
            raise failure from None


def build_mcp_registry_from_env(db_uri: str) -> McpRegistry | None:
    """Build the configured catalog, requiring a cipher for token-backed services."""
    config = McpRegistryConfig.from_env()
    if config is None:
        return None
    cipher = (
        build_secret_cipher()
        if any(service.auth in {"oauth", "bearer"} for service in config.services)
        else None
    )
    return McpRegistry(config, CredentialStore(db_uri, cipher) if cipher else None)


class McpOAuthHooks:
    """Reuse the existing user-bound OAuth connect/callback/disconnect routes."""

    def __init__(self, registry: McpRegistry, service: McpService) -> None:
        assert registry.store is not None
        self.registry = registry
        self.service = service
        self.provider = f"mcp-{service.id}"
        self.store = McpConnectionStore(registry.store, service.id)

    def signing_key(self) -> str:
        return self.registry.state_secret

    def status_fields(self, connection: ProviderConnection | None) -> dict[str, Any]:  # noqa: ARG002
        return {}

    def begin(self, request: Any, build_state: Any) -> ConnectStart:
        oauth = self.service.oauth
        assert oauth is not None
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes._auth_helpers import require_user

        user_id = require_user(request, request.app.state.mcp_registry_auth) or RESERVED_USER_LOCAL
        self.registry.service(self.service.id, user_id)
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        assert self.registry.store is not None
        try:
            self.registry.store.upsert(
                user_id,
                f"mcp-pending:{self.service.id}",
                secret={"verifier": verifier, "nonce": nonce},
                metadata={},
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        params = {
            "client_id": oauth.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri(),
            "scope": " ".join(oauth.scopes),
            "state": build_state({"nonce": nonce, "service": self.service.id}),
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode(),
            "code_challenge_method": "S256",
        }
        if oauth.resource:
            params["resource"] = oauth.resource
        separator = "&" if "?" in oauth.authorize_url else "?"
        return ConnectStart(authorize_url=oauth.authorize_url + separator + urlencode(params))

    def redirect_uri(self) -> str:
        base = str(self.registry.config.public_url).rstrip("/")
        return f"{base}/v1/connections/{self.provider}/callback"

    async def complete(self, user_id: str, code: str, claims: dict[str, Any]) -> None:
        self.registry.service(self.service.id, user_id)
        store = self.registry.store
        assert store is not None
        pending = await asyncio.to_thread(
            store.get, user_id, f"mcp-pending:{self.service.id}", with_secret=True
        )
        if (
            not pending
            or not pending.secret
            or claims.get("service") != self.service.id
            or not secrets.compare_digest(
                str(pending.secret.get("nonce", "")), str(claims.get("nonce", ""))
            )
        ):
            raise ConnectionError("MCP authorization expired; try connecting again")
        await asyncio.to_thread(store.delete, user_id, f"mcp-pending:{self.service.id}")
        tokens = await self.registry.exchange(
            self.service,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri(),
                "code_verifier": pending.secret["verifier"],
            },
        )
        try:
            await asyncio.to_thread(
                store.upsert,
                user_id,
                f"mcp:{self.service.id}",
                secret=tokens,
                metadata=self.registry.metadata(tokens),
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
