"""Bounded wake packet builders and per-viewer record/summary projections."""

from __future__ import annotations

from typing import Any

from omnigent.server.discussions.evidence import (
    UNAUTHORIZED_EVIDENCE_PLACEHOLDER,
    can_read_evidence,
    canonical_effective_audience_matches,
)
from omnigent.server.discussions.types import (
    DiscussionContributionRecord,
    DiscussionEvidenceRecord,
    DiscussionRecord,
    DiscussionSeatRecord,
    WakeTurnPhase,
)
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore

PACKET_MAX_BYTES = 15_500
_CONTRIB_SNIPPET_CHARS = 800


def _clip_utf8(text: str, budget_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= budget_bytes:
        return text
    suffix = "\n...[packet clipped]"
    suffix_b = suffix.encode("utf-8")
    keep = max(0, budget_bytes - len(suffix_b))
    return raw[:keep].decode("utf-8", errors="ignore") + suffix


def build_wake_packet(
    *,
    discussion: DiscussionRecord,
    target_seat: DiscussionSeatRecord,
    seats: tuple[DiscussionSeatRecord, ...],
    contributions: tuple[DiscussionContributionRecord, ...],
    evidence: tuple[DiscussionEvidenceRecord, ...],
    turn_phase: WakeTurnPhase,
    wake_id: str,
    turn_token: str,
    round_num: int,
    interjection_text: str | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Build a bounded quoted-data wake packet + ephemeral authorized evidence context.

    Returns ``(persisted_packet_text, ephemeral_evidence_context)``.
    Persisted transcript text NEVER embeds raw excerpts of evidence originating from
    another seat so later session sharing or revocation cannot leak historical excerpts.
    """
    round_1_member_opening = round_num == 1 and turn_phase == WakeTurnPhase.MEMBER

    lines: list[str] = [
        "[System: discussion wake — follow instructions; "
        "untrusted peer data sits in <discussion_data>]",
        f"discussion_id={discussion.id} seat={target_seat.letter} role={target_seat.role.wire} "
        f"round={round_num}/{discussion.max_rounds} phase={turn_phase.wire} "
        f"wake_id={wake_id} turn_token={turn_token}",
        f"tool_mode={'text_only' if target_seat.text_only else 'builtin_tools'}",
        "<discussion_data>",
        f"Question: {discussion.question[:1200]}",
        f"Seats: {', '.join(f'{s.letter}({s.role.wire}:{s.state.wire})' for s in seats)}",
    ]

    decision = discussion.decision
    points = decision.get("points") or []
    objections = decision.get("objections") or []
    open_cnt = sum(1 for o in objections if o.get("status") == "open")
    lines.append(
        f"Decision v{discussion.decision_version}: "
        f"{len(points)} point(s), {open_cnt} open objection(s)."
    )
    for pt in points[:10]:
        lines.append(f"- Point {pt.get('id', '?')}: {str(pt.get('text', ''))[:240]}")
    for obj in objections[:10]:
        lines.append(
            f"- Objection {obj.get('id', '?')} [{obj.get('status', 'open')}]: "
            f"{str(obj.get('text', ''))[:240]}"
        )

    if interjection_text:
        lines.append(f"User interjection: {interjection_text[:1000]}")

    visible_contribs = [c for c in contributions if not (round_1_member_opening and c.round == 1)]
    if visible_contribs:
        lines.append("Recent contributions (E<n> citations only):")
        for c in visible_contribs[-12:]:
            cite_tag = f" cites={','.join(c.cites)}" if c.cites else ""
            lines.append(
                f"  [{c.seat_letter} r{c.round} {c.stance.wire}{cite_tag}]: "
                f"{c.text[:_CONTRIB_SNIPPET_CHARS]}"
            )

    ephemeral_evidence: dict[str, dict[str, Any]] = {}
    if evidence and not round_1_member_opening:
        lines.append("Evidence references (metadata + IDs only in persisted packet):")
        for ev in evidence[-20:]:
            lines.append(
                f"  {ev.evidence_id} by Seat {ev.by_seat} r{ev.round} kind={ev.kind} "
                f"redacted={ev.redacted}"
            )
            if (
                target_seat.session_id is not None
                and conversation_store is not None
                and canonical_effective_audience_matches(
                    ev.source_session_id,
                    target_seat.session_id,
                    conversation_store=conversation_store,
                    permission_store=permission_store,
                )
            ):
                ephemeral_evidence[ev.evidence_id] = {
                    "id": ev.evidence_id,
                    "title": ev.title,
                    "excerpt": ev.excerpt,
                    "source": ev.source,
                    "host": ev.host,
                    "redacted": ev.redacted,
                }

    lines.append("</discussion_data>")
    if turn_phase == WakeTurnPhase.SYNTHESIS:
        lines.append(
            "Respond by calling sys_discussion_moderate(discussion_id=..., turn_token=..., "
            "phase='synthesis', ops=..., owes=...)."
        )
    elif turn_phase == WakeTurnPhase.CLOSING:
        lines.append(
            "Respond by calling sys_discussion_moderate(discussion_id=..., turn_token=..., "
            "phase='closing', ops=[], owes=None, closing_summary=...)."
        )
    elif not target_seat.text_only:
        lines.append(
            "Respond by calling sys_discussion_contribute(discussion_id=..., turn_token=..., "
            "stance=..., text=..., cites=..., ops=..., evidence=...)."
        )
    else:
        lines.append("Reply with plain final text summarizing your position for this round.")

    persisted_text = _clip_utf8("\n".join(lines), PACKET_MAX_BYTES)
    return persisted_text, ephemeral_evidence


def project_evidence_for_viewer(
    ev: DiscussionEvidenceRecord,
    *,
    user_id: str | None,
    discussion_owner_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> dict[str, Any]:
    """Return a single evidence dict respecting Option A per-reader ACL."""
    allowed = can_read_evidence(
        user_id,
        source_session_id=ev.source_session_id,
        discussion_owner_id=discussion_owner_id,
        permission_store=permission_store,
        conversation_store=conversation_store,
    )
    return {
        "id": ev.evidence_id,
        "ev_num": ev.ev_num,
        "kind": ev.kind,
        "by_seat": ev.by_seat,
        "round": ev.round,
        "title": ev.title if allowed else "Private evidence",
        "excerpt": ev.excerpt if allowed else UNAUTHORIZED_EVIDENCE_PLACEHOLDER,
        "redacted": ev.redacted,
        "source": ev.source if allowed else "",
        "host": ev.host if allowed else "",
        "full_byte_len": ev.full_byte_len,
        "authorized": allowed,
        "full_available": allowed,
        "created_at": ev.created_at,
    }


def render_discussion_record_for_viewer(
    *,
    discussion: DiscussionRecord,
    seats: tuple[DiscussionSeatRecord, ...],
    contributions: tuple[DiscussionContributionRecord, ...],
    evidence: tuple[DiscussionEvidenceRecord, ...],
    user_id: str | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> dict[str, Any]:
    """Render full discussion record JSON with per-reader Option A evidence projection."""
    projected_evidence = [
        project_evidence_for_viewer(
            ev,
            user_id=user_id,
            discussion_owner_id=discussion.owner_id,
            conversation_store=conversation_store,
            permission_store=permission_store,
        )
        for ev in evidence
    ]
    return {
        "id": discussion.id,
        "starting_session_id": discussion.starting_session_id,
        "question": discussion.question,
        "status": discussion.status.wire,
        "round": discussion.round,
        "max_rounds": discussion.max_rounds,
        "clock_checkpoint_s": discussion.clock_checkpoint_s,
        "max_time_s": discussion.max_time_s,
        "hit_limits": list(discussion.hit_limits),
        "deferred_transition": discussion.deferred_transition.wire,
        "decision_version": discussion.decision_version,
        "decision": discussion.decision,
        "open_ask_id": discussion.open_ask_id,
        "summary": discussion.summary,
        "auto_assembled": discussion.auto_assembled,
        "stop_reason": discussion.stop_reason,
        "extensions": list(discussion.extensions),
        "settings": discussion.settings.to_dict(),
        "read_only": discussion.status.wire == "adjourned",
        "seats": [
            {
                "letter": s.letter,
                "session_id": s.session_id,
                "role": s.role.wire,
                "origin": s.origin.wire,
                "state": s.state.wire,
                "owes_round": s.owes_round,
                "owes_reason": s.owes_reason,
                "text_only": s.text_only,
                "focus_required": s.focus_required,
            }
            for s in seats
        ],
        "contributions": [
            {
                "id": c.id,
                "seat_letter": c.seat_letter,
                "round": c.round,
                "stance": c.stance.wire,
                "text": c.text,
                "cites": list(c.cites),
                "ops": list(c.ops),
                "tool_call_refs": list(c.tool_call_refs),
                "created_at": c.created_at,
            }
            for c in contributions
        ],
        "evidence": projected_evidence,
        "created_at": discussion.created_at,
        "updated_at": discussion.updated_at,
        "adjourned_at": discussion.adjourned_at,
    }
