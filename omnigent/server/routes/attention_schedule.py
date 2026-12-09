"""Attention schedule hub REST endpoints: unified schedule listing and reminder CRUD."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import JSONResponse

from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.attention.digests import render_digest
from omnigent.server.attention.hub import MAX_DELIVERY_TEXT_LEN, AttentionHub, validate_target
from omnigent.server.attention.merge import merge_scheduled_tasks, suggest_merges
from omnigent.server.attention.reminders import (
    MAX_CONFIRM_MINUTES,
    MAX_RECEIPT_NOTE_LEN,
    MAX_SNOOZE_MINUTES,
    MIN_CONFIRM_MINUTES,
    MIN_SNOOZE_MINUTES,
    ReminderStore,
    build_unified_schedule,
    find_merge_suggestions,
    validate_reminder_target,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.task_attention import (
    Actor,
    _project,
    _session,
    get_attention_actor,
    personal_settings,
)
from omnigent.server.task_board.models import ReportError
from omnigent.server.task_board.settings import DigestSettings


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReminderCreateBody(_Body):
    target: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=MAX_DELIVERY_TEXT_LEN)
    when: dict[str, Any]
    ref: str | None = Field(default=None, max_length=320)
    action: (
        Literal["review_close", "continue_next", "answer_question", "check_checklist", "custom"]
        | None
    ) = None
    channel: Literal["session_queue", "inbox", "daily_digest"] | None = None
    confirm_after_minutes: int | None = Field(
        default=None, ge=MIN_CONFIRM_MINUTES, le=MAX_CONFIRM_MINUTES
    )


class ReminderPatchBody(_Body):
    target: str | None = Field(default=None, min_length=1, max_length=160)
    text: str | None = Field(default=None, min_length=1, max_length=MAX_DELIVERY_TEXT_LEN)
    when: dict[str, Any] | None = None
    ref: str | None = Field(default=None, max_length=320)
    action: (
        Literal["review_close", "continue_next", "answer_question", "check_checklist", "custom"]
        | None
    ) = None
    channel: Literal["session_queue", "inbox", "daily_digest"] | None = None
    confirm_after_minutes: int | None = Field(
        default=None, ge=MIN_CONFIRM_MINUTES, le=MAX_CONFIRM_MINUTES
    )
    active: bool | None = None


class ReminderReceiptBody(_Body):
    delivery_id: str | None = Field(default=None, min_length=1, max_length=64)
    reminder_id: str | None = Field(default=None, min_length=1, max_length=64)
    status: Literal["seen", "done", "snoozed"]
    note: str | None = Field(default=None, max_length=MAX_RECEIPT_NOTE_LEN)
    snooze_minutes: int | None = Field(default=None, ge=MIN_SNOOZE_MINUTES, le=MAX_SNOOZE_MINUTES)
    snooze_until: float | str | None = None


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
    allow_coordinator: bool = False,
) -> tuple[str, Conversation | None]:
    if allow_coordinator:
        validate_reminder_target(target)
    else:
        validate_target(target)
    if target == "user":
        return target, None
    if target.startswith("coordinator:"):
        raw_pid = target.removeprefix("coordinator:")
        project = _project(request, owner, raw_pid, auth_provider)
        return f"coordinator:{project.id}", None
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
        include_history: bool = Query(default=False),
        include_inactive: bool = Query(default=False),
        history_offset: int = Query(default=0, ge=0, le=10000),
    ) -> JSONResponse:
        owner = owner_of(request)

        def read() -> dict[str, Any]:
            resolved_target: str | None = None
            conv: Conversation | None = None
            if target is not None:
                resolved_target, conv = _resolve_target(
                    request,
                    owner,
                    target,
                    auth_provider,
                    require_live=False,
                    allow_coordinator=True,
                )
            settings = personal_settings(request, owner)
            rem_rows = reminders.list(
                owner, target=resolved_target, include_inactive=include_inactive
            )
            deliv_states = (
                {"pending", "leased", "delivered", "expired", "failed", "cancelled"}
                if include_history
                else {"pending", "leased", "expired", "failed"}
            )
            page_limit = 200
            deliv_rows = hub.list_deliveries(
                owner,
                target=resolved_target,
                states=deliv_states,
                limit=page_limit + 1 if include_history else page_limit,
                offset=history_offset if include_history else 0,
                newest_first=include_history,
            )
            has_more_history = include_history and len(deliv_rows) > page_limit
            if has_more_history:
                deliv_rows = deliv_rows[:page_limit]
            receipt_refs: list[str] = []
            for deliv in deliv_rows:
                if deliv.state != "delivered":
                    continue
                if deliv.ref:
                    receipt_refs.append(deliv.ref)
                if deliv.reminder_id:
                    receipt_refs.append(f"reminder:{deliv.reminder_id}")
                receipt_refs.append(f"delivery:{deliv.id}")
            receipt_events = (
                reminders.list_receipts_for_refs(owner, receipt_refs) if receipt_refs else {}
            )
            unconfirmed = reminders.list_unconfirmed_deliveries(owner)
            if resolved_target is not None and resolved_target != "user":
                unconfirmed = [u for u in unconfirmed if u.get("target") == resolved_target]
            scheduled_tasks = _list_continue_scheduled_tasks(request, owner, auth_provider)
            payload = build_unified_schedule(
                reminders=rem_rows,
                deliveries=deliv_rows,
                scheduled_tasks=scheduled_tasks,
                conversation=conv,
                target=resolved_target,
                receipt_events=receipt_events,
                unconfirmed_deliveries=unconfirmed,
            )
            payload["window_minutes"] = settings.window_minutes
            if include_history:
                payload["has_more_history"] = has_more_history
            return payload

        payload = await asyncio.to_thread(read)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/me/schedule/reminders")
    async def create_reminder(request: Request, body: ReminderCreateBody) -> JSONResponse:
        owner, actor = await mutation(request)

        def write() -> dict[str, Any]:
            resolved_target, conv = _resolve_target(
                request,
                owner,
                body.target,
                auth_provider,
                require_live=True,
                allow_coordinator=True,
            )
            created = reminders.create(
                owner,
                actor.id,
                target=resolved_target,
                text=body.text,
                when=body.when,
                ref=body.ref,
                action=body.action,
                channel=body.channel,
                confirm_after_minutes=body.confirm_after_minutes,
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
                    request,
                    owner,
                    fields["target"],
                    auth_provider,
                    require_live=True,
                    allow_coordinator=True,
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
            if "action" in fields:
                if fields["action"] is None:
                    raise ReportError("bad_value", "action", "action cannot be null")
                kwargs["action"] = fields["action"]
            if "channel" in fields:
                if fields["channel"] is None:
                    raise ReportError("bad_value", "channel", "channel cannot be null")
                kwargs["channel"] = fields["channel"]
            if "confirm_after_minutes" in fields:
                kwargs["confirm_after_minutes"] = fields["confirm_after_minutes"]
            if "active" in fields:
                if fields["active"] is None:
                    raise ReportError("bad_value", "active", "active cannot be null")
                kwargs["active"] = fields["active"]
            updated = reminders.update(owner, id, **kwargs)
            return {"reminder": updated.to_dict()}

        payload = await asyncio.to_thread(write)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/me/schedule/reminders/receipt")
    async def record_reminder_receipt(request: Request, body: ReminderReceiptBody) -> JSONResponse:
        owner, actor = await mutation(request)

        def write() -> dict[str, Any]:
            settings = personal_settings(request, owner)
            receipt = reminders.record_receipt(
                owner,
                actor.id,
                status=body.status,
                delivery_id=body.delivery_id,
                reminder_id=body.reminder_id,
                note=body.note,
                snooze_minutes=body.snooze_minutes,
                snooze_until=body.snooze_until,
                conversation_store=getattr(request.app.state, "conversation_store", None),
                permission_store=getattr(request.app.state, "permission_store", None),
                project_store=getattr(request.app.state, "project_store", None),
                window_minutes=settings.window_minutes,
            )
            return {"receipt": receipt}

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


class DigestPreviewBody(_Body):
    digest: dict[str, Any] | None = None


def add_attention_digest_routes(
    router: APIRouter,
    auth_provider: AuthProvider | None,
) -> None:
    def owner_of(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    @router.post("/me/digests/preview")
    async def preview_digest(
        request: Request,
        id: str | None = Query(default=None, min_length=1, max_length=128),
        body: DigestPreviewBody | None = None,
    ) -> JSONResponse:
        owner = owner_of(request)
        require_trusted_origin(request)
        # Validate agent session origin when called from a runner; read-only so children allowed.
        await asyncio.to_thread(
            get_attention_actor, request, owner, auth_provider, root_only=False
        )

        def render() -> dict[str, Any]:
            board = getattr(request.app.state, "task_board_store", None)
            if board is None:
                raise ReportError("not_found", "digests", "Task board is disabled", status=404)
            settings = personal_settings(request, owner)
            saved_by_id = {d.id: d for d in settings.digests}
            draft_raw = body.digest if body is not None else None
            if draft_raw is not None:
                merged_draft = dict(draft_raw)
                if id is not None and "id" not in merged_draft:
                    merged_draft["id"] = id
                prior = (
                    saved_by_id.get(str(merged_draft["id"]))
                    if isinstance(merged_draft.get("id"), str)
                    else None
                )
                try:
                    digest = DigestSettings.model_validate(merged_draft)
                except ValidationError as exc:
                    raise ReportError("bad_value", "digest", str(exc)) from None
                if prior is not None and "last_run_at" not in merged_draft:
                    digest.last_run_at = prior.last_run_at
                if prior is not None and "partial_cutoffs" not in merged_draft:
                    digest.partial_cutoffs = dict(prior.partial_cutoffs)
            elif id is not None:
                found = saved_by_id.get(id)
                if found is None:
                    raise ReportError("not_found", "id", "Digest not found", status=404)
                try:
                    digest = DigestSettings.model_validate(found.model_dump())
                except ValidationError as exc:
                    raise ReportError("bad_value", "digest", str(exc)) from None
            else:
                raise ReportError("bad_value", "id", "Provide a digest id or digest definition")
            rendered = render_digest(
                owner,
                digest,
                task_board_store=board,
                conversation_store=getattr(request.app.state, "conversation_store", None),
                permission_store=getattr(request.app.state, "permission_store", None),
                project_store=getattr(request.app.state, "project_store", None),
                hub=getattr(request.app.state, "attention_hub", None),
            )
            return rendered.to_dict()

        payload = await asyncio.to_thread(render)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
