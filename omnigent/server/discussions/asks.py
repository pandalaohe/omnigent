"""Record-owned limit-extension asks and detached ``discussion_ask`` card lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.routing import RunnerRouter
from omnigent.server.discussions.types import (
    ALLOWED_ANSWER_CHOICES,
    AskStatus,
    DiscussionAskRecord,
    DiscussionRecord,
    DiscussionStatus,
)
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.stores.conversation_store import ConversationStore, DetachedCard

if TYPE_CHECKING:
    from omnigent.server.discussions.coordinator import DiscussionCoordinator

_logger = logging.getLogger(__name__)

DISCUSSION_ASK_CARD_KIND = "discussion_ask"
DISCUSSION_ASK_PHASE = "discussion_ask"
DISCUSSION_ASK_POLICY_NAME = "discussion_limit"
DISCUSSION_ASK_CARD_TTL_S = 86400.0

# Globally unique 128-bit elicitation IDs tie live detached cards back to their
# coordinator/app_state and completion event without cross-workspace aliasing.
# custom-lint: disable-next=workspace-scoped-cache -- globally unique 128-bit elicitation IDs
_active_ask_coordinators: dict[str, DiscussionCoordinator] = {}
# custom-lint: disable-next=workspace-scoped-cache -- globally unique 128-bit elicitation IDs
_restored_ask_app_states: dict[str, Any] = {}
# custom-lint: disable-next=workspace-scoped-cache -- globally unique 128-bit elicitation IDs
_ask_card_settled: dict[str, asyncio.Event] = {}
# custom-lint: disable-next=workspace-scoped-cache -- globally unique 128-bit elicitation IDs
_known_discussion_ask_ids: LRUCache[str, bool] = LRUCache(maxsize=1024)


def is_known_discussion_ask_id(elicitation_id: str) -> bool:
    """Return whether *elicitation_id* was minted for a discussion ask card."""
    return bool(elicitation_id) and elicitation_id in _known_discussion_ask_ids


def register_restored_discussion_ask_card(
    elicitation_id: str,
    app_state: Any | None,
) -> None:
    """Track a restored ``discussion_ask`` card so resolution settles cleanly."""
    _known_discussion_ask_ids[elicitation_id] = True
    _ask_card_settled.setdefault(elicitation_id, asyncio.Event())
    if app_state is not None:
        _restored_ask_app_states[elicitation_id] = app_state


async def wait_for_discussion_ask_card_settled(
    elicitation_id: str,
    *,
    timeout_s: float = 5.0,
) -> None:
    """Wait outside ``card_lock`` for the detached callback to finish applying state."""
    ev = _ask_card_settled.get(elicitation_id)
    if ev is None:
        return
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout_s)
    except TimeoutError:
        _logger.warning("Timed out waiting for discussion_ask card %s to settle", elicitation_id)


def reset_discussion_ask_runtime_for_tests() -> None:
    """Clear in-process ``discussion_ask`` correlation state between tests."""
    _active_ask_coordinators.clear()
    _restored_ask_app_states.clear()
    _ask_card_settled.clear()
    _known_discussion_ask_ids.clear()


def _require_optional_int(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise OmnigentError(
            f"{field} must be a non-negative integer",
            code=ErrorCode.INVALID_INPUT,
        )
    if value < 0:
        raise OmnigentError(
            f"{field} must be a non-negative integer",
            code=ErrorCode.INVALID_INPUT,
        )
    return value


def parse_ask_card_content(
    content: Mapping[str, Any] | None,
) -> tuple[str, int | None, int | None]:
    """Parse structured ``discussion_ask`` card submission content without free text."""
    if not isinstance(content, Mapping):
        raise OmnigentError(
            "discussion_ask accept verdict requires structured choice content",
            code=ErrorCode.INVALID_INPUT,
        )
    choice = content.get("choice")
    if not isinstance(choice, str) or choice not in ALLOWED_ANSWER_CHOICES:
        raise OmnigentError(
            f"Unsupported ask choice: {choice!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    rounds = _require_optional_int(content.get("rounds"), field="rounds")
    minutes = _require_optional_int(content.get("minutes"), field="minutes")
    return choice, rounds, minutes


def resolve_and_validate_ask_extension(
    disc: DiscussionRecord,
    *,
    choice: str,
    rounds: int | None,
    minutes: int | None,
) -> tuple[int, int]:
    """Validate D8 extension amounts and changed-axis/hit-limit lifting rules."""
    if choice not in ALLOWED_ANSWER_CHOICES or choice == "wrap_up":
        raise OmnigentError(
            f"Unsupported extension choice: {choice!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    parsed_rounds = _require_optional_int(rounds, field="rounds")
    parsed_minutes = _require_optional_int(minutes, field="minutes")

    if choice == "extend_rounds":
        add_rounds, add_minutes = disc.settings.extend_rounds_step, 0
    elif choice == "extend_minutes":
        add_rounds, add_minutes = 0, disc.settings.extend_minutes_step
    elif choice == "extend_both":
        add_rounds, add_minutes = (
            disc.settings.extend_rounds_step,
            disc.settings.extend_minutes_step,
        )
    else:
        add_rounds = 0 if parsed_rounds is None else parsed_rounds
        add_minutes = 0 if parsed_minutes is None else parsed_minutes
        if add_rounds + add_minutes < 1:
            raise OmnigentError(
                "Custom extension must supply non-negative rounds/minutes "
                "with rounds + minutes >= 1",
                code=ErrorCode.INVALID_INPUT,
            )

    hit = set(disc.hit_limits)
    if hit and not (("rounds" in hit and add_rounds > 0) or ("time" in hit and add_minutes > 0)):
        raise OmnigentError(
            f"Extension must lift at least one hit limit ({', '.join(sorted(hit))})",
            code=ErrorCode.INVALID_INPUT,
        )

    # Validate ONLY the axes this answer actually modifies (#8).
    if add_rounds > 0 and (disc.max_rounds + add_rounds) < (disc.round + 1):
        raise OmnigentError(
            f"rounds extension +{add_rounds} does not reach next round {disc.round + 1}",
            code=ErrorCode.INVALID_INPUT,
        )
    if add_minutes > 0 and (disc.max_time_s + 60 * add_minutes) <= disc.clock_checkpoint_s:
        raise OmnigentError(
            f"minutes extension +{add_minutes} does not clear elapsed "
            f"{disc.clock_checkpoint_s}s overshoot",
            code=ErrorCode.INVALID_INPUT,
        )
    return add_rounds, add_minutes


def build_discussion_ask_schema(
    disc: DiscussionRecord,
    ask: DiscussionAskRecord,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build MCP ``requestedSchema`` and structured options for an open limit ask."""
    hit = set(ask.hit_limits)
    r_step = disc.settings.extend_rounds_step
    m_step = disc.settings.extend_minutes_step
    can_rounds = "rounds" in hit and (disc.max_rounds + r_step) >= (disc.round + 1)
    can_minutes = "time" in hit and (disc.max_time_s + 60 * m_step) > disc.clock_checkpoint_s

    rounds_label = f"+{r_step} round" if r_step == 1 else f"+{r_step} rounds"
    minutes_label = f"+{m_step} minute" if m_step == 1 else f"+{m_step} minutes"

    choices: list[str] = []
    choice_labels: list[str] = []
    options: list[dict[str, Any]] = []

    if can_rounds:
        choices.append("extend_rounds")
        choice_labels.append(rounds_label)
        options.append(
            {"choice": "extend_rounds", "label": rounds_label, "rounds": r_step, "minutes": 0}
        )
    if can_minutes:
        choices.append("extend_minutes")
        choice_labels.append(minutes_label)
        options.append(
            {"choice": "extend_minutes", "label": minutes_label, "rounds": 0, "minutes": m_step}
        )
    if can_rounds and can_minutes:
        both_label = f"{rounds_label} & {minutes_label}"
        choices.append("extend_both")
        choice_labels.append(both_label)
        options.append(
            {"choice": "extend_both", "label": both_label, "rounds": r_step, "minutes": m_step}
        )

    choices.extend(["custom", "wrap_up"])
    choice_labels.extend(["Custom amount", "Wrap up"])
    options.append({"choice": "custom", "label": "Custom amount", "rounds": None, "minutes": None})
    options.append({"choice": "wrap_up", "label": "Wrap up", "rounds": 0, "minutes": 0})

    schema = {
        "type": "object",
        "properties": {
            "choice": {
                "type": "string",
                "title": "Action",
                "description": "Choose a preset extension, custom amounts, or wrap up.",
                "enum": choices,
                "enumNames": choice_labels,
            },
            "rounds": {
                "type": "integer",
                "title": "Custom extra rounds",
                "description": "Used when Action is Custom amount.",
                "minimum": 0,
            },
            "minutes": {
                "type": "integer",
                "title": "Custom extra minutes",
                "description": "Used when Action is Custom amount.",
                "minimum": 0,
            },
        },
        "required": ["choice"],
    }
    return schema, options


def project_open_ask(
    disc: DiscussionRecord,
    ask: DiscussionAskRecord | None,
) -> dict[str, Any] | None:
    """Project the active open ask for ``GET /v1/discussions/{id}``."""
    if disc.status != DiscussionStatus.ASKING or ask is None or ask.status != AskStatus.OPEN:
        return None
    schema, options = build_discussion_ask_schema(disc, ask)
    return {
        "ask_id": ask.ask_id,
        "hit_limits": list(ask.hit_limits),
        "status": ask.status.wire,
        "card_elicitation_id": ask.card_elicitation_id,
        "card_expires_at": ask.card_expires_at,
        "options": options,
        "requested_schema": schema,
        "created_at": ask.created_at,
    }


def _format_ask_message(disc: DiscussionRecord, ask: DiscussionAskRecord) -> str:
    hit_parts: list[str] = []
    if "rounds" in ask.hit_limits:
        hit_parts.append(f"round {disc.round}/{disc.max_rounds}")
    if "time" in ask.hit_limits:
        hit_parts.append(f"time {disc.clock_checkpoint_s}s/{disc.max_time_s}s")
    limits_summary = " and ".join(hit_parts) if hit_parts else "limit"
    return (
        f"Discussion reached {limits_summary}: {disc.question[:200]}\n"
        "Add rounds/time to continue or wrap up."
    )


async def validate_discussion_ask_resolution(
    *,
    session_id: str,
    elicitation_id: str,
    params: Mapping[str, Any],
    action: Any,
    content: Any,
    app_state: Any | None = None,
) -> None:
    """Validate card submission before completing the park future."""
    if action in ("decline", "cancel"):
        return
    if action != "accept":
        raise OmnigentError("Unsupported ask card action", code=ErrorCode.INVALID_INPUT)
    choice, rounds, minutes = parse_ask_card_content(content)
    if choice == "wrap_up":
        return

    coordinator = _active_ask_coordinators.get(elicitation_id)
    disc_store = coordinator._store if coordinator is not None else None
    if disc_store is None and app_state is not None:
        disc_store = getattr(app_state, "discussion_store", None)
        if disc_store is None:
            app_coord = getattr(app_state, "discussion_coordinator", None)
            disc_store = getattr(app_coord, "_store", None)
    if disc_store is None:
        return

    discussion_id = params.get("discussion_id")
    ask_id = params.get("ask_id")
    if not isinstance(discussion_id, str) or not isinstance(ask_id, str):
        return
    raw_ws = params.get("workspace_id")
    ws_id = (
        raw_ws
        if isinstance(raw_ws, int) and not isinstance(raw_ws, bool)
        else current_workspace_id()
    )

    def _check() -> None:
        with workspace_scope(ws_id):
            disc = disc_store.get_discussion(discussion_id)
            ask = disc_store.get_ask(discussion_id, ask_id)
        if (
            disc is None
            or disc.starting_session_id != session_id
            or disc.status != DiscussionStatus.ASKING
            or disc.open_ask_id != ask_id
            or ask is None
            or ask.status != AskStatus.OPEN
        ):
            return
        resolve_and_validate_ask_extension(disc, choice=choice, rounds=rounds, minutes=minutes)

    await asyncio.to_thread(_check)


class DiscussionAskManager:
    """Manages posting, 24h renewal, and retirement of ``discussion_ask`` cards."""

    def __init__(
        self,
        *,
        coordinator: DiscussionCoordinator,
        conversation_store: ConversationStore,
        runner_router: RunnerRouter | None = None,
        app_state: Any | None = None,
        card_ttl_s: float = DISCUSSION_ASK_CARD_TTL_S,
    ) -> None:
        self._coordinator = coordinator
        self._conversations = conversation_store
        self._runner_router = runner_router
        self._app_state = app_state
        self._ttl_s = float(card_ttl_s)

    def _card_app_state(self) -> Any | None:
        if self._app_state is not None:
            return self._app_state
        from omnigent.server.routes._sessions.orchestration import (
            _get_relay_auto_rotation_app_state,
        )

        return _get_relay_auto_rotation_app_state(self._conversations)

    async def ensure_card_for_open_ask(
        self,
        disc: DiscussionRecord,
        *,
        now_ms: int,
    ) -> DiscussionAskRecord | None:
        """Post an initial card or renew an expired card while ``asking``."""
        if disc.status != DiscussionStatus.ASKING or disc.open_ask_id is None:
            return None
        ask = await asyncio.to_thread(self._coordinator._store.get_ask, disc.id, disc.open_ask_id)
        if ask is None or ask.status != AskStatus.OPEN:
            return None

        needs_initial = ask.card_elicitation_id is None and ask.card_expires_at is None
        is_expired = ask.card_expires_at is not None and now_ms >= ask.card_expires_at
        if not needs_initial and not is_expired:
            return ask

        new_eid = f"elicit_{secrets.token_hex(16)}"
        new_expires_at_ms = now_ms + max(1, int(self._ttl_s * 1000))
        claimed = await asyncio.to_thread(
            self._coordinator._store.update_ask_card,
            discussion_id=disc.id,
            ask_id=ask.ask_id,
            card_elicitation_id=new_eid,
            card_expires_at=new_expires_at_ms,
            expected_card_elicitation_id=ask.card_elicitation_id,
        )
        if claimed is None:
            return None

        if is_expired and ask.card_elicitation_id:
            await self.retire_card(
                disc.starting_session_id,
                ask.card_elicitation_id,
                reason="unanswered",
            )

        schema, _options = build_discussion_ask_schema(disc, claimed)
        params = ElicitationRequestParams(
            mode="form",
            message=_format_ask_message(disc, claimed),
            requestedSchema=schema,
            url=None,
            phase=DISCUSSION_ASK_PHASE,
            policy_name=DISCUSSION_ASK_POLICY_NAME,
            async_kind="discussion_ask",
            discussion_id=disc.id,
            ask_id=claimed.ask_id,
            hit_limits=list(claimed.hit_limits),
            workspace_id=disc.workspace_id,
        )
        _known_discussion_ask_ids[new_eid] = True
        _active_ask_coordinators[new_eid] = self._coordinator
        _ask_card_settled[new_eid] = asyncio.Event()
        published = asyncio.Event()

        from omnigent.server.routes.sessions.routes_hooks import _open_detached_card

        try:
            await _open_detached_card(
                disc.starting_session_id,
                params,
                elicitation_id=new_eid,
                kind=DISCUSSION_ASK_CARD_KIND,
                payload={
                    "discussion_id": disc.id,
                    "ask_id": claimed.ask_id,
                    "workspace_id": disc.workspace_id,
                },
                grant_key=None,
                mirror=False,
                conversation_store=self._conversations,
                runner_router=self._runner_router,
                wake_app_state=self._card_app_state(),
                ttl_s=self._ttl_s,
                published=published,
            )
            await asyncio.wait_for(published.wait(), timeout=5.0)
        except Exception:
            _logger.warning(
                "Failed to open detached discussion_ask card for %s/%s",
                disc.id,
                claimed.ask_id,
                exc_info=True,
            )
            _active_ask_coordinators.pop(new_eid, None)
            settled_ev = _ask_card_settled.pop(new_eid, None)
            if settled_ev is not None:
                settled_ev.set()
            await asyncio.to_thread(
                self._coordinator._store.update_ask_card,
                discussion_id=disc.id,
                ask_id=claimed.ask_id,
                card_elicitation_id=None,
                card_expires_at=None,
                expected_card_elicitation_id=new_eid,
            )
            return None

        latest_ask = await asyncio.to_thread(
            self._coordinator._store.get_ask, disc.id, claimed.ask_id
        )
        if (
            latest_ask is None
            or latest_ask.status != AskStatus.OPEN
            or latest_ask.card_elicitation_id != new_eid
        ):
            await self.retire_card(disc.starting_session_id, new_eid)
            return latest_ask
        return latest_ask

    async def retire_card(
        self,
        session_id: str,
        elicitation_id: str | None,
        *,
        reason: str | None = None,
    ) -> None:
        """Delete durable card state and withdraw any live prompt/park."""
        if not elicitation_id:
            return
        try:
            await asyncio.to_thread(self._conversations.delete_detached_card, elicitation_id)
        except Exception:
            _logger.debug(
                "Failed to delete detached discussion_ask card %s", elicitation_id, exc_info=True
            )

        from omnigent.server.routes._sessions.helpers import (
            _publish_elicitation_resolved,
            _signal_harness_elicitation_resolved_by_id,
        )

        with contextlib.suppress(OmnigentError):
            _signal_harness_elicitation_resolved_by_id(session_id, elicitation_id)
        _publish_elicitation_resolved(session_id, elicitation_id, reason=reason)


async def consume_discussion_ask_card_result(
    card: DetachedCard,
    result: ElicitationResult | None,
    *,
    conversation_store: ConversationStore,
    wake_app_state: Any | None,
) -> None:
    """Apply a detached ``discussion_ask`` card outcome without emitting model text."""
    eid = card.elicitation_id
    coordinator = _active_ask_coordinators.get(eid)
    restored_state = _restored_ask_app_states.get(eid)
    if coordinator is None:
        for state in (wake_app_state, restored_state):
            candidate = getattr(state, "discussion_coordinator", None)
            if candidate is not None:
                coordinator = candidate
                break

    try:
        try:
            await asyncio.to_thread(conversation_store.delete_detached_card, eid)
        except Exception:
            _logger.debug("Failed to delete detached card %s on settle", eid, exc_info=True)

        if coordinator is None:
            _logger.warning("No discussion coordinator available for ask card %s", eid)
            return

        discussion_id = card.payload.get("discussion_id")
        ask_id = card.payload.get("ask_id")
        if not isinstance(discussion_id, str) or not isinstance(ask_id, str):
            return
        raw_ws = card.payload.get("workspace_id")
        ws_id = (
            raw_ws
            if isinstance(raw_ws, int) and not isinstance(raw_ws, bool)
            else current_workspace_id()
        )

        with workspace_scope(ws_id):
            if result is None:
                from omnigent.server.routes._sessions.helpers import _publish_elicitation_resolved

                _publish_elicitation_resolved(card.session_id, eid, reason="unanswered")
                ask = await asyncio.to_thread(coordinator._store.get_ask, discussion_id, ask_id)
                if (
                    ask is not None
                    and ask.status == AskStatus.OPEN
                    and ask.card_elicitation_id == eid
                ):
                    await asyncio.to_thread(
                        coordinator._store.update_ask_card,
                        discussion_id=discussion_id,
                        ask_id=ask_id,
                        card_elicitation_id=None,
                        card_expires_at=None,
                        expected_card_elicitation_id=eid,
                    )
                    coordinator.notify()
                return

            if result.action in ("decline", "cancel"):
                ask = await asyncio.to_thread(coordinator._store.get_ask, discussion_id, ask_id)
                if (
                    ask is not None
                    and ask.status == AskStatus.OPEN
                    and ask.card_elicitation_id == eid
                ):
                    # Dismiss retires only the card surface; preserve card_expires_at so
                    # the inline ask stays open without spamming a re-post before 24 h.
                    await asyncio.to_thread(
                        coordinator._store.update_ask_card,
                        discussion_id=discussion_id,
                        ask_id=ask_id,
                        card_elicitation_id=None,
                        card_expires_at=ask.card_expires_at,
                        expected_card_elicitation_id=eid,
                    )
                return

            if result.action != "accept":
                return

            try:
                choice, rounds, minutes = parse_ask_card_content(result.content)
            except OmnigentError:
                _logger.warning("Malformed discussion_ask verdict content on %s", eid)
                await asyncio.to_thread(
                    coordinator._store.update_ask_card,
                    discussion_id=discussion_id,
                    ask_id=ask_id,
                    card_elicitation_id=None,
                    card_expires_at=None,
                    expected_card_elicitation_id=eid,
                )
                coordinator.notify()
                return

            raw_actor = (result.meta or {}).get("omnigent_discussion_actor")
            actor = raw_actor if isinstance(raw_actor, str) and raw_actor else None
            try:
                await coordinator.answer_ask(
                    discussion_id,
                    ask_id=ask_id,
                    choice=choice,
                    rounds=rounds,
                    minutes=minutes,
                    user_id=actor,
                    answered_card_elicitation_id=eid,
                )
                coordinator.notify()
            except OmnigentError as exc:
                if exc.code == ErrorCode.CONFLICT:
                    return
                _logger.warning(
                    "discussion_ask card answer rejected (%s): %s",
                    exc.code,
                    exc.message,
                )
                await asyncio.to_thread(
                    coordinator._store.update_ask_card,
                    discussion_id=discussion_id,
                    ask_id=ask_id,
                    card_elicitation_id=None,
                    card_expires_at=None,
                    expected_card_elicitation_id=eid,
                )
                coordinator.notify()
    finally:
        _active_ask_coordinators.pop(eid, None)
        _restored_ask_app_states.pop(eid, None)
        settled_ev = _ask_card_settled.pop(eid, None)
        if settled_ev is not None:
            settled_ev.set()
