"""Owner-scoped keep-warm preferences read/update API and shared patch validation."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.user_preferences_store import (
    KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S,
    KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S,
    KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S,
    KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S,
    KEEP_WARM_CODEX_DEFAULT_INTERVAL_S,
    KEEP_WARM_CODEX_INTERVAL_BOUNDS_S,
    KEEP_WARM_COLD_AFTER_BOUNDS_S,
    KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
    KEEP_WARM_DEFAULT_MAX_S,
    KEEP_WARM_MAX_BOUNDS_S,
    KEEP_WARM_NAMESPACE,
    USER_PREFERENCES_MAX_BYTES,
    AgentKeepWarm,
    KeepWarmRevisionConflict,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
    _keep_warm_family,
    _keep_warm_layers_to_dict,
    _parse_keep_warm_layers,
    _parse_keep_warm_settings,
    _validate_json,
)

_KEEP_WARM_HTTP_MAX_BYTES = USER_PREFERENCES_MAX_BYTES + 4096
_KEEP_WARM_UPDATE_KEYS = frozenset({"layers", "hostOfflineArchiveSeconds", "expected_revision"})
_KEEP_WARM_LAYERS_KEYS = frozenset({"corner", "hosts", "agents", "cells", "hostWins"})
_LAYER_RECORD_BASE_KEYS = frozenset({"main", "child", "maxSeconds", "coldAfterSeconds"})
_LAYER_RECORD_ALL_KEYS = _LAYER_RECORD_BASE_KEYS | {"intervalSeconds"}

_INTERVAL_BOUNDS_BY_FAMILY: dict[str, tuple[int, int]] = {
    "claude": KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S,
    "codex": KEEP_WARM_CODEX_INTERVAL_BOUNDS_S,
    "antigravity": KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S,
}
_ALL_INTERVAL_MIN = min(low for low, _ in _INTERVAL_BOUNDS_BY_FAMILY.values())
_ALL_INTERVAL_MAX = max(high for _, high in _INTERVAL_BOUNDS_BY_FAMILY.values())


def keep_warm_bounds() -> dict[str, Any]:
    """Return the server's authoritative keep-warm bounds and defaults."""
    return {
        "intervalSeconds": {
            "claude": {
                "min": KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S[0],
                "max": KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S[1],
                "default": KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S,
            },
            "codex": {
                "min": KEEP_WARM_CODEX_INTERVAL_BOUNDS_S[0],
                "max": KEEP_WARM_CODEX_INTERVAL_BOUNDS_S[1],
                "default": KEEP_WARM_CODEX_DEFAULT_INTERVAL_S,
            },
            "antigravity": {
                "min": KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S[0],
                "max": KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S[1],
                "default": KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S,
            },
        },
        "maxSeconds": {
            "min": KEEP_WARM_MAX_BOUNDS_S[0],
            "max": KEEP_WARM_MAX_BOUNDS_S[1],
            "default": KEEP_WARM_DEFAULT_MAX_S,
        },
        "coldAfterSeconds": {
            "min": KEEP_WARM_COLD_AFTER_BOUNDS_S[0],
            "max": KEEP_WARM_COLD_AFTER_BOUNDS_S[1],
            "never": 0,
            "platformRule": None,
        },
        "hostOfflineArchiveSeconds": {
            "min": KEEP_WARM_MAX_BOUNDS_S[0],
            "max": KEEP_WARM_MAX_BOUNDS_S[1],
            "disabled": 0,
            "default": KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
        },
    }


def keep_warm_revision(document: Any) -> str:
    """Return a stable content-hash revision for the stored keep_warm namespace."""
    if document is None:
        return "empty"
    encoded = json.dumps(
        document, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_layer_record(
    record: Any,
    path: str,
    *,
    allow_interval: bool,
    row_key: str | None = None,
) -> str | None:
    if record is None:
        return None
    if not isinstance(record, Mapping):
        return f"{path} must be an object or null"
    allowed = _LAYER_RECORD_ALL_KEYS if allow_interval else _LAYER_RECORD_BASE_KEYS
    if not allow_interval and "intervalSeconds" in record:
        return f"{path}.intervalSeconds is not allowed at this level"
    extra = sorted(str(key) for key in record if key not in allowed)
    if extra:
        return f"{path} has unsupported keys: {', '.join(extra)}"

    family: str | None = None
    if row_key is not None and row_key.startswith("harness:"):
        family = _keep_warm_family(row_key[len("harness:") :])

    for flag in ("main", "child"):
        if flag in record:
            value = record[flag]
            if value is not None and not isinstance(value, bool):
                return f"{path}.{flag} must be a boolean or null"

    if "intervalSeconds" in record:
        value = record["intervalSeconds"]
        if value is not None:
            if family == "pi":
                return f"{path}.intervalSeconds is not supported for pi"
            if not _is_strict_int(value):
                return f"{path}.intervalSeconds must be an integer or null"
            low, high = _INTERVAL_BOUNDS_BY_FAMILY.get(
                family or "", (_ALL_INTERVAL_MIN, _ALL_INTERVAL_MAX)
            )
            if not low <= value <= high:
                return f"{path}.intervalSeconds must be between {low} and {high}"

    if "maxSeconds" in record:
        value = record["maxSeconds"]
        if value is not None:
            if not _is_strict_int(value):
                return f"{path}.maxSeconds must be an integer or null"
            low, high = KEEP_WARM_MAX_BOUNDS_S
            if not low <= value <= high:
                return f"{path}.maxSeconds must be between {low} and {high}"

    if "coldAfterSeconds" in record:
        value = record["coldAfterSeconds"]
        if value is not None:
            if family == "pi":
                return f"{path}.coldAfterSeconds is not supported for pi"
            if not _is_strict_int(value):
                return f"{path}.coldAfterSeconds must be 0, an integer in bounds, or null"
            low, high = KEEP_WARM_COLD_AFTER_BOUNDS_S
            if value != 0 and not low <= value <= high:
                return f"{path}.coldAfterSeconds must be 0 or between {low} and {high}"

    return None


def keep_warm_update_error(args: Any) -> str | None:
    """Return a validation error for sys_keep_warm_update arguments, or None when valid."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return "malformed JSON arguments"
    if not isinstance(args, Mapping):
        return "arguments must be an object"
    extra = sorted(str(key) for key in args if key not in _KEEP_WARM_UPDATE_KEYS)
    if extra:
        return f"Extra inputs are not permitted: {', '.join(extra)}"
    if "layers" not in args and "hostOfflineArchiveSeconds" not in args:
        return "at least one of layers or hostOfflineArchiveSeconds is required"
    if "expected_revision" in args and not isinstance(args["expected_revision"], str):
        return "expected_revision must be a string"

    if "hostOfflineArchiveSeconds" in args:
        offline = args["hostOfflineArchiveSeconds"]
        if not _is_strict_int(offline):
            return "hostOfflineArchiveSeconds must be an integer"
        low, high = KEEP_WARM_MAX_BOUNDS_S
        if offline != 0 and not low <= offline <= high:
            return f"hostOfflineArchiveSeconds must be 0 or between {low} and {high}"

    if "layers" in args:
        layers = args["layers"]
        if not isinstance(layers, Mapping) or not layers:
            return "layers must be a non-empty object"
        extra_layers = sorted(str(key) for key in layers if key not in _KEEP_WARM_LAYERS_KEYS)
        if extra_layers:
            return f"layers has unsupported keys: {', '.join(extra_layers)}"
        if "corner" in layers:
            err = _validate_layer_record(layers["corner"], "layers.corner", allow_interval=False)
            if err is not None:
                return err
        if "hosts" in layers:
            hosts = layers["hosts"]
            if not isinstance(hosts, Mapping):
                return "layers.hosts must be an object"
            for host_id, record in hosts.items():
                if not isinstance(host_id, str):
                    return "layers.hosts keys must be strings"
                err = _validate_layer_record(
                    record, f"layers.hosts.{host_id}", allow_interval=False
                )
                if err is not None:
                    return err
        if "agents" in layers:
            agents = layers["agents"]
            if not isinstance(agents, Mapping):
                return "layers.agents must be an object"
            for row_key, record in agents.items():
                if not isinstance(row_key, str) or not row_key:
                    return "layers.agents keys must be non-empty strings"
                err = _validate_layer_record(
                    record, f"layers.agents.{row_key}", allow_interval=True, row_key=row_key
                )
                if err is not None:
                    return err
        if "cells" in layers:
            cells = layers["cells"]
            if not isinstance(cells, Mapping):
                return "layers.cells must be an object"
            for host_id, rows in cells.items():
                if not isinstance(host_id, str):
                    return "layers.cells keys must be strings"
                if rows is None:
                    continue
                if not isinstance(rows, Mapping):
                    return f"layers.cells.{host_id} must be an object or null"
                for row_key, record in rows.items():
                    if not isinstance(row_key, str) or not row_key:
                        return f"layers.cells.{host_id} keys must be non-empty strings"
                    err = _validate_layer_record(
                        record,
                        f"layers.cells.{host_id}.{row_key}",
                        allow_interval=True,
                        row_key=row_key,
                    )
                    if err is not None:
                        return err
        if "hostWins" in layers:
            host_wins = layers["hostWins"]
            if not isinstance(host_wins, Mapping):
                return "layers.hostWins must be an object"
            for host_id, marked in host_wins.items():
                if not isinstance(host_id, str):
                    return "layers.hostWins keys must be strings"
                if not isinstance(marked, bool):
                    return f"layers.hostWins.{host_id} must be a boolean"

    try:
        _validate_json(args)
        serialized = json.dumps(
            args, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    except (UserPreferencesValidationError, TypeError, ValueError, UnicodeEncodeError) as exc:
        return str(exc)
    if len(serialized) > USER_PREFERENCES_MAX_BYTES:
        return f"preferences exceed the {USER_PREFERENCES_MAX_BYTES // 1024} KiB limit"
    return None


def _merge_layer_record(
    current: dict[str, Any], patch: Mapping[str, Any] | None
) -> dict[str, Any]:
    if patch is None or not patch:
        return {}
    merged = dict(current)
    for key, value in patch.items():
        if key == "coldAfterSeconds":
            merged[key] = value
        elif value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def apply_keep_warm_patch(existing: Any, patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a validated partial keep-warm update onto the stored keep_warm namespace."""
    result: dict[str, Any] = deepcopy(existing) if isinstance(existing, dict) else {}

    if "hostOfflineArchiveSeconds" in patch:
        result["hostOfflineArchiveSeconds"] = patch["hostOfflineArchiveSeconds"]

    if "layers" in patch:
        parsed_layers = _parse_keep_warm_layers(result.get("layers"))
        layers: dict[str, Any] = (
            _keep_warm_layers_to_dict(parsed_layers)
            if parsed_layers is not None
            else {"corner": {}, "hosts": {}, "agents": {}, "cells": {}, "hostWins": {}}
        )
        layers_patch = patch["layers"]
        if "corner" in layers_patch:
            layers["corner"] = _merge_layer_record(layers["corner"], layers_patch["corner"])
        if "hosts" in layers_patch:
            for host_id, record in layers_patch["hosts"].items():
                updated = _merge_layer_record(layers["hosts"].get(host_id, {}), record)
                if updated:
                    layers["hosts"][host_id] = updated
                else:
                    layers["hosts"].pop(host_id, None)
        if "agents" in layers_patch:
            for row_key, record in layers_patch["agents"].items():
                updated = _merge_layer_record(layers["agents"].get(row_key, {}), record)
                if updated:
                    layers["agents"][row_key] = updated
                else:
                    layers["agents"].pop(row_key, None)
        if "cells" in layers_patch:
            for host_id, rows in layers_patch["cells"].items():
                if rows is None or not rows:
                    layers["cells"].pop(host_id, None)
                    continue
                host_cells = dict(layers["cells"].get(host_id, {}))
                for row_key, record in rows.items():
                    updated = _merge_layer_record(host_cells.get(row_key, {}), record)
                    if updated:
                        host_cells[row_key] = updated
                    else:
                        host_cells.pop(row_key, None)
                if host_cells:
                    layers["cells"][host_id] = host_cells
                else:
                    layers["cells"].pop(host_id, None)
        if "hostWins" in layers_patch:
            for host_id, marked in layers_patch["hostWins"].items():
                if marked:
                    layers["hostWins"][host_id] = True
                else:
                    layers["hostWins"].pop(host_id, None)
        result["layers"] = layers

    return result


def _serialize_row(row: AgentKeepWarm) -> dict[str, Any]:
    data: dict[str, Any] = {
        "main": row.main,
        "child": row.child,
        "maxSeconds": row.max_s,
        "coldAfterSeconds": row.cold_after_s,
    }
    if row.interval_s is not None:
        data["intervalSeconds"] = row.interval_s
    return data


def _snapshot_from_raw(raw: Any) -> dict[str, Any]:
    if raw is None:
        settings = _parse_keep_warm_settings({})
        present = False
    else:
        settings = _parse_keep_warm_settings(raw)
        present = True
    if settings.layers is not None:
        shape = "layers"
    elif settings.cells is not None:
        shape = "cells"
    elif present:
        shape = "legacy"
    else:
        shape = "default"
    return {
        "present": present,
        "shape": shape,
        "document": deepcopy(raw) if isinstance(raw, dict) else None,
        "layers": (
            _keep_warm_layers_to_dict(settings.layers) if settings.layers is not None else None
        ),
        "default": _serialize_row(settings.default),
        "agents": {key: _serialize_row(row) for key, row in settings.agents.items()},
        "cells": (
            {
                host: {key: _serialize_row(row) for key, row in rows.items()}
                for host, rows in settings.cells.items()
            }
            if settings.cells is not None
            else None
        ),
        "hostOfflineArchiveSeconds": settings.host_offline_archive_s,
        "revision": keep_warm_revision(raw),
    }


def _read_raw_keep_warm(store: SqlAlchemyUserPreferencesStore, owner: str) -> Any:
    envelope = store.get(owner)
    if not isinstance(envelope, dict):
        return None
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return None
    return settings.get(KEEP_WARM_NAMESPACE)


def create_keep_warm_router(
    store: SqlAlchemyUserPreferencesStore | None,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    router = APIRouter()

    def preferences() -> SqlAlchemyUserPreferencesStore:
        if store is None:
            raise HTTPException(503, "Synced user preferences are unavailable")
        return store

    @router.get("/me/keep-warm")
    async def read_keep_warm(request: Request) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        try:
            raw = await asyncio.to_thread(_read_raw_keep_warm, preferences(), owner)
        except UserPreferencesValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {
            **_snapshot_from_raw(raw),
            "bounds": keep_warm_bounds(),
        }

    @router.patch("/me/keep-warm", dependencies=[Depends(require_json_content_type)])
    async def update_keep_warm(request: Request) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        payload = await read_preference_payload(request, _KEEP_WARM_HTTP_MAX_BYTES)
        try:
            body = json.loads(payload)
        except ValueError as exc:
            raise HTTPException(422, "Invalid keep-warm update: malformed JSON") from exc
        error = keep_warm_update_error(body)
        if error is not None:
            raise HTTPException(422, error)
        expected_revision = body.get("expected_revision")

        def transform(existing: Any) -> dict[str, Any]:
            if expected_revision is not None and keep_warm_revision(existing) != expected_revision:
                raise KeepWarmRevisionConflict(
                    "Keep-warm preferences changed. Read them again before saving."
                )
            return apply_keep_warm_patch(existing, body)

        try:
            previous, saved = await asyncio.to_thread(
                preferences().update_keep_warm,
                owner,
                transform,
                create_if_missing=not accounts_mode,
            )
        except KeepWarmRevisionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except UserPreferencesValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        except UserPreferencesUserNotFoundError as exc:
            raise HTTPException(401, "Account no longer exists") from exc
        return {
            **_snapshot_from_raw(saved),
            "previous": _snapshot_from_raw(previous),
            "bounds": keep_warm_bounds(),
        }

    return router
