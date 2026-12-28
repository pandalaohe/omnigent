"""Seed one successor journal and record human receipts under the journal head lock."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.account_authority import AccountAuthority, require_active_account
from omnigent.db.db_models import SqlDetachedCard, SqlSessionPermission, current_workspace_id
from omnigent.db.db_models import SqlSessionJournalEntry as Row
from omnigent.db.enum_codecs import encode_journal_entry_kind
from omnigent.db.utils import now_epoch, run_write_transaction
from omnigent.entities import work_blocks
from omnigent.entities.session_journal import (
    JOURNAL_MAX_ENTRIES,
    LINKED_SESSIONS_MAX,
    InvalidJournalEntryError,
    JournalEntry,
    JournalFullError,
    is_cleared_plan,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.conversation_store import ConversationStore, DetachedCard, SessionSuccession
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
    _to_detached_card,
)
from omnigent.stores.session_journal_store import (
    _PLAN_KIND,
    _PLAN_STATUS_KIND,
    SessionJournalStore,
    _set_next_position,
)


def session_cards(conversations: ConversationStore, sid: str) -> list[DetachedCard]:
    """Use the scoped card reader, including on stores predating step waits."""
    list_for_session = getattr(conversations, "list_detached_cards_for_session", None)
    if list_for_session:
        return list_for_session(sid)
    if not isinstance(conversations, SqlAlchemyConversationStore):
        return []
    with conversations._conv_session("succession_answered_cards") as session:
        rows = session.scalars(
            select(SqlDetachedCard).where(
                SqlDetachedCard.workspace_id == current_workspace_id(),
                SqlDetachedCard.session_id == sid,
                SqlDetachedCard.kind == "question",
                SqlDetachedCard.state.in_(("answered", "settled")),
            )
        )
        return [_to_detached_card(row) for row in rows]


def _conflict() -> OmnigentError:
    return OmnigentError("This inherited wait is no longer current.", code=ErrorCode.CONFLICT)


def _same_owner(
    session: Session, receipt: SessionSuccession, owner: AccountAuthority | None
) -> bool:
    if owner is not None:
        require_active_account(session, owner.user_id, generation=owner.generation)
    else:
        # Only an unshared pair can use the single-user fallback.
        return (
            session.scalar(
                select(SqlSessionPermission.user_id)
                .where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.conversation_id.in_((receipt.old_id, receipt.new_id)),
                )
                .limit(1)
            )
            is None
        )
    return all(
        SqlAlchemyConversationStore._session_owner_authority(session, sid, owner_only=True)
        == owner
        for sid in (receipt.old_id, receipt.new_id)
    )


def _insert(
    store: SessionJournalStore,
    session: Session,
    sid: str,
    position: int,
    entries: list[tuple[str, str | None, str, dict[str, Any]]],
) -> list[JournalEntry]:
    if position + len(entries) > JOURNAL_MAX_ENTRIES:
        raise JournalFullError(JOURNAL_MAX_ENTRIES)
    contents = store._stored_contents([content for _, _, _, content in entries])
    rows = [
        Row(
            workspace_id=current_workspace_id(),
            conversation_id=sid,
            position=position + i,
            created_at=now_epoch(),
            id=uuid4().hex,
            kind=encode_journal_entry_kind(kind),
            step=step,
            idempotency_key=key,
            content=contents[i],
        )
        for i, (kind, step, key, _) in enumerate(entries)
    ]
    session.add_all(rows)
    _set_next_position(session, sid, position + len(rows))
    return store._entries(rows)


def _receipts(
    store: SessionJournalStore, session: Session, sid: str, waits: Sequence[str]
) -> dict[str, dict[str, Any]]:
    if not waits:
        return {}
    rows = session.scalars(
        select(Row).where(
            Row.workspace_id == current_workspace_id(),
            Row.conversation_id == sid,
            Row.idempotency_key.in_(
                [f"{kind}:{wait}" for wait in waits for kind in ("handled", "notified")]
            ),
        )
    ).all()
    entries = store._entries(rows)
    delivered = {entry.content.get("notified_wait") for entry in entries}
    return {
        entry.content["handled_wait"]: {
            **entry.content["pending_receipt"],
            "notification_pending": entry.content.get("notify") is True
            and entry.content["handled_wait"] not in delivered,
        }
        for entry in entries
        if "handled_wait" in entry.content
    }


def receipts_for_page(
    store: SessionJournalStore, sid: str, waits: Sequence[str]
) -> dict[str, dict[str, Any]]:
    with store._session("read_inherited_receipts") as session:
        return _receipts(store, session, sid, waits)


def _receipt_note(
    step: str, wait_id: str, pending: dict[str, Any], *, notify: bool = False
) -> tuple[str, str, str, dict[str, Any]]:
    return (
        "note",
        step,
        f"handled:{wait_id}",
        {
            "body": "Response received. Verification pending. No authority granted.",
            "handled_wait": wait_id,
            "notify": notify,
            "pending_receipt": pending,
        },
    )


def seed_plan(
    store: SessionJournalStore,
    receipt: SessionSuccession,
    owner: AccountAuthority | None,
    plan: JournalEntry,
    accepted: Mapping[str, dict[str, Any]],
) -> list[JournalEntry]:
    """Snapshot the source and publish all entries in one transaction, including on retry."""
    old, new = receipt.old_id, receipt.new_id
    prefix = f"succession-seed:{receipt.id}:"

    def write(session: Session) -> list[JournalEntry]:
        if not _same_owner(session, receipt, owner):
            return []
        heads = {sid: store._lock_head(session, sid) for sid in sorted((old, new))}
        if not store._session_exists(session, new):
            raise _conflict()
        if heads[new]:
            # Never replace an existing plan, including an undo target or a later replan.
            rows = session.scalars(
                select(Row)
                .where(
                    Row.workspace_id == current_workspace_id(),
                    Row.conversation_id == new,
                    Row.idempotency_key.startswith(prefix, autoescape=True),
                )
                .order_by(Row.position)
            ).all()
            seeded = store._entries(rows)
            if (
                not seeded
                or seeded[0].kind != "plan"
                or seeded[0].content.get("source_plan_id") != plan.id
            ):
                return []
            # A saved response can arrive between the seed commit and a failed opening wake.
            waits = [e for e in seeded if e.content.get("status") == "needs_input"]
            saved = _receipts(store, session, new, [e.id for e in waits])
            notes: list[tuple[str, str | None, str, dict[str, Any]]] = []
            for wait in waits:
                if wait.id in saved:
                    wait.content["pending_receipt"] = saved[wait.id]
                source = wait.content.get("carried_from", {}).get("wait_id")
                if wait.step and source in accepted and "pending_receipt" not in wait.content:
                    notes.append(_receipt_note(wait.step, wait.id, accepted[source]))
                    wait.content["pending_receipt"] = accepted[source]
            if notes:
                _insert(store, session, new, heads[new], notes)
            return seeded
        current = store._newest_kind_row(session, old, _PLAN_KIND)
        if current is None or current.id != plan.id or is_cleared_plan(plan.content):
            raise _conflict()
        boundary = store._newest_kind_row(session, old, _PLAN_STATUS_KIND)
        # A changed requirement invalidates both the old result and its dispatches.
        since = work_blocks.since(plan.content, old)
        starts = {
            step["id"]: max(boundary.position if boundary else 0, since.get(step["id"], 0))
            for step in plan.content["steps"]
        }
        rows = [
            row
            for key, start in starts.items()
            if (row := store._newest_status_row(session, old, key, start_position=start))
            is not None
        ]
        statuses = {entry.step: entry for entry in store._entries(rows)}
        done = {step for step, entry in statuses.items() if entry.content["status"] == "done"}
        steps: list[dict[str, Any]] = [
            {**step, "depends_on": [d for d in step["depends_on"] if d not in done]}
            for step in plan.content["steps"]
            if step["id"] not in done
        ]
        if not steps:
            return []
        pending = {**accepted, **_receipts(store, session, old, [e.id for e in statuses.values()])}
        seed = {
            **plan.content,
            "steps": steps,
            "version": 1,
            "source_plan_id": plan.id,
            "graph_revision": uuid4().hex,
        }
        if work_blocks.KEY in seed:
            # Persist each ownership transition even if nobody edits the inherited plan.
            # Older seeds may still project their predecessor's assignment on read.
            if seed.get("work_session") != old:
                seed[work_blocks.KEY] = work_blocks.layout(plan.content, old)
                seed["work_session"] = old
            seed[work_blocks.KEY] = work_blocks.layout(seed, new)
            seed["work_session"] = new
            for field in ("work_since", "work_transfers", "work_request"):
                seed.pop(field, None)
        entries: list[tuple[str, str | None, str, dict[str, Any]]] = [
            ("plan", None, prefix + "plan", seed)
        ]
        for step in steps:
            key = step["id"]
            status = statuses.get(key)
            content: dict[str, Any] = dict(status.content) if status else {}
            links = content.get("linked_sessions", [])
            after = status.position if status and "linked_sessions" in content else starts[key] - 1
            linked = list(
                dict.fromkeys(
                    [*links, *store._dispatches_after(session, old, key, after_position=after)]
                )
            )
            linked = [sid for sid in linked if sid not in (old, new)]
            if status:
                previous = content.pop("carried_from", {})
                anchor = (
                    content.pop("message_id", None)
                    or previous.get("message_id")
                    or f"journal-{status.id}"
                )
                content.pop("recheck_of", None)
                content["carried_from"] = {
                    "session_id": previous.get("session_id", old),
                    "message_id": anchor,
                    "predecessor": old,
                    "successor": new,
                    "succession_id": receipt.id,
                    "wait_id": status.id,
                    "plan_id": plan.id,
                    "step": key,
                }
                if status.id in pending:
                    content["pending_receipt"] = pending[status.id]
                content["linked_sessions"] = linked[:LINKED_SESSIONS_MAX]
                linked = linked[LINKED_SESSIONS_MAX:]
                entries.append(("status", key, prefix + "status:" + key, content))
            for sid in linked:
                entries.append(
                    ("dispatch", key, prefix + "link:" + str(len(entries)), {"session_id": sid})
                )
        return _insert(store, session, new, 0, entries)

    return run_write_transaction(store._session_immediate, "seed_successor_plan", write)


def accept_receipt(
    store: SessionJournalStore,
    receipt: SessionSuccession,
    owner: AccountAuthority | None,
    plan_id: str,
    step: str,
    wait_id: str,
) -> str | None:
    """Return the saved receipt ID while notification is owed. This never resolves the wait."""
    sid = receipt.new_id

    def write(session: Session) -> str | None:
        if not _same_owner(session, receipt, owner):
            raise _conflict()
        position = store._lock_head(session, sid)
        plan = store._newest_kind_row(session, sid, _PLAN_KIND)
        boundary = store._newest_kind_row(session, sid, _PLAN_STATUS_KIND)
        if plan is None or plan.id != plan_id or plan.workflow_id or plan.scheduled_task_run_id:
            raise _conflict()
        current = store._entries([plan])[0].content
        since = work_blocks.since(current, sid)
        try:
            store._require_current_recheck_wait(
                session,
                sid,
                wait_id,
                step=step,
                scheduled_task_run_id=None,
                steps=current["steps"],
                boundary_position=max(boundary.position if boundary else 0, since.get(step, 0)),
            )
        except InvalidJournalEntryError as exc:
            raise _conflict() from exc
        row = store._newest_status_row(session, sid, step)
        if row is None:
            raise _conflict()
        content = store._entries([row])[0].content
        source = content.get("carried_from", {})
        if (
            source.get("succession_id") != receipt.id
            or source.get("successor") != sid
            or source.get("predecessor") != receipt.old_id
            or source.get("step") != step
            or content.get("user_action") != "manual_receipt"
        ):
            raise _conflict()
        if content.get("pending_receipt"):
            return None
        saved = _receipts(store, session, sid, [wait_id]).get(wait_id)
        if saved:
            return saved["receipt_id"] if saved["notification_pending"] is True else None
        receipt_id = uuid4().hex
        pending = {
            "receipt_id": receipt_id,
            "submitted_at": now_epoch(),
            "summary": "Reported handled. Verification pending.",
        }
        _insert(
            store, session, sid, position, [_receipt_note(step, wait_id, pending, notify=True)]
        )
        return receipt_id

    return run_write_transaction(store._session_immediate, "accept_inherited_receipt", write)


def mark_notified(
    store: SessionJournalStore, sid: str, step: str, wait_id: str, receipt_id: str
) -> None:
    """A failed wake leaves the original receipt available for a notification retry."""

    def write(session: Session) -> None:
        position = store._lock_head(session, sid)
        saved = _receipts(store, session, sid, [wait_id]).get(wait_id)
        if not saved or saved["receipt_id"] != receipt_id:
            raise _conflict()
        if saved["notification_pending"]:
            _insert(
                store,
                session,
                sid,
                position,
                [
                    (
                        "note",
                        step,
                        f"notified:{wait_id}",
                        {
                            "body": "Verification requested.",
                            "notified_wait": wait_id,
                        },
                    )
                ],
            )

    run_write_transaction(store._session_immediate, "mark_receipt_notified", write)
