"""OAuth metadata discovery (RFC 9728 / RFC 8414) and dynamic client registration (RFC 7591).

Used by the admin MCP services flow so operators can point Omnigent at an
OAuth-protected MCP server and populate authorize/token/registration URLs
without hand-copying them. Registration runs server-side during service save so
any issued ``client_secret`` goes directly into :class:`CredentialStore` and is
never returned to the browser.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from omnigent.server.routes.connections_base import ConnectionError
from omnigent.util.ssrf import host_is_internal

_logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_S = 10.0
_TOTAL_DISCOVERY_DEADLINE_S = 20.0
_MAX_METADATA_BYTES = 64 * 1024
_SUPPORTED_DCR_AUTH_METHODS = frozenset({"none", "client_secret_post"})
_CLOUD_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "fd00:ec2::254",
        "metadata.google.internal",
        "metadata",
    }
)
_CLOUD_METADATA_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)


@dataclass(frozen=True)
class DiscoveredOAuthMetadata:
    """Public OAuth server metadata discovered from an MCP endpoint."""

    authorize_url: str
    token_url: str
    registration_url: str | None = None
    scopes_supported: tuple[str, ...] = ()
    resource: str | None = None

    @property
    def supports_dynamic_registration(self) -> bool:
        return bool(self.registration_url)


@dataclass(frozen=True)
class RegisteredOAuthClient:
    """Result of an RFC 7591 dynamic client registration call."""

    client_id: str
    client_secret: str | None = None
    token_endpoint_auth_method: str = "none"


def _is_cloud_metadata_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_cloud_metadata_ip(ip.ipv4_mapped)
    return ip in _CLOUD_METADATA_IPS or ip.is_link_local


def _is_cloud_metadata_host(host: str) -> bool:
    low = host.rstrip(".").lower()
    if low in _CLOUD_METADATA_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return False
    return _is_cloud_metadata_ip(ip)


def _is_disallowed_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_disallowed_public_ip(ip.ipv4_mapped)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _resolve_and_validate_ips(host: str, port: int, *, allow_internal: bool) -> list[str]:
    """Resolve *host* and verify EVERY IP before connecting (defeats DNS rebinding)."""
    if _is_cloud_metadata_host(host):
        raise ConnectionError("Refused connection to cloud metadata host")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectionError("Could not resolve host address") from exc
    resolved: list[str] = []
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0])
        try:
            ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        except ValueError:
            continue
        if _is_cloud_metadata_ip(ip):
            raise ConnectionError("Refused connection to cloud metadata IP address")
        if not allow_internal and _is_disallowed_public_ip(ip):
            raise ConnectionError("Refused connection to internal or non-global IP address")
        if raw_ip not in resolved:
            resolved.append(raw_ip)
    if not resolved:
        raise ConnectionError("Host resolved to no usable IP addresses")
    return resolved


class _SsrfGuardedBackend(httpcore.AsyncNetworkBackend):
    """Connect-time SSRF guard that pins TCP sockets to validated resolved IPs."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, allow_internal: bool) -> None:
        self._allow_internal = allow_internal
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await asyncio.to_thread(
            _resolve_and_validate_ips, host, port, allow_internal=self._allow_internal
        )
        return await self._inner.connect_tcp(
            ips[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,  # noqa: ARG002
        timeout: float | None = None,  # noqa: ARG002
        socket_options: Iterable[Any] | None = None,  # noqa: ARG002
    ) -> httpcore.AsyncNetworkStream:
        raise ConnectionError("Unix sockets are not permitted for OAuth discovery")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _build_ssrf_transport(*, allow_internal: bool) -> httpx.AsyncHTTPTransport:
    transport = httpx.AsyncHTTPTransport(retries=0)
    # Replace the underlying connection pool's network backend with our connect-time
    # DNS-pinning SSRF guard so TLS SNI still uses the hostname while TCP connects to
    # the validated IP directly.
    transport._pool._network_backend = _SsrfGuardedBackend(
        transport._pool._network_backend, allow_internal=allow_internal
    )
    return transport


def _validate_endpoint_url(
    url: str,
    *,
    allow_http: bool,
    allow_internal: bool,
    label: str,
) -> str:
    cleaned = url.strip()
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise ConnectionError(f"{label} is not a valid URL") from None
    schemes = {"http", "https"} if allow_http else {"https"}
    if (
        parsed.scheme not in schemes
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ConnectionError(
            f"{label} must be a valid {'http(s)' if allow_http else 'https'} URL without userinfo"
        )
    if _is_cloud_metadata_host(parsed.hostname):
        raise ConnectionError(f"{label} must not target a cloud metadata address")
    if not allow_internal and host_is_internal(parsed.hostname):
        raise ConnectionError(f"{label} must not target an internal or private network host")
    return cleaned


def _origin(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def _read_bounded_json(resp: httpx.Response) -> dict[str, Any] | None:
    """Stream response body up to ``_MAX_METADATA_BYTES`` before parsing JSON."""
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        buf.extend(chunk)
        if len(buf) > _MAX_METADATA_BYTES:
            return None
    try:
        data = json.loads(buf.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


async def _fetch_json_object(client: httpx.AsyncClient, url: str) -> dict[str, Any] | None:
    try:
        async with client.stream("GET", url, headers={"Accept": "application/json"}) as resp:
            if resp.status_code != 200:
                return None
            return await _read_bounded_json(resp)
    except (httpx.HTTPError, ConnectionError):
        return None


def _auth_server_metadata_urls(issuer: str) -> list[str]:
    """Candidate RFC 8414 / OIDC discovery URLs for *issuer*."""
    parsed = urlsplit(issuer.rstrip("/"))
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


def _resource_matches_mcp(resource: str, mcp_url: str) -> bool:
    """Ensure PRM ``resource`` matches the queried MCP origin and path scope."""
    try:
        res_p = urlsplit(resource)
        mcp_p = urlsplit(mcp_url)
    except ValueError:
        return False
    if res_p.scheme != mcp_p.scheme or res_p.netloc.lower() != mcp_p.netloc.lower():
        return False
    if res_p.query or res_p.fragment:
        return False
    res_path = res_p.path.rstrip("/")
    mcp_path = mcp_p.path.rstrip("/")
    if not res_path:
        return True
    return mcp_path == res_path or mcp_path.startswith(f"{res_path}/")


async def discover_oauth_metadata(
    mcp_url: str, *, allow_http: bool = False
) -> DiscoveredOAuthMetadata:
    """Probe an MCP server for RFC 9728 / RFC 8414 OAuth metadata.

    When *mcp_url* is a public host, metadata-supplied ``authorization_servers``
    and endpoints are checked against :func:`host_is_internal` and connect-time
    DNS/IP validation so a compromised public MCP server cannot induce SSRF.
    """
    mcp_parsed = urlsplit(mcp_url.strip())
    mcp_is_internal = bool(mcp_parsed.hostname and host_is_internal(mcp_parsed.hostname))
    validated = _validate_endpoint_url(
        mcp_url,
        allow_http=allow_http,
        allow_internal=allow_http or mcp_is_internal,
        label="MCP URL",
    )
    allow_internal_hops = mcp_is_internal
    parsed = urlsplit(validated)
    origin = _origin(validated)
    path = parsed.path.rstrip("/")

    prm_candidates = [f"{origin}/.well-known/oauth-protected-resource"]
    if path:
        prm_candidates.insert(0, f"{origin}/.well-known/oauth-protected-resource{path}")

    auth_server_urls: list[str] = []
    resource: str | None = None
    scopes: list[str] = []
    matched_issuer: str | None = None
    meta: dict[str, Any] | None = None

    try:
        async with (
            asyncio.timeout(_TOTAL_DISCOVERY_DEADLINE_S),
            httpx.AsyncClient(
                transport=_build_ssrf_transport(allow_internal=allow_internal_hops),
                follow_redirects=False,
                timeout=_DISCOVERY_TIMEOUT_S,
                trust_env=not (allow_http or mcp_is_internal),
            ) as client,
        ):
            for prm_url in prm_candidates:
                prm = await _fetch_json_object(client, prm_url)
                if not prm:
                    continue
                if "resource" in prm:
                    raw_res = prm.get("resource")
                    if (
                        not isinstance(raw_res, str)
                        or not raw_res.strip()
                        or not _resource_matches_mcp(raw_res.strip(), validated)
                    ):
                        # Reject mismatched PRM completely; never trust its AS hints.
                        continue
                    resource = raw_res.strip()
                raw_scopes = prm.get("scopes_supported")
                if isinstance(raw_scopes, list):
                    scopes = [s.strip() for s in raw_scopes if isinstance(s, str) and s.strip()]
                raw_servers = prm.get("authorization_servers")
                if isinstance(raw_servers, list):
                    for entry in raw_servers:
                        if isinstance(entry, str) and entry.strip():
                            auth_server_urls.append(entry.strip())
                break

            if not auth_server_urls:
                auth_server_urls = [origin]

            for issuer in auth_server_urls[:3]:
                try:
                    safe_issuer = _validate_endpoint_url(
                        issuer,
                        allow_http=allow_http,
                        allow_internal=allow_internal_hops,
                        label="Authorization server URL",
                    )
                except ConnectionError:
                    continue
                for candidate in _auth_server_metadata_urls(safe_issuer):
                    found = await _fetch_json_object(client, candidate)
                    if found and isinstance(found.get("authorization_endpoint"), str):
                        meta = found
                        matched_issuer = safe_issuer.rstrip("/")
                        break
                if meta is not None:
                    break
    except TimeoutError:
        raise ConnectionError("OAuth discovery timed out.") from None

    if meta is None:
        raise ConnectionError(
            "Could not discover OAuth metadata from this server. "
            "Enter the authorize and token URLs manually."
        )

    # RFC 8414 §3.3: authorization server metadata MUST include a matching issuer.
    declared_issuer = meta.get("issuer")
    if (
        not isinstance(declared_issuer, str)
        or not declared_issuer.strip()
        or matched_issuer is None
        or declared_issuer.strip().rstrip("/") != matched_issuer
    ):
        raise ConnectionError("OAuth metadata issuer is missing or does not match the server URL.")

    raw_auth = meta.get("authorization_endpoint")
    raw_token = meta.get("token_endpoint")
    if not isinstance(raw_auth, str) or not isinstance(raw_token, str):
        raise ConnectionError(
            "OAuth metadata is missing authorization_endpoint or token_endpoint."
        )

    authorize_url = _validate_endpoint_url(
        raw_auth,
        allow_http=allow_http,
        allow_internal=allow_internal_hops,
        label="OAuth authorize URL",
    )
    token_url = _validate_endpoint_url(
        raw_token,
        allow_http=allow_http,
        allow_internal=allow_internal_hops,
        label="OAuth token URL",
    )

    registration_url: str | None = None
    raw_reg = meta.get("registration_endpoint")
    if isinstance(raw_reg, str) and raw_reg.strip():
        try:
            registration_url = _validate_endpoint_url(
                raw_reg,
                allow_http=allow_http,
                allow_internal=allow_internal_hops,
                label="OAuth registration URL",
            )
        except ConnectionError:
            registration_url = None

    issuer_scopes = meta.get("scopes_supported")
    if isinstance(issuer_scopes, list):
        if not scopes:
            scopes = [s.strip() for s in issuer_scopes if isinstance(s, str) and s.strip()]
        elif "offline_access" in issuer_scopes and "offline_access" not in scopes:
            # Offline consent can be advertised only by the authorization server.
            scopes.append("offline_access")
    scopes = list(dict.fromkeys(s for s in scopes if not re.search(r"[\s,]", s)))
    if "offline_access" in scopes[32:]:
        scopes[31] = "offline_access"

    return DiscoveredOAuthMetadata(
        authorize_url=authorize_url,
        token_url=token_url,
        registration_url=registration_url,
        scopes_supported=tuple(scopes[:32]),
        resource=resource,
    )


async def register_oauth_client(
    registration_url: str,
    *,
    redirect_uri: str,
    client_name: str,
    scopes: tuple[str, ...] = (),
    allow_http: bool = False,
    allow_internal: bool = False,
) -> RegisteredOAuthClient:
    """Register an OAuth client via RFC 7591 dynamic client registration.

    The returned ``client_secret`` (if issued by the server for
    ``client_secret_post``) must be persisted directly into
    :class:`CredentialStore` and never exposed in API responses.
    """
    safe_reg_url = _validate_endpoint_url(
        registration_url,
        allow_http=allow_http,
        allow_internal=allow_internal,
        label="OAuth registration URL",
    )
    payload: dict[str, Any] = {
        "client_name": client_name[:120] or "Omnigent",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    try:
        async with (
            asyncio.timeout(_TOTAL_DISCOVERY_DEADLINE_S),
            httpx.AsyncClient(
                transport=_build_ssrf_transport(allow_internal=allow_internal),
                follow_redirects=False,
                timeout=_DISCOVERY_TIMEOUT_S,
                trust_env=not (allow_http or allow_internal),
            ) as client,
            client.stream(
                "POST",
                safe_reg_url,
                json=payload,
                headers={"Accept": "application/json"},
            ) as resp,
        ):
            if resp.status_code not in {200, 201}:
                raise ConnectionError(
                    f"OAuth dynamic client registration failed (HTTP {resp.status_code}). "
                    "Enter a client ID manually."
                )
            body = await _read_bounded_json(resp)
    except ConnectionError:
        raise
    except TimeoutError:
        raise ConnectionError("OAuth dynamic client registration timed out.") from None
    except httpx.HTTPError as exc:
        _logger.warning("MCP OAuth dynamic registration request failed: %s", type(exc).__name__)
        raise ConnectionError("Could not reach the OAuth dynamic registration endpoint.") from None

    if body is None:
        raise ConnectionError("OAuth dynamic registration returned invalid or oversized JSON.")

    client_id = body.get("client_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise ConnectionError("OAuth dynamic registration response did not include client_id.")

    raw_secret = body.get("client_secret")
    issued_secret = raw_secret if isinstance(raw_secret, str) and raw_secret.strip() else None

    if "token_endpoint_auth_method" in body:
        raw_method = body.get("token_endpoint_auth_method")
        if not isinstance(raw_method, str) or not raw_method.strip():
            raise ConnectionError(
                "OAuth dynamic registration returned an invalid token endpoint auth method. "
                "Configure the OAuth client manually."
            )
        auth_method = raw_method.strip()
    else:
        auth_method = "client_secret_post" if issued_secret else "none"

    if auth_method not in _SUPPORTED_DCR_AUTH_METHODS:
        raise ConnectionError(
            "OAuth server requires an unsupported token endpoint authentication method. "
            "Configure the OAuth client manually."
        )
    if auth_method == "none":
        issued_secret = None
    elif not issued_secret:
        raise ConnectionError(
            "OAuth dynamic registration returned client_secret_post without a client_secret."
        )
    return RegisteredOAuthClient(
        client_id=client_id.strip(),
        client_secret=issued_secret,
        token_endpoint_auth_method=auth_method,
    )
