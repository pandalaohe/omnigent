"""Administrator-configured MCP services using the shared per-user credential store."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import logging
import math
import os
import re
import secrets
import ssl
import threading
import time
from builtins import ExceptionGroup
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeVar, cast, get_origin
from urllib.parse import urlencode, urlsplit

import httpx
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool, ToolListChangedNotification
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from omnigent.entities import ProviderConnection
from omnigent.server.mcp_apps import APP_READ_TIMEOUT, read_tool_app
from omnigent.server.mcp_catalog_refresh import CatalogSubscribers
from omnigent.server.routes.connections_base import ConnectionError, ConnectStart
from omnigent.stores.credential_store.local_cipher import (
    LocalSecretCipher,
    load_or_generate_secret_file,
)
from omnigent.stores.credential_store.secret_cipher import (
    KmsSecretCipher,
    SecretCipher,
    SecretTooLargeError,
    build_secret_cipher,
)
from omnigent.stores.credential_store.sqlalchemy_store import (
    CredentialRevisionConflict,
    CredentialStore,
)
from omnigent.stores.mcp_service_store import (
    McpServiceStore,
    StoredMcpService,
    StoredOAuthConfig,
    mcp_service_revision,
)
from omnigent.stores.proactive_agent_settings_store import WORKSPACE_SETTINGS_USER

_logger = logging.getLogger(__name__)
_DEFAULT_BUILD_SECRET_CIPHER = build_secret_cipher
_RENEWAL_TIMEOUT = 30.0

#: Filename persisted inside the server's data directory alongside
#: ``accounts-cookie-secret`` when ``OMNIGENT_MCP_OAUTH_STATE_SECRET`` is unset.
MCP_OAUTH_STATE_SECRET_FILENAME = "mcp-oauth-state-secret"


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
_ADMIN_ENV_NAME = re.compile(r"^OMNIGENT_MCP_[A-Z0-9_]{1,51}$")
#: Server control variables under ``OMNIGENT_MCP_*`` that must NEVER be exposed
#: as MCP service credentials in Settings, drafts, or OAuth exchange.
_RESERVED_MCP_ENV_NAMES = frozenset(
    {
        "OMNIGENT_MCP_OAUTH_STATE_SECRET",
        "OMNIGENT_MCP_REGISTRY",
        "OMNIGENT_MCP_ENV_FILE",
    }
)
_BEARER_VALUE = re.compile(r"[!-~]{16,}")
_ENV_REQUEST = ContextVar("mcp_env_request", default=False)
_Model = TypeVar("_Model", bound=BaseModel)

#: CredentialStore provider prefixes for server-wide Settings-managed secrets.
#: Kept under ``WORKSPACE_SETTINGS_USER`` and sized <= 54 chars (column max 64).
ADMIN_KEY_PROVIDER_PREFIX = "mcp-svc-key:"
ADMIN_OAUTH_PROVIDER_PREFIX = "mcp-svc-oauth:"

#: Optional path to an env file re-read for ``OMNIGENT_MCP_*`` tokens without restart.
MCP_ENV_FILE_VAR = "OMNIGENT_MCP_ENV_FILE"


def is_allowed_admin_mcp_env_name(name: str | None) -> bool:
    """Whether *name* is an operator-designated ``OMNIGENT_MCP_*`` credential var."""
    return bool(name and _ADMIN_ENV_NAME.fullmatch(name) and name not in _RESERVED_MCP_ENV_NAMES)


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple ``KEY=VALUE`` lines from an optional operator env file."""
    result: dict[str, str] = {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return result
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if _ENV_NAME.fullmatch(key):
            result[key] = val
    return result


def read_mcp_env_values() -> dict[str, str]:
    """Return process env overlaid with ``OMNIGENT_MCP_ENV_FILE`` when configured."""
    values = dict(os.environ)
    env_file = os.environ.get(MCP_ENV_FILE_VAR, "").strip()
    if env_file:
        values.update(_parse_env_file(Path(env_file)))
    return values


def _valid_env_token(value: str) -> bool:
    return bool(_BEARER_VALUE.fullmatch(value) and any(char.isalpha() for char in value))


def list_available_mcp_env_names() -> list[str]:
    """Sorted operator-designated ``OMNIGENT_MCP_*`` env names with valid token values.

    Server control vars (e.g. ``OMNIGENT_MCP_OAUTH_STATE_SECRET``) are excluded.
    Values are checked locally and never returned.
    """
    env_values = read_mcp_env_values()
    return sorted(
        name
        for name, value in env_values.items()
        if is_allowed_admin_mcp_env_name(name) and _valid_env_token(value)
    )


def _valid_public_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return not (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"})
    )


def resolve_server_public_url(explicit: str | None = None) -> str | None:
    """Resolve a valid callback base URL from explicit config or server env."""
    for candidate in (
        explicit,
        os.environ.get("OMNIGENT_PUBLIC_URL"),
        os.environ.get("OMNIGENT_ACCOUNTS_BASE_URL"),
    ):
        cleaned = (candidate or "").strip().rstrip("/")
        if cleaned and _valid_public_url(cleaned):
            return cleaned
    return None


_PROXY_HEADERS = (
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-for",
    "x-real-ip",
    "forwarded",
)


def _direct_loopback_origin(request: Any | None) -> str | None:
    """Return ``http://127.0.0.1:<port><base_path>`` / ``localhost`` when directly accessed.

    Ignores requests carrying any reverse-proxy forwarding header so proxied
    traffic still resolves to the configured public/accounts URL.
    """
    if request is None:
        return None
    headers = getattr(request, "headers", None)
    if headers is not None and any(headers.get(name) for name in _PROXY_HEADERS):
        return None
    url = getattr(request, "url", None)
    if url is None:
        return None
    if getattr(url, "scheme", None) != "http" or getattr(url, "hostname", None) not in {
        "localhost",
        "127.0.0.1",
    }:
        return None
    app = getattr(request, "app", None)
    base_path = getattr(getattr(app, "state", None), "base_path", "") if app is not None else ""
    candidate = f"{url.scheme}://{url.netloc}{base_path}".rstrip("/")
    return candidate if _valid_public_url(candidate) else None


def resolve_oauth_callback_base(
    registry: McpRegistry,
    request: Any | None = None,
    *,
    allow_direct_https: bool = False,
) -> str | None:
    """Resolve the OAuth callback origin for *request*.

    Precedence:
    1. Explicit MCP public URL (``registry.config.public_url`` or ``OMNIGENT_PUBLIC_URL``).
    2. Direct loopback request origin (``http://127.0.0.1:<port>`` or ``localhost``,
       e.g. an admin connecting over an SSH tunnel), even if ``OMNIGENT_ACCOUNTS_BASE_URL``
       points at a separate public host, so session cookies and loopback callbacks match.
    3. ``OMNIGENT_ACCOUNTS_BASE_URL``.
    4. Direct ``https`` request origin when *allow_direct_https* is enabled.
    """
    for explicit in (registry.config.public_url, os.environ.get("OMNIGENT_PUBLIC_URL")):
        cleaned = (explicit or "").strip().rstrip("/")
        if cleaned and _valid_public_url(cleaned):
            return cleaned
    loopback = _direct_loopback_origin(request)
    if loopback:
        return loopback
    accounts_base = (os.environ.get("OMNIGENT_ACCOUNTS_BASE_URL") or "").strip().rstrip("/")
    if accounts_base and _valid_public_url(accounts_base):
        return accounts_base
    if allow_direct_https and request is not None:
        url = getattr(request, "url", None)
        if url is not None and getattr(url, "scheme", None) == "https":
            app = getattr(request, "app", None)
            base_path = (
                getattr(getattr(app, "state", None), "base_path", "") if app is not None else ""
            )
            candidate = f"{url.scheme}://{url.netloc}{base_path}".rstrip("/")
            if _valid_public_url(candidate):
                return candidate
    return None


def _validate_oauth_state_secret(raw: str) -> str:
    if not raw or any(ch.isspace() for ch in raw) or not raw.isascii():
        raise ValueError("must be single-line ASCII without whitespace")
    if len(raw) < 32:
        raise ValueError("must be at least 32 characters")
    return raw


def load_or_generate_mcp_oauth_state_secret(data_dir: str | os.PathLike[str]) -> str:
    """Return the MCP OAuth state signing secret from *data_dir*, generating once."""
    path = Path(data_dir) / MCP_OAUTH_STATE_SECRET_FILENAME
    return load_or_generate_secret_file(
        path,
        generator=lambda: secrets.token_urlsafe(48),
        validator=_validate_oauth_state_secret,
        label="MCP OAuth state secret",
        env_hint="OMNIGENT_MCP_OAUTH_STATE_SECRET",
    )


def cipher_backend_name(cipher: SecretCipher | None) -> str | None:
    """Human/machine backend label for capabilities reporting."""
    if cipher is None:
        return None
    if isinstance(cipher, LocalSecretCipher):
        return "local"
    if isinstance(cipher, KmsSecretCipher):
        return "kms"
    if type(cipher).__name__ == "VaultSecretCipher":
        return "vault"
    return "custom"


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
    def redact(value: Any, source: Any = None) -> Any:
        if isinstance(value, str):
            return value.replace(token, "[redacted]")
        if isinstance(value, list):
            if isinstance(source, list):
                return [
                    redact(item, original) for item, original in zip(value, source, strict=True)
                ]
            return [redact(item) for item in value]
        if isinstance(value, dict) and isinstance(source, BaseModel):
            # Preserve protocol keys and discriminators, even if a short provider
            # credential overlaps them. Extra keys and free-form objects are data.
            fields = type(source).model_fields
            cleaned = {}
            for key, item in value.items():
                field = fields.get(key)
                if field is None:
                    cleaned[redact(key)] = redact(item)
                elif get_origin(field.annotation) is Literal:
                    cleaned[key] = item
                else:
                    cleaned[key] = redact(item, getattr(source, key))
            return cleaned
        if isinstance(value, dict):
            return {redact(key): redact(item) for key, item in value.items()}
        return value

    # Revalidate so redaction cannot emit a malformed MCP response.
    model_type = cast("type[_Model]", type(model))
    return model_type.model_validate(redact(model.model_dump(mode="json", by_alias=True), model))


class _RefusedGrant(ConnectionError):
    """The issuer explicitly rejected a refresh grant."""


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
    registration_url: str | None = None
    redirect_uri: str | None = None

    def consent_binding(self, destination: str) -> str:
        """Keep consent tied to the selected resource and scopes across edits."""
        identity = (
            destination,
            self.authorize_url,
            self.token_url,
            self.client_id,
            self.resource,
            sorted(set(self.scopes)),
        )
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class McpService(BaseModel):
    """A catalog entry. Only the server operator can choose upstream destinations."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    title: str
    description: str = ""
    url: str
    auth: Literal["none", "bearer", "oauth", "github", "databricks", "env", "api_key"] = "bearer"
    oauth: OAuthConfig | None = None
    token_env: str | None = Field(default=None, repr=False)
    header: str = Field(
        default="Authorization", pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$", repr=False
    )
    header_format: Literal["bearer", "raw"] = "bearer"
    allowed_users: list[str] | None = None
    tools: list[str] = Field(default_factory=list)
    tool_mode: Literal["automatic", "fixed"] | None = None
    excluded_tools: frozenset[str] = Field(default_factory=frozenset, repr=False, exclude=True)
    policy_generation: str = Field(default="", repr=False, exclude=True)
    revision: str | None = None
    allow_http: bool = False
    apps_enabled: bool = False
    timeout: int = Field(default=60, ge=1, le=300)

    @model_validator(mode="after")
    def validate_service(self) -> McpService:
        if "__" in self.id:
            raise ValueError("MCP service ids cannot contain the tool namespace separator '__'")
        if self.auth != "oauth" and not self.tools and self.tool_mode is None:
            raise ValueError("tools must contain at least one tool name")
        if self.tool_mode == "automatic" and self.tools:
            raise ValueError("Automatic selection cannot include a fixed list")
        if (self.auth == "oauth") != (self.oauth is not None):
            raise ValueError("oauth configuration is required only for auth=oauth")
        if self.auth != "env" and self.token_env is not None:
            raise ValueError("token_env is only supported for auth=env")
        if self.auth not in {"env", "api_key"} and (
            self.header != "Authorization" or self.header_format != "bearer"
        ):
            raise ValueError("header and header_format are only supported for auth=env or api_key")
        if self.apps_enabled and self.auth != "none":
            raise ValueError("The MCP Apps pilot requires auth=none")
        urls = [self.url]
        if self.oauth:
            urls += [self.oauth.authorize_url, self.oauth.token_url]
            if self.oauth.registration_url:
                urls.append(self.oauth.registration_url)
        for url in urls:
            try:
                parsed = urlsplit(url)
            except ValueError:
                raise ValueError(
                    "MCP/OAuth URLs require HTTPS (allow_http is for local development)"
                ) from None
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

    def permits_tool(self, name: str) -> bool:
        """Automatic candidates also require live discovery at the execution boundary."""
        if self.tool_mode == "automatic":
            return bool(name) and name not in self.excluded_tools
        return name in self.tools

    def filter_tools(self, tools: list[Tool], selected: list[str] | None = None) -> list[Tool]:
        selected_names = set(selected) if selected is not None else None
        fixed = set(self.tools) if self.tool_mode != "automatic" else None
        return [
            tool
            for tool in tools
            if (tool.name in fixed if fixed is not None else self.permits_tool(tool.name))
            and (selected_names is None or tool.name in selected_names)
        ]


def stored_record_to_service(record: StoredMcpService) -> McpService:
    """Convert a persisted Settings service record into a validated :class:`McpService`."""
    oauth = (
        OAuthConfig(
            authorize_url=record.oauth.authorize_url,
            token_url=record.oauth.token_url,
            client_id=record.oauth.client_id,
            client_secret_env=record.oauth.client_secret_env,
            scopes=list(record.oauth.scopes),
            resource=record.oauth.resource,
            registration_url=record.oauth.registration_url,
            redirect_uri=record.oauth.redirect_uri,
        )
        if record.oauth is not None
        else None
    )
    return McpService(
        id=record.id,
        title=record.title,
        description=record.description,
        url=record.url,
        auth=record.auth,
        oauth=oauth,
        token_env=record.token_env,
        header=record.header,
        header_format=record.header_format,
        allowed_users=list(record.allowed_users) if record.allowed_users is not None else None,
        tools=list(record.tools),
        tool_mode=record.tool_mode,
        excluded_tools=frozenset(record.excluded_tools),
        policy_generation=record.policy_generation,
        revision=mcp_service_revision(record),
        allow_http=record.allow_http,
        apps_enabled=record.apps_enabled,
        timeout=record.timeout,
    )


def service_to_stored_record(service: McpService, *, default: bool) -> StoredMcpService:
    """Convert an in-memory :class:`McpService` (e.g. from yaml) into a Settings record."""
    oauth = (
        StoredOAuthConfig(
            authorize_url=service.oauth.authorize_url,
            token_url=service.oauth.token_url,
            client_id=service.oauth.client_id,
            client_secret_env=service.oauth.client_secret_env,
            scopes=list(service.oauth.scopes),
            resource=service.oauth.resource,
            registration_url=service.oauth.registration_url,
            redirect_uri=service.oauth.redirect_uri,
        )
        if service.oauth is not None
        else None
    )
    return StoredMcpService(
        id=service.id,
        title=service.title,
        description=service.description,
        url=service.url,
        auth=service.auth,
        token_env=service.token_env,
        header=service.header,
        header_format=service.header_format,
        oauth=oauth,
        allowed_users=list(service.allowed_users) if service.allowed_users is not None else None,
        tools=list(service.tools),
        tool_mode=service.tool_mode or "fixed",
        excluded_tools=sorted(service.excluded_tools),
        policy_generation=service.policy_generation,
        default=default,
        allow_http=service.allow_http,
        apps_enabled=service.apps_enabled,
        timeout=service.timeout,
    )


class McpRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_url: str | None = None
    services: list[McpService]
    default_services: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_catalog(self) -> McpRegistryConfig:
        if any(entry.tool_mode is not None or entry.excluded_tools for entry in self.services):
            raise ValueError("File services require an explicit tool list")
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
        if self.public_url and not _valid_public_url(self.public_url):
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
        self.pending_provider = f"mcp-pending:{service_id}"

    def get(self, user_id: str, *, with_tokens: bool = False) -> ProviderConnection | None:
        return self._store.get(user_id, self.provider, with_secret=with_tokens)

    def delete(self, user_id: str) -> bool:
        return self._store.delete(user_id, self.provider, pending_provider=self.pending_provider)


@dataclass(frozen=True)
class CatalogSnapshot:
    """Immutable, coherent view of the live catalog at one committed revision."""

    revision: int
    config: McpRegistryConfig
    services: dict[str, McpService]
    sources: dict[str, Literal["file", "settings"]]
    overrides_file: frozenset[str]
    env_tokens: dict[str, SecretStr]
    api_key_available: frozenset[str]


class _CatalogRead:
    """One MCP connection. Never publish a prefix of a catalog."""

    def __init__(self) -> None:
        self.changed = False

    async def notice(self, message: Any) -> None:
        if isinstance(getattr(message, "root", message), ToolListChangedNotification):
            self.changed = True

    async def read(self, session: ClientSession) -> list[Tool]:
        for _attempt in range(2):
            self.changed = False
            names: dict[str, Tool] = {}
            cursors: set[str] = set()
            cursor = None
            for _page in range(100):
                result = await session.list_tools(cursor=cursor)
                if self.changed:
                    break
                for tool in result.tools:
                    name = tool.name
                    if (
                        not name
                        or name.strip() != name
                        or len(name) > 256
                        or any(ord(char) < 32 for char in name)
                    ):
                        raise ConnectionError("Invalid MCP tool name")
                    if names.setdefault(name, tool) != tool:
                        raise ConnectionError("Conflicting MCP tool definitions")
                    if len(names) > 4096:
                        raise ConnectionError("MCP catalog exceeds 4096 tools")
                cursor = result.nextCursor
                if cursor is None:
                    return list(names.values())
                if not cursor or cursor in cursors:
                    raise ConnectionError("Invalid MCP tool pagination cursor")
                cursors.add(cursor)
            else:
                raise ConnectionError("MCP tool catalog exceeded the pagination limit")
        raise ConnectionError("MCP tools changed during discovery. Refresh and try again.")


class McpRegistry:
    """Resolve credentials and execute approved catalog tools on the server."""

    def __init__(
        self,
        config: McpRegistryConfig,
        store: CredentialStore | None,
        *,
        service_store: McpServiceStore | None = None,
        cipher_backend: str | None = None,
        state_secret: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._file_config = config
        self.service_store = service_store
        self.store = store
        self.cipher_backend = cipher_backend or (
            cipher_backend_name(store._cipher) if store is not None else None
        )
        self._locks: dict[tuple[int, str, str, str, str], asyncio.Task[str]] = {}
        self._listings: dict[tuple[Any, ...], asyncio.Task[list[Tool]]] = {}
        self.subscribers = CatalogSubscribers()
        if (
            any(s.auth in {"oauth", "bearer", "api_key"} for s in config.services)
            and store is None
        ):
            raise ValueError(
                "MCP account connections require the existing KMS or Vault cipher (or local key)"
            )
        self.state_secret = (
            state_secret
            if state_secret is not None
            else os.environ.get("OMNIGENT_MCP_OAUTH_STATE_SECRET", "")
        )
        if any(s.oauth for s in config.services) and len(self.state_secret) < 32:
            raise ValueError(
                "Set OMNIGENT_MCP_OAUTH_STATE_SECRET to at least 32 random characters"
            )
        self._revision = 0
        self._store_fingerprint: tuple[tuple[str, bytes], ...] | None = None
        self._snapshot = CatalogSnapshot(
            revision=0,
            config=config,
            services={},
            sources={},
            overrides_file=frozenset(),
            env_tokens={},
            api_key_available=frozenset(),
        )
        self.config = config
        self.services: dict[str, McpService] = {}
        self._rebuild_catalog_locked([])

    # ── Settings-backed secret helpers ────────────────────────

    def admin_key_secret(self, service_id: str, *, expected_url: str | None = None) -> str | None:
        """Decrypt and return the stored server-wide API key for *service_id*, or ``None``."""
        if self.store is None:
            return None
        try:
            conn = self.store.get(
                WORKSPACE_SETTINGS_USER,
                f"{ADMIN_KEY_PROVIDER_PREFIX}{service_id}",
                with_secret=True,
            )
        except Exception as exc:  # noqa: BLE001 — degrade gracefully on backend outage
            _logger.warning(
                "Credential backend error reading API key for service=%s: %s",
                service_id,
                type(exc).__name__,
            )
            return None
        if conn is None or not conn.secret:
            return None
        if expected_url is not None:
            bound_url = conn.metadata.get("bound_url")
            if isinstance(bound_url, str) and bound_url and bound_url != expected_url:
                return None
        val = conn.secret.get("secret")
        return val if isinstance(val, str) and val else None

    def admin_key_row_exists(self, service_id: str) -> bool:
        """Metadata-only check for whether an encrypted API key row exists (no cipher needed)."""
        provider = f"{ADMIN_KEY_PROVIDER_PREFIX}{service_id}"
        if self.service_store is not None:
            return self.service_store.connection_exists(provider)
        if self.store is None:
            return False
        return self.store.get(WORKSPACE_SETTINGS_USER, provider, with_secret=False) is not None

    def admin_oauth_secret(
        self,
        service_id: str,
        *,
        expected_token_url: str | None = None,
        expected_client_id: str | None = None,
    ) -> str | None:
        """Decrypt and return the stored OAuth client secret for *service_id*, or ``None``."""
        if self.store is None:
            return None
        try:
            conn = self.store.get(
                WORKSPACE_SETTINGS_USER,
                f"{ADMIN_OAUTH_PROVIDER_PREFIX}{service_id}",
                with_secret=True,
            )
        except Exception as exc:  # noqa: BLE001 — degrade gracefully on backend outage
            _logger.warning(
                "Credential backend error reading OAuth secret for service=%s: %s",
                service_id,
                type(exc).__name__,
            )
            return None
        if conn is None or not conn.secret:
            return None
        if expected_token_url is not None:
            bound_tok = conn.metadata.get("bound_token_url")
            if isinstance(bound_tok, str) and bound_tok and bound_tok != expected_token_url:
                return None
        if expected_client_id is not None:
            bound_cid = conn.metadata.get("bound_client_id")
            if isinstance(bound_cid, str) and bound_cid and bound_cid != expected_client_id:
                return None
        val = conn.secret.get("client_secret")
        return val if isinstance(val, str) and val else None

    def admin_oauth_row_exists(self, service_id: str) -> bool:
        """Metadata-only check for whether an encrypted OAuth client secret row exists."""
        provider = f"{ADMIN_OAUTH_PROVIDER_PREFIX}{service_id}"
        if self.service_store is not None:
            return self.service_store.connection_exists(provider)
        if self.store is None:
            return False
        return self.store.get(WORKSPACE_SETTINGS_USER, provider, with_secret=False) is not None

    # ── Live catalog merge / reload ───────────────────────────

    def snapshot(self) -> CatalogSnapshot:
        """Return the current immutable catalog snapshot."""
        return self._snapshot

    def source_of(self, service_id: str) -> Literal["file", "settings"]:
        return self._snapshot.sources.get(service_id, "file")

    def overrides_file(self, service_id: str) -> bool:
        return service_id in self._snapshot.overrides_file

    def file_service(self, service_id: str) -> McpService | None:
        for entry in self._file_config.services:
            if entry.id == service_id:
                return entry
        return None

    def file_service_ids(self) -> frozenset[str]:
        return frozenset(entry.id for entry in self._file_config.services)

    def is_file_default(self, service_id: str) -> bool:
        return service_id in self._file_config.default_services

    def refresh_env_tokens(self) -> None:
        """Re-read ``auth=env`` token values from process env / optional env file."""
        with self._lock:
            snap = self._snapshot
            new_tokens = self._resolve_env_tokens(list(snap.services.values()), snap.sources)
            self._revision += 1
            self._snapshot = CatalogSnapshot(
                revision=self._revision,
                config=snap.config,
                services=snap.services,
                sources=snap.sources,
                overrides_file=snap.overrides_file,
                env_tokens=new_tokens,
                api_key_available=snap.api_key_available,
            )

    def apply_settings_services(self, records: list[StoredMcpService]) -> None:
        """Atomically rebuild and publish the live catalog from file seed + Settings rows."""
        with self._lock:
            self._rebuild_catalog_locked(records)

    def reload_from_store(self) -> None:
        """Read persisted Settings rows and publish a coherent snapshot under one lock."""
        if self.service_store is None:
            return
        with self._lock:
            fp = self.service_store.revision_fingerprint()
            records = self.service_store.list()
            self._rebuild_catalog_locked(records)
            self._store_fingerprint = fp

    def sync_if_changed(self) -> bool:
        """Reload from ``service_store`` if another process modified stored services or keys."""
        if self.service_store is None:
            return False
        fp = self.service_store.revision_fingerprint()
        with self._lock:
            if fp == self._store_fingerprint:
                return False
            records = self.service_store.list()
            self._rebuild_catalog_locked(records)
            self._store_fingerprint = fp
            return True

    def _is_permitted_service_env_name(
        self,
        service: McpService,
        source: Literal["file", "settings"],
    ) -> bool:
        name = service.token_env
        if not name or not _ENV_NAME.fullmatch(name) or name in _RESERVED_MCP_ENV_NAMES:
            return False
        if source == "file" or is_allowed_admin_mcp_env_name(name):
            return True
        # Settings-adopted legacy env names remain valid only while the live file seed
        # still declares the exact same (token_env, url) binding.
        file_entry = self.file_service(service.id)
        return (
            file_entry is not None
            and file_entry.auth == "env"
            and file_entry.token_env == name
            and file_entry.url == service.url
        )

    def _resolve_env_tokens(
        self,
        services: list[McpService],
        sources: dict[str, Literal["file", "settings"]],
    ) -> dict[str, SecretStr]:
        env_values = read_mcp_env_values()
        tokens: dict[str, SecretStr] = {}
        for service in services:
            if service.auth != "env":
                continue
            source = sources.get(service.id, "file")
            if not self._is_permitted_service_env_name(service, source):
                _logger.warning(
                    "Registry MCP service env token rejected service=%s token_env=%s",
                    service.id,
                    service.token_env or "<missing>",
                )
                continue
            assert service.token_env is not None
            value = env_values.get(service.token_env, "")
            if _valid_env_token(value):
                tokens[service.id] = SecretStr(value)
            else:
                _logger.warning(
                    "Registry MCP service unavailable service=%s token_env=%s",
                    service.id,
                    service.token_env,
                )
        return tokens

    def _rebuild_catalog_locked(self, records: list[StoredMcpService]) -> None:
        file_by_id = {entry.id: entry for entry in self._file_config.services}
        merged: dict[str, McpService] = dict(file_by_id)
        sources: dict[str, Literal["file", "settings"]] = dict.fromkeys(file_by_id, "file")
        overrides: set[str] = set()
        defaults: list[str] = list(self._file_config.default_services)
        default_set = set(defaults)

        for record in records:
            try:
                svc = stored_record_to_service(record)
            except ValueError:
                _logger.warning("Disabling invalid stored MCP service id=%s", record.id)
                merged.pop(record.id, None)
                if record.id in default_set:
                    defaults.remove(record.id)
                    default_set.remove(record.id)
                continue
            merged[record.id] = svc
            sources[record.id] = "settings"
            if record.id in file_by_id:
                overrides.add(record.id)
            if record.default:
                if record.id not in default_set:
                    defaults.append(record.id)
                    default_set.add(record.id)
            elif record.id in default_set:
                defaults = [sid for sid in defaults if sid != record.id]
                default_set.discard(record.id)

        ordered_services = list(merged.values())
        public_url = self._file_config.public_url
        new_config = McpRegistryConfig.model_construct(
            public_url=public_url,
            services=ordered_services,
            default_services=defaults,
        )
        new_env_tokens = self._resolve_env_tokens(ordered_services, sources)
        new_api_key_avail: set[str] = set()
        if self.store is not None:
            for svc in ordered_services:
                if (
                    svc.auth == "api_key"
                    and self.admin_key_secret(svc.id, expected_url=svc.url) is not None
                ):
                    new_api_key_avail.add(svc.id)

        self._revision += 1
        snap = CatalogSnapshot(
            revision=self._revision,
            config=new_config,
            services=merged,
            sources=sources,
            overrides_file=frozenset(overrides),
            env_tokens=new_env_tokens,
            api_key_available=frozenset(new_api_key_avail),
        )
        self._snapshot = snap
        self.services = snap.services
        self.config = snap.config

    # ── Availability & status ─────────────────────────────────

    def unavailable_reason(
        self, service: McpService, *, snap: CatalogSnapshot | None = None
    ) -> str | None:
        current = snap or self._snapshot
        if service.auth == "env":
            if service.id not in current.env_tokens:
                name = service.token_env or "<unset>"
                return f"Server token {name} is not set or invalid."
            return None
        if service.auth == "api_key":
            if self.store is None:
                return "Server encryption key is not configured."
            if service.id not in current.api_key_available:
                return "No API key or token is saved for this service."
            return None
        if service.auth == "oauth":
            if self.store is None:
                return "Server encryption key is not configured."
            if len(self.state_secret) < 32:
                return "OMNIGENT_MCP_OAUTH_STATE_SECRET is not configured on the server."
            return None
        if service.auth == "bearer":
            if self.store is None:
                return "Server encryption key is not configured."
            return None
        return None

    def is_available(self, service: McpService, *, snap: CatalogSnapshot | None = None) -> bool:
        return self.unavailable_reason(service, snap=snap) is None

    def service(
        self, service_id: str, user_id: str, *, snap: CatalogSnapshot | None = None
    ) -> McpService:
        current = snap or self._snapshot
        # Support legacy tests that mutate ``registry.services`` directly.
        entry = current.services.get(service_id)
        if entry is None and snap is None:
            entry = self.services.get(service_id)
        if (
            entry is None
            or not entry.permits(user_id)
            or not self.is_available(entry, snap=current)
        ):
            raise ConnectionError("MCP service is unavailable for this user")
        return entry

    @staticmethod
    def _personal_grant_binding_matches(service: McpService, meta: dict[str, Any]) -> bool:
        if not service.oauth and ("consent_binding" in meta or "bound_token_url" in meta):
            return False
        bound_url = meta.get("bound_url")
        if isinstance(bound_url, str) and bound_url and bound_url != service.url:
            return False
        if service.oauth is not None:
            binding = meta.get("consent_binding")
            if binding is not None and binding != service.oauth.consent_binding(service.url):
                return False
            bound_tok = meta.get("bound_token_url")
            bound_cid = meta.get("bound_client_id")
            if isinstance(bound_tok, str) and bound_tok and bound_tok != service.oauth.token_url:
                return False
            if isinstance(bound_cid, str) and bound_cid and bound_cid != service.oauth.client_id:
                return False
        return True

    def oauth_status(self, service: McpService, conn: ProviderConnection | None) -> dict[str, Any]:
        """Project only safe account state. Reading a catalog never renews a grant."""
        if conn is None:
            return {"connected": False}
        meta = conn.metadata
        if not self._personal_grant_binding_matches(service, meta) or meta.get("refresh_refused"):
            return {"connected": False, "oauth_status": "reconnect"}
        expiry = meta.get("expires_at")
        if expiry is not None and (
            not isinstance(expiry, (float, int))
            or isinstance(expiry, bool)
            or not math.isfinite(expiry)
        ):
            return {"connected": False, "oauth_status": "reconnect"}
        renewable = meta.get("refreshable")
        now = time.time()
        if renewable is False:
            state = "reconnect" if expiry is not None and expiry <= now else "non_refreshable"
        elif renewable is True:
            state = "refresh_due" if self._refresh_due(meta, now) else "active"
        else:
            # Grants saved before refreshability was recorded stay usable until first use.
            state = "unknown"
        return {"connected": state != "reconnect", "oauth_status": state, "expires_at": expiry}

    @staticmethod
    def _refresh_due(meta: dict[str, Any], now: float) -> bool:
        expiry = meta.get("expires_at")
        return expiry is not None and now >= expiry - meta.get("refresh_margin", 0)

    def connected(
        self,
        service: McpService,
        user_id: str,
        app_state: Any,
        *,
        snap: CatalogSnapshot | None = None,
    ) -> bool:
        """Whether *user_id* has the account *service* needs; blocking store read."""
        if service.auth in {"env", "api_key"}:
            return self.is_available(service, snap=snap)
        if service.auth in {"github", "databricks"}:
            store = getattr(app_state, f"{service.auth}_store", None)
            return store is not None and store.get(user_id) is not None
        if service.auth in {"oauth", "bearer"}:
            if not self.is_available(service, snap=snap) or self.store is None:
                return False
            conn = self.store.get(user_id, f"mcp:{service.id}")
            if service.oauth:
                return bool(self.oauth_status(service, conn)["connected"])
            return conn is not None and self._personal_grant_binding_matches(
                service, conn.metadata
            )
        return service.auth == "none"

    async def token(self, service: McpService, user_id: str, app_state: Any) -> str | None:
        if service.auth == "none":
            return None
        if service.auth == "api_key":
            secret = await asyncio.to_thread(
                self.admin_key_secret, service.id, expected_url=service.url
            )
            if not secret:
                raise ConnectionError("MCP service API key is not configured")
            return secret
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
        provider = f"mcp:{service.id}"
        conn = await asyncio.to_thread(self.store.get, user_id, provider, with_secret=True)
        if (
            not conn
            or not conn.secret
            or not conn.secret.get("access_token")
            or not self._personal_grant_binding_matches(service, conn.metadata)
        ):
            raise ConnectionError("Connect this MCP account in Settings > MCP")
        if not service.oauth:
            return str(conn.secret["access_token"])
        meta = conn.metadata
        if not self.oauth_status(service, conn)["connected"]:
            raise ConnectionError("Reconnect this MCP account in Settings > MCP")
        now = time.time()
        if not self._refresh_due(meta, now):
            return str(conn.secret["access_token"])
        refresh = conn.secret.get("refresh_token")
        if not refresh:
            if meta["expires_at"] > now:
                return str(conn.secret["access_token"])
            await asyncio.to_thread(
                self.store.replace_metadata_if_current,
                user_id,
                provider,
                expected=meta,
                metadata={**meta, "refreshable": False},
            )
            raise ConnectionError("Reconnect this MCP account in Settings > MCP")

        # Never share a read started before a disconnect. Only renewal of this exact
        # grant may be shared, even when a catalog reload rebuilt its service object.
        key = (
            current_workspace_id(),
            user_id,
            service.id,
            service.oauth.consent_binding(service.url),
            str(meta.get("grant_id", "")),
        )
        flight = self._locks.get(key)
        if flight is None or flight.done():
            flight = asyncio.create_task(self._renew(service, user_id, meta, refresh))
            self._locks[key] = flight

            def settled(done: asyncio.Task[str]) -> None:
                if self._locks.get(key) is done:
                    self._locks.pop(key, None)
                if not done.cancelled():
                    done.exception()

            flight.add_done_callback(settled)
        return await asyncio.shield(flight)

    async def _renew(
        self, service: McpService, user_id: str, meta: dict[str, Any], refresh: str
    ) -> str:
        assert self.store is not None
        now = time.time()
        provider = f"mcp:{service.id}"
        # Claim before exchanging a rotating grant. No DB lock spans provider I/O.
        # A crashed worker's claim expires without a heartbeat or background job.
        claim = {**meta, "refresh_until": now + 60, "refresh_id": secrets.token_hex(16)}
        if meta.get("refresh_until", 0) > now or not await asyncio.to_thread(
            self.store.replace_metadata_if_current,
            user_id,
            provider,
            expected=meta,
            metadata=claim,
        ):
            return await self._await_rotation(service, user_id, meta)
        restore = meta
        updated = False
        try:
            async with asyncio.timeout(_RENEWAL_TIMEOUT):
                tokens = await self.exchange(
                    service, {"grant_type": "refresh_token", "refresh_token": refresh}
                )
            if tokens.get("refresh_token") is None:
                tokens["refresh_token"] = refresh
            updated = await asyncio.to_thread(
                self.store.update_secret,
                user_id,
                provider,
                secret=tokens,
                metadata={
                    **self._grant_metadata(service, tokens),
                    "renewed_from": meta.get("grant_id", ""),
                },
                expected_metadata=claim,
            )
            if not updated:
                raise ConnectionError("MCP account disconnected")
            return str(tokens["access_token"])
        except _RefusedGrant:
            restore = {**meta, "refresh_refused": True}
            raise
        except CredentialRevisionConflict:
            raise ConnectionError("MCP account changed during renewal.") from None
        except TimeoutError:
            raise ConnectionError("MCP renewal timed out. Try again later.") from None
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        finally:
            if not updated:
                await asyncio.to_thread(
                    self.store.replace_metadata_if_current,
                    user_id,
                    provider,
                    expected=claim,
                    metadata=restore,
                )

    async def _await_rotation(
        self, service: McpService, user_id: str, previous: dict[str, Any]
    ) -> str:
        """On a cross-process collision only, wait for the other worker's commit.

        Bounded metadata reads, never another request to the issuer or resource.
        A replacement account cannot authorize the original caller's operation.
        """
        assert self.store is not None
        provider = f"mcp:{service.id}"
        # Only contending requests observe these bounded local checkpoints. No
        # continuing task, issuer retry or tool call is scheduled by a waiter.
        started = time.monotonic()
        for checkpoint in (0, 0.05, 0.2, 0.6, 1.6, 3.6, 7.6, 12, 18, 24, _RENEWAL_TIMEOUT):
            remaining = started + checkpoint - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)
            current = await asyncio.to_thread(self.store.get, user_id, provider)
            if current is None:
                raise ConnectionError("MCP account disconnected")
            if current.metadata.get("refresh_until", 0) <= time.time():
                break
        conn = await asyncio.to_thread(self.store.get, user_id, provider, with_secret=True)
        if not conn or not self.oauth_status(service, conn)["connected"]:
            raise ConnectionError("Reconnect this MCP account in Settings > MCP")
        if (
            conn.metadata.get("renewed_from") != previous.get("grant_id", "")
            or self._refresh_due(conn.metadata, time.time())
            or not conn.secret
            or not conn.secret.get("access_token")
        ):
            raise ConnectionError("MCP account changed or is refreshing. Try again shortly.")
        return str(conn.secret["access_token"])

    @classmethod
    def _grant_metadata(cls, service: McpService, tokens: dict[str, Any]) -> dict[str, Any]:
        assert service.oauth
        return {
            **cls.metadata(tokens),
            "grant_id": secrets.token_hex(16),
            "consent_binding": service.oauth.consent_binding(service.url),
            "bound_url": service.url,
            "bound_token_url": service.oauth.token_url,
            "bound_client_id": service.oauth.client_id,
        }

    @staticmethod
    def metadata(tokens: dict[str, Any]) -> dict[str, Any]:
        expiry = tokens.get("expires_in")
        renewable = bool(tokens.get("refresh_token"))
        if expiry is None:
            return {"expires_at": None, "refreshable": renewable}
        try:
            seconds = float(expiry)
            if isinstance(expiry, bool) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise ConnectionError("MCP provider returned an invalid token expiry") from None
        return {
            "expires_at": time.time() + seconds,
            "refreshable": renewable,
            "refresh_margin": min(30.0, seconds / 10) if renewable else 0,
        }

    def _allowed_oauth_client_secret_env(self, service: McpService) -> str | None:
        oauth = service.oauth
        if oauth is None or not oauth.client_secret_env:
            return None
        name = oauth.client_secret_env
        if name in _RESERVED_MCP_ENV_NAMES:
            raise ConnectionError("MCP OAuth client secret env name is not permitted")
        if is_allowed_admin_mcp_env_name(name):
            return name
        # Legacy file-defined OAuth env names are honored only on their original
        # file-defined token_url binding.
        file_entry = self.file_service(service.id)
        if (
            file_entry is not None
            and file_entry.oauth is not None
            and file_entry.oauth.client_secret_env == name
            and file_entry.oauth.token_url == oauth.token_url
        ):
            return name
        raise ConnectionError("MCP OAuth client secret env name is not permitted")

    async def exchange(self, service: McpService, data: dict[str, Any]) -> dict[str, Any]:
        oauth = service.oauth
        assert oauth is not None
        data = {**data, "client_id": oauth.client_id}
        env_name = self._allowed_oauth_client_secret_env(service)
        if env_name:
            secret = read_mcp_env_values().get(env_name)
            if not secret:
                raise ConnectionError("MCP OAuth client secret is not configured")
            data["client_secret"] = secret
        elif self.store is not None:
            stored_secret = await asyncio.to_thread(
                self.admin_oauth_secret,
                service.id,
                expected_token_url=oauth.token_url,
                expected_client_id=oauth.client_id,
            )
            if stored_secret:
                data["client_secret"] = stored_secret
        if oauth.resource:
            data["resource"] = oauth.resource
        try:
            with _suppress_credential_transport_logs():
                async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
                    response = await client.post(
                        oauth.token_url, data=data, headers={"Accept": "application/json"}
                    )
        except httpx.RequestError:
            raise ConnectionError(
                "MCP authorization could not reach the provider; try again"
            ) from None
        if response.status_code != 200:
            if data.get("grant_type") == "refresh_token":
                try:
                    detail = response.json() if response.status_code == 400 else None
                except ValueError:
                    detail = None
                if isinstance(detail, dict) and detail.get("error") == "invalid_grant":
                    raise _RefusedGrant("Reconnect this MCP account in Settings > MCP")
                raise ConnectionError(
                    "MCP renewal failed. Try again later or check service configuration."
                )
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
        # A provider response may include unrelated grants or account data.
        return {
            k: tokens[k] for k in ("access_token", "refresh_token", "expires_in") if k in tokens
        }

    async def _run_transport(
        self,
        service: McpService,
        *,
        token: str | None,
        sensitive: bool,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        with_app: bool = False,
        allow_unfiltered_tools: bool = False,
        validate: Callable[[], Awaitable[None]] | None = None,
    ) -> Any:
        headers: dict[str, str] = {}
        if token:
            header_val = token if service.header_format == "raw" else f"Bearer {token}"
            headers[service.header] = header_val
        # Every provider may echo a credential in a tool name, schema or response.
        # Redirect and proxy policy remain specific to the authentication method.
        redact_secret = token
        log_scope = _suppress_credential_transport_logs() if redact_secret else nullcontext()
        # The MCP SDK follows same-origin redirects using its client's redirect budget.
        redirect_options: dict[str, Any] = {"max_redirects": 0} if sensitive and token else {}
        trust_env = not (sensitive and token and urlsplit(service.url).scheme == "http")
        clock = asyncio.get_running_loop().time
        deadline = clock() + service.timeout
        completed_call: CallToolResult | None = None
        catalog = _CatalogRead()

        async def before_send(request: httpx.Request) -> None:
            # The SDK queues writes after call_tool. Check at HTTP handoff too.
            if (
                validate is not None
                and request.method == "POST"
                and (json.loads(request.content).get("method") == "tools/call")
            ):
                await validate()
                if catalog.changed:
                    raise ConnectionError("MCP catalog changed before dispatch")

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
                        event_hooks={"request": [before_send]} if validate is not None else None,
                        **redirect_options,
                    ) as client,
                    streamable_http_client(service.url, http_client=client) as (
                        read,
                        write,
                        _,
                    ),
                    ClientSession(read, write, message_handler=catalog.notice) as session,
                ):
                    await session.initialize()
                    if tool is not None:
                        if service.tool_mode == "automatic":
                            tools = await catalog.read(session)
                            if not any(t.name == tool for t in tools):
                                raise ConnectionError("Tool is unavailable for this account")
                            if validate is None:
                                raise ConnectionError("Missing MCP connection binding")
                            await validate()
                            if catalog.changed:
                                raise ConnectionError("MCP catalog changed before dispatch")
                        result = await session.call_tool(tool, arguments or {})
                        try:
                            safe_result = (
                                _redact_upstream(result, redact_secret)
                                if redact_secret
                                else result
                            )
                        except ValueError:
                            # A redacted URI can fail schema validation after a successful
                            # upstream effect. Never make the caller retry that effect.
                            safe_result = CallToolResult(
                                isError=result.isError,
                                content=[
                                    TextContent(
                                        type="text", text="MCP response withheld after redaction."
                                    )
                                ],
                            )
                        completed_call = safe_result
                        if with_app:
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
                    tools = await catalog.read(session)
                    if not allow_unfiltered_tools:
                        tools = service.filter_tools(tools)
                    return (
                        [_redact_upstream(item, redact_secret) for item in tools]
                        if redact_secret
                        else tools
                    )
        except Exception as exc:
            # A transport teardown error cannot invalidate a completed call. Preserve
            # its reference for the existing history instead of inviting a resubmission.
            if completed_call is not None:
                return (completed_call, None) if with_app else completed_call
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

    async def execute(
        self,
        service_id: str,
        user_id: str,
        app_state: Any,
        *,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        with_app: bool = False,
        expected_service: McpService | None = None,
        admin_catalog: bool = False,
    ) -> Any:
        await asyncio.to_thread(self.sync_if_changed)
        snap = self._snapshot
        service = self.service(service_id, user_id, snap=snap)
        if expected_service is not None and service != expected_service:
            raise ConnectionError("MCP service changed. Refresh and try again.")
        if tool is not None and not service.permits_tool(tool):
            raise ConnectionError("Tool is not allowed by the MCP registry")
        env_credential = snap.env_tokens.get(service.id) if service.auth == "env" else None
        env_token = env_credential.get_secret_value() if env_credential is not None else None
        token = (
            env_token if env_token is not None else await self.token(service, user_id, app_state)
        )
        sensitive = service.auth in {"env", "api_key"}
        if tool is not None and service.tool_mode != "automatic":
            return await self._run_transport(
                service,
                token=token,
                sensitive=sensitive,
                tool=tool,
                arguments=arguments,
                with_app=with_app,
            )

        from omnigent.db.db_models import current_workspace_id

        async def connection_generation() -> str | None:
            if not self.service_store:
                return None
            owner = user_id
            provider = None
            if service.auth in {"oauth", "bearer"}:
                provider = f"mcp:{service.id}"
            elif service.auth == "api_key":
                owner = WORKSPACE_SETTINGS_USER
                provider = ADMIN_KEY_PROVIDER_PREFIX + service.id
            elif service.auth in {"github", "databricks"}:
                provider = service.auth
            binding = await asyncio.to_thread(
                self.service_store.execution_binding, service.id, owner, provider
            )
            if binding is None or binding[0] != service.revision:
                raise ConnectionError("MCP service or account changed. Refresh and try again.")
            return binding[1]

        generation = await connection_generation()

        async def validate() -> None:
            current_token = (
                await self.token(service, user_id, app_state) if service.auth != "env" else token
            )
            if current_token != token or generation != await connection_generation():
                raise ConnectionError("MCP connection changed. Refresh and try again.")
            current = self._snapshot
            if self.service(service_id, user_id, snap=current) != service or (
                service.auth == "env" and current.env_tokens.get(service_id) != env_credential
            ):
                raise ConnectionError("MCP service changed. Refresh and try again.")

        if tool is None:
            key = (
                asyncio.get_running_loop(),
                current_workspace_id(),
                user_id,
                service_id,
                service.model_dump_json(),
                service.excluded_tools,
                generation,
                hashlib.sha256((token or "").encode()).digest(),
            )
            flight = self._listings.get(key)
            if flight is None or flight.done():
                flight = asyncio.create_task(
                    self._run_transport(
                        service,
                        token=token,
                        sensitive=sensitive,
                        allow_unfiltered_tools=True,
                    )
                )
                self._listings[key] = flight

                def settled(done: asyncio.Task[list[Tool]]) -> None:
                    if self._listings.get(key) is done:
                        del self._listings[key]
                    if not done.cancelled():
                        done.exception()

                flight.add_done_callback(settled)
            tools = await asyncio.shield(flight)
            if service.tool_mode == "automatic" or admin_catalog:
                await validate()
            return tools if admin_catalog else service.filter_tools(tools)

        return await self._run_transport(
            service,
            token=token,
            sensitive=sensitive,
            tool=tool,
            arguments=arguments,
            with_app=with_app,
            validate=validate,
        )

    async def test_draft(
        self,
        draft: McpService,
        user_id: str,
        app_state: Any,
        *,
        explicit_secret: str | None = None,
        stored_service_id: str | None = None,
    ) -> list[Tool]:
        """Run ``tools/list`` against an unsaved draft service configuration.

        Saved credentials may only be reused when the draft's destination URL
        (and OAuth endpoint/client) matches the saved service verbatim so a
        draft probe cannot redirect a saved secret to an untrusted URL.
        """
        snap = self._snapshot
        existing = snap.services.get(stored_service_id) if stored_service_id else None
        file_entry = self.file_service(stored_service_id) if stored_service_id else None
        token: str | None = None
        if draft.auth == "none":
            token = None
        elif draft.auth == "env":
            name = draft.token_env
            if not name or name in _RESERVED_MCP_ENV_NAMES:
                raise ConnectionError("Select an allowed OMNIGENT_MCP_* server token name first.")
            legacy_file_ok = (
                file_entry is not None
                and file_entry.auth == "env"
                and file_entry.token_env == name
                and file_entry.url == draft.url
            )
            if not is_allowed_admin_mcp_env_name(name) and not legacy_file_ok:
                raise ConnectionError("Select an allowed OMNIGENT_MCP_* server token name first.")
            val = read_mcp_env_values().get(name, "")
            if not _valid_env_token(val):
                raise ConnectionError(f"Server token {name} is not set or invalid.")
            token = val
        elif draft.auth == "api_key":
            if explicit_secret:
                token = explicit_secret
            elif existing is not None:
                if existing.auth != "api_key" or existing.url != draft.url:
                    raise ConnectionError(
                        "Enter a new API key or token when changing the service URL."
                    )
                token = await asyncio.to_thread(
                    self.admin_key_secret, existing.id, expected_url=draft.url
                )
            if not token:
                raise ConnectionError("Enter an API key or token to test this service.")
        elif draft.auth in {"oauth", "bearer"}:
            if self.store is None:
                raise ConnectionError("Server encryption key is not configured.")
            if (
                existing is None
                or existing.auth != draft.auth
                or existing.url != draft.url
                or (
                    draft.auth == "oauth"
                    and (
                        existing.oauth is None
                        or draft.oauth is None
                        or existing.oauth.token_url != draft.oauth.token_url
                        or existing.oauth.client_id != draft.oauth.client_id
                    )
                )
            ):
                raise ConnectionError(
                    "Save and connect this service before testing after changing "
                    "its URL or OAuth client."
                )
            token = await self.token(existing, user_id, app_state)
        else:
            if existing is None or existing.auth != draft.auth or existing.url != draft.url:
                raise ConnectionError(
                    "Cannot reuse shared credentials against a modified destination URL."
                )
            token = await self.token(existing, user_id, app_state)

        return cast(
            "list[Tool]",
            await self._run_transport(
                draft,
                token=token,
                sensitive=bool(token),
                tool=None,
                allow_unfiltered_tools=True,
            ),
        )


def build_mcp_registry_from_env(
    db_uri: str,
    *,
    always_enable: bool = False,
    secret_dir: str | os.PathLike[str] | None = None,
) -> McpRegistry | None:
    """Build the configured catalog, requiring a cipher for token-backed file services.

    When *always_enable* is ``True`` (used by ``omnigent server`` and the Docker
    entrypoint), returns a live DB-backed registry even when ``OMNIGENT_MCP_REGISTRY``
    is unset so Settings → MCP is always available. When *secret_dir* is also
    supplied and no external credential cipher or OAuth state secret is set in the
    environment, persistent ``0o600`` keys are generated once under *secret_dir*
    so typed secrets and OAuth work out of the box on single-node deployments.
    """
    config = McpRegistryConfig.from_env()
    if config is None:
        if not always_enable:
            return None
        config = McpRegistryConfig(services=[])

    needs_cipher = any(
        service.auth in {"oauth", "bearer", "api_key"} for service in config.services
    )
    cipher: SecretCipher | None = None
    if always_enable or needs_cipher:
        if (
            always_enable
            and secret_dir is not None
            and build_secret_cipher is _DEFAULT_BUILD_SECRET_CIPHER
        ):
            cipher = build_secret_cipher(auto_generate_dir=secret_dir)
        else:
            cipher = build_secret_cipher()

    raw_env_state = os.environ.get("OMNIGENT_MCP_OAUTH_STATE_SECRET")
    if raw_env_state:
        try:
            state_secret = _validate_oauth_state_secret(raw_env_state)
        except ValueError as exc:
            raise ValueError(f"OMNIGENT_MCP_OAUTH_STATE_SECRET is invalid: {exc}") from exc
    elif always_enable and secret_dir is not None:
        state_secret = load_or_generate_mcp_oauth_state_secret(secret_dir)
    else:
        state_secret = ""

    store = CredentialStore(db_uri, cipher) if cipher else None
    service_store = McpServiceStore(db_uri) if always_enable else None
    registry = McpRegistry(
        config,
        store,
        service_store=service_store,
        cipher_backend=cipher_backend_name(cipher),
        state_secret=state_secret,
    )
    if service_store is not None:
        registry.reload_from_store()
    return registry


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

    def status_fields(self, connection: ProviderConnection | None) -> dict[str, Any]:
        return self.registry.oauth_status(self.service, connection)

    def redirect_uri(self, request: Any | None = None) -> str:
        if self.service.oauth and self.service.oauth.redirect_uri:
            return self.service.oauth.redirect_uri
        from omnigent.server.auth import local_single_user_enabled

        base = resolve_oauth_callback_base(
            self.registry, request, allow_direct_https=local_single_user_enabled()
        )
        if not base:
            raise ConnectionError(
                "public_url is not configured for OAuth callbacks (set OMNIGENT_PUBLIC_URL)"
            )
        return f"{base.rstrip('/')}/v1/connections/{self.provider}/callback"

    def begin(self, request: Any, build_state: Any) -> ConnectStart:
        oauth = self.service.oauth
        assert oauth is not None
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes._auth_helpers import require_user

        user_id = require_user(request, request.app.state.mcp_registry_auth) or RESERVED_USER_LOCAL
        self.registry.service(self.service.id, user_id)
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        redirect = self.redirect_uri(request)
        assert self.registry.store is not None
        nonce_hash = hashlib.sha256(nonce.encode()).hexdigest()
        try:
            self.registry.store.upsert(
                user_id,
                f"mcp-pending:{self.service.id}",
                secret={
                    "verifier": verifier,
                    "nonce": nonce,
                    "redirect_uri": redirect,
                    "token_url": oauth.token_url,
                    "client_id": oauth.client_id,
                },
                metadata={
                    "nonce_hash": nonce_hash,
                    "consent_binding": oauth.consent_binding(self.service.url),
                },
            )
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        params = {
            "client_id": oauth.client_id,
            "response_type": "code",
            "redirect_uri": redirect,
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

    async def complete(
        self, user_id: str, code: str, claims: dict[str, Any], *, request: Any | None = None
    ) -> None:
        live = self.registry.service(self.service.id, user_id)
        if live.oauth is None:
            raise ConnectionError("MCP OAuth configuration changed; try connecting again")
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
        # Bind the callback exchange to the exact OAuth endpoint/client captured at begin().
        expected_token_url = pending.secret.get("token_url")
        expected_client_id = pending.secret.get("client_id")
        binding = pending.metadata.get("consent_binding")
        if (
            not isinstance(expected_token_url, str)
            or not expected_token_url
            or expected_token_url != live.oauth.token_url
            or not isinstance(expected_client_id, str)
            or not expected_client_id
            or expected_client_id != live.oauth.client_id
            or binding != live.oauth.consent_binding(live.url)
        ):
            raise ConnectionError(
                "MCP OAuth configuration changed while signing in; try connecting again"
            )
        # Claim before exchange. Keep the marker revocable through encryption, then
        # consume it atomically with the grant write.
        nonce_hash = hashlib.sha256(str(pending.secret.get("nonce", "")).encode()).hexdigest()
        pending_provider = self.store.pending_provider
        claim = {"redeeming": nonce_hash}
        claimed = await asyncio.to_thread(
            store.replace_metadata_if_current,
            user_id,
            pending_provider,
            expected={"nonce_hash": nonce_hash, "consent_binding": binding},
            metadata=claim,
        )
        if not claimed:
            raise ConnectionError("MCP authorization expired; try connecting again")
        committed = False
        try:
            redirect = str(pending.secret.get("redirect_uri") or "") or self.redirect_uri(request)
            tokens = await self.registry.exchange(
                live,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect,
                    "code_verifier": pending.secret["verifier"],
                },
            )
            await asyncio.to_thread(self.registry.sync_if_changed)
            live = self.registry.service(self.service.id, user_id)
            if not live.oauth or binding != live.oauth.consent_binding(live.url):
                raise ConnectionError("MCP OAuth configuration changed while signing in")
            await asyncio.to_thread(
                store.upsert,
                user_id,
                f"mcp:{self.service.id}",
                secret=tokens,
                metadata=self.registry._grant_metadata(live, tokens),
                consume_pending=(pending_provider, claim),
            )
            committed = True
        except CredentialRevisionConflict:
            raise ConnectionError("MCP authorization expired; try connecting again") from None
        except SecretTooLargeError as exc:
            raise ConnectionError(str(exc)) from None
        finally:
            if not committed:
                await asyncio.to_thread(
                    store.delete_if_metadata_matches,
                    user_id,
                    pending_provider,
                    metadata_key="redeeming",
                    expected_value=nonce_hash,
                )
