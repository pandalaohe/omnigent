"""The single write API for the owner's session selection document."""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from typing import Annotated, Any, Literal, Self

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

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, UnifiedAuthProvider
from omnigent.server.preference_requests import read_preference_payload
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.session_choice import (
    SESSION_CHOICE_MAX_BYTES,
    ChoiceRevisionConflict,
    SessionChoice,
    TileLimits,
    active_on,
    choice_document,
    choice_revision,
    floor_off_active,
    parse_session_choice,
    peek_state_for,
    revalidate_drain_locks,
    state_for,
    tile_line,
    validate_session_choice_size,
)
from omnigent.server.user_preferences_store import (
    ChoiceConversionPlanner,
    ChoiceConversionProof,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
    UserPreferencesValidationError,
)

_SESSION_CHOICE_HTTP_MAX_BYTES = SESSION_CHOICE_MAX_BYTES * 2 + 16 * 1024


class SessionChoiceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict[str, Any] | None
    expected_revision: StrictStr
    conversion_proof: ChoiceConversionProof | None = None


class PreviewCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: Annotated[StrictStr, Field(min_length=1)]
    model: Annotated[StrictStr, Field(min_length=1)] | None = None


class ChoicePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["selection", "candidate"] = "selection"
    host_id: Annotated[StrictStr, Field(min_length=1)]
    work_type: str | None = None
    caller_id: str | None = None
    pin: str | None = None
    exclude: list[str] = []
    differ_from: str | None = None
    settings: dict[str, Any] | None = None
    candidate: PreviewCandidate | None = None
    include_running: StrictBool = False
    conversion: StrictBool = False

    @model_validator(mode="after")
    def mode_fields(self) -> Self:
        if "settings" in self.model_fields_set and self.settings is None:
            raise ValueError("settings must be a complete document, not null")
        if self.mode == "candidate":
            if self.candidate is None:
                raise ValueError("candidate mode requires candidate")
            if self.model_fields_set & {"pin", "exclude", "differ_from", "conversion"}:
                raise ValueError("candidate mode forbids pin/exclude/differ_from/conversion")
        elif "candidate" in self.model_fields_set:
            raise ValueError("selection mode forbids candidate")
        if self.conversion and "settings" in self.model_fields_set:
            raise ValueError("conversion previews must use the saved source document")
        return self


class QuotaFloorChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tile: StrictStr
    off: bool
    keep: bool = False


def create_session_choice_router(
    store: SqlAlchemyUserPreferencesStore | None,
    auth_provider: AuthProvider | None,
    *,
    conversion_plan: ChoiceConversionPlanner | None = None,
) -> APIRouter:
    router = APIRouter()

    def preferences() -> SqlAlchemyUserPreferencesStore:
        if store is None:
            raise HTTPException(503, "Synced user preferences are unavailable")
        return store

    async def owned_host(request: Request, host_id: str) -> str:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        hosts = getattr(request.app.state, "host_store", None)
        host = await asyncio.to_thread(hosts.get_host, host_id) if hosts else None
        if host is None or (auth_provider is not None and host.user_id != owner):
            raise HTTPException(404, "Host not found")
        return owner

    @router.get("/me/session-choice/meters")
    async def meters(request: Request, host_id: str) -> dict[str, Any]:
        from dataclasses import asdict

        from omnigent.host.frames import CAP_AGY_ACP_PERMISSIONS_PREFIX
        from omnigent.models.model_reference import canonical_pool
        from omnigent.runtime.instruction_layers import (
            instruction_agents,
            quota_product_for_harness,
        )
        from omnigent.server.session_choice_runtime import (
            choice_settings,
            codex_relay_route,
            context_request,
            inputs,
        )

        owner = await owned_host(request, host_id)
        settings = await asyncio.to_thread(choice_settings, request.app, owner)
        context = await context_request(
            request.app, owner, host_id, settings, None, preview=True, load_controls=True
        )
        readings, running, floors = await asyncio.to_thread(
            inputs, request.app, settings, context, time.time()
        )
        registry = getattr(request.app.state, "host_registry", None)
        conn = registry.get(host_id) if registry is not None else None
        if conn is not None and auth_provider is not None and conn.owner != owner:
            conn = None
        host_caps = (
            tuple(getattr(conn.hello, "capabilities", ()) or ()) if conn is not None else ()
        )
        configured = (
            getattr(conn.hello, "configured_harnesses", None) if conn is not None else None
        ) or {}
        products: dict[str, str | None] = {
            harness: quota_product_for_harness(harness, host_capabilities=host_caps)
            for agent in instruction_agents()
            for harness in agent.harnesses
        }
        extra_harnesses: set[str] = set()
        for cap in host_caps:
            if cap.startswith(CAP_AGY_ACP_PERMISSIONS_PREFIX):
                extra_harnesses.add(cap.removeprefix(CAP_AGY_ACP_PERMISSIONS_PREFIX))
        if isinstance(configured, dict):
            extra_harnesses.update(
                harness
                for harness in configured
                if isinstance(harness, str) and harness.startswith("acp:")
            )
        for harness in sorted(extra_harnesses):
            if harness.startswith("acp:"):
                products[harness] = quota_product_for_harness(harness, host_capabilities=host_caps)
        # cxrouter links are admitted against the pool of the relay's live route;
        # the configured pool is only the fallback, so the editor shows both.
        route_pools = settings.codex_route_pools
        groups = context.provider_groups
        live = codex_relay_route(request.app, owner, host_id)
        live_pool = route_pools.get(live.route) if live is not None else None
        fallback_pool = route_pools.get("cxrouter")
        return {
            "codex_route": {
                "route": live.route if live is not None else None,
                "at": live.at if live is not None else None,
                "pool": canonical_pool(live_pool, groups) if live_pool is not None else None,
                "fallback_pool": canonical_pool(fallback_pool, groups)
                if fallback_pool is not None
                else None,
            },
            "products": products,
            "meters": [reading.model_dump(mode="json") for reading in readings.values()],
            "running": dict(running),
            "floors": {
                pool: {
                    **asdict(entry),
                    "active": floor_off_active(entry, readings.get(pool), time.time()),
                }
                for pool, entry in floors.items()
            },
        }

    @router.get("/me/session-choice/floor")
    async def read_floors(request: Request) -> dict[str, Any]:
        from dataclasses import asdict

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        entries = await asyncio.to_thread(preferences().choice_floor_off, owner)
        return {pool: asdict(entry) for pool, entry in entries.items()}

    @router.post("/me/session-choice/floor", dependencies=[Depends(require_json_content_type)])
    async def change_floor(request: Request, body: QuotaFloorChange) -> dict[str, Any]:
        from omnigent.server.agent_quota import QuotaContext
        from omnigent.server.session_choice import FloorOff

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        entry = None
        if body.off:
            if body.keep:
                entry = FloorOff(until="manual")
            else:
                readings = await asyncio.to_thread(
                    request.app.state.agent_quota_service.pool_readings, QuotaContext(owner, None)
                )
                reading = readings.get(body.tile)
                windows = (
                    {
                        window.id: (window.resets_at, 100 - window.remaining_pct)
                        for window in reading.windows
                        if window.resets_at is not None
                        and window.remaining_pct is not None
                        and not window.past_reset
                    }
                    if reading and reading.freshness == "fresh"
                    else {}
                )
                if not windows:
                    raise HTTPException(409, "No fresh reading: there is no reset to wait for.")
                entry = FloorOff(windows=windows)
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        try:
            await asyncio.to_thread(
                preferences().set_choice_floor_off,
                owner,
                body.tile,
                entry,
                create_if_missing=not accounts_mode,
            )
        except UserPreferencesUserNotFoundError as exc:
            raise HTTPException(401, "Account no longer exists") from exc
        if body.off:
            availability = getattr(request.app.state, "dispatch_availability", None)
            if availability is not None:
                from omnigent.db.db_models import current_workspace_id

                availability.notify_owner_recovery(
                    request.app,
                    current_workspace_id(),
                    owner,
                    pools=(body.tile,),
                    reason="floor_changed",
                )
        return await read_floors(request)

    @router.post("/me/session-choice/preview")
    async def preview(request: Request, body: ChoicePreview) -> dict[str, Any]:
        from omnigent.server.session_choice_preview import (
            candidate_preview,
            read_preview_settings,
        )
        from omnigent.server.session_choice_runtime import (
            authorize_agents,
            context_request,
            inputs,
            limit_receipt,
        )
        from omnigent.server.session_collab import collab_owner_for

        owner = await owned_host(request, body.host_id)
        try:
            settings, saved = await asyncio.to_thread(
                read_preview_settings,
                preferences(),
                owner,
                draft=body.settings,
            )
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        metadata = {
            "savedRevision": saved.revision,
            "draftFingerprint": choice_revision(body.settings)
            if body.settings is not None
            else None,
        }
        if body.conversion:
            from omnigent.server.session_choice_conversion import conversion_preview

            metadata["legacyConversion"] = await asyncio.to_thread(
                conversion_preview,
                request.app,
                owner,
                settings,
            )
            metadata["legacyConversion"]["sourceRevision"] = saved.revision
        caller = (
            await asyncio.to_thread(
                request.app.state.conversation_store.get_conversation, body.caller_id
            )
            if body.caller_id
            else None
        )
        if body.caller_id and (
            caller is None
            or await asyncio.to_thread(
                collab_owner_for,
                caller,
                request.app.state.conversation_store,
                request.app.state.permission_store,
            )
            != owner
        ):
            raise HTTPException(404, "Session not found")
        if body.mode == "candidate":
            assert body.candidate is not None
            return {
                **await candidate_preview(
                    request.app,
                    owner,
                    body.host_id,
                    settings,
                    body.candidate.agent_id,
                    body.candidate.model,
                    caller=caller,
                    work_type=body.work_type,
                    include_running=body.include_running,
                ),
                **metadata,
            }
        if not active_on(settings, body.host_id):
            return {"enabled": False, "mode": "selection", **metadata}
        choice_request = await context_request(
            request.app,
            owner,
            body.host_id,
            settings,
            caller,
            preview=True,
            load_controls=True,
            pin=body.pin,
            exclude=tuple(body.exclude),
            differ_from=body.differ_from,
        )
        now = time.time()
        choice_request = await authorize_agents(request.app, choice_request)
        readings, running, floors = await asyncio.to_thread(
            inputs, request.app, settings, choice_request, now
        )
        locks = revalidate_drain_locks(
            settings, saved.locks.values(), saved.revision, project=True
        )
        choice = (
            state_for(request.app)
            .select(
                settings,
                body.work_type,
                choice_request,
                readings,
                running,
                floors,
                now=now,
                drain_locks=locks,
                settings_revision=saved.revision,
            )
            .choice
        )
        result: dict[str, Any] = {**choice.payload(), "mode": "selection", **metadata}
        if choice.link is not None:
            result.update(
                await asyncio.to_thread(
                    limit_receipt,
                    request.app,
                    settings,
                    saved.revision,
                    choice.link,
                    choice_request,
                    running,
                    now,
                    include_running=body.include_running,
                    pool_override=choice.pool,
                    raw_pool_override=choice.raw_pool,
                )
            )
        if not body.include_running:
            for skipped in result["skipped"]:
                skipped.pop("running", None)
        return result

    @router.get("/me/session-choice/preview")
    async def preview_query(
        request: Request, host_id: str, work_type: str | None = None
    ) -> dict[str, Any]:
        return await preview(request, ChoicePreview(host_id=host_id, work_type=work_type))

    @router.get("/me/session-choice/notice")
    async def notice(
        request: Request, host_id: str, agent_id: str, model: str | None = None
    ) -> dict[str, Any]:
        from omnigent.entities import Conversation
        from omnigent.server.session_choice import (
            Link,
            WorkType,
            _pool_limits_for,
            evaluate_candidate_limits,
            pool_limits,
            pool_of_session,
            resolve_work_type,
            resolved_link,
        )
        from omnigent.server.session_choice_preview import read_preview_settings
        from omnigent.server.session_choice_runtime import context_request, inputs

        owner = await owned_host(request, host_id)
        settings, saved = await asyncio.to_thread(read_preview_settings, preferences(), owner)
        if settings.schema_version == 2:
            from omnigent.server.session_choice_preview import candidate_preview

            result = await candidate_preview(
                request.app, owner, host_id, settings, agent_id, model
            )
            line = next(
                (
                    line
                    for state in ("stop", "exhausted", "warn")
                    for line in result["lines"]
                    if line["state"] == state
                ),
                None,
            )
            check_message = result["check"].get("message")
            return {
                "notice": check_message
                or (
                    f"{line['window'] or 'Quota'}: {line['state']} "
                    f"({line['remaining_pct']}% left)."
                    if line
                    else None
                ),
                "pool": result["check"].get("pool") or result["legacyChecks"]["pool"],
                "clears_at": result["check"].get("clearsAt"),
                "effectiveLimits": result["effectiveLimits"],
                "legacyChecks": result["legacyChecks"],
                "lines": result["lines"],
                "check": result["check"],
                "savedRevision": saved.revision,
            }
        if not active_on(settings, host_id):
            return {"notice": None}
        context = await context_request(
            request.app,
            owner,
            host_id,
            settings,
            None,
            preview=True,
            load_controls=True,
            additional_agents=(agent_id,),
        )
        resolved = (
            resolved_link(settings, Link(agent=agent_id, model=model), context)
            if model is not None
            else Link(agent=agent_id, model=None)
        )
        session = Conversation(
            id="",
            created_at=0,
            updated_at=0,
            root_conversation_id="",
            agent_id=agent_id,
            model_override=resolved.model,
        )
        pool = await asyncio.to_thread(
            pool_of_session,
            session,
            settings,
            product=context.products.get(agent_id),
            products=context.products,
            groups=context.provider_groups,
        )
        if pool is None:
            return {"notice": None}
        now = time.time()
        readings, _, floors = await asyncio.to_thread(inputs, request.app, settings, context, now)
        work, _ = (
            resolve_work_type(settings, None)
            if settings.work_types
            else (WorkType(id="work", label="Work"), ())
        )
        _, pool, raw_pool, lines = evaluate_candidate_limits(
            settings,
            work,
            Link(agent=agent_id, model=resolved.model, meter=pool),
            context,
            readings,
            {},
            floors,
            now,
            check_running=False,
        )
        reading = readings.get(pool)
        limits, line = (
            lines[0]
            if lines
            else (
                _pool_limits_for(
                    settings,
                    Link(agent=agent_id, model=model, meter=pool),
                    context.products.get(agent_id),
                    context.provider_groups,
                    pool=pool,
                    raw_pool=raw_pool,
                ),
                None,
            )
        )
        if reading is None or reading.freshness != "fresh":
            return {"notice": None}
        if limits is None:
            limits = pool_limits(
                settings,
                Link(agent=agent_id, model=model, meter=pool),
                context.products.get(agent_id),
                context.provider_groups,
            )
        reserve = limits.reserve if limits else None
        window = next(
            (
                w
                for w in reading.windows
                if w.id == (reserve.window if reserve else reading.deciding_window)
            ),
            None,
        )
        if reserve:
            if line is None:
                line = tile_line(limits or TileLimits(), reading, floors.get(pool), now)
            if line.state not in {"warn", "stop", "exhausted"}:
                return {"notice": None}
        elif reading.state != "low":
            return {"notice": None}
        elif window is None:
            window = next(
                (w for w in reading.windows if not w.past_reset and w.remaining_pct is not None),
                None,
            )
        if window is None or window.past_reset or window.remaining_pct is None:
            return {"notice": None}
        mode = (
            " Use up."
            if pool in floors and floors[pool].until == "manual"
            else " Floor off until reset."
            if pool in floors and floor_off_active(floors[pool], reading, now)
            else ""
        )
        reset = (
            f", resets in {round(max(0, window.resets_at - now) / 86400, 1):g}d"
            if window.resets_at is not None
            else ""
        )
        return {
            "notice": (
                f"{reading.display_name} {window.label or window.id}: "
                f"{window.remaining_pct:g}% left{reset}.{mode}"
            ),
            "pool": pool,
            "remaining_pct": window.remaining_pct,
            "resets_at": window.resets_at,
            "window": window.id,
        }

    @router.get("/me/session-choice")
    async def read(
        request: Request,
        target_host: str | None = None,
        project: str | None = None,
        profile: str | None = None,
        caller_id: str | None = None,
        summary_only: bool = False,
    ) -> dict[str, Any]:
        for key, value in (
            ("target_host", target_host),
            ("project", project),
            ("profile", profile),
        ):
            if value is not None and not value.strip():
                raise HTTPException(422, f"{key} must be non-empty")
        auth_user = require_user(request, auth_provider)
        owner = auth_user or RESERVED_USER_LOCAL
        if target_host is None and project is None and profile is None:
            result = await asyncio.to_thread(
                preferences().session_choice, owner, include_runtime=True
            )
            # A pool a failure cooled is this owner's live state, not part of
            # the saved document: it clears itself when the selector prunes it.
            state = peek_state_for(request.app)
            now = time.time()
            cooldowns = state.cooldowns_for(owner, now) if state is not None else {}
            return {
                **result,
                "cooldowns": cooldowns,
                "poolAdmission": state.pool_admission.payload(owner, now) if state else [],
                "capabilities": {
                    "documentVersions": [1, 2],
                    "limitRules": True,
                    "effectiveLimits": True,
                },
            }
        from omnigent.server.session_choice_preview import scoped_choice_diagnostics

        return await scoped_choice_diagnostics(
            request.app,
            owner,
            preferences(),
            user_id=auth_user,
            target_host=target_host.strip() if target_host is not None else None,
            project=project.strip() if project is not None else None,
            profile=profile.strip() if profile is not None else None,
            caller_id=caller_id.strip() if caller_id and caller_id.strip() else None,
            enforce_host_owner=auth_provider is not None,
            summary_only=summary_only,
        )

    @router.put("/me/session-choice", dependencies=[Depends(require_json_content_type)])
    async def update(request: Request) -> dict[str, Any]:
        from omnigent.server.session_choice_conversion import require_conversion_plan

        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        accounts_mode = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )
        payload = await read_preference_payload(request, _SESSION_CHOICE_HTTP_MAX_BYTES)
        try:
            body = SessionChoiceUpdate.model_validate_json(payload)
            parsed: SessionChoice | None = None
            if body.settings is not None:
                from omnigent.server.session_choice_preview import validate_known_windows

                try:
                    validate_session_choice_size(
                        body.settings, max_bytes=SESSION_CHOICE_MAX_BYTES * 2
                    )
                    parsed = parse_session_choice(body.settings)
                    validate_session_choice_size(choice_document(parsed))
                except ValueError as exc:
                    raise UserPreferencesValidationError(str(exc)) from exc
                await validate_known_windows(request.app, owner, parsed)
            async with request.app.state.child_cap_locks.hold(f"owner:{owner}"):
                if parsed is not None:
                    from omnigent.server.session_choice_preview import validate_link_efforts

                    current = await asyncio.to_thread(preferences().session_choice, owner)
                    if current["revision"] != body.expected_revision:
                        raise ChoiceRevisionConflict(
                            "Session routing changed. Read it again before saving."
                        )
                    raw_previous = current.get("settings")
                    previous_version = (
                        raw_previous.get("schemaVersion", 1)
                        if isinstance(raw_previous, dict)
                        else 1
                    )
                    if (type(previous_version) is int and previous_version not in (1, 2)) or (
                        previous_version != 1 and parsed.schema_version == 1
                    ):
                        raise ChoiceRevisionConflict(
                            "Session routing version conflict. "
                            "Reload a compatible settings editor."
                        )
                    stored_doc: SessionChoice | None = None
                    if raw_previous is not None:
                        with suppress(ValidationError, ValueError):
                            stored_doc = parse_session_choice(raw_previous)
                    await validate_link_efforts(request.app, owner, parsed, stored=stored_doc)
                result = await asyncio.to_thread(
                    preferences().replace_session_choice,
                    owner,
                    body.settings,
                    body.expected_revision,
                    create_if_missing=not accounts_mode,
                    conversion_proof=body.conversion_proof,
                    conversion_plan=conversion_plan
                    or (lambda user, stored: require_conversion_plan(request.app, user, stored)),
                )
                state_for(request.app).saved(
                    owner,
                    parse_session_choice(result["settings"])
                    if result["settings"]
                    else SessionChoice(),
                )
                from omnigent.db.db_models import current_workspace_id

                ws = current_workspace_id()
                if (load_queue := getattr(request.app.state, "host_load_queue", None)) is not None:
                    load_queue.notify_owner_pool(request.app, ws, owner, reason="settings_saved")
                if (
                    availability := getattr(request.app.state, "dispatch_availability", None)
                ) is not None:
                    availability.notify_owner_recovery(
                        request.app, ws, owner, reason="settings_saved"
                    )
            return result
        except ChoiceRevisionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValidationError, UserPreferencesValidationError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except UserPreferencesUserNotFoundError as exc:
            raise HTTPException(401, "Account no longer exists") from exc

    return router
