"""Closing summary card payload builder and session delivery routing."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

from omnigent.entities.conversation import NewConversationItem, ResourceEventData
from omnigent.runtime import session_stream
from omnigent.server.discussions.types import DiscussionRecord, DiscussionSeatRecord
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

SUMMARY_EVENT_TYPE = "session.discussion.summary"
SUMMARY_RESOURCE_TYPE = "discussion_summary"
_EVIDENCE_ID_RE = re.compile(r"^E[1-9]\d*$")
_FORBIDDEN_INLINE_EVIDENCE_KEYS = frozenset({"excerpt", "full_text"})


def strip_inline_evidence(value: Any) -> Any:
    """Recursively drop inline ``excerpt`` / ``full_text`` keys from summary payloads."""
    if isinstance(value, Mapping):
        return {
            key: strip_inline_evidence(val)
            for key, val in value.items()
            if key not in _FORBIDDEN_INLINE_EVIDENCE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [strip_inline_evidence(item) for item in value]
    return value


def build_summary_card_payload(
    disc: DiscussionRecord,
    seats: Sequence[DiscussionSeatRecord],
    summary: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the persisted summary card payload with ``E<n>`` references only (#3)."""
    del seats
    raw_ev_ids = summary.get("evidence_ids") or ()
    ev_ids = [
        str(eid)
        for eid in raw_ev_ids
        if isinstance(eid, str) and _EVIDENCE_ID_RE.fullmatch(eid) is not None
    ]
    return {
        "discussion_id": disc.id,
        "starting_session_id": disc.starting_session_id,
        "question": disc.question[:1200],
        "stop_reason": disc.stop_reason,
        "auto_assembled": bool(summary.get("auto_assembled", disc.auto_assembled)),
        "adjourned_at": disc.adjourned_at,
        "record_url": f"/v1/discussions/{disc.id}",
        "settled_points": strip_inline_evidence(list(summary.get("settled_points") or ())),
        "contested_points": strip_inline_evidence(list(summary.get("contested_points") or ())),
        "dissent": strip_inline_evidence(list(summary.get("dissent") or ())),
        "open_objections": strip_inline_evidence(list(summary.get("open_objections") or ())),
        "gaps": strip_inline_evidence(list(summary.get("gaps") or ())),
        "evidence_ids": ev_ids,
        "follow_ups": strip_inline_evidence(list(summary.get("follow_ups") or ())),
        "stats": strip_inline_evidence(dict(summary.get("stats") or {})),
    }


def resolve_summary_target_sessions(
    disc: DiscussionRecord,
    seats: Sequence[DiscussionSeatRecord],
) -> list[str]:
    """Return ordered, deduplicated session IDs that should receive the summary card."""
    targets: list[str] = [disc.starting_session_id]
    seen: set[str] = {disc.starting_session_id}
    if not disc.settings.summary_to_seats:
        return targets
    for seat in sorted(seats, key=lambda item: item.letter):
        if seat.session_id and seat.session_id not in seen:
            seen.add(seat.session_id)
            targets.append(seat.session_id)
    return targets


async def route_summary_cards(
    disc: DiscussionRecord,
    seats: Sequence[DiscussionSeatRecord],
    summary: Mapping[str, Any],
    *,
    conversation_store: ConversationStore,
) -> list[str]:
    """Persist and publish the summary card event to the starter and (when toggled) seats."""
    payload = build_summary_card_payload(disc, seats, summary)
    targets = resolve_summary_target_sessions(disc, seats)
    delivered: list[str] = []

    for session_id in targets:
        try:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                continue
            stable_id = hashlib.sha256(
                f"discussion_summary:{disc.id}:{session_id}".encode()
            ).hexdigest()[:32]
            item = NewConversationItem(
                type="resource_event",
                stable_id=stable_id,
                response_id=f"disc_sum_{stable_id[:20]}",
                data=ResourceEventData(
                    event_type=SUMMARY_EVENT_TYPE,
                    resource_id=disc.id,
                    resource_type=SUMMARY_RESOURCE_TYPE,
                    resource=payload,
                ),
            )
            persisted = (await asyncio.to_thread(conversation_store.append, session_id, [item]))[0]
            if not persisted.deduplicated:
                event = OutputItemDoneEvent(
                    type="response.output_item.done",
                    item=persisted.to_api_dict(),
                )
                session_stream.publish(session_id, event.model_dump())
            delivered.append(session_id)
        except Exception:
            _logger.warning(
                "Failed to route discussion %s summary card to session %s",
                disc.id,
                session_id,
                exc_info=True,
            )
    return delivered
