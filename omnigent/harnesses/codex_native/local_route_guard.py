"""Offline consumer guard for qualified models on a local Codex router.

This module inspects only local, non-secret routing metadata so temporary
omissions in a router's ``model/list`` response cannot reset an explicit
qualified pick (``<provider>/<model>``) or silently substitute another model.
Missing rows are inconclusive unless the running relay and on-disk policy
revisions match both before and after reading the allowlist fields.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import threading
import tomllib
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.codex_native.launch_args import codex_config_profile
from omnigent.models.codex_model_vocabulary import codex_reachable_model_slug
from omnigent.native.native_bridge_common import bridge_dir_preparation_lock

if TYPE_CHECKING:
    from omnigent.harnesses.codex_native.app_server import NativeCodexLaunch

_logger = logging.getLogger(__name__)

AUTOMATIC_MODEL_NAMESPACE = "cxrouter"
_DEFAULT_ROUTER_PORT = 15731
_MAX_POLICY_BYTES = 1024 * 1024
_MAX_RELAY_DB_BYTES = 32 * 1024 * 1024
_MAX_BINDING_BYTES = 8192
_REVISION_RE = re.compile(r"^[0-9a-f]{64}$")
_HOST_RUNTIME_FIELDS = frozenset({"port", "bypass", "wired_homes", "export_python"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_OMNIGENT_ZONES = frozenset({"", "omnigent"})
_ROUTE_HOME_MARKERS = ("local-policy.toml", "routes.toml", "relay.db", "current.toml")
_ROUTED_NAMESPACE_RECORD = ".omnigent-routed-namespace.json"
_PICKER_ROUTE_KEYS = frozenset(
    {
        "model",
        "model_catalog_json",
        "openai_base_url",
        "profile",
        "profiles",
        "model_provider",
        "model_providers",
    }
)
_FILE_ATTR_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

AssessmentStatus = Literal[
    "not_applicable",
    "posted",
    "hidden",
    "unverified",
    "unavailable",
    "deleted",
    "invalid_routing",
]


@dataclass(frozen=True)
class _RoutesConfig:
    port: int
    bypass: bool
    host_fields: Mapping[str, object]


@dataclass(frozen=True)
class LocalRouteAllowlist:
    """Allowlist-only snapshot verified against matched disk and running revisions."""

    revision: str
    route_home: Path
    route_enabled: Mapping[str, bool]
    aliases: Mapping[str, str]
    chain: tuple[str, ...]
    reviewer_chain: tuple[str, ...]
    route_reviewer_only: Mapping[str, bool] = field(default_factory=dict)

    @property
    def primary_enabled_routes(self) -> frozenset[str]:
        enabled = {name for name, on in self.route_enabled.items() if on}
        implicit_reviewers = frozenset(self.reviewer_chain) - frozenset(self.chain)
        return frozenset(
            name
            for name in enabled
            if self.route_reviewer_only.get(name) is False
            or (self.route_reviewer_only.get(name) is None and name not in implicit_reviewers)
        )


@dataclass(frozen=True)
class RoutedNamespaceBinding:
    """Per-session namespace resolution saved privately for reopen retarget checks."""

    pick: str
    namespace: str
    kind: Literal["route", "alias"]
    target: str
    route_home: str
    source_home: str
    port: int
    zone: str
    host: str | None = None
    harness: str | None = None
    policy_revision: str | None = None
    readiness_generation: str | None = None
    binding_ref: str | None = None
    snapshot_id: str | None = None
    thread_id: str | None = None
    requested_effort: str | None = None
    resolved_effort: str | None = None
    native_launch_id: str | None = None


@dataclass(frozen=True)
class CodexRoutedModelAssessment:
    """Classification of one qualified model pick under local Codex routing."""

    status: AssessmentStatus
    reason: str
    pick: str | None = None
    namespace: str | None = None
    launched_model: str | None = None
    resolved_target: str | None = None
    target_kind: Literal["route", "alias"] | None = None
    posted: bool = False
    policy_revision: str | None = None
    route_home: Path | None = None
    port: int | None = None
    zone: str | None = None
    readiness_generation: str | None = None
    binding_ref: str | None = None
    snapshot_id: str | None = None
    catalog_generation: str | None = None
    host: str | None = None
    harness: str | None = None
    refusal_class: str | None = None
    resolved_model: str | None = None
    resolved_effort: str | None = None
    effort_choices: tuple[str, ...] = ()
    default_effort: str | None = None
    auto_compact_token_limit: int | None = None

    @property
    def blocks_launch(self) -> bool:
        return self.status in {"unavailable", "deleted", "invalid_routing"}

    @property
    def bound_model_config(self) -> dict[str, int | str]:
        """Codex config for a verified explicit route."""
        if self.binding_ref is None or self.blocks_launch:
            return {}
        config: dict[str, int | str] = {}
        if self.resolved_effort is not None:
            config["model_reasoning_effort"] = self.resolved_effort
        if self.auto_compact_token_limit is not None and self.auto_compact_token_limit > 0:
            config["model_auto_compact_token_limit"] = self.auto_compact_token_limit
        return config


class CodexRoutedModelUnavailableError(OmnigentError, RuntimeError):
    """Raised when a local-routed qualified model cannot safely launch."""

    def __init__(self, assessment: CodexRoutedModelAssessment) -> None:
        self.assessment = assessment
        super().__init__(
            _format_unavailable_message(assessment),
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        )


def _format_unavailable_message(assessment: CodexRoutedModelAssessment) -> str:
    pick = assessment.pick or "selected model"
    namespace = assessment.namespace or "provider"
    if assessment.status == "invalid_routing":
        if assessment.reason == "bypassed":
            return (
                f"Cannot safely launch {pick!r}: local Codex router is bypassed in routes.toml. "
                "Restore routing or explicitly select another model."
            )
        if assessment.reason == "port_mismatch":
            return (
                f"Cannot safely launch {pick!r}: configured Codex base URL port does not match "
                "the local router port. Restore routing or explicitly select another model."
            )
        if assessment.reason == "zone_mismatch":
            return (
                f"Cannot safely launch {pick!r}: configured Codex router zone is not valid "
                "for Omnigent launches. Restore routing or explicitly select another model."
            )
        return (
            f"Cannot safely launch {pick!r}: configured local Codex router URL is invalid. "
            "Restore routing or explicitly select another model."
        )
    if assessment.status == "deleted":
        if assessment.reason == "provider_retired":
            return (
                f"Model {pick!r} is no longer available: provider namespace {namespace!r} "
                "has been retired. Explicitly select another model."
            )
        if assessment.reason == "alias_retired":
            return (
                f"Model {pick!r} is no longer available: alias {namespace!r} has been retired. "
                "Explicitly select another model."
            )
        return (
            f"Model {pick!r} is no longer available: route namespace {namespace!r} has been "
            "removed from the verified local policy. Explicitly select another model."
        )
    if assessment.reason == "binding_write_failed":
        return (
            f"Cannot safely launch {pick!r}: failed to persist the binding for "
            f"{namespace!r}. Free disk space or fix bridge directory permissions and retry."
        )
    if assessment.reason == "binding_unverified":
        return (
            f"Cannot safely launch {pick!r}: the saved provider binding could not be verified. "
            "Restore router resolution and retry."
        )
    if assessment.reason == "binding_mismatch":
        return (
            f"Cannot safely launch {pick!r}: provider binding identity changed since selection. "
            "Explicitly reselect the model to continue."
        )
    if assessment.reason in {"alias_retargeted", "provider_mismatch"}:
        return (
            f"Model {pick!r} requires explicit reselection: alias {namespace!r} now points to "
            "a different target route and will not be migrated automatically."
        )
    if assessment.reason == "thread_route_conflict":
        return (
            f"Cannot launch {pick!r}: this thread is already bound to a different provider route."
        )
    if assessment.reason == "thread_provider_retired":
        return (
            f"Cannot launch {pick!r}: this thread is bound to a retired or missing provider route."
        )
    if assessment.reason in {"quota_stop", "quota_exhausted"}:
        return (
            f"Model {pick!r} is currently unavailable ({assessment.reason}) due to quota floor or "
            "exhaustion. Select another model or wait for recovery."
        )
    if assessment.reason == "model_not_on_route":
        return (
            f"Model {pick!r} is not offered on route {namespace!r} in the verified "
            "complete catalog."
        )
    if assessment.reason == "catalog_unverified":
        return (
            f"Model {pick!r} cannot be verified right now because the route catalog is partial, "
            "filtered, or unverified."
        )
    if assessment.reason in {"identity_conflict", "identity_mismatch", "auth_changed"}:
        return (
            f"Model {pick!r} is unavailable ({assessment.reason}): provider identity verification "
            "failed."
        )
    if assessment.reason in {
        "active_revision_mismatch",
        "policy_revision_mismatch",
        "readiness_generation_mismatch",
    }:
        return (
            f"Model {pick!r} could not be launched ({assessment.reason}): router policy or "
            "readiness changed during validation. Retry or reselect."
        )
    if assessment.reason == "unsupported_effort":
        return f"Requested reasoning effort is not supported for {pick!r}."
    if assessment.reason in {"disabled", "provider_disabled"}:
        label = (
            f"alias {namespace!r} target {assessment.resolved_target!r}"
            if assessment.target_kind == "alias" and assessment.resolved_target
            else f"route {namespace!r}"
        )
        return (
            f"Model {pick!r} is currently unavailable (not deleted): {label} is "
            "disabled in the verified local policy. Re-enable it or select another model."
        )
    if assessment.reason in {"reviewer_only", "route_not_primary"}:
        label = (
            f"alias {namespace!r} target {assessment.resolved_target!r}"
            if assessment.target_kind == "alias" and assessment.resolved_target
            else f"route {namespace!r}"
        )
        return (
            f"Model {pick!r} is currently unavailable (not deleted): {label} is "
            "restricted to reviewer-only use in the verified local policy. Select another model."
        )
    return (
        f"Model {pick!r} is currently unavailable ({assessment.reason}). "
        "Explicitly select another model."
    )


def _is_link_or_reparse(info: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & _FILE_ATTR_REPARSE_POINT)
    )


def _read_regular_bytes(
    path: Path, *, max_bytes: int = _MAX_POLICY_BYTES, require_single_link: bool = True
) -> bytes:
    before = path.lstat()
    if _is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode):
        raise ValueError("unsafe_file")
    if require_single_link and before.st_nlink != 1:
        raise ValueError("unsafe_file")
    if before.st_size > max_bytes:
        raise ValueError("file_too_large")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise
    with handle:
        opened = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(opened.st_mode)
            or (require_single_link and opened.st_nlink != 1)
            or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise ValueError("unsafe_file")
        data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("file_too_large")
        after = os.fstat(handle.fileno())
    after_path = path.lstat()
    if (
        (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
        or (after_path.st_dev, after_path.st_ino, after_path.st_size, after_path.st_mtime_ns)
        != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        or _is_link_or_reparse(after_path)
    ):
        raise ValueError("concurrent_change")
    return data


def _dir_has_marker(directory: Path) -> bool:
    for name in _ROUTE_HOME_MARKERS:
        try:
            (directory / name).lstat()
            return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def resolve_local_route_home(base: Path | None = None) -> tuple[Path | None, bool]:
    """Locate the local router directory, preferring ``.cxrouter`` over ``.codex-route``.

    Never falls back past a symlink, non-directory, or populated ``.cxrouter``.
    Returns ``(path, unsafe)``.
    """
    root = Path.home() if base is None else base
    for name in (".cxrouter", ".codex-route"):
        candidate = root / name
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return candidate, True
        if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            return candidate, True
        if _dir_has_marker(candidate):
            return candidate, False
    return None, False


def _read_routes_config(route_home: Path) -> _RoutesConfig | None:
    path = route_home / "routes.toml"
    try:
        raw = _read_regular_bytes(path)
    except FileNotFoundError:
        return _RoutesConfig(port=_DEFAULT_ROUTER_PORT, bypass=False, host_fields={})
    except (OSError, ValueError):
        return None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    bypass = data.get("bypass", False)
    port = data.get("port", _DEFAULT_ROUTER_PORT)
    if type(bypass) is not bool or type(port) is not int or not 1 <= port <= 65535:
        return None
    host_fields = {key: value for key, value in data.items() if key in _HOST_RUNTIME_FIELDS}
    return _RoutesConfig(port=port, bypass=bypass, host_fields=host_fields)


def parse_loopback_codex_router_url(url: str | None) -> tuple[int, str] | None:
    """Parse ``http://<loopback>:<port>/codex[/<zone>]`` into ``(port, zone)``.

    Returns ``None`` for non-loopback or non-``/codex`` URLs. Raises
    ``ValueError("invalid_router_url")`` for malformed loopback ``/codex`` URLs.
    """
    if not isinstance(url, str) or not url:
        return None
    if "\\" in url or any(ch.isspace() or not ch.isprintable() for ch in url):
        lower = url.lower()
        if lower.startswith("http://") and "/codex" in lower:
            raise ValueError("invalid_router_url")
        return None
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        if url.lower().startswith("http://") and "/codex" in url.lower():
            raise ValueError("invalid_router_url") from exc
        return None
    if parts.scheme.lower() != "http":
        return None
    raw_path = parts.path
    stripped_path = raw_path.rstrip("/")
    looks_like_codex = stripped_path == "/codex" or stripped_path.startswith("/codex/")
    if not looks_like_codex:
        return None
    try:
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        lower_netloc = parts.netloc.lower()
        if any(loop in lower_netloc for loop in _LOOPBACK_HOSTS):
            raise ValueError("invalid_router_url") from exc
        return None
    if not host or host.lower().rstrip(".") not in _LOOPBACK_HOSTS:
        return None
    if (
        parts.username is not None
        or parts.password is not None
        or "?" in url
        or "#" in url
        or "%" in parts.netloc
        or "%" in raw_path
        or port == 0
    ):
        raise ValueError("invalid_router_url")
    segments = stripped_path.split("/")
    if any(seg in {".", ".."} for seg in segments):
        raise ValueError("invalid_router_url")
    zone = "/".join(segments[2:]) if len(segments) > 2 else ""
    effective_port = 80 if port is None else port
    return effective_port, zone


def _override_model_provider(config_overrides: Sequence[str]) -> str | None:
    for override in config_overrides:
        if override.startswith("model_provider="):
            raw_value = override.removeprefix("model_provider=")
            try:
                decoded = json.loads(raw_value)
            except ValueError:
                return None
            if isinstance(decoded, str) and decoded:
                return decoded
    return None


def _override_provider_base_url(config_overrides: Sequence[str]) -> str | None:
    for override in config_overrides:
        _, sep, table = override.partition("=")
        if not sep or not override.startswith("model_providers."):
            continue
        marker = "base_url="
        index = table.find(marker)
        if index < 0:
            continue
        decoder = json.JSONDecoder()
        try:
            base_url, _ = decoder.raw_decode(table[index + len(marker) :])
        except ValueError:
            continue
        if isinstance(base_url, str):
            return base_url
    return None


def _read_optional_toml_dict(path: Path) -> dict[str, Any] | None:
    try:
        raw = _read_regular_bytes(path, require_single_link=False)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _merge_dict_inplace(target: MutableMapping[str, Any], overlay: Mapping[str, Any]) -> None:
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), MutableMapping):
            _merge_dict_inplace(target[key], value)
        else:
            target[key] = dict(value) if isinstance(value, Mapping) else value


def _apply_current_route_overlay(document: dict[str, Any], route_home: Path) -> None:
    route_data = _read_optional_toml_dict(route_home / "current.toml")
    if not route_data:
        return
    for key, value in route_data.items():
        if key in _PICKER_ROUTE_KEYS:
            document[key] = dict(value) if isinstance(value, Mapping) else value
    removals = route_data.get("remove")
    if isinstance(removals, list):
        for dotted in removals:
            if not isinstance(dotted, str):
                continue
            parts = dotted.split(".")
            if not parts or parts[0] not in _PICKER_ROUTE_KEYS:
                continue
            parent: Any = document
            for part in parts[:-1]:
                if not isinstance(parent, MutableMapping):
                    break
                parent = parent.get(part)
            else:
                if isinstance(parent, MutableMapping):
                    parent.pop(parts[-1], None)


def _effective_provider_name(config: Mapping[str, Any], pinned_provider: str | None) -> str:
    if pinned_provider is not None:
        return pinned_provider
    raw_provider = config.get("model_provider")
    return raw_provider if isinstance(raw_provider, str) and raw_provider else "openai"


def _base_url_from_config_dict(
    config: Mapping[str, Any], pinned_provider: str | None
) -> str | None:
    provider = _effective_provider_name(config, pinned_provider)
    if provider == "openai":
        openai_url = config.get("openai_base_url")
        if isinstance(openai_url, str) and openai_url:
            return openai_url
    providers = config.get("model_providers")
    if isinstance(providers, Mapping):
        table = providers.get(provider)
        if isinstance(table, Mapping):
            base_url = table.get("base_url")
            if isinstance(base_url, str) and base_url:
                return base_url
    return None


def _apply_profile_overlay(
    config: dict[str, Any],
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str],
) -> None:
    try:
        profile = codex_config_profile(terminal_launch_args)
    except ValueError:
        profile = None
    if not profile:
        return
    overlay = _read_optional_toml_dict(source_home / f"{profile}.config.toml")
    if not overlay:
        profiles = config.get("profiles")
        inline = profiles.get(profile) if isinstance(profiles, Mapping) else None
        overlay = dict(inline) if isinstance(inline, Mapping) else None
    if isinstance(overlay, Mapping):
        _merge_dict_inplace(config, overlay)


def _resolve_effective_codex_config_and_provider(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    base: Path | None = None,
) -> tuple[str | None, str | None]:
    if launch.profile is not None:
        return None, None
    override_url = _override_provider_base_url(launch.config_overrides)
    pinned_provider = _override_model_provider(launch.config_overrides)
    if override_url is not None:
        return pinned_provider or "openai", override_url
    if codex_home is not None:
        private_config = _read_optional_toml_dict(codex_home / "config.toml")
        if private_config:
            merged = dict(private_config)
            _apply_profile_overlay(
                merged, source_home=source_home, terminal_launch_args=terminal_launch_args
            )
            return (
                _effective_provider_name(merged, pinned_provider),
                _base_url_from_config_dict(merged, pinned_provider),
            )
        if private_config is None:
            return None, None
    config = _read_optional_toml_dict(source_home / "config.toml")
    if config is None:
        return None, None
    route_home, unsafe = resolve_local_route_home(base)
    if route_home is not None and not unsafe:
        _apply_current_route_overlay(config, route_home)
    _apply_profile_overlay(
        config, source_home=source_home, terminal_launch_args=terminal_launch_args
    )
    return (
        _effective_provider_name(config, pinned_provider),
        _base_url_from_config_dict(config, pinned_provider),
    )


def resolve_effective_codex_provider_identity(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    base: Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve ``(provider, base_url)`` without probing or reading credentials."""
    return _resolve_effective_codex_config_and_provider(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        codex_home=codex_home,
        base=base,
    )


def resolve_effective_codex_base_url(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    base: Path | None = None,
) -> str | None:
    """Resolve the effective base URL without probing or reading credentials."""
    _provider, url = _resolve_effective_codex_config_and_provider(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        codex_home=codex_home,
        base=base,
    )
    return url


def read_codex_home_provider_identity(
    codex_home: Path,
) -> tuple[str | None, str | None, bool]:
    """Read ``(provider, base_url, readable)`` from an existing session ``config.toml``."""
    config_path = codex_home / "config.toml"
    try:
        raw = _read_regular_bytes(config_path, require_single_link=False)
    except (FileNotFoundError, OSError, ValueError):
        return None, None, False
    try:
        private_config = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, ValueError, RecursionError):
        return None, None, False
    if not isinstance(private_config, dict):
        return None, None, False
    return (
        _effective_provider_name(private_config, None),
        _base_url_from_config_dict(private_config, None),
        True,
    )


def read_codex_home_base_url(codex_home: Path) -> tuple[str | None, bool]:
    """Read ``(base_url, readable)`` from a materialized session ``config.toml`` only."""
    _provider, url, ok = read_codex_home_provider_identity(codex_home)
    return url, ok


def resolve_codex_home_base_url(codex_home: Path) -> str | None:
    """Read the effective base URL from a materialized session ``config.toml`` only."""
    url, _ok = read_codex_home_base_url(codex_home)
    return url


def is_local_codex_router_url(url: str | None) -> bool:
    """Return ``True`` when *url* targets (or is a malformed) loopback ``/codex`` router."""
    try:
        return parse_loopback_codex_router_url(url) is not None
    except ValueError:
        return True


def is_local_codex_router_launch(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    base: Path | None = None,
) -> bool:
    """Return ``True`` when *launch* targets a local loopback ``/codex`` router."""
    if launch.profile is not None:
        return False
    route_home, _unsafe = resolve_local_route_home(base)
    if route_home is None:
        return False
    url = resolve_effective_codex_base_url(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        codex_home=codex_home,
        base=base,
    )
    return is_local_codex_router_url(url)


def resolve_local_router_context(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    base: Path | None = None,
) -> tuple[Path, int, str] | None:
    """Return ``(route_home, port, zone)`` for an active non-bypassed Omnigent local router."""
    if launch.profile is not None:
        return None
    route_home, unsafe = resolve_local_route_home(base)
    if route_home is None or unsafe:
        return None
    url = resolve_effective_codex_base_url(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        codex_home=codex_home,
        base=base,
    )
    try:
        parsed = parse_loopback_codex_router_url(url)
    except ValueError:
        return None
    if parsed is None:
        return None
    port, zone = parsed
    routes_cfg = _read_routes_config(route_home)
    if routes_cfg is None or routes_cfg.bypass or port != routes_cfg.port:
        return None
    if zone not in _ALLOWED_OMNIGENT_ZONES:
        return None
    return route_home, port, zone


def _compute_local_policy_revision(
    route_home: Path, record: dict[str, Any], host_fields: Mapping[str, object]
) -> str | None:
    try:
        payload = json.dumps(
            [str(route_home.absolute()), record, dict(host_fields), None],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_revision_lock = threading.Lock()
_last_revision: tuple[tuple[object, ...], str] | None = None


def _revision_key(route_home: Path) -> tuple[object, ...] | None:
    parts: list[object] = [route_home.absolute()]
    for name in ("", "relay.db", "relay.db-wal"):
        try:
            info = (route_home / name).lstat()
        except FileNotFoundError:
            if name == "relay.db-wal":
                parts.append(None)
                continue
            return None
        except OSError:
            return None
        if _is_link_or_reparse(info) or (
            (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > _MAX_RELAY_DB_BYTES
            )
            if name
            else not stat.S_ISDIR(info.st_mode)
        ):
            return None
        parts.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return tuple(parts)


def _read_running_local_policy_revision(route_home: Path) -> str | None:
    # Concurrent picker probes share one private snapshot. Never retain DB
    # bytes, cache failures or reuse a revision after DB/WAL replacement.
    global _last_revision
    with _revision_lock:
        key = _revision_key(route_home)
        if key is None:
            _last_revision = None
            return None
        if _last_revision is not None and _last_revision[0] == key:
            return _last_revision[1]
        _last_revision = None
        revision = _read_revision_snapshot(route_home)
        if revision is None or _revision_key(route_home) != key:
            return None
        _last_revision = key, revision
        return revision


def _read_revision_snapshot(route_home: Path) -> str | None:
    db_path = route_home / "relay.db"
    wal_path = route_home / "relay.db-wal"
    try:
        dir_before = route_home.lstat()
        db_before = db_path.lstat()
    except OSError:
        return None
    if (
        _is_link_or_reparse(dir_before)
        or not stat.S_ISDIR(dir_before.st_mode)
        or _is_link_or_reparse(db_before)
        or not stat.S_ISREG(db_before.st_mode)
        or db_before.st_nlink != 1
    ):
        return None
    try:
        db_bytes = _read_regular_bytes(
            db_path, max_bytes=_MAX_RELAY_DB_BYTES, require_single_link=True
        )
    except (OSError, ValueError):
        return None
    try:
        wal_bytes: bytes | None = _read_regular_bytes(
            wal_path, max_bytes=_MAX_RELAY_DB_BYTES, require_single_link=True
        )
    except FileNotFoundError:
        wal_bytes = None
    except (OSError, ValueError):
        return None
    try:
        dir_after = route_home.lstat()
        db_after = db_path.lstat()
    except OSError:
        return None
    if (
        _is_link_or_reparse(dir_after)
        or not stat.S_ISDIR(dir_after.st_mode)
        or (dir_after.st_dev, dir_after.st_ino) != (dir_before.st_dev, dir_before.st_ino)
        or _is_link_or_reparse(db_after)
        or not stat.S_ISREG(db_after.st_mode)
        or db_after.st_nlink != 1
        or (db_after.st_dev, db_after.st_ino, db_after.st_size, db_after.st_mtime_ns)
        != (db_before.st_dev, db_before.st_ino, db_before.st_size, db_before.st_mtime_ns)
    ):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="omnigent-relay-ro-") as tmp_dir:
            os.chmod(tmp_dir, 0o700)
            priv_db = Path(tmp_dir) / "relay.db"
            priv_db.write_bytes(db_bytes)
            if wal_bytes is not None:
                (Path(tmp_dir) / "relay.db-wal").write_bytes(wal_bytes)
            with contextlib.closing(sqlite3.connect(priv_db, timeout=0.1)) as conn:
                row = conn.execute(
                    "SELECT value FROM runtime WHERE key = 'local_policy_revision'"
                ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    try:
        dir_final = route_home.lstat()
        db_final = db_path.lstat()
    except OSError:
        return None
    if (
        _is_link_or_reparse(dir_final)
        or not stat.S_ISDIR(dir_final.st_mode)
        or (dir_final.st_dev, dir_final.st_ino) != (dir_before.st_dev, dir_before.st_ino)
        or _is_link_or_reparse(db_final)
        or not stat.S_ISREG(db_final.st_mode)
        or db_final.st_nlink != 1
        or (db_final.st_dev, db_final.st_ino, db_final.st_size, db_final.st_mtime_ns)
        != (db_before.st_dev, db_before.st_ino, db_before.st_size, db_before.st_mtime_ns)
    ):
        return None
    if row is None or not isinstance(row[0], str):
        return None
    try:
        decoded = json.loads(row[0])
    except (ValueError, RecursionError):
        return None
    if isinstance(decoded, str) and _REVISION_RE.fullmatch(decoded):
        return decoded
    return None


def _read_disk_policy_snapshot(
    route_home: Path,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Read ``local-policy.toml`` and compute its revision without parsing secrets."""
    policy_path = route_home / "local-policy.toml"
    try:
        raw = _read_regular_bytes(policy_path)
    except FileNotFoundError:
        return None, None, "legacy_policy"
    except (OSError, ValueError):
        return None, None, "policy_unavailable"
    try:
        record = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError, ValueError, RecursionError):
        return None, None, "policy_invalid"
    if not isinstance(record, dict) or type(record.get("schema")) is not int:
        return None, None, "policy_invalid"
    if record["schema"] != 1:
        return None, None, "legacy_policy"
    if "policy" not in record:
        return None, None, "legacy_policy"
    if not isinstance(record["policy"], dict):
        return None, None, "policy_invalid"
    routes_cfg = _read_routes_config(route_home)
    if routes_cfg is None:
        return None, None, "routes_config_unreadable"
    disk_rev = _compute_local_policy_revision(route_home, record, routes_cfg.host_fields)
    if disk_rev is None:
        return None, None, "policy_invalid"
    return record["policy"], disk_rev, "ok"


def _extract_allowlist(
    policy: Mapping[str, Any], *, revision: str, route_home: Path
) -> LocalRouteAllowlist | None:
    """Extract only route names/enabled/reviewer_only flags, aliases, chain, and reviewer_chain."""
    routes_raw = policy.get("routes")
    if not isinstance(routes_raw, Mapping):
        return None
    route_enabled: dict[str, bool] = {}
    route_reviewer_only: dict[str, bool] = {}
    for name, row in routes_raw.items():
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(row, Mapping)
            or type(row.get("enabled")) is not bool
        ):
            return None
        if "reviewer_only" in row:
            if type(row["reviewer_only"]) is not bool:
                return None
            route_reviewer_only[name] = row["reviewer_only"]
        route_enabled[name] = row["enabled"]
    aliases_raw = policy.get("aliases", {})
    if not isinstance(aliases_raw, Mapping):
        return None
    aliases: dict[str, str] = {}
    for alias, target in aliases_raw.items():
        if not isinstance(alias, str) or not alias or not isinstance(target, str) or not target:
            return None
        aliases[alias] = target
    chain_raw = policy.get("chain")
    if not isinstance(chain_raw, list) or not all(
        isinstance(item, str) and bool(item) for item in chain_raw
    ):
        return None
    if any(route_reviewer_only.get(item) is True for item in chain_raw):
        return None
    reviewer_raw = policy.get("reviewer_chain", [])
    if reviewer_raw is None:
        reviewer_chain: tuple[str, ...] = ()
    elif isinstance(reviewer_raw, list) and all(
        isinstance(item, str) and bool(item) for item in reviewer_raw
    ):
        reviewer_chain = tuple(reviewer_raw)
    else:
        return None
    return LocalRouteAllowlist(
        revision=revision,
        route_home=route_home,
        route_enabled=route_enabled,
        aliases=aliases,
        chain=tuple(chain_raw),
        reviewer_chain=reviewer_chain,
        route_reviewer_only=route_reviewer_only,
    )


def read_verified_local_route_allowlist(
    route_home: Path,
) -> tuple[LocalRouteAllowlist | None, str]:
    """Read allowlist metadata only when disk and running revisions match and stay stable."""
    policy, disk_rev_1, status = _read_disk_policy_snapshot(route_home)
    if policy is None or disk_rev_1 is None:
        return None, status
    running_rev_1 = _read_running_local_policy_revision(route_home)
    if running_rev_1 is None:
        return None, "policy_unavailable"
    if disk_rev_1 != running_rev_1:
        return None, "revision_mismatch"
    allowlist = _extract_allowlist(policy, revision=disk_rev_1, route_home=route_home)
    if allowlist is None:
        return None, "policy_invalid"
    _policy_2, disk_rev_2, status_2 = _read_disk_policy_snapshot(route_home)
    running_rev_2 = _read_running_local_policy_revision(route_home)
    if status_2 != "ok" or disk_rev_2 != disk_rev_1 or running_rev_2 != running_rev_1:
        return None, "recheck_changed"
    return allowlist, "verified"


def verified_local_policy_catalog_revision(
    launch: NativeCodexLaunch,
    *,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    base: Path | None = None,
) -> str | None:
    """Return the verified local policy revision only for a valid local-router launch."""
    if launch.profile is not None:
        return None
    route_home, unsafe = resolve_local_route_home(base)
    if route_home is None or unsafe:
        return None
    url = resolve_effective_codex_base_url(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        base=base,
    )
    try:
        parsed = parse_loopback_codex_router_url(url)
    except ValueError:
        return None
    if parsed is None:
        return None
    port, zone = parsed
    routes_cfg = _read_routes_config(route_home)
    if routes_cfg is None or routes_cfg.bypass or port != routes_cfg.port:
        return None
    if zone not in _ALLOWED_OMNIGENT_ZONES:
        return None
    allowlist, _reason = read_verified_local_route_allowlist(route_home)
    return allowlist.revision if allowlist is not None else None


def read_routed_namespace_binding(bridge_dir: Path) -> RoutedNamespaceBinding | None:
    """Read the session's private namespace binding record, if present and valid."""
    path = bridge_dir / _ROUTED_NAMESPACE_RECORD
    try:
        raw = _read_regular_bytes(path, max_bytes=_MAX_BINDING_BYTES)
        data = json.loads(raw.decode("utf-8"))
    except (FileNotFoundError, OSError, UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    kind = data.get("kind")
    port = data.get("port")
    if (
        not isinstance(data.get("pick"), str)
        or not isinstance(data.get("namespace"), str)
        or kind not in {"route", "alias"}
        or not isinstance(data.get("target"), str)
        or not isinstance(data.get("route_home"), str)
        or not isinstance(data.get("source_home"), str)
        or type(port) is not int
        or not isinstance(data.get("zone"), str)
    ):
        return None

    def _opt_str(key: str) -> str | None:
        val = data.get(key)
        return val if isinstance(val, str) and val else None

    return RoutedNamespaceBinding(
        pick=data["pick"],
        namespace=data["namespace"],
        kind=kind,
        target=data["target"],
        route_home=data["route_home"],
        source_home=data["source_home"],
        port=port,
        zone=data["zone"],
        host=_opt_str("host"),
        harness=_opt_str("harness"),
        policy_revision=_opt_str("policy_revision"),
        readiness_generation=_opt_str("readiness_generation"),
        binding_ref=_opt_str("binding_ref"),
        snapshot_id=_opt_str("snapshot_id"),
        thread_id=_opt_str("thread_id"),
        requested_effort=_opt_str("requested_effort"),
        resolved_effort=_opt_str("resolved_effort"),
        native_launch_id=_opt_str("native_launch_id"),
    )


def write_routed_namespace_binding(
    bridge_dir: Path,
    binding: RoutedNamespaceBinding,
    *,
    expected_binding: RoutedNamespaceBinding | None = None,
) -> bool:
    """Persist a binding, optionally requiring the previous binding to still match."""
    path = bridge_dir / _ROUTED_NAMESPACE_RECORD
    doc: dict[str, Any] = {
        "pick": binding.pick,
        "namespace": binding.namespace,
        "kind": binding.kind,
        "target": binding.target,
        "route_home": binding.route_home,
        "source_home": binding.source_home,
        "port": binding.port,
        "zone": binding.zone,
    }
    for key in (
        "host",
        "harness",
        "policy_revision",
        "readiness_generation",
        "binding_ref",
        "snapshot_id",
        "thread_id",
        "requested_effort",
        "resolved_effort",
        "native_launch_id",
    ):
        value = getattr(binding, key)
        if isinstance(value, str) and value:
            doc[key] = value
    payload = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    tmp_name: str | None = None
    try:
        with bridge_dir_preparation_lock(bridge_dir):
            if (
                expected_binding is not None
                and read_routed_namespace_binding(bridge_dir) != expected_binding
            ):
                return False
            bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(bridge_dir), prefix=".routed-ns.", suffix=".tmp"
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
            os.replace(tmp_name, path)
            tmp_name = None
        return True
    except OSError:
        _logger.warning("could not persist routed namespace binding", exc_info=True)
        return False
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def clear_routed_namespace_binding(
    bridge_dir: Path, *, expected_binding: RoutedNamespaceBinding | None = None
) -> None:
    """Clear a binding, optionally requiring it to still match under the write lock."""
    path = bridge_dir / _ROUTED_NAMESPACE_RECORD
    try:
        if not bridge_dir.is_dir():
            return
        with bridge_dir_preparation_lock(bridge_dir):
            if (
                expected_binding is not None
                and read_routed_namespace_binding(bridge_dir) != expected_binding
            ):
                return
            path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            _logger.debug("could not clear routed namespace binding", exc_info=True)


def backfill_routed_namespace_binding_thread_id(
    bridge_dir: Path,
    thread_id: str,
    *,
    expected_binding: RoutedNamespaceBinding,
) -> bool:
    """Attach a discovered thread to the binding persisted by its launch."""
    if not isinstance(thread_id, str) or not thread_id:
        return False
    return write_routed_namespace_binding(
        bridge_dir,
        replace(expected_binding, thread_id=thread_id),
        expected_binding=expected_binding,
    )


def _split_qualified_pick(pick: str) -> tuple[str, str] | None:
    namespace, sep, model = pick.partition("/")
    if not sep or not namespace.strip() or not model.strip() or namespace != namespace.strip():
        return None
    return namespace, model


def _classify_target(
    *,
    pick: str,
    namespace: str,
    allowlist: LocalRouteAllowlist,
    matching_prior: RoutedNamespaceBinding | None,
    is_posted: bool,
    route_home: Path,
    port: int,
    zone: str,
    allow_alias_reselect: bool = False,
) -> CodexRoutedModelAssessment:
    """Classify one route or alias namespace against a verified allowlist."""

    def _result(
        status: AssessmentStatus,
        reason: str,
        *,
        launched_model: str | None = None,
        target_kind: Literal["route", "alias"] | None = None,
        resolved_target: str | None = None,
    ) -> CodexRoutedModelAssessment:
        return CodexRoutedModelAssessment(
            status=status,
            reason=reason,
            pick=pick,
            namespace=namespace,
            launched_model=launched_model,
            resolved_target=resolved_target,
            target_kind=target_kind,
            posted=is_posted,
            policy_revision=allowlist.revision,
            route_home=route_home,
            port=port,
            zone=zone,
        )

    if namespace in allowlist.route_enabled:
        target_kind: Literal["route", "alias"] = "route"
        target = namespace
    elif namespace in allowlist.aliases:
        target_kind = "alias"
        target = allowlist.aliases[namespace]
    else:
        return _result("deleted", "namespace_deleted")
    if (
        not allow_alias_reselect
        and matching_prior is not None
        and (
            (target_kind == "alias" and matching_prior.target != target)
            or (
                target_kind == "route"
                and matching_prior.kind == "alias"
                and matching_prior.target != target
            )
        )
    ):
        return _result(
            "unavailable",
            "alias_retargeted",
            target_kind=target_kind,
            resolved_target=target,
        )
    if target not in allowlist.route_enabled:
        return _result(
            "deleted",
            "alias_target_deleted",
            target_kind=target_kind,
            resolved_target=target,
        )
    if not allowlist.route_enabled[target]:
        return _result(
            "unavailable",
            "disabled",
            target_kind=target_kind,
            resolved_target=target,
        )
    if target not in allowlist.primary_enabled_routes:
        return _result(
            "unavailable",
            "reviewer_only",
            target_kind=target_kind,
            resolved_target=target,
        )
    return _result(
        "posted" if is_posted else "hidden",
        "valid_alias" if target_kind == "alias" else "temporarily_omitted",
        launched_model=pick,
        target_kind=target_kind,
        resolved_target=target,
    )


def assess_codex_routed_model_pick(
    pick: str,
    *,
    launch: NativeCodexLaunch,
    source_home: Path,
    terminal_launch_args: Sequence[str] = (),
    codex_home: Path | None = None,
    bridge_dir: Path | None = None,
    posted_rows: Sequence[Mapping[str, Any]] | None = None,
    base: Path | None = None,
    harness: str = "codex-native",
    effort: str | None = None,
    thread_id: str | None = None,
    expected_host: str | None = None,
    expected_harness: str | None = None,
    expected_policy_revision: str | None = None,
    expected_readiness_generation: str | None = None,
    expected_binding_ref: str | None = None,
    expected_provider: str | None = None,
    use_kit_resolve: bool = True,
    allow_alias_reselect: bool = False,
) -> CodexRoutedModelAssessment:
    """Classify *pick* against the current local Codex router and verified policy."""
    split = _split_qualified_pick(pick)
    if split is None or launch.profile is not None:
        return CodexRoutedModelAssessment(status="not_applicable", reason="non_qualified")
    namespace, _model = split
    prior = read_routed_namespace_binding(bridge_dir) if bridge_dir is not None else None
    binding_required = bool(
        expected_binding_ref or (prior and prior.namespace == namespace and prior.binding_ref)
    )
    unverified_binding = (
        CodexRoutedModelAssessment(
            status="unavailable",
            reason="binding_unverified",
            pick=pick,
            namespace=namespace,
        )
        if binding_required
        else None
    )
    route_home, unsafe = resolve_local_route_home(base)
    if route_home is None:
        return unverified_binding or CodexRoutedModelAssessment(
            status="not_applicable", reason="no_local_router"
        )
    url = resolve_effective_codex_base_url(
        launch,
        source_home=source_home,
        terminal_launch_args=terminal_launch_args,
        codex_home=codex_home,
        base=base,
    )
    if url is None:
        return unverified_binding or CodexRoutedModelAssessment(
            status="not_applicable",
            reason="no_router_url" if unsafe else "non_local_url",
        )
    try:
        parsed = parse_loopback_codex_router_url(url)
    except ValueError:
        return CodexRoutedModelAssessment(
            status="invalid_routing",
            reason="invalid_router_url",
            pick=pick,
            namespace=namespace,
            route_home=route_home,
        )
    if parsed is None:
        return unverified_binding or CodexRoutedModelAssessment(
            status="not_applicable", reason="non_local_url"
        )
    port, zone = parsed
    if zone not in _ALLOWED_OMNIGENT_ZONES:
        return CodexRoutedModelAssessment(
            status="invalid_routing",
            reason="zone_mismatch",
            pick=pick,
            namespace=namespace,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    is_posted = bool(posted_rows and codex_reachable_model_slug(pick, posted_rows) is not None)
    if unsafe:
        return unverified_binding or CodexRoutedModelAssessment(
            status="unverified",
            reason="unsafe_route_home",
            pick=pick,
            namespace=namespace,
            launched_model=pick,
            posted=is_posted,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    routes_cfg = _read_routes_config(route_home)
    if routes_cfg is None:
        return unverified_binding or CodexRoutedModelAssessment(
            status="posted" if is_posted else "unverified",
            reason="routes_config_unreadable",
            pick=pick,
            namespace=namespace,
            launched_model=pick,
            posted=is_posted,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    if routes_cfg.bypass:
        return CodexRoutedModelAssessment(
            status="invalid_routing",
            reason="bypassed",
            pick=pick,
            namespace=namespace,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    if port != routes_cfg.port:
        return CodexRoutedModelAssessment(
            status="invalid_routing",
            reason="port_mismatch",
            pick=pick,
            namespace=namespace,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    if namespace == AUTOMATIC_MODEL_NAMESPACE:
        return CodexRoutedModelAssessment(
            status="posted" if is_posted else "hidden",
            reason="auto_route",
            pick=pick,
            namespace=namespace,
            launched_model=pick,
            posted=is_posted,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    matching_prior = (
        prior
        if prior is not None
        and prior.namespace == namespace
        and prior.route_home == str(route_home.absolute())
        else None
    )
    if (
        unverified_binding is not None
        and prior
        and prior.namespace == namespace
        and matching_prior is None
    ):
        return unverified_binding
    if use_kit_resolve:
        from omnigent.harnesses.codex_native.kit_cx_catalog import (
            kit_cx_capabilities,
            resolve_kit_cx_selection,
        )

        caps = kit_cx_capabilities()
        if caps.resolve:
            prior_for_lock = (
                matching_prior
                if matching_prior is not None
                and not (allow_alias_reselect and matching_prior.kind == "alias")
                else None
            )
            eff_expected_host = expected_host or (prior_for_lock.host if prior_for_lock else None)
            eff_expected_harness = expected_harness or (
                prior_for_lock.harness if prior_for_lock else None
            )
            eff_expected_provider = expected_provider or (
                prior_for_lock.target if prior_for_lock else None
            )
            eff_expected_binding = expected_binding_ref or (
                prior_for_lock.binding_ref if prior_for_lock else None
            )
            outcome = resolve_kit_cx_selection(
                route_home,
                model=pick,
                harness=harness,
                effort=effort,
                thread_id=thread_id,
                expected_host=eff_expected_host,
                expected_harness=eff_expected_harness,
                expected_policy_revision=expected_policy_revision,
                expected_readiness_generation=expected_readiness_generation,
                expected_binding_ref=eff_expected_binding,
                expected_provider=eff_expected_provider,
                command=caps.command,
            )
            if (
                outcome.ok
                and outcome.provider is not None
                and (not eff_expected_binding or outcome.binding_ref == eff_expected_binding)
            ):
                target_kind: Literal["route", "alias"] = "alias" if outcome.alias else "route"
                return CodexRoutedModelAssessment(
                    status="posted" if is_posted else "hidden",
                    reason="valid_alias" if target_kind == "alias" else "kit_resolved",
                    pick=pick,
                    namespace=namespace,
                    launched_model=pick,
                    resolved_target=outcome.provider,
                    target_kind=target_kind,
                    posted=is_posted,
                    policy_revision=outcome.policy_revision,
                    route_home=route_home,
                    port=port,
                    zone=zone,
                    readiness_generation=outcome.readiness_generation,
                    binding_ref=outcome.binding_ref,
                    snapshot_id=outcome.snapshot_id,
                    catalog_generation=outcome.catalog_generation,
                    host=outcome.host,
                    harness=outcome.harness,
                    resolved_model=outcome.effective_model,
                    resolved_effort=outcome.effort,
                    effort_choices=outcome.effort_choices,
                    default_effort=outcome.default_effort,
                    auto_compact_token_limit=outcome.effective_limits.get(
                        "auto_compact_token_limit"
                    ),
                )
            refusal_status: AssessmentStatus = (
                "deleted"
                if outcome.reason in {"provider_retired", "alias_retired", "route_missing"}
                else "unavailable"
            )
            return CodexRoutedModelAssessment(
                status=refusal_status,
                reason=outcome.reason
                or ("binding_unverified" if outcome.ok else "resolve_refused"),
                pick=pick,
                namespace=namespace,
                launched_model=None,
                posted=is_posted,
                route_home=route_home,
                port=port,
                zone=zone,
                host=eff_expected_host,
                harness=harness,
                refusal_class=outcome.refusal_class,
            )
    if unverified_binding is not None:
        return unverified_binding
    allowlist, policy_reason = read_verified_local_route_allowlist(route_home)
    if allowlist is None:
        return CodexRoutedModelAssessment(
            status="posted" if is_posted else "unverified",
            reason=policy_reason,
            pick=pick,
            namespace=namespace,
            launched_model=pick,
            posted=is_posted,
            route_home=route_home,
            port=port,
            zone=zone,
        )
    return _classify_target(
        pick=pick,
        namespace=namespace,
        allowlist=allowlist,
        matching_prior=matching_prior,
        is_posted=is_posted,
        route_home=route_home,
        port=port,
        zone=zone,
        allow_alias_reselect=allow_alias_reselect,
    )
