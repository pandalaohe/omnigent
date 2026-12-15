"""Native task and attention endpoints, scoped to the authenticated owner."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from omnigent.db.db_models import current_workspace_id, normalize_uuid
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import is_session_owner, require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.task_board.models import NATIVE_SOURCE, SOURCE_ID_RE, ReportError
from omnigent.server.task_board.organizer import (
    list_organizer_agent_options,
    resolve_organizer_target,
    run_organizer_batch,
)
from omnigent.server.task_board.references import BareUid, ItemRef, parse_ref
from omnigent.server.task_board.settings import (
    DEFAULT_ORGANIZER_INJECTIONS,
    DEFAULT_ORGANIZER_PROMPT,
    OrganizerCadence,
    OrganizerProjectCadence,
    ProjectAttentionSettings,
    StoredPersonalAttentionSettings,
    effective_organizer_cadence_seconds,
    merge_and_validate_organizer_settings,
    parse_organizer_settings,
    parse_stored_attention,
    read_user_organizer_settings,
)
from omnigent.server.user_preferences_store import (
    TASK_BOARD_ORGANIZER_NAMESPACE,
    UserPreferencesValidationError,
)
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.util.uuid import parse_uuid


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NativeFields(_Body):
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    progress: Literal["needs-action", "in-process"] | None = None
    keywords: dict[str, bool] | None = None
    relatedTo: dict[str, Any] | None = None
    links: dict[str, Any] | None = None
    start: str | None = None
    due: str | None = None
    timeZone: str | None = None
    project: str | None = Field(default=None, max_length=64)
    key: str | None = Field(default=None, max_length=64)
    series: str | None = Field(default=None, max_length=64)
    group: dict[str, Any] | None = None
    owner: str | None = None
    waiting: dict[str, Any] | None = None
    shelved: bool | None = None
    ask_id: str | None = Field(default=None, max_length=128)
    shelved_at: str | None = Field(default=None, max_length=64)
    ask: dict[str, Any] | None = Field(default=None, alias="omnigent.ai:ask")


class NativePatch(NativeFields):
    expected_sequence: int | None = Field(default=None, ge=0)


class NativeSeriesRename(_Body):
    project: str | None = Field(default=None, max_length=64)
    series_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=64)


class CommentBody(_Body):
    text: str = Field(min_length=1, max_length=2000)


class CloseBody(_Body):
    disposition: Literal["done", "cancelled", "duplicate"]
    reason: str | None = Field(default=None, max_length=2000)
    offer_acceptance: bool = False
    delivery_summary: str | None = Field(default=None, max_length=500)
    delivery_ref: str | None = Field(default=None, max_length=255)


class AskCreateBody(_Body):
    project: str = Field(default="", max_length=72)
    title: str = Field(min_length=1, max_length=500)
    quote: str | None = Field(default=None, max_length=2000)
    origin_session_id: str | None = Field(default=None, max_length=128)
    origin_message_id: str | None = Field(default=None, max_length=128)
    origin_url: str | None = Field(default=None, max_length=500)
    origin_span: str | None = Field(default=None, max_length=64)
    reopened_from_ask_id: str | None = Field(default=None, max_length=128)


class AskLinkBody(_Body):
    ref: str | None = Field(default=None, max_length=320)
    source_id: str | None = Field(default=None, max_length=64)
    uid: str | None = Field(default=None, max_length=255)
    action: Literal["confirm", "reject", "unlink"]


class AskConfirmGroupBody(_Body):
    project: str = Field(default="", max_length=72)
    title: str | None = Field(default=None, max_length=500)
    item_refs: list[str] = Field(min_length=1, max_length=200)
    ask_id: str | None = Field(default=None, max_length=128)


class AskShelveBody(_Body):
    shelved: bool


class AskReopenBody(_Body):
    title: str | None = Field(default=None, max_length=500)


class OfferCreateBody(_Body):
    ask_id: str | None = Field(default=None, max_length=128)
    ref: str | None = Field(default=None, max_length=320)
    source_id: str = Field(default=NATIVE_SOURCE, max_length=64)
    uid: str | None = Field(default=None, max_length=255)
    project: str | None = Field(default=None, max_length=72)
    delivery_summary: str | None = Field(default=None, max_length=500)
    delivery_ref: str | None = Field(default=None, max_length=255)
    offer_id: str | None = Field(default=None, max_length=128)


class OfferRespondBody(_Body):
    decision: Literal["accept", "reject"]
    feedback: str | None = Field(default=None, max_length=1000)
    source: str | None = Field(default=None, max_length=64)
    expected_rev: int | None = Field(default=None, ge=0)
    tz_offset_minutes: int = Field(default=0, ge=-1439, le=1439)


class OfferUndoBody(_Body):
    source: str | None = Field(default=None, max_length=64)
    expected_rev: int = Field(ge=0)


class OrganizerSettingsPatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["builtin", "custom"] | None = None
    agent_id: str | None = Field(default=None, max_length=128)
    connection: str | None = Field(default=None, max_length=48)
    model_row: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    cadence: OrganizerCadence | None = None
    project_cadences: dict[str, OrganizerProjectCadence] | None = None
    auto_accept_days: Literal[0, 3, 7] | None = None
    backfill_days: Literal[0, 7, 30] | None = None
    prompt: str | None = Field(default=None, max_length=4000)
    injections: str | None = Field(default=None, max_length=4000)
    timeout_seconds: int | None = Field(default=None, ge=10, le=300)


class OrganizerRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(default="", max_length=72)
    settings: OrganizerSettingsPatchBody | None = None


class AttentionPatch(_Body):
    star: Literal[-1, 0, 1] | None = None
    reason: str | None = Field(default=None, max_length=500)
    watch: bool | None = None
    watch_reason: Literal["created", "dispatched", "replied", "manual"] | None = None
    expected_by: float | None = None
    snooze_until: float | None = None
    snooze_on_activity: bool | None = None
    pinned_note: str | None = Field(default=None, max_length=2000)
    board_mark: Literal["shelved", "closed"] | None = None


class ChecklistAdd(_Body):
    text: str = Field(min_length=1, max_length=300)
    done: bool = False


class ChecklistTick(_Body):
    done: bool
    evidence: str | None = Field(default=None, max_length=500)


class CoordinatorAction(_Body):
    action: Literal["claim", "release"]
    session_id: str | None = Field(default=None, max_length=128)


@dataclass(frozen=True)
class Actor:
    id: str
    session: Conversation | None = None
    label: str | None = None

    def native_args(self) -> dict[str, Any]:
        return {"label": self.label, "host": self.session.host_id if self.session else None}


def get_attention_actor(
    request: Request, owner: str, auth_provider: AuthProvider | None, *, root_only: bool = False
) -> Actor:
    state = request.app.state
    if (
        ORCHESTRATION_SOURCE_HEADER in request.headers
        or RUNNER_TUNNEL_TOKEN_HEADER in request.headers
        or getattr(request.state, "auth_purpose", None) == "runner"
    ):
        conversation_store = state.conversation_store
        source_id = require_agent_origin(
            request,
            action="Attention changes",
            owner=owner,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=state.permission_store,
            required=True,
            private=True,
        )
        assert source_id is not None
        session = conversation_store.get_conversation(source_id)
        if session is None or session.archived:
            raise OmnigentError("Unknown source session", code=ErrorCode.FORBIDDEN)
        if root_only and session.parent_conversation_id is not None:
            raise OmnigentError(
                "Only root sessions may change attention settings", code=ErrorCode.FORBIDDEN
            )
        agent_store = getattr(state, "agent_store", None)
        agent = agent_store.get(session.agent_id) if agent_store and session.agent_id else None
        return Actor(f"session:{source_id}", session, agent.name if agent else None)
    key = getattr(request.state, "api_key_actor_id", None)
    return Actor(f"key:{key}" if key else f"user:{owner}")


def personal_settings(request: Request, owner: str) -> StoredPersonalAttentionSettings:
    store = getattr(request.app.state, "user_preferences_store", None)
    envelope = store.get(owner) if store is not None else None
    return parse_stored_attention((envelope or {}).get("settings", {}).get("attention", {}))


def _project(
    request: Request, owner: str, project_id: str, auth_provider: AuthProvider | None
) -> Project:
    store = getattr(request.app.state, "project_store", None)
    normalized = parse_uuid(project_id)
    if store is None or normalized is None:
        raise ReportError("not_found", "project", "Project not found", status=404)
    project = store.get(normalized, user_id=owner if auth_provider is not None else None)
    if project is None:
        raise ReportError("not_found", "project", "Project not found", status=404)
    return project


def _session(
    request: Request, owner: str, identifier: str, auth_provider: AuthProvider | None
) -> Conversation | None:
    store = getattr(request.app.state, "conversation_store", None)
    session_id = normalize_uuid(identifier)
    if store is None or session_id is None:
        return None
    session = store.get_conversation(session_id)
    if session is None or not is_session_owner(
        owner,
        session,
        auth_provider=auth_provider if owner != RESERVED_USER_LOCAL else None,
        permission_store=getattr(request.app.state, "permission_store", None),
    ):
        return None
    return session


def project_settings(
    request: Request, owner: str, project_id: str | None, auth_provider: AuthProvider | None
) -> ProjectAttentionSettings:
    if project_id:
        config = _project(request, owner, project_id, auth_provider).config or {}
        return ProjectAttentionSettings.model_validate(
            config.get("orchestration", {}).get("attention") or {}
        )
    return ProjectAttentionSettings()


def settings_notice(
    request: Request,
    owner: str,
    actor: Actor,
) -> Callable[[str, Session, dict[str, Any], dict[str, Any]], None] | None:
    if actor.session is None:
        return None
    store = getattr(request.app.state, "inbox_item_store", None)
    if not isinstance(store, SqlAlchemyInboxItemStore):
        raise HTTPException(status_code=503, detail="Transactional Inbox is unavailable")
    # Allocate the write's revision once so a database retry uses the same key.
    revision = uuid.uuid4().hex

    def notify(
        scope: str, session: Session, previous: dict[str, Any], current: dict[str, Any]
    ) -> None:
        changes = {key: value for key, value in current.items() if value != previous.get(key)}
        if not changes:
            return
        detail = json.dumps(changes, ensure_ascii=False, sort_keys=True)
        body = f"{actor.id} changed {scope} attention settings.\n\n{detail}"
        if len(body.encode()) > 12 * 1024:
            body = body.encode()[:12000].decode(errors="ignore") + "\n…"
        store.create_system_in_transaction(
            session,
            user_id=owner,
            title="Attention settings changed",
            body_md=body,
            dedupe_key=f"attention-settings:{revision}",
        )

    return notify


def _resolved_item_project(item: dict[str, Any] | None) -> str | None:
    if not item:
        return None
    # Legacy pre-S3 native items stored the project UUID in omnigent.ai:group.id,
    # whereas series/external items use non-UUID group ids such as "kit-45032f".
    group = item.get("omnigent.ai:group")
    group_id = group.get("id") if isinstance(group, dict) else None
    for candidate in (item.get("omnigent.ai:project"), group_id):
        if isinstance(candidate, str) and (project_id := parse_uuid(candidate)) is not None:
            return project_id
    return None


def _native_fields(
    request: Request,
    owner: str,
    fields: dict[str, Any],
    auth_provider: AuthProvider | None,
    *,
    existing_scope: tuple[str, str] | None = None,
) -> dict[str, Any]:
    explicit_project = "project" in fields
    if explicit_project:
        project_id = fields["project"]
        if project_id is not None:
            if not isinstance(project_id, str) or not project_id:
                raise ReportError("bad_value", "project", "Expected project id")
            project = _project(request, owner, project_id, auth_provider)
            fields["project"] = project.id
    if "series" in fields and "group" in fields:
        raise ReportError("bad_value", "series", "Specify either series or group, not both")
    if "group" in fields:
        group = fields["group"]
        if group is None:
            if not explicit_project:
                # Legacy group=None clears project unless the item carries a persisted series.
                has_series = bool(existing_scope and existing_scope[1])
                if not has_series:
                    fields["project"] = None
                    fields.pop("group", None)
        else:
            group_id = group.get("id")
            if not isinstance(group_id, str):
                raise ReportError("bad_value", "group.id", "Expected group id")
            if not explicit_project:
                # Legacy group-only create/PATCH always requires an owned project.
                project = _project(request, owner, group_id, auth_provider)
                fields["project"] = project.id
                fields.pop("group", None)
    assigned = fields.get("owner")
    if isinstance(assigned, str) and assigned.startswith("session:"):
        session = _session(request, owner, assigned.removeprefix("session:"), auth_provider)
        if session is None or session.archived:
            raise ReportError("bad_value", "owner", "Choose a live owned session")
        fields["owner"] = f"session:{session.id}"
    return fields


def add_task_attention_routes(
    router: APIRouter,
    store: TaskBoardStore,
    attention: AttentionStore,
    auth_provider: AuthProvider | None,
) -> None:
    def owner_of(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    async def mutation(request: Request) -> tuple[str, Actor]:
        owner = owner_of(request)
        require_trusted_origin(request)
        return owner, await asyncio.to_thread(get_attention_actor, request, owner, auth_provider)

    @router.post("/native")
    async def create_native(request: Request, body: NativeFields) -> dict[str, Any]:
        owner, actor = await mutation(request)
        fields = await asyncio.to_thread(
            _native_fields,
            request,
            owner,
            body.model_dump(exclude_unset=True, by_alias=True),
            auth_provider,
        )
        if (
            "ask_id" not in fields
            and "omnigent.ai:ask" not in fields
            and actor.session is not None
        ):
            candidate_ids = [
                cid
                for cid in (
                    actor.session.id,
                    actor.session.parent_conversation_id,
                    actor.session.root_conversation_id,
                )
                if isinstance(cid, str) and cid
            ]
            active_ask_id = await asyncio.to_thread(
                store.resolve_session_active_ask,
                owner,
                candidate_ids,
                project_key=fields.get("project"),
            )
            if active_ask_id is not None:
                fields["ask_id"] = active_ask_id
        settings = await asyncio.to_thread(personal_settings, request, owner)
        return await asyncio.to_thread(
            store.native_create,
            owner,
            actor.id,
            fields,
            auto_watch=actor.session is None and settings.auto_watch.created,
            **actor.native_args(),
        )

    def _run_item_producers(
        request: Request,
        owner: str,
        ref: str,
        *,
        kinds: tuple[str, ...] | None = None,
        closed_item: dict[str, Any] | None = None,
    ) -> None:
        hub = getattr(request.app.state, "attention_hub", None)
        reminders = getattr(request.app.state, "attention_reminders", None)
        if hub is None or reminders is None:
            return
        from omnigent.server.attention.conditions import evaluate_item_conditions
        from omnigent.server.attention.stall import evaluate_done_unticked_for_items

        conv_store = getattr(request.app.state, "conversation_store", None)
        if conv_store is None:
            return
        perm_store = getattr(request.app.state, "permission_store", None)
        inbox_store = getattr(request.app.state, "inbox_item_store", None)
        prefs_store = getattr(request.app.state, "user_preferences_store", None)
        proj_store = getattr(request.app.state, "project_store", None)
        evaluate_item_conditions(
            owner,
            [ref],
            reminders=reminders,
            task_board_store=store,
            attention_store=attention,
            conversation_store=conv_store,
            permission_store=perm_store,
            project_store=proj_store,
            inbox_item_store=inbox_store,
            user_preferences_store=prefs_store,
            kinds=kinds,
        )
        if closed_item is not None:
            win = personal_settings(request, owner).window_minutes
            evaluate_done_unticked_for_items(
                owner,
                [closed_item],
                hub=hub,
                task_board_store=store,
                attention_store=attention,
                project_store=proj_store,
                conversation_store=conv_store,
                permission_store=perm_store,
                window_minutes=win,
            )

    @router.patch("/native")
    async def patch_native(
        request: Request, body: NativePatch, uid: str = Query(max_length=255)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        raw_fields = body.model_dump(
            exclude={"expected_sequence"}, exclude_unset=True, by_alias=True
        )
        existing_scope = (
            await asyncio.to_thread(store.get_native_scope, owner, uid)
            if "group" in raw_fields and "project" not in raw_fields
            else None
        )
        fields = await asyncio.to_thread(
            _native_fields,
            request,
            owner,
            raw_fields,
            auth_provider,
            existing_scope=existing_scope,
        )
        settings = await asyncio.to_thread(personal_settings, request, owner)
        updated = await asyncio.to_thread(
            store.native_patch,
            owner,
            actor.id,
            uid,
            fields,
            body.expected_sequence,
            auto_watch=actor.session is None and settings.auto_watch.dispatched,
            **actor.native_args(),
        )
        if "progress" in fields:
            await asyncio.to_thread(
                _run_item_producers,
                request,
                owner,
                f"native/{uid}",
                kinds=("item_closed", "item_progress"),
            )
        return updated

    @router.post("/native/comment")
    async def comment_native(
        request: Request, body: CommentBody, uid: str = Query(max_length=255)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        settings = await asyncio.to_thread(personal_settings, request, owner)
        return await asyncio.to_thread(
            store.native_comment,
            owner,
            actor.id,
            uid,
            body.text,
            auto_watch=actor.session is None and settings.auto_watch.replied,
            **actor.native_args(),
        )

    @router.post("/native/close")
    async def close_native(
        request: Request, body: CloseBody, uid: str = Query(max_length=255)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        item = await asyncio.to_thread(store.get_item, owner, "native", uid)
        if item is None:
            raise ReportError("not_found", "uid", "Task not found", status=404)
        try:
            settings = await asyncio.to_thread(
                project_settings,
                request,
                owner,
                _resolved_item_project(item),
                auth_provider,
            )
        except ReportError as exc:
            if exc.status != 404:
                raise
            settings = ProjectAttentionSettings()
        auto_accept_days = 3
        if body.disposition == "done" and body.offer_acceptance:
            organizer_settings = await asyncio.to_thread(
                read_user_organizer_settings,
                getattr(request.app.state, "user_preferences_store", None),
                owner,
            )
            auto_accept_days = organizer_settings.auto_accept_days
        closed = await asyncio.to_thread(
            store.native_close,
            owner,
            actor.id,
            uid,
            body.disposition,
            body.reason,
            close_gate=settings.close_gate,
            expected_sequence=item["sequence"],
            offer_acceptance=body.offer_acceptance,
            delivery_summary=body.delivery_summary,
            delivery_ref=body.delivery_ref,
            auto_accept_days=auto_accept_days,
            **actor.native_args(),
        )
        await asyncio.to_thread(
            _run_item_producers,
            request,
            owner,
            f"native/{uid}",
            kinds=("item_closed", "item_progress"),
            closed_item=closed if body.disposition == "done" else None,
        )
        return closed

    @router.post("/native/reopen")
    async def reopen_native(request: Request, uid: str = Query(max_length=255)) -> dict[str, Any]:
        owner, actor = await mutation(request)
        reopened = await asyncio.to_thread(
            store.native_reopen, owner, actor.id, uid, **actor.native_args()
        )
        await asyncio.to_thread(
            _run_item_producers,
            request,
            owner,
            f"native/{uid}",
            kinds=("item_progress",),
        )
        return reopened

    @router.patch("/native/series")
    async def rename_native_series(request: Request, body: NativeSeriesRename) -> dict[str, Any]:
        owner, actor = await mutation(request)
        project_id: str | None = None
        if body.project is not None:
            project_id = (
                await asyncio.to_thread(_project, request, owner, body.project, auth_provider)
            ).id
        return await asyncio.to_thread(
            store.native_rename_series,
            owner,
            actor.id,
            body.series_id,
            body.name,
            project=project_id,
            **actor.native_args(),
        )

    @router.get("/attention")
    async def list_attention(
        request: Request,
        filter: Literal[
            "starred",
            "watched",
            "stalled",
            "overdue",
            "waiting_on_me",
            "closed_unticked",
            "stuck",
            "marked",
        ]
        | None = None,
        project: str | None = None,
        cursor: str | None = Query(default=None, max_length=320),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        owner = owner_of(request)

        def resolve(group: str | None) -> dict[str, Any]:
            if not group or parse_uuid(group) is None:
                return ProjectAttentionSettings().model_dump()
            try:
                return project_settings(request, owner, group, auth_provider).model_dump()
            except ReportError:
                return ProjectAttentionSettings().model_dump()

        return await asyncio.to_thread(
            attention.list,
            owner,
            filter,
            project,
            cursor,
            limit=limit,
            project_settings=resolve,
            session_lookup=lambda session_id: _session(request, owner, session_id, auth_provider),
        )

    @router.get("/attention/item")
    async def get_attention(request: Request, ref: str = Query(max_length=320)) -> dict[str, Any]:
        owner = owner_of(request)
        data = await asyncio.to_thread(attention.get, owner, ref)
        events = await asyncio.to_thread(attention.events, owner, data["ref"])

        def expected() -> float | None:
            parsed = parse_ref(data["ref"])
            if not isinstance(parsed, ItemRef):
                return data["expected_by"]
            items, _ = store.read_committed(
                owner, {parsed.source_id}, refs={(parsed.source_id, parsed.uid)}
            )
            item = items[0] if items else None
            project_id = _resolved_item_project(item)
            try:
                settings = project_settings(request, owner, project_id, auth_provider)
            except ReportError:
                settings = ProjectAttentionSettings()
            return attention.effective_expected_by(data, item, settings.model_dump())

        return {
            **data,
            "events": events,
            "effective_expected_by": await asyncio.to_thread(expected),
        }

    @router.patch("/attention/item")
    async def set_attention(
        request: Request, body: AttentionPatch, ref: str = Query(max_length=320)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        fields = body.model_dump(exclude_unset=True)

        def write() -> dict[str, Any]:
            previous_star = None
            if "star" in fields and getattr(request.app.state, "attention_hub", None) is not None:
                previous_star = attention.get(owner, ref).get("star")
            updated = attention.set(owner, actor.id, ref, **fields)
            hub = getattr(request.app.state, "attention_hub", None)
            if hub is not None and "star" in fields and previous_star != updated["star"]:
                conv_store = getattr(request.app.state, "conversation_store", None)
                if conv_store is not None:
                    events = attention.events(owner, updated["ref"])
                    star_event = next(
                        (ev for ev in reversed(events) if ev.get("kind") == "star"),
                        None,
                    )
                    event_id = str(star_event["id"]) if star_event else uuid.uuid4().hex
                    from omnigent.server.attention.star import notify_star_change

                    notify_star_change(
                        owner,
                        actor.id,
                        updated["ref"],
                        int(updated["star"]),
                        event_id,
                        reason=fields.get("reason"),
                        hub=hub,
                        task_board_store=store,
                        project_store=getattr(request.app.state, "project_store", None),
                        conversation_store=conv_store,
                        permission_store=getattr(request.app.state, "permission_store", None),
                        window_minutes=personal_settings(request, owner).window_minutes,
                    )
            return updated

        return await asyncio.to_thread(write)

    @router.post("/attention/checklist")
    async def add_line(
        request: Request, body: ChecklistAdd, ref: str = Query(max_length=320)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        updated = await asyncio.to_thread(
            attention.checklist_add, owner, actor.id, ref, body.text, done=body.done
        )
        if body.done:
            await asyncio.to_thread(
                _run_item_producers,
                request,
                owner,
                updated["ref"],
                kinds=("checklist_complete",),
            )
        return updated

    @router.patch("/attention/checklist")
    async def tick_line(
        request: Request,
        body: ChecklistTick,
        ref: str = Query(max_length=320),
        line: str = Query(max_length=128),
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        if body.done:
            updated = await asyncio.to_thread(
                attention.checklist_tick, owner, actor.id, ref, line, body.evidence
            )
            await asyncio.to_thread(
                _run_item_producers,
                request,
                owner,
                updated["ref"],
                kinds=("checklist_complete",),
            )
            return updated
        return await asyncio.to_thread(attention.checklist_untick, owner, actor.id, ref, line)

    @router.delete("/attention/checklist")
    async def remove_line(
        request: Request, ref: str = Query(max_length=320), line: str = Query(max_length=128)
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        updated = await asyncio.to_thread(attention.checklist_remove, owner, actor.id, ref, line)
        await asyncio.to_thread(
            _run_item_producers,
            request,
            owner,
            updated["ref"],
            kinds=("checklist_complete",),
        )
        return updated


def add_attention_settings_routes(router: APIRouter, auth_provider: AuthProvider | None) -> None:
    @router.get("/me/attention/settings")
    async def get_settings(
        request: Request,
        project: str | None = None,
        ref: str | None = Query(default=None, max_length=320),
    ) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL

        def read() -> dict[str, Any]:
            result = {
                "personal": personal_settings(request, owner).model_dump(),
                "project": project_settings(request, owner, project, auth_provider).model_dump(),
            }
            if ref is not None:
                board = request.app.state.task_board_store
                result["item"] = AttentionStore("", board=board).get(owner, ref)
            return result

        return await asyncio.to_thread(read)

    def update_project(
        request: Request,
        owner: str,
        current: Project,
        actor: Actor,
        changes: dict[str, Any],
        *,
        releasing: bool = False,
    ) -> dict[str, Any]:
        project_id = current.id

        def settings(config: dict[str, Any]) -> dict[str, Any]:
            return ProjectAttentionSettings.model_validate(
                config.get("orchestration", {}).get("attention") or {}
            ).model_dump()

        def transform(config: dict[str, Any]) -> dict[str, Any]:
            old = settings(config)
            if (
                releasing
                and actor.session is not None
                and old["coordinator_session_id"] != actor.session.id
            ):
                raise ReportError(
                    "forbidden", "session_id", "Release your own coordinator marker", status=403
                )
            try:
                new = ProjectAttentionSettings.model_validate({**old, **changes}).model_dump()
            except ValidationError:
                raise ReportError(
                    "bad_value", "attention", "Invalid project attention settings"
                ) from None
            if old == new:
                return config
            return {
                **config,
                "orchestration": {**config.get("orchestration", {}), "attention": new},
            }

        notice = settings_notice(request, owner, actor)

        def on_change(session: Session, previous: Project, updated: Project) -> None:
            if notice is not None:
                notice(
                    f"project {updated.name}",
                    session,
                    settings(previous.config),
                    settings(updated.config),
                )

        project = request.app.state.project_store.transform_config(
            project_id,
            user_id=current.user_id,
            expected_revision=None,
            transform=transform,
            on_change=on_change,
        )
        if project is None:
            raise ReportError("not_found", "project", "Project not found", status=404)
        from omnigent.server.routes.sessions import announce_projects_changed

        announce_projects_changed(project.user_id)
        return settings(project.config)

    @router.patch("/projects/{project_id}/attention")
    async def patch_project_attention(
        request: Request, project_id: str, body: ProjectAttentionSettings
    ) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        actor = await asyncio.to_thread(
            get_attention_actor, request, owner, auth_provider, root_only=True
        )
        changes = body.model_dump(exclude_unset=True)
        if "coordinator_session_id" in changes:
            raise ReportError("bad_value", "coordinator_session_id", "Use the coordinator action")
        current = await asyncio.to_thread(_project, request, owner, project_id, auth_provider)
        return await asyncio.to_thread(update_project, request, owner, current, actor, changes)

    @router.post("/projects/{project_id}/attention/coordinator")
    async def coordinator(
        request: Request, project_id: str, body: CoordinatorAction
    ) -> dict[str, Any]:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        actor = await asyncio.to_thread(
            get_attention_actor, request, owner, auth_provider, root_only=True
        )

        def change() -> dict[str, Any]:
            project = _project(request, owner, project_id, auth_provider)
            session_id = actor.session.id if actor.session else body.session_id
            if body.action == "claim":
                if actor.session is not None and body.session_id not in {None, actor.session.id}:
                    raise ReportError(
                        "forbidden", "session_id", "Claim for your own session", status=403
                    )
                session = (
                    _session(request, owner, session_id, auth_provider) if session_id else None
                )
                if (
                    session is None
                    or session.archived
                    or session.parent_conversation_id
                    or session.project_id != project_id
                ):
                    raise ReportError(
                        "bad_value", "session_id", "Choose a live root session in the project"
                    )
                session_id = session.id
            else:
                session_id = None
            return update_project(
                request,
                owner,
                project,
                actor,
                {"coordinator_session_id": session_id},
                releasing=body.action == "release",
            )

        return await asyncio.to_thread(change)


def _resolve_project_key(
    request: Request,
    owner: str,
    raw_project: str,
    auth_provider: AuthProvider | None,
) -> str:
    cleaned = raw_project.strip()
    if not cleaned:
        return ""
    if (
        getattr(request.app.state, "project_store", None) is not None
        and parse_uuid(cleaned) is not None
    ):
        return _project(request, owner, cleaned, auth_provider).id
    return cleaned[:72]


def _resolve_item_ref(
    ref: str | None,
    source_id: str | None,
    uid: str | None,
) -> tuple[str, str]:
    if ref is not None:
        parsed = parse_ref(ref)
        if isinstance(parsed, ItemRef):
            return parsed.source_id, parsed.uid
        if isinstance(parsed, BareUid):
            return NATIVE_SOURCE, parsed.uid
        raise ReportError("bad_value", "ref", "Task reference cannot target a session")
    clean_source = (source_id or "").strip()
    clean_uid = (uid or "").strip()
    if not clean_source or not clean_uid or SOURCE_ID_RE.fullmatch(clean_source) is None:
        raise ReportError("bad_value", "ref", "Expected ref or valid source_id + uid")
    return clean_source, clean_uid


def add_task_digest_routes(
    router: APIRouter,
    store: TaskBoardStore,
    auth_provider: AuthProvider | None,
) -> None:
    """Register Ask capture/link/shelve/reopen and Acceptance Offer routes (S1)."""

    def owner_of(request: Request) -> str:
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    async def mutation(request: Request) -> tuple[str, Actor]:
        owner = owner_of(request)
        require_trusted_origin(request)
        return owner, await asyncio.to_thread(get_attention_actor, request, owner, auth_provider)

    @router.post("/asks")
    async def create_ask(
        request: Request, response: Response, body: AskCreateBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        project_key = await asyncio.to_thread(
            _resolve_project_key, request, owner, body.project, auth_provider
        )
        payload = await asyncio.to_thread(
            store.create_ask,
            owner,
            actor=actor.id,
            project_key=project_key,
            title=body.title,
            quote=body.quote,
            origin_session_id=body.origin_session_id,
            origin_message_id=body.origin_message_id,
            origin_url=body.origin_url,
            origin_span=body.origin_span,
            reopened_from_ask_id=body.reopened_from_ask_id,
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/asks/confirm-group")
    async def confirm_ask_group_global(
        request: Request, response: Response, body: AskConfirmGroupBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        project_key = await asyncio.to_thread(
            _resolve_project_key, request, owner, body.project, auth_provider
        )
        refs = [_resolve_item_ref(raw, None, None) for raw in body.item_refs]
        payload = await asyncio.to_thread(
            store.confirm_ask_group,
            owner,
            actor=actor.id,
            project_key=project_key,
            title=body.title,
            item_refs=refs,
            ask_id=body.ask_id,
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.get("/asks/{ask_id}")
    async def get_ask(request: Request, response: Response, ask_id: str) -> dict[str, Any]:
        owner = owner_of(request)
        payload = await asyncio.to_thread(store.get_ask, owner, ask_id)
        if payload is None:
            raise ReportError("not_found", "ask_id", "Ask not found", status=404)
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/asks/{ask_id}/links")
    async def update_ask_link(
        request: Request, response: Response, ask_id: str, body: AskLinkBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        source_id, uid = _resolve_item_ref(body.ref, body.source_id, body.uid)
        payload = await asyncio.to_thread(
            store.update_ask_link,
            owner,
            ask_id,
            actor=actor.id,
            source_id=source_id,
            uid=uid,
            action=body.action,
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/asks/{ask_id}/confirm-group")
    async def confirm_ask_group_for_ask(
        request: Request, response: Response, ask_id: str, body: AskConfirmGroupBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        project_key = await asyncio.to_thread(
            _resolve_project_key, request, owner, body.project, auth_provider
        )
        refs = [_resolve_item_ref(raw, None, None) for raw in body.item_refs]
        payload = await asyncio.to_thread(
            store.confirm_ask_group,
            owner,
            actor=actor.id,
            project_key=project_key,
            title=body.title,
            item_refs=refs,
            ask_id=ask_id,
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.patch("/asks/{ask_id}/shelve")
    async def shelve_ask(
        request: Request, response: Response, ask_id: str, body: AskShelveBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        payload = await asyncio.to_thread(
            store.shelve_ask, owner, ask_id, actor=actor.id, shelved=body.shelved
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/asks/{ask_id}/reopen")
    async def reopen_ask(
        request: Request, response: Response, ask_id: str, body: AskReopenBody | None = None
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        payload = await asyncio.to_thread(
            store.reopen_ask,
            owner,
            ask_id,
            actor=actor.id,
            title=body.title if body is not None else None,
        )
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/offers")
    async def create_offer(
        request: Request, response: Response, body: OfferCreateBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        source_id = body.source_id
        uid = body.uid
        if body.ref is not None:
            source_id, uid = _resolve_item_ref(body.ref, None, None)
        elif SOURCE_ID_RE.fullmatch(source_id) is None:
            raise ReportError("bad_value", "source_id", "Invalid source id")
        project_key: str | None = None
        if body.project is not None:
            project_key = await asyncio.to_thread(
                _resolve_project_key, request, owner, body.project, auth_provider
            )
        organizer_settings = await asyncio.to_thread(
            read_user_organizer_settings,
            getattr(request.app.state, "user_preferences_store", None),
            owner,
        )
        offer = await asyncio.to_thread(
            store.create_acceptance_offer,
            owner,
            actor=actor.id,
            source_id=source_id,
            ask_id=body.ask_id,
            uid=uid,
            project_key=project_key,
            delivery_summary=body.delivery_summary,
            delivery_ref=body.delivery_ref,
            offer_id=body.offer_id,
            auto_accept_days=organizer_settings.auto_accept_days,
        )
        response.headers["Cache-Control"] = "no-store"
        return {"offer": offer}

    @router.post("/offers/{offer_id}/respond")
    async def respond_offer(
        request: Request, offer_id: str, body: OfferRespondBody
    ) -> JSONResponse:
        owner, actor = await mutation(request)
        if body.source is not None and SOURCE_ID_RE.fullmatch(body.source) is None:
            raise ReportError("bad_value", "source", "Invalid source id")
        result = await asyncio.to_thread(
            store.respond_acceptance_offer,
            owner,
            offer_id,
            decision=body.decision,
            feedback=body.feedback,
            source_id=body.source,
            expected_rev=body.expected_rev,
            tz_offset_minutes=body.tz_offset_minutes,
            actor=actor.id,
        )
        return JSONResponse(
            result,
            status_code=409 if result.get("conflict") else 200,
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/offers/{offer_id}/undo")
    async def undo_offer(request: Request, offer_id: str, body: OfferUndoBody) -> JSONResponse:
        owner, actor = await mutation(request)
        if body.source is not None and SOURCE_ID_RE.fullmatch(body.source) is None:
            raise ReportError("bad_value", "source", "Invalid source id")
        result = await asyncio.to_thread(
            store.undo_acceptance_offer,
            owner,
            offer_id,
            source_id=body.source,
            expected_rev=body.expected_rev,
            actor=actor.id,
        )
        return JSONResponse(
            result,
            status_code=409 if result.get("conflict") else 200,
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/organizer/settings")
    async def get_organizer_settings(request: Request, response: Response) -> dict[str, Any]:
        owner = owner_of(request)
        prefs_store = getattr(request.app.state, "user_preferences_store", None)
        custom_agents_store = getattr(request.app.state, "custom_agents_store", None)

        def read() -> dict[str, Any]:
            settings = read_user_organizer_settings(prefs_store, owner)
            agent_options = list_organizer_agent_options(custom_agents_store, owner)
            queues = store.read_organizer_queue_statuses(owner)
            return {
                "settings": settings.model_dump(),
                "defaults": {
                    "prompt": DEFAULT_ORGANIZER_PROMPT,
                    "injections": DEFAULT_ORGANIZER_INJECTIONS,
                },
                "agent_options": agent_options,
                "queues": queues,
            }

        payload = await asyncio.to_thread(read)
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.patch("/organizer/settings")
    async def patch_organizer_settings(
        request: Request, response: Response, body: OrganizerSettingsPatchBody
    ) -> dict[str, Any]:
        owner, actor = await mutation(request)
        prefs_store = getattr(request.app.state, "user_preferences_store", None)
        if prefs_store is None:
            raise ReportError(
                "unavailable", "preferences", "User preferences store unavailable", status=503
            )
        patch = body.model_dump(exclude_unset=True)
        existing_envelope = await asyncio.to_thread(prefs_store.get, owner)
        existing_raw = (
            (existing_envelope or {}).get("settings", {}).get(TASK_BOARD_ORGANIZER_NAMESPACE, {})
        )
        try:
            prior = parse_organizer_settings(existing_raw)
        except ValidationError:
            prior = parse_organizer_settings({})
        try:
            merged = merge_and_validate_organizer_settings(existing_raw, patch)
            candidate = parse_organizer_settings(merged)
        except (ValueError, ValidationError) as exc:
            raise ReportError("bad_value", "organizer", str(exc)) from None

        model_keys = {"mode", "agent_id", "connection", "model_row", "model"}
        if candidate.cadence != "off" and (
            bool(model_keys.intersection(patch))
            or (prior.cadence == "off" and candidate.mode == "custom")
        ):
            await resolve_organizer_target(
                candidate,
                owner=owner,
                custom_agents_store=getattr(request.app.state, "custom_agents_store", None),
                artifact_store=getattr(request.app.state, "artifact_store", None),
                preferences_store=prefs_store,
                catalog_store=getattr(request.app.state, "host_model_catalog_cache_store", None),
            )

        try:
            await asyncio.to_thread(
                prefs_store.patch_namespace,
                owner,
                TASK_BOARD_ORGANIZER_NAMESPACE,
                merged,
            )
        except UserPreferencesValidationError as exc:
            raise ReportError("bad_value", "organizer", str(exc)) from None

        cadence_map = {
            pk: effective_organizer_cadence_seconds(candidate, pk)
            for pk in candidate.project_cadences
        }
        default_s = effective_organizer_cadence_seconds(candidate, "")
        await asyncio.to_thread(
            store.sync_organizer_schedule,
            owner,
            cadence_seconds_by_project=cadence_map,
            default_cadence_seconds=default_s,
            actor=actor.id,
        )
        agent_options = await asyncio.to_thread(
            list_organizer_agent_options,
            getattr(request.app.state, "custom_agents_store", None),
            owner,
        )
        response.headers["Cache-Control"] = "no-store"
        return {
            "settings": candidate.model_dump(),
            "defaults": {
                "prompt": DEFAULT_ORGANIZER_PROMPT,
                "injections": DEFAULT_ORGANIZER_INJECTIONS,
            },
            "agent_options": agent_options,
        }

    async def _run_organizer(
        request: Request,
        body: OrganizerRunBody,
        *,
        dry_run: bool,
    ) -> dict[str, Any]:
        owner, _actor = await mutation(request)
        project_key = await asyncio.to_thread(
            _resolve_project_key, request, owner, body.project, auth_provider
        )
        prefs_store = getattr(request.app.state, "user_preferences_store", None)
        base = await asyncio.to_thread(read_user_organizer_settings, prefs_store, owner)
        if body.settings is not None:
            patch = body.settings.model_dump(exclude_unset=True)
            try:
                merged = merge_and_validate_organizer_settings(base.model_dump(), patch)
                effective = parse_organizer_settings(merged)
            except (ValueError, ValidationError) as exc:
                raise ReportError("bad_value", "settings", str(exc)) from None
        else:
            effective = base

        return await run_organizer_batch(
            store=store,
            workspace_id=current_workspace_id(),
            owner=owner,
            project=project_key,
            settings=effective,
            dry_run=dry_run,
            force=True,
            custom_agents_store=getattr(request.app.state, "custom_agents_store", None),
            artifact_store=getattr(request.app.state, "artifact_store", None),
            preferences_store=prefs_store,
            catalog_store=getattr(request.app.state, "host_model_catalog_cache_store", None),
            llm_client=getattr(request.app.state, "organizer_llm_client", None),
        )

    @router.post("/organizer/preview")
    async def preview_organizer(
        request: Request, response: Response, body: OrganizerRunBody
    ) -> dict[str, Any]:
        payload = await _run_organizer(request, body, dry_run=True)
        response.headers["Cache-Control"] = "no-store"
        return payload

    @router.post("/organizer/run")
    async def trigger_organizer(
        request: Request, response: Response, body: OrganizerRunBody
    ) -> dict[str, Any]:
        payload = await _run_organizer(request, body, dry_run=False)
        response.headers["Cache-Control"] = "no-store"
        return payload
