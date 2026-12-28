"""Account-only API for opting into parent approval offers and per-class levels."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    model_validator,
)

from omnigent.server.approval_card_policy import APPROVAL_CLASSES, ApprovalClass
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider, auth_mode
from omnigent.server.parent_approval_preference import (
    ParentApprovalLevel,
    added_high_risk_classes,
    is_high_risk_expansion,
    is_level_expansion,
    narrowed_classes,
    preference_lock,
    preference_snapshot,
    resolved_high_risk_categories,
    withdraw_parent_offers,
)
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.session_collab import AGENT_SESSION_HEADER
from omnigent.server.user_preferences_store import (
    _PARENT_GUIDANCE_UNSET,
    _PARENT_HIGH_RISK_UNSET,
    PARENT_HIGH_RISK_CATEGORIES,
    ParentApprovalPreferenceConflict,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
    normalize_parent_approval_guidance,
)
from omnigent.stores import ConversationStore

_PREFERENCE_PATH = "/me/parent-approval-preference"
_PREFERENCE_MAX_BYTES = 32768


class _ParentApprovalPreferencePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: StrictStr = Field(min_length=1)
    enabled: StrictBool | None = None
    levels: dict[ApprovalClass, ParentApprovalLevel] | None = None
    high_risk_categories: list[StrictStr] | None = None
    confirm_expansion: StrictBool | None = None
    offer_guidance: StrictStr | None = None
    decline_guidance: StrictStr | None = None

    @model_validator(mode="after")
    def _validate_mode(self) -> _ParentApprovalPreferencePatch:
        has_high_risk = "high_risk_categories" in self.model_fields_set
        has_offer = "offer_guidance" in self.model_fields_set
        has_decline = "decline_guidance" in self.model_fields_set
        if self.enabled is not None and (self.levels is not None or has_high_risk):
            raise ValueError("Provide enabled separately from levels or high_risk_categories")
        if (
            self.enabled is None
            and self.levels is None
            and not has_high_risk
            and not has_offer
            and not has_decline
        ):
            raise ValueError(
                "Provide enabled, levels, high_risk_categories, or guidance text to update"
            )
        if self.levels is not None and set(self.levels.keys()) != set(APPROVAL_CLASSES):
            raise ValueError("levels must specify C1..C5")
        if has_high_risk:
            if self.high_risk_categories is None:
                raise ValueError("high_risk_categories must be a list, not null")
            selected: set[str] = set()
            for item in self.high_risk_categories:
                if item not in PARENT_HIGH_RISK_CATEGORIES:
                    raise ValueError(f"Unsupported high_risk_categories entry: {item}")
                selected.add(item)
            self.high_risk_categories = [
                cat for cat in PARENT_HIGH_RISK_CATEGORIES if cat in selected
            ]
        try:
            if has_offer:
                self.offer_guidance = normalize_parent_approval_guidance(
                    self.offer_guidance, field_name="offer_guidance"
                )
            if has_decline:
                self.decline_guidance = normalize_parent_approval_guidance(
                    self.decline_guidance, field_name="decline_guidance"
                )
        except UserPreferencesValidationError as exc:
            raise ValueError(str(exc)) from exc
        return self


def create_parent_approval_preference_router(
    store: SqlAlchemyUserPreferencesStore | None,
    auth_provider: AuthProvider | None,
    *,
    conversation_store: ConversationStore,
) -> APIRouter:
    router = APIRouter()

    def owner_id(request: Request) -> str:
        if (
            is_agent_connection(request)
            or AGENT_SESSION_HEADER in request.headers
            or "authorization" in request.headers
            or getattr(request.state, "auth_purpose", None) == "runner"
        ):
            raise HTTPException(403, "Parent-approval preferences require a user session")
        if isinstance(auth_provider, UnifiedAuthProvider) and auth_mode(auth_provider) in {
            "accounts",
            "oidc",
        }:
            owner = auth_provider.browser_session_user_id(request)
            if owner is None:
                raise HTTPException(401, "Authentication required")
            return owner
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    def preferences() -> SqlAlchemyUserPreferencesStore:
        if store is None:
            raise HTTPException(503, "Synced user preferences are unavailable")
        return store

    def read_snapshot(pref_store: SqlAlchemyUserPreferencesStore, owner: str) -> dict[str, Any]:
        document = pref_store.get_parent_approval_preference(owner)
        return preference_snapshot(pref_store, owner, document)

    @router.get(_PREFERENCE_PATH)
    async def read_preference(request: Request) -> dict[str, Any]:
        owner = owner_id(request)
        try:
            return await asyncio.to_thread(read_snapshot, preferences(), owner)
        except UserPreferencesValidationError as exc:
            raise HTTPException(503, "Parent-approval preference is unavailable") from exc

    async def save_preference(
        pref_store: SqlAlchemyUserPreferencesStore,
        owner: str,
        body: _ParentApprovalPreferencePatch,
    ) -> dict[str, Any]:
        narrowed: set[ApprovalClass] = set()
        now_hidden: set[ApprovalClass] = set()
        previous_authorization_revision = body.expected_revision
        has_high_risk = "high_risk_categories" in body.model_fields_set
        high_risk_arg = body.high_risk_categories if has_high_risk else _PARENT_HIGH_RISK_UNSET
        offer_arg = (
            body.offer_guidance
            if "offer_guidance" in body.model_fields_set
            else _PARENT_GUIDANCE_UNSET
        )
        decline_arg = (
            body.decline_guidance
            if "decline_guidance" in body.model_fields_set
            else _PARENT_GUIDANCE_UNSET
        )
        async with preference_lock(owner):
            if body.levels is not None or has_high_risk:
                prev_doc = await asyncio.to_thread(
                    pref_store.get_parent_approval_preference, owner
                )
                previous_authorization_revision = prev_doc["authorization_revision"]
                prev_snap = await asyncio.to_thread(
                    preference_snapshot, pref_store, owner, prev_doc
                )
                prev_levels: dict[ApprovalClass, ParentApprovalLevel] = prev_snap["levels"]
                prev_had_explicit_levels = isinstance(prev_doc.get("levels"), Mapping)
                prev_had_explicit_high_risk = isinstance(
                    prev_doc.get("high_risk_categories"), list
                )
                prev_high_risk: list[str] = resolved_high_risk_categories(prev_doc)
                next_high_risk: list[str] = (
                    list(body.high_risk_categories)
                    if has_high_risk and body.high_risk_categories is not None
                    else prev_high_risk
                )
                expands_levels = body.levels is not None and is_level_expansion(
                    prev_levels, body.levels
                )
                expands_high_risk = has_high_risk and is_high_risk_expansion(
                    prev_high_risk, next_high_risk
                )
                if prev_doc["revision"] == body.expected_revision and (
                    expands_levels or expands_high_risk
                ):
                    if body.confirm_expansion is not True:
                        raise HTTPException(
                            422,
                            "Expanding parent approval scope requires explicit confirmation.",
                        )
                document = await asyncio.to_thread(
                    pref_store.update_parent_approval_preference,
                    owner,
                    levels=(
                        {str(k): str(v) for k, v in body.levels.items()}
                        if body.levels is not None
                        else None
                    ),
                    high_risk_categories=high_risk_arg,
                    offer_guidance=offer_arg,
                    decline_guidance=decline_arg,
                    expected_revision=body.expected_revision,
                    create_if_missing=auth_mode(auth_provider) != "accounts",
                )
                if document["revision"] != body.expected_revision:
                    if body.levels is not None:
                        narrowed.update(narrowed_classes(prev_levels, body.levels))
                        now_hidden = {cls for cls in narrowed if body.levels[cls] == "hidden"}
                    if has_high_risk:
                        effective_prev_high_risk = (
                            prev_high_risk
                            if (prev_had_explicit_levels or prev_had_explicit_high_risk)
                            else []
                        )
                        narrowed.update(
                            added_high_risk_classes(effective_prev_high_risk, next_high_risk)
                        )
            elif body.enabled is not None:
                if not body.enabled:
                    previous = await asyncio.to_thread(
                        pref_store.get_parent_approval_preference, owner
                    )
                    previous_authorization_revision = previous["authorization_revision"]
                document = await asyncio.to_thread(
                    pref_store.update_parent_approval_preference,
                    owner,
                    enabled=body.enabled,
                    offer_guidance=offer_arg,
                    decline_guidance=decline_arg,
                    expected_revision=body.expected_revision,
                    create_if_missing=auth_mode(auth_provider) != "accounts",
                )
            else:
                document = await asyncio.to_thread(
                    pref_store.update_parent_approval_preference,
                    owner,
                    offer_guidance=offer_arg,
                    decline_guidance=decline_arg,
                    expected_revision=body.expected_revision,
                    create_if_missing=auth_mode(auth_provider) != "accounts",
                )
        if body.levels is not None or has_high_risk:
            if narrowed:
                await withdraw_parent_offers(
                    conversation_store,
                    owner,
                    previous_authorization_revision,
                    classes=narrowed,
                    hidden_classes=now_hidden,
                )
        elif (
            body.enabled is False
            and document["authorization_revision"] != previous_authorization_revision
        ):
            await withdraw_parent_offers(
                conversation_store, owner, previous_authorization_revision
            )
        return document

    @router.patch(_PREFERENCE_PATH, dependencies=[Depends(require_json_content_type)])
    async def update_preference(request: Request) -> dict[str, Any]:
        owner = owner_id(request)
        pref_store = preferences()
        payload = await read_preference_payload(request, _PREFERENCE_MAX_BYTES)
        try:
            body = _ParentApprovalPreferencePatch.model_validate_json(payload)
        except ValidationError as exc:
            for err in exc.errors():
                msg = str(err.get("msg", ""))
                loc = err.get("loc") or ()
                field = (
                    "offer_guidance"
                    if "offer_guidance" in loc or "offer_guidance" in msg
                    else "decline_guidance"
                    if "decline_guidance" in loc or "decline_guidance" in msg
                    else None
                )
                if "Remove credentials or secret values from " in msg:
                    raise HTTPException(
                        422,
                        detail={
                            "code": "guidance_contains_secret",
                            "field": field,
                            "message": (
                                "Remove credentials or secret values from guidance text "
                                "before saving."
                            ),
                        },
                    ) from exc
                if field is not None:
                    raise HTTPException(
                        422,
                        detail={
                            "code": "invalid_guidance",
                            "field": field,
                            "message": "Invalid approval guidance text.",
                        },
                    ) from exc
            raise HTTPException(422, "Invalid parent-approval preference update") from exc

        # A disconnect must leave the lock held until the database write finishes.
        saving = asyncio.create_task(save_preference(pref_store, owner, body))
        try:
            document = await asyncio.shield(saving)
        except asyncio.CancelledError:
            with suppress(Exception):
                await saving
            raise
        except ParentApprovalPreferenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except UserPreferencesUserNotFoundError as exc:
            raise HTTPException(401, "Account no longer exists") from exc
        except UserPreferencesValidationError as exc:
            raise HTTPException(503, "Parent-approval preference is unavailable") from exc
        return await asyncio.to_thread(preference_snapshot, pref_store, owner, document)

    return router
