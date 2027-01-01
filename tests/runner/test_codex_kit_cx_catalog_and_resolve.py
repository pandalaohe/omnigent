"""Tests for Kit v0.5.211 host-qualified CX catalog and resolve integration."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.harnesses.codex_native.app_server import (
    NativeCodexLaunch,
    codex_catalog_fingerprint,
    codex_launch_catalog_with_meta,
)
from omnigent.harnesses.codex_native.kit_cx_catalog import (
    KitCxCapabilities,
    adapt_kit_cx_catalog,
    fetch_kit_cx_catalog,
    kit_cx_capabilities,
    resolve_kit_cx_selection,
)
from omnigent.harnesses.codex_native.local_route_guard import (
    RoutedNamespaceBinding,
    assess_codex_routed_model_pick,
    read_routed_namespace_binding,
    write_routed_namespace_binding,
)
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    HostModelOptionsFrame,
)
from omnigent.inner.codex_executor import CodexExecutor
from omnigent.models import model_catalog_store
from omnigent.models.catalog_meta import (
    CATALOG_META_SCHEMA,
)


def _make_stub_collab(
    tmp_path: Path,
    *,
    catalog_doc: dict[str, Any] | None = None,
    refresh_catalog_doc: dict[str, Any] | None = None,
    resolve_responses: list[tuple[int, dict[str, Any]]] | None = None,
    legacy: bool = False,
    log_path: Path | None = None,
) -> Path:
    script = tmp_path / "stub_collab.py"
    state_file = tmp_path / "stub_state.json"
    state_file.write_text(
        json.dumps(
            {
                "catalog_doc": catalog_doc,
                "refresh_catalog_doc": refresh_catalog_doc,
                "resolve_responses": resolve_responses or [],
                "resolve_idx": 0,
            }
        ),
        encoding="utf-8",
    )
    body = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = {str(log_path) if log_path else None!r}
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

if {legacy!r}:
    print(json.dumps({{"ok": False, "error": {{"code": "BAD_ARGS", "message": "unknown"}}}}))
    sys.exit(2)

if args == ["router", "cx", "catalog", "--help"]:
    print("usage: collab router cx catalog [--refresh] [--json]")
    sys.exit(0)
if args == ["router", "cx", "resolve", "--help"]:
    print("usage: collab router cx resolve --model M [--json]")
    sys.exit(0)

state_file = Path({str(state_file)!r})
state = json.loads(state_file.read_text(encoding="utf-8"))

if args[:3] == ["router", "cx", "catalog"]:
    harness = "codex-native"
    if "--harness" in args:
        harness = args[args.index("--harness") + 1]
    use_refresh = "--refresh" in args
    if use_refresh and state["refresh_catalog_doc"]:
        doc = state["refresh_catalog_doc"]
    else:
        doc = state["catalog_doc"]
    if doc is None:
        err = {{"ok": False, "error": {{"code": "CXROUTER_REFUSED", "message": "missing"}}}}
        print(json.dumps(err))
        sys.exit(2)
    doc = json.loads(json.dumps(doc))
    doc.setdefault("launch_scope", {{}})["harness"] = harness
    print(json.dumps({{"ok": True, "result": doc}}))
    sys.exit(0)

if args[:3] == ["router", "cx", "resolve"]:
    idx = state["resolve_idx"]
    responses = state["resolve_responses"]
    if idx >= len(responses):
        err = {{"ok": False, "error": {{"code": "INTERNAL", "message": "no stub response"}}}}
        print(json.dumps(err))
        sys.exit(2)
    code, env = responses[idx]
    state["resolve_idx"] = idx + 1
    state_file.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(env))
    sys.exit(code)

print(json.dumps({{"ok": False, "error": {{"code": "BAD_ARGS", "message": "unexpected args"}}}}))
sys.exit(2)
"""
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _sample_kit_catalog(
    *,
    host: str = "HOSTA",
    harness: str = "codex-native",
    policy_revision: str = "a" * 64,
    readiness_generation: str = "rdy_0001",
    catalog_generation: str = "cat_0001",
    snapshot_id: str = "snap_0001",
    completeness: str = "complete",
    removal_authority: str = "route_models",
    per_model_removal: bool = True,
    revision_state: str = "matched",
    include_beta_mini: bool = True,
    retired_legacy: bool = True,
) -> dict[str, Any]:
    models = [
        {
            "slug": "cxrouter/demo-astra",
            "display_name": "cxrouter/demo-astra",
            "namespace": "cxrouter",
            "provider": None,
            "routing_mode": "automatic",
            "explicit": False,
            "visibility": "list",
            "hidden": False,
            "is_default": True,
            "reasoning_efforts": [
                {"effort": "low", "description": "Fast"},
                {"effort": "high", "description": "Deep"},
            ],
            "effort_choices": ["low", "high"],
            "default_effort": "high",
            "effective_limits": {"context_window": 1000000, "max_output_tokens": 128000},
            "input_modalities": ["text", "image"],
            "service_tiers": [{"id": "priority", "name": "Priority"}],
            "additional_speed_tiers": [],
            "binding_ref": None,
            "eligible": True,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
        },
        {
            "slug": "alpha/demo-astra",
            "display_name": "alpha/demo-astra",
            "namespace": "alpha",
            "provider": "alpha",
            "routing_mode": "explicit",
            "explicit": True,
            "visibility": "list",
            "hidden": False,
            "is_default": True,
            "reasoning_efforts": [
                {"effort": "low", "description": "Fast"},
                {"effort": "xhigh", "description": "Max"},
            ],
            "effort_choices": ["low", "xhigh"],
            "default_effort": "xhigh",
            "effective_limits": {"context_window": 1050000, "max_output_tokens": 128000},
            "input_modalities": ["text", "image"],
            "service_tiers": [{"id": "priority", "name": "Priority"}],
            "additional_speed_tiers": [],
            "binding_ref": "bind_alpha_001",
            "eligible": False,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
        },
        {
            "slug": "beta/demo-astra",
            "display_name": "beta/demo-astra",
            "namespace": "beta",
            "provider": "beta",
            "routing_mode": "explicit",
            "explicit": True,
            "visibility": "list",
            "hidden": False,
            "is_default": False,
            "reasoning_efforts": [
                {"effort": "low", "description": "Fast"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep"},
            ],
            "effort_choices": ["low", "medium", "high"],
            "default_effort": "medium",
            "effective_limits": {"context_window": 900000, "max_output_tokens": 64000},
            "input_modalities": ["text"],
            "service_tiers": [{"id": "standard", "name": "Standard"}],
            "additional_speed_tiers": [],
            "binding_ref": "bind_beta_001",
            "eligible": True,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
        },
        {
            "slug": "alpha/demo-hidden",
            "display_name": "alpha/demo-hidden",
            "namespace": "alpha",
            "provider": "alpha",
            "routing_mode": "explicit",
            "explicit": True,
            "visibility": "hide",
            "hidden": True,
            "is_default": False,
            "reasoning_efforts": [{"effort": "high", "description": "Hidden"}],
            "effort_choices": ["high"],
            "default_effort": "high",
            "effective_limits": {},
            "input_modalities": ["text"],
            "service_tiers": [],
            "additional_speed_tiers": [],
            "binding_ref": "bind_alpha_001",
            "eligible": True,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
        },
    ]
    if include_beta_mini:
        models.append(
            {
                "slug": "beta/demo-mini",
                "display_name": "beta/demo-mini",
                "namespace": "beta",
                "provider": "beta",
                "routing_mode": "explicit",
                "explicit": True,
                "visibility": "list",
                "hidden": False,
                "is_default": False,
                "reasoning_efforts": [{"effort": "low", "description": "Fast"}],
                "effort_choices": ["low"],
                "default_effort": "low",
                "effective_limits": {"context_window": 200000, "max_output_tokens": 32000},
                "input_modalities": ["text"],
                "service_tiers": [],
                "additional_speed_tiers": [],
                "binding_ref": "bind_beta_001",
                "eligible": True,
                "removal_authority": removal_authority,
                "per_model_removal_allowed": per_model_removal,
            }
        )
    ns_removal = "namespace_only" if revision_state in {"matched", "bypass"} else "none"
    namespaces: dict[str, Any] = {
        "cxrouter": {
            "namespace": "cxrouter",
            "routing_mode": "automatic",
            "status": "active",
            "provider": None,
            "eligible": True,
            "completeness": completeness,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
            "reason": None,
        },
        "alpha": {
            "namespace": "alpha",
            "routing_mode": "explicit",
            "status": "active",
            "provider": "alpha",
            "eligible": False,
            "completeness": completeness,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
            "reason": "quota_stop",
        },
        "beta": {
            "namespace": "beta",
            "routing_mode": "explicit",
            "status": "active",
            "provider": "beta",
            "eligible": True,
            "completeness": completeness,
            "removal_authority": removal_authority,
            "per_model_removal_allowed": per_model_removal,
            "reason": None,
        },
    }
    if retired_legacy:
        namespaces["legacy-old"] = {
            "namespace": "legacy-old",
            "routing_mode": "explicit",
            "status": "retired",
            "provider": None,
            "eligible": False,
            "completeness": "unavailable",
            "removal_authority": ns_removal,
            "per_model_removal_allowed": False,
            "reason": "provider_retired",
        }
    return {
        "schema": "collab.cx-model-catalog/1",
        "snapshot_id": snapshot_id,
        "policy_revision": policy_revision,
        "readiness_generation": readiness_generation,
        "catalog_generation": catalog_generation,
        "launch_scope": {"host": host, "zone": "omnigent", "harness": harness},
        "consistency": {
            "consistent": revision_state in {"matched", "bypass"},
            "revision_state": revision_state,
            "all_primary_complete": completeness == "complete" and per_model_removal,
            "authoritative_namespace_removals": revision_state in {"matched", "bypass"},
            "issues": [],
            "integration_gaps": [],
        },
        "routes": {
            "alpha": {
                "provider": "alpha",
                "role": "primary",
                "ready": True,
                "catalog": {"completeness": completeness, "captured_at": "2026-12-22T00:00:00Z"},
                "removal_authority": removal_authority,
                "per_model_removal_allowed": per_model_removal,
            },
            "beta": {
                "provider": "beta",
                "role": "primary",
                "ready": True,
                "catalog": {"completeness": completeness, "captured_at": "2026-12-22T00:00:00Z"},
                "removal_authority": removal_authority,
                "per_model_removal_allowed": per_model_removal,
            },
        },
        "namespaces": namespaces,
        "aliases": {
            "delta": {
                "alias": "delta",
                "target": "beta",
                "status": "active",
                "eligible": True,
                "removal_authority": "none",
                "per_model_removal_allowed": False,
            },
            "old-alias": {
                "alias": "old-alias",
                "target": None,
                "status": "retired",
                "eligible": False,
                "removal_authority": ns_removal,
                "per_model_removal_allowed": False,
                "reason": "alias_retired",
            },
        },
        "models": models,
    }


def _sample_selection_envelope(
    *,
    requested_model: str = "beta/demo-astra",
    provider: str = "beta",
    alias: str | None = None,
    explicit: bool = True,
    binding_ref: str = "bind_beta_001",
    host: str = "HOSTA",
    harness: str = "codex-native",
    policy_revision: str = "a" * 64,
    readiness_generation: str = "rdy_0001",
    catalog_generation: str = "cat_0001",
    snapshot_id: str = "snap_0001",
    effort: str | None = "medium",
    thread_existing_provider: str | None = None,
    thread_pinned: bool = False,
) -> dict[str, Any]:
    bare = requested_model.split("/", 1)[1]
    return {
        "ok": True,
        "result": {
            "schema": "collab.cx-selection/1",
            "snapshot_id": snapshot_id,
            "policy_revision": policy_revision,
            "readiness_generation": readiness_generation,
            "catalog_generation": catalog_generation,
            "launch_scope": {"host": host, "zone": "omnigent", "harness": harness},
            "requested": {
                "model": requested_model,
                "bare_model": bare,
                "namespace": alias or provider,
                "alias": alias,
                "provider": None,
                "effort": effort,
                "routing_mode": "explicit" if explicit else "automatic",
            },
            "resolved": {
                "provider": provider,
                "kind": "official",
                "explicit": explicit,
                "effective_model": f"{provider}/{bare}",
                "binding_ref": binding_ref,
                "pinned_binding_ref": binding_ref if explicit else None,
                "admission_tier": "normal",
                "effort": effort or "medium",
                "default_effort": "medium",
                "effort_choices": ["low", "medium", "high"],
                "effective_limits": {"context_window": 900000, "max_output_tokens": 64000},
            },
            "thread": {
                "provided": thread_existing_provider is not None,
                "existing_provider": thread_existing_provider,
                "pinned": thread_pinned,
                "moved": False,
            },
        },
    }


def _sample_refusal_envelope(
    refusal_class: str,
    reason: str,
    *,
    requested_model: str = "beta/demo-astra",
    message: str = "refused by router",
) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": "CXROUTER_REFUSED",
            "message": message,
            "detail": {
                "schema": "collab.cx-selection-refusal/1",
                "refusal_class": refusal_class,
                "reason": reason,
                "requested_model": requested_model,
                "requested_namespace": requested_model.split("/", 1)[0],
                "launch_scope": {"host": "HOSTA", "zone": "omnigent", "harness": "codex-native"},
            },
        },
    }


def _setup_local_router(
    tmp_path: Path, *, port: int = 15731, zone: str = "omnigent"
) -> tuple[Path, Path]:
    fake_home = tmp_path / "home"
    route_home = fake_home / ".cxrouter"
    source_home = fake_home / ".codex"
    route_home.mkdir(parents=True)
    source_home.mkdir(parents=True)
    (route_home / "routes.toml").write_text(f"port = {port}\nbypass = false\n", encoding="utf-8")
    (route_home / "local-policy.toml").write_text("schema = 1\n", encoding="utf-8")
    (source_home / "config.toml").write_text(
        f'openai_base_url = "http://127.0.0.1:{port}/codex/{zone}"\n',
        encoding="utf-8",
    )
    return fake_home, source_home


def test_windows_catalog_probe_hides_console_even_on_spawn_failure(monkeypatch):
    import subprocess
    from unittest.mock import Mock

    from omnigent.inner import _proc

    no_window = 0x08000000
    monkeypatch.setattr(_proc, "IS_POSIX", False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)
    spawn = Mock(side_effect=OSError("fixture unavailable"))
    monkeypatch.setattr(subprocess, "Popen", spawn)

    caps = kit_cx_capabilities(command=sys.executable, env={})
    assert not caps.catalog and not caps.resolve
    assert spawn.call_args_list
    for call in spawn.call_args_list:
        assert call.kwargs.get("creationflags", 0) & no_window


def test_kit_cx_capabilities_detects_new_and_legacy(tmp_path: Path) -> None:
    new_dir = tmp_path / "new"
    new_dir.mkdir()
    new_cli = _make_stub_collab(new_dir)
    legacy_dir = tmp_path / "old"
    legacy_dir.mkdir()
    old_cli = _make_stub_collab(legacy_dir, legacy=True)

    caps_new = kit_cx_capabilities(command=str(new_cli))
    caps_old = kit_cx_capabilities(command=str(old_cli))
    assert caps_new.catalog is True and caps_new.resolve is True
    assert caps_old.catalog is False and caps_old.resolve is False


def test_adapt_kit_cx_catalog_preserves_metadata_filters_hidden_and_single_default() -> None:
    doc = _sample_kit_catalog()
    rows, meta = adapt_kit_cx_catalog(doc)
    ids = [row["id"] for row in rows]
    assert "alpha/demo-hidden" not in ids
    assert ids == ["cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra", "beta/demo-mini"]
    assert meta["hidden_model_ids"] == ["alpha/demo-hidden"]
    assert sum(1 for row in rows if row.get("isDefault") is True) == 1

    alpha = next(row for row in rows if row["id"] == "alpha/demo-astra")
    beta = next(row for row in rows if row["id"] == "beta/demo-astra")
    assert alpha["model"] == "alpha/demo-astra"
    assert alpha["displayName"] == "alpha/demo-astra"
    assert alpha["defaultReasoningEffort"] == "xhigh"
    assert [e["reasoningEffort"] for e in alpha["supportedReasoningEfforts"]] == ["low", "xhigh"]
    assert alpha["serviceTiers"] == [{"id": "priority", "name": "Priority"}]
    assert alpha["inputModalities"] == ["text", "image"]
    assert alpha["effectiveLimits"] == {"context_window": 1050000, "max_output_tokens": 128000}
    assert beta["defaultReasoningEffort"] == "medium"
    assert [e["reasoningEffort"] for e in beta["supportedReasoningEfforts"]] == [
        "low",
        "medium",
        "high",
    ]
    assert beta["effectiveLimits"] == {"context_window": 900000, "max_output_tokens": 64000}

    assert meta["schema"] == CATALOG_META_SCHEMA
    assert meta["snapshot_id"] == "snap_0001"
    assert meta["policy_revision"] == "a" * 64
    assert meta["readiness_generation"] == "rdy_0001"
    assert meta["catalog_generation"] == "cat_0001"
    assert meta["host"] == "HOSTA"
    assert meta["harness"] == "codex-native"
    assert meta["zone"] == "omnigent"
    assert meta["aliases"]["delta"]["target"] == "beta"
    assert meta["namespaces"]["legacy-old"]["status"] == "retired"


@pytest.mark.parametrize("completeness", ["missing", "stale", "mixed"])
def test_fetch_kit_cx_catalog_refresh_modes(tmp_path: Path, completeness: str) -> None:
    log_path = tmp_path / "calls.jsonl"
    missing_doc = _sample_kit_catalog(
        completeness=completeness, removal_authority="none", per_model_removal=False
    )
    fresh_doc = _sample_kit_catalog(catalog_generation="cat_refreshed")
    stub = _make_stub_collab(
        tmp_path,
        catalog_doc=missing_doc,
        refresh_catalog_doc=fresh_doc,
        log_path=log_path,
    )
    route_home = tmp_path / "route"
    route_home.mkdir()

    # cached must never pass --refresh
    cached = fetch_kit_cx_catalog(route_home, harness="codex", refresh="cached", command=str(stub))
    assert cached is not None and cached.catalog_generation == "cat_0001"
    calls = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert all(
        "--refresh" not in call for call in calls if call[:3] == ["router", "cx", "catalog"]
    )

    # force must pass --refresh
    forced = fetch_kit_cx_catalog(route_home, harness="codex", refresh="force", command=str(stub))
    assert forced is not None and forced.catalog_generation == "cat_refreshed"
    calls = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert any("--refresh" in call for call in calls if call[:3] == ["router", "cx", "catalog"])

    # auto refreshes once when a ready primary route is missing/stale
    log_path.write_text("", encoding="utf-8")
    auto_res = fetch_kit_cx_catalog(
        route_home, harness="codex-native", refresh="auto", command=str(stub)
    )
    assert auto_res is not None and auto_res.catalog_generation == "cat_refreshed"
    calls = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    cat_calls = [call for call in calls if call[:3] == ["router", "cx", "catalog"]]
    assert len(cat_calls) == 2
    assert "--refresh" not in cat_calls[0]
    assert "--refresh" in cat_calls[1]


def test_resolve_kit_cx_selection_never_passes_override_stop_and_fails_closed(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "resolve_calls.jsonl"
    stub = _make_stub_collab(
        tmp_path,
        catalog_doc=_sample_kit_catalog(),
        resolve_responses=[
            (
                0,
                _sample_selection_envelope(
                    requested_model="delta/demo-astra", alias="delta", provider="beta"
                ),
            ),
            (2, _sample_refusal_envelope("conflict_or_mismatch", "binding_mismatch")),
            (0, _sample_selection_envelope(requested_model="beta/demo-astra", explicit=False)),
        ],
        log_path=log_path,
    )
    route_home = tmp_path / "route"
    route_home.mkdir()

    ok_res = resolve_kit_cx_selection(
        route_home,
        model="delta/demo-astra",
        harness="codex-native",
        expected_binding_ref="bind_beta_001",
        command=str(stub),
    )
    assert ok_res.ok is True and ok_res.provider == "beta" and ok_res.alias == "delta"

    bad_res = resolve_kit_cx_selection(
        route_home,
        model="beta/demo-astra",
        harness="codex-native",
        expected_binding_ref="bind_beta_old",
        command=str(stub),
    )
    assert bad_res.ok is False and bad_res.reason == "binding_mismatch"

    non_explicit = resolve_kit_cx_selection(
        route_home,
        model="beta/demo-astra",
        harness="codex-native",
        command=str(stub),
    )
    assert non_explicit.ok is False and non_explicit.reason == "non_explicit_resolution"

    calls = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert all("--override-stop" not in call for call in calls)


def test_direct_provider_cannot_be_reinterpreted_as_an_alias(tmp_path: Path) -> None:
    reply = _sample_selection_envelope(
        requested_model="beta/demo-astra",
        provider="alpha",
        alias="beta",
        binding_ref="bind_alpha_001",
    )
    stub = _make_stub_collab(
        tmp_path, catalog_doc=_sample_kit_catalog(), resolve_responses=[(0, reply)]
    )
    result = resolve_kit_cx_selection(tmp_path, model="beta/demo-astra", command=str(stub))
    assert not result.ok and result.refusal_class == "conflict_or_mismatch"


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("requested", "model", "alpha/demo-astra"),
        ("resolved", "provider", "alpha"),
        ("resolved", "effective_model", "beta/other"),
        ("resolved", "binding_ref", None),
        ("resolved", "pinned_binding_ref", "different"),
        ("launch_scope", "host", "HOSTB"),
        ("thread", "existing_provider", "alpha"),
    ],
)
def test_explicit_resolution_rejects_conflicting_success(
    tmp_path: Path, section: str, field: str, value: str | None
) -> None:
    reply = _sample_selection_envelope(thread_existing_provider="beta")
    reply["result"][section][field] = value
    stub = _make_stub_collab(tmp_path, resolve_responses=[(0, reply)])
    result = resolve_kit_cx_selection(
        tmp_path,
        model="beta/demo-astra",
        expected_host="HOSTA",
        thread_id="thr_pinned",
        command=str(stub),
    )
    assert not result.ok and result.refusal_class == "conflict_or_mismatch"


def test_app_server_separates_native_and_sdk_catalogs_and_uses_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    calls = tmp_path / "catalog-calls.jsonl"
    stub = _make_stub_collab(
        tmp_path, catalog_doc=_sample_kit_catalog(include_beta_mini=False), log_path=calls
    )
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    # Expose stub as 'collab'
    collab_bin = tmp_path / "collab"
    collab_bin.write_bytes(stub.read_bytes())
    collab_bin.chmod(0o755)

    launch = NativeCodexLaunch([], None, None)
    fp_native = codex_catalog_fingerprint(
        launch, codex_path="/opt/bin/codex", harness="codex-native"
    )
    fp_sdk = codex_catalog_fingerprint(launch, codex_path="/opt/bin/codex", harness="codex")
    assert fp_native != fp_sdk

    rows_native, meta_native = asyncio.run(
        codex_launch_catalog_with_meta(launch=launch, harness="codex-native")
    )
    _make_stub_collab(tmp_path, catalog_doc=_sample_kit_catalog(), log_path=calls)
    rows_sdk, meta_sdk = asyncio.run(
        codex_launch_catalog_with_meta(launch=launch, harness="codex")
    )
    assert rows_native is not None and meta_native is not None
    assert rows_sdk is not None and meta_sdk is not None
    assert meta_native["harness"] == "codex-native"
    assert meta_sdk["harness"] == "codex"
    assert any(r["id"] == "beta/demo-astra" for r in rows_native)
    assert any(r["id"] == "beta/demo-astra" for r in rows_sdk)

    # HostProcess passes harness through to _handle_model_options
    daemon = HostProcess.__new__(HostProcess)
    frame = HostModelOptionsFrame(request_id="req1", harness="codex", refresh="cached")
    assert all(row["id"] != "beta/demo-mini" for row in rows_native)
    before_cache_read = calls.read_bytes()
    result = asyncio.run(daemon._handle_model_options(frame))
    assert result.status == "ok"
    assert any(row["id"] == "beta/demo-mini" for row in result.models)
    assert calls.read_bytes() == before_cache_read


def test_kit_preview_timeout_shares_probe_without_publishing_stale_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.codex_native import app_server, kit_cx_catalog

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(app_server, "_PICKER_CATALOG_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(
        kit_cx_catalog,
        "kit_cx_capabilities",
        lambda: KitCxCapabilities(catalog=True, resolve=True),
    )
    calls: list[str | None] = []
    release = threading.Event()
    rows, metadata = adapt_kit_cx_catalog(_sample_kit_catalog())

    def fetch(*_args: object, refresh: str | None, **_kwargs: object) -> Any:
        calls.append(refresh)
        if refresh != "force":
            assert release.wait(3)
        return SimpleNamespace(rows=rows, catalog_meta=metadata)

    monkeypatch.setattr(kit_cx_catalog, "fetch_kit_cx_catalog", fetch)
    launch = NativeCodexLaunch([], None, None)
    scope = app_server._kit_catalog_scope(launch, codex_path=None, harness="codex-native")
    assert scope is not None
    model_catalog_store.write_catalog("codex-native", scope[1], rows, catalog_meta=metadata)

    async def exercise() -> None:
        try:
            first, second = await asyncio.gather(
                *(codex_launch_catalog_with_meta(launch=launch, preview=True) for _ in range(2))
            )
            assert first == second == (rows, {**metadata, "consistent": False})
            assert calls == [None]
        finally:
            release.set()
        assert await codex_launch_catalog_with_meta(launch=launch, refresh="force") == (
            rows,
            metadata,
        )
        assert calls == [None, "force"]

    asyncio.run(exercise())


def test_assess_codex_routed_model_pick_delegates_to_kit_and_omits_auto_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home, source_home = _setup_local_router(tmp_path)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    log_path = tmp_path / "kit_resolve.jsonl"
    stub = _make_stub_collab(
        tmp_path,
        resolve_responses=[
            (
                0,
                _sample_selection_envelope(
                    requested_model="beta/demo-astra", provider="beta", binding_ref="bind_beta_001"
                ),
            ),
            (2, _sample_refusal_envelope("conflict_or_mismatch", "binding_mismatch")),
            (2, _sample_refusal_envelope("thread_conflict", "thread_route_conflict")),
            (
                3,
                _sample_refusal_envelope(
                    "exhausted", "quota_stop", requested_model="alpha/demo-astra"
                ),
            ),
        ],
        log_path=log_path,
    )
    collab_bin = tmp_path / "collab"
    collab_bin.write_bytes(stub.read_bytes())
    collab_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")

    launch = NativeCodexLaunch([], None, None)

    # Automatic cxrouter omits Kit resolve / admission call
    auto_a = assess_codex_routed_model_pick(
        "cxrouter/demo-astra",
        launch=launch,
        source_home=source_home,
        bridge_dir=bridge_dir,
        base=fake_home,
    )
    assert auto_a.reason == "auto_route" and not auto_a.blocks_launch
    assert not log_path.exists()

    # Manual explicit pick delegates to Kit resolve
    ok_a = assess_codex_routed_model_pick(
        "beta/demo-astra",
        launch=launch,
        source_home=source_home,
        bridge_dir=bridge_dir,
        base=fake_home,
        harness="codex-native",
        thread_id="thr_1",
    )
    assert ok_a.blocks_launch is False
    assert ok_a.binding_ref == "bind_beta_001"
    assert ok_a.policy_revision == "a" * 64
    assert ok_a.readiness_generation == "rdy_0001"

    # Save extended binding and verify legacy 8-field reads remain compatible
    assert write_routed_namespace_binding(
        bridge_dir,
        RoutedNamespaceBinding(
            pick="beta/demo-astra",
            namespace="beta",
            kind="route",
            target="beta",
            route_home=str((fake_home / ".cxrouter").absolute()),
            source_home=str(source_home.resolve()),
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            policy_revision="a" * 64,
            readiness_generation="rdy_0001",
            binding_ref="bind_beta_001",
            snapshot_id="snap_0001",
            thread_id="thr_1",
        ),
    )
    loaded = read_routed_namespace_binding(bridge_dir)
    assert (
        loaded is not None
        and loaded.binding_ref == "bind_beta_001"
        and loaded.thread_id == "thr_1"
    )

    with monkeypatch.context() as downgraded:
        downgraded.setattr(
            "omnigent.harnesses.codex_native.kit_cx_catalog.kit_cx_capabilities",
            lambda: KitCxCapabilities(catalog=False, resolve=False),
        )
        blocked = assess_codex_routed_model_pick(
            "beta/demo-astra",
            launch=launch,
            source_home=source_home,
            bridge_dir=bridge_dir,
            base=fake_home,
        )
        assert blocked.blocks_launch and blocked.reason == "binding_unverified"
        assert read_routed_namespace_binding(bridge_dir) == loaded

    # Account rotation refusal
    rot = assess_codex_routed_model_pick(
        "beta/demo-astra",
        launch=launch,
        source_home=source_home,
        bridge_dir=bridge_dir,
        base=fake_home,
        harness="codex-native",
        thread_id="thr_1",
    )
    assert rot.blocks_launch is True and rot.reason == "binding_mismatch"

    # Thread route conflict refusal
    tconf = assess_codex_routed_model_pick(
        "beta/demo-astra",
        launch=launch,
        source_home=source_home,
        bridge_dir=bridge_dir,
        base=fake_home,
        harness="codex-native",
        thread_id="thr_other",
    )
    assert tconf.blocks_launch is True and tconf.reason == "thread_route_conflict"

    # Quota stop floor preserved
    qstop = assess_codex_routed_model_pick(
        "alpha/demo-astra",
        launch=launch,
        source_home=source_home,
        bridge_dir=None,
        base=fake_home,
        harness="codex-native",
    )
    assert qstop.blocks_launch is True and qstop.reason == "quota_stop"

    # Verify binding_ref was forwarded on rotation check and --override-stop never passed
    lines = [
        json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line
    ]
    resolve_lines = [
        line for line in lines if line[:3] == ["router", "cx", "resolve"] and "--help" not in line
    ]
    assert len(resolve_lines) == 4
    assert "--expected-binding-ref" in resolve_lines[1]
    assert "bind_beta_001" in resolve_lines[1]
    assert all("--override-stop" not in line for line in resolve_lines)


@pytest.mark.parametrize("provider", ["openai", "custom_local"])
def test_codex_sdk_executor_preserves_manual_routed_pick_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    from omnigent.inner import codex_executor
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, Message

    fake_home, source_home = _setup_local_router(tmp_path)
    if provider == "custom_local":
        (source_home / "config.toml").write_text(
            'model_provider = "custom_local"\n'
            "[model_providers.custom_local]\n"
            'base_url = "http://127.0.0.1:15731/codex/omnigent"\n',
            encoding="utf-8",
        )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(codex_executor, "codex_home_staging_root", lambda: tmp_path / "staging")
    accepted = _sample_selection_envelope(
        requested_model="beta/demo-astra",
        provider="beta",
        harness="codex",
        binding_ref="bind_sdk_1",
    )
    stub = _make_stub_collab(
        tmp_path,
        resolve_responses=[
            (0, accepted),
            (0, accepted),
            (2, _sample_refusal_envelope("conflict_or_mismatch", "binding_mismatch")),
        ],
    )
    collab_bin = tmp_path / "collab"
    collab_bin.write_bytes(stub.read_bytes())
    collab_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")

    fake_codex = tmp_path / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)

    seen_models: list[str | None] = []

    class _FakeSession:
        def __init__(self, **_kwargs: Any) -> None:
            self.thread_id = "thr_sdk_1"
            self._transport_error = None
            self._closing = False
            self.cleaned = True

        async def run_turn(self, *, model: str | None, **_kwargs: Any):
            seen_models.append(model)
            return
            yield  # pragma: no cover

        async def close(self) -> None:
            pass

    executor = CodexExecutor(
        codex_path=str(fake_codex),
        cwd=str(tmp_path),
        model="beta/demo-astra",
        model_provider_override=provider,
        app_session_factory=_FakeSession,  # type: ignore[arg-type]
    )

    async def _run_once(
        messages: list[Message], model: str = "beta/demo-astra", *, explicit: bool = False
    ) -> list[Any]:
        config = ExecutorConfig(
            model=model, extra={"model_override_source": "explicit"} if explicit else {}
        )
        return [ev async for ev in executor.run_turn(messages, [], "sys", config)]

    msgs = [Message(role="user", content="hello")]
    assert not asyncio.run(_run_once(msgs, "cxrouter/demo-astra"))
    assert seen_models == [None]
    assert not asyncio.run(_run_once(msgs, "cxrouter/demo-astra", explicit=True))
    assert seen_models == [None, "cxrouter/demo-astra"]
    seen_models.clear()

    with monkeypatch.context() as failed_store:
        failed_store.setattr(
            "omnigent.harnesses.codex_native.local_route_guard.write_routed_namespace_binding",
            lambda *_: False,
        )
        (error,) = asyncio.run(_run_once(msgs))
        assert isinstance(error, ExecutorError) and error.retryable
        assert not seen_models

    events_ok = asyncio.run(_run_once(msgs))
    assert seen_models == ["beta/demo-astra"]
    assert not any(isinstance(ev, ExecutorError) for ev in events_ok)

    # Second turn fails closed on binding_mismatch without calling fake session again
    events_bad = asyncio.run(_run_once(msgs))
    assert seen_models == ["beta/demo-astra"]
    assert len(events_bad) == 1
    assert isinstance(events_bad[0], ExecutorError)
    assert events_bad[0].retryable is False
    assert "binding" in events_bad[0].message.lower()


def test_codex_sdk_explicit_cxrouter_picker_via_message_event_on_reused_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-request model_override survives the auto namespace guard across turns."""
    from omnigent.inner import codex_executor
    from omnigent.inner.executor import TurnComplete
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import MessageEvent, TurnContext

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(codex_executor, "codex_home_staging_root", lambda: tmp_path / "staging")
    default_model = "cxrouter/demo-astra"
    changed_model = "cxrouter/demo-mini"
    # The retired launch-environment marker must have no influence: it matches
    # the default id, so any ambient-env pin would break the clear-to-automatic case.
    monkeypatch.setenv("HARNESS_CODEX_EXPLICIT_MODEL", default_model)

    fake_codex = tmp_path / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)

    seen_models: list[str | None] = []
    seen_sessions: list[int] = []
    session_count = 0

    class _FakeSession:
        def __init__(self, **_kwargs: Any) -> None:
            nonlocal session_count
            self.session_index = session_count
            session_count += 1
            self.thread_id = f"thr_sdk_explicit_{self.session_index}"
            self._transport_error = None
            self._closing = False
            self.cleaned = True

        async def run_turn(self, *, model: str | None, **_kwargs: Any):
            seen_models.append(model)
            seen_sessions.append(self.session_index)
            yield TurnComplete(response="ok")

        async def close(self) -> None:
            pass

    executor = CodexExecutor(
        codex_path=str(fake_codex),
        cwd=str(tmp_path),
        model=default_model,
        app_session_factory=_FakeSession,  # type: ignore[arg-type]
    )
    adapter = ExecutorAdapter(
        executor_factory=lambda: executor,
        harness_label="Codex",
        startup_source="codex",
    )

    async def _run(override: str | None) -> None:
        body: dict[str, Any] = {
            "type": "message",
            "role": "user",
            "content": "hello",
            "model": "codex",
        }
        if override is not None:
            body["model_override"] = override
        request = MessageEvent.model_validate(body).to_create_request()
        ctx = TurnContext(
            response_id=f"resp_explicit_{len(seen_models)}",
            event_queue=asyncio.Queue(),
            cancelled=asyncio.Event(),
        )
        await adapter.run_turn(request, ctx)
        assert adapter._executor is executor

    async def _exercise() -> None:
        # Explicit pick equal to the spec default, twice (warm session reuse).
        await _run(default_model)
        await _run(default_model)
        # Explicit change to another model (cold session replacement).
        await _run(changed_model)
        # Omitted override clears back to automatic on the same reused executor.
        await _run(None)

    asyncio.run(_exercise())
    assert seen_models == [default_model, default_model, changed_model, None]
    assert seen_sessions == [0, 0, 1, 2]


@pytest.mark.parametrize(
    "app_server_default", [None, "low"], ids=["kit-only", "different-default"]
)
def test_sdk_effort_reset_uses_bound_route_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app_server_default: str | None
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.inner import codex_executor
    from omnigent.inner.codex_executor import _CodexAppServerSession
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, Message
    from tests.inner.test_codex_executor import _FakeProcess

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(codex_executor, "codex_home_staging_root", lambda: tmp_path / "staging")
    model = "beta/demo-astra"
    responses = [
        (
            0,
            _sample_selection_envelope(
                requested_model=model, provider="beta", harness="codex", effort=effort
            ),
        )
        for effort in ("high", None, None)
    ]
    for _, selection in responses:
        selection["result"]["resolved"]["effective_limits"]["auto_compact_token_limit"] = 180000
    stub = _make_stub_collab(tmp_path, resolve_responses=responses)
    collab_bin = tmp_path / "collab"
    collab_bin.write_bytes(stub.read_bytes())
    collab_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    fake_codex = tmp_path / "codex"
    fake_codex.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_codex.chmod(0o755)

    methods: list[str] = []
    settings_updates: list[tuple[str, str]] = []
    turns: list[str] = []

    def app_session_factory(**kwargs: Any) -> _CodexAppServerSession:
        session = _CodexAppServerSession(**kwargs)
        session.start = AsyncMock()
        session._proc = _FakeProcess()  # type: ignore[assignment]

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            methods.append(method)
            if method == "thread/start":
                assert params["model"] == model
                assert "modelProvider" not in params
                assert params["config"]["model_auto_compact_token_limit"] == 180000
                assert params["config"]["model_reasoning_effort"] == "high"
                return {
                    "result": {
                        "thread": {"id": "sdk-thread"},
                        "model": model,
                        "reasoningEffort": app_server_default,
                    }
                }
            if method == "model/list":
                return {"result": {"data": []}}
            if method == "thread/settings/update":
                settings_updates.append((params["threadId"], params["effort"]))
                return {"result": {}}
            assert method == "turn/start"
            turns.append(params["threadId"])
            turn = {"id": f"turn-{len(turns)}"}
            session._events.put_nowait({"method": "turn/completed", "params": {"turn": turn}})
            return {"result": {"turn": turn}}

        session._request = AsyncMock(side_effect=request)
        return session

    executor = CodexExecutor(
        codex_path=str(fake_codex),
        cwd=str(tmp_path),
        model=model,
        app_session_factory=app_session_factory,
    )

    async def exercise() -> None:
        for effort in ("high", None, None):
            messages = [Message(role="user", content="synthetic turn")]
            config = ExecutorConfig(model=model, extra={"reasoning_effort": effort})
            events = [event async for event in executor.run_turn(messages, [], "", config)]
            assert not [event for event in events if isinstance(event, ExecutorError)]

    asyncio.run(exercise())
    assert methods.count("thread/start") == 1
    assert "model/list" not in methods
    assert settings_updates == [("sdk-thread", "high"), ("sdk-thread", "medium")]
    assert turns == ["sdk-thread"] * 3


@pytest.mark.parametrize("fault", [None, "missing-spec", "assessment-error"])
def test_native_controls_uses_kit_catalog_and_persists_extended_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None
) -> None:
    """Verify _codex_native_model_options uses Kit rows and updates persist thread/binding."""
    import uuid

    from omnigent.harnesses.codex_native import app_server as codex_app
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import local_route_guard as guard
    from omnigent.runner import create_runner_app
    from omnigent.runner.session_init_protocol import (
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec
    from tests.runner.test_codex_routed_model_guard import (
        NullServerClient,
        _FakeCodexClient,
        _FakeProcessManager,
        _runner_client,
        _ScriptedHarnessClient,
    )

    fake_home, source_home = _setup_local_router(tmp_path)
    calls = tmp_path / "live-calls.jsonl"
    # The stub implements catalog and resolve, without deferred thread switching.
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.kit_session_home.legacy_picker_config", lambda _: None
    )
    stub = _make_stub_collab(
        tmp_path,
        catalog_doc=_sample_kit_catalog(),
        log_path=calls,
        resolve_responses=[
            (
                0,
                _sample_selection_envelope(
                    requested_model="beta/demo-astra",
                    provider="beta",
                    binding_ref="bind_live_1",
                    effort="high",
                ),
            ),
            (
                0,
                _sample_selection_envelope(
                    requested_model="beta/demo-astra",
                    provider="beta",
                    binding_ref="bind_live_1",
                ),
            ),
            (
                2,
                _sample_refusal_envelope("thread_conflict", "thread_route_conflict"),
            ),
        ],
    )
    collab_bin = tmp_path / "collab"
    collab_bin.write_bytes(stub.read_bytes())
    collab_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    settings_updates: list[dict[str, Any]] = []

    class RecordingCodexClient(_FakeCodexClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            assert method != "model/list", "Kit resolution owns this model's effort"
            if method == "thread/settings/update":
                settings_updates.append(params)
            return await super().request(method, params)

    fake_client = RecordingCodexClient("ws://127.0.0.1:43219", "omnigent-codex-native-runner")
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *args, **kwargs: fake_client)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=None if fault == "missing-spec" else resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    session_home.mkdir(parents=True, exist_ok=True)
    (session_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model_reasoning_effort = "high"\n' + ('model = "beta/demo-astra"\n' if fault else ""),
        encoding="utf-8",
    )

    async def _exercise() -> None:
        async with _runner_client(app) as client:
            codex_native_bridge.write_bridge_state(
                bridge_dir,
                codex_native_bridge.CodexNativeBridgeState(
                    session_id=session_id,
                    socket_path="ws://127.0.0.1:43219",
                    thread_id="thr_live_kit",
                    codex_home=str(session_home),
                ),
            )
            init = RunnerSessionInitEnvelope(
                protocol_version=2,
                server_version="0.14.0",
                session_id=session_id,
                agent_id="test-agent",
                suppress_recovery_turn=True,
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    harness_override="codex-native",
                ),
            )
            created = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "test-agent",
                    "session_init": init.model_dump(mode="json"),
                },
            )
            assert created.status_code == 201, created.text
            if fault is not None:
                existing = RoutedNamespaceBinding(
                    pick="beta/demo-astra",
                    namespace="beta",
                    kind="route",
                    target="beta",
                    route_home=str(fake_home / ".cxrouter"),
                    source_home=str(source_home),
                    port=15731,
                    zone="omnigent",
                    binding_ref="bind_live_1",
                    thread_id="thr_live_kit",
                )
                assert write_routed_namespace_binding(bridge_dir, existing)
                if fault == "assessment-error":

                    def fail_assessment(*_args: Any, **_kwargs: Any) -> Any:
                        raise RuntimeError("synthetic assessment failure")

                    monkeypatch.setattr(guard, "assess_codex_routed_model_pick", fail_assessment)
                effort = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "effort_change", "effort": "low"},
                )
                assert effort.status_code == 503, effort.text
                assert effort.json()["error"] == "codex_routed_model_unavailable"
                assert settings_updates == []
                assert read_routed_namespace_binding(bridge_dir) == existing
                return
            opts = await client.get(f"/v1/sessions/{session_id}/model-options")
            assert opts.status_code == 200, opts.text
            model_ids = [row["id"] for row in opts.json()["models"]]
            assert "beta/demo-astra" in model_ids and "alpha/demo-astra" in model_ids

            switched = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "model_change", "model": "beta/demo-astra"},
            )
            assert switched.status_code == 204, switched.text
            binding = read_routed_namespace_binding(bridge_dir)
            assert binding is not None
            assert binding.binding_ref == "bind_live_1"
            assert binding.thread_id == "thr_live_kit"
            assert settings_updates[-1]["effort"] == "high"

            reset = await client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "effort_change", "effort": None}
            )
            assert reset.status_code == 204, reset.text
            assert settings_updates[-1]["effort"] == "medium"
            reset_binding = read_routed_namespace_binding(bridge_dir)
            assert reset_binding == dataclasses.replace(
                binding, requested_effort=None, resolved_effort="medium"
            )
            resolve_calls = [
                call
                for line in calls.read_text().splitlines()
                if (call := json.loads(line))[:3] == ["router", "cx", "resolve"]
                and "--json" in call
            ]
            assert resolve_calls[0][resolve_calls[0].index("--effort") + 1] == "high"
            assert "--effort" not in resolve_calls[1]

            refused = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "model_change", "model": "alpha/demo-astra"},
            )
            assert refused.status_code == 409, refused.text
            assert read_routed_namespace_binding(bridge_dir) == reset_binding

    asyncio.run(_exercise())


def _make_dynamic_stub_collab(
    tmp_path: Path,
    *,
    state_file: Path,
    log_path: Path,
) -> Path:
    """Create a synthetic collab executable driven by a mutable JSON state file."""
    collab_bin = tmp_path / "collab"
    body = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args in (
    ["router", "cx", "catalog", "--help"],
    ["router", "cx", "resolve", "--help"],
):
    print("usage: collab router cx [catalog|resolve]")
    sys.exit(0)

state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))

if args[:3] == ["router", "cx", "catalog"]:
    harness = args[args.index("--harness") + 1] if "--harness" in args else "codex-native"
    use_refresh = "--refresh" in args
    doc = state.get("refresh_catalog_doc") if use_refresh else state.get("catalog_doc")
    if doc is None:
        err = {{"ok": False, "error": {{"code": "CXROUTER_REFUSED", "message": "missing"}}}}
        print(json.dumps(err))
        sys.exit(2)
    doc = json.loads(json.dumps(doc))
    doc.setdefault("launch_scope", {{}})["harness"] = harness
    print(json.dumps({{"ok": True, "result": doc}}))
    sys.exit(0)

if args[:3] == ["router", "cx", "resolve"]:
    model = args[args.index("--model") + 1] if "--model" in args else ""
    overrides = state.get("resolve_override")
    if overrides is not None:
        code, env = overrides
        print(json.dumps(env))
        sys.exit(code)
    by_model = state.get("resolve_by_model", {{}})
    if model in by_model:
        code, env = by_model[model]
        print(json.dumps(env))
        sys.exit(code)
    err = {{"ok": False, "error": {{"code": "CXROUTER_REFUSED", "message": "unconfigured"}}}}
    print(json.dumps(err))
    sys.exit(2)

print(json.dumps({{"ok": False, "error": {{"code": "BAD_ARGS", "message": "unexpected args"}}}}))
sys.exit(2)
"""
    collab_bin.write_text(body, encoding="utf-8")
    collab_bin.chmod(collab_bin.stat().st_mode | stat.S_IXUSR)
    return collab_bin


@pytest.mark.parametrize("host_default_provider", ["alpha", "beta"])
def test_kit_catalog_reprobe_staleness_and_relay_fallback_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_default_provider: str,
) -> None:
    """Kit catalog owns reprobe, clears stale non-Kit entries, and refreshes relay fallbacks."""
    import time

    from omnigent.harnesses.codex_native import app_server as codex_app
    from tests.runner.conftest import (
        REAL_CODEX_LAUNCH_CATALOG,
        REAL_CODEX_REPROBED_LAUNCH_CATALOG,
    )

    fake_home, source_home = _setup_local_router(tmp_path)
    (source_home / "config.toml").write_text(
        f'model = "{host_default_provider}/demo-astra"\n'
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(
        codex_app, "codex_reprobed_launch_catalog", REAL_CODEX_REPROBED_LAUNCH_CATALOG
    )

    def fail_probe(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("must not fall back to single-identity app-server probe")

    monkeypatch.setattr(codex_app, "probe_codex_model_options", fail_probe)

    fallback_doc = _sample_kit_catalog(
        completeness="partial", removal_authority="none", per_model_removal=False
    )
    fallback_doc["models"] = [
        row
        for row in fallback_doc["models"]
        if row["slug"] == f"{host_default_provider}/demo-astra"
    ]
    fallback_doc["routes"][host_default_provider]["catalog"]["source"] = "relay_models_fallback"
    full_doc = _sample_kit_catalog(catalog_generation="cat_refreshed")
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"catalog_doc": fallback_doc, "refresh_catalog_doc": full_doc}),
        encoding="utf-8",
    )
    calls = tmp_path / "calls.jsonl"
    _make_dynamic_stub_collab(tmp_path, state_file=state_file, log_path=calls)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")

    launch = NativeCodexLaunch([], None, None)
    old_ts = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 120.0
    for harness in ("codex-native", "codex"):
        legacy_fp = codex_catalog_fingerprint(launch, codex_path=sys.executable, harness=harness)
        model_catalog_store.write_catalog(
            harness,
            legacy_fp,
            [
                {
                    "id": f"{host_default_provider}/demo-astra",
                    "model": f"{host_default_provider}/demo-astra",
                }
            ],
        )
        legacy_path = model_catalog_store.catalog_path(harness, legacy_fp)
        os.utime(legacy_path, (old_ts, old_ts))

    async def _exercise() -> None:
        rows, meta = await codex_launch_catalog_with_meta(launch=launch, refresh=None)
        assert rows is not None and meta is not None
        ids = {row["id"] for row in rows}
        assert {"cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra"} <= ids
        cat_calls = [
            json.loads(line)
            for line in calls.read_text(encoding="utf-8").splitlines()
            if json.loads(line)[:3] == ["router", "cx", "catalog"] and "--help" not in line
        ]
        assert len(cat_calls) == 2
        assert "--refresh" not in cat_calls[0]
        assert "--refresh" in cat_calls[1]

        reprobed = await codex_app.codex_reprobed_launch_catalog(launch=launch)
        assert reprobed is not None
        assert {"cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra"} <= {
            row["id"] for row in reprobed
        }

        models = await codex_app.codex_launch_models(launch=launch)
        assert models is not None and models.stale is False
        assert {"cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra"} <= {
            row["id"] for row in models.rows
        }
        reloaded = await codex_app.codex_launch_models(launch=launch, reload=True)
        assert reloaded is not None and reloaded.stale is False
        assert {"cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra"} <= {
            row["id"] for row in reloaded.rows
        }

        daemon = HostProcess.__new__(HostProcess)
        for harness in ("codex-native", "codex"):
            for refresh_mode in (None, "auto", "force", "cached"):
                result = await daemon._handle_model_options(
                    HostModelOptionsFrame(
                        request_id=f"req-{harness}-{refresh_mode}",
                        harness=harness,
                        refresh=refresh_mode,
                    )
                )
                assert result.status == "ok", (harness, refresh_mode, result.error)
                result_ids = {row["id"] for row in result.models}
                assert {"cxrouter/demo-astra", "alpha/demo-astra", "beta/demo-astra"} <= result_ids
                defaults = [row["id"] for row in result.models if row.get("isDefault") is True]
                assert defaults == ["cxrouter/demo-astra"]

    asyncio.run(_exercise())


@pytest.mark.parametrize("mode", ["missing-spec", "kit-unavailable", "bare-model-clears-binding"])
def test_native_controls_kit_catalog_fail_closed_and_bare_model_clears_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Keep local-router options on Kit (even without spec), fail closed, clear on bare pick."""
    import uuid

    from omnigent.harnesses.codex_native import app_server as codex_app
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import kit_cx_catalog
    from omnigent.runner import create_runner_app
    from omnigent.runner.session_init_protocol import (
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )
    from omnigent.spec.types import AgentSpec, ExecutorSpec
    from tests.runner.test_codex_routed_model_guard import (
        NullServerClient,
        _FakeCodexClient,
        _FakeProcessManager,
        _runner_client,
        _ScriptedHarnessClient,
    )

    fake_home, source_home = _setup_local_router(tmp_path)
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "catalog_doc": None if mode == "kit-unavailable" else _sample_kit_catalog(),
                "refresh_catalog_doc": None,
            }
        ),
        encoding="utf-8",
    )
    calls = tmp_path / "calls.jsonl"
    _make_dynamic_stub_collab(tmp_path, state_file=state_file, log_path=calls)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolve_spec(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    model_list_calls: list[str] = []
    settings_updates: list[dict[str, Any]] = []

    class RecordingClient(_FakeCodexClient):
        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "model/list":
                model_list_calls.append(method)
                return {
                    "result": {"data": [{"id": "alpha/demo-astra", "model": "alpha/demo-astra"}]}
                }
            if method == "thread/settings/update":
                settings_updates.append(params)
            return await super().request(method, params)

    fake_client = RecordingClient("ws://127.0.0.1:43220", "omnigent-codex-native-runner")
    monkeypatch.setattr(codex_app, "client_for_transport", lambda *args, **kwargs: fake_client)
    monkeypatch.setattr(
        codex_app,
        "resolve_codex_effort_for_model",
        lambda *_args, **_kwargs: asyncio.sleep(0, result="high"),
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=None if mode == "missing-spec" else resolve_spec,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = uuid.uuid4().hex
    bridge_dir = codex_native_bridge.bridge_dir_for_bridge_id(session_id)
    session_home = codex_native_bridge.codex_home_for_bridge_dir(bridge_dir)
    session_home.mkdir(parents=True, exist_ok=True)
    (session_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model = "beta/demo-astra"\n'
        'model_reasoning_effort = "high"\n',
        encoding="utf-8",
    )
    if mode == "missing-spec":
        codex_native_bridge.write_unmirrored_codex_settings(
            bridge_dir, {"model": "alpha/demo-astra"}
        )
    if mode == "kit-unavailable":
        monkeypatch.setattr(kit_cx_catalog, "fetch_kit_cx_catalog", lambda *_a, **_kw: None)

    async def _exercise() -> None:
        async with _runner_client(app) as client:
            codex_native_bridge.write_bridge_state(
                bridge_dir,
                codex_native_bridge.CodexNativeBridgeState(
                    session_id=session_id,
                    socket_path="ws://127.0.0.1:43220",
                    thread_id="thr_controls_test",
                    codex_home=str(session_home),
                ),
            )
            init = RunnerSessionInitEnvelope(
                protocol_version=2,
                server_version="0.14.0",
                session_id=session_id,
                agent_id="test-agent",
                suppress_recovery_turn=True,
                snapshot=RunnerSessionInitSnapshot(
                    created_at=0,
                    updated_at=0,
                    harness_override="codex-native",
                ),
            )
            created = await client.post(
                "/v1/sessions",
                json={
                    "session_id": session_id,
                    "agent_id": "test-agent",
                    "session_init": init.model_dump(mode="json"),
                },
            )
            assert created.status_code == 201, created.text

            if mode == "missing-spec":
                opts = await client.get(f"/v1/sessions/{session_id}/model-options")
                assert opts.status_code == 200, opts.text
                models = opts.json()["models"]
                ids = {row["id"] for row in models}
                assert {"alpha/demo-astra", "beta/demo-astra"} <= ids
                defaults = [row["id"] for row in models if row.get("isDefault") is True]
                assert defaults == ["alpha/demo-astra"]
                assert model_list_calls == []
                return

            if mode == "kit-unavailable":
                opts = await client.get(f"/v1/sessions/{session_id}/model-options")
                assert opts.status_code == 503, opts.text
                assert model_list_calls == []
                return

            existing = RoutedNamespaceBinding(
                pick="beta/demo-astra",
                namespace="beta",
                kind="route",
                target="beta",
                route_home=str(fake_home / ".cxrouter"),
                source_home=str(source_home),
                port=15731,
                zone="omnigent",
                binding_ref="bind_beta_001",
                thread_id="thr_controls_test",
            )
            assert write_routed_namespace_binding(bridge_dir, existing)
            switched = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "model_change", "model": "demo-bare"},
            )
            assert switched.status_code == 204, switched.text
            assert settings_updates[-1]["model"] == "demo-bare"
            assert read_routed_namespace_binding(bridge_dir) is None

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("host_default", "selected", "selected_provider", "selected_bind"),
    [
        ("alpha", "beta/demo-astra", "beta", "bind_beta_001"),
        ("beta", "alpha/demo-astra", "alpha", "bind_alpha_001"),
    ],
)
def test_bidirectional_default_native_websocket_lifecycle_and_instance_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_default: str,
    selected: str,
    selected_provider: str,
    selected_bind: str,
) -> None:
    """Test automatic cxrouter, explicit pin, sticky resume, refusal, and isolation."""
    import uuid
    from unittest.mock import AsyncMock
    from urllib.parse import urlsplit

    from websockets.asyncio.server import Server, ServerConnection, serve

    from omnigent.entities.session_resources import SessionResourceView
    from omnigent.harnesses.codex_native import app_server as codex_app
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native.local_route_guard import (
        CodexRoutedModelUnavailableError,
        backfill_routed_namespace_binding_thread_id,
    )
    from omnigent.inner import codex_native_executor
    from omnigent.inner.codex_native_executor import _CodexNativeSettingsUpdateFailed
    from omnigent.runner.native import orchestration as runner_native
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.session_default_modes import SPEED_TIER_LABEL_KEY
    from omnigent.spec.types import AgentSpec, ExecutorSpec
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL
    from tests.runner.conftest import (
        REAL_CODEX_LAUNCH_CATALOG,
        REAL_CODEX_REPROBED_LAUNCH_CATALOG,
    )

    class _FakeLoopbackCodexPeer:
        def __init__(self, host: str, port: int) -> None:
            self.host = host
            self.port = port
            self.server: Server | None = None
            self.ws_url = ""
            self.requests: list[tuple[str, dict[str, Any]]] = []
            self.next_settings_error: dict[str, Any] | None = None
            self._turn_seq = 0

        async def start(self) -> None:
            self.server = await serve(self.handle, self.host, self.port)
            bound_port = self.server.sockets[0].getsockname()[1]
            self.ws_url = f"ws://{self.host}:{bound_port}"

        async def stop(self) -> None:
            if self.server is not None:
                self.server.close()
                await self.server.wait_closed()
                self.server = None

        async def handle(self, websocket: ServerConnection) -> None:
            async for raw in websocket:
                message = json.loads(raw)
                method = message["method"]
                params = message.get("params", {})
                self.requests.append((method, params))
                if method == "initialized":
                    continue
                result: dict[str, Any] = {}
                if method == "initialize":
                    result = {"userAgent": "fake-codex-peer"}
                elif method == "config/read":
                    result = {"config": {}}
                elif method == "thread/resume":
                    resumed_provider = params.get("modelProvider") or "openai"
                    result = {
                        "thread": {
                            "id": params["threadId"],
                            "modelProvider": resumed_provider,
                        },
                        "modelProvider": resumed_provider,
                        "model": params.get("model") or "cxrouter/demo-astra",
                    }
                elif method == "thread/settings/update":
                    if self.next_settings_error is not None:
                        err = self.next_settings_error
                        self.next_settings_error = None
                        await websocket.send(json.dumps({"id": message["id"], "error": err}))
                        continue
                    result = {}
                elif method == "turn/start":
                    self._turn_seq += 1
                    result = {"turn": {"id": f"turn_{self._turn_seq}"}}
                await websocket.send(json.dumps({"id": message["id"], "result": result}))

        def methods(self, name: str) -> list[dict[str, Any]]:
            return [params for method, params in self.requests if method == name]

    fake_home, source_home = _setup_local_router(tmp_path)
    (source_home / "config.toml").write_text(
        f'model = "{host_default}/demo-astra"\n'
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n',
        encoding="utf-8",
    )
    skill_dir = source_home / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    partial_catalog = _sample_kit_catalog(
        completeness="partial", removal_authority="none", per_model_removal=False
    )
    partial_catalog["models"] = [
        row for row in partial_catalog["models"] if row["slug"] != selected
    ]
    full_catalog = _sample_kit_catalog()
    resolve_by_model = {
        "alpha/demo-astra": (
            0,
            _sample_selection_envelope(
                requested_model="alpha/demo-astra",
                provider="alpha",
                binding_ref="bind_alpha_001",
                effort="high",
            ),
        ),
        "beta/demo-astra": (
            0,
            _sample_selection_envelope(
                requested_model="beta/demo-astra",
                provider="beta",
                binding_ref="bind_beta_001",
                effort="high",
            ),
        ),
    }
    state_file = tmp_path / "kit-state.json"
    calls_log = tmp_path / "kit-calls.jsonl"

    def set_kit_state(
        *,
        catalog_doc: dict[str, Any] = full_catalog,
        resolve_override: tuple[int, dict[str, Any]] | None = None,
    ) -> None:
        state_file.write_text(
            json.dumps(
                {
                    "catalog_doc": catalog_doc,
                    "refresh_catalog_doc": catalog_doc,
                    "resolve_by_model": resolve_by_model,
                    "resolve_override": resolve_override,
                }
            ),
            encoding="utf-8",
        )

    resolve_by_model["beta/demo-astra"][1]["result"]["resolved"]["kind"] = "backend"
    set_kit_state()
    _make_dynamic_stub_collab(tmp_path, state_file=state_file, log_path=calls_log)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://runner.test")
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_find_codex_cli", lambda: sys.executable)
    monkeypatch.setattr(codex_app, "_configured_app_server_command", lambda: ())
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.process_registry.reap_codex_native_processes_for_state_dir",
        lambda _path: None,
    )
    monkeypatch.setattr(codex_app, "codex_launch_catalog", REAL_CODEX_LAUNCH_CATALOG)
    monkeypatch.setattr(
        codex_app, "codex_reprobed_launch_catalog", REAL_CODEX_REPROBED_LAUNCH_CATALOG
    )
    monkeypatch.setattr(
        "omnigent.usage_export.runtime.check_live_route", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "omnigent.usage_export.runtime.link_codex_turn", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.main._ensure_local_codex_resume_rollout", AsyncMock()
    )
    monkeypatch.setattr(runner_native, "_codex_forward_known_thread", AsyncMock())
    monkeypatch.setattr(
        runner_native, "_codex_discover_thread_and_forward", AsyncMock(return_value=True)
    )

    spec = AgentSpec(
        spec_version=1,
        name="codex",
        executor=ExecutorSpec(config={"harness": "codex-native"}),
    )
    import httpx

    sessions: dict[str, dict[str, Any]] = {}
    builds: list[dict[str, Any]] = []
    peers: dict[str, list[_FakeLoopbackCodexPeer]] = {}
    resets: list[dict[str, Any]] = []

    def handle_server_request(req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        sid = parts[2]
        snap = sessions[sid]
        if req.method == "GET":
            return httpx.Response(200, json=snap)
        if req.method == "PATCH":
            body = json.loads(req.content)
            if "labels" in body:
                allowed = {"omnigent.launched_model", LAUNCHED_ENDPOINT_LABEL}
                if set(body["labels"]) <= allowed:
                    snap.setdefault("labels", {}).update(body["labels"])
            if "external_session_id" in body:
                snap["external_session_id"] = body["external_session_id"]
            return httpx.Response(200, json={})
        if req.url.path.endswith("/model-override/reset"):
            body = json.loads(req.content)
            resets.append({"session_id": sid, **body})
            if snap.get("model_override") == body["expected_model_override"]:
                snap["model_override"] = None
                return httpx.Response(200, json={"reset": True})
            return httpx.Response(200, json={"reset": False})
        return httpx.Response(200, json={})

    def build_server(**kwargs: Any) -> Any:
        builds.append(kwargs)
        sid = kwargs["session_id"]
        codex_home = Path(kwargs["codex_home"])
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / "config.toml").write_text(
            'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
            + (f'model = "{kwargs["model"]}"\n' if kwargs.get("model") else ""),
            encoding="utf-8",
        )
        backend_ref: dict[str, Any] = {}

        async def _close() -> None:
            peer = backend_ref.get("peer")
            if peer is not None:
                await peer.stop()
            server_obj.exit_confirmed = True
            server_obj.process_exit_confirmed = True

        server_obj = SimpleNamespace(
            workspace_profile=None,
            resident_incarnation_id=uuid.uuid4().hex,
            exit_confirmed=False,
            process_exit_confirmed=False,
            session_id=sid,
            codex_path=sys.executable,
            codex_cli_version=(0, 145, 0),
            codex_home=codex_home,
            env={"OPENAI_API_KEY": "synthetic"},
            config_overrides=list(kwargs["extra_config_overrides"]),
            service_tier=kwargs.get("service_tier"),
            reasoning_effort=kwargs.get("reasoning_effort"),
            listen_url=None,
            agent_pid=None,
            start=AsyncMock(),
            close=_close,
            backend_ref=backend_ref,
        )
        return server_obj

    async def start_backend(sid: str, _harness: str, backend: Any) -> None:
        parsed = urlsplit(backend.listen_url)
        peer = _FakeLoopbackCodexPeer(parsed.hostname or "127.0.0.1", parsed.port or 0)
        await peer.start()
        backend.backend_ref["peer"] = peer
        peers.setdefault(sid, []).append(peer)

    async def launch_terminal(**kwargs: Any) -> SessionResourceView:
        return SessionResourceView(
            id=f"terminal_{kwargs['session_id']}",
            type="terminal",
            session_id=kwargs["session_id"],
            name="Codex",
        )

    monkeypatch.setattr(codex_app, "build_codex_native_server", build_server)
    monkeypatch.setattr(runner_native, "_start_native_backend", start_backend)

    async def _exercise() -> None:
        registry = SessionResourceRegistry()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_server_request), base_url="http://runner.test"
        ) as server_client:
            # 1. Primary journey: automatic cxrouter/* session keeps settings, MCP, and skills.
            sid_auto = uuid.uuid4().hex
            sessions[sid_auto] = {
                "model_override": None,
                "reasoning_effort": "high",
                "labels": {SPEED_TIER_LABEL_KEY: "priority"},
            }
            registry.set_client_surface(sid_auto, "desktop")
            monkeypatch.setattr(
                registry, "launch_auxiliary_terminal", AsyncMock(side_effect=launch_terminal)
            )
            await runner_native._auto_create_codex_terminal(
                sid_auto,
                registry,
                lambda _s, _e: None,
                agent_spec=spec,
                server_client=server_client,
            )
            bdir_auto = codex_native_bridge.bridge_dir_for_bridge_id(sid_auto)
            home_auto = codex_native_bridge.codex_home_for_bridge_dir(bdir_auto)
            assert read_routed_namespace_binding(bdir_auto) is None
            assert (bdir_auto / "bridge.json").is_file()
            assert (home_auto / "skills" / "demo-skill").exists()
            assert builds[-1]["model"] == "cxrouter/demo-astra"
            assert builds[-1]["service_tier"] == "priority"
            assert builds[-1]["reasoning_effort"] == "high"
            peer_auto1 = peers[sid_auto][-1]
            client_auto1 = codex_app.CodexAppServerClient(
                ws_url=peer_auto1.ws_url, client_name="test-auto-1"
            )
            await client_auto1.connect()
            try:
                state_auto = codex_native_bridge.CodexNativeBridgeState(
                    session_id=sid_auto,
                    socket_path=peer_auto1.ws_url,
                    thread_id="thr_auto",
                    codex_home=str(home_auto),
                    cwd=str(workspace),
                )
                codex_native_bridge.write_bridge_state(bdir_auto, state_auto)
                await codex_native_executor._start_codex_turn(
                    client_auto1,
                    bridge_dir=bdir_auto,
                    state=state_auto,
                    input_items=[{"type": "text", "text": "auto turn 1"}],
                    settings_overrides={"model": "cxrouter/demo-astra", "effort": "high"},
                )
            finally:
                await client_auto1.close()
            assert len(peer_auto1.methods("turn/start")) == 1
            await runner_native._close_native_backend(
                sid_auto, "codex-native", runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_auto)
            )
            sessions[sid_auto]["external_session_id"] = "thr_auto"
            await runner_native._auto_create_codex_terminal(
                sid_auto,
                registry,
                lambda _s, _e: None,
                agent_spec=spec,
                server_client=server_client,
            )
            assert read_routed_namespace_binding(bdir_auto) is None
            peer_auto2 = peers[sid_auto][-1]
            assert len(peer_auto2.methods("thread/resume")) == 1
            client_auto2 = codex_app.CodexAppServerClient(
                ws_url=peer_auto2.ws_url, client_name="test-auto-2"
            )
            await client_auto2.connect()
            try:
                state_auto2 = codex_native_bridge.read_bridge_state(bdir_auto)
                assert state_auto2 is not None
                await codex_native_executor._start_codex_turn(
                    client_auto2,
                    bridge_dir=bdir_auto,
                    state=state_auto2,
                    input_items=[{"type": "text", "text": "auto turn 2"}],
                    settings_overrides={},
                )
            finally:
                await client_auto2.close()
            assert len(peer_auto2.methods("turn/start")) == 1
            await runner_native._close_native_backend(
                sid_auto, "codex-native", runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_auto)
            )

            # 2. Explicit pinned selection (opposite host default) on partial catalog.
            set_kit_state(catalog_doc=partial_catalog)
            sid_a = uuid.uuid4().hex
            sessions[sid_a] = {
                "model_override": selected,
                "reasoning_effort": "xhigh",
                "labels": {
                    "omnigent.codex_native.collaboration_mode": "plan",
                    SPEED_TIER_LABEL_KEY: "priority",
                },
            }
            registry.set_client_surface(sid_a, "desktop")
            before = len(builds)
            for invalid in (
                (2, _sample_refusal_envelope("exhausted", "quota_stop")),
                (0, _sample_selection_envelope(requested_model=selected, provider=host_default)),
            ):
                set_kit_state(resolve_override=invalid)
                with pytest.raises(CodexRoutedModelUnavailableError):
                    await runner_native._auto_create_codex_terminal(
                        sid_a,
                        registry,
                        lambda _s, _e: None,
                        agent_spec=spec,
                        server_client=server_client,
                    )
                assert len(builds) == before and not resets
            set_kit_state(catalog_doc=partial_catalog)
            await runner_native._auto_create_codex_terminal(
                sid_a, registry, lambda _s, _e: None, agent_spec=spec, server_client=server_client
            )
            assert builds[-1]["model"] == selected
            assert resets == []
            assert sessions[sid_a]["model_override"] == selected
            bdir_a = codex_native_bridge.bridge_dir_for_bridge_id(sid_a)
            home_a = codex_native_bridge.codex_home_for_bridge_dir(bdir_a)
            assert (bdir_a / "bridge.json").is_file()
            assert (home_a / "skills" / "demo-skill").exists()
            binding_a = read_routed_namespace_binding(bdir_a)
            assert binding_a is not None
            assert binding_a.target == selected_provider
            assert binding_a.binding_ref == selected_bind
            assert binding_a.native_launch_id
            assert backfill_routed_namespace_binding_thread_id(
                bdir_a, "thr_a", expected_binding=binding_a
            )
            binding_a = read_routed_namespace_binding(bdir_a)
            assert binding_a is not None and binding_a.thread_id == "thr_a"

            peer_a1 = peers[sid_a][-1]
            state_a1 = codex_native_bridge.CodexNativeBridgeState(
                session_id=sid_a,
                socket_path=peer_a1.ws_url,
                thread_id="thr_a",
                codex_home=str(home_a),
                cwd=str(workspace),
            )
            codex_native_bridge.write_bridge_state(bdir_a, state_a1)
            client_a1 = codex_app.CodexAppServerClient(
                ws_url=peer_a1.ws_url, client_name="test-a-1"
            )
            await client_a1.connect()
            try:
                await codex_native_executor._start_codex_turn(
                    client_a1,
                    bridge_dir=bdir_a,
                    state=state_a1,
                    input_items=[{"type": "text", "text": "turn 1"}],
                    settings_overrides={"model": selected, "effort": "xhigh"},
                )
                assert len(peer_a1.methods("thread/settings/update")) == 1
                assert peer_a1.methods("thread/settings/update")[0]["model"] == selected
                assert peer_a1.methods("thread/settings/update")[0]["effort"] == "high"
                assert len(peer_a1.methods("turn/start")) == 1
                assert peer_a1.methods("turn/start")[0]["model"] == selected

                # Deferred conflicting switch must refuse before touching peer or binding.
                set_kit_state(
                    resolve_override=(
                        2,
                        _sample_refusal_envelope("thread_conflict", "thread_route_conflict"),
                    )
                )
                with pytest.raises(_CodexNativeSettingsUpdateFailed):
                    await codex_native_executor._start_codex_turn(
                        client_a1,
                        bridge_dir=bdir_a,
                        state=state_a1,
                        input_items=[{"type": "text", "text": "bad switch"}],
                        settings_overrides={"model": f"{host_default}/demo-astra"},
                    )
                assert len(peer_a1.methods("thread/settings/update")) == 1
                assert len(peer_a1.methods("turn/start")) == 1
                assert read_routed_namespace_binding(bdir_a) == binding_a
            finally:
                await client_a1.close()

            # Close Session A first incarnation; mismatched binding blocks cold resume.
            app_a1 = runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_a)
            await runner_native._close_native_backend(sid_a, "codex-native", app_a1)
            assert app_a1.exit_confirmed is True
            assert sid_a not in runner_native._AUTO_CODEX_APP_SERVERS
            sessions[sid_a]["external_session_id"] = "thr_a"
            builds_before_refusal = len(builds)
            set_kit_state(
                resolve_override=(
                    2,
                    _sample_refusal_envelope("conflict_or_mismatch", "binding_mismatch"),
                )
            )
            with pytest.raises(CodexRoutedModelUnavailableError):
                await runner_native._auto_create_codex_terminal(
                    sid_a,
                    registry,
                    lambda _s, _e: None,
                    agent_spec=spec,
                    server_client=server_client,
                )
            assert len(builds) == builds_before_refusal
            assert sessions[sid_a]["model_override"] == selected
            assert read_routed_namespace_binding(bdir_a) == binding_a

            # Sticky resume succeeds once Kit matches the original binding.
            set_kit_state()
            await runner_native._auto_create_codex_terminal(
                sid_a, registry, lambda _s, _e: None, agent_spec=spec, server_client=server_client
            )
            resolve_calls = [
                json.loads(line)
                for line in calls_log.read_text(encoding="utf-8").splitlines()
                if json.loads(line)[:3] == ["router", "cx", "resolve"] and "--help" not in line
            ]
            assert any(
                "--thread-id" in call
                and "thr_a" in call
                and "--expected-binding-ref" in call
                and selected_bind in call
                and "--expected-provider" in call
                and selected_provider in call
                and "--override-stop" not in call
                for call in resolve_calls
            )
            peer_a2 = peers[sid_a][-1]
            resumes = peer_a2.methods("thread/resume")
            assert len(resumes) == 1
            assert resumes[0]["threadId"] == "thr_a"
            assert resumes[0]["modelProvider"] == "openai"
            assert resumes[0]["model"] == selected

            client_a2 = codex_app.CodexAppServerClient(
                ws_url=peer_a2.ws_url, client_name="test-a-2"
            )
            await client_a2.connect()
            try:
                state_a2 = codex_native_bridge.read_bridge_state(bdir_a)
                assert state_a2 is not None
                sticky = read_routed_namespace_binding(bdir_a)
                for override in ({}, {"model": selected}):
                    for rejected in (
                        (2, _sample_refusal_envelope("exhausted", "quota_stop")),
                        (
                            0,
                            _sample_selection_envelope(
                                requested_model=selected, provider=host_default
                            ),
                        ),
                    ):
                        set_kit_state(resolve_override=rejected)
                        with pytest.raises(_CodexNativeSettingsUpdateFailed):
                            await codex_native_executor._start_codex_turn(
                                client_a2,
                                bridge_dir=bdir_a,
                                state=state_a2,
                                input_items=[{"type": "text", "text": "must not send"}],
                                settings_overrides=override,
                            )
                        assert not peer_a2.methods("turn/start")
                        assert read_routed_namespace_binding(bdir_a) == sticky
                set_kit_state()
                await codex_native_executor._start_codex_turn(
                    client_a2,
                    bridge_dir=bdir_a,
                    state=state_a2,
                    input_items=[{"type": "text", "text": "turn 2"}],
                    settings_overrides={},
                )
                assert len(peer_a2.methods("turn/start")) == 1
                assert peer_a2.methods("turn/start")[0]["model"] == selected

                # WS error during switch preserves binding and sends no turn/start.
                binding_before_ws_err = read_routed_namespace_binding(bdir_a)
                peer_a2.next_settings_error = {"code": -32000, "message": "synthetic ws error"}
                with pytest.raises(_CodexNativeSettingsUpdateFailed):
                    await codex_native_executor._start_codex_turn(
                        client_a2,
                        bridge_dir=bdir_a,
                        state=state_a2,
                        input_items=[{"type": "text", "text": "ws err switch"}],
                        settings_overrides={"model": "cxrouter/demo-astra"},
                    )
                assert len(peer_a2.methods("turn/start")) == 1
                assert read_routed_namespace_binding(bdir_a) == binding_before_ws_err

                # Successful switch back to automatic cxrouter clears explicit binding.
                await codex_native_executor._start_codex_turn(
                    client_a2,
                    bridge_dir=bdir_a,
                    state=state_a2,
                    input_items=[{"type": "text", "text": "auto again"}],
                    settings_overrides={"model": "cxrouter/demo-astra"},
                )
                assert len(peer_a2.methods("turn/start")) == 2
                assert read_routed_namespace_binding(bdir_a) is None
            finally:
                await client_a2.close()

            # Restore explicit binding on Session A bridge to confirm Session B cannot touch it.
            assert write_routed_namespace_binding(bdir_a, binding_a)
            await runner_native._close_native_backend(
                sid_a, "codex-native", runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_a)
            )

            # 3. Clean exit + new instance isolation (Session B).
            sid_b = uuid.uuid4().hex
            sessions[sid_b] = {"model_override": None}
            registry.set_client_surface(sid_b, "desktop")
            await runner_native._auto_create_codex_terminal(
                sid_b, registry, lambda _s, _e: None, agent_spec=spec, server_client=server_client
            )
            bdir_b = codex_native_bridge.bridge_dir_for_bridge_id(sid_b)
            home_b = codex_native_bridge.codex_home_for_bridge_dir(bdir_b)
            assert bdir_b != bdir_a and home_b != home_a
            assert read_routed_namespace_binding(bdir_b) is None
            assert read_routed_namespace_binding(bdir_a) == binding_a
            peer_b1 = peers[sid_b][-1]
            state_b1 = codex_native_bridge.CodexNativeBridgeState(
                session_id=sid_b,
                socket_path=peer_b1.ws_url,
                thread_id="thr_b",
                codex_home=str(home_b),
                cwd=str(workspace),
            )
            codex_native_bridge.write_bridge_state(bdir_b, state_b1)
            client_b1 = codex_app.CodexAppServerClient(
                ws_url=peer_b1.ws_url, client_name="test-b-1"
            )
            await client_b1.connect()
            try:
                await codex_native_executor._start_codex_turn(
                    client_b1,
                    bridge_dir=bdir_b,
                    state=state_b1,
                    input_items=[{"type": "text", "text": "session b turn 1"}],
                    settings_overrides={"model": builds[-1]["model"]},
                )
            finally:
                await client_b1.close()
            assert peer_b1.methods("thread/settings/update")[0]["model"] == "cxrouter/demo-astra"
            assert peer_b1.methods("thread/settings/update")[0]["model"] != selected
            assert len(peer_b1.methods("turn/start")) == 1
            await runner_native._close_native_backend(
                sid_b, "codex-native", runner_native._AUTO_CODEX_APP_SERVERS.pop(sid_b)
            )

    try:
        asyncio.run(_exercise())
    finally:
        for sid in list(runner_native._AUTO_CODEX_APP_SERVERS):
            runner_native._AUTO_CODEX_APP_SERVERS.pop(sid, None)
        for sid in list(runner_native._AUTO_CODEX_BRIDGE_DIRS):
            runner_native._AUTO_CODEX_BRIDGE_DIRS.pop(sid, None)


def _confirmed_prior_alias(prior: RoutedNamespaceBinding):
    from omnigent.harnesses.codex_native.local_route_guard import CodexRoutedModelAssessment

    return CodexRoutedModelAssessment(
        status="posted",
        reason="valid_alias",
        pick=prior.pick,
        resolved_target=prior.target,
        harness=prior.harness,
        binding_ref=prior.binding_ref,
        resolved_effort=prior.resolved_effort,
    )


def test_start_codex_turn_alias_lock_rollback_and_unavailable_failure_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Executor locks forwarded aliases, rolls back on cancel/drift, and maps refusals."""
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.inner import codex_native_executor
    from omnigent.inner.codex_native_executor import (
        CodexNativeExecutor,
        _CodexNativeInputUndelivered,
        _CodexNativeSettingsUpdateFailed,
    )
    from omnigent.inner.executor import ExecutorConfig, ExecutorError, Message

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    bridge_dir = tmp_path / "bridge"
    codex_home = tmp_path / "session-home"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model = "alias-x/demo-astra"\n',
        encoding="utf-8",
    )
    state = codex_native_bridge.CodexNativeBridgeState(
        session_id="sess_exec_fix",
        socket_path="ws://127.0.0.1:43299",
        thread_id="thr_exec_fix",
        codex_home=str(codex_home),
        cwd=str(tmp_path),
    )
    codex_native_bridge.write_bridge_state(bridge_dir, state)
    prior = RoutedNamespaceBinding(
        pick="alias-x/demo-astra",
        namespace="alias-x",
        kind="alias",
        target="alpha",
        route_home=str((fake_home / ".cxrouter").absolute()),
        source_home=str(source_home.resolve()),
        port=15731,
        zone="omnigent",
        host="HOSTA",
        harness="codex-native",
        binding_ref="bind_alpha_001",
        thread_id="thr_exec_fix",
        requested_effort="low",
        resolved_effort="low",
    )
    assert write_routed_namespace_binding(bridge_dir, prior)

    seen_allow_reselect: list[bool] = []

    def fake_assess_refuse(*args: Any, **kwargs: Any) -> Any:
        seen_allow_reselect.append(bool(kwargs.get("allow_alias_reselect")))
        return local_route_guard.CodexRoutedModelAssessment(
            status="unavailable",
            reason="alias_retargeted",
            pick="alias-x/demo-astra",
            namespace="alias-x",
        )

    def fake_assess_ok(*args: Any, **kwargs: Any) -> Any:
        seen_allow_reselect.append(bool(kwargs.get("allow_alias_reselect")))
        if args[0] == prior.pick:
            return _confirmed_prior_alias(prior)
        return local_route_guard.CodexRoutedModelAssessment(
            status="posted",
            reason="valid_alias",
            pick="beta/demo-astra",
            namespace="beta",
            launched_model="beta/demo-astra",
            resolved_target="beta",
            target_kind="route",
            posted=True,
            policy_revision="a" * 64,
            route_home=fake_home / ".cxrouter",
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            binding_ref="bind_beta_001",
            resolved_effort="high",
        )

    client = AsyncMock()
    client.close = AsyncMock()

    async def _exercise() -> None:
        # 1. Forwarded alias pick with different effort must not unlock alias reselection.
        monkeypatch.setattr(
            local_route_guard, "assess_codex_routed_model_pick", fake_assess_refuse
        )
        with pytest.raises(_CodexNativeSettingsUpdateFailed) as exc_alias:
            await codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "hi"}],
                settings_overrides={"model": "alias-x/demo-astra", "effort": "high"},
            )
        assert seen_allow_reselect == [False]
        assert isinstance(
            exc_alias.value.error, local_route_guard.CodexRoutedModelUnavailableError
        )
        assert read_routed_namespace_binding(bridge_dir) == prior

        # 2. Failed _require_codex_binding must prevent writing pending_binding.
        monkeypatch.setattr(local_route_guard, "assess_codex_routed_model_pick", fake_assess_ok)
        write_spy = SimpleNamespace(calls=0)
        real_write = local_route_guard.write_routed_namespace_binding

        def counting_write(*args: Any, **kwargs: Any) -> bool:
            write_spy.calls += 1
            return real_write(*args, **kwargs)

        monkeypatch.setattr(local_route_guard, "write_routed_namespace_binding", counting_write)
        stale_state = dataclasses.replace(state, thread_id="thr_wrong")
        with pytest.raises(_CodexNativeInputUndelivered):
            await codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=stale_state,
                input_items=[{"type": "text", "text": "hi"}],
                settings_overrides={"model": "beta/demo-astra", "effort": "high"},
            )
        assert write_spy.calls == 0
        assert read_routed_namespace_binding(bridge_dir) == prior

        # 3. Confirmed RPC rejection rolls back conditionally; CancelledError records uncertain
        # state without blind rollback and reconciles on the next turn.
        async def _reject_request(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
            from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError

            raise CodexAppServerResponseError({"code": -32602, "message": "model unavailable"})

        client.request = AsyncMock(side_effect=_reject_request)
        with pytest.raises(_CodexNativeSettingsUpdateFailed):
            await codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "hi"}],
                settings_overrides={"model": "beta/demo-astra", "effort": "high"},
            )
        assert write_spy.calls == 2
        assert read_routed_namespace_binding(bridge_dir) == prior

        async def _cancel_request(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
            raise asyncio.CancelledError

        client.request = AsyncMock(side_effect=_cancel_request)
        with pytest.raises(asyncio.CancelledError):
            await codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "hi"}],
                settings_overrides={"model": "beta/demo-astra", "effort": "high"},
            )
        saved_after_cancel = read_routed_namespace_binding(bridge_dir)
        assert saved_after_cancel is not None and saved_after_cancel.pick == "beta/demo-astra"
        assert (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).is_file()

        # Reconcile when peer actually stayed on prior model: rolls back cleanly to prior.
        async def _unapplied_reconcile(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            if method == "thread/read":
                return {
                    "result": {"thread": {"id": "thr_exec_fix"}, "model": "alias-x/demo-astra"}
                }
            return {"result": {"turn": {"id": "turn_reconciled"}}}

        client.request = AsyncMock(side_effect=_unapplied_reconcile)
        await codex_native_executor._start_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=[{"type": "text", "text": "hi"}],
            settings_overrides={},
        )
        assert read_routed_namespace_binding(bridge_dir) == prior
        assert not (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).exists()

        # Restore idle bridge state before step 4 so run_turn enters _start_codex_turn.
        codex_native_bridge.write_bridge_state(bridge_dir, state)

        # 4. CodexRoutedModelUnavailableError maps to explicit code/remediation in run_turn.
        monkeypatch.setattr(
            codex_native_executor,
            "_session_is_active",
            lambda _sid, _req: True,
        )
        monkeypatch.setattr(
            codex_native_executor,
            "_connect_to_app_server",
            AsyncMock(return_value=client),
        )
        monkeypatch.setattr(
            local_route_guard, "assess_codex_routed_model_pick", fake_assess_refuse
        )
        executor = CodexNativeExecutor(bridge_dir=bridge_dir)
        events = [
            ev
            async for ev in executor.run_turn(
                messages=[Message(role="user", content="hi")],
                tools=[],
                system_prompt="",
                config=ExecutorConfig(
                    model="alias-x/demo-astra", extra={"reasoning_effort": "high"}
                ),
            )
        ]
        errors = [ev for ev in events if isinstance(ev, ExecutorError)]
        assert len(errors) == 1
        err = errors[0]
        assert err.code == "codex_routed_model_unavailable"
        assert err.undelivered is True and err.preserve_session is True
        assert "alias" in err.message.lower()
        assert "already have changed" not in (err.remediation or "")

    asyncio.run(_exercise())


def test_start_codex_turn_settings_uncertain_disconnect_reconciles_without_blind_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uncertain settings disconnect after peer apply must not blindly roll back binding."""
    from websockets.asyncio.server import ServerConnection, serve

    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
    from omnigent.inner import codex_native_executor
    from omnigent.inner.codex_native_executor import _CodexNativeSettingsUpdateFailed

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    bridge_dir = tmp_path / "bridge"
    codex_home = tmp_path / "session-home"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model = "alias-x/demo-astra"\n',
        encoding="utf-8",
    )
    prior = RoutedNamespaceBinding(
        pick="alias-x/demo-astra",
        namespace="alias-x",
        kind="alias",
        target="alpha",
        route_home=str((fake_home / ".cxrouter").absolute()),
        source_home=str(source_home.resolve()),
        port=15731,
        zone="omnigent",
        host="HOSTA",
        harness="codex-native",
        binding_ref="bind_alpha_001",
        thread_id="thr_uncertain",
        requested_effort="low",
        resolved_effort="low",
    )
    assert write_routed_namespace_binding(bridge_dir, prior)

    applied_model = "alias-x/demo-astra"

    async def handle(ws: ServerConnection) -> None:
        nonlocal applied_model
        async for raw in ws:
            req = json.loads(raw)
            method = req["method"]
            if "id" not in req:
                continue
            if method == "initialize":
                await ws.send(json.dumps({"id": req["id"], "result": {"userAgent": "fake"}}))
            elif method == "thread/settings/update":
                applied_model = req["params"]["model"]
                ws.transport.abort()
                return
            elif method == "thread/read":
                await ws.send(
                    json.dumps(
                        {
                            "id": req["id"],
                            "result": {"thread": {"id": "thr_uncertain"}, "model": applied_model},
                        }
                    )
                )
            else:
                await ws.send(json.dumps({"id": req["id"], "result": {}}))

    def fake_assess_beta(*_args: Any, **_kwargs: Any) -> Any:
        return local_route_guard.CodexRoutedModelAssessment(
            status="posted",
            reason="valid_alias",
            pick="beta/demo-astra",
            namespace="beta",
            launched_model="beta/demo-astra",
            resolved_target="beta",
            target_kind="route",
            posted=True,
            policy_revision="a" * 64,
            route_home=fake_home / ".cxrouter",
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            binding_ref="bind_beta_001",
            resolved_effort="high",
        )

    monkeypatch.setattr(local_route_guard, "assess_codex_routed_model_pick", fake_assess_beta)

    async def _exercise() -> None:
        async with serve(handle, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ws_url = f"ws://127.0.0.1:{port}"
            state = codex_native_bridge.CodexNativeBridgeState(
                session_id="sess_uncertain",
                socket_path=ws_url,
                thread_id="thr_uncertain",
                codex_home=str(codex_home),
                cwd=str(tmp_path),
            )
            codex_native_bridge.write_bridge_state(bridge_dir, state)
            client = CodexAppServerClient(ws_url=ws_url, client_name="test-uncertain")
            await client.connect()
            try:
                with pytest.raises(_CodexNativeSettingsUpdateFailed) as exc_info:
                    await codex_native_executor._start_codex_turn(
                        client,
                        bridge_dir=bridge_dir,
                        state=state,
                        input_items=[{"type": "text", "text": "hi"}],
                        settings_overrides={"model": "beta/demo-astra", "effort": "high"},
                    )
                assert isinstance(exc_info.value.error, ConnectionError)
                assert applied_model == "beta/demo-astra"
                saved = read_routed_namespace_binding(bridge_dir)
                assert saved is not None and saved.pick == "beta/demo-astra"
                assert (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).is_file()
            finally:
                await client.close()

        # Reconnect after applied disconnect: thread/read confirms beta/demo-astra, keeps binding.
        reconcile_mode = "applied"
        turn_starts = 0

        async def handle_reconcile(ws: ServerConnection) -> None:
            nonlocal turn_starts
            async for raw in ws:
                req = json.loads(raw)
                method = req["method"]
                if "id" not in req:
                    continue
                if method == "initialize":
                    await ws.send(json.dumps({"id": req["id"], "result": {"userAgent": "fake"}}))
                elif method == "thread/read":
                    if reconcile_mode == "missing":
                        await ws.send(json.dumps({"id": req["id"], "result": {"thread": {}}}))
                    else:
                        await ws.send(
                            json.dumps(
                                {
                                    "id": req["id"],
                                    "result": {
                                        "thread": {"id": "thr_uncertain"},
                                        "model": "beta/demo-astra",
                                    },
                                }
                            )
                        )
                elif method == "turn/start":
                    turn_starts += 1
                    await ws.send(
                        json.dumps({"id": req["id"], "result": {"turn": {"id": "turn_ok"}}})
                    )
                else:
                    await ws.send(json.dumps({"id": req["id"], "result": {}}))

        async with serve(handle_reconcile, "127.0.0.1", 0) as server2:
            port2 = server2.sockets[0].getsockname()[1]
            ws_url2 = f"ws://127.0.0.1:{port2}"
            state2 = dataclasses.replace(state, socket_path=ws_url2)
            codex_native_bridge.write_bridge_state(bridge_dir, state2)
            # Update marker session socket to simulate reconnect on same session.
            marker = json.loads(
                (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).read_text()
            )
            marker["session"]["socket_path"] = ws_url2
            (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).write_text(
                json.dumps(marker)
            )
            client2 = CodexAppServerClient(ws_url=ws_url2, client_name="test-uncertain-2")
            await client2.connect()
            try:
                # Unreconcilable thread/read must fail closed before turn/start.
                reconcile_mode = "missing"
                with pytest.raises(_CodexNativeSettingsUpdateFailed):
                    await codex_native_executor._start_codex_turn(
                        client2,
                        bridge_dir=bridge_dir,
                        state=state2,
                        input_items=[{"type": "text", "text": "hi"}],
                        settings_overrides={},
                    )
                assert turn_starts == 0
                assert (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).is_file()

                # Applied thread/read retains beta/demo-astra, clears marker, dispatches once.
                reconcile_mode = "applied"
                await codex_native_executor._start_codex_turn(
                    client2,
                    bridge_dir=bridge_dir,
                    state=state2,
                    input_items=[{"type": "text", "text": "hi"}],
                    settings_overrides={},
                )
                assert turn_starts == 1
                saved2 = read_routed_namespace_binding(bridge_dir)
                assert saved2 is not None and saved2.pick == "beta/demo-astra"
                assert not (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).exists()
            finally:
                await client2.close()

        # Replaced session must prevent stale rollback from touching the replacement binding.
        replacement_binding = dataclasses.replace(prior, pick="gamma/demo-astra", target="gamma")
        assert write_routed_namespace_binding(bridge_dir, replacement_binding)
        stale_state = dataclasses.replace(state, session_id="sess_old", thread_id="thr_old")
        assert not codex_native_executor._rollback_routed_binding_if_current(
            bridge_dir,
            stale_state,
            prior_binding=prior,
            pending_binding=replacement_binding,
        )
        assert read_routed_namespace_binding(bridge_dir) == replacement_binding

        # Effort-only uncertain update reconciles via live effort and skips redundant write.
        from unittest.mock import AsyncMock

        prior_eff = dataclasses.replace(prior, requested_effort="low", resolved_effort="low")
        pending_eff = dataclasses.replace(prior, requested_effort="high", resolved_effort="high")
        assert write_routed_namespace_binding(bridge_dir, pending_eff)
        assert codex_native_executor._record_uncertain_settings_update(
            bridge_dir,
            state2,
            requested_model=prior.pick,
            requested_effort="high",
            prior_binding=prior_eff,
            pending_binding=pending_eff,
        )
        eff_client = AsyncMock()
        eff_client.request = AsyncMock(
            return_value={"result": {"thread": {"id": state2.thread_id}, "model": prior.pick}}
        )
        with pytest.raises(_CodexNativeSettingsUpdateFailed):
            await codex_native_executor._reconcile_uncertain_settings_update(
                eff_client, bridge_dir, state2
            )
        assert (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).is_file()

        eff_client.request = AsyncMock(
            return_value={
                "result": {
                    "thread": {"id": state2.thread_id},
                    "model": prior.pick,
                    "reasoningEffort": "low",
                }
            }
        )
        await codex_native_executor._reconcile_uncertain_settings_update(
            eff_client, bridge_dir, state2
        )
        assert read_routed_namespace_binding(bridge_dir) == prior_eff
        assert not (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).exists()

        assert write_routed_namespace_binding(bridge_dir, pending_eff)
        assert codex_native_executor._record_uncertain_settings_update(
            bridge_dir,
            state2,
            requested_model=prior.pick,
            requested_effort="high",
            prior_binding=prior_eff,
            pending_binding=pending_eff,
        )
        eff_writes: list[Any] = []
        orig_write_if_current = codex_native_executor._write_routed_binding_if_current

        def _spy_write(*args: Any, **kwargs: Any) -> bool:
            eff_writes.append((args, kwargs))
            return orig_write_if_current(*args, **kwargs)

        monkeypatch.setattr(codex_native_executor, "_write_routed_binding_if_current", _spy_write)
        eff_client.request = AsyncMock(
            return_value={
                "result": {
                    "thread": {"id": state2.thread_id},
                    "model": prior.pick,
                    "reasoningEffort": "high",
                }
            }
        )
        await codex_native_executor._reconcile_uncertain_settings_update(
            eff_client, bridge_dir, state2
        )
        assert read_routed_namespace_binding(bridge_dir) == pending_eff
        assert eff_writes == []
        assert not (bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD).exists()

    asyncio.run(_exercise())


def test_r2_r1_1_cancel_during_binding_prewrite_persists_intent_and_reconciles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1.1: cancelling during binding prewrite must retain pending intent and reconcile."""
    import threading
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.inner import codex_native_executor
    from omnigent.inner.codex_native_executor import _CodexNativeSettingsUpdateFailed

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    bridge_dir = tmp_path / "bridge"
    codex_home = tmp_path / "session-home"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model = "alias-x/demo-astra"\n',
        encoding="utf-8",
    )
    state = codex_native_bridge.CodexNativeBridgeState(
        session_id="sess_prewrite_cancel",
        socket_path="ws://127.0.0.1:43298",
        thread_id="thr_prewrite_cancel",
        codex_home=str(codex_home),
        cwd=str(tmp_path),
    )
    codex_native_bridge.write_bridge_state(bridge_dir, state)
    prior = RoutedNamespaceBinding(
        pick="alias-x/demo-astra",
        namespace="alias-x",
        kind="alias",
        target="alpha",
        route_home=str((fake_home / ".cxrouter").absolute()),
        source_home=str(source_home.resolve()),
        port=15731,
        zone="omnigent",
        host="HOSTA",
        harness="codex-native",
        binding_ref="bind_alpha_001",
        thread_id="thr_prewrite_cancel",
        requested_effort="low",
        resolved_effort="low",
    )
    assert write_routed_namespace_binding(bridge_dir, prior)

    def fake_assess_beta(*_args: Any, **_kwargs: Any) -> Any:
        if _args[0] == prior.pick:
            return _confirmed_prior_alias(prior)
        return local_route_guard.CodexRoutedModelAssessment(
            status="posted",
            reason="valid_alias",
            pick="beta/demo-astra",
            namespace="beta",
            launched_model="beta/demo-astra",
            resolved_target="beta",
            target_kind="route",
            posted=True,
            policy_revision="a" * 64,
            route_home=fake_home / ".cxrouter",
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            binding_ref="bind_beta_001",
            resolved_effort="high",
        )

    monkeypatch.setattr(local_route_guard, "assess_codex_routed_model_pick", fake_assess_beta)

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_write = local_route_guard.write_routed_namespace_binding

    def _blocking_write(*args: Any, **kwargs: Any) -> bool:
        if not finished.is_set():
            entered.set()
            release.wait(timeout=5.0)
        ok = real_write(*args, **kwargs)
        finished.set()
        return ok

    monkeypatch.setattr(local_route_guard, "write_routed_namespace_binding", _blocking_write)

    marker_path = bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD

    async def _exercise() -> None:
        client = AsyncMock()
        client.request = AsyncMock(return_value={"result": {"turn": {"id": "turn_ok"}}})
        task = asyncio.create_task(
            codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "hi"}],
                settings_overrides={"model": "beta/demo-astra", "effort": "high"},
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)
        # Intent must already be on disk before prewrite mutates the binding.
        assert marker_path.is_file(), "pending intent missing before prewrite mutation"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Release the worker AFTER caller cancellation so it lands beta on disk.
        release.set()
        assert await asyncio.to_thread(finished.wait, 5.0)
        saved_after_cancel = read_routed_namespace_binding(bridge_dir)
        assert saved_after_cancel is not None and saved_after_cancel.pick == "beta/demo-astra"
        assert marker_path.is_file()
        assert client.request.call_count == 0

        # Failed rollback during reconciliation must keep the pending intent on disk.
        monkeypatch.setattr(
            codex_native_executor, "_rollback_routed_binding_if_current", lambda *_a, **_kw: False
        )
        client.request = AsyncMock(
            return_value={
                "result": {"thread": {"id": state.thread_id}, "model": "alias-x/demo-astra"}
            }
        )
        with pytest.raises(_CodexNativeSettingsUpdateFailed):
            await codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "next"}],
                settings_overrides={},
            )
        assert marker_path.is_file()
        saved_still_beta = read_routed_namespace_binding(bridge_dir)
        assert saved_still_beta is not None and saved_still_beta.pick == "beta/demo-astra"

        # Once rollback succeeds, reconciliation restores prior and clears intent.
        orig_rollback = codex_native_executor._write_routed_binding_if_current
        monkeypatch.setattr(
            codex_native_executor,
            "_rollback_routed_binding_if_current",
            lambda bd, st, *, prior_binding, pending_binding: orig_rollback(
                bd, st, prior_binding, expected_binding=pending_binding
            ),
        )
        calls: list[str] = []

        async def _reconcile_then_start(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            calls.append(method)
            if method == "thread/read":
                return {
                    "result": {"thread": {"id": state.thread_id}, "model": "alias-x/demo-astra"}
                }
            return {"result": {"turn": {"id": "turn_after_reconcile"}}}

        client.request = AsyncMock(side_effect=_reconcile_then_start)
        await codex_native_executor._start_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=[{"type": "text", "text": "next"}],
            settings_overrides={},
        )
        assert calls == ["thread/read", "turn/start"]
        assert read_routed_namespace_binding(bridge_dir) == prior
        assert not marker_path.exists()

    asyncio.run(_exercise())


def test_r3_r1_1_blocked_prewrite_stacked_cancel_superseded_and_corrupt_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1.1 race: drain blocked worker across stacked cancels; fail closed on corrupt intent."""
    import inspect
    import threading
    from unittest.mock import AsyncMock

    from omnigent.harnesses.codex_native import bridge as codex_native_bridge
    from omnigent.harnesses.codex_native import local_route_guard
    from omnigent.inner import codex_native_executor
    from omnigent.inner.codex_native_executor import _CodexNativeSettingsUpdateFailed

    fake_home, source_home = _setup_local_router(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    bridge_dir = tmp_path / "bridge"
    codex_home = tmp_path / "session-home"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'openai_base_url = "http://127.0.0.1:15731/codex/omnigent"\n'
        'model = "alias-x/demo-astra"\n',
        encoding="utf-8",
    )
    state = codex_native_bridge.CodexNativeBridgeState(
        session_id="sess_r3_race",
        socket_path="ws://127.0.0.1:43297",
        thread_id="thr_r3_race",
        codex_home=str(codex_home),
        cwd=str(tmp_path),
    )
    codex_native_bridge.write_bridge_state(bridge_dir, state)
    prior = RoutedNamespaceBinding(
        pick="alias-x/demo-astra",
        namespace="alias-x",
        kind="alias",
        target="alpha",
        route_home=str((fake_home / ".cxrouter").absolute()),
        source_home=str(source_home.resolve()),
        port=15731,
        zone="omnigent",
        host="HOSTA",
        harness="codex-native",
        binding_ref="bind_alpha_001",
        thread_id="thr_r3_race",
        requested_effort="low",
        resolved_effort="low",
    )
    assert write_routed_namespace_binding(bridge_dir, prior)

    def fake_assess_beta(*_args: Any, **_kwargs: Any) -> Any:
        if _args[0] == prior.pick:
            return _confirmed_prior_alias(prior)
        return local_route_guard.CodexRoutedModelAssessment(
            status="posted",
            reason="valid_alias",
            pick="beta/demo-astra",
            namespace="beta",
            launched_model="beta/demo-astra",
            resolved_target="beta",
            target_kind="route",
            posted=True,
            policy_revision="a" * 64,
            route_home=fake_home / ".cxrouter",
            port=15731,
            zone="omnigent",
            host="HOSTA",
            harness="codex-native",
            binding_ref="bind_beta_001",
            resolved_effort="high",
        )

    monkeypatch.setattr(local_route_guard, "assess_codex_routed_model_pick", fake_assess_beta)

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    real_write = local_route_guard.write_routed_namespace_binding

    def _blocking_write(*args: Any, **kwargs: Any) -> bool:
        if not finished.is_set():
            entered.set()
            release.wait(timeout=5.0)
        ok = real_write(*args, **kwargs)
        finished.set()
        return ok

    monkeypatch.setattr(local_route_guard, "write_routed_namespace_binding", _blocking_write)
    marker_path = bridge_dir / codex_native_executor._UNCERTAIN_SETTINGS_RECORD
    failures: list[str] = []

    async def _exercise() -> None:
        calls: list[str] = []

        async def _rpc(method: str, _params: dict[str, Any]) -> dict[str, Any]:
            calls.append(method)
            if method == "thread/read":
                return {
                    "result": {"thread": {"id": state.thread_id}, "model": "alias-x/demo-astra"}
                }
            return {"result": {"turn": {"id": "turn_after_drain"}}}

        client = AsyncMock()
        client.request = AsyncMock(side_effect=_rpc)
        task1 = asyncio.create_task(
            codex_native_executor._start_codex_turn(
                client,
                bridge_dir=bridge_dir,
                state=state,
                input_items=[{"type": "text", "text": "t1"}],
                settings_overrides={"model": "beta/demo-astra", "effort": "high"},
            )
        )
        task2: asyncio.Task[Any] | None = None
        task3: asyncio.Task[Any] | None = None
        try:
            assert await asyncio.to_thread(entered.wait, 5.0)
            task1.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task1

            # Observe the actual wait instead of guessing when each turn gets there.
            draining = asyncio.Event()
            drain = codex_native_executor._drain_bridge_prewrites

            async def observe_drain(path: Path) -> None:
                draining.set()
                try:
                    await drain(path)
                finally:
                    draining.clear()

            monkeypatch.setattr(codex_native_executor, "_drain_bridge_prewrites", observe_drain)
            # Start Turn 2 BEFORE releasing blocked worker 1.
            task2 = asyncio.create_task(
                codex_native_executor._start_codex_turn(
                    client,
                    bridge_dir=bridge_dir,
                    state=state,
                    input_items=[{"type": "text", "text": "t2"}],
                    settings_overrides={},
                )
            )
            await asyncio.wait_for(draining.wait(), timeout=5.0)
            if not draining.is_set() or task2.done() or calls or not marker_path.is_file():
                failures.append(
                    f"R1.1a: turn2 proceeded before blocked worker finished "
                    f"(done={task2.done()}, calls={calls}, marker={marker_path.is_file()})"
                )
                await asyncio.gather(task2, return_exceptions=True)
            else:
                # Stacked cancel on Turn 2 while worker 1 is still blocked.
                task2.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task2
                assert not draining.is_set()
                if calls or not marker_path.is_file():
                    failures.append(
                        f"R1.1b: stacked cancel broke fence (calls={calls}, "
                        f"marker={marker_path.is_file()})"
                    )
                # Turn 3 started while worker 1 is still blocked must keep waiting.
                task3 = asyncio.create_task(
                    codex_native_executor._start_codex_turn(
                        client,
                        bridge_dir=bridge_dir,
                        state=state,
                        input_items=[{"type": "text", "text": "t3"}],
                        settings_overrides={},
                    )
                )
                await asyncio.wait_for(draining.wait(), timeout=5.0)
                if not draining.is_set() or task3.done() or calls or not marker_path.is_file():
                    failures.append(
                        f"R1.1c: turn3 bypassed blocked worker after stacked cancel "
                        f"(done={task3.done()}, calls={calls}, marker={marker_path.is_file()})"
                    )
            release.set()
            assert await asyncio.to_thread(finished.wait, 5.0)
            if task3 is not None:
                await task3
                if calls != ["thread/read", "turn/start"]:
                    failures.append(f"R1.1c: unexpected calls after release: {calls}")
                if read_routed_namespace_binding(bridge_dir) != prior:
                    failures.append("R1.1c: binding did not roll back to prior after release")
                if marker_path.exists():
                    failures.append("R1.1c: marker not cleared after settled reconciliation")
        finally:
            release.set()
            for pending in (task2, task3):
                if pending is not None and not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

        # Stale worker guard: superseded or mismatched intent must never mutate newer binding.
        write_params = inspect.signature(
            codex_native_executor._write_routed_binding_if_current
        ).parameters
        if "expected_intent_id" not in write_params or "superseded" not in write_params:
            failures.append(
                "R1.1d: _write_routed_binding_if_current lacks intent/superseded guard"
            )
        else:
            gamma = dataclasses.replace(
                prior, pick="gamma/demo-astra", target="gamma", binding_ref="bind_gamma_001"
            )
            assert real_write(bridge_dir, gamma)
            assert (
                codex_native_executor._record_uncertain_settings_update(
                    bridge_dir,
                    state,
                    requested_model="gamma/demo-astra",
                    requested_effort="low",
                    prior_binding=prior,
                    pending_binding=gamma,
                )
                is not None
            )
            beta = dataclasses.replace(
                prior, pick="beta/demo-astra", target="beta", binding_ref="bind_beta_001"
            )
            if codex_native_executor._write_routed_binding_if_current(
                bridge_dir,
                state,
                beta,
                expected_binding=gamma,
                expected_intent_id="stale_intent_id",
            ):
                failures.append("R1.1d: stale intent_id mutated newer binding")
            sup_ev = threading.Event()
            sup_ev.set()
            if codex_native_executor._write_routed_binding_if_current(
                bridge_dir,
                state,
                beta,
                expected_binding=gamma,
                superseded=sup_ev,
            ):
                failures.append("R1.1d: superseded worker mutated newer binding")
            if read_routed_namespace_binding(bridge_dir) != gamma:
                failures.append("R1.1d: newer gamma binding was overwritten")
            marker_path.unlink(missing_ok=True)
            assert real_write(bridge_dir, prior)

        # Unreadable / corrupt pending intent must fail closed (distinct from absent).
        codex_native_bridge.write_bridge_state(bridge_dir, state)
        for label, raw_bytes in (("corrupt_json", b"{corrupt"), ("non_object", b"[]")):
            calls.clear()
            marker_path.write_bytes(raw_bytes)
            try:
                await codex_native_executor._start_codex_turn(
                    client,
                    bridge_dir=bridge_dir,
                    state=state,
                    input_items=[{"type": "text", "text": label}],
                    settings_overrides={},
                )
                failures.append(f"R1.1e: {label} pending intent was treated as absent")
            except _CodexNativeSettingsUpdateFailed:
                if calls or not marker_path.is_file():
                    failures.append(f"R1.1e: {label} dispatched or cleared marker (calls={calls})")
        # Truly absent intent proceeds normally.
        marker_path.unlink(missing_ok=True)
        calls.clear()
        await codex_native_executor._start_codex_turn(
            client,
            bridge_dir=bridge_dir,
            state=state,
            input_items=[{"type": "text", "text": "clean"}],
            settings_overrides={},
        )
        if calls != ["turn/start"]:
            failures.append(f"R1.1e: absent intent did not dispatch cleanly: {calls}")

        if failures:
            raise AssertionError("R3 R1.1 RED findings reproduced:\n- " + "\n- ".join(failures))

    asyncio.run(_exercise())
