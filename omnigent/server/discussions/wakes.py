"""Durable wake dispatch, runner turn binding, and compare-and-interrupt helpers."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from omnigent.harness_aliases import is_native_harness
from omnigent.server.discussions.packets import build_wake_packet
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.discussions.types import (
    DiscussionRecord,
    DiscussionSeatRecord,
    DiscussionWakeRecord,
    SeatState,
    WakeState,
    WakeTurnPhase,
)
from omnigent.server.host_load_queue import start_allowed
from omnigent.server.managed_hosts import is_move_claim
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.routes.sessions.routes_peer import effective_owner_id
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import session_inputs
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)


def harness_supports_builtin_tools(harness: str | None) -> bool:
    """Return False when *harness* is a native CLI TUI lacking builtin tool grants."""
    return not is_native_harness(harness)


def wake_input_id(
    discussion_id: str,
    *,
    round_num: int,
    seat_letter: str,
    turn_phase: WakeTurnPhase,
    attempt_no: int,
) -> str:
    """Return a deterministic 32-hex UUID compatible with runner event ``stable_id``."""
    raw = (
        f"omnigent:discussion_wake:{discussion_id}:r{round_num}"
        f":{seat_letter}:{turn_phase.wire}:a{attempt_no}"
    )
    return uuid.uuid5(uuid.NAMESPACE_URL, raw).hex


class DiscussionWakeDispatcher:
    """Dispatches durable marked wakes and performs runner-checked compare-and-interrupt."""

    def __init__(
        self,
        *,
        discussion_store: SqlAlchemyDiscussionStore,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None = None,
        app: Any | None = None,
        post_event_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        interrupt_fn: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
    ) -> None:
        self._store = discussion_store
        self._conversations = conversation_store
        self._permissions = permission_store
        self._app = app
        self._post_event_fn = post_event_fn
        self._interrupt_fn = interrupt_fn

    def _effective_post_event(self) -> Callable[..., Awaitable[dict[str, Any]]] | None:
        if self._post_event_fn is not None:
            return self._post_event_fn
        if self._app is not None:
            fn = getattr(self._app.state, "discussion_post_event_impl", None)
            if fn is not None:
                return fn
        return None

    async def dispatch_wake(
        self,
        *,
        discussion: DiscussionRecord,
        seat: DiscussionSeatRecord,
        all_seats: tuple[DiscussionSeatRecord, ...],
        turn_phase: WakeTurnPhase,
        attempt_no: int,
        deadline_at: int,
        now_ms: int,
        interjection_text: str | None = None,
        capability_generation: int = 1,
    ) -> DiscussionWakeRecord | None:
        """Persist intent, recheck barriers, dispatch with capability, and bind live state."""
        if seat.session_id is None:
            return None

        conv = await asyncio.to_thread(self._conversations.get_conversation, seat.session_id)
        if conv is None or conv.archived:
            return None
        # #7 Dispatch-time readiness recheck: never bypass active move/host-load/startup barriers.
        if is_move_claim(conv.runner_id) or not start_allowed(conv):
            return None
        startup = session_inputs(self._app) if self._app else None
        if startup is not None and await startup.accepts(conv, self._app):
            return None

        acting_user = (
            await asyncio.to_thread(
                effective_owner_id,
                conv,
                self._conversations,
                self._permissions,
            )
            if self._permissions is not None
            else None
        )
        effective_harness = getattr(conv, "harness_override", None)
        if not effective_harness:
            from omnigent.server.routes._sessions.helpers import _resolve_harness_async

            agent_store = getattr(self._app.state, "agent_store", None) if self._app else None
            agent_cache = getattr(self._app.state, "agent_cache", None) if self._app else None
            effective_harness = await _resolve_harness_async(
                conv, agent_store=agent_store, agent_cache=agent_cache
            )
        text_only = seat.text_only or not harness_supports_builtin_tools(effective_harness)

        wake: DiscussionWakeRecord | None = None
        if seat.active_wake_id is not None:
            existing = await asyncio.to_thread(self._store.get_wake, seat.active_wake_id)
            if existing is not None:
                if existing.state == WakeState.LIVE:
                    return existing
                if existing.state == WakeState.INTENT:
                    if existing.round != discussion.round or existing.turn_phase != turn_phase:
                        return None
                    wake = existing

        if wake is None:
            input_id = wake_input_id(
                discussion.id,
                round_num=discussion.round,
                seat_letter=seat.letter,
                turn_phase=turn_phase,
                attempt_no=attempt_no,
            )
            wake = await asyncio.to_thread(
                self._store.create_wake_intent,
                discussion_id=discussion.id,
                starting_session_id=discussion.starting_session_id,
                seat_letter=seat.letter,
                session_id=seat.session_id,
                round_num=discussion.round,
                turn_phase=turn_phase,
                attempt_no=attempt_no,
                input_id=input_id,
                text_only=text_only,
                deadline_at=deadline_at,
                now_ms=now_ms,
                expected_lease_generation=discussion.lease_generation,
                capability_generation=0 if text_only else capability_generation,
            )
        if wake is None:
            return None
        if wake.state == WakeState.LIVE:
            return wake
        if wake.state != WakeState.INTENT:
            return None

        contributions = await asyncio.to_thread(
            self._store.list_contributions, discussion.id, limit=200
        )
        evidence = await asyncio.to_thread(self._store.list_evidence, discussion.id, limit=200)
        prompt_text, ephemeral_evidence = await asyncio.to_thread(
            build_wake_packet,
            discussion=discussion,
            target_seat=seat,
            seats=all_seats,
            contributions=contributions.items,
            evidence=evidence.items,
            turn_phase=turn_phase,
            wake_id=wake.wake_id,
            turn_token=wake.turn_token,
            round_num=discussion.round,
            interjection_text=interjection_text,
            conversation_store=self._conversations,
            permission_store=self._permissions,
        )

        post_fn = self._effective_post_event()
        if post_fn is None:
            return wake

        req = PeerSweeper._synthetic_request(seat.session_id, self._app, runtime_notice=True)
        req.state.discussion_wake = {
            "discussion_id": discussion.id,
            "wake_id": wake.wake_id,
            "turn_token": wake.turn_token,
            "generation": 0 if text_only else wake.capability_generation,
            "turn_phase": turn_phase.wire,
            "seat_letter": seat.letter,
            "text_only": text_only,
            "ephemeral_evidence": ephemeral_evidence,
        }
        event_input = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": prompt_text}],
                "_runtime_notice": True,
                "stable_id": wake.input_id,
            },
        )
        try:
            result = await post_fn(
                req,
                seat.session_id,
                event_input,
                acting_user_id=acting_user,
            )
        except Exception:
            _logger.warning(
                "Discussion wake dispatch raised ambiguous error: discussion=%s wake=%s",
                discussion.id,
                wake.wake_id,
                exc_info=True,
            )
            return wake

        deferred = result.get("deferred") if isinstance(result, dict) else None
        forwarded = isinstance(result, dict) and result.get("forwarded") is True
        pending_id = result.get("pending_id") if isinstance(result, dict) else None
        if deferred == "seat_not_ready":
            # Seat has pre-focus/host-load barriers: retain INTENT without consuming an attempt.
            return wake
        if not forwarded and not isinstance(pending_id, str):
            await asyncio.to_thread(
                self._store.settle_wake,
                wake.wake_id,
                target_state=WakeState.FAILED,
                seat_state=SeatState.READY,
                owes_round=None,
                now_ms=now_ms,
                expected_states=(WakeState.INTENT,),
            )
            return None
        if not forwarded:
            # Queued locally on server (pending_id only): keep INTENT until forwarded or expired.
            return wake

        response_id = (
            str(result["response_id"])
            if isinstance(result, dict) and isinstance(result.get("response_id"), str)
            else None
        )
        turn_id = (
            str(result["turn_id"])
            if isinstance(result, dict) and isinstance(result.get("turn_id"), str)
            else f"turn_{result.get('item_id')}"
            if isinstance(result, dict) and isinstance(result.get("item_id"), str)
            else None
        )
        runner_id = (
            str(result["runner_id"])
            if isinstance(result, dict) and isinstance(result.get("runner_id"), str)
            else conv.runner_id
        )
        live = await asyncio.to_thread(
            self._store.bind_wake_live,
            wake.wake_id,
            runner_id=runner_id,
            response_id=response_id,
            turn_id=turn_id,
            now_ms=now_ms,
            expected_lease_generation=discussion.lease_generation,
        )
        return live or wake

    async def interrupt_wake(self, wake: DiscussionWakeRecord, *, now_ms: int) -> dict[str, Any]:
        """Request runner-side compare-and-interrupt matching *wake*'s turn identity."""
        outcome: dict[str, Any] = {"interrupted": False, "reason": "fenced_no_runner"}
        if self._interrupt_fn is not None:
            res = await self._interrupt_fn(
                wake.session_id,
                expected_turn_id=wake.turn_id,
                expected_input_id=wake.input_id,
                expected_response_id=wake.response_id,
            )
            if isinstance(res, dict):
                outcome = res
        elif self._app is not None:
            runner_router = getattr(self._app.state, "runner_router", None)
            if runner_router is not None:
                from omnigent.server.routes.sessions.routes_events import (
                    _forward_session_change_to_runner,
                )

                payload: dict[str, Any] = {
                    "type": "interrupt",
                    "expected_wake_id": wake.wake_id,
                }
                if wake.turn_id is not None:
                    payload["expected_turn_id"] = wake.turn_id
                if wake.input_id:
                    payload["expected_input_id"] = wake.input_id
                if wake.response_id is not None:
                    payload["expected_response_id"] = wake.response_id
                try:
                    runner_resp = await _forward_session_change_to_runner(
                        wake.session_id, runner_router, payload
                    )
                    if runner_resp is not None and runner_resp.body:
                        import json

                        parsed = json.loads(runner_resp.body)
                        if isinstance(parsed, dict):
                            outcome = parsed
                    elif runner_resp is not None and 200 <= runner_resp.status_code < 300:
                        outcome = {"interrupted": True}
                except Exception:
                    _logger.warning(
                        "Compare-and-interrupt failed for discussion wake %s",
                        wake.wake_id,
                        exc_info=True,
                    )

        await asyncio.to_thread(
            self._store.settle_wake,
            wake.wake_id,
            target_state=WakeState.FENCED,
            seat_state=None,
            owes_round=None,
            now_ms=now_ms,
            expected_states=(WakeState.INTENT, WakeState.LIVE),
        )
        return outcome
