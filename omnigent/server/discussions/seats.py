"""Seat sourcing, on-the-spot seat creation, bounds, and busyness checks (S2)."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException, Request
from starlette.datastructures import Headers

from omnigent.calling_defaults import default_agent_for_host_or_legacy
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import routing_host_id
from omnigent.runtime import pending_inputs
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.discussions.types import (
    DiscussionRecord,
    DiscussionSeatRecord,
    DiscussionSettings,
    DiscussionStatus,
    SeatState,
)
from omnigent.server.host_load_queue import start_allowed
from omnigent.server.routes._auth_helpers import check_session_access
from omnigent.server.routes.sessions.routes_peer import effective_owner_id
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.session_choice import active_on
from omnigent.server.session_choice_runtime import (
    CHOICE_PROTOCOL_HEADER,
    choice_settings_snapshot,
)
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


@dataclass(frozen=True)
class SeatCreateSpec:
    """Parameters for creating a new child session as a discussion seat."""

    agent_id: str | None = None
    host_id: str | None = None
    workspace: str | None = None
    work_type: str | None = None
    title: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    permission_tier: str | None = None
    project_id: str | None = None
    harness_override: str | None = None


@dataclass(frozen=True)
class SeatRequestInput:
    """Normalized seat input from REST or agent-start callers."""

    letter: str | None = None
    session_id: str | None = None
    create: SeatCreateSpec | None = None
    role: Literal["moderator", "member"] = "member"
    auto_source: bool = False


@dataclass(frozen=True)
class ResolvedSeatPlan:
    """Validated seat sourcing decision prior to child session creation."""

    letter: str
    role: Literal["moderator", "member"]
    origin: Literal["reused", "created"]
    session_id: str | None
    create_spec: SeatCreateSpec | None
    focus_required: bool
    reason: str


class _InternalSeatCreateRequest:
    """Minimal Starlette-like request shim preserving app/state and augmented headers."""

    def __init__(self, source_request: Request, headers: Headers) -> None:
        self._source = source_request
        self.app = source_request.app
        self.state = source_request.state
        self.url = source_request.url
        self.headers = headers

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


def _require_session_edit(
    user_id: str | None,
    session_id: str,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> None:
    if permission_store is None:
        return
    if user_id is None:
        raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
    if not check_session_access(
        user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
    ):
        raise OmnigentError(
            f"Insufficient permission on session {session_id!r}",
            code=ErrorCode.FORBIDDEN,
        )


async def is_session_busy_for_discussion(
    conv: Conversation,
    *,
    discussion_store: SqlAlchemyDiscussionStore,
    app: Any | None = None,
) -> tuple[bool, str | None]:
    """Return ``(True, reason)`` when *conv* is busy or ineligible for reuse."""
    if conv.archived:
        return True, "archived"
    if conv.live_status in ("running", "waiting"):
        return True, f"live_status:{conv.live_status}"
    if not start_allowed(conv):
        return True, "host_load_held"
    if pending_inputs.has_pending(conv.id):
        return True, "pending_inputs"
    if app is not None:
        startup = getattr(app.state, "startup_inputs", None)
        if startup is not None:
            if await startup.accepts(conv, app) or await startup.has_undelivered(conv.id):
                return True, "startup_inputs"
        host_load_inputs = getattr(app.state, "host_load_inputs", None)
        if host_load_inputs is not None and await host_load_inputs.has_undelivered(conv.id):
            return True, "host_load_inputs"
    active_seat = await asyncio.to_thread(
        discussion_store.get_active_discussion_by_seat_session, conv.id
    )
    if active_seat is not None:
        return True, "active_discussion"
    unresolved = await asyncio.to_thread(discussion_store.has_unresolved_focus, conv.id)
    if unresolved:
        return True, "unresolved_focus"
    return False, None


async def resolve_seat_plan(
    *,
    starting_session_id: str,
    starter_owner: str | None,
    user_id: str | None,
    seats: list[SeatRequestInput],
    settings: DiscussionSettings,
    discussion_store: SqlAlchemyDiscussionStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    app: Any | None = None,
) -> list[ResolvedSeatPlan]:
    """Validate bounds, seat sourcing rules, permissions, ownership, and active guards."""
    if len(seats) < 3 or len(seats) > settings.max_seats:
        raise OmnigentError(
            f"Seat count must be between 3 and {settings.max_seats}",
            code=ErrorCode.INVALID_INPUT,
        )
    moderators = [s for s in seats if s.role == "moderator"]
    if len(moderators) != 1:
        raise OmnigentError(
            "Discussion requires exactly one moderator seat",
            code=ErrorCode.INVALID_INPUT,
        )

    assigned_letters: list[str] = []
    used_letters: set[str] = set()
    auto_idx = 0
    for item in seats:
        if item.letter is not None:
            letter = item.letter.strip()
            if not letter or len(letter) > 8:
                raise OmnigentError("Invalid seat letter", code=ErrorCode.INVALID_INPUT)
        else:
            while True:
                candidate = chr(ord("A") + auto_idx)
                auto_idx += 1
                if candidate not in used_letters:
                    letter = candidate
                    break
        if letter in used_letters:
            raise OmnigentError(f"Duplicate seat letter: {letter!r}", code=ErrorCode.INVALID_INPUT)
        used_letters.add(letter)
        assigned_letters.append(letter)

    if await asyncio.to_thread(
        discussion_store.get_active_discussion_by_starter, starting_session_id
    ):
        raise OmnigentError(
            "Starting session already has an active discussion",
            code=ErrorCode.CONFLICT,
        )

    sourcing = settings.seat_sourcing
    resolved: list[ResolvedSeatPlan] = []
    seen_reused_sessions: set[str] = set()

    for letter, item in zip(assigned_letters, seats, strict=True):
        if item.session_id is not None and item.create is not None:
            raise OmnigentError(
                f"Seat {letter} cannot specify both session_id and create",
                code=ErrorCode.INVALID_INPUT,
            )

        origin: Literal["reused", "created"]
        target_session_id: str | None = item.session_id
        create_spec: SeatCreateSpec | None = item.create
        reason: str

        if sourcing == "fresh_all":
            if item.session_id is not None:
                if item.session_id == starting_session_id:
                    raise OmnigentError(
                        "fresh_all requires all seats to be created; "
                        "starting session is not a seat",
                        code=ErrorCode.INVALID_INPUT,
                    )
                raise OmnigentError(
                    "fresh_all does not reuse existing sessions",
                    code=ErrorCode.INVALID_INPUT,
                )
            origin = "created"
            create_spec = create_spec or SeatCreateSpec()
            reason = "fresh_all"
        elif sourcing == "fresh_others":
            if item.role == "moderator":
                if create_spec is not None:
                    origin = "created"
                    reason = "created_on_spot"
                else:
                    target_session_id = target_session_id or starting_session_id
                    origin = "reused"
                    reason = "fresh_others_starter_mod"
            else:
                if item.session_id is not None:
                    raise OmnigentError(
                        "fresh_others requires newly created member seats",
                        code=ErrorCode.INVALID_INPUT,
                    )
                origin = "created"
                create_spec = create_spec or SeatCreateSpec()
                reason = "fresh_others"
        elif sourcing == "reuse":
            if create_spec is not None:
                origin = "created"
                reason = "created_on_spot"
            else:
                if target_session_id is None and item.role == "moderator":
                    target_session_id = starting_session_id
                if target_session_id is None:
                    raise OmnigentError(
                        f"reuse seat {letter} requires session_id or create",
                        code=ErrorCode.INVALID_INPUT,
                    )
                origin = "reused"
                reason = "reuse"
        else:
            # "starter" (default, D1)
            if create_spec is not None:
                origin = "created"
                reason = "created_on_spot"
            elif target_session_id is not None:
                if item.auto_source:
                    cand_conv = await asyncio.to_thread(
                        conversation_store.get_conversation, target_session_id
                    )
                    if cand_conv is None or cand_conv.archived:
                        origin = "created"
                        target_session_id = None
                        create_spec = SeatCreateSpec()
                        reason = "starter_candidate_unavailable"
                    else:
                        busy, busy_reason = await is_session_busy_for_discussion(
                            cand_conv,
                            discussion_store=discussion_store,
                            app=app,
                        )
                        if busy:
                            origin = "created"
                            target_session_id = None
                            create_spec = SeatCreateSpec()
                            reason = f"starter_busy:{busy_reason}"
                        else:
                            origin = "reused"
                            reason = "reused_idle"
                else:
                    origin = "reused"
                    reason = "starter_reused"
            elif item.role == "moderator":
                target_session_id = starting_session_id
                origin = "reused"
                reason = "starter_mod"
            else:
                origin = "created"
                create_spec = SeatCreateSpec()
                reason = "starter_no_candidate"

        if origin == "reused":
            assert target_session_id is not None
            if target_session_id in seen_reused_sessions:
                raise OmnigentError(
                    "Duplicate seat session in discussion",
                    code=ErrorCode.CONFLICT,
                )
            seen_reused_sessions.add(target_session_id)
            await asyncio.to_thread(
                _require_session_edit,
                user_id,
                target_session_id,
                permission_store,
                conversation_store,
            )
            seat_conv = await asyncio.to_thread(
                conversation_store.get_conversation, target_session_id
            )
            if seat_conv is None or seat_conv.archived:
                raise OmnigentError(
                    f"Seat session {target_session_id!r} not found",
                    code=ErrorCode.NOT_FOUND,
                )
            if permission_store is not None:
                seat_owner = await asyncio.to_thread(
                    effective_owner_id, seat_conv, conversation_store, permission_store
                )
                if starter_owner is None or seat_owner is None or seat_owner != starter_owner:
                    raise OmnigentError(
                        "All reused seats must share the starting session owner",
                        code=ErrorCode.FORBIDDEN,
                    )
            active_other = await asyncio.to_thread(
                discussion_store.get_active_discussion_by_seat_session, target_session_id
            )
            if active_other is not None:
                raise OmnigentError(
                    f"Seat session {target_session_id!r} is already in an active discussion",
                    code=ErrorCode.CONFLICT,
                )
            if await asyncio.to_thread(discussion_store.has_unresolved_focus, target_session_id):
                raise OmnigentError(
                    f"Seat session {target_session_id!r} still has an unfinished "
                    "release obligation",
                    code=ErrorCode.CONFLICT,
                )
            resolved.append(
                ResolvedSeatPlan(
                    letter=letter,
                    role=item.role,
                    origin="reused",
                    session_id=target_session_id,
                    create_spec=None,
                    focus_required=True,
                    reason=reason,
                )
            )
        else:
            resolved.append(
                ResolvedSeatPlan(
                    letter=letter,
                    role=item.role,
                    origin="created",
                    session_id=None,
                    create_spec=create_spec or SeatCreateSpec(),
                    focus_required=False,
                    reason=reason,
                )
            )

    return resolved


def _session_choice_active_for_seat(
    app: Any,
    *,
    owner: str | None,
    host_id: str | None,
) -> bool:
    if not owner or not host_id:
        return False
    prefs = getattr(app.state, "user_preferences_store", None)
    if prefs is None:
        return False
    try:
        settings, _snapshot = choice_settings_snapshot(app, owner)
    except HTTPException:
        return False
    return active_on(settings, host_id)


def _build_create_body_and_request(
    *,
    request: Request,
    starter_conv: Conversation,
    starter_owner: str | None,
    user_id: str | None,
    letter: str,
    spec: SeatCreateSpec,
    conversation_store: ConversationStore,
) -> tuple[ProjectSessionCreateRequest, Any]:
    app = request.app
    target_host = spec.host_id or routing_host_id(starter_conv, conversation_store)
    choice_active = _session_choice_active_for_seat(app, owner=starter_owner, host_id=target_host)

    project_id = spec.project_id if spec.project_id is not None else starter_conv.project_id
    project = None
    if project_id is not None:
        projects = getattr(app.state, "project_store", None)
        if projects is not None:
            project = projects.get(project_id, user_id=user_id)

    has_project_default = bool(
        project is not None
        and default_agent_for_host_or_legacy(project.config, target_host) is not None
    )

    explicit_agent = spec.agent_id is not None
    agent_id = spec.agent_id
    if agent_id is None and not choice_active and not has_project_default:
        agent_id = starter_conv.agent_id

    fields: dict[str, Any] = {
        "parent_session_id": starter_conv.id,
        "title": spec.title or f"Discussion seat {letter}",
        "work_type": spec.work_type,
    }
    if agent_id is not None:
        fields["agent_id"] = agent_id
        if explicit_agent and choice_active:
            fields["user_named"] = True
    if spec.host_id is not None:
        fields["host_id"] = spec.host_id
    if spec.workspace is not None:
        fields["workspace"] = spec.workspace
    if spec.model_override is not None:
        fields["model_override"] = spec.model_override
    if spec.reasoning_effort is not None:
        fields["reasoning_effort"] = spec.reasoning_effort
    if spec.permission_tier is not None:
        fields["permission_tier"] = spec.permission_tier
    if spec.project_id is not None:
        fields["project_id"] = spec.project_id
    if spec.harness_override is not None:
        fields["harness_override"] = spec.harness_override

    body = ProjectSessionCreateRequest(**fields)
    if agent_id is None:
        body.model_fields_set.discard("agent_id")
    if spec.project_id is None:
        body.model_fields_set.discard("project_id")

    if choice_active and request.headers.get(CHOICE_PROTOCOL_HEADER) != "1":
        raw_headers = dict(request.headers.items())
        raw_headers[CHOICE_PROTOCOL_HEADER] = "1"
        forwarded_request: Any = _InternalSeatCreateRequest(request, Headers(raw_headers))
    else:
        forwarded_request = request

    return body, forwarded_request


async def create_discussion_with_seats(
    *,
    request: Request,
    starting_session_id: str,
    starter_conv: Conversation,
    starter_owner: str | None,
    user_id: str | None,
    question: str,
    settings: DiscussionSettings,
    seat_inputs: list[SeatRequestInput],
    discussion_store: SqlAlchemyDiscussionStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    now_ms: int,
) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
    """Validate bounds, source/create seat children under exemptions, and persist atomically."""
    plan = await resolve_seat_plan(
        starting_session_id=starting_session_id,
        starter_owner=starter_owner,
        user_id=user_id,
        seats=seat_inputs,
        settings=settings,
        discussion_store=discussion_store,
        conversation_store=conversation_store,
        permission_store=permission_store,
        app=request.app,
    )

    needs_create = any(entry.origin == "created" for entry in plan)
    did = uuid.uuid4().hex
    initial_specs = [
        {
            "letter": entry.letter,
            "session_id": entry.session_id,
            "role": entry.role,
            "origin": entry.origin,
            "state": "ready",
            "owes_round": False,
            "focus_required": entry.focus_required,
        }
        for entry in plan
    ]

    initial_status = DiscussionStatus.SETUP if needs_create else DiscussionStatus.STARTING
    disc, seats = await asyncio.to_thread(
        discussion_store.create_discussion,
        discussion_id=did,
        starting_session_id=starting_session_id,
        owner_id=starter_owner or user_id,
        question=question,
        settings=settings,
        seats=initial_specs,
        now_ms=now_ms,
        initial_status=initial_status,
    )
    if not needs_create:
        return disc, seats

    session_create = getattr(request.app.state, "session_create", None)
    if session_create is None:
        await asyncio.to_thread(discussion_store.abort_setup_discussion, did)
        raise OmnigentError(
            "Session creation service is unavailable on this server",
            code=ErrorCode.INTERNAL_ERROR,
        )

    created_session_ids: list[str] = []
    seat_bindings: list[tuple[str, str, SeatState]] = []
    try:
        for entry in plan:
            if entry.origin != "created":
                continue
            assert entry.create_spec is not None
            body, forwarded_req = await asyncio.to_thread(
                _build_create_body_and_request,
                request=request,
                starter_conv=starter_conv,
                starter_owner=starter_owner,
                user_id=user_id,
                letter=entry.letter,
                spec=entry.create_spec,
                conversation_store=conversation_store,
            )
            created_resp = await session_create(
                forwarded_req,
                user_id,
                body,
                discussion_seat_id=did,
            )
            created_sid = created_resp.id
            created_session_ids.append(created_sid)
            created_conv = await asyncio.to_thread(
                conversation_store.get_conversation, created_sid
            )
            seat_state = (
                SeatState.HELD
                if created_conv is not None and not start_allowed(created_conv)
                else SeatState.READY
            )
            seat_bindings.append((entry.letter, created_sid, seat_state))

        disc, seats = await asyncio.to_thread(
            discussion_store.bind_setup_seats,
            did,
            seat_bindings=seat_bindings,
            now_ms=now_ms,
        )
        return disc, seats
    except Exception:
        for sid in created_session_ids:
            with contextlib.suppress(Exception):
                await conversation_store.delete_conversation(sid)
        await asyncio.to_thread(discussion_store.abort_setup_discussion, did)
        raise
