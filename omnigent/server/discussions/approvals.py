"""Approval mirror reading pending seat elicitations for discussion views."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from omnigent.runtime import pending_elicitations
from omnigent.server.approval_advice import project_elicitation_for_caller
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.discussions.asks import DISCUSSION_ASK_PHASE
from omnigent.server.discussions.types import (
    DiscussionRecord,
    DiscussionSeatRecord,
    DiscussionStatus,
)
from omnigent.server.routes._auth_helpers import check_session_access
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore


def snapshot_discussion_pending_approvals(
    *,
    discussion: DiscussionRecord,
    seats: Sequence[DiscussionSeatRecord],
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    is_agent: bool = False,
) -> list[dict[str, Any]]:
    """Mirror live pending tool approvals across authorized discussion seats."""
    if discussion.status == DiscussionStatus.ADJOURNED:
        return []

    mirrored: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for seat in sorted(seats, key=lambda item: item.letter):
        seat_sid = seat.session_id
        if not seat_sid:
            continue
        if permission_store is not None:
            if user_id is None:
                continue
            if not check_session_access(
                user_id,
                seat_sid,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
            ):
                continue

        pending_events = pending_elicitations.snapshot_for(seat_sid)
        if not pending_events:
            continue

        seat_conv = conversation_store.get_conversation(seat_sid)
        raw_title = getattr(seat_conv, "title", None) if seat_conv is not None else None
        seat_title = (
            raw_title.strip()
            if isinstance(raw_title, str) and raw_title.strip()
            else f"Seat {seat.letter}"
        )
        provenance_label = f"Seat {seat.letter} · {seat_title}"

        for event in pending_events:
            elicitation_id = event.get("elicitation_id")
            if not isinstance(elicitation_id, str) or not elicitation_id:
                continue
            params = event.get("params")
            if isinstance(params, dict):
                if params.get("phase") == DISCUSSION_ASK_PHASE:
                    continue
                target_sid = params.get("target_session_id")
                if target_sid not in (None, seat_sid):
                    continue
                triage = params.get("triage")
                if (
                    isinstance(triage, dict)
                    and triage.get("state") == "offered"
                    and not pending_elicitations.is_blind_params(params)
                ):
                    continue

            dedupe_key = (seat_sid, elicitation_id)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            mirrored.append(
                {
                    "seat_letter": seat.letter,
                    "seat_role": seat.role.wire,
                    "seat_session_id": seat_sid,
                    "seat_title": seat_title,
                    "provenance_label": provenance_label,
                    "elicitation_id": elicitation_id,
                    "resolve_url": (
                        f"/v1/sessions/{seat_sid}/elicitations/{elicitation_id}/resolve"
                    ),
                    "event": project_elicitation_for_caller(event, is_agent=True)
                    if is_agent
                    else event,
                }
            )
    return mirrored
