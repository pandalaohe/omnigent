"""Managed-sandbox model previews and saved session-policy validation."""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inference_config import (
    binding_for_harness,
    normalize_inference_harness,
    parse_inference_config,
    resolve_bound_provider,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.managed_hosts import NoReachableModels
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._session_create_validation import validate_session_agent

_logger = logging.getLogger(__name__)
_DEFAULT_MODEL_OPTIONS_TIMEOUT_S = 10.0
# The provider's reason reaches the browser verbatim; keep it to a sentence.
_NO_REACHABLE_MODELS_REASON_MAX_CHARS = 300


def inference_service(request: Request) -> Any:
    """Use the service owned by this server's application state."""
    return _inference_service_for_state(request.app.state)


def _inference_service_for_state(app_state: Any) -> Any:
    from omnigent.server.inference_catalog import SandboxInferenceService

    service = getattr(app_state, "inference_catalog", None)
    if service is None:
        service = SandboxInferenceService(app_state)
        app_state.inference_catalog = service
    return service


def actual_harness(spec: Any, override: str | None = None) -> str:
    """Preserve ACP slugs and native identities when selecting a profile binding."""
    declared = spec.executor.config.get("harness") or spec.executor.type
    if override == "acp" and declared.startswith("acp:"):
        return declared
    return normalize_inference_harness(override or declared)


def configured_snapshot(snapshot: dict[str, Any] | None) -> bool:
    """Whether the session's own harness has an inference binding."""
    return (
        snapshot is not None
        and bool(snapshot.get("harness") and snapshot.get("runtime_config"))
        and binding_for_harness(snapshot["runtime_config"], snapshot["harness"]) is not None
    )


async def model_destination_catalog(
    app_state: Any,
    *,
    harness: str,
    user_id: str | None,
    snapshot: dict[str, Any] | None = None,
    managed: bool = False,
    provider: str | None = None,
    host: str | None = None,
    spec: Any = None,
) -> dict[str, Any] | None:
    """Get catalog evidence from the saved binding or actual launch destination.

    Inherited snapshots use the launching child's harness, not the parent's.
    A managed launch uses its provider even when an admission host is set.
    """
    if snapshot is not None:
        binding = {**snapshot, "harness": normalize_inference_harness(harness)}
        if configured_snapshot(binding):
            return await _inference_service_for_state(app_state).catalog(binding)
    if managed:
        if spec is None:
            return await resolve_sandbox_catalog(
                app_state, provider=provider, harness=harness, user_id=user_id
            )
        return await resolve_sandbox_catalog(
            app_state,
            provider=provider,
            harness=harness,
            user_id=user_id,
            spec=spec,
            auth=spec.executor.auth,
        )
    catalogs = getattr(app_state, "host_model_catalog_cache_store", None)
    if catalogs is None or not host:
        return None
    rows = await asyncio.to_thread(catalogs.list, [host])
    return next((row for row in rows if row["harness"] == harness), None)


def model_destination_record(catalog: dict[str, Any] | None) -> dict[str, Any] | None:
    """Adapt a destination catalog to the resolver's host-record shape."""
    if catalog is not None and catalog.get("status", "ready") == "ready":
        return catalog
    return None


def managed_inference_configured(request: Request, provider: str | None) -> bool:
    """Whether a managed target requires an identifiable harness before creation."""
    deployment = getattr(request.app.state, "sandbox_config", None)
    target = deployment.for_provider(provider) if deployment is not None else None
    return bool(target and parse_inference_config(target.host_config or {}))


def selected_catalog_model(catalog: dict[str, Any], model: str | None) -> str:
    """Reject unavailable selections before persistence or prompt dispatch."""
    if catalog.get("status") != "ready":
        raise OmnigentError(
            catalog.get("error") or "No available models match this harness's configuration",
            code=ErrorCode.INVALID_INPUT,
        )
    selected = model or catalog.get("default_model")
    if not selected or selected not in {row["id"] for row in catalog["models"]}:
        raise OmnigentError(
            f"Model {selected!r} is not available in this session's configured model list",
            code=ErrorCode.INVALID_INPUT,
        )
    return selected


def _managed_model_candidate(
    *,
    model_override: str | None,
    spec_model: str | None = None,
    default_model: str | None,
    labels: dict[str, str] | None,
    controls_doc: dict[str, Any] | None = None,
    groups: Mapping[str, frozenset[str]] | None = None,
    harness: str | None = None,
) -> tuple[str | None, str, dict[str, str] | None]:
    """Recover the unmapped candidate before validating against the managed catalog."""
    if model_override is not None:
        if labels:
            from omnigent.server.model_resolution import notes_from_labels

            for note in reversed(notes_from_labels(labels)):
                setting = note.get("setting")
                if isinstance(setting, str) and setting.startswith("member:"):
                    continue
                saved = note.get("saved")
                if (
                    note.get("outcome") == "mapped"
                    and note.get("model") == model_override
                    and isinstance(saved, str)
                    and saved.strip()
                ):
                    return saved.strip(), setting or "explicit", note
        return model_override, "explicit", None
    if spec_model and harness:
        from omnigent.agent_controls import effective_controls

        if (
            effective_controls(harness, controls_doc, provider_groups=groups).map_model(spec_model)
            != spec_model
        ):
            return spec_model, "agent_default", None
    return (
        default_model if isinstance(default_model, str) and default_model.strip() else None,
        "provider_default",
        None,
    )


def managed_catalog_default(
    catalog: dict[str, Any],
    harness: str,
    *,
    spec_model: str | None,
    controls_doc: dict[str, Any] | None,
    groups: Mapping[str, frozenset[str]],
) -> str | None:
    """Preview the effective Default using the same candidates as managed create."""
    from omnigent.server.model_resolution import resolve_catalog_model, usable_catalog

    record = model_destination_record(catalog)
    if record is None:
        return None
    candidate, _, _ = _managed_model_candidate(
        model_override=None,
        spec_model=spec_model,
        default_model=catalog.get("default_model"),
        labels=None,
        controls_doc=controls_doc,
        groups=groups,
        harness=harness,
    )
    if candidate is None:
        return None
    evidence = resolve_catalog_model(
        candidate, usable_catalog(record), groups, harness, agent_controls=controls_doc
    )
    if evidence.outcome in {"missing", "unverified"}:
        return None
    return evidence.model


async def inherited_inference_snapshot(
    conversation_store: Any, parent_session_id: str | None
) -> dict[str, Any] | None:
    """The inference snapshot a child create inherits from its parent, if any.

    Admission and create both need it: admission judges a mapped pick against
    the destination the child will launch on, and create copies it. One
    function keeps the two readings identical.

    :param conversation_store: Store the parent row is read from.
    :param parent_session_id: The create's parent session, or ``None``.
    :returns: A deep copy of the parent's snapshot, or ``None``.
    """
    if not parent_session_id:
        return None
    parent = await asyncio.to_thread(conversation_store.get_conversation, parent_session_id)
    if parent is None or parent.inference_snapshot is None:
        return None
    return copy.deepcopy(parent.inference_snapshot)


async def prepare_create_inference(
    request: Request,
    body: Any,
    spec: Any,
    user_id: str | None,
    conversation_store: Any,
    *,
    harness_override: str | None = None,
    model_override: str | None = None,
    labels: dict[str, str] | None = None,
    warnings: list[str] | None = None,
    admitted_model: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Capture the accepted configuration before a session or sandbox exists.

    :param admitted_model: The model Session Choice already admitted, when the
        create went through admission. It is honoured as-is: re-reading the
        rules here could persist a different model than the receipt, pool and
        limit accounting described, so the admitted value wins over a rule
        edited in between.
    """
    harness = actual_harness(spec, harness_override)
    if (
        harness == "auto"
        and body.host_type == "managed"
        and managed_inference_configured(request, body.sandbox_provider)
    ):
        raise OmnigentError(
            "Choose a harness to use this sandbox's configured inference providers",
            code=ErrorCode.INVALID_INPUT,
        )
    snapshot = None
    if body.parent_session_id:
        snapshot = await inherited_inference_snapshot(conversation_store, body.parent_session_id)
        if snapshot is not None:
            snapshot["harness"] = harness
    if snapshot is None and body.host_type == "managed":
        snapshot = await inference_service(request).prepare(
            body.sandbox_provider, harness, user_id, agent_auth=spec.executor.auth
        )
        revision = body.inference_configuration_revision
        if revision is not None and (
            snapshot is None or revision != snapshot["configuration_revision"]
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "inference_configuration_changed",
                    "message": "Harness configuration changed. Refresh the model choices.",
                },
            )
    if snapshot is not None and harness == "auto":
        raise OmnigentError(
            "Choose a harness to use the parent session's saved inference providers",
            code=ErrorCode.INVALID_INPUT,
        )
    if getattr(body, "sub_agent_name", None):
        if not configured_snapshot(snapshot):
            return snapshot, model_override
        assert snapshot is not None
        resolve_bound_provider(snapshot["runtime_config"], harness, spec.executor.auth)
        if spec.executor.profile:
            raise OmnigentError(
                "The agent's Databricks profile conflicts with the configured harness provider",
                code=ErrorCode.INVALID_INPUT,
            )
        if getattr(body, "cost_control_mode_override", None) == "on" or harness_override == "auto":
            raise OmnigentError(
                "Automatic provider routing is unavailable for a bound inference profile",
                code=ErrorCode.INVALID_INPUT,
            )
        catalog = await model_destination_catalog(
            request.app.state, snapshot=snapshot, harness=harness, user_id=user_id
        )
        assert catalog is not None
        snapshot["catalog"] = catalog
        return snapshot, selected_catalog_model(catalog, admitted_model or model_override)

    prefs_store = getattr(request.app.state, "user_preferences_store", None)
    spec_model = spec.executor.model or (spec.llm.model if spec.llm is not None else None)
    if not configured_snapshot(snapshot):
        if body.host_type != "managed":
            return snapshot, admitted_model or model_override
        if admitted_model is not None:
            # Admit used this same provider. Validate a mapped link in its
            # destination again without reapplying preferences to either A or B.
            _, _, note = _managed_model_candidate(
                model_override=admitted_model, default_model=None, labels=labels
            )
            if note is None:
                return snapshot, admitted_model
            catalog = await model_destination_catalog(
                request.app.state,
                snapshot=snapshot,
                managed=True,
                provider=body.sandbox_provider,
                harness=harness,
                user_id=user_id,
                spec=spec,
            )
            if (
                catalog is None
                or catalog.get("status") != "ready"
                or admitted_model not in {row["id"] for row in catalog["models"]}
            ):
                raise OmnigentError(
                    f"Model {admitted_model!r} (from mapping {note['saved']} → "
                    f"{admitted_model}) is not in this session's configured model list",
                    code=ErrorCode.INVALID_INPUT,
                )
            return snapshot, admitted_model
        from omnigent.agent_controls import effective_controls
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.model_resolution import (
            ResolutionContext,
            notes_from_labels,
            read_provider_groups,
            resolution_labels,
        )

        controls_doc: dict[str, Any] | None = None
        if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
            raw_controls, unreadable = await asyncio.to_thread(
                prefs_store.read_agent_controls, user_id or RESERVED_USER_LOCAL
            )
            if not unreadable:
                controls_doc = raw_controls
        groups = await asyncio.to_thread(
            read_provider_groups, prefs_store, user_id or RESERVED_USER_LOCAL
        )
        candidate, setting, prior_note = _managed_model_candidate(
            model_override=model_override,
            spec_model=spec_model,
            default_model=None,
            labels=labels,
            controls_doc=controls_doc,
            groups=groups,
            harness=harness,
        )
        mapped_target = (
            effective_controls(harness, controls_doc, provider_groups=groups).map_model(candidate)
            if candidate
            else candidate
        )
        if not candidate or (mapped_target == candidate and prior_note is None):
            return snapshot, model_override
        sandbox_cat = await model_destination_catalog(
            request.app.state,
            snapshot=snapshot,
            managed=True,
            provider=body.sandbox_provider,
            harness=harness,
            user_id=user_id,
            spec=spec,
        )
        assert sandbox_cat is not None
        if sandbox_cat.get("status") != "ready":
            reason = sandbox_cat.get("error") or "no configured model list is available."
            raise OmnigentError(
                f"Model {mapped_target!r} (from mapping {candidate} \u2192 {mapped_target}) "
                f"could not be verified: {reason}",
                code=ErrorCode.INVALID_INPUT,
            )
        context = ResolutionContext(
            getattr(body, "host_id", None) or "",
            {harness: {"models": sandbox_cat.get("models", [])}},
            groups,
            controls=controls_doc,
        )
        resolution = context.resolve(harness, candidate, setting)
        if resolution.target is not None and resolution.outcome in {"missing", "unverified"}:
            raise OmnigentError(
                f"Model {resolution.target!r} (from mapping {resolution.saved} \u2192 "
                f"{resolution.target}) is not in this session's configured model list",
                code=ErrorCode.INVALID_INPUT,
            )
        if labels is not None:
            kept_member_notes = [
                note
                for note in notes_from_labels(labels)
                if isinstance(note.get("setting"), str) and note["setting"].startswith("member:")
            ]
            for key in list(labels):
                if key == "omnigent.model_resolution" or key.startswith(
                    "omnigent.model_resolution."
                ):
                    labels.pop(key, None)
            merged_notes = [*kept_member_notes, *(note.payload() for note in context.notes)]
            if merged_notes:
                labels.update(resolution_labels(merged_notes))
        if warnings is not None:
            for text in context.warnings():
                if text not in warnings:
                    warnings.append(text)
        return snapshot, resolution.model
    assert snapshot is not None
    resolve_bound_provider(snapshot["runtime_config"], harness, spec.executor.auth)
    if spec.executor.profile:
        raise OmnigentError(
            "The agent's Databricks profile conflicts with the configured harness provider",
            code=ErrorCode.INVALID_INPUT,
        )
    if getattr(body, "cost_control_mode_override", None) == "on" or harness_override == "auto":
        raise OmnigentError(
            "Automatic provider routing is unavailable for a bound inference profile",
            code=ErrorCode.INVALID_INPUT,
        )
    catalog = await model_destination_catalog(
        request.app.state, snapshot=snapshot, harness=harness, user_id=user_id
    )
    assert catalog is not None
    snapshot["catalog"] = catalog
    if admitted_model is not None:
        return snapshot, selected_catalog_model(catalog, admitted_model)
    effective_harness = snapshot.get("harness") or harness
    from omnigent.agent_controls import effective_controls
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.model_resolution import (
        ResolutionContext,
        notes_from_labels,
        read_provider_groups,
        resolution_labels,
    )

    controls_doc = None
    if prefs_store is not None and hasattr(prefs_store, "read_agent_controls"):
        raw_controls, unreadable = await asyncio.to_thread(
            prefs_store.read_agent_controls, user_id or RESERVED_USER_LOCAL
        )
        if not unreadable:
            controls_doc = raw_controls
    groups = await asyncio.to_thread(
        read_provider_groups, prefs_store, user_id or RESERVED_USER_LOCAL
    )
    candidate, setting, prior_note = _managed_model_candidate(
        model_override=model_override,
        spec_model=spec_model,
        default_model=catalog.get("default_model"),
        labels=labels,
        controls_doc=controls_doc,
        groups=groups,
        harness=effective_harness,
    )
    if catalog.get("status") != "ready":
        if candidate and (
            effective_controls(effective_harness, controls_doc, provider_groups=groups).map_model(
                candidate
            )
            != candidate
            or prior_note is not None
        ):
            mapped = effective_controls(
                effective_harness, controls_doc, provider_groups=groups
            ).map_model(candidate)
            reason = catalog.get("error") or "no configured model list is available."
            raise OmnigentError(
                f"Model {mapped!r} (from mapping {candidate} \u2192 {mapped}) "
                f"could not be verified: {reason}",
                code=ErrorCode.INVALID_INPUT,
            )
        return snapshot, selected_catalog_model(catalog, model_override)

    resolved_model = candidate
    if candidate and (prefs_store is not None or prior_note is not None):
        context = ResolutionContext(
            getattr(body, "host_id", None) or "",
            {effective_harness: {"models": catalog.get("models", [])}},
            groups,
            controls=controls_doc,
        )
        mapped_target = effective_controls(
            effective_harness, controls_doc, provider_groups=groups
        ).map_model(candidate)
        if mapped_target != candidate or prior_note is not None:
            resolution = context.resolve(effective_harness, candidate, setting)
            if resolution.target is not None and resolution.outcome in {"missing", "unverified"}:
                raise OmnigentError(
                    f"Model {resolution.target!r} (from mapping {resolution.saved} \u2192 "
                    f"{resolution.target}) is not in this session's configured model list",
                    code=ErrorCode.INVALID_INPUT,
                )
            resolved_model = resolution.model
            if labels is not None:
                kept_member_notes = [
                    note
                    for note in notes_from_labels(labels)
                    if isinstance(note.get("setting"), str)
                    and note["setting"].startswith("member:")
                ]
                for key in list(labels):
                    if key == "omnigent.model_resolution" or key.startswith(
                        "omnigent.model_resolution."
                    ):
                        labels.pop(key, None)
                merged_notes = [*kept_member_notes, *(note.payload() for note in context.notes)]
                if merged_notes:
                    labels.update(resolution_labels(merged_notes))
            if warnings is not None:
                for text in context.warnings():
                    if text not in warnings:
                        warnings.append(text)
    selected = selected_catalog_model(catalog, resolved_model)
    return snapshot, selected


async def resolve_sandbox_catalog(
    app_state: Any,
    *,
    provider: str | None,
    harness: str,
    user_id: str | None,
    spec: Any = None,
    auth: Any = None,
    service: Any = None,
) -> dict[str, Any]:
    """Resolve the managed sandbox provider's model catalog for one harness/agent."""
    catalog, _ = await resolve_sandbox_catalog_and_snapshot(
        app_state,
        provider=provider,
        harness=harness,
        user_id=user_id,
        spec=spec,
        auth=auth,
        service=service,
    )
    return catalog


async def resolve_sandbox_catalog_and_snapshot(
    app_state: Any,
    *,
    provider: str | None,
    harness: str,
    user_id: str | None,
    spec: Any = None,
    auth: Any = None,
    service: Any = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return the catalog and the exact inference snapshot that produced it."""
    if service is None:
        service = _inference_service_for_state(app_state)
    try:
        snapshot = await service.prepare(provider, harness, user_id, agent_auth=auth)
        if snapshot is not None:
            return snapshot["catalog"], snapshot
    except (OmnigentError, ValueError) as exc:
        return {
            "configured": True,
            "models": [],
            "configuration_revision": None,
            "provider_label": None,
            "default_model": None,
            "status": "unavailable",
            "error": exc.message
            if isinstance(exc, OmnigentError)
            else "Invalid inference configuration",
        }, None
    result: dict[str, Any] = {
        "configured": False,
        "models": [],
        "configuration_revision": None,
        "provider_label": None,
        "default_model": None,
        "status": "unconfigured",
    }
    deployment = getattr(app_state, "sandbox_config", None)
    target = deployment.for_provider(provider) if deployment is not None else None
    # An agent's own provider takes precedence over the sandbox's default catalog.
    if target is None or not target.managed_launch_supported or auth is not None:
        return result, None
    if spec is not None and (spec.executor.config.get("profile") or spec.executor.profile):
        return result, None
    ambient = await service.ambient_catalog(provider, harness, user_id)
    if ambient is not None:
        return ambient, None
    if target.default_model_options is not None:
        result["provider_label"] = "AI Gateway"
        try:
            rows = await asyncio.wait_for(
                target.default_model_options(harness, user_id),
                timeout=_DEFAULT_MODEL_OPTIONS_TIMEOUT_S,
            )
            if not all(isinstance(row.get("id"), str) and row["id"] for row in rows):
                raise ValueError("default_model_options rows must carry a model id")
            # Advisory rows never carry a default marker; Default stays a separate row.
            models = [{**row, "isDefault": False} for row in rows]
            result.update(models=models, status="ready" if models else "empty")
            if not models:
                result["error"] = "The gateway lists no usable models for this harness."
        except NoReachableModels as exc:
            reason = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else ""
            reason = reason.strip()[:_NO_REACHABLE_MODELS_REASON_MAX_CHARS]
            _logger.info(
                "Sandbox provider reports no reachable models for %s/%s: %s",
                provider,
                harness,
                reason or "(no reason)",
            )
            result["status"] = "unsupported"
            if reason:
                result["error"] = reason
        except Exception:
            _logger.warning(
                "AI Gateway model preview failed for %s/%s", provider, harness, exc_info=True
            )
            result.update(
                status="unavailable",
                error="Could not load AI Gateway models. You can use Default.",
            )
    return result, None


async def validate_saved_selection(
    request: Request, conversation: Conversation, model: str | None
) -> str | None:
    """Recheck availability using saved provider/credential identity, never current defaults."""
    snapshot = conversation.inference_snapshot
    if not configured_snapshot(snapshot):
        return model
    assert snapshot is not None
    catalog = await model_destination_catalog(
        request.app.state,
        harness=snapshot["harness"],
        user_id=snapshot.get("owner_id"),
        snapshot=snapshot,
    )
    assert catalog is not None
    return selected_catalog_model(catalog, model)


def create_sandbox_inference_router(
    *,
    agent_store: Any,
    agent_cache: Any,
    conversation_store: Any,
    permission_store: Any,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Expose authenticated previews without provisioning a host."""
    router = APIRouter()

    @router.get("/sandbox-providers/{provider}/harnesses/{harness}/model-options")
    async def model_options(
        request: Request,
        response: Response,
        provider: str,
        harness: str,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        response.headers["Cache-Control"] = "private, no-store"
        auth = None
        spec = None
        if agent_id is not None:
            # Clients read a missing agent's 404 from ``detail``; keep that shape.
            if await asyncio.to_thread(agent_store.get, agent_id) is None:
                raise HTTPException(status_code=404, detail="Agent not found")
            # The same check as binding the agent: its owner, or READ on any
            # session that shares the agent row.
            agent = await validate_session_agent(
                user_id=user_id,
                agent_id=agent_id,
                agent_store=agent_store,
                permission_store=permission_store,
                conversation_store=conversation_store,
            )
            spec = (
                await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
            ).spec
            harness = actual_harness(spec, harness)
            auth = spec.executor.auth
        return await resolve_sandbox_catalog(
            request.app.state,
            provider=provider,
            harness=harness,
            user_id=user_id,
            spec=spec,
            auth=auth,
            service=inference_service(request),
        )

    return router
