"""Coordinator state machine, synthesis transition table, and turn-end fallback."""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.discussion_models import DISCUSSION_SUMMARY_MAX_BYTES
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import RunnerRouter
from omnigent.server.discussions.asks import (
    DISCUSSION_ASK_CARD_TTL_S,
    DiscussionAskManager,
    resolve_and_validate_ask_extension,
)
from omnigent.server.discussions.evidence import derive_and_save_evidence
from omnigent.server.discussions.store import SqlAlchemyDiscussionStore
from omnigent.server.discussions.summary import route_summary_cards, strip_inline_evidence
from omnigent.server.discussions.types import (
    ALLOWED_ANSWER_CHOICES,
    ArtifactState,
    AskStatus,
    DeferredTransition,
    DiscussionAskRecord,
    DiscussionContributionRecord,
    DiscussionRecord,
    DiscussionSeatRecord,
    DiscussionSettings,
    DiscussionStatus,
    DiscussionSummary,
    SeatOrigin,
    SeatRole,
    SeatState,
    Stance,
    WakeState,
    WakeTurnPhase,
    encode_json_bytes,
)
from omnigent.server.discussions.wakes import DiscussionWakeDispatcher
from omnigent.server.session_hooks import SessionHooks
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)
_LEASE_TTL_S = 60
_REUSED_SETUP_TIMEOUT_MS = 5 * 60 * 1000
_ALLOWED_STANCES_CONTRIBUTE = frozenset(
    {"propose", "agree", "object", "clarify", "interject_reply"}
)


_EVIDENCE_ID_RE = re.compile(r"^E([1-9]\d*)$")
_CLOSING_SUMMARY_LIST_FIELDS = frozenset(
    {
        "settled_points",
        "contested_points",
        "dissent",
        "open_objections",
        "gaps",
        "follow_ups",
    }
)
_CLOSING_SUMMARY_FIELDS = _CLOSING_SUMMARY_LIST_FIELDS | frozenset(
    {"evidence_ids", "stats", "auto_assembled"}
)


def _validate_closing_summary(raw: dict[str, Any], *, ev_ids: list[str]) -> dict[str, Any]:
    """Validate and normalize moderator-supplied closing summary without exceeding DB limits."""
    unknown = set(raw.keys()) - _CLOSING_SUMMARY_FIELDS
    if unknown:
        raise OmnigentError(
            f"Unsupported closing_summary field(s): {sorted(unknown)!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    out: dict[str, Any] = {}
    for field in _CLOSING_SUMMARY_LIST_FIELDS:
        if field in raw and raw[field] is not None:
            val = raw[field]
            if not isinstance(val, list):
                raise OmnigentError(
                    f"closing_summary.{field} must be a list",
                    code=ErrorCode.INVALID_INPUT,
                )
            out[field] = strip_inline_evidence(val)
    if "stats" in raw and raw["stats"] is not None:
        if not isinstance(raw["stats"], dict):
            raise OmnigentError(
                "closing_summary.stats must be an object",
                code=ErrorCode.INVALID_INPUT,
            )
        out["stats"] = strip_inline_evidence(raw["stats"])
    out["evidence_ids"] = list(ev_ids)
    out["auto_assembled"] = False
    try:
        encode_json_bytes(out, max_bytes=DISCUSSION_SUMMARY_MAX_BYTES, label="closing_summary")
    except (TypeError, ValueError) as exc:
        raise OmnigentError(
            f"Invalid closing_summary payload: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    return out


def _now_ms() -> int:
    return int(time.time() * 1000)


def _accumulate_clock(disc: DiscussionRecord, *, now_ms: int) -> tuple[int, int, int | None]:
    """Return ``(clock_checkpoint_s, clock_elapsed_ms, last_clock_tick_ms)``."""
    if disc.status != DiscussionStatus.RUNNING:
        return disc.clock_checkpoint_s, disc.clock_elapsed_ms, None
    if disc.last_clock_tick_ms is None:
        return disc.clock_checkpoint_s, disc.clock_elapsed_ms, now_ms
    delta_ms = max(0, now_ms - disc.last_clock_tick_ms)
    total_ms = disc.clock_elapsed_ms + delta_ms
    return int(total_ms // 1000), total_ms, now_ms


def _apply_record_ops(
    decision: dict[str, Any],
    ops: Sequence[dict[str, Any]],
    *,
    by_seat: str,
    round_num: int,
    apply_non_raise: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Apply structured record ops deterministically and report whether anything changed."""
    next_decision = copy.deepcopy(decision)
    points: list[dict[str, Any]] = list(next_decision.get("points") or [])
    objections: list[dict[str, Any]] = list(next_decision.get("objections") or [])
    changed = False

    for op in ops:
        kind = str(op.get("op") or "")
        if kind == "raise":
            obj_id = str(op.get("id") or f"O{len(objections) + 1}")
            objections.append(
                {
                    "id": obj_id,
                    "by": by_seat,
                    "round": round_num,
                    "target": op.get("target"),
                    "text": str(op.get("text") or "")[:600],
                    "status": "open",
                    "how": None,
                }
            )
            changed = True
            continue
        if not apply_non_raise:
            continue
        if kind == "propose":
            pt_id = str(op.get("id") or f"P{len(points) + 1}")
            cites = [str(c) for c in (op.get("cites") or ())]
            points.append(
                {
                    "id": pt_id,
                    "text": str(op.get("text") or "")[:600],
                    "cites": cites,
                    "agreed": True,
                }
            )
            changed = True
        elif kind in ("resolve", "dissent"):
            target_id = str(op.get("id") or op.get("target") or "")
            new_status = "resolved" if kind == "resolve" else "dissent"
            for obj in objections:
                if obj.get("id") == target_id and obj.get("status") == "open":
                    obj["status"] = new_status
                    obj["how"] = str(op.get("how") or kind)[:300]
                    changed = True

    # Recompute agreed status from open objections targeting each point.
    open_targets = {
        str(obj.get("target"))
        for obj in objections
        if obj.get("status") == "open" and obj.get("target") is not None
    }
    for pt in points:
        pt["agreed"] = str(pt.get("id")) not in open_targets

    next_decision["points"] = points
    next_decision["objections"] = objections
    return next_decision, changed


def _assemble_summary(
    disc: DiscussionRecord,
    seats: Sequence[DiscussionSeatRecord],
    evidence_ids: Sequence[str],
    *,
    auto_assembled: bool,
) -> dict[str, Any]:
    points = disc.decision.get("points") or []
    objections = disc.decision.get("objections") or []
    settled = [p for p in points if p.get("agreed", True)]
    contested = [p for p in points if not p.get("agreed", True)]
    dissent = [o for o in objections if o.get("status") == "dissent"]
    open_obj = [o for o in objections if o.get("status") == "open"]
    gaps = [
        {"letter": s.letter, "session_id": s.session_id, "reason": s.owes_reason or "unavailable"}
        for s in seats
        if s.state == SeatState.GAP
    ]
    return DiscussionSummary(
        settled_points=tuple(settled),
        contested_points=tuple(contested),
        dissent=tuple(dissent),
        open_objections=tuple(open_obj),
        gaps=tuple(gaps),
        evidence_ids=tuple(evidence_ids),
        follow_ups=(),
        stats={
            "rounds": disc.round,
            "max_rounds": disc.max_rounds,
            "clock_checkpoint_s": disc.clock_checkpoint_s,
            "max_time_s": disc.max_time_s,
            "seats": len(seats),
            "extensions": list(disc.extensions),
        },
        auto_assembled=auto_assembled,
    ).to_dict()


class DiscussionCoordinator:
    """Drives discussion lifecycle, fenced wakes, synthesis transitions, and limits."""

    def __init__(
        self,
        *,
        store: SqlAlchemyDiscussionStore,
        conversation_store: ConversationStore,
        dispatcher: DiscussionWakeDispatcher,
        permission_store: PermissionStore | None = None,
        worker_id: str | None = None,
        clock_ms: Any | None = None,
        runner_router: RunnerRouter | None = None,
        app_state: Any | None = None,
        ask_card_ttl_s: float = DISCUSSION_ASK_CARD_TTL_S,
        app: Any | None = None,
    ) -> None:
        self._store = store
        self._conversations = conversation_store
        self._dispatcher = dispatcher
        self._permissions = permission_store
        self._worker_id = worker_id or f"coord_{uuid.uuid4().hex[:12]}"
        self._clock_ms = clock_ms or _now_ms
        self._app = app or getattr(dispatcher, "_app", None)
        # Per-discussion queued user interjections (also persisted via API response).
        self._pending_interjections: dict[tuple[int, str, str], list[str]] = {}
        self._wakeup_event: asyncio.Event | None = None
        self._wakeup_loop: asyncio.AbstractEventLoop | None = None
        self._notified = False
        self._ask_manager = DiscussionAskManager(
            coordinator=self,
            conversation_store=conversation_store,
            runner_router=runner_router,
            app_state=app_state,
            card_ttl_s=ask_card_ttl_s,
        )

    def notify(self) -> None:
        """Wake any active background worker waiting in :meth:`wait_for_tick`."""
        self._notified = True
        ev = self._wakeup_event
        loop = self._wakeup_loop
        if ev is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
        else:
            loop.call_soon_threadsafe(ev.set)

    async def wait_for_tick(self, timeout_s: float) -> None:
        """Wait until notified or *timeout_s* elapses."""
        loop = asyncio.get_running_loop()
        if self._wakeup_event is None or self._wakeup_loop is not loop:
            self._wakeup_event = asyncio.Event()
            self._wakeup_loop = loop
        if self._notified:
            self._notified = False
            self._wakeup_event.clear()
            return
        try:
            await asyncio.wait_for(self._wakeup_event.wait(), timeout=timeout_s)
        except TimeoutError:
            pass
        finally:
            self._notified = False
            self._wakeup_event.clear()

    async def run_once(
        self, *, reclaim_older_than_ms: int = 300_000, batch_limit: int = 200
    ) -> int:
        """Run one bounded tick across all active discussions and reclaim stale artifacts."""
        active_statuses = (
            DiscussionStatus.STARTING,
            DiscussionStatus.RUNNING,
            DiscussionStatus.PAUSED,
            DiscussionStatus.ASKING,
            DiscussionStatus.CLOSING,
        )
        ticked = 0
        cursor: str | None = None
        seen_workspaces: set[int] = {current_workspace_id()}
        while True:
            page = await asyncio.to_thread(
                self._store.sweep_discussions_all_workspaces,
                statuses=active_statuses,
                limit=batch_limit,
                after=cursor,
            )
            for ws_id, did in page.items:
                seen_workspaces.add(ws_id)
                with workspace_scope(ws_id):
                    await self.tick_discussion(did)
                ticked += 1
            if not page.has_more:
                break
            cursor = page.next_cursor

        # A creator can die after committing the focus fences and before
        # promotion. The rollback rechecks SETUP atomically against a live creator.
        now = self._clock_ms()
        expired = await asyncio.to_thread(
            self._store.expired_reused_setups,
            created_before_ms=now - _REUSED_SETUP_TIMEOUT_MS,
            limit=batch_limit,
        )
        for ws_id, did in expired:
            with workspace_scope(ws_id):
                await asyncio.to_thread(self._store.abort_setup_discussion, did, now_ms=now)
        # The focus worker sweeps DRAINING obligations and pending label repairs.
        cutoff_ms = self._clock_ms() - reclaim_older_than_ms
        for ws_id in sorted(seen_workspaces):
            with workspace_scope(ws_id):
                await asyncio.to_thread(
                    self._store.reclaim_stale_writing_artifacts,
                    older_than_ms=cutoff_ms,
                    batch_limit=batch_limit,
                )
        return ticked

    def start_discussion(
        self,
        *,
        starting_session_id: str,
        owner_id: str | None,
        question: str,
        settings: DiscussionSettings,
        seat_specs: Sequence[dict[str, Any]],
        discussion_id: str | None = None,
    ) -> tuple[DiscussionRecord, tuple[DiscussionSeatRecord, ...]]:
        """Validate seats and start a discussion behind active guards."""
        if len(seat_specs) < 3 or len(seat_specs) > settings.max_seats:
            raise OmnigentError(
                f"Seat count must be between 3 and {settings.max_seats}",
                code=ErrorCode.INVALID_INPUT,
            )
        moderators = [s for s in seat_specs if s.get("role") == "moderator"]
        if len(moderators) != 1:
            raise OmnigentError(
                "Discussion requires exactly one moderator seat",
                code=ErrorCode.INVALID_INPUT,
            )
        now = self._clock_ms()
        did = discussion_id or uuid.uuid4().hex
        return self._store.create_discussion(
            discussion_id=did,
            starting_session_id=starting_session_id,
            owner_id=owner_id,
            question=question,
            settings=settings,
            seats=seat_specs,
            now_ms=now,
            initial_status=DiscussionStatus.STARTING,
        )

    async def pause(self, discussion_id: str) -> DiscussionRecord:
        now = self._clock_ms()
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        if disc.status != DiscussionStatus.RUNNING:
            raise OmnigentError(
                f"Cannot pause discussion in status {disc.status.wire!r}",
                code=ErrorCode.CONFLICT,
            )
        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            discussion_id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
        )
        if gen is None:
            raise OmnigentError("Could not acquire coordinator lease", code=ErrorCode.CONFLICT)
        ckpt_s, elapsed_ms, _ = _accumulate_clock(disc, now_ms=now)
        updated = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            discussion_id,
            expected_lease_generation=gen,
            now_ms=now,
            discussion_updates={
                "status": DiscussionStatus.PAUSED,
                "clock_checkpoint_s": ckpt_s,
                "clock_elapsed_ms": elapsed_ms,
                "last_clock_tick_ms": None,
            },
        )
        if updated is None:
            raise OmnigentError("Discussion state changed concurrently", code=ErrorCode.CONFLICT)
        return updated

    async def resume(self, discussion_id: str) -> DiscussionRecord:
        now = self._clock_ms()
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        if disc.status != DiscussionStatus.PAUSED:
            raise OmnigentError(
                f"Cannot resume discussion in status {disc.status.wire!r}",
                code=ErrorCode.CONFLICT,
            )
        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            discussion_id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
        )
        if gen is None:
            raise OmnigentError("Could not acquire coordinator lease", code=ErrorCode.CONFLICT)
        updated = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            discussion_id,
            expected_lease_generation=gen,
            now_ms=now,
            discussion_updates={
                "status": DiscussionStatus.RUNNING,
                "last_clock_tick_ms": now,
            },
        )
        if updated is None:
            raise OmnigentError("Discussion state changed concurrently", code=ErrorCode.CONFLICT)
        return updated

    async def end(self, discussion_id: str, *, reason: str = "user_ended") -> DiscussionRecord:
        now = self._clock_ms()
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        if disc.status in (DiscussionStatus.CLOSING, DiscussionStatus.ADJOURNED):
            return disc
        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            discussion_id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
        )
        if gen is None:
            raise OmnigentError("Could not acquire coordinator lease", code=ErrorCode.CONFLICT)
        return await self._enter_closing(disc, gen=gen, reason=reason, now_ms=now)

    async def interject(
        self,
        discussion_id: str,
        *,
        target: str,
        text: str,
    ) -> dict[str, Any]:
        """Accept a user interjection in running/paused/asking without advancing round or clock."""
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        if disc.status not in (
            DiscussionStatus.RUNNING,
            DiscussionStatus.PAUSED,
            DiscussionStatus.ASKING,
        ):
            raise OmnigentError(
                f"Interjections are not allowed in {disc.status.wire!r}",
                code=ErrorCode.CONFLICT,
            )
        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)
        clean_text = text.strip()
        if not clean_text:
            raise OmnigentError("Interjection text cannot be empty", code=ErrorCode.INVALID_INPUT)

        if target == "all":
            now = self._clock_ms()
            gen = await asyncio.to_thread(
                self._store.claim_or_renew_lease,
                discussion_id,
                owner=self._worker_id,
                ttl_s=_LEASE_TTL_S,
                now_ms=now,
            )
            if gen is None:
                raise OmnigentError("Could not acquire coordinator lease", code=ErrorCode.CONFLICT)
            next_dec, _ = _apply_record_ops(
                disc.decision,
                [{"op": "raise", "text": clean_text}],
                by_seat="USER",
                round_num=disc.round,
                apply_non_raise=False,
            )
            next_dec["version"] = disc.decision_version + 1
            await asyncio.to_thread(
                self._store.apply_coordinator_transition,
                discussion_id,
                expected_lease_generation=gen,
                now_ms=now,
                discussion_updates={
                    "decision_version": disc.decision_version + 1,
                    "decision": next_dec,
                },
            )
            return {"queued": True, "target": "all", "recorded_objection": True}

        target_seat = next((s for s in seats if s.letter == target), None)
        if target_seat is None:
            raise OmnigentError(f"Unknown seat letter: {target!r}", code=ErrorCode.NOT_FOUND)
        key = (disc.workspace_id, discussion_id, target_seat.letter)
        self._pending_interjections.setdefault(key, []).append(clean_text)
        return {"queued": True, "target": target_seat.letter}

    async def answer_ask(
        self,
        discussion_id: str,
        *,
        ask_id: str,
        choice: str,
        rounds: int | None = None,
        minutes: int | None = None,
        user_id: str | None = None,
        answered_card_elicitation_id: str | None = None,
    ) -> tuple[DiscussionAskRecord, DiscussionRecord]:
        """Validate changed-axis extension arithmetic, resolve ask idempotently, and resume."""
        if choice not in ALLOWED_ANSWER_CHOICES:
            raise OmnigentError(
                f"Unsupported ask choice: {choice!r}", code=ErrorCode.INVALID_INPUT
            )

        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        ask = await asyncio.to_thread(self._store.get_ask, discussion_id, ask_id)
        if ask is None:
            raise OmnigentError("Discussion ask not found", code=ErrorCode.NOT_FOUND)
        if ask.status.wire == "answered":
            if ask.card_elicitation_id and ask.card_elicitation_id != answered_card_elicitation_id:
                await self._ask_manager.retire_card(
                    disc.starting_session_id, ask.card_elicitation_id
                )
            return ask, disc
        if disc.status != DiscussionStatus.ASKING or disc.open_ask_id != ask_id:
            raise OmnigentError("Ask is no longer open", code=ErrorCode.CONFLICT)

        now = self._clock_ms()
        if choice == "wrap_up":
            gen = await asyncio.to_thread(
                self._store.claim_or_renew_lease,
                discussion_id,
                owner=self._worker_id,
                ttl_s=_LEASE_TTL_S,
                now_ms=now,
            )
            if gen is None:
                raise OmnigentError("Could not acquire lease", code=ErrorCode.CONFLICT)
            res = await asyncio.to_thread(
                self._store.record_ask_answer,
                discussion_id=discussion_id,
                ask_id=ask_id,
                choice=choice,
                rounds=0,
                minutes=0,
                now_ms=now,
                discussion_updates={"open_ask_id": None},
            )
            if res is None:
                latest_ask = await asyncio.to_thread(self._store.get_ask, discussion_id, ask_id)
                latest_disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
                assert latest_ask is not None and latest_disc is not None
                if (
                    latest_ask.status != AskStatus.OPEN
                    and latest_ask.card_elicitation_id
                    and latest_ask.card_elicitation_id != answered_card_elicitation_id
                ):
                    await self._ask_manager.retire_card(
                        latest_disc.starting_session_id, latest_ask.card_elicitation_id
                    )
                return latest_ask, latest_disc
            ans_ask, upd_disc = res
            if (
                ans_ask.card_elicitation_id
                and ans_ask.card_elicitation_id != answered_card_elicitation_id
            ):
                await self._ask_manager.retire_card(
                    upd_disc.starting_session_id, ans_ask.card_elicitation_id
                )
            closed = await self._enter_closing(
                upd_disc, gen=gen, reason="user_wrap_up", now_ms=now
            )
            return ans_ask, closed

        add_rounds, add_minutes = resolve_and_validate_ask_extension(
            disc, choice=choice, rounds=rounds, minutes=minutes
        )

        new_max_rounds = disc.max_rounds + add_rounds
        new_max_time_s = disc.max_time_s + 60 * add_minutes
        remaining_limits = set()
        if (disc.round + 1) > new_max_rounds and "rounds" in disc.hit_limits:
            remaining_limits.add("rounds")
        if disc.clock_checkpoint_s >= new_max_time_s and "time" in disc.hit_limits:
            remaining_limits.add("time")

        next_extensions = list(disc.extensions)
        next_extensions.append(
            {
                "choice": choice,
                "rounds": add_rounds,
                "minutes": add_minutes,
                "at": now,
                "by": user_id,
            }
        )
        updates: dict[str, Any] = {
            "max_rounds": new_max_rounds,
            "max_time_s": new_max_time_s,
            "extensions": next_extensions,
            "hit_limits": remaining_limits,
            "open_ask_id": None,
        }
        if not remaining_limits:
            updates["status"] = DiscussionStatus.RUNNING
            updates["last_clock_tick_ms"] = now
        result = await asyncio.to_thread(
            self._store.record_ask_answer,
            discussion_id=discussion_id,
            ask_id=ask_id,
            choice=choice,
            rounds=add_rounds,
            minutes=add_minutes,
            now_ms=now,
            discussion_updates=updates,
        )
        if result is None:
            latest_ask = await asyncio.to_thread(self._store.get_ask, discussion_id, ask_id)
            latest_disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
            assert latest_ask is not None and latest_disc is not None
            if (
                latest_ask.status != AskStatus.OPEN
                and latest_ask.card_elicitation_id
                and latest_ask.card_elicitation_id != answered_card_elicitation_id
            ):
                await self._ask_manager.retire_card(
                    latest_disc.starting_session_id, latest_ask.card_elicitation_id
                )
            return latest_ask, latest_disc
        ans_ask, upd_disc = result
        if (
            ans_ask.card_elicitation_id
            and ans_ask.card_elicitation_id != answered_card_elicitation_id
        ):
            await self._ask_manager.retire_card(
                upd_disc.starting_session_id, ans_ask.card_elicitation_id
            )
        if remaining_limits:
            # Re-open a renewed ask for the remaining unlifted axis/axes.
            await asyncio.to_thread(
                self._store.open_ask,
                discussion_id=discussion_id,
                starting_session_id=upd_disc.starting_session_id,
                hit_limits=sorted(remaining_limits),
                now_ms=now,
            )
            refreshed = await asyncio.to_thread(self._store.get_discussion, discussion_id)
            target_disc = refreshed or upd_disc
            await self._ask_manager.ensure_card_for_open_ask(target_disc, now_ms=now)
            return ans_ask, target_disc

        if upd_disc.deferred_transition != DeferredTransition.NONE:
            gen = await asyncio.to_thread(
                self._store.claim_or_renew_lease,
                discussion_id,
                owner=self._worker_id,
                ttl_s=_LEASE_TTL_S,
                now_ms=now,
            )
            if gen is not None:
                executed = await self._execute_deferred_transition(upd_disc, gen=gen, now_ms=now)
                return ans_ask, executed
        return ans_ask, upd_disc

    async def handle_contribute(
        self,
        *,
        discussion_id: str,
        session_id: str,
        turn_token: str,
        stance: str,
        text: str,
        cites: Sequence[str] = (),
        ops: Sequence[dict[str, Any]] = (),
        evidence_refs: Sequence[dict[str, str]] = (),
        wake_id: str | None = None,
        caller_runner_id: str | None = None,
    ) -> DiscussionContributionRecord:
        """Accept a seat's contribution if wake/turn/status fence matches, else log provenance."""
        now = self._clock_ms()
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)
        seat = next((s for s in seats if s.session_id == session_id), None)
        if seat is None:
            raise OmnigentError("Caller session is not a seat", code=ErrorCode.FORBIDDEN)

        if stance not in _ALLOWED_STANCES_CONTRIBUTE:
            raise OmnigentError(f"Unsupported stance: {stance!r}", code=ErrorCode.INVALID_INPUT)

        wake = (
            await asyncio.to_thread(self._store.get_wake, seat.active_wake_id)
            if seat.active_wake_id is not None
            else None
        )
        rejection_reason: str | None = None
        if disc.status in (DiscussionStatus.CLOSING, DiscussionStatus.ADJOURNED):
            rejection_reason = f"discussion_{disc.status.wire}"
        elif wake is None or wake.state != WakeState.LIVE:
            rejection_reason = "no_live_wake"
        elif wake_id is not None and wake.wake_id != wake_id:
            rejection_reason = "stale_wake_id"
        elif (
            caller_runner_id is not None
            and wake.runner_id is not None
            and wake.runner_id != caller_runner_id
        ):
            rejection_reason = "runner_mismatch"
        elif wake.turn_token != turn_token:
            rejection_reason = "stale_turn_token"
        elif wake.turn_phase not in (WakeTurnPhase.MEMBER, WakeTurnPhase.INTERJECT):
            rejection_reason = f"wrong_turn_phase:{wake.turn_phase.wire}"

        if rejection_reason is not None:
            await asyncio.to_thread(
                self._store.record_late_submission,
                discussion_id=discussion_id,
                starting_session_id=disc.starting_session_id,
                seat_letter=seat.letter,
                wake_id=seat.active_wake_id,
                tool_name="sys_discussion_contribute",
                reason=rejection_reason,
                payload={"stance": stance, "text_len": len(text)},
                now_ms=now,
            )
            raise OmnigentError(
                f"Contribution refused: {rejection_reason}", code=ErrorCode.CONFLICT
            )

        assert wake is not None
        await self._validate_evidence_cites(discussion_id, cites)
        for op in ops:
            op_cites = op.get("cites") if isinstance(op, dict) else None
            if isinstance(op_cites, (list, tuple)):
                await self._validate_evidence_cites(discussion_id, [str(c) for c in op_cites])

        saved_ev_ids: list[str] = []
        for ref in evidence_refs:
            item_id = str(ref.get("item_id") or "")
            kind = str(ref.get("kind") or "other")
            ev = await asyncio.to_thread(
                derive_and_save_evidence,
                discussion_id=discussion_id,
                starting_session_id=disc.starting_session_id,
                seat_letter=seat.letter,
                seat_session_id=session_id,
                round_num=wake.round,
                active_response_id=wake.response_id or "",
                item_id=item_id,
                kind=kind,
                now_ms=now,
                discussion_store=self._store,
                conversation_store=self._conversations,
            )
            saved_ev_ids.append(ev.evidence_id)

        next_dec, _changed = _apply_record_ops(
            disc.decision,
            ops,
            by_seat=seat.letter,
            round_num=wake.round,
            apply_non_raise=False,
        )
        # Non-raise ops stay attached to contribution; raise ops apply immediately.
        updates: dict[str, Any] = {}
        if _changed:
            next_dec["version"] = disc.decision_version + 1
            updates["decision_version"] = disc.decision_version + 1
            updates["decision"] = next_dec

        all_cites = list(dict.fromkeys([*cites, *saved_ev_ids]))
        return await asyncio.to_thread(
            self._store.record_contribution,
            discussion_id=discussion_id,
            starting_session_id=disc.starting_session_id,
            seat_letter=seat.letter,
            round_num=wake.round,
            wake_id=wake.wake_id,
            turn_token=turn_token,
            stance=Stance.from_wire(stance),
            text=text,
            cites=all_cites,
            ops=list(ops),
            tool_call_refs=saved_ev_ids,
            now_ms=now,
            seat_next_state=SeatState.DONE,
            discussion_updates=updates or None,
        )

    async def _validate_evidence_cites(self, discussion_id: str, cites: Sequence[str]) -> None:
        for raw_cite in cites:
            m = _EVIDENCE_ID_RE.fullmatch(raw_cite)
            if m is None:
                raise OmnigentError(
                    f"Invalid evidence citation: {raw_cite!r}", code=ErrorCode.INVALID_INPUT
                )
            ev_num = int(m.group(1))
            ev = await asyncio.to_thread(self._store.get_evidence, discussion_id, ev_num)
            if ev is None or ev.artifact_state != ArtifactState.COMMITTED:
                raise OmnigentError(
                    f"Unknown evidence citation: {raw_cite!r}", code=ErrorCode.INVALID_INPUT
                )

    async def handle_moderate(
        self,
        *,
        discussion_id: str,
        session_id: str,
        turn_token: str,
        phase: str,
        ops: Sequence[dict[str, Any]] = (),
        owes: dict[str, str] | None = None,
        closing_summary: dict[str, Any] | None = None,
        wake_id: str | None = None,
        caller_runner_id: str | None = None,
    ) -> DiscussionRecord:
        """Accept moderator synthesis or closing turn under single transition table."""
        now = self._clock_ms()
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)
        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)
        mod = next((s for s in seats if s.session_id == session_id), None)
        if mod is None or mod.role != SeatRole.MODERATOR:
            raise OmnigentError("Only the moderator seat may moderate", code=ErrorCode.FORBIDDEN)

        wake = (
            await asyncio.to_thread(self._store.get_wake, mod.active_wake_id)
            if mod.active_wake_id is not None
            else None
        )
        expected_phase = (
            WakeTurnPhase.SYNTHESIS
            if phase == "synthesis"
            else WakeTurnPhase.CLOSING
            if phase == "closing"
            else None
        )
        rejection_reason: str | None = None
        if expected_phase is None:
            rejection_reason = f"invalid_phase:{phase}"
        elif disc.status == DiscussionStatus.ADJOURNED:
            rejection_reason = "discussion_adjourned"
        elif expected_phase == WakeTurnPhase.SYNTHESIS and disc.status == DiscussionStatus.CLOSING:
            rejection_reason = "discussion_closing"
        elif expected_phase == WakeTurnPhase.CLOSING and disc.status != DiscussionStatus.CLOSING:
            rejection_reason = f"not_closing:{disc.status.wire}"
        elif wake is None or wake.state != WakeState.LIVE:
            rejection_reason = "no_live_wake"
        elif wake_id is not None and wake.wake_id != wake_id:
            rejection_reason = "stale_wake_id"
        elif (
            caller_runner_id is not None
            and wake.runner_id is not None
            and wake.runner_id != caller_runner_id
        ):
            rejection_reason = "runner_mismatch"
        elif wake.turn_token != turn_token:
            rejection_reason = "stale_turn_token"
        elif wake.turn_phase != expected_phase:
            rejection_reason = f"wrong_turn_phase:{wake.turn_phase.wire}"

        if rejection_reason is not None:
            await asyncio.to_thread(
                self._store.record_late_submission,
                discussion_id=discussion_id,
                starting_session_id=disc.starting_session_id,
                seat_letter=mod.letter,
                wake_id=mod.active_wake_id,
                tool_name="sys_discussion_moderate",
                reason=rejection_reason,
                payload={"phase": phase},
                now_ms=now,
            )
            raise OmnigentError(f"Moderation refused: {rejection_reason}", code=ErrorCode.CONFLICT)

        assert wake is not None and expected_phase is not None
        if expected_phase == WakeTurnPhase.CLOSING:
            evidence_page = await asyncio.to_thread(
                self._store.list_evidence, discussion_id, limit=200
            )
            ev_ids = [ev.evidence_id for ev in evidence_page.items]
            summary_dict = (
                _validate_closing_summary(closing_summary, ev_ids=ev_ids)
                if closing_summary is not None
                else _assemble_summary(disc, seats, ev_ids, auto_assembled=False)
            )
            summary_dict["evidence_ids"] = ev_ids
            summary_dict["auto_assembled"] = False
            await asyncio.to_thread(
                self._store.record_contribution,
                discussion_id=discussion_id,
                starting_session_id=disc.starting_session_id,
                seat_letter=mod.letter,
                round_num=disc.round,
                wake_id=wake.wake_id,
                turn_token=turn_token,
                stance=Stance.SYNTHESIS,
                text="Closing summary recorded.",
                cites=ev_ids,
                ops=[],
                tool_call_refs=[],
                now_ms=now,
                seat_next_state=SeatState.DONE,
            )
            gen = await asyncio.to_thread(
                self._store.claim_or_renew_lease,
                discussion_id,
                owner=self._worker_id,
                ttl_s=_LEASE_TTL_S,
                now_ms=now,
            )
            if gen is None:
                raise OmnigentError("Could not claim lease for closing", code=ErrorCode.CONFLICT)
            adj = await asyncio.to_thread(
                self._store.apply_coordinator_transition,
                discussion_id,
                expected_lease_generation=gen,
                now_ms=now,
                discussion_updates={
                    "status": DiscussionStatus.ADJOURNED,
                    "summary": summary_dict,
                    "auto_assembled": False,
                    "adjourned_at": now,
                    "last_clock_tick_ms": None,
                },
                ensure_obligations=True,
                release_active_guards=True,
            )
            if adj is None:
                raise OmnigentError("Closing transition conflicted", code=ErrorCode.CONFLICT)
            await route_summary_cards(
                adj, seats, summary_dict, conversation_store=self._conversations
            )
            await self._archive_created_seats(seats)
            self._notify_focus_release(disc=adj, seats=seats)
            return adj

        member_letters = {s.letter for s in seats if s.role == SeatRole.MEMBER}
        if owes is not None:
            for k, v in owes.items():
                if k not in member_letters or not isinstance(v, str):
                    raise OmnigentError(
                        f"Invalid synthesis owes target: {k!r}", code=ErrorCode.INVALID_INPUT
                    )
        for op in ops:
            op_cites = op.get("cites") if isinstance(op, dict) else None
            if isinstance(op_cites, (list, tuple)):
                await self._validate_evidence_cites(discussion_id, [str(c) for c in op_cites])

        # Synthesis phase: record contribution & mark wake settled cleanly.
        await asyncio.to_thread(
            self._store.record_contribution,
            discussion_id=discussion_id,
            starting_session_id=disc.starting_session_id,
            seat_letter=mod.letter,
            round_num=wake.round,
            wake_id=wake.wake_id,
            turn_token=turn_token,
            stance=Stance.SYNTHESIS,
            text="Synthesis submitted.",
            cites=[],
            ops=list(ops),
            tool_call_refs=[],
            now_ms=now,
            seat_next_state=SeatState.READY,
        )

        # Queued non-raise ops from round contributions + moderator ops.
        contribs = await asyncio.to_thread(
            self._store.list_contributions, discussion_id, limit=200
        )
        queued_ops: list[dict[str, Any]] = []
        for c in contribs.items:
            if c.round == wake.round and c.wake_id != wake.wake_id:
                queued_ops.extend(c.ops)
        queued_ops.extend(ops)

        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            discussion_id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
        )
        if gen is None:
            raise OmnigentError("Could not acquire coordinator lease", code=ErrorCode.CONFLICT)
        refreshed = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if refreshed is None:
            raise OmnigentError("Discussion not found", code=ErrorCode.NOT_FOUND)

        if refreshed.status in (DiscussionStatus.PAUSED, DiscussionStatus.ASKING):
            next_dec, changed = _apply_record_ops(
                refreshed.decision,
                queued_ops,
                by_seat=mod.letter,
                round_num=wake.round,
                apply_non_raise=True,
            )
            next_ver = refreshed.decision_version + 1
            next_dec["version"] = next_ver
            updated = await asyncio.to_thread(
                self._store.apply_coordinator_transition,
                discussion_id,
                expected_lease_generation=gen,
                now_ms=now,
                discussion_updates={
                    "decision_version": next_ver,
                    "decision": next_dec,
                    "consecutive_skipped_syntheses": 0,
                    "consecutive_no_change": 0 if changed else refreshed.consecutive_no_change + 1,
                    "pending_owes": dict(owes or {}),
                    "deferred_transition": DeferredTransition.POST_SYNTHESIS,
                },
            )
            return updated or refreshed

        return await self._run_synthesis_transition_table(
            refreshed,
            gen=gen,
            ops_to_apply=queued_ops,
            owes=owes,
            skipped=False,
            now_ms=now,
        )

    async def tick_discussion(self, discussion_id: str) -> DiscussionRecord | None:
        """Advance one discussion step under CAS lease."""
        now = self._clock_ms()
        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            discussion_id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
        )
        if gen is None:
            return None
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None or disc.status in (DiscussionStatus.SETUP, DiscussionStatus.ADJOURNED):
            return disc

        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)

        if disc.status == DiscussionStatus.STARTING:
            disc = await self._tick_starting(disc, seats, gen=gen, now_ms=now)
            if disc is None or disc.status != DiscussionStatus.RUNNING:
                return disc
            seats = await asyncio.to_thread(self._store.list_seats, discussion_id)

        if disc.status in (DiscussionStatus.PAUSED, DiscussionStatus.ASKING):
            await self._settle_expired_wakes_without_retry(disc, seats, gen=gen, now_ms=now)
            await self._deliver_due_interjections(disc, seats, now_ms=now)
            latest_disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
            if latest_disc is not None and latest_disc.status == DiscussionStatus.ASKING:
                await self._ask_manager.ensure_card_for_open_ask(latest_disc, now_ms=now)
            return latest_disc

        if disc.status == DiscussionStatus.CLOSING:
            return await self._tick_closing(disc, seats, gen=gen, now_ms=now)

        # RUNNING: run deferred transitions first if resuming from paused/asking.
        if disc.deferred_transition in (
            DeferredTransition.POST_SYNTHESIS,
            DeferredTransition.FALLBACK_SYNTHESIS,
            DeferredTransition.ADVANCE_ROUND,
        ):
            return await self._execute_deferred_transition(disc, gen=gen, now_ms=now)

        ckpt_s, elapsed_ms, tick_ms = _accumulate_clock(disc, now_ms=now)
        if ckpt_s >= disc.max_time_s:
            return await self._handle_limit(
                disc,
                gen=gen,
                hit_limits={"time"},
                pending_owes={s.letter: (s.owes_reason or "turn") for s in seats if s.owes_round},
                deferred_transition=DeferredTransition.WAKE_REMAINING_MEMBERS,
                ckpt_s=ckpt_s,
                elapsed_ms=elapsed_ms,
                now_ms=now,
            )

        await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now,
            discussion_updates={
                "clock_checkpoint_s": ckpt_s,
                "clock_elapsed_ms": elapsed_ms,
                "last_clock_tick_ms": tick_ms,
            },
        )
        await self._deliver_due_interjections(disc, seats, now_ms=now)

        # Expire any live wakes past turn_timeout, retrying once before GAP.
        await self._handle_running_timeouts(disc, seats, now_ms=now)

        # Reload after timeout / contribution settlement.
        disc = await asyncio.to_thread(self._store.get_discussion, discussion_id)
        if disc is None or disc.status != DiscussionStatus.RUNNING:
            return disc
        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)
        members = [s for s in seats if s.role == SeatRole.MEMBER]

        # Dispatch owing members that are ready and have no active wake (2-attempt cap).
        for member in members:
            if (
                member.owes_round
                and member.state not in (SeatState.GAP, SeatState.DONE, SeatState.SPEAKING)
                and member.active_wake_id is None
            ):
                attempt_no = await self._next_attempt_no(disc.id, member.letter, disc.round)
                dispatched_member = None
                if attempt_no <= 2:
                    dispatched_member = await self._dispatcher.dispatch_wake(
                        discussion=disc,
                        seat=member,
                        all_seats=seats,
                        turn_phase=WakeTurnPhase.MEMBER,
                        attempt_no=attempt_no,
                        deadline_at=now + disc.settings.turn_timeout_s * 1000,
                        now_ms=now,
                    )
                if attempt_no > 2 or (
                    dispatched_member is None
                    and await self._next_attempt_no(disc.id, member.letter, disc.round) > 2
                ):
                    await asyncio.to_thread(
                        self._store.apply_coordinator_transition,
                        disc.id,
                        expected_lease_generation=gen,
                        now_ms=now,
                        seat_updates=[
                            (
                                member.letter,
                                {
                                    "state": SeatState.GAP,
                                    "owes_round": False,
                                    "active_wake_id": None,
                                    "owes_reason": "dispatch_failed",
                                },
                            )
                        ],
                    )

        # Re-read seats to decide round synthesis vs all-member-gap.
        seats = await asyncio.to_thread(self._store.list_seats, discussion_id)
        members = [s for s in seats if s.role == SeatRole.MEMBER]
        if any(m.owes_round or m.active_wake_id is not None for m in members):
            return await asyncio.to_thread(self._store.get_discussion, discussion_id)

        contribs = await asyncio.to_thread(self._store.list_contributions, disc.id, limit=200)
        round_member_contribs = [
            c
            for c in contribs.items
            if c.round == disc.round and c.seat_letter != _moderator_letter(seats)
        ]
        if not round_member_contribs:
            return await self._enter_closing(disc, gen=gen, reason="seats_unavailable", now_ms=now)

        mod = next((s for s in seats if s.role == SeatRole.MODERATOR), None)
        if mod is None or mod.state == SeatState.GAP:
            return await self._run_synthesis_fallback(disc, seats, gen=gen, now_ms=now)
        if mod.active_wake_id is None:
            mod_attempt = await self._next_attempt_no(
                disc.id, mod.letter, disc.round, phase=WakeTurnPhase.SYNTHESIS
            )
            dispatched_mod = None
            if mod_attempt <= 2:
                dispatched_mod = await self._dispatcher.dispatch_wake(
                    discussion=disc,
                    seat=mod,
                    all_seats=seats,
                    turn_phase=WakeTurnPhase.SYNTHESIS,
                    attempt_no=mod_attempt,
                    deadline_at=now + disc.settings.turn_timeout_s * 1000,
                    now_ms=now,
                )
            if mod_attempt > 2 or (
                dispatched_mod is None
                and await self._next_attempt_no(
                    disc.id, mod.letter, disc.round, phase=WakeTurnPhase.SYNTHESIS
                )
                > 2
            ):
                return await self._run_synthesis_fallback(disc, seats, gen=gen, now_ms=now)
        return await asyncio.to_thread(self._store.get_discussion, discussion_id)

    async def adjourn_on_feature_disabled_pass(self, *, batch_limit: int = 200) -> tuple[int, int]:
        """Adjourn active discussions across workspaces; return ``(adjourned, remaining)``."""
        now = self._clock_ms()
        count = 0
        cursor: str | None = None
        active_statuses = (
            DiscussionStatus.SETUP,
            DiscussionStatus.STARTING,
            DiscussionStatus.RUNNING,
            DiscussionStatus.PAUSED,
            DiscussionStatus.ASKING,
            DiscussionStatus.CLOSING,
        )
        while True:
            page = await asyncio.to_thread(
                self._store.sweep_discussions_all_workspaces,
                statuses=active_statuses,
                limit=batch_limit,
                after=cursor,
            )
            for ws_id, did in page.items:
                with workspace_scope(ws_id):
                    gen = await asyncio.to_thread(
                        self._store.claim_or_renew_lease,
                        did,
                        owner=self._worker_id,
                        ttl_s=_LEASE_TTL_S,
                        now_ms=now,
                    )
                    if gen is None:
                        continue
                    seats = await asyncio.to_thread(self._store.list_seats, did)
                    disc = await asyncio.to_thread(self._store.get_discussion, did)
                    if disc is None or disc.status == DiscussionStatus.ADJOURNED:
                        continue
                    ev_page = await asyncio.to_thread(self._store.list_evidence, did, limit=200)
                    summary = _assemble_summary(
                        disc, seats, [e.evidence_id for e in ev_page.items], auto_assembled=True
                    )
                    open_card_eid: str | None = None
                    if disc.open_ask_id is not None:
                        open_ask = await asyncio.to_thread(
                            self._store.get_ask, did, disc.open_ask_id
                        )
                        open_card_eid = open_ask.card_elicitation_id if open_ask else None
                    res = await asyncio.to_thread(
                        self._store.apply_coordinator_transition,
                        did,
                        expected_lease_generation=gen,
                        now_ms=now,
                        discussion_updates={
                            "status": DiscussionStatus.ADJOURNED,
                            "stop_reason": "feature_disabled",
                            "summary": summary,
                            "auto_assembled": True,
                            "adjourned_at": now,
                            "last_clock_tick_ms": None,
                        },
                        ensure_obligations=True,
                        release_active_guards=True,
                        supersede_open_ask=disc.open_ask_id is not None,
                    )
                    if res is not None:
                        if open_card_eid:
                            await self._ask_manager.retire_card(
                                res.starting_session_id, open_card_eid
                            )
                        await route_summary_cards(
                            res, seats, summary, conversation_store=self._conversations
                        )
                        count += 1
                        await self._archive_created_seats(seats)
                        self._notify_focus_release(disc=res, seats=seats)
            if not page.has_more:
                break
            cursor = page.next_cursor
        rem = await asyncio.to_thread(
            self._store.sweep_discussions_all_workspaces,
            statuses=active_statuses,
            limit=batch_limit,
        )
        return count, len(rem.items)

    async def adjourn_on_feature_disabled_sweep(self, *, batch_limit: int = 200) -> int:
        """Sweep all workspaces and adjourn active discussions when Feature.DISCUSSIONS is off."""
        count, _remaining = await self.adjourn_on_feature_disabled_pass(batch_limit=batch_limit)
        return count

    async def adjourn_for_starter_archive(
        self, starting_session_id: str
    ) -> DiscussionRecord | None:
        """End any active discussion owned by *starting_session_id* on starter archive."""
        return await self._adjourn_for_starter_lifecycle(
            starting_session_id, reason="starter_archived"
        )

    async def prepare_starter_delete(self, session_ids: Sequence[str]) -> None:
        """Adjourn active discussions, set delete fences, and open empty release obligations."""
        now = self._clock_ms()
        active_starters = await asyncio.to_thread(
            self._store.list_active_starters_for_sessions, session_ids
        )
        for sid in active_starters:
            await self._adjourn_for_starter_lifecycle(
                sid, reason="starter_deleted", fence_delete=True
            )
        owned_dids: list[str] = []
        for _ in range(4):
            fenced_batch, still_active = await asyncio.to_thread(
                self._store.fence_discussions_for_starters, session_ids, now_ms=now
            )
            owned_dids.extend(fenced_batch)
            if not still_active:
                break
            for sid in still_active:
                await self._adjourn_for_starter_lifecycle(
                    sid, reason="starter_deleted", fence_delete=True
                )
        else:
            raise OmnigentError(
                "Concurrent discussions are still active on deleted session subtree",
                code=ErrorCode.CONFLICT,
            )
        unique_dids = list(dict.fromkeys(owned_dids))
        if not unique_dids:
            return
        focus_drainer = (
            getattr(self._app.state, "discussion_focus_drainer", None)
            if self._app is not None
            else None
        )
        if focus_drainer is not None:
            await focus_drainer(unique_dids)
        unresolved = await asyncio.to_thread(
            self._store.list_unresolved_obligations_for_discussions, unique_dids
        )
        for ob in unresolved:
            draining = await asyncio.to_thread(
                self._store.transition_obligation_draining,
                ob.session_id,
                discussion_id=ob.discussion_id,
                now_ms=now,
            )
            if draining is not None:
                await asyncio.to_thread(
                    self._store.atomic_open_obligation_if_empty,
                    ob.session_id,
                    expected_fence_generation=draining.fence_generation,
                    now_ms=now,
                )

    async def _adjourn_for_starter_lifecycle(
        self, starting_session_id: str, *, reason: str, fence_delete: bool = False
    ) -> DiscussionRecord | None:
        disc = await asyncio.to_thread(
            self._store.get_active_discussion_by_starter, starting_session_id
        )
        if disc is None or disc.status == DiscussionStatus.ADJOURNED:
            return None
        now = self._clock_ms()
        gen = await asyncio.to_thread(
            self._store.claim_or_renew_lease,
            disc.id,
            owner=self._worker_id,
            ttl_s=_LEASE_TTL_S,
            now_ms=now,
            force=True,
        )
        if gen is None:
            return None
        latest = await asyncio.to_thread(self._store.get_discussion, disc.id)
        if latest is None or latest.status == DiscussionStatus.ADJOURNED:
            return latest
        seats = await asyncio.to_thread(self._store.list_seats, disc.id)
        wakes = await asyncio.to_thread(self._store.list_wakes, disc.id, limit=200)
        for w in wakes.items:
            if w.state in (WakeState.INTENT, WakeState.LIVE):
                await self._dispatcher.interrupt_wake(w, now_ms=now)
        ev_page = await asyncio.to_thread(self._store.list_evidence, disc.id, limit=200)
        ckpt_s, elapsed_ms, _ = _accumulate_clock(latest, now_ms=now)
        summary = _assemble_summary(
            latest, seats, [e.evidence_id for e in ev_page.items], auto_assembled=True
        )
        seat_updates = [
            (s.letter, {"owes_round": False, "active_wake_id": None})
            for s in seats
            if s.owes_round or s.active_wake_id is not None
        ]
        updates: dict[str, Any] = {
            "status": DiscussionStatus.ADJOURNED,
            "stop_reason": reason,
            "summary": summary,
            "auto_assembled": True,
            "clock_checkpoint_s": ckpt_s,
            "clock_elapsed_ms": elapsed_ms,
            "adjourned_at": now,
            "last_clock_tick_ms": None,
        }
        if fence_delete:
            updates["delete_fenced_at"] = now
        open_card_eid: str | None = None
        if latest.open_ask_id is not None:
            open_ask = await asyncio.to_thread(self._store.get_ask, disc.id, latest.open_ask_id)
            open_card_eid = open_ask.card_elicitation_id if open_ask else None
        updated = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now,
            discussion_updates=updates,
            seat_updates=seat_updates,
            ensure_obligations=True,
            release_active_guards=True,
            supersede_open_ask=latest.open_ask_id is not None,
        )
        if updated is not None:
            if open_card_eid:
                await self._ask_manager.retire_card(updated.starting_session_id, open_card_eid)
            await self._archive_created_seats(seats)
            self._notify_focus_release(disc=updated, seats=seats)
        return updated

    async def _archive_created_seats(self, seats: Sequence[DiscussionSeatRecord]) -> None:
        """Archive discussion-created child sessions at adjourn (D5)."""
        created_ids = [
            s.session_id
            for s in seats
            if s.origin == SeatOrigin.CREATED and s.session_id is not None
        ]
        if not created_ids:
            return
        app = self._app or getattr(self._dispatcher, "_app", None)
        for sid in created_ids:
            try:
                conv = await asyncio.to_thread(self._conversations.get_conversation, sid)
                if conv is None or conv.archived:
                    continue
                if app is not None:
                    from omnigent.server.routes.sessions.routes_core import (
                        apply_session_archive_transition,
                    )
                    from omnigent.server.schemas import UpdateSessionRequest

                    await apply_session_archive_transition(
                        SimpleNamespace(headers={}, app=app),  # type: ignore[arg-type]
                        conv,
                        UpdateSessionRequest(
                            archived=True,
                            stop_when_idle=True,
                            keep_worktree=True,
                        ),
                        self._conversations,
                        self._permissions,
                        getattr(app.state, "runner_router", None),
                    )
                else:
                    await asyncio.to_thread(
                        self._conversations.update_conversation_with_changes,
                        sid,
                        archived=True,
                        close_cli_on_archive=True,
                    )
            except Exception:
                _logger.warning(
                    "Archive transition failed for discussion seat %s; falling back to store",
                    sid,
                    exc_info=True,
                )
                try:
                    await asyncio.to_thread(
                        self._conversations.update_conversation_with_changes,
                        sid,
                        archived=True,
                        close_cli_on_archive=True,
                    )
                except Exception:
                    _logger.warning(
                        "Failed to archive created discussion seat %s at adjourn",
                        sid,
                        exc_info=True,
                    )

    async def reconcile_turn_end_fallback(
        self, session_id: str, final_text: str, *, status: str = "completed"
    ) -> bool:
        """Fallback for text-only seats completing a turn without calling the tool."""
        wake = await asyncio.to_thread(self._store.get_live_wake_for_session, session_id)
        if wake is None:
            return False
        now = self._clock_ms()
        if status in ("failed", "cancelled"):
            await asyncio.to_thread(
                self._store.settle_wake,
                wake.wake_id,
                target_state=WakeState.FAILED,
                seat_state=SeatState.READY,
                owes_round=None,
                now_ms=now,
            )
            return True
        if wake.turn_phase not in (WakeTurnPhase.MEMBER, WakeTurnPhase.INTERJECT):
            return False
        clean_text = final_text.strip() or "(no text returned)"
        try:
            await asyncio.to_thread(
                self._store.record_contribution,
                discussion_id=wake.discussion_id,
                starting_session_id=wake.starting_session_id,
                seat_letter=wake.seat_letter,
                round_num=wake.round,
                wake_id=wake.wake_id,
                turn_token=wake.turn_token,
                stance=Stance.CLARIFY,
                text=clean_text,
                cites=(),
                ops=(),
                tool_call_refs=(),
                now_ms=now,
                seat_next_state=SeatState.DONE,
            )
            return True
        except OmnigentError:
            return False

    # ── Internal helpers ──────────────────────────────────────────────────

    async def _tick_starting(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        gen: int,
        now_ms: int,
    ) -> DiscussionRecord:
        from omnigent.server.discussions.focus import is_seat_prefocus_settled
        from omnigent.server.host_load_queue import start_allowed

        deadline = disc.created_at + disc.settings.seat_ready_timeout_s * 1000
        app = self._app or getattr(self._dispatcher, "_app", None)
        pending_updates: list[tuple[str, dict[str, Any]]] = []
        resolved_states: dict[str, SeatState] = {s.letter: s.state for s in seats}
        resolved_reasons: dict[str, str | None] = {s.letter: s.owes_reason for s in seats}
        for s in seats:
            if s.state == SeatState.HELD:
                conv = (
                    await asyncio.to_thread(self._conversations.get_conversation, s.session_id)
                    if s.session_id is not None
                    else None
                )
                if conv is None or conv.archived:
                    resolved_states[s.letter] = SeatState.GAP
                    resolved_reasons[s.letter] = "unavailable"
                    pending_updates.append(
                        (s.letter, {"state": SeatState.GAP, "owes_reason": "unavailable"})
                    )
                elif start_allowed(conv):
                    resolved_states[s.letter] = SeatState.READY
                    pending_updates.append((s.letter, {"state": SeatState.READY}))
            elif s.state == SeatState.JOINING and s.session_id is not None:
                if await is_seat_prefocus_settled(
                    s.session_id,
                    conversation_store=self._conversations,
                    app=app,
                ):
                    resolved_states[s.letter] = SeatState.READY
                    pending_updates.append((s.letter, {"state": SeatState.READY}))

        pending = [
            s for s in seats if resolved_states[s.letter] in (SeatState.HELD, SeatState.JOINING)
        ]
        if pending and now_ms < deadline:
            if pending_updates:
                res = await asyncio.to_thread(
                    self._store.apply_coordinator_transition,
                    disc.id,
                    expected_lease_generation=gen,
                    now_ms=now_ms,
                    seat_updates=pending_updates,
                )
                return res or disc
            return disc

        seat_updates: list[tuple[str, dict[str, Any]]] = []
        available: list[DiscussionSeatRecord] = []
        effective_seats: list[DiscussionSeatRecord] = []
        for s in seats:
            eff_state = resolved_states[s.letter]
            if eff_state in (SeatState.HELD, SeatState.JOINING):
                seat_updates.append((s.letter, {"state": SeatState.GAP, "owes_reason": "timeout"}))
                effective_seats.append(replace(s, state=SeatState.GAP, owes_reason="timeout"))
            elif eff_state == SeatState.GAP:
                if s.state != SeatState.GAP:
                    reason = resolved_reasons[s.letter] or "unavailable"
                    seat_updates.append(
                        (s.letter, {"state": SeatState.GAP, "owes_reason": reason})
                    )
                    effective_seats.append(replace(s, state=SeatState.GAP, owes_reason=reason))
                else:
                    effective_seats.append(s)
            else:
                if s.state != SeatState.READY:
                    seat_updates.append((s.letter, {"state": SeatState.READY}))
                effective_seats.append(replace(s, state=SeatState.READY))
                available.append(s)

        mod_ok = any(s.role == SeatRole.MODERATOR for s in available)
        member_ok = [s for s in available if s.role == SeatRole.MEMBER]
        if not mod_ok or len(member_ok) < 2:
            ev_page = await asyncio.to_thread(self._store.list_evidence, disc.id, limit=200)
            summary = _assemble_summary(
                disc, effective_seats, [e.evidence_id for e in ev_page.items], auto_assembled=True
            )
            res = await asyncio.to_thread(
                self._store.apply_coordinator_transition,
                disc.id,
                expected_lease_generation=gen,
                now_ms=now_ms,
                discussion_updates={
                    "status": DiscussionStatus.ADJOURNED,
                    "stop_reason": "seats_unavailable",
                    "summary": summary,
                    "auto_assembled": True,
                    "adjourned_at": now_ms,
                    "last_clock_tick_ms": None,
                },
                seat_updates=seat_updates,
                ensure_obligations=True,
                release_active_guards=True,
            )
            if res is not None:
                await route_summary_cards(
                    res, seats, summary, conversation_store=self._conversations
                )
                await self._archive_created_seats(seats)
            self._notify_focus_release(disc=res or disc, seats=seats)
            return res or disc

        final_seat_updates = dict(seat_updates)
        for m in member_ok:
            final_seat_updates[m.letter] = {"state": SeatState.READY, "owes_round": True}
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates={
                "status": DiscussionStatus.RUNNING,
                "round": 1,
                "last_clock_tick_ms": now_ms,
            },
            seat_updates=list(final_seat_updates.items()),
        )
        return res or disc

    async def _settle_expired_wakes_without_retry(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        gen: int,
        now_ms: int,
    ) -> None:
        del seats
        active_wakes = await asyncio.to_thread(
            self._store.list_wakes_for_scope,
            disc.id,
            states=(WakeState.INTENT, WakeState.LIVE),
            limit=200,
        )
        for w in active_wakes:
            if w.state in (WakeState.INTENT, WakeState.LIVE) and now_ms >= w.deadline_at:
                await self._dispatcher.interrupt_wake(w, now_ms=now_ms)
                if w.turn_phase == WakeTurnPhase.SYNTHESIS:
                    await asyncio.to_thread(
                        self._store.apply_coordinator_transition,
                        disc.id,
                        expected_lease_generation=gen,
                        now_ms=now_ms,
                        discussion_updates={
                            "deferred_transition": DeferredTransition.FALLBACK_SYNTHESIS,
                        },
                    )
                else:
                    await asyncio.to_thread(
                        self._store.apply_coordinator_transition,
                        disc.id,
                        expected_lease_generation=gen,
                        now_ms=now_ms,
                        seat_updates=[
                            (
                                w.seat_letter,
                                {
                                    "state": SeatState.GAP,
                                    "owes_round": False,
                                    "active_wake_id": None,
                                    "owes_reason": "timeout",
                                },
                            )
                        ],
                    )

    async def _handle_running_timeouts(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        now_ms: int,
    ) -> None:
        active_wakes = await asyncio.to_thread(
            self._store.list_wakes_for_scope,
            disc.id,
            states=(WakeState.INTENT, WakeState.LIVE),
            limit=200,
        )
        for w in active_wakes:
            if w.state == WakeState.INTENT and now_ms < w.deadline_at:
                seat = next((s for s in seats if s.letter == w.seat_letter), None)
                if seat is not None and seat.active_wake_id == w.wake_id:
                    await self._dispatcher.dispatch_wake(
                        discussion=disc,
                        seat=seat,
                        all_seats=seats,
                        turn_phase=w.turn_phase,
                        attempt_no=w.attempt_no,
                        deadline_at=w.deadline_at,
                        now_ms=now_ms,
                    )
                continue
            if w.state not in (WakeState.INTENT, WakeState.LIVE) or now_ms < w.deadline_at:
                continue
            await self._dispatcher.interrupt_wake(w, now_ms=now_ms)
            if w.attempt_no < 2:
                seat = next((s for s in seats if s.letter == w.seat_letter), None)
                if seat is not None:
                    await asyncio.to_thread(
                        self._store.settle_wake,
                        w.wake_id,
                        target_state=WakeState.FENCED,
                        seat_state=SeatState.READY,
                        owes_round=None,
                        now_ms=now_ms,
                        expected_states=(WakeState.FENCED,),
                    )
                    retried = await self._dispatcher.dispatch_wake(
                        discussion=disc,
                        seat=seat,
                        all_seats=seats,
                        turn_phase=w.turn_phase,
                        attempt_no=w.attempt_no + 1,
                        deadline_at=now_ms + disc.settings.turn_timeout_s * 1000,
                        now_ms=now_ms,
                    )
                    if (
                        retried is None
                        and await self._next_attempt_no(
                            disc.id, w.seat_letter, w.round, phase=w.turn_phase
                        )
                        > 2
                    ):
                        if w.turn_phase == WakeTurnPhase.SYNTHESIS:
                            await self._run_synthesis_fallback(
                                disc, seats, gen=disc.lease_generation, now_ms=now_ms
                            )
                        elif w.turn_phase == WakeTurnPhase.CLOSING:
                            await self._finalize_auto_closing(
                                disc, seats, gen=disc.lease_generation, now_ms=now_ms
                            )
                        else:
                            await asyncio.to_thread(
                                self._store.apply_coordinator_transition,
                                disc.id,
                                expected_lease_generation=disc.lease_generation,
                                now_ms=now_ms,
                                seat_updates=[
                                    (
                                        w.seat_letter,
                                        {
                                            "state": SeatState.GAP,
                                            "owes_round": False,
                                            "active_wake_id": None,
                                            "owes_reason": "dispatch_failed",
                                        },
                                    )
                                ],
                            )
            else:
                if w.turn_phase == WakeTurnPhase.SYNTHESIS:
                    await self._run_synthesis_fallback(
                        disc, seats, gen=disc.lease_generation, now_ms=now_ms
                    )
                elif w.turn_phase == WakeTurnPhase.CLOSING:
                    await self._finalize_auto_closing(
                        disc, seats, gen=disc.lease_generation, now_ms=now_ms
                    )
                else:
                    await asyncio.to_thread(
                        self._store.apply_coordinator_transition,
                        disc.id,
                        expected_lease_generation=disc.lease_generation,
                        now_ms=now_ms,
                        seat_updates=[
                            (
                                w.seat_letter,
                                {
                                    "state": SeatState.GAP,
                                    "owes_round": False,
                                    "active_wake_id": None,
                                    "owes_reason": "timeout",
                                },
                            )
                        ],
                    )

    async def _deliver_due_interjections(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        now_ms: int,
    ) -> None:
        for s in seats:
            key = (disc.workspace_id, disc.id, s.letter)
            queue = self._pending_interjections.get(key)
            if not queue or s.active_wake_id is not None or s.state == SeatState.GAP:
                continue
            text = queue.pop(0)
            await self._dispatcher.dispatch_wake(
                discussion=disc,
                seat=s,
                all_seats=seats,
                turn_phase=WakeTurnPhase.INTERJECT,
                attempt_no=await self._next_attempt_no(
                    disc.id, s.letter, disc.round, phase=WakeTurnPhase.INTERJECT
                ),
                deadline_at=now_ms + disc.settings.turn_timeout_s * 1000,
                now_ms=now_ms,
                interjection_text=text,
            )

    async def _execute_deferred_transition(
        self,
        disc: DiscussionRecord,
        *,
        gen: int,
        now_ms: int,
    ) -> DiscussionRecord:
        dt = disc.deferred_transition
        if dt == DeferredTransition.POST_SYNTHESIS:
            return await self._run_synthesis_transition_table(
                disc,
                gen=gen,
                ops_to_apply=[],
                owes=disc.pending_owes,
                skipped=False,
                now_ms=now_ms,
                already_accounted=True,
            )
        if dt == DeferredTransition.FALLBACK_SYNTHESIS:
            seats = await asyncio.to_thread(self._store.list_seats, disc.id)
            return await self._run_synthesis_fallback(disc, seats, gen=gen, now_ms=now_ms)
        if dt == DeferredTransition.ADVANCE_ROUND:
            return await self._advance_round(
                disc, gen=gen, owes=disc.pending_owes, updates={}, now_ms=now_ms
            )
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates={"deferred_transition": DeferredTransition.NONE},
        )
        return res or disc

    async def _run_synthesis_fallback(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        gen: int,
        now_ms: int,
    ) -> DiscussionRecord:
        contribs = await asyncio.to_thread(self._store.list_contributions, disc.id, limit=200)
        queued_ops: list[dict[str, Any]] = []
        for c in contribs.items:
            if c.round == disc.round:
                queued_ops.extend(c.ops)
        default_owes = {
            s.letter: "continue"
            for s in seats
            if s.role == SeatRole.MEMBER and s.state != SeatState.GAP
        }
        return await self._run_synthesis_transition_table(
            disc,
            gen=gen,
            ops_to_apply=queued_ops,
            owes=default_owes,
            skipped=True,
            now_ms=now_ms,
        )

    async def _run_synthesis_transition_table(
        self,
        disc: DiscussionRecord,
        *,
        gen: int,
        ops_to_apply: Sequence[dict[str, Any]],
        owes: dict[str, str] | None,
        skipped: bool,
        now_ms: int,
        already_accounted: bool = False,
    ) -> DiscussionRecord:
        """Single synthesis transition table shared by normal synthesis and failure fallback."""
        if already_accounted:
            next_ver = disc.decision_version
            next_dec = dict(disc.decision)
            skipped_count = disc.consecutive_skipped_syntheses
            no_change_count = disc.consecutive_no_change
        else:
            next_dec, changed = _apply_record_ops(
                disc.decision,
                ops_to_apply,
                by_seat="MOD",
                round_num=disc.round,
                apply_non_raise=True,
            )
            next_ver = disc.decision_version + (1 if ops_to_apply or not skipped else 0)
            next_dec["version"] = next_ver
            skipped_count = disc.consecutive_skipped_syntheses + 1 if skipped else 0
            no_change_count = 0 if changed else (disc.consecutive_no_change + 1)

        base_updates: dict[str, Any] = {
            "decision_version": next_ver,
            "decision": next_dec,
            "consecutive_skipped_syntheses": skipped_count,
            "consecutive_no_change": no_change_count,
        }

        if skipped_count >= 2:
            return await self._enter_closing(
                disc,
                gen=gen,
                reason="moderator_unavailable",
                now_ms=now_ms,
                extra_updates=base_updates,
            )

        points = next_dec.get("points") or []
        objections = next_dec.get("objections") or []
        open_objections = [o for o in objections if o.get("status") == "open"]
        if disc.settings.early_stop_resolved and len(points) >= 1 and not open_objections:
            return await self._enter_closing(
                disc, gen=gen, reason="resolved", now_ms=now_ms, extra_updates=base_updates
            )
        if disc.settings.early_stop_no_change and no_change_count >= 2:
            return await self._enter_closing(
                disc, gen=gen, reason="no_change", now_ms=now_ms, extra_updates=base_updates
            )

        ckpt_s, elapsed_ms, tick_ms = _accumulate_clock(disc, now_ms=now_ms)
        hit: set[str] = set()
        if ckpt_s >= disc.max_time_s:
            hit.add("time")
        if disc.round + 1 > disc.max_rounds:
            hit.add("rounds")
        owes_map = dict(owes or {})
        if hit:
            return await self._handle_limit(
                disc,
                gen=gen,
                hit_limits=hit,
                pending_owes=owes_map,
                deferred_transition=DeferredTransition.ADVANCE_ROUND,
                ckpt_s=ckpt_s,
                elapsed_ms=elapsed_ms,
                now_ms=now_ms,
                extra_updates=base_updates,
            )

        base_updates["clock_checkpoint_s"] = ckpt_s
        base_updates["clock_elapsed_ms"] = elapsed_ms
        base_updates["last_clock_tick_ms"] = tick_ms
        base_updates["deferred_transition"] = DeferredTransition.NONE
        base_updates["pending_owes"] = {}
        return await self._advance_round(
            disc, gen=gen, owes=owes_map, updates=base_updates, now_ms=now_ms
        )

    async def _handle_limit(
        self,
        disc: DiscussionRecord,
        *,
        gen: int,
        hit_limits: set[str],
        pending_owes: dict[str, str],
        deferred_transition: DeferredTransition,
        ckpt_s: int,
        elapsed_ms: int,
        now_ms: int,
        extra_updates: dict[str, Any] | None = None,
    ) -> DiscussionRecord:
        updates = dict(extra_updates or {})
        updates["clock_checkpoint_s"] = ckpt_s
        updates["clock_elapsed_ms"] = elapsed_ms
        updates["hit_limits"] = hit_limits
        updates["pending_owes"] = pending_owes
        updates["deferred_transition"] = deferred_transition
        updates["last_clock_tick_ms"] = None

        if disc.settings.at_limit == "cut":
            reason = (
                "limits_reached"
                if len(hit_limits) > 1
                else "round_limit"
                if "rounds" in hit_limits
                else "time_limit"
            )
            return await self._enter_closing(
                disc, gen=gen, reason=reason, now_ms=now_ms, extra_updates=updates
            )

        updates["status"] = DiscussionStatus.ASKING
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates=updates,
            open_ask_hit_limits=sorted(hit_limits),
        )
        updated = res or disc
        if updated.status == DiscussionStatus.ASKING:
            await self._ask_manager.ensure_card_for_open_ask(updated, now_ms=now_ms)
        return updated

    async def _advance_round(
        self,
        disc: DiscussionRecord,
        *,
        gen: int,
        owes: dict[str, str],
        updates: dict[str, Any],
        now_ms: int,
    ) -> DiscussionRecord:
        seats = await asyncio.to_thread(self._store.list_seats, disc.id)
        seat_updates: list[tuple[str, dict[str, Any]]] = []
        for s in seats:
            if s.role != SeatRole.MEMBER or s.state == SeatState.GAP:
                continue
            if not owes or s.letter in owes:
                seat_updates.append(
                    (
                        s.letter,
                        {
                            "state": SeatState.READY,
                            "owes_round": True,
                            "owes_reason": owes.get(s.letter, "round"),
                        },
                    )
                )
            else:
                seat_updates.append((s.letter, {"owes_round": False, "owes_reason": None}))
        next_updates = {
            **updates,
            "round": disc.round + 1,
            "deferred_transition": DeferredTransition.NONE,
            "pending_owes": {},
            "hit_limits": (),
            "status": DiscussionStatus.RUNNING,
        }
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates=next_updates,
            seat_updates=seat_updates,
        )
        return res or disc

    async def _enter_closing(
        self,
        disc: DiscussionRecord,
        *,
        gen: int,
        reason: str,
        now_ms: int,
        extra_updates: dict[str, Any] | None = None,
    ) -> DiscussionRecord:
        seats = await asyncio.to_thread(self._store.list_seats, disc.id)
        wakes = await asyncio.to_thread(self._store.list_wakes, disc.id, limit=200)
        for w in wakes.items:
            if (
                w.state in (WakeState.INTENT, WakeState.LIVE)
                and w.turn_phase != WakeTurnPhase.CLOSING
            ):
                await self._dispatcher.interrupt_wake(w, now_ms=now_ms)
        seat_updates = [
            (s.letter, {"owes_round": False, "state": SeatState.GAP if s.owes_round else s.state})
            for s in seats
            if s.role == SeatRole.MEMBER and s.owes_round
        ]
        ckpt_s, elapsed_ms, _ = _accumulate_clock(disc, now_ms=now_ms)
        open_card_eid: str | None = None
        if disc.open_ask_id is not None:
            open_ask = await asyncio.to_thread(self._store.get_ask, disc.id, disc.open_ask_id)
            open_card_eid = open_ask.card_elicitation_id if open_ask is not None else None
        updates = {
            **(extra_updates or {}),
            "status": DiscussionStatus.CLOSING,
            "stop_reason": reason,
            "clock_checkpoint_s": ckpt_s,
            "clock_elapsed_ms": elapsed_ms,
            "last_clock_tick_ms": None,
        }
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates=updates,
            seat_updates=seat_updates,
            ensure_obligations=True,
            supersede_open_ask=disc.open_ask_id is not None,
        )
        if res is None:
            return (await asyncio.to_thread(self._store.get_discussion, disc.id)) or disc
        if open_card_eid:
            await self._ask_manager.retire_card(res.starting_session_id, open_card_eid)
        return await self._tick_closing(res, seats, gen=gen, now_ms=now_ms)

    async def _tick_closing(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        gen: int,
        now_ms: int,
    ) -> DiscussionRecord:
        mod = next((s for s in seats if s.role == SeatRole.MODERATOR), None)
        if mod is None or mod.state == SeatState.GAP or disc.stop_reason == "seats_unavailable":
            return await self._finalize_auto_closing(disc, seats, gen=gen, now_ms=now_ms)
        closing_wakes = await asyncio.to_thread(
            self._store.list_wakes_for_scope,
            disc.id,
            turn_phase=WakeTurnPhase.CLOSING,
            limit=200,
        )
        live_closing = [w for w in closing_wakes if w.state in (WakeState.INTENT, WakeState.LIVE)]
        for w in live_closing:
            if now_ms >= w.deadline_at:
                await self._dispatcher.interrupt_wake(w, now_ms=now_ms)
                if w.attempt_no >= 2:
                    return await self._finalize_auto_closing(disc, seats, gen=gen, now_ms=now_ms)
            elif w.state == WakeState.INTENT and mod.active_wake_id == w.wake_id:
                await self._dispatcher.dispatch_wake(
                    discussion=disc,
                    seat=mod,
                    all_seats=seats,
                    turn_phase=WakeTurnPhase.CLOSING,
                    attempt_no=w.attempt_no,
                    deadline_at=w.deadline_at,
                    now_ms=now_ms,
                )
        closing_wakes = await asyncio.to_thread(
            self._store.list_wakes_for_scope,
            disc.id,
            turn_phase=WakeTurnPhase.CLOSING,
            limit=200,
        )
        live_closing = [w for w in closing_wakes if w.state in (WakeState.INTENT, WakeState.LIVE)]
        if not live_closing and len(closing_wakes) < 2:
            next_attempt = len(closing_wakes) + 1
            dispatched = await self._dispatcher.dispatch_wake(
                discussion=disc,
                seat=mod,
                all_seats=seats,
                turn_phase=WakeTurnPhase.CLOSING,
                attempt_no=next_attempt,
                deadline_at=now_ms + disc.settings.turn_timeout_s * 1000,
                now_ms=now_ms,
            )
            if (
                dispatched is None
                and await self._next_attempt_no(
                    disc.id, mod.letter, disc.round, phase=WakeTurnPhase.CLOSING
                )
                > 2
            ):
                return await self._finalize_auto_closing(disc, seats, gen=gen, now_ms=now_ms)
        elif not live_closing and len(closing_wakes) >= 2:
            return await self._finalize_auto_closing(disc, seats, gen=gen, now_ms=now_ms)
        return (await asyncio.to_thread(self._store.get_discussion, disc.id)) or disc

    async def _finalize_auto_closing(
        self,
        disc: DiscussionRecord,
        seats: tuple[DiscussionSeatRecord, ...],
        *,
        gen: int,
        now_ms: int,
    ) -> DiscussionRecord:
        ev_page = await asyncio.to_thread(self._store.list_evidence, disc.id, limit=200)
        summary = _assemble_summary(
            disc, seats, [e.evidence_id for e in ev_page.items], auto_assembled=True
        )
        res = await asyncio.to_thread(
            self._store.apply_coordinator_transition,
            disc.id,
            expected_lease_generation=gen,
            now_ms=now_ms,
            discussion_updates={
                "status": DiscussionStatus.ADJOURNED,
                "summary": summary,
                "auto_assembled": True,
                "adjourned_at": now_ms,
                "last_clock_tick_ms": None,
            },
            ensure_obligations=True,
            release_active_guards=True,
        )
        if res is not None:
            await route_summary_cards(res, seats, summary, conversation_store=self._conversations)
            await self._archive_created_seats(seats)
        self._notify_focus_release(disc=res or disc, seats=seats)
        return res or disc

    def _notify_focus_release(
        self,
        *,
        disc: DiscussionRecord | None = None,
        seats: tuple[DiscussionSeatRecord, ...] = (),
    ) -> None:
        app = self._app or getattr(self._dispatcher, "_app", None)
        focus_mgr = (
            getattr(app.state, "discussion_focus_manager", None) if app is not None else None
        )
        if focus_mgr is not None:
            session_ids = [s.session_id for s in seats if s.session_id and s.focus_required]
            focus_mgr.notify_active_change(
                workspace_id=disc.workspace_id if disc is not None else None,
                session_ids=session_ids,
            )

    async def _next_attempt_no(
        self,
        discussion_id: str,
        seat_letter: str,
        round_num: int,
        *,
        phase: WakeTurnPhase = WakeTurnPhase.MEMBER,
    ) -> int:
        return await asyncio.to_thread(
            self._store.next_wake_attempt_no,
            discussion_id,
            seat_letter=seat_letter,
            round_num=round_num,
            turn_phase=phase,
        )


class DiscussionSessionHooks(SessionHooks):
    """Turn-end fallback hook bridging text-only seat turns into discussion contributions."""

    def __init__(
        self,
        *,
        coordinator: DiscussionCoordinator,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._loop = loop
        self._bounds_lock = threading.Lock()
        self._capture_bounds: dict[str, tuple[int | None, str | None]] = {}

    def cost_delta(self, conversation: Any, owner_id: str | None, delta_usd: float) -> None:
        del conversation, owner_id, delta_usd

    def turn_end(self, conversation: Any, owner_id: str | None, status: str) -> None:
        del owner_id
        wake = self._coordinator._store.get_live_wake_for_session(conversation.id)
        if wake is None:
            return
        self._dispatch_fallback(conversation, status=status)

    def capture_turn_end(
        self,
        session_id: str,
        owner_id: str | None,
        store: ConversationStore,
        *,
        before_position: int | None,
        last_item_id: str | None,
        capture_current: bool = False,
    ) -> Any:
        del owner_id, capture_current
        conv = store.get_conversation(session_id)
        if conv is None:
            return None
        with self._bounds_lock:
            self._capture_bounds[session_id] = (before_position, last_item_id)
        return conv

    def stored_turn_end(
        self,
        conversation: Any,
        owner_id: str | None,
        status: str,
        store: ConversationStore,
    ) -> None:
        del owner_id
        with self._bounds_lock:
            before_position, last_item_id = self._capture_bounds.pop(conversation.id, (None, None))
        wake = self._coordinator._store.get_live_wake_for_session(conversation.id)
        if wake is None:
            return
        final_text = _extract_latest_assistant_text(
            store,
            conversation.id,
            expected_response_id=wake.response_id,
            before_position=before_position,
            last_item_id=last_item_id,
        )
        self._dispatch_fallback(conversation, status=status, final_text=final_text)

    def _dispatch_fallback(
        self,
        conversation: Any,
        *,
        status: str,
        final_text: str = "",
    ) -> None:
        async def _run() -> None:
            if await self._coordinator.reconcile_turn_end_fallback(
                conversation.id, final_text, status=status
            ):
                self._coordinator.notify()

        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                loop.create_task(_run())
            else:
                asyncio.run_coroutine_threadsafe(_run(), loop)
        else:
            coro = _run()
            try:
                asyncio.run(coro)
            except RuntimeError:
                coro.close()
                _logger.debug("Skipping fallback reconcile without event loop")


def _extract_latest_assistant_text(
    store: ConversationStore,
    session_id: str,
    *,
    expected_response_id: str | None = None,
    before_position: int | None = None,
    last_item_id: str | None = None,
) -> str:
    if expected_response_id:
        page = store.list_items(
            session_id,
            limit=20,
            order="desc",
            type="message",
            before_position=before_position,
            response_id=expected_response_id,
        )
    else:
        page = store.list_items(
            session_id,
            limit=20,
            order="desc",
            type="message",
            before_position=before_position,
        )
    seen_boundary = last_item_id is None or any(it.id == last_item_id for it in page.data)
    active_scan = last_item_id is None or not seen_boundary
    for item in page.data:
        if not active_scan:
            if item.id == last_item_id:
                active_scan = True
            else:
                continue
        if item.type != "message":
            continue
        data = item.data
        role = data.get("role") if isinstance(data, dict) else getattr(data, "role", None)
        if role != "assistant":
            continue
        blocks = (
            data.get("content") if isinstance(data, dict) else getattr(data, "content", None)
        ) or []
        parts = [
            str(b.get("text") or "")
            for b in blocks
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        if any(parts):
            return "\n".join(parts)
    return ""


def _moderator_letter(seats: Sequence[DiscussionSeatRecord]) -> str | None:
    return next((s.letter for s in seats if s.role == SeatRole.MODERATOR), None)
