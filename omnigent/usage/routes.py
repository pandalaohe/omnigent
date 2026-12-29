"""Discover harness routes without exporting URLs or credential fields."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import StrictBool, StringConstraints, TypeAdapter, ValidationError

EndpointId = Annotated[str, StringConstraints(pattern=r"^ep-[0-9a-f]{12}$")]
LAUNCHED_ENDPOINT_LABEL = "omnigent.launched_endpoint"
ProviderName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")]
LoopbackHint = Annotated[str, StringConstraints(pattern=r"^本机:[0-9]{1,5}$")]
_PROVIDER_NAME = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1", "::"})


@dataclass(frozen=True)
class HarnessRoutes:
    default_provider: ProviderName = "default"
    providers: dict[ProviderName, EndpointId] = field(default_factory=dict)
    launcher: StrictBool = False
    official: StrictBool = False
    hints: dict[EndpointId, LoopbackHint] = field(default_factory=dict)
    ag_observed_at: float = 0
    ag_members: dict[str, list[str]] = field(default_factory=dict)


_ROUTES_ADAPTER = TypeAdapter(dict[str, HarnessRoutes])


def decode_harness_routes(value: object) -> dict[str, HarnessRoutes]:
    try:
        return _ROUTES_ADAPTER.validate_python(value)
    except ValidationError:
        return {}


def _endpoint_parts(url: str) -> tuple[str, str, int | None, str] | None:
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not host or any(c.isspace() for c in host):
        return None
    return parts.scheme, "localhost" if host in _LOOPBACK else host, port, parts.path.rstrip("/")


def endpoint_id(url: str) -> str | None:
    """Hash the routing parts of an HTTP(S) URL. Loopback ids are host-scoped by consumers."""
    parts = _endpoint_parts(url)
    if parts is None:
        return None
    scheme, host, port, path = parts
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    canonical = f"{scheme}://{authority}{path}"
    try:
        return "ep-" + hashlib.sha256(canonical.encode()).hexdigest()[:12]
    except UnicodeEncodeError:
        return None


def endpoint_hint(url: str) -> str:
    """Derive a loopback port hint suitable for a route report."""
    parts = _endpoint_parts(url)
    if parts is None:
        return ""
    scheme, host, port, _ = parts
    if host != "localhost":
        return ""
    return f"本机:{port if port is not None else (443 if scheme == 'https' else 80)}"


def _table(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _json_config(path: Path) -> dict[str, Any]:
    try:
        return _table(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _endpoints(urls: Mapping[str, object]) -> dict[str, str]:
    return {
        name: endpoint
        for name, url in urls.items()
        if _PROVIDER_NAME.fullmatch(name)
        and isinstance(url, str)
        and (endpoint := endpoint_id(url))
    }


def _with_endpoints(
    urls: Mapping[str, object], default: str = "default", *, official: bool = False
) -> HarnessRoutes:
    providers = _endpoints(urls)
    hints = {}
    for name, endpoint in providers.items():
        url = urls[name]
        if isinstance(url, str) and (hint := endpoint_hint(url)):
            hints[endpoint] = hint
    return HarnessRoutes(default, providers, official=official, hints=hints)


def codex_routes_from_config(config: Mapping[str, object]) -> HarnessRoutes:
    """Extract normalized Codex routing information from one parsed config dict."""
    from omnigent.onboarding.codex_auth_readiness import effective_codex_model_provider

    default = effective_codex_model_provider(dict(config)) or "openai"
    if not isinstance(default, str) or not _PROVIDER_NAME.fullmatch(default):
        return HarnessRoutes()
    urls = {
        name: _table(value).get("base_url")
        for name, value in _table(config.get("model_providers")).items()
    }
    urls["openai"] = config.get("openai_base_url")
    return _with_endpoints(urls, default, official=default == "openai" and urls["openai"] is None)


def read_harness_routes(product: str, config_home: Path) -> HarnessRoutes:
    """Read only routing values from the named harness's config directory."""
    if product == "codex":
        try:
            config = tomllib.loads((config_home / "config.toml").read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {}
        except (OSError, ValueError):
            return HarnessRoutes()
        return codex_routes_from_config(config)
    if product == "claude":
        ambient = os.environ.get("ANTHROPIC_BASE_URL")
        settings = _json_config(config_home / "settings.json")
        url = ambient or _table(settings.get("env")).get("ANTHROPIC_BASE_URL")
        return _with_endpoints({"default": url}, official=not url)
    if product == "antigravity":
        from omnigent.usage.ag_router import host_members

        observed_at, members = host_members()
        return HarnessRoutes(launcher=True, ag_observed_at=observed_at, ag_members=members)
    if product == "pi":
        providers = _table(_json_config(config_home / "models.json").get("providers"))
        return _with_endpoints(
            {name: _table(value).get("baseUrl") for name, value in providers.items()}
        )
    if product == "opencode":
        from omnigent.harnesses.opencode_native.provider import (
            _strip_jsonc_comments,
            _strip_trailing_commas,
        )

        urls: dict[str, object] = {}
        default = "default"
        for filename in ("config.json", "opencode.json", "opencode.jsonc"):
            try:
                raw = (config_home / filename).read_text(encoding="utf-8")
                config = _table(json.loads(_strip_trailing_commas(_strip_jsonc_comments(raw))))
            except (OSError, ValueError):
                continue
            model = config.get("model")
            if isinstance(model, str):
                prefix, slash, _ = model.partition("/")
                if slash and _PROVIDER_NAME.fullmatch(prefix):
                    default = prefix
            for name, value in _table(config.get("provider")).items():
                options = _table(_table(value).get("options"))
                if "baseURL" in options:
                    urls[name] = options["baseURL"]
        return _with_endpoints(urls, default)
    return HarnessRoutes()


def read_host_routes(configured: Mapping[str, object]) -> dict[str, HarnessRoutes]:
    from omnigent.runtime.instruction_layers import quota_product_for_harness

    home = Path.home()
    directories = {
        "claude": os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude",
        "antigravity": home,
        "pi": os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi" / "agent",
        "opencode": Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "opencode",
    }
    products = {
        quota_product_for_harness(harness)
        for harness, availability in configured.items()
        if availability is True or isinstance(availability, str)
    }
    if "codex" in products:
        from omnigent.inner.codex_executor import _codex_home_config_source_from_env

        directories["codex"] = _codex_home_config_source_from_env()
    return {
        product: read_harness_routes(product, Path(directory))
        for product, directory in directories.items()
        if product in products
    }
