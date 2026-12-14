"""Refresh private Codex permission defaults and digest-pinned policy leaves."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import tomlkit
import tomlkit.exceptions
import yaml

from omnigent._platform import IS_WINDOWS
from omnigent.config import load_global_config
from omnigent.harnesses.codex_native.launch_args import absolute_codex_path
from omnigent.util.codex_home_lock import ConfigChanged, config_writer, had_config, replace_config

_logger = logging.getLogger(__name__)
_LEAF = "auto_review.extra_policy"
_STANCE_KEYS = ("approval_policy", "sandbox_mode", "approvals_reviewer", "default_permissions")
_CONTEXT_LIMIT_KEYS = ("model_context_window", "model_auto_compact_token_limit")
_BUILTIN_PERMISSION_PROFILES = frozenset({":read-only", ":workspace", ":danger-full-access"})
SyncResult = Literal["created", "unchanged", "updated", "conflict"]


def _read_codex_route_file(filename: str) -> bytes | None:
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    for directory in (".cxrouter", ".codex-route"):
        route_dir = Path.home() / directory
        try:
            route_dir.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(route_dir.stat().st_mode):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(route_dir))
        path = route_dir / filename
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        fd = os.open(path, open_flags)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError(errno.EINVAL, "Route config must be a regular file", str(path))
            return handle.read()
    return None


def read_codex_current_route_bytes() -> bytes | None:
    return _read_codex_route_file("current.toml")


def codex_omnigent_zone_base_url() -> str | None:
    try:
        content = _read_codex_route_file("routes.toml")
        if content is None:
            return None
        data = tomllib.loads(content.decode("utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, ValueError) as exc:
        _logger.warning("Codex routes config skipped: %s", type(exc).__name__)
        return None
    bypass = data.get("bypass", False)
    if type(bypass) is not bool:
        _logger.warning("Codex routes config skipped: invalid bypass")
        return None
    port = data.get("port", 15731)
    if type(port) is not int or not 1 <= port <= 65535:
        _logger.warning("Codex routes config skipped: invalid port")
        return None
    if bypass:
        return None
    return f"http://127.0.0.1:{port}/codex"


def apply_codex_omnigent_zone(document: MutableMapping) -> bool:
    base_url = codex_omnigent_zone_base_url()
    if base_url is None:
        return False
    layers: list[MutableMapping] = [document]
    profiles = document.get("profiles")
    if isinstance(profiles, MutableMapping):
        layers.extend(
            profile for profile in profiles.values() if isinstance(profile, MutableMapping)
        )
    changed = False
    for layer in layers:
        url = layer.get("openai_base_url")
        if isinstance(url, str) and url.rstrip("/") == base_url:
            layer["openai_base_url"] = f"{base_url}/omnigent"
            changed = True
    return changed


def drop_usage_metrics_exporter(document: MutableMapping) -> bool:
    """Suppress this server's usage export in a managed copy, including profiles."""
    server = (
        os.environ.get("RUNNER_SERVER_URL")
        or os.environ.get("OMNIGENT_SERVER")
        or load_global_config().get("server")
    )
    if not isinstance(server, str) or not server:
        return False
    target = urlsplit(server)
    expected_path = target.path.rstrip("/") + "/v1/me/usage/otlp/v1/metrics"
    layers: list[MutableMapping] = [document]
    profiles = document.get("profiles")
    if isinstance(profiles, MutableMapping):
        layers.extend(
            profile for profile in profiles.values() if isinstance(profile, MutableMapping)
        )
    changed = False
    for layer in layers:
        otel = layer.get("otel")
        if not isinstance(otel, MutableMapping):
            continue
        exporter = otel.get("metrics_exporter")
        if not isinstance(exporter, MutableMapping):
            continue
        for options in exporter.values():
            endpoint = options.get("endpoint") if isinstance(options, MutableMapping) else None
            if not isinstance(endpoint, str):
                continue
            address = urlsplit(endpoint)
            if (
                address.scheme == target.scheme
                and address.hostname == target.hostname
                and (address.port or (443 if address.scheme == "https" else 80))
                == (target.port or (443 if target.scheme == "https" else 80))
                and address.path.rstrip("/") == expected_path
            ):
                otel.pop("metrics_exporter", None)
                changed = True
                break
    return changed


def normalize_codex_catalog_paths(document: MutableMapping, source_home: Path) -> bool:
    """Keep base and inline-profile catalogs anchored to the copied config's home."""
    layers: list[MutableMapping] = [document]
    profiles = document.get("profiles")
    if isinstance(profiles, MutableMapping):
        layers.extend(
            profile for profile in profiles.values() if isinstance(profile, MutableMapping)
        )
    changed = False
    for layer in layers:
        catalog = layer.get("model_catalog_json")
        if isinstance(catalog, str) and catalog:
            resolved = absolute_codex_path(catalog, source_home)
            if catalog != resolved:
                layer["model_catalog_json"] = resolved
                changed = True
    return changed


def _revision(info: os.stat_result, *, path_to_handle: bool = False) -> tuple[int, ...]:
    identity = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)
    # Windows path and handle stats can report different ctimes for the same file.
    return identity if IS_WINDOWS and path_to_handle else (*identity, info.st_ctime_ns)


def _snapshot(path: Path) -> tuple[tuple[int, ...], bytes]:
    """Read a regular, non-linked file and reject changes during the read."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("UNSAFE_FILE")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        handle = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise
    with handle:
        opened = os.fstat(handle.fileno())
        if _revision(before, path_to_handle=True) != _revision(opened, path_to_handle=True):
            raise ValueError("CONCURRENT_CHANGE")
        content = handle.read()
        after = os.fstat(handle.fileno())
    after_path = path.lstat()
    if (
        _revision(opened) != _revision(after)
        or _revision(before) != _revision(after_path)
        or _revision(after, path_to_handle=True) != _revision(after_path, path_to_handle=True)
    ):
        raise ValueError("CONCURRENT_CHANGE")
    return _revision(after), content


def _optional_snapshot(path: Path) -> tuple[tuple[int, ...], bytes] | None:
    try:
        return _snapshot(path)
    except FileNotFoundError:
        return None


def _target_snapshot(path: Path) -> tuple[tuple[int, ...], bytes]:
    try:
        return _snapshot(path)
    except ValueError as exc:
        if str(exc) == "CONCURRENT_CHANGE":
            raise ConfigChanged from exc
        raise


def _optional_target_snapshot(path: Path) -> tuple[tuple[int, ...], bytes] | None:
    try:
        return _target_snapshot(path)
    except FileNotFoundError:
        return None


def _log_conflict(exc: Exception) -> None:
    # Parser/I/O errors can contain provider values; expose only their type.
    reason = str(exc) if type(exc) is ValueError else type(exc).__name__
    _logger.warning("Codex config sync conflict: %s; skipping refresh", reason)


def _sync_pinned_policy(source_data: dict, document: MutableMapping) -> None:
    """Validate the optional leaf completely before changing the document."""
    config = load_global_config()
    if not isinstance(config, dict):
        raise ValueError("INVALID_SYNC_CONFIG")
    pins = config.get("codex_config_sync", {})
    if pins is None or pins == {}:
        return
    if (
        not isinstance(pins, dict)
        or set(pins) != {_LEAF}
        or not isinstance(pins[_LEAF], str)
        or re.fullmatch(r"[0-9a-fA-F]{64}", pins[_LEAF]) is None
    ):
        raise ValueError("INVALID_SYNC_CONFIG")
    source_review = source_data.get("auto_review")
    if not isinstance(source_review, dict) or "extra_policy" not in source_review:
        raise ValueError("SOURCE_POLICY_MISSING")
    value = source_review["extra_policy"]
    if "policy" in source_review:
        raise ValueError("SOURCE_REPLACEMENT_POLICY")
    if (
        not isinstance(value, str)
        or hashlib.sha256(value.encode("utf-8")).hexdigest() != pins[_LEAF].lower()
    ):
        raise ValueError("SOURCE_POLICY_MISMATCH")
    review = document.get("auto_review")
    if review is not None and not isinstance(review, MutableMapping):
        raise ValueError("TARGET_POLICY_CONFLICT")
    if review is not None:
        if "policy" in review:
            raise ValueError("TARGET_REPLACEMENT_POLICY")
        if "extra_policy" in review and review["extra_policy"] != value:
            raise ValueError("TARGET_POLICY_CONFLICT")
    if review is None:
        review = tomlkit.table()
        document["auto_review"] = review
    if "extra_policy" not in review:
        review["extra_policy"] = value


def _has_permission_profile(document: MutableMapping, name: object) -> bool:
    if not isinstance(name, str):
        return False
    if name.startswith(":"):
        return name in _BUILTIN_PERMISSION_PROFILES
    profiles = document.get("permissions")
    return isinstance(profiles, MutableMapping) and isinstance(profiles.get(name), MutableMapping)


def copy_codex_context_limits(document: MutableMapping, source: Mapping) -> None:
    """Supply the user's top-level numeric limits as defaults."""
    for key in _CONTEXT_LIMIT_KEYS:
        value = source.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            document.setdefault(key, value)


@config_writer("target", busy="conflict")
def sync_codex_config(
    source: Path,
    target: Path,
    *,
    minimal_config: bool,
    include_credentials: bool,
    locked_gateway: bool = False,
    update_only: bool = False,
) -> SyncResult | None:
    """Refresh permission defaults and apply user-level policy digest pins.

    Permission defaults mirror the source, including removal of absent keys.
    ``auto_review.extra_policy`` additionally requires a digest pin. Minimal
    probes/titles skip refresh. Newly generated signer-backed homes also
    inherit the user's context limits independently of host credentials.
    Locked gateways keep permission profiles available in their private config.
    Policy conflicts skip that leaf while permission defaults still refresh.
    Unsafe files and concurrent changes skip publication without blocking startup.
    Sync diagnostics never log configuration contents.
    """
    if minimal_config and include_credentials:
        return None
    try:
        source_snapshot = _optional_snapshot(source)
        target_snapshot = _optional_target_snapshot(target)
        if target_snapshot is None and (update_only or had_config(target)):
            raise ValueError("CONCURRENT_TARGET_DELETE")
        if source_snapshot is None and target_snapshot is None:
            return None
        source_data = tomllib.loads(source_snapshot[1].decode("utf-8")) if source_snapshot else {}
        if target_snapshot is None and include_credentials and source_snapshot:
            # Ordinary fresh homes retain the complete-copy contract.
            text = source_snapshot[1].decode("utf-8")
        else:
            text = target_snapshot[1].decode("utf-8") if target_snapshot else ""
        document = tomlkit.parse(text)
        # The bundled catalog can seed config.toml before a fresh launch gets here.
        if not update_only and not include_credentials:
            copy_codex_context_limits(document, source_data)
        drop_usage_metrics_exporter(document)
        profile_journal = target.parent / ".omnigent-config-profile.toml"
        has_profile_journal = profile_journal.exists() or profile_journal.is_symlink()
        if include_credentials and not has_profile_journal:
            apply_codex_omnigent_zone(document)
        if target_snapshot is None and include_credentials:
            normalize_codex_catalog_paths(document, source.parent)
        for key in _STANCE_KEYS:
            if key not in source_data or (
                locked_gateway
                and key == "default_permissions"
                and not _has_permission_profile(document, source_data[key])
            ):
                document.pop(key, None)
            elif document.get(key) != source_data[key]:
                document[key] = source_data[key]
        policy_conflict = False
        try:
            _sync_pinned_policy(source_data, document)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            _log_conflict(exc)
            policy_conflict = True
        output = tomlkit.dumps(document).encode("utf-8")
        if target_snapshot is not None and output == target_snapshot[1]:
            return "conflict" if policy_conflict else "unchanged"
        # Validate the complete candidate before publishing any bytes.
        tomllib.loads(output.decode("utf-8"))
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix="config.toml.", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(output)
                handle.flush()
                os.fsync(handle.fileno())
            if _optional_snapshot(source) != source_snapshot:
                raise ValueError("CONCURRENT_SOURCE_CHANGE")
            if target_snapshot is None:
                # Unlike replace, link refuses a target created concurrently.
                replace_config(temporary, target, expected=None)
            else:
                try:
                    current_target = _target_snapshot(target)
                except FileNotFoundError:
                    raise ConfigChanged from None
                if current_target != target_snapshot:
                    raise ConfigChanged
                replace_config(temporary, target, expected=target_snapshot[1])
            _logger.info(
                "Codex config sync: %s", "created" if target_snapshot is None else "updated"
            )
            return "created" if target_snapshot is None else "updated"
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    except (
        OSError,
        UnicodeError,
        ValueError,
        tomlkit.exceptions.TOMLKitError,
        yaml.YAMLError,
    ) as exc:
        _log_conflict(exc)
        return "conflict"
