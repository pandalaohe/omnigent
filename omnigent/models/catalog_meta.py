"""Bounded, non-secret catalog provenance metadata for host model catalogs.

Carries optional completeness and removal-authority information from a
producer (such as a local multi-identity router) inside existing JSON
payloads without expanding removal authority for legacy catalogs that omit
it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CATALOG_META_SCHEMA = "omnigent.catalog-meta/1"
_MAX_STR_LEN = 128
_MAX_ENTRIES = 128
_MAX_HIDDEN_MODELS = 2048
_TOP_LEVEL_STR_KEYS = (
    "source",
    "snapshot_id",
    "policy_revision",
    "readiness_generation",
    "catalog_generation",
    "host",
    "harness",
    "zone",
    "revision_state",
)


def _clean_str(value: Any, *, max_len: int = _MAX_STR_LEN) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _sanitize_namespace_entry(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("status", "provider", "completeness", "removal_authority", "reason"):
        val = _clean_str(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("eligible", "per_model_removal_allowed"):
        val = raw.get(key)
        if type(val) is bool:
            out[key] = val
    return out


def _sanitize_alias_entry(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("target", "status", "removal_authority", "reason"):
        val = _clean_str(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("eligible", "per_model_removal_allowed"):
        val = raw.get(key)
        if type(val) is bool:
            out[key] = val
    return out


def sanitize_catalog_meta(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Keep only bounded, non-secret provenance keys from *raw*.

    Returns ``None`` when *raw* is missing or does not declare the supported
    schema.
    """
    if not isinstance(raw, Mapping):
        return None
    if raw.get("schema") != CATALOG_META_SCHEMA:
        return None
    out: dict[str, Any] = {"schema": CATALOG_META_SCHEMA}
    for key in _TOP_LEVEL_STR_KEYS:
        val = _clean_str(raw.get(key))
        if val is not None:
            out[key] = val
    for key in ("consistent", "all_primary_complete", "authoritative_namespace_removals"):
        val = raw.get(key)
        if type(val) is bool:
            out[key] = val
    hidden = raw.get("hidden_model_ids")
    if (
        isinstance(hidden, list)
        and len(hidden) <= _MAX_HIDDEN_MODELS
        and all(isinstance(model, str) and 0 < len(model) <= 512 for model in hidden)
    ):
        out["hidden_model_ids"] = hidden
    raw_namespaces = raw.get("namespaces")
    if isinstance(raw_namespaces, Mapping):
        namespaces: dict[str, dict[str, Any]] = {}
        for idx, (name, entry) in enumerate(raw_namespaces.items()):
            if idx >= _MAX_ENTRIES:
                break
            clean_name = _clean_str(name, max_len=64)
            if clean_name is not None and isinstance(entry, Mapping):
                namespaces[clean_name] = _sanitize_namespace_entry(entry)
        if namespaces:
            out["namespaces"] = namespaces
    raw_aliases = raw.get("aliases")
    if isinstance(raw_aliases, Mapping):
        aliases: dict[str, dict[str, Any]] = {}
        for idx, (name, entry) in enumerate(raw_aliases.items()):
            if idx >= _MAX_ENTRIES:
                break
            clean_name = _clean_str(name, max_len=64)
            if clean_name is not None and isinstance(entry, Mapping):
                aliases[clean_name] = _sanitize_alias_entry(entry)
        if aliases:
            out["aliases"] = aliases
    return out
