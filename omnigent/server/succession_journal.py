"""Reconcile plan steps and human evidence at a session handover."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, MessageData
from omnigent.entities.session_journal import JournalAppend, JournalEntry, is_cleared_plan
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server.auth import local_single_user_enabled
from omnigent.stores.conversation_store import (
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    ConversationStore,
    SessionSuccession,
)
from omnigent.stores.session_journal_store import SessionJournalStore
from omnigent.stores.succession_journal import accept_receipt, seed_plan, session_cards


def _manual_id(sid: str, wait: str) -> str:
    """Match receiptId in useTaskWaits, including the compact JSON separators."""
    raw = json.dumps([sid, wait, "handled"], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def accepted_receipts(
    conversations: ConversationStore, sid: str, waits: list[JournalEntry]
) -> dict[str, dict[str, Any]]:
    """Read only canonical acceptance facts, never infer consent from chat text."""
    if not waits:
        return {}
    manual = {
        _manual_id(sid, w.id): w.id
        for w in waits
        if w.content.get("user_action") == "manual_receipt"
    }
    forms = {w.id: w for w in waits if not w.content.get("user_action")}
    accepted: dict[str, dict[str, Any]] = {}

    def record(wait: str, key: str, stamp: int) -> None:
        accepted.setdefault(
            wait,
            {
                "receipt_id": key,
                "submitted_at": stamp,
                "summary": "Response received. Verification pending.",
            },
        )

    for pending in pending_inputs.snapshot_for(sid):
        stable = pending.get("stable_id")
        if isinstance(stable, str) and stable in manual:
            record(manual[stable], stable, now_epoch())
    if forms:
        for card in session_cards(conversations, sid):
            if (
                card.session_id != sid
                or card.kind != "question"
                or card.state not in ("answered", "settled")
                or (card.verdict or {}).get("action") != "accept"
            ):
                continue
            wait_id = card.params.get("journal_entry_id")
            if (
                isinstance(wait_id, str)
                and wait_id in forms
                and card.params.get("journal_step") == forms[wait_id].step
            ):
                record(wait_id, card.elicitation_id, card.created_at)
    # Native transcript IDs may differ from web IDs. One reverse pass for all active waits.
    oldest = min(w.created_at for w in waits)
    cursor = None
    while len(accepted) < len(manual) + len(forms):
        # Position is assigned under the append lock, timestamps before it.
        # Filter in the query so a late writer cannot truncate this reverse pass.
        page = conversations.list_items(
            sid, type="message", order="desc", after=cursor, limit=100, created_since=oldest
        )
        for item in page.data:
            data = item.data
            if not isinstance(data, MessageData) or data.role != "user":
                continue
            stable = data.web_stable_id or item.id
            if stable in manual:
                record(manual[stable], stable, item.created_at)
            answer = data.workflow_receipt or {}
            wait_id = answer.get("journal_entry_id")
            if wait_id in forms and answer.get("elicitation_id"):
                record(wait_id, answer["elicitation_id"], item.created_at)
        if not page.has_more or not page.last_id:
            break
        cursor = page.last_id
    return accepted


async def _retire_carried_forms(old: str, entries: list[JournalEntry]) -> None:
    """Close only the predecessor's own forms for waits now owned by the successor."""
    from omnigent.server.child_approvals import card_lock
    from omnigent.server.routes._sessions.helpers import _publish_elicitation_resolved

    waits = {
        entry.content["carried_from"]["wait_id"]
        for entry in entries
        if entry.kind == "status"
        and entry.content.get("status") == "needs_input"
        and not entry.content.get("user_action")
    }
    if not waits:
        return
    for event in pending_elicitations.snapshot_for(old):
        params = event.get("params")
        eid = event.get("elicitation_id")
        if (
            isinstance(eid, str)
            and isinstance(params, dict)
            and params.get("phase") == "workflow_request_input"
            and params.get("target_session_id") in (None, old)
            and params.get("journal_entry_id") in waits
        ):
            async with card_lock(old, eid):
                current = pending_elicitations.lookup(eid, conversation_id=old)
                if current and current[1].get("params") == params:
                    _publish_elicitation_resolved(old, eid, reason="unanswered")


async def carry_plan(
    conversations: ConversationStore, receipt: SessionSuccession
) -> tuple[str, list[str]]:
    from omnigent.server.session_journal import _observe_entry, open_store

    store = await asyncio.to_thread(open_store, conversations)
    if store is None:
        return "", []
    successor = await asyncio.to_thread(conversations.get_conversation, receipt.new_id)
    if not successor:
        return "", []
    entries = await asyncio.to_thread(_seed, conversations, receipt, store, successor)
    if not entries:
        return "", []
    await _retire_carried_forms(receipt.old_id, entries)
    # The plan observer supplies the chat marker and the board's current progress.
    await _observe_entry(
        conversations, store, successor, JournalAppend(entries[0], created=False), user_id=None
    )
    unanswered = [
        entry.id
        for entry in entries
        if entry.kind == "status"
        and entry.content.get("status") == "needs_input"
        and not entry.content.get("pending_receipt")
    ]
    return _opening_table(entries), unanswered


def reconcile_opening(
    conversations: ConversationStore, receipt: SessionSuccession
) -> list[tuple[str, str]]:
    """Keep a receipt's notification identity independent of other outstanding waits."""
    from omnigent.server.session_journal import open_store

    unanswered = set((receipt.opening or {}).get("unanswered_waits") or ())
    if not unanswered:
        return []
    successor = conversations.get_conversation(receipt.new_id)
    store = open_store(conversations)
    if not successor or not store:
        return []
    entries = _seed(conversations, receipt, store, successor)
    plan = store.current_plan(receipt.new_id)
    if not plan:
        return []
    current = {e.id for e in store.plan_step_statuses([plan])[0].values()}
    notices = []
    for entry in entries:
        pending = entry.content.get("pending_receipt")
        if entry.id not in unanswered or entry.id not in current or not pending:
            continue
        identity = json.dumps(
            ["succession-recheck", receipt.id, receipt.new_id, entry.id, pending["receipt_id"]],
            separators=(",", ":"),
        )
        text = (
            "Responses received during handover. Verify once if current. No new authority.\n"
            f"{entry.step} recheck_of={entry.id}"
        )
        notices.append((text, hashlib.sha256(identity.encode()).hexdigest()[:32]))
    return notices


def _seed(
    conversations: ConversationStore,
    receipt: SessionSuccession,
    store: SessionJournalStore,
    successor: Conversation,
) -> list[JournalEntry]:
    old, new = receipt.old_id, receipt.new_id
    plan = store.current_plan(old)
    if not plan or plan.scheduled_task_run_id or plan.workflow_id or is_cleared_plan(plan.content):
        return []
    owner = conversations.get_session_owner_authority(old, owner_only=True)
    if (
        owner is None and not local_single_user_enabled()
    ) or owner != conversations.get_session_owner_authority(new, owner_only=True):
        return []
    origin = conversations.get_conversation(old)
    if (
        successor.archived
        or not origin
        or origin.labels.get(SUCCEEDED_BY_LABEL_KEY) != new
        or successor.labels.get(SUCCEEDS_LABEL_KEY) != old
        or successor.labels.get(SUCCEEDED_BY_LABEL_KEY)
    ):
        return []
    waits = [
        entry
        for entry in store.plan_step_statuses([plan])[0].values()
        if entry.content["status"] == "needs_input"
    ]
    return seed_plan(store, receipt, owner, plan, accepted_receipts(conversations, old, waits))


def _opening_table(entries: list[JournalEntry]) -> str:
    lines = [
        "Carried Tasks-tab plan (reuse these step IDs).",
        "step.id | name | status | linked_sessions | wait",
    ]
    states = {e.step: e for e in entries if e.kind == "status"}
    for step in entries[0].content["steps"]:
        key = step["id"]
        state = states.get(key)
        content = state.content if state else {}
        links = list(content.get("linked_sessions", []))
        links.extend(
            e.content["session_id"] for e in entries if e.kind == "dispatch" and e.step == key
        )
        hint = ""
        if state and content["status"] == "needs_input":
            if content.get("pending_receipt"):
                hint = f"Verify once using recheck_of={state.id}. No new authority."
            elif not content.get("user_action"):
                hint = f"Reissue the unanswered form via sys_workflow_request_input for {key}."
            else:
                hint = f"{content['user_action']} {state.id}"
        lines.append(
            f"{key} | {step['name']} | {content.get('status', 'queued')} | "
            f"{', '.join(links)} | {hint}"
        )
    return "\n".join(lines)


def verified_succession(conversations: ConversationStore, sid: str) -> SessionSuccession | None:
    current = conversations.get_conversation(sid)
    old = current.labels.get(SUCCEEDS_LABEL_KEY) if current else None
    origin = conversations.get_conversation(old) if old else None
    receipt = conversations.get_succession(old, sid) if old else None
    owner = conversations.get_session_owner_authority(sid, owner_only=True)
    if (
        not old
        or not current
        or current.archived
        or current.labels.get(SUCCEEDED_BY_LABEL_KEY)
        or not origin
        or origin.labels.get(SUCCEEDED_BY_LABEL_KEY) != sid
        or (owner is None and not local_single_user_enabled())
        or not receipt
        or receipt.phase not in {"cards_closed", "archived", "done"}
        or conversations.get_session_owner_authority(old, owner_only=True) != owner
    ):
        return None
    return receipt


def handle_report(
    conversations: ConversationStore,
    store: SessionJournalStore,
    sid: str,
    plan_id: str,
    step: str,
    wait_id: str,
) -> str | None:
    receipt = verified_succession(conversations, sid)
    if not receipt:
        raise OmnigentError("This session does not own the wait.", code=ErrorCode.CONFLICT)
    owner = conversations.get_session_owner_authority(sid, owner_only=True)
    entry = store.get_entry(sid, wait_id)
    source = entry.content.get("carried_from") if entry else None
    if not source or source["succession_id"] != receipt.id or source["step"] != step:
        raise OmnigentError("This wait was not inherited.", code=ErrorCode.CONFLICT)
    original = store.get_entry(receipt.old_id, source["wait_id"])
    if not original or original.content.get("user_action") != "manual_receipt":
        raise OmnigentError("Not a manual wait.", code=ErrorCode.CONFLICT)
    return accept_receipt(store, receipt, owner, plan_id, step, wait_id)
