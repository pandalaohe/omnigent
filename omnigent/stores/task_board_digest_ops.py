"""Transactional storage helpers for task-board Asks, links, offers, and digest queue."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

import rfc8785
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlProject,
    SqlTaskBoardAcceptanceOffer,
    SqlTaskBoardAsk,
    SqlTaskBoardAskLink,
    SqlTaskBoardItem,
    SqlTaskBoardOrganizerQueue,
    SqlTaskBoardSessionTask,
    SqlTaskBoardSource,
)
from omnigent.server.task_board.models import (
    NATIVE_SOURCE,
    ReportError,
    utc_text,
    utc_timestamp,
)
from omnigent.stores.task_board_snapshots import is_counter_visible, is_shadow
from omnigent.util.uuid import normalize_uuid, parse_uuid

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


def confirmed_item_key(source_id: str, uid: str) -> str:
    """Build the canonical single-confirmed-item uniqueness key."""
    return f"{source_id}/{uid}"[:320]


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
    *,
    reset_item_cursor: bool = False,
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
        "next_due_at": now,
        "updated_at": now,
    }
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        mysql_updates: dict[str, Any] = {
            "dirty_rev": func.greatest(
                SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                SqlTaskBoardOrganizerQueue.processed_rev + 1,
            ),
            "updated_at": now,
        }
        if reset_item_cursor:
            mysql_updates["item_cursor"] = None
        stmt: Any = (
            mysql_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_duplicate_key_update(**mysql_updates)
        )
    elif dialect == "sqlite":
        sqlite_updates: dict[str, Any] = {
            "dirty_rev": func.max(
                SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                SqlTaskBoardOrganizerQueue.processed_rev + 1,
            ),
            "updated_at": now,
        }
        if reset_item_cursor:
            sqlite_updates["item_cursor"] = None
        stmt = (
            sqlite_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "owner_id", "project_key"],
                set_=sqlite_updates,
            )
        )
    else:
        pg_updates: dict[str, Any] = {
            "dirty_rev": func.greatest(
                SqlTaskBoardOrganizerQueue.dirty_rev + 1,
                SqlTaskBoardOrganizerQueue.processed_rev + 1,
            ),
            "updated_at": now,
        }
        if reset_item_cursor:
            pg_updates["item_cursor"] = None
        stmt = (
            pg_insert(SqlTaskBoardOrganizerQueue)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["workspace_id", "owner_id", "project_key"],
                set_=pg_updates,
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
    item_key = confirmed_item_key(source_id, uid)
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

    reset_cursor = action in {"unlink", "reject"}
    ask_project = ask.project_key or item.project_key
    prune_empty_candidate_asks_in_tx(session, ws, owner, ask_project)
    ask.evidence_rev += 1
    ask.updated_at = max(ask.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask_project, now, reset_item_cursor=reset_cursor)
    if item.project_key and item.project_key != ask_project:
        mark_project_dirty_in_tx(
            session, ws, owner, item.project_key, now, reset_item_cursor=reset_cursor
        )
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
        clear_other_candidate_links_in_tx(
            session, ws, owner, src, uid, keep_ask_id=resolved_ask_id
        )

    prune_empty_candidate_asks_in_tx(session, ws, owner, target_project)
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
    prune_empty_candidate_asks_in_tx(session, ws, owner, ask.project_key)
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
    prune_empty_candidate_asks_in_tx(session, ws, owner, ask.project_key)
    ask.evidence_rev += 1
    ask.updated_at = max(ask.updated_at, now)
    mark_project_dirty_in_tx(session, ws, owner, ask.project_key, now)
    session.flush()
    payload = get_ask_in_tx(session, ws, owner, ask_id)
    assert payload is not None
    return {"ask": payload, "followup_created": False}


def now_ts(now: datetime | None = None) -> float:
    return now.timestamp() if now is not None else datetime.now(UTC).timestamp()


def _utc_day_text(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).date().isoformat()


def _local_day_text(ts: float, tz_offset_minutes: int = 0) -> str:
    return datetime.fromtimestamp(ts + float(tz_offset_minutes) * 60.0, tz=UTC).date().isoformat()


def clear_other_candidate_links_in_tx(
    session: Session,
    ws: int,
    owner: str,
    source_id: str,
    uid: str,
    *,
    keep_ask_id: str | None = None,
) -> None:
    """Drop stale unconfirmed suggested links for *(source_id, uid)* after confirmation."""
    filters = [
        SqlTaskBoardAskLink.workspace_id == ws,
        SqlTaskBoardAskLink.owner_id == owner,
        SqlTaskBoardAskLink.source_id == source_id,
        SqlTaskBoardAskLink.uid == uid,
        SqlTaskBoardAskLink.link_state == "suggested",
    ]
    if keep_ask_id is not None:
        filters.append(SqlTaskBoardAskLink.ask_id != keep_ask_id)
    session.execute(delete(SqlTaskBoardAskLink).where(*filters))


def prune_empty_candidate_asks_in_tx(
    session: Session, ws: int, owner: str, project_key: str | None = None
) -> None:
    """Remove organizer-created tentative ``cand_*`` rows that hold zero links."""
    stmt = select(SqlTaskBoardAsk).where(
        SqlTaskBoardAsk.workspace_id == ws,
        SqlTaskBoardAsk.owner_id == owner,
        SqlTaskBoardAsk.ask_id.like("cand_%"),
    )
    if project_key is not None:
        stmt = stmt.where(SqlTaskBoardAsk.project_key == project_key)
    cand_asks = list(session.scalars(stmt))
    if not cand_asks:
        return
    cand_ids = [ask.ask_id for ask in cand_asks]
    active_link_asks = set(
        session.scalars(
            select(SqlTaskBoardAskLink.ask_id).where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.ask_id.in_(cand_ids),
            )
        ).all()
    )
    for ask in cand_asks:
        if ask.ask_id not in active_link_asks:
            session.delete(ask)


def _close_ask_on_acceptance_in_tx(
    session: Session, ws: int, owner: str, ask_id: str | None, now: float
) -> tuple[bool, float | None]:
    if not ask_id:
        return False, None
    ask = session.get(
        SqlTaskBoardAsk,
        (ws, owner, ask_id),
        with_for_update=True,
        populate_existing=True,
    )
    if ask is None:
        return False, None
    if ask.closed_at is None:
        prior_shelved = ask.shelved_at
        ask.closed_at = now
        ask.shelved_at = None
        ask.content_sha = compute_ask_content_sha(
            title=ask.title,
            quote=ask.quote,
            shelved_at=None,
            closed_at=now,
        )
        ask.evidence_rev += 1
        ask.updated_at = max(ask.updated_at, now)
        return True, prior_shelved
    return False, None


def _find_offer_locked(
    session: Session, ws: int, owner: str, offer_id: str, source_id: str | None
) -> SqlTaskBoardAcceptanceOffer:
    if source_id is not None:
        offer = session.get(
            SqlTaskBoardAcceptanceOffer,
            (ws, owner, source_id, offer_id),
            with_for_update=True,
            populate_existing=True,
        )
        if offer is None:
            raise ReportError("not_found", "offer_id", "Acceptance offer not found", status=404)
        return offer
    rows = list(
        session.scalars(
            select(SqlTaskBoardAcceptanceOffer)
            .where(
                SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                SqlTaskBoardAcceptanceOffer.owner_id == owner,
                SqlTaskBoardAcceptanceOffer.offer_id == offer_id,
            )
            .with_for_update()
            .limit(2)
        )
    )
    if not rows:
        raise ReportError("not_found", "offer_id", "Acceptance offer not found", status=404)
    if len(rows) > 1:
        raise ReportError(
            "conflict",
            "source",
            "Multiple sources hold this offer_id; specify source",
            status=409,
        )
    return rows[0]


def settle_expired_offers_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    now: float,
    limit: int = 200,
    tz_offset_minutes: int = 0,
) -> list[dict[str, Any]]:
    """Transition pending acceptance offers whose 3-day window has elapsed."""
    due_rows = list(
        session.scalars(
            select(SqlTaskBoardAcceptanceOffer)
            .where(
                SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                SqlTaskBoardAcceptanceOffer.owner_id == owner,
                SqlTaskBoardAcceptanceOffer.state == "pending",
                SqlTaskBoardAcceptanceOffer.expires_at.is_not(None),
                SqlTaskBoardAcceptanceOffer.expires_at <= now,
            )
            .order_by(
                SqlTaskBoardAcceptanceOffer.expires_at.asc(),
                SqlTaskBoardAcceptanceOffer.source_id.asc(),
                SqlTaskBoardAcceptanceOffer.offer_id.asc(),
            )
            .limit(limit)
            .with_for_update()
        )
    )
    if not due_rows:
        return []
    settled: list[dict[str, Any]] = []
    dirty_projects: set[str] = set()
    notice_day = _local_day_text(now, tz_offset_minutes)
    for offer in due_rows:
        if offer.state != "pending" or offer.expires_at is None or offer.expires_at > now:
            continue
        offer.state = "auto_accepted"
        offer.decided_at = now
        offer.undo_until = None
        offer.daily_notice_date = notice_day
        offer.responded_rev += 1
        offer.ask_closed_by_offer, offer.ask_prior_shelved_at = _close_ask_on_acceptance_in_tx(
            session, ws, owner, offer.ask_id, now
        )
        dirty_projects.add(offer.project_key)
        settled.append(serialize_offer(offer))
    for project_key in sorted(dirty_projects):
        mark_project_dirty_in_tx(session, ws, owner, project_key, now)
    session.flush()
    return settled


def respond_acceptance_offer_in_tx(
    session: Session,
    ws: int,
    owner: str,
    offer_id: str,
    *,
    decision: Literal["accept", "reject"],
    feedback: str | None = None,
    source_id: str | None = None,
    expected_rev: int | None = None,
    tz_offset_minutes: int = 0,
    now: float,
) -> dict[str, Any]:
    """Apply atomic user accept/reject decision or return a committed CAS conflict."""
    if decision not in {"accept", "reject"}:
        raise ReportError("bad_value", "decision", "Decision must be accept or reject")
    clean_feedback = (
        feedback.strip()[:1000] if isinstance(feedback, str) and feedback.strip() else None
    )
    if decision == "reject" and not clean_feedback:
        raise ReportError("bad_value", "feedback", "Rejection feedback is required")
    notice_day = _local_day_text(now, tz_offset_minutes)
    offer = _find_offer_locked(session, ws, owner, offer_id, source_id)
    if offer.state == "pending" and offer.expires_at is not None and offer.expires_at <= now:
        offer.state = "auto_accepted"
        offer.decided_at = now
        offer.undo_until = None
        offer.daily_notice_date = notice_day
        offer.responded_rev += 1
        offer.ask_closed_by_offer, offer.ask_prior_shelved_at = _close_ask_on_acceptance_in_tx(
            session, ws, owner, offer.ask_id, now
        )
        mark_project_dirty_in_tx(session, ws, owner, offer.project_key, now)
        session.flush()
        return {
            "applied": False,
            "conflict": True,
            "reason": "expired",
            "offer": serialize_offer(offer),
            "followup_ask": None,
        }
    if offer.state != "pending" or (
        expected_rev is not None and offer.responded_rev != expected_rev
    ):
        return {
            "applied": False,
            "conflict": True,
            "reason": "state_changed",
            "offer": serialize_offer(offer),
            "followup_ask": None,
        }

    if decision == "accept":
        offer.state = "accepted"
        offer.decided_at = now
        offer.undo_until = now + 30.0
        offer.daily_notice_date = notice_day
        offer.responded_rev += 1
        offer.ask_closed_by_offer, offer.ask_prior_shelved_at = _close_ask_on_acceptance_in_tx(
            session, ws, owner, offer.ask_id, now
        )
        mark_project_dirty_in_tx(session, ws, owner, offer.project_key, now)
        session.flush()
        return {
            "applied": True,
            "conflict": False,
            "reason": None,
            "offer": serialize_offer(offer),
            "followup_ask": None,
        }

    prior_ask = (
        session.get(
            SqlTaskBoardAsk,
            (ws, owner, offer.ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        if offer.ask_id
        else None
    )
    item_title: str | None = None
    if offer.uid:
        item_row = session.get(SqlTaskBoardItem, (ws, owner, offer.source_id, offer.uid))
        if item_row is not None and isinstance(item_row.body, Mapping):
            raw_title = item_row.body.get("title")
            if isinstance(raw_title, str) and raw_title.strip():
                item_title = raw_title.strip()
    followup_title = (
        (
            prior_ask.title
            if prior_ask is not None
            else item_title or offer.delivery_summary or ""
        ).strip()
        or "Follow-up task"
    )[:500]
    created = create_ask_in_tx(
        session,
        ws,
        owner,
        project_key=offer.project_key,
        title=followup_title,
        quote=clean_feedback or (prior_ask.quote if prior_ask is not None else None),
        origin_session_id=prior_ask.origin_session_id if prior_ask is not None else None,
        origin_url=prior_ask.origin_url if prior_ask is not None else None,
        reopened_from_ask_id=offer.ask_id if prior_ask is not None else None,
        source_kind="user",
        now=now,
    )
    followup_ask = created["ask"]
    offer.state = "rejected"
    offer.decided_at = now
    offer.undo_until = now + 30.0
    offer.feedback_text = clean_feedback
    offer.followup_ask_id = str(followup_ask["ask_id"])
    offer.daily_notice_date = None
    offer.ask_closed_by_offer = False
    offer.ask_prior_shelved_at = None
    offer.responded_rev += 1
    mark_project_dirty_in_tx(session, ws, owner, offer.project_key, now)
    session.flush()
    return {
        "applied": True,
        "conflict": False,
        "reason": None,
        "offer": serialize_offer(offer),
        "followup_ask": followup_ask,
    }


def undo_acceptance_offer_in_tx(
    session: Session,
    ws: int,
    owner: str,
    offer_id: str,
    *,
    source_id: str | None = None,
    expected_rev: int | None = None,
    now: float,
) -> dict[str, Any]:
    """Revert a recently accepted/rejected offer within its 30-second undo window."""
    if expected_rev is None:
        raise ReportError("missing_property", "expected_rev", "expected_rev is required for undo")
    offer = _find_offer_locked(session, ws, owner, offer_id, source_id)
    if offer.state not in {"accepted", "rejected"}:
        return {
            "applied": False,
            "conflict": True,
            "reason": "not_undoable",
            "offer": serialize_offer(offer),
        }
    if offer.undo_until is None or now > offer.undo_until:
        return {
            "applied": False,
            "conflict": True,
            "reason": "undo_expired",
            "offer": serialize_offer(offer),
        }
    if offer.responded_rev != expected_rev:
        return {
            "applied": False,
            "conflict": True,
            "reason": "state_changed",
            "offer": serialize_offer(offer),
        }

    if offer.state == "rejected" and offer.followup_ask_id:
        fid = offer.followup_ask_id
        has_confirmed_links = (
            session.scalar(
                select(SqlTaskBoardAskLink.uid)
                .where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                    SqlTaskBoardAskLink.ask_id == fid,
                    SqlTaskBoardAskLink.link_state == "confirmed",
                )
                .limit(1)
            )
            is not None
        )
        has_offers = (
            session.scalar(
                select(SqlTaskBoardAcceptanceOffer.offer_id)
                .where(
                    SqlTaskBoardAcceptanceOffer.workspace_id == ws,
                    SqlTaskBoardAcceptanceOffer.owner_id == owner,
                    SqlTaskBoardAcceptanceOffer.ask_id == fid,
                )
                .limit(1)
            )
            is not None
        )
        if has_confirmed_links or has_offers:
            return {
                "applied": False,
                "conflict": True,
                "reason": "followup_in_use",
                "offer": serialize_offer(offer),
            }
        session.execute(
            delete(SqlTaskBoardAskLink).where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.ask_id == fid,
            )
        )
        followup_row = session.get(SqlTaskBoardAsk, (ws, owner, fid))
        if followup_row is not None:
            session.delete(followup_row)
        offer.followup_ask_id = None

    if offer.state == "accepted" and offer.ask_id and offer.ask_closed_by_offer:
        ask = session.get(
            SqlTaskBoardAsk,
            (ws, owner, offer.ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        if (
            ask is not None
            and ask.closed_at is not None
            and offer.decided_at is not None
            and abs(float(ask.closed_at) - float(offer.decided_at)) < 1e-6
        ):
            ask.closed_at = None
            if offer.ask_prior_shelved_at is not None and ask.shelved_at is None:
                ask.shelved_at = offer.ask_prior_shelved_at
            ask.content_sha = compute_ask_content_sha(
                title=ask.title,
                quote=ask.quote,
                shelved_at=ask.shelved_at,
                closed_at=None,
            )
            ask.evidence_rev += 1
            ask.updated_at = max(ask.updated_at, now)

    offer.state = "pending"
    offer.decided_at = None
    offer.undo_until = None
    offer.feedback_text = None
    offer.daily_notice_date = None
    offer.ask_closed_by_offer = False
    offer.ask_prior_shelved_at = None
    offer.responded_rev += 1
    if offer.expires_at is not None and offer.expires_at <= now:
        offer.expires_at = now + 3600.0
    mark_project_dirty_in_tx(session, ws, owner, offer.project_key, now)
    session.flush()
    return {
        "applied": True,
        "conflict": False,
        "reason": None,
        "offer": serialize_offer(offer),
    }


def claim_organizer_lease_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    *,
    lease_seconds: float,
    force: bool,
    now: float,
) -> dict[str, Any] | None:
    """Acquire a short lease on *(owner, project_key)* for organizer processing."""
    norm_project = (project_key or "")[:72]
    row = session.get(
        SqlTaskBoardOrganizerQueue,
        (ws, owner, norm_project),
        with_for_update=True,
        populate_existing=True,
    )
    if row is None:
        if not force:
            return None
        row = SqlTaskBoardOrganizerQueue(
            workspace_id=ws,
            owner_id=owner,
            project_key=norm_project,
            dirty_rev=0,
            processed_rev=0,
            remaining_backlog=0,
            last_run_at=None,
            next_due_at=None,
            lease_id=None,
            lease_until=None,
            last_error=None,
            last_summary=None,
            last_summary_rev=None,
            updated_at=now,
        )
        session.add(row)
        session.flush()
    elif (row.lease_id is not None and row.lease_until is not None and row.lease_until > now) or (
        not force
        and (
            row.next_due_at is None
            or row.next_due_at > now
            or (row.dirty_rev <= row.processed_rev and row.remaining_backlog <= 0)
        )
    ):
        return None

    lease_id = f"lease_{uuid.uuid4().hex[:24]}"
    row.lease_id = lease_id
    row.lease_until = now + max(10.0, float(lease_seconds))
    row.updated_at = now
    session.flush()
    return {
        "owner": owner,
        "project_key": norm_project,
        "lease_id": lease_id,
        "base_dirty_rev": int(row.dirty_rev),
        "processed_rev": int(row.processed_rev),
        "remaining_backlog": int(row.remaining_backlog),
        "last_summary": row.last_summary,
        "last_summary_rev": row.last_summary_rev,
        "last_run_at": row.last_run_at,
    }


def _encode_item_cursor(changed_at: float, source_id: str, uid: str) -> str:
    return json.dumps(
        [float(changed_at), source_id, uid], separators=(",", ":"), ensure_ascii=False
    )


def _decode_item_cursor(raw: str | None) -> tuple[float, str, str] | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or len(parsed) != 3:
            return None
        return float(parsed[0]), str(parsed[1]), str(parsed[2])
    except (ValueError, TypeError):
        return None


def read_organizer_inputs_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    *,
    project_owner: str | None = None,
    include_unowned_projects: bool = False,
    max_items: int = 30,
    max_asks: int = 20,
    backfill_days: int = 7,
    ignore_item_cursor: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Read bounded Ask, unlinked item, rejection memory, and project context inputs."""
    as_of = now_ts() if now is None else float(now)
    norm_project = (project_key or "")[:72]
    project_name = norm_project or "Unassigned"
    norm_uuid = parse_uuid(norm_project)
    if norm_uuid:
        proj_owner = owner if project_owner is None else project_owner
        if include_unowned_projects:
            owner_cond: Any = (
                or_(SqlProject.user_id == proj_owner, SqlProject.user_id.is_(None))
                if proj_owner is not None
                else SqlProject.user_id.is_(None)
            )
        elif proj_owner is not None:
            owner_cond = SqlProject.user_id == proj_owner
        else:
            owner_cond = SqlProject.user_id.is_(None)
        found_name = session.scalar(
            select(SqlProject.name).where(
                SqlProject.workspace_id == ws,
                SqlProject.id == norm_uuid,
                owner_cond,
            )
        )
        if found_name:
            project_name = str(found_name)

    sources = list(
        session.scalars(
            select(SqlTaskBoardSource).where(
                SqlTaskBoardSource.workspace_id == ws,
                SqlTaskBoardSource.owner_id == owner,
                SqlTaskBoardSource.source_id != "",
            )
        )
    )
    visible_ids = sorted(
        row.source_id for row in sources if not is_shadow(row) and is_counter_visible(row)
    )

    real_ask_filter = (
        SqlTaskBoardAsk.workspace_id == ws,
        SqlTaskBoardAsk.owner_id == owner,
        SqlTaskBoardAsk.project_key == norm_project,
        ~SqlTaskBoardAsk.ask_id.like("cand_%"),
    )
    dirty_cond = or_(
        SqlTaskBoardAsk.summary_evidence_rev.is_(None),
        SqlTaskBoardAsk.summary_evidence_rev != SqlTaskBoardAsk.evidence_rev,
    )
    total_dirty_asks = int(
        session.scalar(
            select(func.count()).select_from(SqlTaskBoardAsk).where(*real_ask_filter, dirty_cond)
        )
        or 0
    )
    dirty_slice = list(
        session.scalars(
            select(SqlTaskBoardAsk)
            .where(*real_ask_filter, dirty_cond)
            .order_by(SqlTaskBoardAsk.updated_at.asc(), SqlTaskBoardAsk.ask_id.asc())
            .limit(max_asks)
        )
    )
    clean_recent = list(
        session.scalars(
            select(SqlTaskBoardAsk)
            .where(
                *real_ask_filter,
                SqlTaskBoardAsk.summary_evidence_rev.is_not(None),
                SqlTaskBoardAsk.summary_evidence_rev == SqlTaskBoardAsk.evidence_rev,
            )
            .order_by(SqlTaskBoardAsk.updated_at.desc(), SqlTaskBoardAsk.ask_id.asc())
            .limit(20)
        )
    )
    remaining_dirty_asks = max(0, total_dirty_asks - len(dirty_slice))

    selected_asks = [*dirty_slice, *clean_recent]
    selected_ask_ids = [ask.ask_id for ask in selected_asks]
    confirmed_counts: dict[str, int] = {}
    if selected_ask_ids:
        for aid, cnt in session.execute(
            select(SqlTaskBoardAskLink.ask_id, func.count())
            .where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.ask_id.in_(selected_ask_ids),
                SqlTaskBoardAskLink.link_state == "confirmed",
            )
            .group_by(SqlTaskBoardAskLink.ask_id)
        ).all():
            confirmed_counts[str(aid)] = int(cnt)

    def _ask_entry(ask: SqlTaskBoardAsk, *, needs_summary: bool) -> dict[str, Any]:
        return {
            "ask_id": ask.ask_id,
            "title": ask.title,
            "quote": (ask.quote or "")[:300] if ask.quote else None,
            "closed": ask.closed_at is not None,
            "shelved": ask.shelved_at is not None,
            "evidence_rev": int(ask.evidence_rev),
            "summary_evidence_rev": ask.summary_evidence_rev,
            "summary_text": ask.summary_text,
            "needs_summary": needs_summary,
            "confirmed_count": confirmed_counts.get(ask.ask_id, 0),
            "updated_at": float(ask.updated_at),
        }

    dirty_asks_payload = [_ask_entry(ask, needs_summary=True) for ask in dirty_slice]
    context_asks_payload = [_ask_entry(ask, needs_summary=False) for ask in clean_recent]

    queue_row = session.get(SqlTaskBoardOrganizerQueue, (ws, owner, norm_project))
    existing_cursor = None if ignore_item_cursor or queue_row is None else queue_row.item_cursor
    cursor_tuple = _decode_item_cursor(existing_cursor)

    unlinked_rows: list[SqlTaskBoardItem] = []
    unlinked_items: list[dict[str, Any]] = []
    has_more_unlinked = False
    if visible_ids:
        confirmed_exists = (
            select(SqlTaskBoardAskLink.uid)
            .where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.source_id == SqlTaskBoardItem.source_id,
                SqlTaskBoardAskLink.uid == SqlTaskBoardItem.uid,
                SqlTaskBoardAskLink.link_state == "confirmed",
            )
            .exists()
        )
        item_stmt = select(SqlTaskBoardItem).where(
            SqlTaskBoardItem.workspace_id == ws,
            SqlTaskBoardItem.owner_id == owner,
            SqlTaskBoardItem.project_key == norm_project,
            SqlTaskBoardItem.gone_at.is_(None),
            SqlTaskBoardItem.source_id.in_(visible_ids),
            ~confirmed_exists,
        )
        if backfill_days > 0:
            cutoff = as_of - float(backfill_days) * 86400.0
            item_stmt = item_stmt.where(
                or_(
                    SqlTaskBoardItem.closed_key.is_(None),
                    SqlTaskBoardItem.changed_at >= cutoff,
                )
            )
        else:
            item_stmt = item_stmt.where(SqlTaskBoardItem.closed_key.is_(None))
        if cursor_tuple is not None:
            cur_ts, cur_src, cur_uid = cursor_tuple
            item_stmt = item_stmt.where(
                or_(
                    SqlTaskBoardItem.changed_at > cur_ts,
                    and_(
                        SqlTaskBoardItem.changed_at == cur_ts,
                        or_(
                            SqlTaskBoardItem.source_id > cur_src,
                            and_(
                                SqlTaskBoardItem.source_id == cur_src,
                                SqlTaskBoardItem.uid > cur_uid,
                            ),
                        ),
                    ),
                )
            )
        fetched = list(
            session.scalars(
                item_stmt.order_by(
                    SqlTaskBoardItem.changed_at.asc(),
                    SqlTaskBoardItem.source_id.asc(),
                    SqlTaskBoardItem.uid.asc(),
                ).limit(max_items + 1)
            )
        )
        has_more_unlinked = len(fetched) > max_items
        unlinked_rows = fetched[:max_items]
        for row in unlinked_rows:
            body = row.body if isinstance(row.body, Mapping) else {}
            title_raw = body.get("title")
            title = title_raw if isinstance(title_raw, str) and title_raw else row.uid
            group_raw = body.get("omnigent.ai:group")
            group_name = (
                group_raw.get("name")
                if isinstance(group_raw, Mapping) and isinstance(group_raw.get("name"), str)
                else None
            )
            unlinked_items.append(
                {
                    "source_id": row.source_id,
                    "uid": row.uid,
                    "key": row.key_text,
                    "title": str(title)[:300],
                    "progress": row.progress,
                    "closed": row.closed_key is not None,
                    "group_id": row.group_id or "",
                    "group_name": group_name,
                    "changed_at": float(row.changed_at),
                }
            )

    next_item_cursor = (
        _encode_item_cursor(
            float(unlinked_rows[-1].changed_at), unlinked_rows[-1].source_id, unlinked_rows[-1].uid
        )
        if unlinked_rows
        else existing_cursor
    )
    remaining_unlinked = 1 if has_more_unlinked else 0

    rejected_links: list[dict[str, str]] = []
    selected_pairs = {(row.source_id, row.uid) for row in unlinked_rows}
    selected_uids = sorted({row.uid for row in unlinked_rows})
    rej_clauses: list[Any] = []
    if selected_ask_ids:
        rej_clauses.append(SqlTaskBoardAskLink.ask_id.in_(selected_ask_ids))
    if selected_uids:
        rej_clauses.append(SqlTaskBoardAskLink.uid.in_(selected_uids))
    if rej_clauses:
        ask_id_set = set(selected_ask_ids)
        for lnk in session.scalars(
            select(SqlTaskBoardAskLink)
            .where(
                SqlTaskBoardAskLink.workspace_id == ws,
                SqlTaskBoardAskLink.owner_id == owner,
                SqlTaskBoardAskLink.link_state == "rejected",
                or_(*rej_clauses),
            )
            .order_by(
                SqlTaskBoardAskLink.updated_at.desc(),
                SqlTaskBoardAskLink.ask_id.asc(),
                SqlTaskBoardAskLink.source_id.asc(),
                SqlTaskBoardAskLink.uid.asc(),
            )
            .limit(200)
        ):
            if (lnk.source_id, lnk.uid) in selected_pairs or lnk.ask_id in ask_id_set:
                rejected_links.append(
                    {"ask_id": lnk.ask_id, "source_id": lnk.source_id, "uid": lnk.uid}
                )

    return {
        "project_key": norm_project,
        "project_name": project_name,
        "asks": dirty_asks_payload,
        "dirty_asks": dirty_asks_payload,
        "context_asks": context_asks_payload,
        "total_dirty_asks": total_dirty_asks,
        "remaining_dirty_asks": remaining_dirty_asks,
        "unlinked_items": unlinked_items,
        "remaining_unlinked": remaining_unlinked,
        "remaining_backlog": remaining_dirty_asks + remaining_unlinked,
        "next_item_cursor": next_item_cursor,
        "rejected_links": rejected_links,
        "last_summary": queue_row.last_summary if queue_row is not None else None,
        "last_summary_rev": queue_row.last_summary_rev if queue_row is not None else None,
        "last_run_at": queue_row.last_run_at if queue_row is not None else None,
    }


def _apply_organizer_candidate_links_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    candidate_links: Sequence[Mapping[str, Any]],
    candidate_groups: Sequence[Mapping[str, Any]],
    now: float,
) -> tuple[int, int]:
    """Persist suggested links and tentative ``cand_*`` groups without breaking locks."""
    applied_links = 0
    applied_groups = 0
    visible_sources = {
        s.source_id
        for s in session.scalars(
            select(SqlTaskBoardSource).where(
                SqlTaskBoardSource.workspace_id == ws,
                SqlTaskBoardSource.owner_id == owner,
                SqlTaskBoardSource.source_id != "",
            )
        )
        if not is_shadow(s) and is_counter_visible(s)
    }

    def _valid_project_item(src: str, item_uid: str) -> bool:
        if src not in visible_sources:
            return False
        item_row = session.get(SqlTaskBoardItem, (ws, owner, src, item_uid))
        return (
            item_row is not None
            and item_row.gone_at is None
            and item_row.project_key == project_key
        )

    for entry in candidate_links:
        raw_ask_id = entry.get("ask_id")
        raw_source_id = entry.get("source_id")
        raw_uid = entry.get("uid")
        if (
            not isinstance(raw_ask_id, str)
            or not raw_ask_id
            or not isinstance(raw_source_id, str)
            or not raw_source_id
            or not isinstance(raw_uid, str)
            or not raw_uid
            or raw_ask_id.startswith("cand_")
        ):
            continue
        ask_id = raw_ask_id
        source_id = raw_source_id
        uid = raw_uid
        if not _valid_project_item(source_id, uid):
            continue
        ask_row = session.get(SqlTaskBoardAsk, (ws, owner, ask_id))
        if ask_row is None or ask_row.project_key != project_key:
            continue
        item_key = confirmed_item_key(source_id, uid)
        if (
            session.scalar(
                select(SqlTaskBoardAskLink.uid)
                .where(
                    SqlTaskBoardAskLink.workspace_id == ws,
                    SqlTaskBoardAskLink.owner_id == owner,
                    SqlTaskBoardAskLink.confirmed_item_key == item_key,
                )
                .limit(1)
            )
            is not None
        ):
            continue
        existing = session.get(
            SqlTaskBoardAskLink,
            (ws, owner, ask_id, source_id, uid),
            with_for_update=True,
            populate_existing=True,
        )
        if existing is not None:
            if existing.user_locked or existing.link_state in {"confirmed", "rejected"}:
                continue
            existing.link_state = "suggested"
            existing.link_origin = "organizer"
            existing.confidence = entry.get("confidence")
            reason_raw = entry.get("reason")
            existing.reason = str(reason_raw)[:255] if isinstance(reason_raw, str) else None
            existing.updated_at = now
            applied_links += 1
            continue
        reason_raw = entry.get("reason")
        session.add(
            SqlTaskBoardAskLink(
                workspace_id=ws,
                owner_id=owner,
                ask_id=ask_id,
                source_id=source_id,
                uid=uid,
                link_state="suggested",
                link_origin="organizer",
                user_locked=False,
                suggested_group_id=None,
                confirmed_item_key=None,
                confidence=entry.get("confidence"),
                reason=str(reason_raw)[:255] if isinstance(reason_raw, str) else None,
                updated_at=now,
            )
        )
        applied_links += 1

    for group in candidate_groups:
        raw_title = str(group.get("title") or "").strip()
        refs = group.get("items") or []
        if not raw_title or not isinstance(refs, Sequence) or len(refs) < 2:
            continue
        clean_refs: list[tuple[str, str]] = []
        seen_ref: set[tuple[str, str]] = set()
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            raw_src = ref.get("source_id")
            raw_uid = ref.get("uid")
            if (
                not isinstance(raw_src, str)
                or not raw_src
                or not isinstance(raw_uid, str)
                or not raw_uid
            ):
                continue
            src = raw_src
            uid = raw_uid
            if (src, uid) in seen_ref:
                continue
            if not _valid_project_item(src, uid):
                continue
            item_key = confirmed_item_key(src, uid)
            if (
                session.scalar(
                    select(SqlTaskBoardAskLink.uid)
                    .where(
                        SqlTaskBoardAskLink.workspace_id == ws,
                        SqlTaskBoardAskLink.owner_id == owner,
                        SqlTaskBoardAskLink.confirmed_item_key == item_key,
                    )
                    .limit(1)
                )
                is not None
            ):
                continue
            seen_ref.add((src, uid))
            clean_refs.append((src, uid))
        if len(clean_refs) < 2:
            continue

        # Skip if any prior rejected cand_* Ask holds the exact same item pair.
        existing_cands = list(
            session.scalars(
                select(SqlTaskBoardAsk).where(
                    SqlTaskBoardAsk.workspace_id == ws,
                    SqlTaskBoardAsk.owner_id == owner,
                    SqlTaskBoardAsk.project_key == project_key,
                    SqlTaskBoardAsk.ask_id.like("cand_%"),
                )
            )
        )
        duplicate_or_rejected = False
        ref_set = set(clean_refs)
        for cand in existing_cands:
            cand_links = list(
                session.scalars(
                    select(SqlTaskBoardAskLink).where(
                        SqlTaskBoardAskLink.workspace_id == ws,
                        SqlTaskBoardAskLink.owner_id == owner,
                        SqlTaskBoardAskLink.ask_id == cand.ask_id,
                    )
                )
            )
            cand_pairs = {(ln.source_id, ln.uid) for ln in cand_links}
            if cand_pairs == ref_set and (
                any(ln.link_state == "rejected" for ln in cand_links)
                or all(ln.link_state == "suggested" for ln in cand_links)
            ):
                duplicate_or_rejected = True
                break
        if duplicate_or_rejected:
            continue

        cand_id = f"cand_{uuid.uuid4().hex[:20]}"
        reason_raw = group.get("reason")
        reason = str(reason_raw)[:255] if isinstance(reason_raw, str) else None
        cand_ask = SqlTaskBoardAsk(
            workspace_id=ws,
            owner_id=owner,
            ask_id=cand_id,
            source_id=None,
            external_ask_id=None,
            project_key=project_key,
            source_kind="organizer",
            title=raw_title[:500],
            quote=None,
            origin_session_id=None,
            origin_message_id=None,
            origin_url=None,
            origin_dedupe_key=None,
            reopened_from_ask_id=None,
            shelved_at=None,
            closed_at=None,
            evidence_rev=1,
            summary_text=reason[:600] if reason else None,
            summary_evidence_rev=1 if reason else None,
            summary_updated_at=now if reason else None,
            content_sha=compute_ask_content_sha(
                title=raw_title[:500], quote=None, shelved_at=None, closed_at=None
            ),
            created_at=now,
            updated_at=now,
        )
        session.add(cand_ask)
        session.flush()
        for src, uid in clean_refs:
            session.add(
                SqlTaskBoardAskLink(
                    workspace_id=ws,
                    owner_id=owner,
                    ask_id=cand_id,
                    source_id=src,
                    uid=uid,
                    link_state="suggested",
                    link_origin="organizer",
                    user_locked=False,
                    suggested_group_id=cand_id,
                    confirmed_item_key=None,
                    confidence=group.get("confidence"),
                    reason=reason,
                    updated_at=now,
                )
            )
            applied_links += 1
        applied_groups += 1
    return applied_links, applied_groups


def commit_organizer_result_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    *,
    lease_id: str,
    base_dirty_rev: int,
    next_due_at: float | None,
    summary_updates: Sequence[Mapping[str, Any]],
    candidate_links: Sequence[Mapping[str, Any]],
    candidate_groups: Sequence[Mapping[str, Any]],
    project_summary: str | None,
    remaining_backlog: int,
    item_cursor: str | None = None,
    error: str | None = None,
    now: float,
) -> dict[str, Any]:
    """Commit lease-fenced organizer results cleanly, preserving concurrent dirty bumps."""
    norm_project = (project_key or "")[:72]
    row = session.get(
        SqlTaskBoardOrganizerQueue,
        (ws, owner, norm_project),
        with_for_update=True,
        populate_existing=True,
    )
    if row is None or row.lease_id != lease_id:
        return {"committed": False, "reason": "lease_lost"}

    if row.lease_until is not None and row.lease_until <= now:
        row.lease_id = None
        row.lease_until = None
        row.next_due_at = now + 5.0
        row.updated_at = now
        session.flush()
        return {"committed": False, "reason": "lease_expired"}

    if error is not None:
        row.lease_id = None
        row.lease_until = None
        row.last_error = error[:255]
        row.next_due_at = now + 300.0
        row.updated_at = now
        session.flush()
        return {"committed": False, "reason": "failed", "error": row.last_error}

    updated_asks = 0
    for item in summary_updates:
        raw_ask_id = item.get("ask_id")
        summary_text = str(item.get("summary_text") or "").strip()
        expected_rev = item.get("expected_evidence_rev")
        if (
            not isinstance(raw_ask_id, str)
            or not raw_ask_id
            or not summary_text
            or raw_ask_id.startswith("cand_")
        ):
            continue
        ask_id = raw_ask_id
        ask = session.get(
            SqlTaskBoardAsk,
            (ws, owner, ask_id),
            with_for_update=True,
            populate_existing=True,
        )
        if ask is None or ask.project_key != norm_project:
            continue
        if expected_rev is not None and int(ask.evidence_rev) != int(expected_rev):
            continue
        ask.summary_text = summary_text[:600]
        ask.summary_evidence_rev = int(ask.evidence_rev)
        ask.summary_updated_at = now
        updated_asks += 1

    applied_links, applied_groups = _apply_organizer_candidate_links_in_tx(
        session, ws, owner, norm_project, candidate_links, candidate_groups, now
    )

    actual_remaining_dirty_asks = int(
        session.scalar(
            select(func.count())
            .select_from(SqlTaskBoardAsk)
            .where(
                SqlTaskBoardAsk.workspace_id == ws,
                SqlTaskBoardAsk.owner_id == owner,
                SqlTaskBoardAsk.project_key == norm_project,
                ~SqlTaskBoardAsk.ask_id.like("cand_%"),
                SqlTaskBoardAsk.closed_at.is_(None),
                SqlTaskBoardAsk.shelved_at.is_(None),
                or_(
                    SqlTaskBoardAsk.summary_evidence_rev.is_(None),
                    SqlTaskBoardAsk.summary_evidence_rev < SqlTaskBoardAsk.evidence_rev,
                ),
            )
        )
        or 0
    )

    row.lease_id = None
    row.lease_until = None
    row.last_error = None
    row.last_run_at = now
    item_cursor_advanced = item_cursor is not None and item_cursor != row.item_cursor
    row.remaining_backlog = max(max(0, int(remaining_backlog)), actual_remaining_dirty_asks)
    if item_cursor is not None:
        row.item_cursor = item_cursor
    if isinstance(project_summary, str) and project_summary.strip():
        row.last_summary = project_summary.strip()[:500]
        row.last_summary_rev = int(base_dirty_rev)

    if row.remaining_backlog > 0:
        made_progress = (
            updated_asks > 0 or applied_links > 0 or applied_groups > 0 or item_cursor_advanced
        )
        row.next_due_at = now + (5.0 if made_progress else 300.0)
    else:
        settled_rev = min(int(base_dirty_rev), int(row.dirty_rev))
        row.processed_rev = max(int(row.processed_rev), settled_rev)
        if row.dirty_rev > row.processed_rev:
            row.next_due_at = now + 5.0
        else:
            row.next_due_at = next_due_at
    row.updated_at = now
    session.flush()
    return {
        "committed": True,
        "updated_asks": updated_asks,
        "applied_links": applied_links,
        "applied_groups": applied_groups,
        "dirty_rev": int(row.dirty_rev),
        "processed_rev": int(row.processed_rev),
        "remaining_backlog": int(row.remaining_backlog),
        "last_summary": row.last_summary,
    }


def release_organizer_lease_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    *,
    lease_id: str,
    now: float,
) -> bool:
    """Release an organizer lease on abort without advancing ``processed_rev``."""
    norm_project = (project_key or "")[:72]
    row = session.get(
        SqlTaskBoardOrganizerQueue,
        (ws, owner, norm_project),
        with_for_update=True,
        populate_existing=True,
    )
    if row is None or row.lease_id != lease_id:
        return False
    row.lease_id = None
    row.lease_until = None
    row.updated_at = now
    session.flush()
    return True


def disable_organizer_queue_in_tx(
    session: Session,
    ws: int,
    owner: str,
    project_key: str,
    *,
    now: float,
) -> bool:
    """Clear ``next_due_at`` for one disabled queue without touching sibling projects."""
    norm_project = (project_key or "")[:72]
    row = session.get(
        SqlTaskBoardOrganizerQueue,
        (ws, owner, norm_project),
        with_for_update=True,
        populate_existing=True,
    )
    if row is None or row.next_due_at is None:
        return False
    row.next_due_at = None
    row.updated_at = now
    session.flush()
    return True


def sync_organizer_schedule_in_tx(
    session: Session,
    ws: int,
    owner: str,
    *,
    cadence_seconds_by_project: Mapping[str, int | None],
    default_cadence_seconds: int | None,
    now: float,
) -> int:
    """Recompute ``next_due_at`` across queued projects after settings changes."""
    rows = list(
        session.scalars(
            select(SqlTaskBoardOrganizerQueue)
            .where(
                SqlTaskBoardOrganizerQueue.workspace_id == ws,
                SqlTaskBoardOrganizerQueue.owner_id == owner,
            )
            .with_for_update()
        )
    )
    updated = 0
    for row in rows:
        cadence_s = cadence_seconds_by_project.get(row.project_key, default_cadence_seconds)
        if cadence_s is None:
            new_due = None
        else:
            cadence_due = (
                now if row.last_run_at is None else float(row.last_run_at) + float(cadence_s)
            )
            has_pending = int(row.remaining_backlog) > 0 or int(row.dirty_rev) > int(
                row.processed_rev
            )
            if (
                has_pending
                and row.next_due_at is not None
                and float(row.next_due_at) < cadence_due
            ):
                new_due = float(row.next_due_at)
            else:
                new_due = cadence_due
        if row.next_due_at != new_due:
            row.next_due_at = new_due
            row.updated_at = now
            updated += 1
    return updated
