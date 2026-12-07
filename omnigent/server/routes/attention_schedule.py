"""Attention schedule hub REST endpoints: unified schedule listing and reminder CRUD."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.attention.hub import MAX_DELIVERY_TEXT_LEN, AttentionHub, validate_target
from omnigent.server.attention.merge import merge_scheduled_tasks, suggest_merges
from omnigent.server.attention.reminders import (
    ReminderStore,
    build_unified_schedule,
    find_merge_suggestions,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.task_attention import (
    Actor,
    _session,
    get_attention_actor,
    personal_settings,
)
from omnigent.server.task_board.models import ReportError


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReminderCreateBody(_Body):
    target: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=MAX_DELIVERY_TEXT_LEN)
    when: dict[str, Any]
    ref: str | None = Field(default=None, max_length=320)


class ReminderPatchBody(_Body):
    target: str | None = Field(default=None, min_length=1, max_length=160)
    text: str | None = Field(default=None, min_length=1, max_length=MAX_DELIVERY_TEXT_LEN)
    when: dict[str, Any] | None = None
    ref: str | None = Field(default=None, max_length=320)
    active: bool | None = None


class ScheduleSuggestBody(_Body):
    target: str | None = Field(default=None, min_length=1, max_length=160)


class ScheduleMergeBody(_Body):
    ids: list[str] = Field(min_length=1, max_length=50)


def _resolve_target(
    request: Request,
    owner: str,
    target: str,
    auth_provider: AuthProvider | None,
    *,
    require_live: bool,
) -> tuple[str, Conversation | None]:
    validate_target(target)
    if target == "user":
        return target, None
    raw_sid = target.removeprefix("session:")
    conv = _session(request, owner, raw_sid, auth_provider)
    if conv is None:
        raise ReportError("not_found", "target", "Session not found", status=404)
    if require_live and conv.archived:
        raise ReportError("bad_value", "target", "Choose a live owned session")
    return f"session:{conv.id}", conv


def _list_continue_scheduled_tasks(
    request: Request,
    owner: str,
    auth_provider: AuthProvider | None,
) -> list[ScheduledTask]:
    task_store = getattr(request.app.state, "scheduled_task_store", None)
    if task_store is None:
        return []
    owner_filter = owner if auth_provider is not None else None
    try:
        return list(
            task_store.list(
                owner_user_id=owner_filter,
                kinds={"reminder", "timer", "automation"},
            )
        )
    except Exception:  # noqa: BLE001
        return []


def add_attention_schedule_routes(
    router: APIRouter,
    hub: AttentionHub,
    reminders: ReminderStore,
    auth_provider: AuthProvider | None,
) -> None:
    def owner_of(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    async def mutation(request: Request) -> tuple[str, Actor]:
        owner = owner_of(request)
        require_trusted_origin(request)
        return owner, await asyncio.to_thread(get_attention_actor, request, owner, auth_provider)

    @router.get("/me/schedule")
    async def list_schedule(
        request: Request,
        target: str | None = Query(default=None, max_length=160),
    ) -> JSONResponse:
        owner = owner_of(request)

        def read() -> dict[str, Any]:
            resolved_target: str | None = None
            conv: Conversation | None = None
            if target is not None:
                resolved_target, conv = _resolve_target(
                    request, owner, target, auth_provider, require_live=False
                )
            rem_rows = reminders.list(owner, target=resolved_target)
            deliv_rows = hub.list_deliveries(
                owner,
                target=resolved_target,
                states={"pending", "leased", "expired", "failed"},
            )
            scheduled_tasks = _list_continue_scheduled_tasks(request, owner, auth_provider)
            return build_unified_schedule(
                reminders=rem_rows,
                deliveries=deliv_rows,
                scheduled_tasks=scheduled_tasks,
                conversation=conv,
                target=resolved_target,
            )

        payload = await asyncio.to_thread(read)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/me/schedule/reminders")
    async def create_reminder(request: Request, body: ReminderCreateBody) -> JSONResponse:
        owner, actor = await mutation(request)

        def write() -> dict[str, Any]:
            resolved_target, conv = _resolve_target(
                request, owner, body.target, auth_provider, require_live=True
            )
            created = reminders.create(
                owner,
                actor.id,
                target=resolved_target,
                text=body.text,
                when=body.when,
                ref=body.ref,
            )
            settings = personal_settings(request, owner)
            unified = build_unified_schedule(
                reminders=reminders.list(owner, target=resolved_target),
                deliveries=[],
                scheduled_tasks=_list_continue_scheduled_tasks(request, owner, auth_provider),
                conversation=conv,
                target=resolved_target,
            )
            suggestions = find_merge_suggestions(
                created, unified["items"], window_minutes=settings.window_minutes
            )
            return {"reminder": created.to_dict(), "merge_suggestions": suggestions}

        payload = await asyncio.to_thread(write)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.patch("/me/schedule/reminders")
    async def patch_reminder(
        request: Request,
        body: ReminderPatchBody,
        id: str = Query(min_length=1, max_length=64),
    ) -> JSONResponse:
        owner, _actor = await mutation(request)
        fields = body.model_dump(exclude_unset=True)

        def write() -> dict[str, Any]:
            kwargs: dict[str, Any] = {}
            if "target" in fields:
                if fields["target"] is None:
                    raise ReportError("bad_value", "target", "target cannot be null")
                resolved_target, _ = _resolve_target(
                    request, owner, fields["target"], auth_provider, require_live=True
                )
                kwargs["target"] = resolved_target
            if "text" in fields:
                if fields["text"] is None:
                    raise ReportError("bad_value", "text", "text cannot be null")
                kwargs["text"] = fields["text"]
            if "ref" in fields:
                kwargs["ref"] = fields["ref"]
            if "when" in fields:
                if fields["when"] is None:
                    raise ReportError("bad_value", "when", "when cannot be null")
                kwargs["when"] = fields["when"]
            if "active" in fields:
                if fields["active"] is None:
                    raise ReportError("bad_value", "active", "active cannot be null")
                kwargs["active"] = fields["active"]
            updated = reminders.update(owner, id, **kwargs)
            return {"reminder": updated.to_dict()}

        payload = await asyncio.to_thread(write)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.delete("/me/schedule/reminders")
    async def delete_reminder(
        request: Request,
        id: str = Query(min_length=1, max_length=64),
    ) -> JSONResponse:
        owner, _actor = await mutation(request)
        cancelled = await asyncio.to_thread(reminders.cancel, owner, id)
        return JSONResponse(
            {"reminder": cancelled.to_dict()}, headers={"Cache-Control": "no-store"}
        )

    @router.post("/me/schedule/suggest")
    async def suggest_schedule_merges(
        request: Request,
        body: ScheduleSuggestBody | None = None,
    ) -> JSONResponse:
        owner = owner_of(request)
        require_trusted_origin(request)
        target_arg = body.target if body is not None else None

        def read() -> dict[str, Any]:
            resolved_target: str | None = None
            conv: Conversation | None = None
            if target_arg is not None:
                resolved_target, conv = _resolve_target(
                    request, owner, target_arg, auth_provider, require_live=False
                )
            rem_rows = reminders.list(owner, target=resolved_target)
            deliv_rows = hub.list_deliveries(
                owner,
                target=resolved_target,
                states={"pending", "leased"},
            )
            scheduled_tasks = _list_continue_scheduled_tasks(request, owner, auth_provider)
            unified = build_unified_schedule(
                reminders=rem_rows,
                deliveries=deliv_rows,
                scheduled_tasks=scheduled_tasks,
                conversation=conv,
                target=resolved_target,
            )
            settings = personal_settings(request, owner)
            return suggest_merges(
                unified["items"],
                target=resolved_target,
                window_minutes=settings.window_minutes,
            )

        payload = await asyncio.to_thread(read)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/me/schedule/merge")
    async def merge_schedule_items(request: Request, body: ScheduleMergeBody) -> JSONResponse:
        owner = owner_of(request)
        require_trusted_origin(request)
        actor = await asyncio.to_thread(
            get_attention_actor, request, owner, auth_provider, root_only=True
        )

        def write() -> dict[str, Any]:
            settings = personal_settings(request, owner)
            task_store = getattr(request.app.state, "scheduled_task_store", None)
            return merge_scheduled_tasks(
                owner,
                actor.id,
                body.ids,
                reminders=reminders,
                scheduled_task_store=task_store,
                session_lookup=lambda sid: _session(request, owner, sid, auth_provider),
                check_task_owner=auth_provider is not None,
                window_minutes=settings.window_minutes,
            )

        payload = await asyncio.to_thread(write)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
