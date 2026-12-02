"""Owner-scoped keep-warm preferences read/update API and shared patch validation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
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
    KeepWarmIdentity,
    KeepWarmRevisionConflict,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
    _keep_warm_layers_to_dict,
    _parse_keep_warm_settings,
    keep_warm_revision,
    validate_keep_warm_patch,
)

_KEEP_WARM_HTTP_MAX_BYTES = USER_PREFERENCES_MAX_BYTES + 4096

KeepWarmConversionSnapshot = Callable[
    [str], tuple[set[KeepWarmIdentity], set[str], list[tuple[str, str]]]
]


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


def keep_warm_update_error(args: Any) -> str | None:
    """Return a validation error for sys_keep_warm_update arguments, or None when valid.

    Delegates payload validation to :func:`validate_keep_warm_patch` — the exact
    same validator run by ``PATCH /v1/me/preferences/keep_warm`` — with no
    stricter per-field rules.
    """
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return "malformed JSON arguments"
    if not isinstance(args, Mapping):
        return "arguments must be an object"
    if "user_id" in args:
        return "Extra inputs are not permitted: user_id"
    if "expected_revision" in args and not isinstance(args["expected_revision"], str):
        return "expected_revision must be a string"
    patch = {key: value for key, value in args.items() if key != "expected_revision"}
    try:
        validate_keep_warm_patch(patch)
    except UserPreferencesValidationError as exc:
        return str(exc)
    return None


def _merge_layer_record(current: Any, patch: Mapping[str, Any] | None) -> dict[str, Any]:
    if patch is None or not patch:
        return {}
    merged: dict[str, Any] = deepcopy(current) if isinstance(current, dict) else {}
    for key, value in patch.items():
        if key == "coldAfterSeconds":
            merged[key] = deepcopy(value)
        elif value is None:
            merged.pop(key, None)
        else:
            merged[key] = deepcopy(value)
    return merged


def _merge_layers(
    existing_layers: dict[str, Any],
    layers_patch: Mapping[str, Any],
) -> dict[str, Any]:
    """Deep-merge *layers_patch* into *existing_layers*, preserving unknown fields."""
    layers: dict[str, Any] = deepcopy(existing_layers)
    for section, patch_val in layers_patch.items():
        if section == "corner" and (patch_val is None or isinstance(patch_val, Mapping)):
            layers["corner"] = _merge_layer_record(layers.get("corner"), patch_val)
        elif section in ("hosts", "agents") and isinstance(patch_val, Mapping):
            target: dict[str, Any] = (
                dict(layers[section]) if isinstance(layers.get(section), dict) else {}
            )
            for key, record in patch_val.items():
                if record is None or (isinstance(record, Mapping) and not record):
                    target.pop(key, None)
                elif isinstance(record, Mapping):
                    updated = _merge_layer_record(target.get(key), record)
                    if updated:
                        target[key] = updated
                    else:
                        target.pop(key, None)
                else:
                    target[key] = deepcopy(record)
            layers[section] = target
        elif section == "cells" and isinstance(patch_val, Mapping):
            cells: dict[str, Any] = (
                dict(layers["cells"]) if isinstance(layers.get("cells"), dict) else {}
            )
            for host_id, rows in patch_val.items():
                if rows is None or (isinstance(rows, Mapping) and not rows):
                    cells.pop(host_id, None)
                    continue
                if not isinstance(rows, Mapping):
                    cells[host_id] = deepcopy(rows)
                    continue
                host_cells: dict[str, Any] = (
                    dict(cells[host_id]) if isinstance(cells.get(host_id), dict) else {}
                )
                for row_key, record in rows.items():
                    if record is None or (isinstance(record, Mapping) and not record):
                        host_cells.pop(row_key, None)
                    elif isinstance(record, Mapping):
                        updated = _merge_layer_record(host_cells.get(row_key), record)
                        if updated:
                            host_cells[row_key] = updated
                        else:
                            host_cells.pop(row_key, None)
                    else:
                        host_cells[row_key] = deepcopy(record)
                if host_cells:
                    cells[host_id] = host_cells
                else:
                    cells.pop(host_id, None)
            layers["cells"] = cells
        elif section == "hostWins" and isinstance(patch_val, Mapping):
            raw_wins = layers.get("hostWins")
            if isinstance(raw_wins, dict):
                host_wins: dict[str, Any] = dict(raw_wins)
            elif isinstance(raw_wins, list):
                host_wins = {h: True for h in raw_wins if isinstance(h, str)}
            else:
                host_wins = {}
            for host_id, marked in patch_val.items():
                if marked is False or marked is None:
                    host_wins.pop(host_id, None)
                elif marked is True:
                    host_wins[host_id] = True
                else:
                    host_wins[host_id] = deepcopy(marked)
            layers["hostWins"] = host_wins
        else:
            layers[section] = deepcopy(patch_val)
    return layers


def apply_keep_warm_patch(
    existing: Any,
    patch: Mapping[str, Any],
    converted_layers: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge a partial keep-warm update onto the stored keep_warm namespace.

    When *existing* is already layered, merges directly into the stored dict
    without reserializing untouched rows so unknown fields survive intact.
    When *converted_layers* is supplied (from lossless conversion of a legacy
    or cells-only document under the write lock), starts from those converted
    layers so unrelated rows keep their exact resolution.
    """
    result: dict[str, Any] = deepcopy(existing) if isinstance(existing, dict) else {}
    for key, value in patch.items():
        if key == "layers" and isinstance(value, Mapping):
            base_layers: dict[str, Any]
            if isinstance(result.get("layers"), dict):
                base_layers = result["layers"]
            elif converted_layers is not None:
                base_layers = converted_layers
            else:
                base_layers = {
                    "corner": {},
                    "hosts": {},
                    "agents": {},
                    "cells": {},
                    "hostWins": {},
                }
            result["layers"] = _merge_layers(base_layers, value)
        else:
            result[key] = deepcopy(value)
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
    *,
    conversion_snapshot: KeepWarmConversionSnapshot | None = None,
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
        if not isinstance(body, dict):
            raise HTTPException(422, "Invalid keep-warm update: body must be a JSON object")
        error = keep_warm_update_error(body)
        if error is not None:
            raise HTTPException(422, error)
        expected_revision = body.get("expected_revision")
        patch = {key: value for key, value in body.items() if key != "expected_revision"}

        pref_store = preferences()
        identities: set[KeepWarmIdentity] = set()
        hosts: set[str] = set()
        legacy_native_agents: list[tuple[str, str]] = []
        if (
            conversion_snapshot is not None
            and "layers" in patch
            and isinstance(patch["layers"], Mapping)
        ):
            try:
                raw_existing = await asyncio.to_thread(_read_raw_keep_warm, pref_store, owner)
            except UserPreferencesValidationError:
                raw_existing = None
            if not (
                isinstance(raw_existing, dict) and isinstance(raw_existing.get("layers"), dict)
            ):
                identities, hosts, legacy_native_agents = await asyncio.to_thread(
                    conversion_snapshot, owner
                )

        try:
            previous, saved = await asyncio.to_thread(
                pref_store.update_keep_warm,
                owner,
                patch,
                merge_fn=apply_keep_warm_patch,
                expected_revision=expected_revision,
                create_if_missing=not accounts_mode,
                identities=identities,
                hosts=hosts,
                legacy_native_agents=legacy_native_agents,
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
