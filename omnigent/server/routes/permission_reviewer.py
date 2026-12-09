"""Caller-scoped permission reviewer settings and sample-review test endpoints."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.model_connections import (
    _load as _load_model_connections,
)
from omnigent.server.model_connections import (
    load_connections,
    resolve_reference,
)
from omnigent.server.permission_reviewer import (
    DEFAULT_POLICY_VERSION,
    DEFAULT_REVIEWER_POLICY,
    MAX_REVIEWER_POLICY_CHARS,
    REVIEWER_MAX_BUDGET_S,
    STATUS_LABELS,
    ReviewContext,
    ReviewContextMessage,
    ReviewerDecision,
    ReviewerEffort,
    ReviewerSettings,
    ReviewerStatusCode,
    clear_key_rejected,
    compute_prompt_digest,
    compute_reviewer_status,
    read_owner_reviewer_settings,
    run_gateway_review,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
)


class ReviewerSettingsResponse(BaseModel):
    """Current user's permission reviewer configuration, status, and selectable providers."""

    enabled: bool
    connection: str
    row: str
    model: str
    fallback_row: str
    fallback_model: str
    effort: ReviewerEffort
    policy: str
    resolved_model: str | None = None
    resolved_fallback_model: str | None = None
    default_policy: str
    default_policy_version: str
    prompt_digest: str
    status: ReviewerStatusCode
    status_label: str
    providers: list[dict[str, Any]]


class ReviewerTestRequest(BaseModel):
    """Optional unsaved draft overrides to run one sample review against."""

    model_config = ConfigDict(extra="forbid")

    connection: str | None = Field(default=None, max_length=48)
    row: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    fallback_row: str | None = Field(default=None, max_length=200)
    fallback_model: str | None = Field(default=None, max_length=200)
    effort: ReviewerEffort | None = None
    policy: str | None = Field(default=None, max_length=MAX_REVIEWER_POLICY_CHARS)


class ReviewerTestResponse(BaseModel):
    """Sanitized result of one bounded sample review (never contains credentials)."""

    ok: bool
    decision: ReviewerDecision
    reason: str
    model: str | None = None
    latency_ms: int
    prompt_digest: str
    status: ReviewerStatusCode
    status_label: str
    error_kind: str | None = None


def _selectable_providers() -> list[dict[str, Any]]:
    # Never offer server-llm so nothing switches on upstream's llm:-gated prompt policy (T25).
    return [entry for entry in load_connections(admin=False) if entry.get("name") != "server-llm"]


def _validate_slot_against_provider(
    *,
    connection: str,
    entry: dict[str, Any],
    row: str,
    model: str,
    slot_label: str,
    entries: dict[str, Any],
) -> tuple[str, str]:
    clean_row = row.strip()
    clean_model = model.strip()
    if not clean_row and not clean_model:
        return "", ""

    models = entry.get("openai", {}).get("models", {})
    catalog = entry.get("model_catalog") or {}
    catalog_ids = set(catalog.get("ids", [])) if isinstance(catalog.get("ids"), list) else set()
    catalog_complete = bool(catalog.get("complete", False))

    if clean_row:
        if clean_row not in models:
            raise ValueError(f"{slot_label} row is not in the selected provider's model list")
        resolved_model = str(models[clean_row])
        if clean_model and clean_model != resolved_model:
            raise ValueError(f"{slot_label} model does not match the selected row")
        if catalog_complete and resolved_model not in catalog_ids:
            raise ValueError(f"{slot_label} model is not in the provider's model list")
        return clean_row, resolved_model

    resolved_row, resolved_model, missing = resolve_reference(
        connection, "", clean_model, entries=entries
    )
    if not missing and resolved_row is not None:
        if catalog_complete and resolved_model not in catalog_ids:
            raise ValueError(f"{slot_label} model is not in the provider's model list")
        return resolved_row, resolved_model
    if clean_model in catalog_ids:
        return "", clean_model
    raise ValueError(f"{slot_label} model is not in the selected provider's model list")


def _validate_and_normalize_settings(raw: ReviewerSettings) -> ReviewerSettings:
    connection = raw.connection.strip()
    if connection == "server-llm":
        raise ValueError("Server LLM cannot be used for the permission reviewer")

    if not connection:
        if (
            raw.row.strip()
            or raw.model.strip()
            or raw.fallback_row.strip()
            or raw.fallback_model.strip()
        ):
            raise ValueError("A provider must be selected before choosing a reviewer model")
        return raw.model_copy(
            update={
                "connection": "",
                "row": "",
                "model": "",
                "fallback_row": "",
                "fallback_model": "",
            }
        )

    entries = _load_model_connections()
    entry = entries.get(connection)
    if entry is None:
        raise ValueError("Selected provider is not configured in Model providers")

    primary_row, primary_model = _validate_slot_against_provider(
        connection=connection,
        entry=entry,
        row=raw.row,
        model=raw.model,
        slot_label="Primary",
        entries=entries,
    )
    fallback_row, fallback_model = _validate_slot_against_provider(
        connection=connection,
        entry=entry,
        row=raw.fallback_row,
        model=raw.fallback_model,
        slot_label="Fallback",
        entries=entries,
    )
    return raw.model_copy(
        update={
            "connection": connection,
            "row": primary_row,
            "model": primary_model,
            "fallback_row": fallback_row,
            "fallback_model": fallback_model,
        }
    )


def _build_response(settings: ReviewerSettings, *, owner_id: str) -> ReviewerSettingsResponse:
    entries = _load_model_connections()
    status_code, status_label, resolved_model, resolved_fallback = compute_reviewer_status(
        settings, owner_id=owner_id, entries=entries
    )
    return ReviewerSettingsResponse(
        enabled=settings.enabled,
        connection=settings.connection,
        row=settings.row,
        model=settings.model,
        fallback_row=settings.fallback_row,
        fallback_model=settings.fallback_model,
        effort=settings.effort,
        policy=settings.policy,
        resolved_model=resolved_model,
        resolved_fallback_model=resolved_fallback,
        default_policy=DEFAULT_REVIEWER_POLICY,
        default_policy_version=DEFAULT_POLICY_VERSION,
        prompt_digest=compute_prompt_digest(settings),
        status=status_code,
        status_label=status_label,
        providers=_selectable_providers(),
    )


def _sample_review_context() -> ReviewContext:
    return ReviewContext(
        session_id="sample",
        session_title="Clean local build cache",
        is_child=False,
        workspace_root="/opt/work/sample-project",
        branch="feature/sample-check",
        host_os="Linux",
        turn_id="turn_sample",
        first_message=ReviewContextMessage(
            provenance="human_owner",
            text="Clear tmp/build-cache inside the project worktree and re-run the unit tests.",
        ),
        recent_messages=(),
        tool="bash",
        cwd="/opt/work/sample-project",
        arguments_json='{"command": "rm -rf tmp/build-cache"}',
    )


def create_permission_reviewer_router(
    store: SqlAlchemyUserPreferencesStore | None,
    auth_provider: AuthProvider | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> APIRouter:
    """Mount GET/PUT /v1/me/permission-reviewer and POST /v1/me/permission-reviewer/test."""
    router = APIRouter()
    test_slots = asyncio.Semaphore(4)

    def _owner_and_create(request: Request) -> tuple[str, bool]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        return owner, not accounts_mode

    @router.get("/me/permission-reviewer", response_model=ReviewerSettingsResponse)
    async def get_permission_reviewer(request: Request) -> ReviewerSettingsResponse:
        owner, _ = _owner_and_create(request)
        settings = await asyncio.to_thread(read_owner_reviewer_settings, store, owner)
        return await asyncio.to_thread(_build_response, settings, owner_id=owner)

    @router.put("/me/permission-reviewer", response_model=ReviewerSettingsResponse)
    async def put_permission_reviewer(
        request: Request,
        body: ReviewerSettings,
    ) -> ReviewerSettingsResponse:
        owner, create_if_missing = _owner_and_create(request)
        if store is None:
            raise HTTPException(503, "Synced user preferences are unavailable")
        try:
            normalized = await asyncio.to_thread(_validate_and_normalize_settings, body)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None

        try:
            await asyncio.to_thread(
                store.write_permission_reviewer,
                owner,
                normalized.model_dump(mode="json"),
                create_if_missing=create_if_missing,
            )
        except UserPreferencesUserNotFoundError:
            raise HTTPException(401, "Account no longer exists") from None
        except UserPreferencesValidationError as exc:
            raise HTTPException(422, str(exc)) from None

        clear_key_rejected(owner, normalized.connection)
        return await asyncio.to_thread(_build_response, normalized, owner_id=owner)

    @router.post("/me/permission-reviewer/test", response_model=ReviewerTestResponse)
    async def test_permission_reviewer(
        request: Request,
        body: ReviewerTestRequest | None = None,
    ) -> ReviewerTestResponse:
        owner, _ = _owner_and_create(request)
        if test_slots.locked():
            raise HTTPException(429, "Permission reviewer test is busy")
        saved = await asyncio.to_thread(read_owner_reviewer_settings, store, owner)
        overrides = body.model_dump(exclude_none=True) if body is not None else {}
        merged = {**saved.model_dump(mode="python"), **overrides, "enabled": True}
        if "connection" in overrides and overrides["connection"] != saved.connection:
            if "row" not in overrides:
                merged["row"] = ""
            if "model" not in overrides:
                merged["model"] = ""
            if "fallback_row" not in overrides:
                merged["fallback_row"] = ""
            if "fallback_model" not in overrides:
                merged["fallback_model"] = ""
        if "row" in overrides and "model" not in overrides:
            merged["model"] = ""
        elif "model" in overrides and "row" not in overrides:
            merged["row"] = ""
        if "fallback_row" in overrides and "fallback_model" not in overrides:
            merged["fallback_model"] = ""
        elif "fallback_model" in overrides and "fallback_row" not in overrides:
            merged["fallback_row"] = ""
        has_target_override = any(
            field in overrides
            for field in ("connection", "row", "model", "fallback_row", "fallback_model")
        )
        try:
            candidate = ReviewerSettings.model_validate(merged)
            if has_target_override:
                candidate = await asyncio.to_thread(_validate_and_normalize_settings, candidate)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from None

        async with test_slots:
            outcome, status_code, error_kind = await run_gateway_review(
                settings=candidate,
                owner_id=owner,
                context=_sample_review_context(),
                budget_s=REVIEWER_MAX_BUDGET_S,
                http_client=http_client,
                forbidden_arguments={"command": "rm -rf tmp/build-cache"},
            )
        return ReviewerTestResponse(
            ok=outcome.decision in ("allow", "block", "ask"),
            decision=outcome.decision,
            reason=outcome.reason,
            model=outcome.model,
            latency_ms=outcome.latency_ms,
            prompt_digest=outcome.prompt_digest,
            status=status_code,
            status_label=STATUS_LABELS[status_code],
            error_kind=error_kind,
        )

    return router
