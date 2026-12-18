"""Continue an admitted turn once, after a quota reset identified by its failure."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, uuid5

from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.router_refusal import (
    ROUTER_QUOTA_EXHAUSTED_CODE,
    ROUTER_UPSTREAM_BUSY_CODE,
    parse_router_refusal,
)
from omnigent.server.schemas import ErrorDetail, SessionEventInput
from omnigent.server.session_choice import quota_reset_at
from omnigent.stores.conversation_store import ConversationLabelConditionFailed, LabelGroupChange
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore

LABEL = "omnigent.quota_resume"
ACTIVE_LABEL = LABEL + ".active"
AUTOMATIC = "quota_reset"
WAITING_CODE = "quota_reset_waiting"
HANDOFF_CODE = "quota_reset_parent"
ATTENTION_CODE = "quota_reset_attention"
CONTINUE = (
    "[System: usage limit reset] Continue the interrupted task from the last confirmed step "
    "in this conversation. Check the current worktree and any recorded tool results before "
    "acting. Preserve completed work and existing approval requirements."
)
CONTINUE_BUSY = (
    "[System: upstream retry window open] Continue the interrupted task from the last confirmed "
    "step in this conversation. Check the current worktree and any recorded tool results before "
    "acting. Preserve completed work and existing approval requirements."
)
_log = logging.getLogger(__name__)
_PLAN_LIMIT = re.compile(
    r"\b(?:hit (?:your|the) (?:usage )?limit|usage limit (?:reached|exceeded))\b", re.I
)
_AG_HARNESSES = frozenset({"antigravity-native", "antigravity-acp", "ag-acp"})
_ROUTER_ENGINES = {
    "codex-native": frozenset({"codex", "cx"}),
    **dict.fromkeys(_AG_HARNESSES, frozenset({"ag"})),
}
_LIMIT_CODES = frozenset(
    {
        "budget_exhausted",
        "rate_limit_exceeded",
        ROUTER_QUOTA_EXHAUSTED_CODE,
        ROUTER_UPSTREAM_BUSY_CODE,
    }
)
_PROOF_MAX_AGE_S = 300
_RECOVERY_SWEEP_S = 120


@dataclass(frozen=True)
class Limit:
    reset_at: int | None
    reason: Literal["quota", "busy"] = "quota"


def _normalized_pool_leaf(pool: str | None, engines: frozenset[str]) -> str | None:
    if not pool:
        return None
    lowered = pool.casefold()
    for engine in engines:
        prefix = f"{engine}:"
        if lowered.startswith(prefix):
            lowered = lowered.removeprefix(prefix)
            break
    return lowered.split("/")[-1]


def classify_limit(
    harness: str | None, code: str, text: str, pool: str | None, now: float
) -> Limit | None:
    """Take timing from the same refusal. A generic rate limit cannot time a wake."""
    router = parse_router_refusal(text, now=now)
    if router is not None:
        if router.source == "ag_third_party_quota":
            if (harness or "") not in _AG_HARNESSES:
                return None
            reset = router.clears_at
            if reset is not None and now < reset:
                return Limit(math.ceil(reset), reason="quota")
            return Limit(None, reason="quota")
        if not router.is_quota and not router.auto_resumable:
            return None
        reason: Literal["quota", "busy"] = "quota" if router.is_quota else "busy"
        expected_engines = _ROUTER_ENGINES.get(harness or "", frozenset())
        engine_match = router.engine is not None and router.engine in expected_engines
        route_match = (
            engine_match
            and router.pool is not None
            and _normalized_pool_leaf(pool, expected_engines) == router.pool.casefold()
        )
        reset = router.clears_at
        has_window_or_busy = bool(router.quota_windows) if router.is_quota else True
        if route_match and has_window_or_busy and reset is not None and now < reset:
            return Limit(math.ceil(reset), reason=reason)
        return Limit(None, reason=reason)
    reset = quota_reset_at(text, now, _check_router=False)
    if reset is not None and harness in _AG_HARNESSES | {"claude-native"}:
        return Limit(math.ceil(reset), reason="quota")
    if code in _LIMIT_CODES or _PLAN_LIMIT.search(text):
        return Limit(
            None,
            reason="busy" if code == ROUTER_UPSTREAM_BUSY_CODE else "quota",
        )
    return None


@dataclass(frozen=True)
class QuotaCut:
    id: str
    binding: str
    phase: Literal["waiting", "parent", "attention", "cancelled", "claimed"]
    reset_at: int | None
    expires_at: int
    position: int | None
    owner: str
    observed_ms: int
    reason: Literal["quota", "busy"] = "quota"

    def encode(self) -> str:
        items: list[Any] = [
            self.id,
            self.binding,
            self.phase,
            self.reset_at,
            self.expires_at,
            self.position,
            self.owner,
            self.observed_ms,
        ]
        if self.reason != "quota":
            items.append(self.reason)
        return json.dumps(items, separators=(",", ":"))

    @staticmethod
    def read(raw: str | None) -> QuotaCut | None:
        if not raw:
            return None
        try:
            payload = json.loads(raw)
            if not isinstance(payload, list) or len(payload) not in {8, 9}:
                return None
            cut = QuotaCut(*payload)
            if (
                re.fullmatch(r"[0-9a-f]{32}", cut.id)
                and isinstance(cut.binding, str)
                and cut.phase in {"waiting", "parent", "attention", "cancelled", "claimed"}
                and (cut.reset_at is None or type(cut.reset_at) is int)
                and type(cut.expires_at) is int
                and (cut.position is None or type(cut.position) is int)
                and isinstance(cut.owner, str)
                and type(cut.observed_ms) is int
                and cut.reason in {"quota", "busy"}
            ):
                return cut
        except (TypeError, ValueError):
            pass
        return None

    def notice(self) -> tuple[str, str]:
        when = (
            datetime.fromtimestamp(self.reset_at, UTC).strftime("%Y-%m-%d %H:%M UTC")
            if self.reset_at is not None
            else None
        )
        if self.phase == "waiting":
            if self.reason == "busy":
                return (
                    WAITING_CODE,
                    f"Waiting for the upstream route to clear at {when}. "
                    "This session will continue once.",
                )
            return (
                WAITING_CODE,
                f"Waiting for quota to reset at {when}. This session will continue once.",
            )
        if self.phase == "parent":
            if self.reason == "busy":
                return HANDOFF_CODE, (
                    f"Upstream busy stop handed to the parent. Expected retry: {when}."
                    if when
                    else "Upstream busy stop handed to the parent. The retry time is unknown."
                )
            return HANDOFF_CODE, (
                f"Quota stop handed to the parent. Expected reset: {when}."
                if when
                else "Quota stop handed to the parent. The reset time is unknown."
            )
        if self.phase == "cancelled":
            return ATTENTION_CODE, "Automatic continuation cancelled."
        if self.phase == "claimed":
            return ATTENTION_CODE, "The continuation input has been claimed for delivery."
        if self.reason == "busy":
            return ATTENTION_CODE, (
                f"Upstream busy stop needs attention. Expected retry: {when}."
                if when
                else "Upstream busy stop needs attention. The retry time is unknown."
            )
        return ATTENTION_CODE, (
            f"Quota stop needs attention. Expected reset: {when}."
            if when
            else "Quota stop needs attention. The reset time is unknown."
        )


def _binding(conv: Conversation) -> str:
    from omnigent.server.session_choice_runtime import choice_record

    choice = choice_record(conv) or {}
    return hashlib.sha256(
        repr(
            (
                current_workspace_id(),
                conv.id,
                conv.parent_conversation_id,
                conv.host_id,
                conv.agent_id,
                conv.model_override,
                conv.harness_override,
                conv.cancel_generation,
                conv.archive_revision,
                choice.get("pool"),
                choice.get("model"),
                choice.get("agent"),
            )
        ).encode()
    ).hexdigest()[:24]


def _eligible(conv: Conversation, cut: QuotaCut) -> bool:
    from omnigent.runtime import pending_inputs
    from omnigent.server.child_idle import has_pending_card
    from omnigent.server.child_session_recovery import _restorable

    return (
        cut.binding == _binding(conv)
        and _restorable(conv)
        and not has_pending_card(conv)
        and conv.live_status in {"failed", "idle"}
        and not pending_inputs.has_pending(conv.id)
    )


def owns_wait(conv: Conversation) -> bool:
    cut = QuotaCut.read(conv.labels.get(LABEL))
    return cut is not None and cut.phase == "waiting" and cut.binding == _binding(conv)


def claim_wait(conv: Conversation, input_id: str, now: float) -> str | None:
    """Check the saved-input fence again immediately before receipt submission."""
    raw = conv.labels.get(LABEL)
    cut = QuotaCut.read(raw)
    if (
        cut is not None
        and cut.id == input_id
        and cut.phase in {"waiting", "claimed"}
        and cut.reset_at is not None
        and cut.reset_at <= now < cut.expires_at
        and _eligible(conv, cut)
    ):
        return raw
    return None


def _owner_fingerprint(user_id: str | None) -> str:
    return hashlib.sha256((user_id or "").encode()).hexdigest()[:24]


async def clear_active(store: ConversationStore, sid: str, cut: QuotaCut) -> None:
    await asyncio.to_thread(
        store.compare_and_set_label,
        sid,
        ACTIVE_LABEL,
        replace(cut, phase="waiting").encode(),
        None,
    )


async def reserve_input(
    app: Any, store: ConversationStore, conv: Conversation, input_id: str, user_id: str | None
) -> str | None:
    from omnigent.server.routes.sessions.routes_peer import effective_owner_id
    from omnigent.server.turn_recovery import recovery_allowed

    raw = claim_wait(conv, input_id, time.time())
    cut = QuotaCut.read(raw)
    if raw is None or cut is None or _owner_fingerprint(user_id) != cut.owner:
        return None
    owner = await asyncio.to_thread(
        effective_owner_id, conv, store, getattr(app.state, "permission_store", None)
    )
    if _owner_fingerprint(owner) != cut.owner or not await recovery_allowed(store, conv):
        return None
    # Cancel competes with this transition. The saved input remains recoverable
    # in the claimed phase until the normal pending-input receipt wins.
    if cut.phase == "claimed":
        return raw
    claimed = replace(cut, phase="claimed").encode()
    if await asyncio.to_thread(store.compare_and_set_label, conv.id, LABEL, raw, claimed):
        return claimed
    return None


async def cancel_wait(
    store: ConversationStore, conv: Conversation, expected_id: str | None = None
) -> QuotaCut | None:
    raw = conv.labels.get(LABEL)
    cut = QuotaCut.read(raw)
    if cut is None or cut.phase != "waiting" or expected_id not in {None, cut.id}:
        return None
    cancelled = replace(cut, phase="cancelled")
    assert raw is not None
    if not await asyncio.to_thread(
        store.compare_and_set_label, conv.id, LABEL, raw, cancelled.encode()
    ):
        return None
    await asyncio.to_thread(
        store.transition_pending_input, conv.id, cut.id, expected="in_progress", status=None
    )
    await clear_active(store, conv.id, cut)
    return cancelled


async def cancel_for_input(store: ConversationStore, sid: str) -> None:
    # A manual input supersedes either side of the reservation transition.
    while True:
        conv = await asyncio.to_thread(store.get_conversation, sid)
        raw = conv.labels.get(LABEL) if conv is not None else None
        cut = QuotaCut.read(raw)
        if raw is None or cut is None or cut.phase not in {"waiting", "claimed"}:
            return
        if await asyncio.to_thread(
            store.compare_and_set_label, sid, LABEL, raw, replace(cut, phase="cancelled").encode()
        ):
            await asyncio.to_thread(
                store.transition_pending_input, sid, cut.id, expected="in_progress", status=None
            )
            await clear_active(store, sid, cut)
            return


class QuotaResumes:
    def __init__(self, store: ConversationStore) -> None:
        self.store = store
        self.timers: dict[tuple[int, str], asyncio.Task[None]] = {}
        self.backstop: asyncio.Task[None] | None = None
        self._app: Any = None

    async def start(self, app: Any) -> None:
        self._app = app
        await self.recover_waits(app)
        self.backstop = asyncio.create_task(self._sweep(app), name="quota-wait-recovery")

    async def _sweep(self, app: Any) -> None:
        while True:
            await asyncio.sleep(_RECOVERY_SWEEP_S)
            try:
                await self.recover_waits(app)
            except Exception:  # noqa: BLE001 — a transient store failure must not stop recovery
                _log.exception("Could not recover scheduled quota waits")

    async def recover_waits(self, app: Any) -> None:
        workspaces = getattr(
            self.store, "list_active_workspace_ids", lambda: [current_workspace_id()]
        )
        for workspace in await asyncio.to_thread(workspaces):
            with workspace_scope(workspace):
                for sid, raw in (
                    await asyncio.to_thread(self.store.list_label_values, ACTIVE_LABEL)
                ).items():
                    cut = QuotaCut.read(raw)
                    if cut is not None and (workspace, sid) not in self.timers:
                        self._schedule(app, sid, cut)

    async def shutdown(self) -> None:
        tasks = [*self.timers.values(), *([self.backstop] if self.backstop is not None else [])]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def record(
        self,
        app: Any,
        conv: Conversation,
        *,
        harness: str | None,
        error: ErrorDetail,
        proof: str,
        turn_id: str,
        observed_at: float,
        allow_reset: bool = True,
    ) -> QuotaCut | None:
        from omnigent.server.child_session_recovery import _restorable
        from omnigent.server.routes.sessions.routes_peer import effective_owner_id
        from omnigent.server.session_choice_runtime import choice_record
        from omnigent.server.user_preferences_store import read_child_idle_settings

        now = time.time()
        if now - observed_at > _PROOF_MAX_AGE_S or observed_at > now + 1:
            return None
        pool = (choice_record(conv) or {}).get("pool")
        limit = classify_limit(
            harness, error.code, proof, pool if isinstance(pool, str) else None, observed_at
        )
        if limit is None or not _restorable(conv):
            return None
        if not allow_reset:
            limit = replace(limit, reset_at=None)
        cut_id = uuid5(NAMESPACE_URL, f"quota-reset:{conv.id}:{turn_id}").hex
        raw = conv.labels.get(LABEL)
        previous = QuotaCut.read(raw)
        if previous is not None and previous.id == cut_id:
            return previous
        if previous is not None and (
            previous.observed_ms > int(observed_at * 1000)
            or (previous.phase == "waiting" and not allow_reset)
        ):
            return None
        owner = await asyncio.to_thread(
            effective_owner_id, conv, self.store, getattr(app.state, "permission_store", None)
        )
        prefs = await asyncio.to_thread(
            read_child_idle_settings,
            getattr(app.state, "user_preferences_store", None),
            owner or "local",
        )
        mother = (
            await asyncio.to_thread(self.store.get_conversation, conv.parent_conversation_id)
            if conv.parent_conversation_id
            else None
        )
        has_mother = (
            mother is not None
            and not mother.archived
            and not is_session_closed(mother.labels, mother.title)
        )
        expiry = math.ceil(observed_at + prefs.quota_max_wait_hours * 3600)
        near = (
            allow_reset
            and limit.reset_at is not None
            and observed_at < limit.reset_at <= expiry
            and limit.reset_at + _RECOVERY_SWEEP_S + 30 >= now
            and (conv.host_id is not None or conv.runner_id is not None)
            and not (previous is not None and previous.phase == "claimed")
        )
        phase: Literal["waiting", "parent", "attention"]
        if has_mother and (prefs.quota_report_to_mother or not near):
            phase = "parent"
        else:
            phase = "waiting" if near else "attention"
        cut = QuotaCut(
            cut_id,
            _binding(conv),
            phase,
            limit.reset_at,
            max(expiry, (limit.reset_at or 0) + _RECOVERY_SWEEP_S + 30) if near else expiry,
            conv.next_position,
            _owner_fingerprint(owner),
            int(observed_at * 1000),
            limit.reason,
        )
        current = await asyncio.to_thread(self.store.get_conversation, conv.id)
        if (
            current is None
            or current.next_position != conv.next_position
            or _binding(current) != cut.binding
        ):
            return None
        encoded = cut.encode()

        def arm(labels: dict[str, str]) -> LabelGroupChange:
            if labels.get(LABEL) != raw:
                return LabelGroupChange({}, set())
            if phase == "waiting":
                return LabelGroupChange({LABEL: encoded, ACTIVE_LABEL: encoded}, set())
            return LabelGroupChange({LABEL: encoded}, {ACTIVE_LABEL})

        labels = await asyncio.to_thread(self.store.mutate_label_group, conv.id, LABEL, arm)
        if labels.get(LABEL) != encoded:
            return None
        if phase == "waiting":
            self._schedule(app, conv.id, cut)
        return cut

    def _schedule(self, app: Any, sid: str, cut: QuotaCut) -> None:
        key = (current_workspace_id(), sid)
        existing = self.timers.get(key)
        if existing is not None:
            existing.cancel()
        self.timers[key] = asyncio.create_task(self._run(app, key, cut), name="quota-reset")

    async def _run(self, app: Any, key: tuple[int, str], cut: QuotaCut) -> None:
        try:
            if cut.reset_at is None:
                return
            while (remaining := cut.reset_at - time.time()) > 0:
                await asyncio.sleep(min(remaining, 3600))
            with workspace_scope(key[0]):
                if await self.deliver_due(app, key[1], cut):
                    await asyncio.sleep(max(0, cut.expires_at - time.time()))
                    await self._expire(key[1], cut)
        except Exception:  # noqa: BLE001 — a background delivery failure needs a visible outcome
            _log.exception("Quota continuation could not be prepared for session %s", key[1])
            with workspace_scope(key[0]):
                await self._expire(key[1], cut)
        finally:
            if self.timers.get(key) is asyncio.current_task():
                self.timers.pop(key, None)

    async def deliver_due(self, app: Any, sid: str, cut: QuotaCut) -> bool:
        from omnigent.server.routes.sessions.routes_peer import effective_owner_id
        from omnigent.server.startup_inputs import session_inputs

        conv = await asyncio.to_thread(self.store.get_conversation, sid)
        active_cut = QuotaCut.read(conv.labels.get(LABEL)) if conv is not None else None
        if (
            conv is None
            or active_cut is None
            or active_cut.id != cut.id
            or active_cut.binding != _binding(conv)
        ):
            await clear_active(self.store, sid, cut)
            return False
        cut = active_cut
        now = time.time()
        if cut.reset_at is None or cut.reset_at > now:
            return False
        inputs = session_inputs(app)
        existing = await asyncio.to_thread(self.store.get_item, sid, cut.id)
        owner = await asyncio.to_thread(
            effective_owner_id, conv, self.store, getattr(app.state, "permission_store", None)
        )
        if (
            inputs is None
            or claim_wait(conv, cut.id, now) is None
            or _owner_fingerprint(owner) != cut.owner
            or (existing is None and conv.next_position != cut.position)
        ):
            await self._expire(sid, cut)
            return False
        if existing is None and cut.phase == "waiting":
            continue_text = CONTINUE_BUSY if cut.reason == "busy" else CONTINUE
            try:
                await inputs.enqueue(
                    sid,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": continue_text}],
                            "stable_id": cut.id,
                        },
                    ),
                    user_id=owner,
                    headers=Headers(),
                    first=False,
                    while_label=(LABEL, cut.encode()),
                    automatic=AUTOMATIC,
                    runtime_notice=True,
                )
            except ConversationLabelConditionFailed:
                return False
        elif existing is not None and existing.status != "in_progress":
            # A claimed or already consumed input belongs to the ordinary receipt path.
            await clear_active(self.store, sid, cut)
            return False
        await inputs.deliver_pending(app, sid, conv)
        return True

    async def _expire(self, sid: str, cut: QuotaCut) -> None:
        conv = await asyncio.to_thread(self.store.get_conversation, sid)
        raw = conv.labels.get(LABEL) if conv is not None else None
        current = QuotaCut.read(raw)
        if conv is None or raw is None or current is None or current.id != cut.id:
            return
        if current.phase not in {"waiting", "claimed"}:
            return
        if current.phase == "claimed":
            saved = await asyncio.to_thread(self.store.get_item, sid, cut.id)
            if saved is not None and saved.status != "in_progress":
                return
        attention = replace(current, phase="attention")
        if await asyncio.to_thread(
            self.store.compare_and_set_label, sid, LABEL, raw, attention.encode()
        ):
            await clear_active(self.store, sid, cut)
            await asyncio.to_thread(
                self.store.transition_pending_input,
                sid,
                cut.id,
                expected="in_progress",
                status=None,
            )
            if not conv.archived and conv.live_status in {"idle", "failed"}:
                from omnigent.server.routes._sessions.helpers import _publish_status

                _publish_status(
                    sid,
                    "failed",
                    ErrorDetail(
                        code=ATTENTION_CODE,
                        message=(
                            "Upstream retry continuation could not be delivered. "
                            "Check this session to continue."
                            if current.reason == "busy"
                            else "Quota continuation could not be delivered. Check this session "
                            "to continue."
                        ),
                    ),
                    failure_origin="quota_resume",
                )
