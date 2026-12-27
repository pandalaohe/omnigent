"""Evidence boundaries for the public child summary and its live updates."""

import asyncio
import json
import uuid
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from omnigent.entities import Conversation
from omnigent.entities.conversation import ConversationItem, MessageData
from omnigent.entities.subagent_terminal import (
    EMPTY_SUBAGENT_RESULT_ITEM,
    RESULT_IDENTITY_LABEL_PREFIX,
    TurnIdentity,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.server import child_display, session_live_state, test_environments
from omnigent.server.child_display import ChildDisplay
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes._sessions.helpers import _child_session_summary_from_conversation
from omnigent.server.schemas import ChildSessionSummary
from omnigent.session_wait import (
    WAIT_STATE_KEY,
    WAIT_TEST_KEY,
    WaitState,
    decode_wait_spec,
    encode_wait_state,
    validate_test_run,
)
from omnigent.spec import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import start_session_stream_collector


async def test_wait_tool_to_child_list(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent.id)
    run = test_environments.TestRunView("build", "Tests", "queued", 3, None, None, child.id, None)
    snapshot = test_environments.TestEnvironmentView("lab", "Lab", "live", None, 0, 1, [run])
    read = Mock(return_value=[snapshot])
    monkeypatch.setattr(child_display, "read_test_environments", read)

    async def arm(run_id: str) -> str:
        args = {
            "action": "set",
            "kind": "manual",
            "summary": "Test results",
            "deadline_minutes": 10,
            "test_run": {"environment": "lab", "id": run_id},
        }
        response = json.loads(
            await execute_tool(
                tool_name="sys_session_wait",
                arguments=json.dumps(args),
                server_client=client,
                conversation_id=child.id,
                agent_spec=AgentSpec(spec_version=1, spawn=True),
            )
        )
        assert "error" not in response, response
        labels = store.get_conversation(child.id).labels
        assert decode_wait_spec(labels).id == response["id"]
        assert json.loads(labels[WAIT_TEST_KEY]) == [response["id"], "lab", run_id]
        return response["id"]

    async def activity() -> dict:
        response = await client.get(f"/v1/sessions/{parent.id}/child_sessions")
        assert response.status_code == 200, response.text
        row = response.json()["data"][0]
        assert WAIT_TEST_KEY not in row["labels"]
        assert "build" not in json.dumps(row["display_activity"])
        return row["display_activity"]

    async def drain_live_state() -> None:
        await asyncio.wrap_future(session_live_state.submit("drain_test_writes", lambda: None))

    stream = await start_session_stream_collector(parent.id)
    try:
        await arm("build")
        await drain_live_state()
        event = await stream.next_event()
        assert event["type"] == "session.child_session.updated"
        assert event["child_session_id"] == child.id
        assert event["child"]["display_activity"]["state"] == "test-queued"
        assert event["child"]["display_activity"]["ahead"] == 2
        assert WAIT_TEST_KEY not in event["child"]["labels"]
        assert "build" not in json.dumps(event["child"]["display_activity"])
        read.assert_called_once()
        read.reset_mock()
        queued = await activity()
        assert queued["state"] == "test-queued" and queued["ahead"] == 2
        read.assert_called_once()
        bound = store.get_conversation(child.id)
        row = ChildSessionSummary(
            id=child.id, parent_session_id=parent.id, created_at=1, updated_at=2
        )
        for stale in (
            replace(bound, cancel_generation=bound.cancel_generation + 1),
            replace(bound, archive_revision=bound.archive_revision + 1),
            replace(bound, next_position=bound.next_position + 1),
        ):
            assert ChildDisplay().project(stale, row, None).state == "unverified"
        read.assert_called_once()
        running = replace(run, status="running", rank=None)
        read.return_value = [replace(snapshot, runs=[running])]
        assert (await activity())["state"] == "testing"
        # Legacy ``conv_`` URL spelling must resolve to the same canonical parent
        # used by stored child rows.
        refresh = await client.get(
            f"/v1/sessions/conv_{parent.id}/child_activity",
            params={"child_id": [f"conv_{parent.id}", f"conv_{child.id}"]},
        )
        assert refresh.status_code == 200, refresh.text
        assert set(refresh.json()) == {child.id}
        assert refresh.json()[child.id]["state"] == "testing"
        _session_status_cache[child.id] = "running"
        try:
            parallel = await activity()
            assert parallel["state"] == "working" and parallel["test"] == "running"
        finally:
            _session_status_cache.pop(child.id, None)

        for invalid in (
            replace(snapshot, state="stale"),
            replace(snapshot, runs=[replace(run, session=parent.id)]),
            replace(snapshot, runs=[run, running]),
            replace(snapshot, runs=[]),
        ):
            read.return_value = [invalid]
            result = await activity()
            assert result["state"] == "waiting" and result["test"] == "waiting"
            assert result["ahead"] is None
        read.return_value = [snapshot]
        wait_id = await arm("replacement")
        await drain_live_state()
        assert (await activity())["state"] == "waiting"
        store.set_labels(
            child.id, {WAIT_STATE_KEY: encode_wait_state(WaitState(id=wait_id, status="ended"))}
        )
        assert (await activity())["state"] == "pending"
        assert (await client.delete(f"/v1/sessions/{child.id}/wait")).status_code == 200
        await drain_live_state()
        assert WAIT_TEST_KEY not in store.get_conversation(child.id).labels
        assert (await activity())["test"] is None
    finally:
        await drain_live_state()
        await stream.stop()


@pytest.mark.parametrize(
    "value", [None, {}, {"environment": "lab", "id": ""}, {"environment": "lab", "id": "x" * 129}]
)
def test_invalid_run_binding(value: object) -> None:
    with pytest.raises(ValueError):
        validate_test_run(value)


def test_prompt_owner_and_parallel_question() -> None:
    parent_id = uuid.uuid4().hex
    child_id = uuid.uuid4().hex
    descendant_id = uuid.uuid4().hex
    conv = Conversation(id=child_id, root_conversation_id=parent_id, created_at=1, updated_at=2)
    row = ChildSessionSummary(
        id=conv.id, parent_session_id=parent_id, created_at=1, updated_at=2, busy=True
    )
    _session_status_cache[conv.id] = "running"
    try:
        for params, state, reminder in (
            ({"triage": {"state": "offered"}}, "parent", False),
            ({"target_session_id": descendant_id}, "working", False),
            ({}, "awaiting", False),
            ({"async_kind": "question"}, "working", True),
            ({"async_kind": "approval"}, "working", True),
        ):
            pending_elicitations.record_publish(
                conv.id,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": "card",
                    "params": params,
                },
            )
            result = ChildDisplay().project(conv, row, None)
            assert (result.state, result.needs_response) == (state, reminder)
        pending_elicitations.resolve(conv.id, "card")
        result = ChildDisplay().project(conv, row, None)
        assert result.state == "working" and not result.needs_response
    finally:
        pending_elicitations.resolve(conv.id, "card")
        _session_status_cache.pop(conv.id, None)
    display = ChildDisplay()
    remote = replace(conv, live_status="running", runner_id="runner", runner_last_seen=display.now)
    assert display.project(remote, row, None).state == "working"
    assert display.project(replace(remote, runner_last_seen=1), row, None).state == "disconnected"


@pytest.mark.parametrize("previous", ["completed", "failed", "stopped"])
def test_fresh_reusable_turn_on_another_replica(previous: str) -> None:
    display = ChildDisplay()
    conv = Conversation(
        id="child",
        root_conversation_id="parent",
        parent_conversation_id="parent",
        created_at=1,
        updated_at=2,
        runner_id="runner",
        runner_last_seen=display.now,
        live_status="running",
        labels={"omnigent.subagent.terminal_status": previous},
    )
    row = _child_session_summary_from_conversation(conv, "parent", None)
    assert display.project(conv, row, None).state == "working"
    assert not row.busy and row.current_task_status == previous


def test_delivery_needs_matching_current_result_and_no_pending_work() -> None:
    conv = Conversation(
        id="child", root_conversation_id="parent", created_at=1, updated_at=2, live_status="idle"
    )
    row = ChildSessionSummary(
        id=conv.id,
        parent_session_id="parent",
        created_at=1,
        updated_at=2,
        current_task_status="completed",
    )
    item = ConversationItem(
        id="result",
        type="message",
        status="completed",
        response_id="turn",
        created_at=2,
        data=MessageData(
            role="assistant", agent="worker", content=[{"type": "output_text", "text": "Result"}]
        ),
    )
    identity = TurnIdentity(turn_id="turn", input_id="request")
    display = ChildDisplay()
    assert display.project(conv, row, None).state == "idle"
    assert display.project(conv, row, item).state == "unverified"
    conv.labels.update(
        {
            "omnigent.subagent.dispatch_id": "work",
            "omnigent.subagent.terminal_status": "completed",
            "omnigent.subagent.result_item": "work:completed:result",
            **identity.identity_labels(),
            **identity.identity_labels(RESULT_IDENTITY_LABEL_PREFIX),
        }
    )
    assert display.project(conv, row, item).state == "unverified"
    conv.labels["omnigent.subagent.delivered_id"] = "work"
    assert display.project(conv, row, item).state == "done"
    assert (
        display.project(replace(conv, background_work_running=True), row, item).state == "waiting"
    )
    assert display.project(conv, row, item.model_copy(update={"id": "new"})).state == "unverified"
    assert (
        display.project(replace(conv, runner_id="runner", runner_last_seen=1), row, item).state
        == "disconnected"
    )
    conv.labels["omnigent.subagent.identity.turn_id"] = "next"
    assert display.project(conv, row, item).state == "unverified"
    row.current_task_status = "stopped"
    assert display.project(conv, row, item).state == "cancelled"
    row.current_task_status = "failed"
    assert display.project(conv, row, item).state == "failed"


def test_delivery_accepts_explicit_empty_result_pin_without_inventing_output() -> None:
    conv = Conversation(
        id="child-empty",
        root_conversation_id="parent",
        created_at=1,
        updated_at=2,
        live_status="idle",
    )
    row = ChildSessionSummary(
        id=conv.id,
        parent_session_id="parent",
        created_at=1,
        updated_at=2,
        current_task_status="completed",
    )
    identity = TurnIdentity(turn_id="turn-empty", input_id="request-empty")
    conv.labels.update(
        {
            "omnigent.subagent.dispatch_id": "work-empty",
            "omnigent.subagent.terminal_status": "completed",
            "omnigent.subagent.result_item": (
                f"work-empty:completed:{EMPTY_SUBAGENT_RESULT_ITEM}"
            ),
            "omnigent.subagent.delivered_id": "work-empty",
            **identity.identity_labels(),
            **identity.identity_labels(RESULT_IDENTITY_LABEL_PREFIX),
        }
    )
    assert ChildDisplay().project(conv, row, None).state == "done"
