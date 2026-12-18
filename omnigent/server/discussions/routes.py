"""FastAPI routes for bounded multi-session discussions (S1 backend surface)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.discussions.approvals import snapshot_discussion_pending_approvals
from omnigent.server.discussions.asks import project_open_ask
from omnigent.server.discussions.coordinator import DiscussionCoordinator
from omnigent.server.discussions.evidence import can_read_evidence
from omnigent.server.discussions.packets import render_discussion_record_for_viewer
from omnigent.server.discussions.seats import (
    SeatCreateSpec,
    SeatRequestInput,
    create_discussion_with_seats,
)
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.discussions.types import DiscussionSettings, DiscussionStatus, SeatState
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.server.routes._auth_helpers import check_session_access, require_user
from omnigent.server.routes.sessions.routes_peer import effective_owner_id
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


class _SeatCreateInput(BaseModel):
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    host_id: str | None = Field(default=None, min_length=1, max_length=128)
    workspace: str | None = Field(default=None, min_length=1, max_length=4096)
    work_type: str | None = Field(default=None, min_length=1, max_length=128)
    title: str | None = Field(default=None, max_length=256)
    model_override: str | None = Field(default=None, max_length=256)
    reasoning_effort: str | None = Field(default=None, max_length=64)
    permission_tier: str | None = Field(default=None, max_length=64)
    project_id: str | None = Field(default=None, max_length=128)
    harness_override: str | None = Field(default=None, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        if "agent_id" not in data and "agent" in data:
            data["agent_id"] = data.pop("agent")
        if "host_id" not in data and "host" in data:
            data["host_id"] = data.pop("host")
        return data


class _SeatSpecInput(BaseModel):
    letter: str | None = Field(default=None, min_length=1, max_length=8)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    create: _SeatCreateInput | None = None
    role: Literal["moderator", "member"] = "member"
    auto_source: bool = False


class _SettingsInput(BaseModel):
    seat_sourcing: Literal["reuse", "starter", "fresh_others", "fresh_all"] = "starter"
    max_seats: int = Field(default=6, ge=3, le=8)
    max_rounds: int = Field(default=5, ge=2, le=8)
    max_minutes: int = Field(default=10, ge=5, le=30)
    at_limit: Literal["ask", "cut"] = "ask"
    early_stop_resolved: bool = True
    early_stop_no_change: bool = True
    summary_to_seats: bool = False
    extend_rounds_step: int = Field(default=1, ge=1)
    extend_minutes_step: int = Field(default=5, ge=1)
    turn_timeout_s: int = Field(default=300, ge=1)
    seat_ready_timeout_s: int = Field(default=600, ge=1)


class CreateDiscussionRequest(BaseModel):
    starting_session_id: str = Field(..., min_length=1, max_length=128)
    question: str = Field(..., min_length=1, max_length=8192)
    seats: list[_SeatSpecInput] = Field(..., min_length=3, max_length=8)
    settings: _SettingsInput = Field(default_factory=_SettingsInput)


class DiscussionActionRequest(BaseModel):
    action: Literal["pause", "resume", "end", "interject", "answer_ask"]
    target: str | None = None
    text: str | None = None
    ask_id: str | None = None
    choice: (
        Literal["extend_rounds", "extend_minutes", "extend_both", "custom", "wrap_up"] | None
    ) = None
    rounds: int | None = None
    minutes: int | None = None

    @field_validator("rounds", "minutes", mode="before")
    @classmethod
    def _reject_bool_extensions(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Extension amount must be an integer, not a boolean")
        return value


class ContributeToolRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    turn_token: str = Field(..., min_length=1, max_length=128)
    wake_id: str = Field(..., min_length=1, max_length=128)
    stance: Literal["propose", "agree", "object", "clarify", "interject_reply"]
    text: str = Field(..., min_length=1)
    cites: list[str] = Field(default_factory=list)
    ops: list[dict[str, Any]] = Field(default_factory=list)
    evidence: list[dict[str, str]] = Field(default_factory=list)


class ModerateToolRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    turn_token: str = Field(..., min_length=1, max_length=128)
    wake_id: str = Field(..., min_length=1, max_length=128)
    phase: Literal["synthesis", "closing"]
    ops: list[dict[str, Any]] = Field(default_factory=list)
    owes: dict[str, str] | None = None
    closing_summary: dict[str, Any] | None = None


def _require_feature_enabled(request: Request) -> None:
    flags = getattr(request.app.state, "feature_flags", None)
    if flags is not None:
        if not flags.enabled(Feature.DISCUSSIONS):
            raise OmnigentError("Discussions feature is disabled", code=ErrorCode.NOT_FOUND)
    elif not resolve_feature_flags().enabled(Feature.DISCUSSIONS):
        raise OmnigentError("Discussions feature is disabled", code=ErrorCode.NOT_FOUND)


def _require_session_perm(
    user_id: str | None,
    session_id: str,
    level: int,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
) -> None:
    if permission_store is None:
        return
    if user_id is None:
        raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
    if not check_session_access(user_id, session_id, level, permission_store, conversation_store):
        raise OmnigentError(
            f"Insufficient permission on session {session_id!r}",
            code=ErrorCode.FORBIDDEN,
        )


def _require_bound_runner_for_session(request: Request, conv: Any) -> str:
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if not token:
        raise OmnigentError("Bound runner token required", code=ErrorCode.FORBIDDEN)
    runner_id = getattr(conv, "runner_id", None)
    if not isinstance(runner_id, str) or token_bound_runner_id(token) != runner_id:
        raise OmnigentError("Runner is not bound to this seat session", code=ErrorCode.FORBIDDEN)
    return runner_id


def create_discussions_router(
    *,
    store: SqlAlchemyDiscussionStore,
    coordinator: DiscussionCoordinator,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Create the REST & bound-runner router for bounded multi-session discussions."""
    router = APIRouter()

    @router.post("/discussions")
    async def create_discussion_route(
        request: Request, body: CreateDiscussionRequest
    ) -> dict[str, Any]:
        _require_feature_enabled(request)
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(
            _require_session_perm,
            user_id,
            body.starting_session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        starter_conv = await asyncio.to_thread(
            conversation_store.get_conversation, body.starting_session_id
        )
        if starter_conv is None or starter_conv.archived:
            raise OmnigentError("Starting session not found", code=ErrorCode.NOT_FOUND)

        starter_owner = (
            await asyncio.to_thread(
                effective_owner_id, starter_conv, conversation_store, permission_store
            )
            if permission_store is not None
            else user_id
        )

        settings = DiscussionSettings(**body.settings.model_dump())
        seat_inputs = [
            SeatRequestInput(
                letter=s.letter,
                session_id=s.session_id,
                create=SeatCreateSpec(**s.create.model_dump()) if s.create is not None else None,
                role=s.role,
                auto_source=s.auto_source,
            )
            for s in body.seats
        ]
        disc, seats = await create_discussion_with_seats(
            request=request,
            starting_session_id=body.starting_session_id,
            starter_conv=starter_conv,
            starter_owner=starter_owner,
            user_id=user_id,
            question=body.question,
            settings=settings,
            seat_inputs=seat_inputs,
            discussion_store=store,
            conversation_store=conversation_store,
            permission_store=permission_store,
            now_ms=coordinator._clock_ms(),
        )
        focus_mgr = getattr(request.app.state, "discussion_focus_manager", None)
        from omnigent.server.discussions.focus import (
            bump_join_watermark_post_start,
            has_prefocus_barriers,
        )

        joining_demotes: list[tuple[str, dict[str, Any]]] = []
        for seat in seats:
            if not seat.session_id or not seat.focus_required:
                continue
            barrier = (
                focus_mgr.session_barrier(seat.session_id)
                if focus_mgr is not None
                else contextlib.nullcontext()
            )
            async with barrier:
                await asyncio.to_thread(
                    bump_join_watermark_post_start,
                    store,
                    conversation_store,
                    session_id=seat.session_id,
                    discussion_id=disc.id,
                )
                if seat.origin == "reused" and seat.state == SeatState.READY:
                    fresh_conv = await asyncio.to_thread(
                        conversation_store.get_conversation, seat.session_id
                    )
                    if fresh_conv is not None and await has_prefocus_barriers(
                        fresh_conv, app=request.app, conversation_store=conversation_store
                    ):
                        joining_demotes.append((seat.letter, {"state": SeatState.JOINING}))
                if focus_mgr is not None:
                    await focus_mgr.reconcile_label(seat.session_id)
        if joining_demotes and disc.status == DiscussionStatus.STARTING:
            updated_disc = await asyncio.to_thread(
                store.apply_coordinator_transition,
                disc.id,
                expected_lease_generation=disc.lease_generation,
                now_ms=disc.created_at,
                seat_updates=joining_demotes,
            )
            if updated_disc is not None:
                disc = updated_disc
                seats = await asyncio.to_thread(store.list_seats, disc.id)
        coordinator.notify()
        return await asyncio.to_thread(
            render_discussion_record_for_viewer,
            discussion=disc,
            seats=seats,
            contributions=(),
            evidence=(),
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )

    @router.get("/discussions/{discussion_id}")
    async def get_discussion_route(
        request: Request,
        discussion_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        after: str | None = Query(default=None),
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        disc = await asyncio.to_thread(store.get_discussion, discussion_id)
        if disc is None or disc.delete_fenced_at is not None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(
            _require_session_perm,
            user_id,
            disc.starting_session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
        )
        seats = await asyncio.to_thread(store.list_seats, discussion_id)
        contribs = await asyncio.to_thread(
            store.list_contributions, discussion_id, limit=limit, after=after
        )
        evs = await asyncio.to_thread(store.list_evidence, discussion_id, limit=200)
        open_ask = (
            await asyncio.to_thread(store.get_ask, discussion_id, disc.open_ask_id)
            if disc.open_ask_id is not None
            else None
        )
        pending_approvals = await asyncio.to_thread(
            snapshot_discussion_pending_approvals,
            discussion=disc,
            seats=seats,
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )
        payload = await asyncio.to_thread(
            render_discussion_record_for_viewer,
            discussion=disc,
            seats=seats,
            contributions=contribs.items,
            evidence=evs.items,
            user_id=user_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )
        payload["open_ask"] = project_open_ask(disc, open_ask)
        payload["pending_approvals"] = pending_approvals
        payload["contributions_next_cursor"] = contribs.next_cursor
        payload["contributions_has_more"] = contribs.has_more
        return payload

    @router.get("/discussions/{discussion_id}/evidence/{ev_num}/full")
    async def get_evidence_full_route(
        request: Request, discussion_id: str, ev_num: int
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        disc = await asyncio.to_thread(store.get_discussion, discussion_id)
        if disc is None or disc.delete_fenced_at is not None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(
            _require_session_perm,
            user_id,
            disc.starting_session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
        )
        ev = await asyncio.to_thread(store.get_evidence, discussion_id, ev_num)
        if ev is None:
            raise OmnigentError("Evidence not found", code=ErrorCode.NOT_FOUND)
        allowed = await asyncio.to_thread(
            can_read_evidence,
            user_id,
            source_session_id=ev.source_session_id,
            discussion_owner_id=disc.owner_id,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        if not allowed:
            raise OmnigentError(
                "You do not have read access to the source session for this evidence",
                code=ErrorCode.FORBIDDEN,
            )
        full_bytes = await asyncio.to_thread(store.read_evidence_full_for_record, ev)
        return {
            "id": ev.evidence_id,
            "full_text": full_bytes.decode("utf-8", errors="replace"),
            "redacted": ev.redacted,
            "full_byte_len": ev.full_byte_len,
            "source": ev.source,
            "host": ev.host,
        }

    @router.get("/sessions/{session_id}/discussions")
    async def list_session_discussions_route(
        request: Request,
        session_id: str,
        limit: int = Query(default=50, ge=1, le=200),
        after: str | None = Query(default=None),
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(
            _require_session_perm,
            user_id,
            session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
        )
        page = await asyncio.to_thread(
            store.list_discussions_for_starter, session_id, limit=limit, after=after
        )
        return {
            "items": [
                {
                    "id": d.id,
                    "starting_session_id": d.starting_session_id,
                    "question": d.question,
                    "status": d.status.wire,
                    "round": d.round,
                    "max_rounds": d.max_rounds,
                    "stop_reason": d.stop_reason,
                    "read_only": d.status == DiscussionStatus.ADJOURNED,
                    "created_at": d.created_at,
                    "adjourned_at": d.adjourned_at,
                }
                for d in page.items
            ],
            "next_cursor": page.next_cursor,
            "has_more": page.has_more,
        }

    @router.post("/discussions/{discussion_id}/actions")
    async def discussion_action_route(
        request: Request, discussion_id: str, body: DiscussionActionRequest
    ) -> dict[str, Any]:
        if body.action != "end":
            _require_feature_enabled(request)
        user_id = require_user(request, auth_provider)
        disc = await asyncio.to_thread(store.get_discussion, discussion_id)
        if disc is None or disc.delete_fenced_at is not None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(
            _require_session_perm,
            user_id,
            disc.starting_session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        if body.action == "pause":
            updated = await coordinator.pause(discussion_id)
            coordinator.notify()
            return {"status": updated.status.wire}
        if body.action == "resume":
            updated = await coordinator.resume(discussion_id)
            coordinator.notify()
            return {"status": updated.status.wire}
        if body.action == "end":
            updated = await coordinator.end(discussion_id)
            coordinator.notify()
            return {"status": updated.status.wire}
        if body.action == "interject":
            if not body.target or not body.text:
                raise OmnigentError(
                    "interject requires target and text", code=ErrorCode.INVALID_INPUT
                )
            interj_res = await coordinator.interject(
                discussion_id, target=body.target, text=body.text
            )
            coordinator.notify()
            return interj_res
        if not body.ask_id or not body.choice:
            raise OmnigentError(
                "answer_ask requires ask_id and choice", code=ErrorCode.INVALID_INPUT
            )
        ans_ask, upd_disc = await coordinator.answer_ask(
            discussion_id,
            ask_id=body.ask_id,
            choice=body.choice,
            rounds=body.rounds,
            minutes=body.minutes,
            user_id=user_id,
        )
        coordinator.notify()
        return {
            "ask_id": ans_ask.ask_id,
            "ask_status": ans_ask.status.wire,
            "status": upd_disc.status.wire,
            "hit_limits": list(upd_disc.hit_limits),
        }

    @router.post("/discussions/{discussion_id}/contribute")
    async def contribute_tool_route(
        request: Request, discussion_id: str, body: ContributeToolRequest
    ) -> dict[str, Any]:
        _require_feature_enabled(request)
        seat_conv = await asyncio.to_thread(conversation_store.get_conversation, body.session_id)
        if seat_conv is None:
            raise OmnigentError("Seat session not found", code=ErrorCode.NOT_FOUND)
        caller_runner_id = _require_bound_runner_for_session(request, seat_conv)
        contrib = await coordinator.handle_contribute(
            discussion_id=discussion_id,
            session_id=body.session_id,
            turn_token=body.turn_token,
            stance=body.stance,
            text=body.text,
            cites=body.cites,
            ops=body.ops,
            evidence_refs=body.evidence,
            wake_id=body.wake_id,
            caller_runner_id=caller_runner_id,
        )
        coordinator.notify()
        return {
            "accepted": True,
            "contribution_id": contrib.id,
            "round": contrib.round,
            "cites": list(contrib.cites),
        }

    @router.post("/discussions/{discussion_id}/moderate")
    async def moderate_tool_route(
        request: Request, discussion_id: str, body: ModerateToolRequest
    ) -> dict[str, Any]:
        _require_feature_enabled(request)
        seat_conv = await asyncio.to_thread(conversation_store.get_conversation, body.session_id)
        if seat_conv is None:
            raise OmnigentError("Moderator session not found", code=ErrorCode.NOT_FOUND)
        caller_runner_id = _require_bound_runner_for_session(request, seat_conv)
        updated = await coordinator.handle_moderate(
            discussion_id=discussion_id,
            session_id=body.session_id,
            turn_token=body.turn_token,
            phase=body.phase,
            ops=body.ops,
            owes=body.owes,
            closing_summary=body.closing_summary,
            wake_id=body.wake_id,
            caller_runner_id=caller_runner_id,
        )
        coordinator.notify()
        return {
            "accepted": True,
            "status": updated.status.wire,
            "round": updated.round,
            "decision_version": updated.decision_version,
            "hit_limits": list(updated.hit_limits),
        }

    return router
