"""Account-scoped references for the session journal's optional work layout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

from fastapi import Request

from omnigent.entities import Conversation, work_blocks
from omnigent.entities.session_journal import JournalEntry
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._auth_helpers import get_session_owner_id
from omnigent.server.task_board.work_block_refs import Mirrors, display_refs, read_refs
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.session_journal_store import SessionJournalStore


def public_plan(entry: JournalEntry) -> dict[str, Any]:
    """Shared journal entries and stream events must not carry private references."""
    if entry.kind != "plan" or not work_blocks.PRIVATE_FIELDS.intersection(entry.content):
        return entry.content
    public = {k: v for k, v in entry.content.items() if k not in work_blocks.PRIVATE_FIELDS}
    public["work_since"] = work_blocks.since(entry.content, entry.conversation_id)
    if work_blocks.KEY not in entry.content:
        return public
    public["lineage_id"] = entry.content["lineage_id"]
    public[work_blocks.KEY] = [
        {k: block[k] for k in ("block_id", "title", "kind", "steps")}
        for block in work_blocks.layout(entry.content, entry.conversation_id)
    ]
    return public


def unavailable() -> OmnigentError:
    return OmnigentError("work block unavailable", code=ErrorCode.NOT_FOUND)


class WorkAccess:
    """Resolve references under the requesting user's current grants on every read."""

    def __init__(
        self,
        request: Request,
        user_id: str | None,
        session: Conversation,
        conversations: ConversationStore,
        permissions: PermissionStore | None,
    ):
        self.request = request
        self.user_id = user_id
        self.session = session
        self.conversations = conversations
        self.permissions = permissions

    def _is_owner(self) -> bool:
        if self.permissions is None:
            return True
        return bool(
            self.user_id
            and self.user_id == get_session_owner_id(self.session.id, self.permissions)
        )

    def _child(self, sid: str) -> Conversation | None:
        child = self.conversations.get_conversation(sid)
        if not child or child.parent_conversation_id != self.session.id:
            return None
        if self.permissions is not None:
            explicit_owner = get_session_owner_id(child.id, self.permissions)
            if explicit_owner and explicit_owner != get_session_owner_id(
                self.session.id, self.permissions
            ):
                return None
        if self.permissions is not None and not check_session_access(
            self.user_id, sid, LEVEL_READ, self.permissions, self.conversations, child
        ):
            return None
        return child

    async def _readable(self, ids: set[str]) -> dict[str, Conversation]:
        result = {self.session.id: self.session}
        for sid in ids - {self.session.id}:
            try:
                await require_session_scope(self.request, sid, "read")
                child = await asyncio.to_thread(self._child, sid)
            except OmnigentError as exc:
                if exc.code not in {
                    ErrorCode.FORBIDDEN,
                    ErrorCode.NOT_FOUND,
                    ErrorCode.INVALID_INPUT,
                }:
                    raise
                continue
            if child:
                result[sid] = child
        return result

    def _cards(self, refs: set[tuple[str, str]]) -> tuple[dict[tuple[str, str], str], Mirrors]:
        board = getattr(self.request.app.state, "task_board_store", None)
        if not board or agent_scope_enabled(self.request):
            return {}, set()
        owner = self.user_id or RESERVED_USER_LOCAL
        return read_refs(board, owner, refs)

    async def check_update(self, ops: list[work_blocks.Operation]) -> None:
        if (
            self.session.parent_conversation_id
            or self.session.archived
            or self.session.labels.get(SUCCEEDED_BY_LABEL_KEY)
            or not await asyncio.to_thread(self._is_owner)
        ):
            raise unavailable()
        ids: set[str] = set()
        refs: set[tuple[str, str]] = set()
        for op in ops:
            if isinstance(op, work_blocks.Transfer):
                ids.add(op.owner_session)
            if isinstance(op, work_blocks.Edit):
                ids.update(member.session_id for member in op.members or [])
            if isinstance(op, (work_blocks.Edit, work_blocks.Create)):
                refs.update((ref.source_id, ref.uid) for ref in op.task_refs or [])
        visible = await self._readable(ids)
        if any(sid not in visible or visible[sid].archived for sid in ids):
            raise unavailable()
        if refs and refs != (await asyncio.to_thread(self._cards, refs))[0].keys():
            raise unavailable()

    async def project(
        self, plan: JournalEntry, block_id: str | None, store: SessionJournalStore
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        blocks = work_blocks.layout(plan.content, self.session.id)
        if block_id is not None:
            blocks = [block for block in blocks if block["block_id"] == block_id]
            if not blocks:
                raise unavailable()
        if not blocks:
            return [], []
        ids = {block["owner_session"] for block in blocks}
        ids.update(m["session_id"] for block in blocks for m in block["members"])
        visible = await self._readable(ids)
        refs = {(r["source_id"], r["uid"]) for block in blocks for r in block["task_refs"]}
        owner = await asyncio.to_thread(self._is_owner)
        cards, mirrors = (
            await asyncio.to_thread(self._cards, refs) if refs and owner else ({}, set())
        )
        steps = {step["id"]: step for step in plan.content["steps"]}
        grouped = {sid for block in blocks for sid in block["steps"]}
        selected = grouped if block_id is not None else set(steps)
        dependencies = {dep for sid in selected for dep in steps[sid]["depends_on"]}
        statuses = await asyncio.to_thread(store.work_statuses, plan, selected | dependencies)
        done = {sid for sid, entry in statuses.items() if entry.content["status"] == "done"}

        def detail(step: str) -> dict[str, Any]:
            status = statuses.get(step)
            return {
                "id": step,
                "name": steps[step]["name"],
                "depends_on": steps[step]["depends_on"],
                "waiting_on": [dep for dep in steps[step]["depends_on"] if dep not in done],
                "status": status.content["status"] if status else "pending",
                "status_id": status.id if status else None,
                "updated_at": status.created_at if status else None,
                **(
                    {"completed_at": status.content["work_completed_at"]}
                    if status and "work_completed_at" in status.content
                    else {}
                ),
                "sequence": max(
                    (
                        statuses[key].position
                        for key in [step, *steps[step]["depends_on"]]
                        if key in statuses
                    ),
                    default=-1,
                ),
            }

        for block in blocks:
            sid = block["owner_session"]
            if sid not in visible:
                del block["owner_session"]
                block["restricted"] = True
            else:
                block["owner_archived"] = visible[sid].archived
            members = block["members"]
            block["members"] = [
                {**m, "archived": visible[m["session_id"]].archived}
                for m in members
                if m["session_id"] in visible
            ]
            tasks = block["task_refs"]
            block["task_refs"] = display_refs(tasks, cards, mirrors)
            if len(block["members"]) != len(members) or any(
                (ref["source_id"], ref["uid"]) not in cards for ref in tasks
            ):
                block["restricted"] = True
            if not owner:
                block["held"] = bool(block.pop("hold_refs"))
            block["step_details"] = [detail(step) for step in block["steps"]]
            block["done"] = len(done.intersection(block["steps"]))
            block["total"] = len(block["steps"])
            block["state"] = block_state(block)
            block["sequence"] = max(
                (step["sequence"] for step in block["step_details"]), default=-1
            )
        return blocks, [detail(step) for step in steps if step in selected and step not in grouped]


def block_state(block: dict[str, Any]) -> str:
    if block.get("held") or block.get("hold_refs"):
        return "paused"
    details = block["step_details"]
    if not details:
        return "empty"
    statuses = {s["status"] for s in details}
    for state in ("needs_input", "failed"):
        if state in statuses:
            return state
    if "queued" in statuses or any(s["waiting_on"] for s in details):
        return "waiting"
    if "started" in statuses:
        return "started"
    if statuses != {"done"}:
        return "ready"
    if block.get("restricted") or any(
        ref["progress"] != "completed" and ref["relation"] != "reference"
        for ref in block["task_refs"]
    ):
        return "unverified"
    return "done"


def page(
    plan: JournalEntry,
    items: list[dict[str, Any]],
    *,
    ungrouped: list[dict[str, Any]],
    user_id: str | None,
    block_id: str | None,
    after: str | None,
    limit: int,
) -> dict[str, Any]:
    """Bind a page to the viewer, query and authorized snapshot, including card state."""
    # Structural or permission changes reset the snapshot. Status changes
    # return only the affected blocks, including their direct dependents.
    scope = [
        {k: v for k, v in item.items() if k not in {"step_details", "done", "state", "sequence"}}
        for item in items
    ]
    digest = hashlib.sha256(
        json.dumps(
            [user_id, plan.conversation_id, block_id, plan.id, scope], sort_keys=True
        ).encode()
    ).hexdigest()
    watermark = max((item["sequence"] for item in [*items, *ungrouped]), default=-1)
    since = -2
    start = 0
    if after:
        try:
            fingerprint, previous, snapshot, offset = after.split(".")
            since, pinned, start = int(previous), int(snapshot), int(offset)
        except ValueError:
            return {"reset_required": True, "items": []}
        if (
            fingerprint != digest
            or not -2 <= since <= watermark
            or not 0 <= start <= len(items)
            or (start and pinned != watermark)
        ):
            return {"reset_required": True, "items": []}
    items = [item for item in items if item["sequence"] > since]
    stop = min(start + limit, len(items))
    more = stop < len(items)
    cursor = (
        f"{digest}.{since}.{watermark}.{stop}" if more else f"{digest}.{watermark}.{watermark}.0"
    )
    return {
        "revision": plan.id,
        "server_time": int(time.time()),
        "lineage_id": plan.content.get("lineage_id"),
        "cursor": cursor,
        "next": cursor if more else None,
        "items": items[start:stop],
        "ungrouped": [] if start else [step for step in ungrouped if step["sequence"] > since],
    }
