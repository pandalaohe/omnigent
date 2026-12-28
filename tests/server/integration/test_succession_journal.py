"""A successor owns its initial plan and any outstanding manual checks."""

import asyncio
import hashlib
import json
import time
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.entities.session_journal import InvalidJournalEntryError
from omnigent.entities.work_blocks import KEY, parse_ops
from omnigent.runtime import pending_elicitations
from omnigent.server import session_succession
from omnigent.stores.conversation_store import DetachedCard
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.session_journal_store import SessionJournalStore
from tests.server.integration.test_session_journal_routes import (
    _DEPLOY_QUESTION,
    _ONE_TASK_PLAN,
    BOB,
    _headers,
    _runner,
    _session,
    _write,
)
from tests.server.integration.test_session_journal_routes import (
    app as app,
)
from tests.server.integration.test_session_journal_routes import (
    client as client,
)

pytestmark = pytest.mark.asyncio


async def test_handover_preserves_changed_inputs_and_current_dispatches(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    journal = SessionJournalStore(db_uri)
    old, new = (_session(db_uri, runner_token=None) for _ in range(2))
    previous, current = (
        _session(db_uri, parent_conversation_id=old, runner_token=None) for _ in range(2)
    )
    steps = [
        {"id": "build", "name": "Build"},
        {"id": "check", "name": "Check"},
        {"id": "refresh", "name": "Refresh"},
        {"id": "stable", "name": "Stable"},
        {"id": "ship", "name": "Ship", "depends_on": ["build", "stable"]},
    ]
    base = journal.append(
        old, "plan", {"name": "Release", "steps": steps}, idempotency_key="p"
    ).entry
    grouped = journal.append(
        old,
        "plan",
        {},
        idempotency_key="group",
        require_plan_id=base.id,
        work_ops=parse_ops(
            [
                {
                    "op": "create",
                    "project_id": "example",
                    "series_id": "build",
                    "title": "Build",
                    "outcome": "Package",
                    "steps": ["build", "check", "refresh"],
                }
            ]
        ),
    ).entry
    for step in ("build", "stable"):
        journal.append(
            old,
            "status",
            {"status": "done", "text": "Ready"},
            step=step,
            idempotency_key=step,
            result_plan_id=grouped.id,
        )
    journal.append(
        old, "dispatch", {"session_id": previous}, step="check", idempotency_key="prior"
    )
    journal.append(
        old,
        "status",
        {"status": "started", "linked_sessions": [previous]},
        step="refresh",
        idempotency_key="linked",
    )
    block = grouped.content[KEY][0]["block_id"]
    changed = journal.append(
        old,
        "plan",
        {},
        idempotency_key="change",
        require_plan_id=grouped.id,
        work_ops=parse_ops([{"op": "edit", "block_id": block, "outcome": "Signed package"}]),
    ).entry
    journal.append(
        old, "dispatch", {"session_id": current}, step="check", idempotency_key="current"
    )
    journal.append(
        old, "dispatch", {"session_id": current}, step="refresh", idempotency_key="redispatch"
    )
    journal.append(old, "status", {"status": "started"}, step="refresh", idempotency_key="resumed")
    history = journal.list_entries(old, limit=100).entries
    receipt_id = uuid4().hex
    conversations.reassign_live_children(old, new, receipt_id)
    monkeypatch.setattr(session_succession, "_post_system_message", AsyncMock(return_value=True))
    receipt = await session_succession.advance_succession(
        receipt_id, conversation_store=conversations, runner_router=None, peer_message_store=None
    )
    assert receipt.phase == "done", receipt.error
    plan = journal.current_plan(new)
    assert plan and plan.content["source_plan_id"] == changed.id
    assert [(s["id"], s["depends_on"]) for s in plan.content["steps"]] == [
        ("build", []),
        ("check", []),
        ("refresh", []),
        ("ship", ["build"]),
    ]
    assert [
        e.content["session_id"]
        for e in journal.list_entries(new, limit=100).entries
        if e.kind == "dispatch" and e.step == "check"
    ] == [current]
    refreshed = journal.plan_step_statuses([plan])[0]["refresh"]
    assert refreshed.content["linked_sessions"] == [current]
    assert journal.list_entries(old, limit=100).entries == history
    page = await client.get(f"/v1/sessions/{new}/journal/work-blocks", headers=_headers())
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["done"] == 0


async def test_two_handovers_keep_the_wait_anchor_and_reject_obsolete_receipts(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    journal = SessionJournalStore(db_uri)
    first, second, third = (_session(db_uri, runner_token=None) for _ in range(3))
    base = journal.append(
        first,
        "plan",
        {"name": "Review", "steps": [{"id": "check", "name": "Check"}]},
        idempotency_key="p",
    ).entry
    plan = journal.append(
        first,
        "plan",
        {},
        idempotency_key="group",
        require_plan_id=base.id,
        work_ops=parse_ops(
            [
                {
                    "op": "create",
                    "project_id": "example",
                    "series_id": "build",
                    "title": "Review",
                    "outcome": "Verified",
                    "steps": ["check"],
                }
            ]
        ),
    ).entry
    block = plan.content[KEY][0]["block_id"]
    journal.append(
        first,
        "status",
        {
            "status": "needs_input",
            "text": "Check the result",
            "user_action": "manual_receipt",
            "message_id": "original",
        },
        step="check",
        idempotency_key="wait",
    )
    wake = AsyncMock(return_value=True)
    monkeypatch.setattr(session_succession, "_post_system_message", wake)
    for epoch, (old, new) in enumerate(((first, second), (second, third)), start=2):
        source = plan.id
        receipt_id = uuid4().hex
        conversations.reassign_live_children(old, new, receipt_id, allow_empty=True)
        receipt = await session_succession.advance_succession(
            receipt_id,
            conversation_store=conversations,
            runner_router=None,
            peer_message_store=None,
        )
        assert receipt.phase == "done", receipt.error
        plan = journal.current_plan(new)
        assert plan and plan.content["source_plan_id"] == source
        page = await client.get(f"/v1/sessions/{new}/journal/work-blocks", headers=_headers())
        assert page.status_code == 200, page.text
        assert page.json()["lineage_id"] == base.id
        item = page.json()["items"][0]
        assert (item["block_id"], item["owner_session"], item["owner_epoch"]) == (
            block,
            new,
            epoch,
        )
    wait = journal.plan_step_statuses([plan])[0]["check"]
    origin = wait.content["carried_from"]
    assert (origin["session_id"], origin["message_id"], origin["predecessor"]) == (
        first,
        "original",
        second,
    )
    path = f"/v1/sessions/{third}/journal/handled/{wait.id}"
    headers = {**_headers(), "Origin": "http://localhost:8000", "Content-Type": "application/json"}
    valid = await client.post(path, params={"plan_id": plan.id, "step": "check"}, headers=headers)
    assert valid.status_code == 204, valid.text
    changed = journal.append(
        third,
        "plan",
        {},
        idempotency_key="change",
        require_plan_id=plan.id,
        work_ops=parse_ops(
            [{"op": "edit", "block_id": block, "outcome": "Different requirement"}]
        ),
    ).entry
    history = journal.list_entries(third, limit=100).entries
    wake.reset_mock()
    stale = await client.post(
        path, params={"plan_id": changed.id, "step": "check"}, headers=headers
    )
    assert stale.status_code == 409, stale.text
    with pytest.raises(InvalidJournalEntryError, match="current wait for this step"):
        journal.append(
            third,
            "status",
            {"status": "done", "text": "Old evidence", "recheck_of": wait.id},
            step="check",
            idempotency_key="late-result",
        )
    wake.assert_not_awaited()
    assert journal.list_entries(third, limit=100).entries == history
    assert not journal.plan_step_statuses([changed])[0]


async def test_carry_before_wake_and_retry(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    old, new = (_session(db_uri, runner_token=None) for _ in range(2))
    child = _session(db_uri, parent_conversation_id=old, runner_token=None)
    journal = SessionJournalStore(db_uri)
    steps = [
        {"id": "prepare", "name": "Prepare"},
        {"id": "check-2", "name": "Check", "depends_on": ["prepare"]},
        {"id": "later", "name": "Later", "depends_on": ["prepare", "check-2"]},
    ]
    journal.append(old, "plan", {"name": "Project", "steps": steps}, idempotency_key="p")
    journal.append(
        old, "status", {"status": "done", "text": "Ready"}, step="prepare", idempotency_key="d"
    )
    wait = journal.append(
        old,
        "status",
        {
            "status": "needs_input",
            "text": "Check the result",
            "user_action": "manual_receipt",
            "message_id": "msg-1",
        },
        step="check-2",
        idempotency_key="w",
    ).entry
    for step in ("check-2", "later"):
        journal.append(old, "dispatch", {"session_id": child}, step=step, idempotency_key=step)
    receipt_id = uuid4().hex
    conversations.reassign_live_children(old, new, receipt_id)
    wake = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(session_succession, "_post_system_message", wake)
    monkeypatch.setattr(session_succession, "_schedule_retry", lambda *a, **kw: None)

    async def advance():
        return await session_succession.advance_succession(
            receipt_id,
            conversation_store=conversations,
            runner_router=None,
            peer_message_store=None,
        )

    first = await advance()
    plan = journal.current_plan(new)
    assert plan is not None, first.error
    assert first.phase == "rekeyed"
    assert [(s["id"], s["depends_on"]) for s in plan.content["steps"]] == [
        ("check-2", []),
        ("later", ["check-2"]),
    ]
    snapshot = journal.list_entries(new, limit=100).entries
    second = await advance()
    assert second.phase == "done", second.error
    assert journal.list_entries(new, limit=100).entries == snapshot
    assert "check-2" in wake.call_args.args[1] and child in wake.call_args.args[1]
    assert conversations.get_conversation(child).parent_conversation_id == new
    status = journal.plan_step_statuses([plan])[0]["check-2"]
    assert status.id != wait.id and status.content["status"] == "needs_input"
    assert status.content["linked_sessions"] == [child]
    assert status.content["carried_from"]["wait_id"] == wait.id
    assert any(
        e.step == "later"
        and child in [e.content.get("session_id"), *(e.content.get("linked_sessions") or [])]
        for e in snapshot
    )
    path = f"/v1/sessions/{new}/journal/handled/{status.id}"
    params = {"step": "check-2", "plan_id": plan.id}
    headers = {**_headers(), "Origin": "http://localhost:8000", "Content-Type": "application/json"}
    assert (await client.post(path, params=params, headers={**headers, **_headers(BOB)})).is_error
    assert (await client.post(path, params=params, headers={**headers, **_runner(new)})).is_error
    for invalid in ({"step": "later"}, {"plan_id": uuid4().hex}):
        refusal = await client.post(path, params={**params, **invalid}, headers=headers)
        assert refusal.status_code == 409, refusal.text
    wake.side_effect = [False, True]
    wake.return_value = True
    unavailable = await client.post(path, params=params, headers=headers)
    assert unavailable.status_code == 503
    page = await client.get(f"/v1/sessions/{new}/journal", headers=headers)
    retry = next(e for e in page.json()["data"] if e["id"] == status.id)
    assert retry["content"]["retry_notification"] is True
    assert "response_owner" not in retry["content"]
    grants = SqlAlchemyPermissionStore(db_uri)
    grants.grant(BOB, new, 2)
    editor = {**headers, **_headers(BOB)}
    assert (await client.post(path, params=params, headers=editor)).status_code == 403
    grants.revoke(BOB, new)
    assert (await client.post(path, params=params, headers=editor)).status_code in {403, 404}
    results = await asyncio.gather(
        *(client.post(path, params=params, headers=headers) for _ in range(2))
    )
    assert [r.status_code for r in results] == [204, 204]
    assert wake.call_count == 4
    assert f"recheck_of={status.id}" in wake.call_args.args[1]
    receipt_id = retry["content"]["pending_receipt"]["receipt_id"]
    assert [call.kwargs["pending_notice_id"] for call in wake.await_args_list[-2:]] == [
        receipt_id,
        receipt_id,
    ]
    response = await client.get(f"/v1/sessions/{new}/journal", headers=headers)
    row = next(e for e in response.json()["data"] if e["id"] == status.id)
    assert row["content"]["pending_receipt"] and row["content"]["status"] == "needs_input"
    journal.append(
        new,
        "status",
        {"status": "done", "text": "Verified", "recheck_of": status.id},
        step="check-2",
        idempotency_key="verified",
    )
    assert (await client.post(path, params=params, headers=headers)).status_code == 409


@pytest.mark.parametrize("other_owner", [True, False])
async def test_cutover_evidence_is_scoped_to_the_owner_and_wait(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, other_owner: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old = _session(db_uri, runner_token=None)
    new = (
        _session(db_uri, owner=BOB, runner_token=None)
        if other_owner
        else _session(db_uri, runner_token=None)
    )
    journal = SessionJournalStore(db_uri)
    steps = [
        {"id": key, "name": key}
        for key in ("manual", "question", "reply", "queued", "failed", "started")
    ]
    journal.append(old, "plan", {"name": "Checks", "steps": steps}, idempotency_key="plan")
    statuses = {}
    for step in steps:
        key = step["id"]
        content = {
            "text": key,
            "status": key if key in {"queued", "failed", "started"} else "needs_input",
        }
        if key == "manual":
            content["user_action"] = "manual_receipt"
        if key == "reply":
            content["user_action"] = "reply_only"
        statuses[key] = journal.append(old, "status", content, step=key, idempotency_key=key).entry
    receipt_id = uuid4().hex
    store.reassign_live_children(old, new, receipt_id, allow_empty=True)
    stable = hashlib.sha256(
        json.dumps([old, statuses["manual"].id, "handled"], separators=(",", ":")).encode()
    ).hexdigest()[:32]
    store.append(
        old,
        [
            NewConversationItem(
                type="message",
                response_id=uuid4().hex,
                stable_id=stable,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Checked"}]),
            )
        ],
    )
    wake = AsyncMock(return_value=True)
    monkeypatch.setattr(session_succession, "_post_system_message", wake)
    receipt = await session_succession.advance_succession(
        receipt_id, conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert receipt.phase == "done", receipt.error
    plan = journal.current_plan(new)
    if other_owner:
        assert plan is None
        wake.assert_not_awaited()
        return
    assert plan
    carried = journal.plan_step_statuses([plan])[0]
    assert {key: entry.content["status"] for key, entry in carried.items()} == {
        key: value.content["status"] for key, value in statuses.items()
    }
    assert carried["manual"].content["pending_receipt"]["receipt_id"] == stable
    assert "recheck_of=" + carried["manual"].id in wake.call_args.args[1]
    assert "sys_workflow_request_input" in wake.call_args.args[1]
    headers = {**_headers(), "Origin": "http://localhost:8000", "Content-Type": "application/json"}
    for key in ("manual", "question", "reply"):
        response = await client.post(
            f"/v1/sessions/{new}/journal/handled/{carried[key].id}",
            params={"plan_id": plan.id, "step": key},
            headers=headers,
        )
        assert response.status_code == (204 if key == "manual" else 409)
    wake.assert_awaited_once()
    original = await client.get(f"/v1/sessions/{old}/journal", headers=headers)
    assert all("user_action" not in e["content"] for e in original.json()["data"])


async def test_preparer_does_not_forward_another_servers_frozen_opening(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old, new = (_session(db_uri, runner_token=None) for _ in range(2))
    rid = uuid4().hex
    store.reassign_live_children(old, new, rid, allow_empty=True)
    assert store.update_succession(rid, expected_phase="moved", phase="rekeyed")
    stale = store.get_succession_by_id(rid)
    assert stale is not None
    other = SqlAlchemyConversationStore(db_uri)
    frozen = {"text": "Ready ", "waking": True, "carry_question_cards": False}
    assert other.update_succession(rid, expected_phase="rekeyed", opening=frozen, questions=[])
    wake = AsyncMock(return_value=True)
    monkeypatch.setattr(session_succession, "_post_system_message", wake)
    with pytest.raises(session_succession._OpeningSuperseded):
        await session_succession._phase_open(
            stale,
            conversation_store=store,
            runner_router=None,
            peer_message_store=None,
            scheduled_task_store=None,
        )
    wake.assert_not_awaited()
    # A fresh resume of a previously frozen opening still uses its exact bytes.
    result = await session_succession.advance_succession(
        rid, conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert result.phase == "done", result.error
    wake.assert_awaited_once()
    assert wake.await_args.args == (new, "Ready ")


async def test_late_answer_keeps_identity_when_another_wait_is_resolved(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old, new = (_session(db_uri, runner_token=None) for _ in range(2))
    journal = SessionJournalStore(db_uri)
    steps = [{"id": key, "name": key} for key in ("first", "second")]
    journal.append(old, "plan", {"name": "Checks", "steps": steps}, idempotency_key="plan")
    waits = [
        journal.append(
            old, "status", {"status": "needs_input", "text": key}, step=key, idempotency_key=key
        ).entry
        for key in ("first", "second")
    ]
    rid = uuid4().hex
    store.reassign_live_children(old, new, rid, allow_empty=True)
    sends = []

    async def deliver(sid, text, **kwargs):
        assert sid == new
        sends.append((text, kwargs["pending_notice_id"]))
        if len(sends) == 1:
            for wait in waits:
                item = NewConversationItem(
                    type="message",
                    response_id=uuid4().hex,
                    data=MessageData(role="user", content=[{"type": "input_text", "text": "OK"}]),
                )
                item.data.workflow_receipt = {
                    "journal_entry_id": wait.id,
                    "elicitation_id": uuid4().hex,
                }
                store.append(old, [item])
        return len(sends) != 3

    monkeypatch.setattr(session_succession, "_post_system_message", deliver)
    monkeypatch.setattr(session_succession, "_schedule_retry", lambda *a, **kw: None)
    result = await session_succession.advance_succession(
        rid, conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert result.phase == "released" and len(sends) == 3, result.error
    assert len({notice_id for _, notice_id in sends}) == 3
    first = journal.plan_step_statuses([journal.current_plan(new)])[0]["first"]
    assert f"recheck_of={first.id}" in sends[1][0]
    journal.append(
        new,
        "status",
        {"status": "done", "text": "Verified", "recheck_of": first.id},
        step="first",
        idempotency_key="verified",
    )
    result = await session_succession.advance_succession(
        rid,
        conversation_store=SqlAlchemyConversationStore(db_uri),
        runner_router=None,
        peer_message_store=None,
    )
    assert result.phase == "done", result.error
    assert sends[3:] == [sends[2]]


@pytest.mark.parametrize("detached", [False, True])
async def test_form_answer_during_opening_reaches_the_current_wait(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, detached: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old, new = (_session(db_uri, runner_token=None) for _ in range(2))
    journal = SessionJournalStore(db_uri)
    journal.append(
        old,
        "plan",
        {"name": "Review", "steps": [{"id": "form", "name": "Question"}]},
        idempotency_key="p",
    )
    wait = journal.append(
        old,
        "status",
        {"status": "needs_input", "text": "Choose a date"},
        step="form",
        idempotency_key="q",
    ).entry
    receipt_id = uuid4().hex
    store.reassign_live_children(old, new, receipt_id, allow_empty=True)
    messages = []
    notice_ids = []

    def reject_global_scan():
        raise AssertionError("The response lookup must be scoped to the old session")

    monkeypatch.setattr(store, "list_detached_cards", reject_global_scan)

    async def deliver(session_id, text, **kwargs):
        assert session_id == new
        messages.append(text)
        notice_ids.append(kwargs["pending_notice_id"])
        if len(messages) == 1:
            if detached:
                now = int(time.time())
                store.add_detached_card(
                    DetachedCard(
                        elicitation_id="question-1",
                        session_id=old,
                        kind="question",
                        state="answered",
                        mirror=False,
                        params={"journal_entry_id": wait.id, "journal_step": "form"},
                        payload={},
                        grant_key=None,
                        verdict={"action": "accept"},
                        delivery_text=None,
                        created_at=now,
                        expires_at=now + 3600,
                    )
                )
                return True
            item = NewConversationItem(
                type="message",
                response_id=uuid4().hex,
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "Wednesday"}]
                ),
            )
            item.data.workflow_receipt = {
                "journal_entry_id": wait.id,
                "elicitation_id": "question-1",
            }
            store.append(old, [item])
        return True

    monkeypatch.setattr(session_succession, "_post_system_message", deliver)
    receipt = await session_succession.advance_succession(
        receipt_id, conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert receipt.phase == "done", receipt.error
    page = await client.get(f"/v1/sessions/{new}/journal", headers=_headers())
    status = next(e for e in page.json()["data"] if e["kind"] == "status")
    assert status["content"]["pending_receipt"]["receipt_id"] == "question-1"
    assert len(messages) == 2 and "recheck_of=" + status["id"] in messages[1]
    assert len(set(notice_ids)) == 2
    from omnigent.server.succession_journal import reconcile_opening

    assert reconcile_opening(SqlAlchemyConversationStore(db_uri), receipt) == [
        (messages[1], notice_ids[1])
    ]


@pytest.mark.parametrize("answered_first", [False, True])
async def test_workflow_form_has_one_response_owner_across_succession(
    db_uri: str, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, answered_first: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old, new = _session(db_uri), _session(db_uri, runner_token=None)
    source = store.get_conversation(old)
    assert source and source.runner_id
    path = f"/v1/sessions/{old}/journal"
    response = await client.post(
        path, json=_write("plan", _ONE_TASK_PLAN, "p"), headers=_runner(old)
    )
    assert response.status_code == 200, response.text

    async def ask(sid: str) -> str:
        request = await client.post(
            f"/v1/sessions/{sid}/journal/input-requests",
            json={"step": "deploy", "questions": [_DEPLOY_QUESTION], "idempotency_key": "ask"},
            headers=_runner(sid),
        )
        assert request.status_code == 200, request.text
        return request.json()["elicitation_id"]

    async def answer(sid: str, eid: str) -> httpx.Response:
        return await client.post(
            f"/v1/sessions/{sid}/elicitations/{eid}/resolve",
            json={
                "action": "accept",
                "content": {_DEPLOY_QUESTION["question"]: "Approve"},
                "revision": 1,
            },
            headers=_headers(),
        )

    eid = await ask(old)
    pending = pending_elicitations.lookup(eid, conversation_id=old)
    assert pending is not None
    if answered_first:
        assert (await answer(old, eid)).status_code == 202
        # An append can take its timestamp before another writer takes the
        # conversation lock and still be assigned a later transcript position.
        with monkeypatch.context() as clock:
            clock.setattr(
                "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: 1
            )
            store.append(
                old,
                [
                    NewConversationItem(
                        type="message",
                        response_id="earlier",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "Hi"}]
                        ),
                    )
                ],
            )
    unrelated = {
        **pending[1],
        "elicitation_id": "unrelated",
        "params": {**pending[1]["params"], "journal_entry_id": "another-wait"},
    }
    pending_elicitations.record_publish(old, unrelated)
    rid = uuid4().hex
    store.reassign_live_children(old, new, rid, allow_empty=True)
    advance = session_succession._advance
    late: list[httpx.Response] = []

    async def answer_at_boundary(receipt, phase, **kwargs):
        if phase == "cards_closed":
            late.append(await answer(old, eid))
            if len(late) == 1:
                raise RuntimeError("interrupted before saving the phase")
        return await advance(receipt, phase, **kwargs)

    wake = AsyncMock(return_value=True)
    monkeypatch.setattr(session_succession, "_post_system_message", wake)
    monkeypatch.setattr(session_succession, "_advance", answer_at_boundary)
    monkeypatch.setattr(session_succession, "_schedule_retry", lambda *a, **kw: None)
    winner = eid
    try:
        for expected_phase in ("released", "done", "done"):
            receipt = await session_succession.advance_succession(
                rid,
                conversation_store=SqlAlchemyConversationStore(db_uri),
                runner_router=None,
                peer_message_store=None,
            )
            assert receipt.phase == expected_phase, receipt.error
        assert [r.status_code for r in late] == [409, 409]
        assert receipt.opening and receipt.opening["carry_question_cards"] is True
        assert receipt.opening["child_approval_offers"] == []
        text = receipt.opening["text"]
        assert text.count("Carried Tasks-tab plan") == 1
        assert text.count("deploy | Deploy to prod | needs_input") == 1
        assert wake.await_args.args == (new, text)
        notices = [
            item
            for item in store.list_items(new).data
            if getattr(item.data, "code", None) == "session_succession"
        ]
        assert len(notices) == 1 and notices[0].data.message == text
        assert pending_elicitations.lookup(eid, conversation_id=old) is None
        assert pending_elicitations.lookup("unrelated", conversation_id=old) is not None
        wake.assert_awaited_once()
        page = await client.get(f"/v1/sessions/{new}/journal", headers=_headers())
        assert page.status_code == 200, page.text
        [wait] = [e for e in page.json()["data"] if e["kind"] == "status"]
        assert wait["content"]["status"] == "needs_input"
        if answered_first:
            assert "recheck_of=" + wait["id"] in text
            assert "sys_workflow_request_input" not in text
            assert wait["content"]["pending_receipt"]["receipt_id"] == eid
            assert (await answer(old, eid)).status_code == 409
        else:
            assert "sys_workflow_request_input for deploy" in text
            assert receipt.opening["unanswered_waits"] == [wait["id"]]
            assert "pending_receipt" not in wait["content"]
            store.set_runner_id(new, source.runner_id)
            fresh = await ask(new)
            assert fresh != eid
            winner = fresh
            assert await ask(new) == fresh
            for cached in (False, True):
                if cached:
                    pending_elicitations.record_publish(old, pending[1])
                for action in ("decline", "cancel", "accept"):
                    rejected = await client.post(
                        f"/v1/sessions/{old}/elicitations/{eid}/resolve",
                        json={"action": action, "content": {}, "revision": 1},
                        headers=_headers(),
                    )
                    assert rejected.status_code == 409, (cached, action, rejected.text)
            empty = await client.post(
                f"/v1/sessions/{new}/elicitations/{fresh}/resolve",
                json={"action": "accept", "content": {}, "revision": 1},
                headers=_headers(),
            )
            assert empty.status_code == 400, empty.text
            current = pending_elicitations.lookup(fresh, conversation_id=new)
            assert current is not None
            replacement = current[1]
            replacement["params"]["ask_user_question"]["questions"][0]["options"] = []
            # A replica with the old card still loaded races the reissued form.
            stale, accepted = await asyncio.gather(answer(old, eid), answer(new, fresh))
            assert stale.status_code == 409, stale.text
            assert accepted.status_code == 202, accepted.text
            assert (await answer(new, fresh)).status_code == 409
            # A reconnect reusing the key must not reopen the answered wait,
            # even if the question options have changed since the first ack.
            changed = {**_DEPLOY_QUESTION, "recommended": "Approve"}
            retry = await client.post(
                f"/v1/sessions/{new}/journal/input-requests",
                json={"step": "deploy", "questions": [changed], "idempotency_key": "ask"},
                headers=_runner(new),
            )
            assert retry.status_code == 409, retry.text
            assert pending_elicitations.lookup(fresh, conversation_id=new) is None
            # Another replica could already have republished the changed card.
            pending_elicitations.record_publish(new, replacement)
            assert (await answer(new, fresh)).status_code == 409
        saved = [
            item.data.workflow_receipt
            for sid in (old, new)
            for item in store.list_items(sid, type="message").data
            if isinstance(item.data, MessageData) and item.data.workflow_receipt
        ]
        assert [item["elicitation_id"] for item in saved] == [winner]
    finally:
        pending_elicitations.resolve(old, eid)
        pending_elicitations.resolve(old, "unrelated")
        if winner != eid:
            pending_elicitations.resolve(new, winner)
