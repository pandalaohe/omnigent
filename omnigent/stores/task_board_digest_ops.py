"""Transactional storage helpers for task-board Asks, links, offers, and digest queue."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

import rfc8785
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardItem,
    SqlTaskBoardOrganizerQueue,
    SqlTaskBoardSessionTask,
)
from omnigent.server.task_board.models import (
    NATIVE_SOURCE,
    ReportError,
    utc_text,
    utc_timestamp,
)
from omnigent.util.uuid import normalize_uuid

LinkAction = Literal["confirm", "reject", "unlink"]
FINALIZED_OFFER_STATES = frozenset({"accepted", "auto_accepted", "rejected"})

_SUBSTANTIVE_BODY_KEYS = (
    "title",
    "description",
    "progress",
    "omnigent.ai:resolution",
    "omnigent.ai:group",
    "relatedTo",
    "omnigent.ai:waiting",
    "keywords",
    "omnigent.ai:shelvedAt",
    "omnigent.ai:ask",
    "omnigent.ai:acceptance",
    "omnigent.ai:next",
    "omnigent.ai:checklist",
)


def compute_item_digest_sha(body: Mapping[str, Any] | None) -> str:
    """Hash substantive task fields while ignoring heartbeat timestamps and sequence noise."""
    if not isinstance(body, Mapping):
        return ""
    subset = {key: body[key] for key in _SUBSTANTIVE_BODY_KEYS if key in body}
    return hashlib.sha256(rfc8785.dumps(subset)).hexdigest()


def external_ask_pk(source_id: str, external_ask_id: str) -> str:
    """Build a collision-resistant <= 128-char primary key for a source-scoped Ask."""
    digest = hashlib.sha256(f"feed:{source_id}:{external_ask_id}".encode()).hexdigest()[:32]
    return f"ext_{digest}"


def compute_ask_content_sha(
    *,
    title: str,
    quote: str | None,
    shelved_at: float | None,
    closed_at: float | None,
) -> str:
    """Compute a deterministic content fingerprint for an Ask row."""
    payload = {
        "title": title,
        "quote": quote or "",
        "shelved_at": shelved_at,
        "closed_at": closed_at,
    }
    return hashlib.sha256(rfc8785.dumps(payload)).hexdigest()


def _normalize_session_id(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if cleaned.startswith("session:"):
        cleaned = cleaned[8:].strip()
    if not cleaned:
        return None
    return (normalize_uuid(cleaned) or cleaned)[:128]


def build_origin_dedupe_key(
    origin_session_id: str | None,
    origin_message_id: str | None,
    origin_span: str | None,
) -> str | None:
    """Return a workspace/owner unique dedupe key when message provenance is supplied."""
    sid = _normalize_session_id(origin_session_id)
    mid = origin_message_id.strip() if isinstance(origin_message_id, str) else ""
    if not sid or not mid:
        return None
    span = origin_span.strip() if isinstance(origin_span, str) else ""
    return hashlib.sha256(f"{sid}:{mid}:{span}".encode()).hexdigest()


def serialize_ask(
    ask: SqlTaskBoardAsk,
    *,
    links: Sequence[SqlTaskBoardAskLink] = (),
    offers: Sequence[SqlTaskBoardAcceptanceOffer] = (),
) -> dict[str, Any]:
    """Convert an Ask row (and optional child rows) into a JSON-serializable dict."""
    payload: dict[str, Any] = {
        "ask_id": ask.ask_id,
        "source_id": ask.source_id,
        "external_ask_id": ask.external_ask_id,
        "project_key": ask.project_key,
        "source_kind": ask.source_kind,
        "title": ask.title,
        "quote": ask.quote,
        "origin_session_id": ask.origin_session_id,
        "origin_message_id": ask.origin_message_id,
        "origin_url": ask.origin_url,
        "reopened_from_ask_id": ask.reopened_from_ask_id,
        "shelved_at": utc_text(ask.shelved_at) if ask.shelved_at is not None else None,
        "closed_at": utc_text(ask.closed_at) if ask.closed_at is not None else None,
        "evidence_rev": ask.evidence_rev,
        "summary_text": ask.summary_text,
        "summary_evidence_rev": ask.summary_evidence_rev,
        "created_at": utc_text(ask.created_at),
        "updated_at": utc_text(ask.updated_at),
    }
    if links:
        payload["links"] = [serialize_link(row) for row in links]
    if offers:
        payload["offers"] = [serialize_offer(row) for row in offers]
    return payload


def serialize_link(link: SqlTaskBoardAskLink) -> dict[str, Any]:
    return {
        "ask_id": link.ask_id,
        "source_id": link.source_id,
        "uid": link.uid,
        "ref": f"{link.source_id}/{link.uid}",
        "link_state": link.link_state,
        "link_origin": link.link_origin,
        "user_locked": link.user_locked,
        "suggested_group_id": link.suggested_group_id,
        "confidence": link.confidence,
        "reason": link.reason,
        "updated_at": utc_text(link.updated_at),
    }


def serialize_offer(offer: SqlTaskBoardAcceptanceOffer) -> dict[str, Any]:
    return {
        "source_id": offer.source_id,
        "offer_id": offer.offer_id,
        "ask_id": offer.ask_id,
        "uid": offer.uid,
        "project_key": offer.project_key,
        "state": offer.state,
        "offered_at": utc_text(offer.offered_at),
        "expires_at": utc_text(offer.expires_at) if offer.expires_at is not None else None,
        "decided_at": utc_text(offer.decided_at) if offer.decided_at is not None else None,
        "delivery_summary": offer.delivery_summary,
        "delivery_ref": offer.delivery_ref,
        "feedback_text": offer.feedback_text,
        "followup_ask_id": offer.followup_ask_id,
        "undo_until": utc_text(offer.undo_until) if offer.undo_until is not None else None,
        "daily_notice_date": offer.daily_notice_date,
        "responded_rev": offer.responded_rev,
    }


def mark_project_dirty_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    now: float,
) -> None:
    """Atomically advance the monotonic dirty revision for one owner's project."""
    normalized_key = (project_key or "")[:72]
    values = {
        "workspace_id": ws,
        "owner_id": owner,
        "project_key": normalized_key,
        "dirty_rev": 1,
        "processed_rev": 0,
        "remaining_backlog": 0,
        "updated_at": now,
    }
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        stmt = (
            mysql_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_duplicate_key_update(
                dirty_rev=func.greatest(
                    SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                    SqlTaskBoardOrganizerQueue.processed_rev + 1,
                ),
                updated_at=now,
            )
        )
    elif dialect == "sqlite":
        stmt = (
            sqlite_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "owner_id", "project_key"],
                set_={
                    "dirty_rev": func.max(
                        SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                        SqlTaskBoardOrganizerQueue.processed_rev + 1,
                    ),
                    "updated_at": now,
                },
            )
        )
    else:
        stmt = (
            pg_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "owner_id", "project_key"],
                set_={
                    "dirty_rev": func.greatest(
                        SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                        SqlTaskBoardOrganizerQueue.processed_rev + 1,
                    ),
                    "updated_at": now,
                },
            )
        )
    session.execute(stmt)


def bump_items_asks_in_tx(
    session: Session,
    ws: int,
    owner: str,
    source_id: str,
    uids: Sequence[str],
    now: float,
) -> None:
    """Batch-bump ``evidence_rev`` on any confirmed Asks linked to ``uids``."""
    sorted_uids = sorted({uid for uid in uids if uid})
    if not sorted_uids:
        return
    ask_ids: set[str] = set()
    for offset in range(0, len(sorted_uids), 500):
        chunk = sorted_uids[offset : offset + 500]
        ask_ids.update(
            session.scalars(
                select(SqlTaskBoardAskLink.ask_id)
                .distinct()
                .where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                    SqlTaskBoardAskLink.source_id == source_id,
                    SqlTaskBoardAskLink.uid.in_(chunk),
                    SqlTaskBoardAskLink.link_state == "confirmed",
                )
            )
        )
    if not ask_ids:
        return
    sorted_ask_ids = sorted(ask_ids)
    for offset in range(0, len(sorted_ask_ids), 500):
        chunk = sorted_ask_ids[offset : offset + 500]
        for ask in session.scalars(
            select(SqlTaskBoardAsk)
            .where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.ask_id.in_(chunk),
            )
            .with_for_update()
        ):
            ask.evidence_rev += 1
            ask.updated_at = max(ask.updated_at, now)


def bump_item_asks_in_tx(
    session: Session,
    ws: int,
    owner: str,
    source_id: str,
    uid: str,
    now: float,
) -> None:
    """Bump ``evidence_rev`` on any confirmed Ask linked to ``(source_id, uid)``."""
    bump_items_asks_in_tx(session, ws, owner, source_id, (uid,), now)


def bind_confirmed_link_in_tx(
    session: Session,
    ws: int,
    owner: str,
    ask_id: str,
    source_id: str,
    uid: str,
    *,
    link_origin: str,
    user_locked: bool,
    now: float,
    force_override: bool = False,
) -> bool:
    """Bind ``(source_id, uid)`` as confirmed under ``ask_id``, preserving constraints."""
    item_key = f"{source_id}/{uid}"[:320]
    target = session.get(
        SqlTaskBoardAskLink,
        (ws, owner, ask_id, source_id, uid),
        with_for_update=True,
        populate_existing=True,
    )
    if link_origin == "feed" and not force_override and target is not None:
        if target.user_locked and target.link_state == "rejected":
            return False

    existing_confirmed = list(
        session.scalars(
            select(SqlTaskBoardAskLink)
            .where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.confirmed_item_key == item_key,
            )
            .with_for_update()
        )
    )
    for other in existing_confirmed:
        if other.ask_id == ask_id:
            continue
        if link_origin == "feed" and not force_override and other.user_locked:
            return False
        other.link_state = "rejected"
        other.confirmed_item_key = None
        other.updated_at = now
    if existing_confirmed:
        session.flush()

    session.execute(
        delete(SqlTaskBoardAskLink).where(
            SqlTaskBoardAskLink.workspace_id == ws,
            SqlTaskBoardAskLink.owner_id == owner,
            SqlTaskBoardAskLink.source_id == source_id,
            SqlTaskBoardAskLink.uid == uid,
            SqlTaskBoardAskLink.ask_id != ask_id,
            SqlTaskBoardAskLink.link_state == "suggested",
        )
    )

    if target is None:
        session.add(
            SqlTaskBoardAskLink(
                workspace_id=ws,
                owner_id=owner,
                ask_id=ask_id,
                source_id=source_id,
                uid=uid,
                link_state="confirmed",
                link_origin=link_origin,
                user_locked=user_locked,
                suggested_group_id=None,
                confirmed_item_key=item_key,
                confidence=1.0,
                reason=None,
                updated_at=now,
            )
        )
        return True

    changed = (
        target.link_state != "confirmed"
        or target.confirmed_item_key != item_key
        or (user_locked and not target.user_locked)
    )
    target.link_state = "confirmed"
    if force_override or not target.user_locked:
        target.link_origin = link_origin
    if user_locked:
        target.user_locked = True
    target.suggested_group_id = None
    target.confirmed_item_key = item_key
    target.updated_at = now
    return changed


NATIVE_CLOSE_OFFER_PREFIX = "native-close:"


def native_close_offer_id(item_id: str, close_marker: str) -> str:
    """Derive a deterministic Offer ID per native task close transition."""
    token = hashlib.sha256(f"{item_id}\0{close_marker}".encode()).hexdigest()[:32]
    return f"{NATIVE_CLOSE_OFFER_PREFIX}{token}"


def _upsert_acceptance_offer_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    source_id: str,
    ask_id: str | None,
    uid: str | None,
    project_key: str | None,
    delivery_summary: str | None,
    delivery_ref: str | None,
    offer_id: str | None,
    auto_accept_days: int,
    now: float,
    offered_at: float | None = None,
    state: Literal["pending", "withdrawn"] = "pending",
    from_feed: bool = False,
    mark_dirty: bool = True,
    supersede_pending: bool | None = None,
    allow_reserved_prefix: bool = False,
) -> tuple[SqlTaskBoardAcceptanceOffer, bool]:
    """Upsert or create an acceptance offer under owner lock, returning ``(row, changed)``."""
    resolved_ask: SqlTaskBoardAsk | None = None
    if ask_id is not None:
        resolved_ask = session.get(
            SqlTaskBoardAsk,
            (ws, owner, ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        if resolved_ask is None and not from_feed:
            raise ReportError("not_found", "ask_id", "Ask not found", status=404)

    resolved_item: SqlTaskBoardItem | None = None
    if uid is not None:
        resolved_item = session.get(
            SqlTaskBoardItem,
            (ws, owner, source_id, uid),
            populate_existing=True,
        )
        if resolved_item is None and not from_feed:
            raise ReportError("not_found", "uid", "Task not found", status=404)

    if ask_id is None and uid is None:
        raise ReportError("bad_value", "ask_id", "Offer requires ask_id or uid")

    if (
        not from_feed
        and not allow_reserved_prefix
        and isinstance(offer_id, str)
        and offer_id.startswith(NATIVE_CLOSE_OFFER_PREFIX)
    ):
        raise ReportError(
            "bad_value",
            "offer_id",
            "Offer id prefix is reserved for close transitions",
            status=422,
        )

    effective_offer_id = offer_id or f"offer_{uuid.uuid4().hex[:24]}"
    existing = session.get(
        SqlTaskBoardAcceptanceOffer,
        (ws, owner, source_id, effective_offer_id),
        with_for_update=True,
        populate_existing=True,
    )

    preserve_existing_ask = False
    effective_ask_id = ask_id
    if (
        existing is not None
        and from_feed
        and state == "withdrawn"
        and ask_id is None
        and (uid is None or existing.uid == uid)
    ):
        preserve_existing_ask = True
        effective_ask_id = existing.ask_id
    if effective_ask_id is None and not preserve_existing_ask and uid is not None:
        effective_ask_id = session.scalar(
            select(SqlTaskBoardAskLink.ask_id).where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.source_id == source_id,
                SqlTaskBoardAskLink.uid == uid,
                SqlTaskBoardAskLink.link_state == "confirmed",
            )
        )
    if effective_ask_id is not None and resolved_ask is None:
        resolved_ask = session.get(
            SqlTaskBoardAsk,
            (ws, owner, effective_ask_id),
            with_for_update=True,
            populate_existing=True,
        )

    inferred_project = (
        project_key
        if project_key is not None
        else (
            resolved_ask.project_key
            if resolved_ask is not None
            else (resolved_item.project_key if resolved_item is not None else "")
        )
    )[:72]

    effective_offered_at = offered_at if offered_at is not None else now
    expires_at = (
        effective_offered_at + auto_accept_days * 86400.0
        if (state == "pending" and auto_accept_days > 0)
        else None
    )
    summary_text = delivery_summary[:500] if isinstance(delivery_summary, str) else None
    ref_text = delivery_ref[:255] if isinstance(delivery_ref, str) else None

    if existing is not None:
        ask_conflict = (
            existing.ask_id is not None
            and effective_ask_id is not None
            and existing.ask_id != effective_ask_id
        )
        task_conflict = existing.uid is not None and uid is not None and existing.uid != uid
        project_conflict = (
            existing.project_key and inferred_project and existing.project_key != inferred_project
        )
        if ask_conflict or task_conflict or project_conflict:
            raise ReportError(
                "bad_value",
                "omnigent.ai:acceptance.offerId" if from_feed else "offer_id",
                "Offer conflicts with existing ask or project",
                status=422,
            )
        if existing.state in FINALIZED_OFFER_STATES:
            return existing, False
        target_ask_id = (
            effective_ask_id
            if (existing.ask_id is None and effective_ask_id is not None)
            else existing.ask_id
        )
        target_uid = uid if (existing.uid is None and uid is not None) else existing.uid
        offer_changed = (
            existing.state != state
            or existing.offered_at != effective_offered_at
            or existing.expires_at != expires_at
            or existing.delivery_summary != summary_text
            or existing.delivery_ref != ref_text
            or existing.ask_id != target_ask_id
            or existing.uid != target_uid
        )
        if not offer_changed:
            return existing, False
        existing.state = state
        existing.offered_at = effective_offered_at
        existing.expires_at = expires_at
        existing.delivery_summary = summary_text
        existing.delivery_ref = ref_text
        existing.ask_id = target_ask_id
        existing.uid = target_uid
    else:
        should_supersede = (offer_id is None) if supersede_pending is None else supersede_pending
        if (
            not from_feed
            and should_supersede
            and effective_ask_id is not None
            and state == "pending"
        ):
            # Supersede earlier pending native offers on the same Ask so at most one awaits action.
            for prior_pending in session.scalars(
                select(SqlTaskBoardAcceptanceOffer)
                .where(
                    SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                    SqlTaskBoardAcceptanceOffer.owner_id == owner,
                    SqlTaskBoardAcceptanceOffer.source_id == source_id,
                    SqlTaskBoardAcceptanceOffer.ask_id == effective_ask_id,
                    SqlTaskBoardAcceptanceOffer.state == "pending",
                )
                .with_for_update()
            ):
                prior_pending.state = "withdrawn"
                prior_pending.expires_at = None

        existing = SqlTaskBoardAcceptanceOffer(
            workspace_id=ws,
            owner_id=owner,
            source_id=source_id,
            offer_id=effective_offer_id,
            ask_id=effective_ask_id,
            uid=uid,
            project_key=inferred_project,
            state=state,
            offered_at=effective_offered_at,
            expires_at=expires_at,
            decided_at=None,
            delivery_summary=summary_text,
            delivery_ref=ref_text,
            feedback_text=None,
            followup_ask_id=None,
            undo_until=None,
            daily_notice_date=None,
            responded_rev=0,
        )
        session.add(existing)

    if resolved_ask is not None:
        resolved_ask.evidence_rev += 1
        resolved_ask.updated_at = max(resolved_ask.updated_at, now)
    if mark_dirty:
        mark_project_dirty_in_tx(session, ws, owner, inferred_project, now)
    return existing, True


def create_acceptance_offer_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    source_id: str,
    ask_id: str | None,
    uid: str | None,
    project_key: str | None,
    delivery_summary: str | None,
    delivery_ref: str | None,
    offer_id: str | None,
    auto_accept_days: int,
    now: float,
    offered_at: float | None = None,
    state: Literal["pending", "withdrawn"] = "pending",
    from_feed: bool = False,
    supersede_pending: bool | None = None,
    allow_reserved_prefix: bool = False,
) -> SqlTaskBoardAcceptanceOffer:
    """Upsert or create an acceptance offer under owner lock with replay & conflict guards."""
    offer, _changed = _upsert_acceptance_offer_in_tx(
        session,
        ws,
        owner,
        source_id=source_id,
        ask_id=ask_id,
        uid=uid,
        project_key=project_key,
        delivery_summary=delivery_summary,
        delivery_ref=delivery_ref,
        offer_id=offer_id,
        auto_accept_days=auto_accept_days,
        now=now,
        offered_at=offered_at,
        state=state,
        from_feed=from_feed,
        supersede_pending=supersede_pending,
        allow_reserved_prefix=allow_reserved_prefix,
    )
    return offer


def sync_item_ask_and_offer_from_body_in_tx(
    session: Session,
    ws: int,
    owner: str,
    item: SqlTaskBoardItem,
    *,
    auto_accept_days: int,
    now: float,
    mark_dirty: bool,
    sync_ask: bool = True,
    sync_acceptance: bool = True,
    defer_dirty: bool = False,
) -> bool:
    """Synchronize ``omnigent.ai:ask`` and ``omnigent.ai:acceptance`` from one visible item."""
    body = item.body
    ask_meta = body.get("omnigent.ai:ask")
    resolved_ask_id: str | None = None
    changed_digest_state = False

    if sync_ask and isinstance(ask_meta, Mapping) and isinstance(ask_meta.get("id"), str):
        ext_id = ask_meta["id"]
        is_native_item = item.source_id == NATIVE_SOURCE
        ask_id = external_ask_pk(item.source_id, ext_id)
        ask_row = session.scalar(
            select(SqlTaskBoardAsk)
            .where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.source_id == item.source_id,
                SqlTaskBoardAsk.external_ask_id == ext_id,
            )
            .with_for_update()
        )
        if ask_row is None:
            ask_row = session.get(
                SqlTaskBoardAsk,
                (ws, owner, ask_id),
                with_for_update=True,
                populate_existing=True,
            )
        title = str(ask_meta.get("title") or body.get("title") or ext_id)[:500]
        quote_raw = ask_meta.get("quote")
        quote = str(quote_raw) if isinstance(quote_raw, str) else None
        raw_sid = ask_meta.get("originSessionId")
        origin_sid = _normalize_session_id(raw_sid if isinstance(raw_sid, str) else None)
        raw_mid = ask_meta.get("originMessageId")
        origin_mid = (
            raw_mid.strip()[:128] if isinstance(raw_mid, str) and raw_mid.strip() else None
        )
        raw_span = ask_meta.get("originSpan")
        origin_span = (
            raw_span.strip()[:64] if isinstance(raw_span, str) and raw_span.strip() else None
        )
        origin_url = (
            f"/sessions/{origin_sid}?message={origin_mid}" if origin_sid and origin_mid else None
        )
        reopened_raw = ask_meta.get("reopenedFromAskId")
        reopened_from = (
            external_ask_pk(item.source_id, reopened_raw)
            if isinstance(reopened_raw, str) and reopened_raw
            else None
        )
        raw_created = ask_meta.get("createdAt")
        created_at = utc_timestamp(raw_created) if isinstance(raw_created, str) else now
        dedupe_key = build_origin_dedupe_key(origin_sid, origin_mid, origin_span)
        if ask_row is None and dedupe_key is not None:
            existing_origin = session.scalar(
                select(SqlTaskBoardAsk)
                .where(
                    SqlTaskBoardAsk.workspace_id == ws,
                    SqlTaskBoardAsk.owner_id == owner,
                    SqlTaskBoardAsk.origin_dedupe_key == dedupe_key,
                )
                .with_for_update()
            )
            if existing_origin is not None:
                if existing_origin.source_id is None and existing_origin.external_ask_id is None:
                    existing_origin.source_id = item.source_id
                    existing_origin.external_ask_id = ext_id
                    ask_row = existing_origin
                else:
                    # Another source-owned Ask already claims this origin; keep distinct Ask row.
                    dedupe_key = None
        content_sha = compute_ask_content_sha(
            title=title,
            quote=quote,
            shelved_at=ask_row.shelved_at if ask_row is not None else None,
            closed_at=ask_row.closed_at if ask_row is not None else None,
        )
        if ask_row is None:
            ask_row = SqlTaskBoardAsk(
                workspace_id=ws,
                owner_id=owner,
                ask_id=ask_id,
                source_id=item.source_id,
                external_ask_id=ext_id,
                project_key=item.project_key,
                source_kind="native" if is_native_item else "feed",
                title=title,
                quote=quote,
                origin_session_id=origin_sid,
                origin_message_id=origin_mid,
                origin_url=origin_url,
                origin_dedupe_key=dedupe_key,
                reopened_from_ask_id=reopened_from,
                shelved_at=None,
                closed_at=None,
                evidence_rev=1,
                summary_text=None,
                summary_evidence_rev=None,
                summary_updated_at=None,
                content_sha=content_sha,
                created_at=created_at,
                updated_at=now,
            )
            session.add(ask_row)
            changed_digest_state = True
        else:
            if (
                ask_row.title != title
                or ask_row.quote != quote
                or ask_row.project_key != item.project_key
                or ask_row.origin_url != origin_url
                or ask_row.reopened_from_ask_id != reopened_from
                or ask_row.content_sha != content_sha
            ):
                ask_row.title = title
                ask_row.quote = quote
                ask_row.project_key = item.project_key
                ask_row.origin_session_id = origin_sid
                ask_row.origin_message_id = origin_mid
                ask_row.origin_url = origin_url
                ask_row.reopened_from_ask_id = reopened_from
                ask_row.content_sha = content_sha
                ask_row.evidence_rev += 1
                ask_row.updated_at = now
                changed_digest_state = True

        resolved_ask_id = ask_row.ask_id
        link_changed = bind_confirmed_link_in_tx(
            session,
            ws,
            owner,
            resolved_ask_id,
            item.source_id,
            item.uid,
            link_origin="native" if is_native_item else "feed",
            user_locked=False,
            now=now,
        )
        if link_changed:
            ask_row.evidence_rev += 1
            ask_row.updated_at = now
            changed_digest_state = True

    acc_meta = body.get("omnigent.ai:acceptance")
    if (
        sync_acceptance
        and isinstance(acc_meta, Mapping)
        and isinstance(acc_meta.get("offerId"), str)
    ):
        if (
            resolved_ask_id is None
            and isinstance(ask_meta, Mapping)
            and isinstance(ask_meta.get("id"), str)
        ):
            ext_id = ask_meta["id"]
            existing_feed_ask_id = session.scalar(
                select(SqlTaskBoardAsk.ask_id).where(
                    SqlTaskBoardAsk.workspace_id == ws,
                    SqlTaskBoardAsk.owner_id == owner,
                    SqlTaskBoardAsk.source_id == item.source_id,
                    SqlTaskBoardAsk.external_ask_id == ext_id,
                )
            )
            if existing_feed_ask_id is None:
                pk = external_ask_pk(item.source_id, ext_id)
                if session.get(SqlTaskBoardAsk, (ws, owner, pk)) is not None:
                    existing_feed_ask_id = pk
            resolved_ask_id = existing_feed_ask_id
        _offer, offer_changed = _upsert_acceptance_offer_in_tx(
            session,
            ws,
            owner,
            source_id=item.source_id,
            ask_id=resolved_ask_id,
            uid=item.uid,
            project_key=item.project_key,
            delivery_summary=acc_meta.get("deliverySummary"),
            delivery_ref=acc_meta.get("deliveryRef"),
            offer_id=acc_meta["offerId"],
            auto_accept_days=auto_accept_days,
            now=now,
            offered_at=utc_timestamp(acc_meta["offeredAt"]),
            state=acc_meta["state"],
            from_feed=item.source_id != NATIVE_SOURCE,
            mark_dirty=not defer_dirty,
        )
        if offer_changed:
            changed_digest_state = True

    needs_dirty = mark_dirty or changed_digest_state
    if needs_dirty and not defer_dirty:
        bump_item_asks_in_tx(session, ws, owner, item.source_id, item.uid, now)
        mark_project_dirty_in_tx(session, ws, owner, item.project_key, now)
    return needs_dirty


def withdraw_for_gone_items_in_tx(
    session: Session,
    ws: int,
    owner: str,
    rows: Sequence[SqlTaskBoardItem],
    now: float,
) -> None:
    """Withdraw pending offers and drop suggested links for removed/gone items."""
    if not rows:
        return
    by_source: dict[str, set[str]] = {}
    affected_projects: set[str] = set()
    for row in rows:
        by_source.setdefault(row.source_id, set()).add(row.uid)
        affected_projects.add(row.project_key)
    for source_id, uids in by_source.items():
        sorted_uids = sorted(uids)
        for offset in range(0, len(sorted_uids), 500):
            chunk = sorted_uids[offset : offset + 500]
            for offer in session.scalars(
                select(SqlTaskBoardAcceptanceOffer)
                .where(
                    SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                    SqlTaskBoardAcceptanceOffer.owner_id == owner,
                    SqlTaskBoardAcceptanceOffer.source_id == source_id,
                    SqlTaskBoardAcceptanceOffer.uid.in_(chunk),
                    SqlTaskBoardAcceptanceOffer.state == "pending",
                )
                .with_for_update()
            ):
                offer.state = "withdrawn"
                offer.expires_at = None
            session.execute(
                delete(SqlTaskBoardAskLink).where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                    SqlTaskBoardAskLink.source_id == source_id,
                    SqlTaskBoardAskLink.uid.in_(chunk),
                    SqlTaskBoardAskLink.link_state == "suggested",
                )
            )
            bump_items_asks_in_tx(session, ws, owner, source_id, chunk, now)
    for project_key in sorted(affected_projects):
        mark_project_dirty_in_tx(session, ws, owner, project_key, now)


def cleanup_deleted_source_digest_in_tx(
    session: Session,
    ws: int,
    owner: str,
    source_id: str,
    now: float,
) -> None:
    """Retract still-pending offers and delete item links while keeping finalized decisions."""
    affected_projects: set[str] = set()
    for offer in session.scalars(
        select(SqlTaskBoardAcceptanceOffer)
        .where(
            SqlTaskBoardAcceptanceOffer.workspace_id == ws,
            SqlTaskBoardAcceptanceOffer.owner_id == owner,
            SqlTaskBoardAcceptanceOffer.source_id == source_id,
            SqlTaskBoardAcceptanceOffer.state == "pending",
        )
        .with_for_update()
    ):
        offer.state = "withdrawn"
        offer.expires_at = None
        affected_projects.add(offer.project_key)

    for ask in session.scalars(
        select(SqlTaskBoardAsk).where(
            SqlTaskBoardAsk.workspace_id == ws,
            SqlTaskBoardAsk.owner_id == owner,
            SqlTaskBoardAsk.source_id == source_id,
        )
    ):
        affected_projects.add(ask.project_key)

    session.execute(
        delete(SqlTaskBoardAskLink).where(
            SqlTaskBoardAskLink.workspace_id == ws,
            SqlTaskBoardAskLink.owner_id == owner,
            SqlTaskBoardAskLink.source_id == source_id,
        )
    )
    for project_key in sorted(affected_projects):
        mark_project_dirty_in_tx(session, ws, owner, project_key, now)


def create_ask_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    project_key: str,
    title: str,
    quote: str | None = None,
    origin_session_id: str | None = None,
    origin_message_id: str | None = None,
    origin_url: str | None = None,
    origin_span: str | None = None,
    reopened_from_ask_id: str | None = None,
    source_kind: str = "native",
    now: float,
) -> dict[str, Any]:
    """Create or dedupe an Ask inside an owner-locked transaction."""
    clean_title = title.strip() if isinstance(title, str) else ""
    if not clean_title or len(clean_title) > 500:
        raise ReportError(
            "bad_value", "title", "Ask title must contain 1–500 non-blank characters"
        )
    if source_kind not in {"native", "feed", "user"}:
        raise ReportError("bad_value", "source_kind", "Invalid ask source_kind")
    norm_project = (project_key or "")[:72]
    norm_sid = _normalize_session_id(origin_session_id)
    clean_mid = (
        origin_message_id.strip()[:128]
        if isinstance(origin_message_id, str) and origin_message_id.strip()
        else None
    )
    clean_span = (
        origin_span.strip()[:64] if isinstance(origin_span, str) and origin_span.strip() else None
    )
    dedupe_key = build_origin_dedupe_key(norm_sid, clean_mid, clean_span)
    if dedupe_key is not None:
        existing = session.scalar(
            select(SqlTaskBoardAsk).where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.origin_dedupe_key == dedupe_key,
            )
        )
        if existing is not None:
            links = list(
                session.scalars(
                    select(SqlTaskBoardAskLink).where(
                        SqlTaskBoardAskLink.workspace_id == ws,
                        SqlTaskBoardAskLink.owner_id == owner,
                        SqlTaskBoardAskLink.ask_id == existing.ask_id,
                    )
                )
            )
            offers = list(
                session.scalars(
                    select(SqlTaskBoardAcceptanceOffer).where(
                        SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                        SqlTaskBoardAcceptanceOffer.owner_id == owner,
                        SqlTaskBoardAcceptanceOffer.ask_id == existing.ask_id,
                    )
                )
            )
            return {"ask": serialize_ask(existing, links=links, offers=offers), "created": False}

    if reopened_from_ask_id is not None:
        prior = session.get(SqlTaskBoardAsk, (ws, owner, reopened_from_ask_id))
        if prior is None:
            raise ReportError(
                "not_found", "reopened_from_ask_id", "Prior ask not found", status=404
            )

    resolved_url = origin_url[:500] if isinstance(origin_url, str) and origin_url else None
    if resolved_url is None and norm_sid and clean_mid:
        resolved_url = f"/sessions/{norm_sid}?message={clean_mid}"[:500]

    ask_id = f"ask_{uuid.uuid4().hex[:24]}"
    clean_quote = quote[:2000] if isinstance(quote, str) and quote else None
    row = SqlTaskBoardAsk(
        workspace_id=ws,
        owner_id=owner,
        ask_id=ask_id,
        source_id=None,
        external_ask_id=None,
        project_key=norm_project,
        source_kind=source_kind,
        title=clean_title,
        quote=clean_quote,
        origin_session_id=norm_sid,
        origin_message_id=clean_mid,
        origin_url=resolved_url,
        origin_dedupe_key=dedupe_key,
        reopened_from_ask_id=reopened_from_ask_id,
        shelved_at=None,
        closed_at=None,
        evidence_rev=1,
        summary_text=None,
        summary_evidence_rev=None,
        summary_updated_at=None,
        content_sha=compute_ask_content_sha(
            title=clean_title,
            quote=clean_quote,
            shelved_at=None,
            closed_at=None,
        ),
        created_at=now,
        updated_at=now,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        if dedupe_key is None:
            raise
        existing = session.scalar(
            select(SqlTaskBoardAsk).where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.origin_dedupe_key == dedupe_key,
            )
        )
        if existing is None:
            raise
        return {"ask": serialize_ask(existing), "created": False}

    mark_project_dirty_in_tx(session, ws, owner, norm_project, now)
    return {"ask": serialize_ask(row), "created": True}


def get_ask_in_tx(session: Session, ws: int, owner: str, ask_id: str) -> dict[str, Any] | None:
    ask = session.get(SqlTaskBoardAsk, (ws, owner, ask_id))
    if ask is None:
        return None
    links = list(
        session.scalars(
            select(SqlTaskBoardAskLink)
            .where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.ask_id == ask_id,
            )
            .order_by(SqlTaskBoardAskLink.source_id, SqlTaskBoardAskLink.uid)
        )
    )
    offers = list(
        session.scalars(
            select(SqlTaskBoardAcceptanceOffer)
            .where(
                SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                SqlTaskBoardAcceptanceOffer.owner_id == owner,
                SqlTaskBoardAcceptanceOffer.ask_id == ask_id,
            )
            .order_by(
                SqlTaskBoardAcceptanceOffer.offered_at.desc(),
                SqlTaskBoardAcceptanceOffer.offer_id,
            )
        )
    )
    return serialize_ask(ask, links=links, offers=offers)


def resolve_session_active_ask_in_tx(
    session: Session,
    ws: int,
    owner: str,
    session_ids: Sequence[str],
    *,
    project_key: str | None = None,
) -> str | None:
    """Resolve the active open Ask for a session hierarchy via origin or active task links."""
    norm_ids: list[str] = []
    seen: set[str] = set()
    for raw in session_ids:
        sid = _normalize_session_id(raw)
        if sid and sid not in seen:
            seen.add(sid)
            norm_ids.append(sid)
    if not norm_ids:
        return None

    stmt = select(SqlTaskBoardAsk.ask_id).where(
        SqlTaskBoardAsk.workspace_id == ws,
        SqlTaskBoardAsk.owner_id == owner,
        SqlTaskBoardAsk.origin_session_id.in_(norm_ids),
        SqlTaskBoardAsk.closed_at.is_(None),
        SqlTaskBoardAsk.shelved_at.is_(None),
    )
    if project_key is not None:
        stmt = stmt.where(SqlTaskBoardAsk.project_key == project_key[:72])
    found = session.scalar(
        stmt.order_by(SqlTaskBoardAsk.updated_at.desc(), SqlTaskBoardAsk.ask_id.desc()).limit(1)
    )
    if found is not None:
        return found

    link_stmt = (
        select(SqlTaskBoardAsk.ask_id)
        .join(
            SqlTaskBoardAskLink,
            (SqlTaskBoardAskLink.workspace_id == SqlTaskBoardAsk.workspace_id)
            & (SqlTaskBoardAskLink.owner_id == SqlTaskBoardAsk.owner_id)
            & (SqlTaskBoardAskLink.ask_id == SqlTaskBoardAsk.ask_id),
        )
        .join(
            SqlTaskBoardSessionTask,
            (SqlTaskBoardSessionTask.workspace_id == SqlTaskBoardAskLink.workspace_id)
            & (SqlTaskBoardSessionTask.owner_id == SqlTaskBoardAskLink.owner_id)
            & (SqlTaskBoardSessionTask.source_id == SqlTaskBoardAskLink.source_id)
            & (SqlTaskBoardSessionTask.uid == SqlTaskBoardAskLink.uid),
        )
        .where(
            SqlTaskBoardAsk.workspace_id == ws,
            SqlTaskBoardAsk.owner_id == owner,
            SqlTaskBoardAsk.closed_at.is_(None),
            SqlTaskBoardAsk.shelved_at.is_(None),
            SqlTaskBoardAskLink.link_state == "confirmed",
            SqlTaskBoardSessionTask.session_id.in_(norm_ids),
        )
    )
    if project_key is not None:
        link_stmt = link_stmt.where(SqlTaskBoardAsk.project_key == project_key[:72])
    return session.scalar(
        link_stmt.order_by(SqlTaskBoardAsk.updated_at.desc(), SqlTaskBoardAsk.ask_id.desc()).limit(
            1
        )
    )


def update_ask_link_in_tx(
    session: Session,
    ws: int,
    owner: str,
    ask_id: str,
    *,
    source_id: str,
    uid: str,
    action: LinkAction,
    now: float,
) -> dict[str, Any]:
    """Confirm, reject (split), or unlink an item from an Ask."""
    ask = session.get(
        SqlTaskBoardAsk,
        (ws, owner, ask_id),
        with_for_update=True,
        populate_existing=True,
    )
    if ask is None:
        raise ReportError("not_found", "ask_id", "Ask not found", status=404)
    item = session.get(SqlTaskBoardItem, (ws, owner, source_id, uid), populate_existing=True)
    if item is None:
        raise ReportError("not_found", "uid", "Task not found", status=404)

    if action == "confirm":
        bind_confirmed_link_in_tx(
            session,
            ws,
            owner,
            ask_id,
            source_id,
            uid,
            link_origin="user",
            user_locked=True,
            now=now,
            force_override=True,
        )
    elif action == "reject":
        link = session.get(
            SqlTaskBoardAskLink,
            (ws, owner, ask_id, source_id, uid),
            with_for_update=True,
            populate_existing=True,
        )
        if link is None:
            session.add(
                SqlTaskBoardAskLink(
                    workspace_id=ws,
                    owner_id=owner,
                    ask_id=ask_id,
                    source_id=source_id,
                    uid=uid,
                    link_state="rejected",
                    link_origin="user",
                    user_locked=True,
                    suggested_group_id=None,
                    confirmed_item_key=None,
                    confidence=None,
                    reason=None,
                    updated_at=now,
                )
            )
        else:
            link.link_state = "rejected"
            link.link_origin = "user"
            link.user_locked = True
            link.confirmed_item_key = None
            link.updated_at = now
    elif action == "unlink":
        session.execute(
            delete(SqlTaskBoardAskLink).where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.ask_id == ask_id,
                SqlTaskBoardAskLink.source_id == source_id,
                SqlTaskBoardAskLink.uid == uid,
            )
        )
    else:
        raise ReportError("bad_value", "action", "Expected confirm, reject, or unlink")

    ask.evidence_rev += 1
    ask.updated_at = max(ask.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask.project_key or item.project_key, now)
    session.flush()
    payload = get_ask_in_tx(session, ws, owner, ask_id)
    assert payload is not None
    return payload


def confirm_ask_group_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    project_key: str,
    title: str | None,
    item_refs: Sequence[tuple[str, str]],
    ask_id: str | None,
    now: float,
) -> dict[str, Any]:
    """Bind a candidate group of items under an Ask, creating the first Ask if needed."""
    deduped_refs = list(dict.fromkeys(item_refs))
    if not deduped_refs:
        raise ReportError("bad_value", "item_refs", "At least one task reference is required")

    items: list[SqlTaskBoardItem] = []
    for src, uid in deduped_refs:
        row = session.get(SqlTaskBoardItem, (ws, owner, src, uid), populate_existing=True)
        if row is None:
            raise ReportError("not_found", "item_refs", f"Task {src}/{uid} not found", status=404)
        items.append(row)

    target_project = (project_key or items[0].project_key or "")[:72]
    if ask_id is None or ask_id == "new":
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            raise ReportError("bad_value", "title", "New ask requires a non-blank title")
        created = create_ask_in_tx(
            session,
            ws,
            owner,
            project_key=target_project,
            title=clean_title,
            source_kind="user",
            now=now,
        )
        resolved_ask_id = created["ask"]["ask_id"]
        ask_row = session.get(
            SqlTaskBoardAsk,
            (ws, owner, resolved_ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        assert ask_row is not None
    else:
        resolved_ask_id = ask_id
        ask_row = session.get(
            SqlTaskBoardAsk,
            (ws, owner, resolved_ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        if ask_row is None:
            raise ReportError("not_found", "ask_id", "Ask not found", status=404)

    for src, uid in deduped_refs:
        bind_confirmed_link_in_tx(
            session,
            ws,
            owner,
            resolved_ask_id,
            src,
            uid,
            link_origin="user",
            user_locked=True,
            now=now,
            force_override=True,
        )

    ask_row.evidence_rev += 1
    ask_row.updated_at = max(ask_row.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask_row.project_key or target_project, now)
    session.flush()
    payload = get_ask_in_tx(session, ws, owner, resolved_ask_id)
    assert payload is not None
    return payload


def shelve_ask_in_tx(
    session: Session,
    ws: int,
    owner: str,
    ask_id: str,
    *,
    shelved: bool,
    now: float,
) -> dict[str, Any]:
    """Shelve or unshelve an Ask cleanly."""
    ask = session.get(
        SqlTaskBoardAsk,
        (ws, owner, ask_id),
        with_for_update=True,
        populate_existing=True,
    )
    if ask is None:
        raise ReportError("not_found", "ask_id", "Ask not found", status=404)
    ask.shelved_at = now if shelved else None
    ask.content_sha = compute_ask_content_sha(
        title=ask.title,
        quote=ask.quote,
        shelved_at=ask.shelved_at,
        closed_at=ask.closed_at,
    )
    ask.evidence_rev += 1
    ask.updated_at = max(ask.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask.project_key, now)
    session.flush()
    payload = get_ask_in_tx(session, ws, owner, ask_id)
    assert payload is not None
    return payload


def reopen_ask_in_tx(
    session: Session,
    ws: int,
    owner: str,
    ask_id: str,
    *,
    title: str | None,
    now: float,
) -> dict[str, Any]:
    """Reopen an Ask in place, or fork a follow-up Ask if already accepted."""
    ask = session.get(
        SqlTaskBoardAsk,
        (ws, owner, ask_id),
        with_for_update=True,
        populate_existing=True,
    )
    if ask is None:
        raise ReportError("not_found", "ask_id", "Ask not found", status=404)

    has_accepted = (
        session.scalar(
            select(SqlTaskBoardAcceptanceOffer.offer_id)
            .where(
                SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                SqlTaskBoardAcceptanceOffer.owner_id == owner,
                SqlTaskBoardAcceptanceOffer.ask_id == ask_id,
                SqlTaskBoardAcceptanceOffer.state.in_(("accepted", "auto_accepted")),
            )
            .limit(1)
        )
        is not None
    )
    if has_accepted:
        followup_title = title.strip() if isinstance(title, str) and title.strip() else ask.title
        created = create_ask_in_tx(
            session,
            ws,
            owner,
            project_key=ask.project_key,
            title=followup_title,
            quote=ask.quote,
            origin_session_id=ask.origin_session_id,
            origin_url=ask.origin_url,
            reopened_from_ask_id=ask.ask_id,
            source_kind="user",
            now=now,
        )
        return {"ask": created["ask"], "followup_created": True}

    ask.closed_at = None
    ask.shelved_at = None
    ask.content_sha = compute_ask_content_sha(
        title=ask.title,
        quote=ask.quote,
        shelved_at=None,
        closed_at=None,
    )
    ask.evidence_rev += 1
    ask.updated_at = max(ask.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask.project_key, now)
    session.flush()
    payload = get_ask_in_tx(session, ws, owner, ask_id)
    assert payload is not None
    return {"ask": payload, "followup_created": False}


def now_ts(now: datetime | None = None) -> float:
    return now.timestamp() if now is not None else datetime.now(UTC).timestamp()
