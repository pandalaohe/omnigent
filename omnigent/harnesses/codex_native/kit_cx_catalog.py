"""Capability-detected adapter for host-qualified CX catalog and resolve CLI verbs.

Delegates catalog inventory and explicit selection checks to the local router
CLI when available, without hardcoding provider names, reading credentials, or
passing ``--override-stop``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnigent.inner._proc import run_isolated
from omnigent.models.catalog_meta import CATALOG_META_SCHEMA, sanitize_catalog_meta

KIT_CATALOG_SCHEMA = "collab.cx-model-catalog/1"
KIT_SELECTION_SCHEMA = "collab.cx-selection/1"
KIT_REFUSAL_SCHEMA = "collab.cx-selection-refusal/1"
_MISSING_OR_STALE_COMPLETENESS = frozenset({"missing", "stale"})
_DEFAULT_CATALOG_TIMEOUT_S = 30.0
_DEFAULT_RESOLVE_TIMEOUT_S = 15.0
_HELP_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class KitCxCapabilities:
    """Whether the resolved CLI exposes ``router cx catalog`` and ``resolve``."""

    catalog: bool
    resolve: bool
    command: str | None = None


@dataclass(frozen=True)
class KitCxCatalogResult:
    """Adapted picker rows plus bounded provenance metadata from one snapshot."""

    rows: list[dict[str, Any]]
    catalog_meta: dict[str, Any]
    snapshot_id: str | None
    policy_revision: str | None
    readiness_generation: str | None
    catalog_generation: str | None
    host: str | None
    harness: str
    zone: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class KitCxResolveOutcome:
    """Normalized result from ``router cx resolve`` for an explicit selection."""

    ok: bool
    refusal_class: str | None = None
    reason: str | None = None
    message: str | None = None
    provider: str | None = None
    kind: str | None = None
    explicit: bool | None = None
    effective_model: str | None = None
    alias: str | None = None
    namespace: str | None = None
    binding_ref: str | None = None
    pinned_binding_ref: str | None = None
    snapshot_id: str | None = None
    policy_revision: str | None = None
    readiness_generation: str | None = None
    catalog_generation: str | None = None
    host: str | None = None
    harness: str | None = None
    zone: str | None = None
    effort: str | None = None
    default_effort: str | None = None
    effort_choices: tuple[str, ...] = ()
    effective_limits: Mapping[str, int] = field(default_factory=dict)
    thread_existing_provider: str | None = None
    thread_pinned: bool | None = None
    thread_moved: bool | None = None


_caps_cache: dict[tuple[str, int, int], KitCxCapabilities] = {}


def _resolve_kit_command(command: str | None = None) -> str | None:
    if command:
        if os.path.isabs(command):
            return command if os.access(command, os.X_OK) else None
        return shutil.which(command)
    return shutil.which("collab")


def _command_identity(resolved: str) -> tuple[str, int, int] | None:
    try:
        real = os.path.realpath(resolved)
        st = os.stat(real)
    except OSError:
        return None
    return real, st.st_size, st.st_mtime_ns


def _run_cli(
    argv: list[str],
    *,
    env: Mapping[str, str] | None,
    timeout_s: float,
) -> subprocess.CompletedProcess[str] | None:
    run_env = dict(os.environ) if env is None else dict(env)
    try:
        return run_isolated(
            argv,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            env=run_env,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _probe_help(resolved: str, subcommand: str, *, env: Mapping[str, str] | None) -> bool:
    proc = _run_cli(
        [resolved, "router", "cx", subcommand, "--help"], env=env, timeout_s=_HELP_TIMEOUT_S
    )
    return proc is not None and proc.returncode == 0


def kit_cx_capabilities(
    *,
    command: str | None = None,
    env: Mapping[str, str] | None = None,
) -> KitCxCapabilities:
    """Detect whether the router CLI supports ``router cx catalog`` and ``resolve``."""
    resolved = _resolve_kit_command(command)
    if not resolved:
        return KitCxCapabilities(catalog=False, resolve=False, command=None)
    identity = _command_identity(resolved)
    if env is None and identity is not None and identity in _caps_cache:
        return _caps_cache[identity]
    has_catalog = _probe_help(resolved, "catalog", env=env)
    has_resolve = _probe_help(resolved, "resolve", env=env)
    caps = KitCxCapabilities(catalog=has_catalog, resolve=has_resolve, command=resolved)
    if env is None and identity is not None:
        _caps_cache[identity] = caps
    return caps


def _parse_envelope(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    for candidate in (text, text.splitlines()[-1].strip()):
        try:
            decoded = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(decoded, dict):
            return decoded
    return None


def verify_kit_cx_endpoint(route_home: Path, *, model: str, endpoint: str) -> bool:
    """Verify the configured endpoint for one model without refreshing or probing inference."""
    command = _resolve_kit_command()
    if command is None:
        return False
    catalog = fetch_kit_cx_catalog(
        route_home, refresh="cached", command=command, timeout_s=_HELP_TIMEOUT_S
    )
    if catalog is None or not catalog.host:
        return False
    proc = _run_cli(
        [
            command,
            "router",
            "cx",
            "transport",
            "--host",
            catalog.host,
            "--zone",
            "omnigent",
            "--model",
            model,
            "--json",
        ],
        env=None,
        timeout_s=_HELP_TIMEOUT_S,
    )
    if proc is None or proc.returncode != 0:
        return False
    envelope = _parse_envelope(proc.stdout)
    if envelope is None or envelope.get("ok") is not True:
        return False
    result = _as_mapping(envelope.get("result"))
    return (
        result.get("schema") == "collab.cx-transport/1"
        and result.get("host") == catalog.host
        and result.get("zone") == "omnigent"
        and result.get("harness") == "codex-native"
        and result.get("model") == model
        and result.get("endpoint_id") == endpoint
    )


def _adapt_efforts(raw_efforts: Any) -> list[dict[str, str]]:
    if not isinstance(raw_efforts, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_efforts:
        if isinstance(item, str) and item.strip():
            out.append({"reasoningEffort": item.strip(), "description": ""})
        elif isinstance(item, Mapping):
            effort = item.get("effort")
            if not isinstance(effort, str):
                effort = item.get("reasoningEffort")
            if not isinstance(effort, str) or not effort.strip():
                continue
            desc = item.get("description")
            out.append(
                {
                    "reasoningEffort": effort.strip(),
                    "description": desc.strip() if isinstance(desc, str) else "",
                }
            )
    return out


def _adapt_tiers(raw_tiers: Any) -> list[dict[str, str]]:
    if not isinstance(raw_tiers, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_tiers:
        if isinstance(item, str) and item.strip():
            tier_id = item.strip()
            out.append({"id": tier_id, "name": tier_id})
        elif isinstance(item, Mapping):
            raw_id = item.get("id") or item.get("name")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            tier_id = raw_id.strip()
            raw_name = item.get("name")
            tier_name = (
                raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else tier_id
            )
            out.append({"id": tier_id, "name": tier_name})
    return out


def _adapt_limits(raw_limits: Any) -> dict[str, int]:
    if not isinstance(raw_limits, Mapping):
        return {}
    return {
        str(k): v
        for k, v in raw_limits.items()
        if isinstance(k, str) and type(v) is int and v >= 0
    }


def _adapt_modalities(raw_modalities: Any) -> list[str]:
    if not isinstance(raw_modalities, list):
        return []
    return [item.strip() for item in raw_modalities if isinstance(item, str) and item.strip()]


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _extract_catalog_meta(doc: Mapping[str, Any], hidden_model_ids: list[str]) -> dict[str, Any]:
    scope = _as_mapping(doc.get("launch_scope"))
    consistency = _as_mapping(doc.get("consistency"))
    raw_meta: dict[str, Any] = {
        "schema": CATALOG_META_SCHEMA,
        "source": KIT_CATALOG_SCHEMA,
        "snapshot_id": doc.get("snapshot_id"),
        "policy_revision": doc.get("policy_revision"),
        "readiness_generation": doc.get("readiness_generation"),
        "catalog_generation": doc.get("catalog_generation"),
        "host": scope.get("host"),
        "harness": scope.get("harness"),
        "zone": scope.get("zone"),
        "consistent": consistency.get("consistent"),
        "revision_state": consistency.get("revision_state"),
        "all_primary_complete": consistency.get("all_primary_complete"),
        "authoritative_namespace_removals": consistency.get("authoritative_namespace_removals"),
        "hidden_model_ids": hidden_model_ids if isinstance(doc.get("models"), list) else None,
        "namespaces": doc.get("namespaces")
        if isinstance(doc.get("namespaces"), Mapping)
        else None,
        "aliases": doc.get("aliases") if isinstance(doc.get("aliases"), Mapping) else None,
    }
    return sanitize_catalog_meta(raw_meta) or {
        "schema": CATALOG_META_SCHEMA,
        "source": KIT_CATALOG_SCHEMA,
    }


def adapt_kit_cx_catalog(
    doc: Mapping[str, Any],
    *,
    pinned_model: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert a ``collab.cx-model-catalog/1`` document into picker rows and metadata."""
    from omnigent.harnesses.codex_native.app_server import mark_launch_default

    raw_models = doc.get("models")
    rows: list[dict[str, Any]] = []
    hidden_model_ids: list[str] = []
    if isinstance(raw_models, list):
        for item in raw_models:
            if not isinstance(item, Mapping):
                continue
            slug = item.get("slug") or item.get("model") or item.get("id")
            if not isinstance(slug, str) or not slug.strip():
                continue
            slug = slug.strip()
            if item.get("hidden") is True or item.get("visibility") == "hide":
                hidden_model_ids.append(slug)
                continue
            display_name = item.get("display_name") or item.get("displayName") or slug
            row: dict[str, Any] = {
                "id": slug,
                "model": slug,
                "displayName": display_name
                if isinstance(display_name, str) and display_name.strip()
                else slug,
            }
            if item.get("is_default") is True or item.get("isDefault") is True:
                row["isDefault"] = True
            efforts = _adapt_efforts(
                item.get("reasoning_efforts")
                if "reasoning_efforts" in item
                else item.get("supportedReasoningEfforts")
            )
            if efforts:
                row["supportedReasoningEfforts"] = efforts
            default_effort = item.get("default_effort") or item.get("defaultReasoningEffort")
            if isinstance(default_effort, str) and default_effort.strip():
                row["defaultReasoningEffort"] = default_effort.strip()
            service_tiers = _adapt_tiers(item.get("service_tiers"))
            if service_tiers:
                row["serviceTiers"] = service_tiers
            speed_tiers = _adapt_tiers(item.get("additional_speed_tiers"))
            if speed_tiers:
                row["additionalSpeedTiers"] = speed_tiers
            modalities = _adapt_modalities(item.get("input_modalities"))
            if modalities:
                row["inputModalities"] = modalities
            limits = _adapt_limits(item.get("effective_limits"))
            if limits:
                row["effectiveLimits"] = limits
            for src_key in (
                "namespace",
                "provider",
                "routing_mode",
                "explicit",
                "binding_ref",
                "eligible",
                "removal_authority",
                "per_model_removal_allowed",
            ):
                if src_key in item:
                    row[src_key] = item[src_key]
            rows.append(row)
    marked = mark_launch_default(rows, pinned_model)
    return marked, _extract_catalog_meta(doc, hidden_model_ids)


def _needs_primary_refresh(doc: Mapping[str, Any]) -> bool:
    routes = doc.get("routes")
    if not isinstance(routes, Mapping):
        return False
    for entry in routes.values():
        if not isinstance(entry, Mapping):
            continue
        if entry.get("role") != "primary" or entry.get("ready") is not True:
            continue
        catalog = entry.get("catalog")
        completeness = catalog.get("completeness") if isinstance(catalog, Mapping) else None
        if completeness in _MISSING_OR_STALE_COMPLETENESS:
            return True
        # Kit reports an old policy or binding as mixed even when the cache
        # is also stale. A refresh cannot fix a relay still on another policy.
        if (
            completeness == "mixed"
            and _as_mapping(doc.get("consistency")).get("revision_state") == "matched"
        ):
            return True
    return False


def _validate_catalog_doc(doc: Any, *, harness: str) -> dict[str, Any] | None:
    if not isinstance(doc, Mapping) or doc.get("schema") != KIT_CATALOG_SCHEMA:
        return None
    scope = doc.get("launch_scope")
    if not isinstance(scope, Mapping):
        return None
    if scope.get("harness") != harness or scope.get("zone") != "omnigent":
        return None
    return dict(doc)


def _build_catalog_argv(
    resolved: str,
    route_home: Path,
    *,
    harness: str,
    max_age_s: float,
    refresh: bool,
) -> list[str]:
    argv = [
        resolved,
        "router",
        "cx",
        "catalog",
        "--zone",
        "omnigent",
        "--harness",
        harness,
        "--route-home",
        str(route_home),
        "--max-age-s",
        str(max_age_s),
    ]
    if refresh:
        argv.append("--refresh")
    argv.append("--json")
    return argv


def fetch_kit_cx_catalog(
    route_home: Path,
    *,
    harness: str = "codex-native",
    refresh: str | None = None,
    pinned_model: str | None = None,
    max_age_s: float = 300.0,
    command: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout_s: float = _DEFAULT_CATALOG_TIMEOUT_S,
) -> KitCxCatalogResult | None:
    """Fetch and adapt the host-qualified CX model catalog via the local CLI."""
    resolved = _resolve_kit_command(command)
    if not resolved:
        return None

    def _call(do_refresh: bool) -> dict[str, Any] | None:
        proc = _run_cli(
            _build_catalog_argv(
                resolved,
                route_home,
                harness=harness,
                max_age_s=max_age_s,
                refresh=do_refresh,
            ),
            env=env,
            timeout_s=timeout_s,
        )
        if proc is None or proc.returncode != 0:
            return None
        envelope = _parse_envelope(proc.stdout)
        if not envelope or envelope.get("ok") is not True:
            return None
        return _validate_catalog_doc(envelope.get("result"), harness=harness)

    if refresh == "force":
        doc = _call(True)
    elif refresh == "cached":
        doc = _call(False)
    else:
        doc = _call(False)
        if doc is not None and _needs_primary_refresh(doc):
            refreshed = _call(True)
            if refreshed is not None:
                doc = refreshed
    if doc is None:
        return None
    rows, catalog_meta = adapt_kit_cx_catalog(doc, pinned_model=pinned_model)
    scope = doc.get("launch_scope") if isinstance(doc.get("launch_scope"), Mapping) else {}
    return KitCxCatalogResult(
        rows=rows,
        catalog_meta=catalog_meta,
        snapshot_id=doc.get("snapshot_id") if isinstance(doc.get("snapshot_id"), str) else None,
        policy_revision=doc.get("policy_revision")
        if isinstance(doc.get("policy_revision"), str)
        else None,
        readiness_generation=(
            doc.get("readiness_generation")
            if isinstance(doc.get("readiness_generation"), str)
            else None
        ),
        catalog_generation=(
            doc.get("catalog_generation")
            if isinstance(doc.get("catalog_generation"), str)
            else None
        ),
        host=scope.get("host") if isinstance(scope.get("host"), str) else None,
        harness=harness,
        zone="omnigent",
        raw=doc,
    )


def resolve_kit_cx_selection(
    route_home: Path,
    *,
    model: str,
    harness: str = "codex-native",
    effort: str | None = None,
    thread_id: str | None = None,
    expected_host: str | None = None,
    expected_harness: str | None = None,
    expected_policy_revision: str | None = None,
    expected_readiness_generation: str | None = None,
    expected_binding_ref: str | None = None,
    expected_provider: str | None = None,
    max_age_s: float = 300.0,
    command: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout_s: float = _DEFAULT_RESOLVE_TIMEOUT_S,
) -> KitCxResolveOutcome:
    """Validate one explicit model selection via ``router cx resolve`` (no ``--override-stop``)."""
    resolved = _resolve_kit_command(command)
    if not resolved:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="unavailable_or_unverified",
            reason="kit_cli_unavailable",
            message="router CLI is unavailable",
        )
    argv = [
        resolved,
        "router",
        "cx",
        "resolve",
        "--model",
        model,
        "--zone",
        "omnigent",
        "--harness",
        harness,
        "--route-home",
        str(route_home),
        "--max-age-s",
        str(max_age_s),
    ]
    optional_flags = (
        ("--effort", effort),
        ("--thread-id", thread_id),
        ("--expected-host", expected_host),
        ("--expected-harness", expected_harness),
        ("--expected-policy-revision", expected_policy_revision),
        ("--expected-readiness-generation", expected_readiness_generation),
        ("--expected-binding-ref", expected_binding_ref),
        ("--expected-provider", expected_provider),
    )
    for flag, value in optional_flags:
        if isinstance(value, str) and value.strip():
            argv.extend([flag, value.strip()])
    argv.append("--json")

    proc = _run_cli(argv, env=env, timeout_s=timeout_s)
    if proc is None:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="unavailable_or_unverified",
            reason="resolve_cli_failed",
            message="router cx resolve could not be executed",
        )
    envelope = _parse_envelope(proc.stdout)
    if envelope is None:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="unavailable_or_unverified",
            reason="invalid_resolve_envelope",
            message="router cx resolve returned an invalid response",
        )
    if proc.returncode != 0 or envelope.get("ok") is not True:
        err = _as_mapping(envelope.get("error"))
        detail = _as_mapping(err.get("detail"))
        refusal_class = detail.get("refusal_class")
        reason = detail.get("reason")
        message = err.get("message")
        return KitCxResolveOutcome(
            ok=False,
            refusal_class=(
                refusal_class
                if isinstance(refusal_class, str) and refusal_class
                else "unavailable_or_unverified"
            ),
            reason=reason if isinstance(reason, str) and reason else "resolve_refused",
            message=(
                message if isinstance(message, str) and message else "selection refused by router"
            ),
        )

    result = envelope.get("result")
    if not isinstance(result, Mapping) or result.get("schema") != KIT_SELECTION_SCHEMA:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="unavailable_or_unverified",
            reason="invalid_resolve_schema",
            message="router cx resolve returned an unexpected schema",
        )
    scope = _as_mapping(result.get("launch_scope"))
    if scope.get("harness") != harness or scope.get("zone") != "omnigent":
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="conflict_or_mismatch",
            reason="harness_mismatch",
            message="router cx resolve returned a mismatched launch scope",
        )
    req = _as_mapping(result.get("requested"))
    res = _as_mapping(result.get("resolved"))
    thread = _as_mapping(result.get("thread"))
    if res.get("explicit") is not True:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="conflict_or_mismatch",
            reason="non_explicit_resolution",
            message="router cx resolve did not confirm an explicit provider selection",
        )
    provider = res.get("provider")
    if not isinstance(provider, str) or not provider:
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="unavailable_or_unverified",
            reason="missing_resolved_provider",
            message="router cx resolve omitted resolved provider",
        )
    namespace, _, bare = model.partition("/")
    binding = res.get("binding_ref")
    alias = req.get("alias")
    if alias is not None:
        # A resolver must not turn a direct provider into a different route by
        # labelling the requested namespace an alias in its own success reply.
        catalog = fetch_kit_cx_catalog(
            route_home,
            harness=harness,
            refresh="cached",
            command=resolved,
            env=env,
            max_age_s=max_age_s,
            timeout_s=timeout_s,
        )
        meta = catalog.catalog_meta if catalog is not None else {}
        entry = _as_mapping(_as_mapping(meta.get("aliases")).get(namespace))
        if (
            catalog is None
            or not catalog.host
            or catalog.host != scope.get("host")
            or not catalog.policy_revision
            or catalog.policy_revision != result.get("policy_revision")
            or meta.get("consistent") is not True
            or namespace in _as_mapping(catalog.raw.get("routes"))
            or entry.get("status") != "active"
            or entry.get("target") != provider
        ):
            return KitCxResolveOutcome(
                ok=False,
                refusal_class="conflict_or_mismatch",
                reason="alias_unverified",
                message="The router catalog did not confirm the requested alias",
            )
    # A successful CLI exit alone does not prove it answered this request.
    if (
        req.get("model") != model
        or req.get("namespace") != namespace
        or req.get("bare_model") != bare
        or req.get("routing_mode") != "explicit"
        or (alias != namespace if alias is not None else provider != namespace)
        or res.get("effective_model") != f"{provider}/{bare}"
        or not isinstance(binding, str)
        or not binding.strip()
        or res.get("pinned_binding_ref") != binding
        or (expected_provider is not None and expected_provider != provider)
        or (expected_binding_ref is not None and expected_binding_ref != binding)
        or (expected_host is not None and scope.get("host") != expected_host)
        or (expected_harness is not None and harness != expected_harness)
        or (
            expected_policy_revision is not None
            and result.get("policy_revision") != expected_policy_revision
        )
        or (
            expected_readiness_generation is not None
            and result.get("readiness_generation") != expected_readiness_generation
        )
        or thread.get("existing_provider") not in (None, provider)
        or thread.get("moved") is True
    ):
        return KitCxResolveOutcome(
            ok=False,
            refusal_class="conflict_or_mismatch",
            reason="selection_mismatch",
            message="router cx resolve returned a conflicting explicit selection",
        )
    raw_choices = res.get("effort_choices")
    choices = (
        tuple(item for item in raw_choices if isinstance(item, str) and item)
        if isinstance(raw_choices, list)
        else ()
    )
    return KitCxResolveOutcome(
        ok=True,
        provider=provider,
        kind=res.get("kind") if isinstance(res.get("kind"), str) else None,
        explicit=True,
        effective_model=(
            res.get("effective_model") if isinstance(res.get("effective_model"), str) else None
        ),
        alias=req.get("alias") if isinstance(req.get("alias"), str) else None,
        namespace=req.get("namespace") if isinstance(req.get("namespace"), str) else None,
        binding_ref=res.get("binding_ref") if isinstance(res.get("binding_ref"), str) else None,
        pinned_binding_ref=(
            res.get("pinned_binding_ref")
            if isinstance(res.get("pinned_binding_ref"), str)
            else None
        ),
        snapshot_id=result.get("snapshot_id")
        if isinstance(result.get("snapshot_id"), str)
        else None,
        policy_revision=(
            result.get("policy_revision")
            if isinstance(result.get("policy_revision"), str)
            else None
        ),
        readiness_generation=(
            result.get("readiness_generation")
            if isinstance(result.get("readiness_generation"), str)
            else None
        ),
        catalog_generation=(
            result.get("catalog_generation")
            if isinstance(result.get("catalog_generation"), str)
            else None
        ),
        host=scope.get("host") if isinstance(scope.get("host"), str) else None,
        harness=scope.get("harness") if isinstance(scope.get("harness"), str) else None,
        zone=scope.get("zone") if isinstance(scope.get("zone"), str) else None,
        effort=res.get("effort") if isinstance(res.get("effort"), str) else None,
        default_effort=(
            res.get("default_effort") if isinstance(res.get("default_effort"), str) else None
        ),
        effort_choices=choices,
        effective_limits=_adapt_limits(res.get("effective_limits")),
        thread_existing_provider=(
            thread.get("existing_provider")
            if isinstance(thread.get("existing_provider"), str)
            else None
        ),
        thread_pinned=thread.get("pinned") if type(thread.get("pinned")) is bool else None,
        thread_moved=thread.get("moved") if type(thread.get("moved")) is bool else None,
    )


__all__ = [
    "KIT_CATALOG_SCHEMA",
    "KIT_REFUSAL_SCHEMA",
    "KIT_SELECTION_SCHEMA",
    "KitCxCapabilities",
    "KitCxCatalogResult",
    "KitCxResolveOutcome",
    "adapt_kit_cx_catalog",
    "fetch_kit_cx_catalog",
    "kit_cx_capabilities",
    "resolve_kit_cx_selection",
]
