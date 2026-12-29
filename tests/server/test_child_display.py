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
    SUBAGENT_DISPATCH_ID_LABEL_KEY,
    SUBAGENT_RESULT_ITEM_LABEL_KEY,
    TurnIdentity,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.server import child_display, session_live_state, test_environments
from omnigent.server.child_display import ChildDisplay
from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
from omnigent.server.routes._sessions.common import (
    _session_background_task_count_cache,
    _session_status_cache,
)
from omnigent.server.routes._sessions.helpers import _child_session_summary_from_conversation
from omnigent.server.schemas import ChildSessionSummary
from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL
from omnigent.session_liveness import Liveness
from omnigent.session_wait import (
    WAIT_STATE_KEY,
    WAIT_TEST_KEY,
    ManualWaitSpec,
    WaitState,
    decode_wait_spec,
    encode_wait_spec_labels,
    encode_wait_state,
    validate_test_run,
)
from omnigent.spec import AgentSpec
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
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
        unbound = await activity()
        assert (unbound["state"], unbound["test"], unbound["ahead"]) == (
            "test-queued",
            "queued",
            2,
        )
        read.return_value = [replace(snapshot, runs=[])]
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


def _delivered_fixture_labels(
    dispatch: str = "work-1",
    item_id: str = "msg-1",
    turn_id: str = "turn-1",
    input_id: str = "input-1",
) -> dict[str, str]:
    identity = TurnIdentity(turn_id=turn_id, input_id=input_id)
    return {
        SUBAGENT_DISPATCH_ID_LABEL_KEY: dispatch,
        "omnigent.subagent.terminal_status": "completed",
        SUBAGENT_RESULT_ITEM_LABEL_KEY: f"{dispatch}:completed:{item_id}",
        "omnigent.subagent.delivered_id": dispatch,
        **identity.identity_labels(),
        **identity.identity_labels(RESULT_IDENTITY_LABEL_PREFIX),
    }


def _fixture_message(item_id: str = "msg-1", text: str = "Stage update") -> ConversationItem:
    return ConversationItem(
        id=item_id,
        type="message",
        status="completed",
        response_id="turn-1",
        created_at=2,
        data=MessageData(
            role="assistant", agent="worker", content=[{"type": "output_text", "text": text}]
        ),
    )


def _fixture_child(
    *,
    conv_id: str | None = None,
    parent_id: str | None = None,
    labels: dict[str, str] | None = None,
    live_status: str | None = "idle",
    runner_id: str | None = None,
    background_work_running: bool | None = None,
    task_board_shell_count: int = 0,
    task_board_liveness: Liveness | None = None,
    pending_elicitation_count: int | None = None,
) -> tuple[Conversation, ChildSessionSummary]:
    pid = parent_id or uuid.uuid4().hex
    cid = conv_id or uuid.uuid4().hex
    conv = Conversation(
        id=cid,
        parent_conversation_id=pid,
        root_conversation_id=pid,
        created_at=1,
        updated_at=2,
        host_id="host-1",
        runner_id=runner_id,
        live_status=live_status,
        labels=dict(labels or {}),
        background_work_running=background_work_running,
        task_board_shell_count=task_board_shell_count,
        task_board_liveness=task_board_liveness,
        pending_elicitation_count=pending_elicitation_count,
    )
    row = ChildSessionSummary(
        id=cid,
        parent_session_id=pid,
        created_at=1,
        updated_at=2,
        host_id="host-1",
        current_task_status="completed",
        pending_elicitations_count=pending_elicitation_count or 0,
    )
    return conv, row


@pytest.mark.parametrize(
    ("extra_labels", "expected_reason"),
    [
        ({HOST_LOAD_LABEL: "queued@host-1"}, "host_load"),
        ({HOST_LOAD_LABEL: "releasing@host-1@123.0"}, "releasing"),
        (
            {
                SLOT_LABEL: "queued@host-1@pool-a",
                CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
            },
            "pool_full",
        ),
        (
            {
                SLOT_LABEL: "releasing@host-1@pool-a",
                CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
            },
            "releasing",
        ),
        (
            {
                HOST_LOAD_LABEL: "queued@host-1",
                SLOT_LABEL: "queued@host-1@pool-a",
                CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
            },
            "host_load",
        ),
        (
            {
                HOST_LOAD_LABEL: "releasing@host-1@123.0",
                SLOT_LABEL: "queued@host-1@pool-a",
                CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
            },
            "releasing",
        ),
        (
            {
                HOST_LOAD_LABEL: "queued@host-1",
                SLOT_LABEL: "releasing@host-1@pool-a@123.0",
                CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
            },
            "releasing",
        ),
    ],
)
def test_startup_hold_reasons_beat_delivered(
    extra_labels: dict[str, str], expected_reason: str
) -> None:
    conv, row = _fixture_child(labels={**_delivered_fixture_labels(), **extra_labels})
    out = ChildDisplay([conv]).project(conv, row, _fixture_message())
    assert out.state == "queued"
    assert out.queue_reason == expected_reason


@pytest.mark.parametrize(
    "bad_labels",
    [
        {
            SLOT_LABEL: "admitted@host-1@pool-a@123.0",
            CHOICE_LABEL: json.dumps({"pool": "pool-a", "clears_at": None}),
        },
        {HOST_LOAD_LABEL: "queued@"},
        {SLOT_LABEL: "queued@"},
    ],
)
def test_non_active_or_malformed_hold_does_not_queue(bad_labels: dict[str, str]) -> None:
    conv, row = _fixture_child(labels=bad_labels, live_status=None)
    empty_row = row.model_copy(update={"current_task_status": None})
    assert ChildDisplay([conv]).project(conv, empty_row, None).state == "unverified"


def test_cross_replica_elicitation_outranks_startup_hold() -> None:
    conv, row = _fixture_child(
        labels={HOST_LOAD_LABEL: "queued@host-1"}, pending_elicitation_count=1
    )
    assert ChildDisplay([conv]).project(conv, row, None).state == "unverified"


def test_unbound_live_test_authorization_multi_job_and_single_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _fixture_message()
    c1, r1 = _fixture_child(labels=_delivered_fixture_labels())
    c2, r2 = _fixture_child(labels=_delivered_fixture_labels())
    c3, r3 = _fixture_child(labels=_delivered_fixture_labels())
    other_id = uuid.uuid4().hex
    runs = [
        test_environments.TestRunView(
            "r1", "Suite", "running", None, "2026-12-28T00:00:00Z", None, c1.id, None
        ),
        test_environments.TestRunView("r2a", "Suite", "queued", 2, None, None, c2.id, None),
        test_environments.TestRunView("r2b", "Suite", "queued", 5, None, None, c2.id, None),
        test_environments.TestRunView(
            "ro", "Suite", "running", None, "2026-12-28T00:00:00Z", None, other_id, None
        ),
        test_environments.TestRunView(
            "rn", "Suite", "running", None, "2026-12-28T00:00:00Z", None, None, None
        ),
        test_environments.TestRunView(
            "rb", "Suite", "running", None, "2026-12-28T00:00:00Z", None, "not-a-uuid", None
        ),
    ]
    snap = test_environments.TestEnvironmentView("lab", "Lab", "live", None, 4, 2, runs)
    read = Mock(return_value=[snap])
    monkeypatch.setattr(child_display, "read_test_environments", read)

    # Without explicit viewer visibility, unbound tests fail closed.
    assert ChildDisplay().project(c1, r1, item).state == "done"
    assert ChildDisplay(visible=[c2]).project(c1, r1, item).state == "done"
    assert ChildDisplay(authorized_session_ids={c1.id}).project(c1, r1, item).state == "testing"
    assert ChildDisplay(authorized_session_ids={c1.id}).project(c3, r3, item).state == "done"

    read.reset_mock()
    display = ChildDisplay([c1, c2, c3])
    out1 = display.project(c1, r1, item)
    out2 = display.project(c2, r2, item)
    out3 = display.project(c3, r3, item)
    assert (out1.state, out1.test) == ("testing", "running")
    assert (out2.state, out2.test, out2.ahead) == ("waiting", "waiting", None)
    assert out3.state == "done"
    assert "r1" not in json.dumps(out1.model_dump())
    read.assert_called_once()


def test_unbound_rank_missing_or_stale_and_duplicate_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _fixture_message()
    conv, row = _fixture_child(labels=_delivered_fixture_labels())
    for bad_rank in (None, 0, -1):
        run = test_environments.TestRunView(
            "q", "Suite", "queued", bad_rank, None, None, conv.id, None
        )
        snap = test_environments.TestEnvironmentView("lab", "Lab", "live", None, 0, 1, [run])
        monkeypatch.setattr(child_display, "read_test_environments", lambda *_, s=snap, **__: [s])
        out = ChildDisplay([conv]).project(conv, row, item)
        assert (out.state, out.test, out.ahead) == ("test-queued", "queued", None)

    dup_a = test_environments.TestRunView("dup", "Suite", "queued", 1, None, None, conv.id, None)
    dup_b = test_environments.TestRunView("dup", "Suite", "queued", 2, None, None, conv.id, None)
    snap_dup = test_environments.TestEnvironmentView(
        "lab", "Lab", "live", None, 0, 2, [dup_a, dup_b]
    )
    monkeypatch.setattr(child_display, "read_test_environments", lambda *_, **__: [snap_dup])
    out_dup = ChildDisplay([conv]).project(conv, row, item)
    assert (out_dup.state, out_dup.test, out_dup.ahead) == ("waiting", "waiting", None)

    stale = replace(snap_dup, state="stale", runs=[dup_a])
    monkeypatch.setattr(child_display, "read_test_environments", lambda *_, **__: [stale])
    assert ChildDisplay([conv]).project(conv, row, item).state == "done"


def test_incomplete_snapshot_withholds_unbound_rank_but_keeps_explicit_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _fixture_message()
    unbound_c, unbound_r = _fixture_child(labels=_delivered_fixture_labels())
    unrelated_c, unrelated_r = _fixture_child(labels=_delivered_fixture_labels())
    explicit_c, explicit_r = _fixture_child(labels=_delivered_fixture_labels())
    spec = ManualWaitSpec(
        id="w-trunc",
        session_id=explicit_c.id,
        host_id=explicit_c.host_id,
        cancel_gen=explicit_c.cancel_generation,
        archive_rev=explicit_c.archive_revision,
        declared_pos=explicit_c.next_position,
        summary="Wait",
        deadline_at=4_000_000_000,
    )
    explicit_c.labels.update(encode_wait_spec_labels(spec))
    explicit_c.labels[WAIT_TEST_KEY] = json.dumps(["w-trunc", "lab", "q-1"])
    run_unbound = test_environments.TestRunView(
        "q-unbound", "Suite", "queued", 1, None, None, unbound_c.id, None
    )
    run_explicit = test_environments.TestRunView(
        "q-1", "Suite", "queued", 1, None, None, explicit_c.id, None
    )
    truncated_queued = test_environments.TestEnvironmentView(
        "lab", "Lab", "live", None, 0, 201, [run_unbound, run_explicit]
    )
    monkeypatch.setattr(
        child_display, "read_test_environments", lambda *_, **__: [truncated_queued]
    )
    display = ChildDisplay([unbound_c, unrelated_c, explicit_c])
    out_unbound = display.project(unbound_c, unbound_r, item)
    assert (out_unbound.state, out_unbound.test, out_unbound.ahead) == ("waiting", "waiting", None)
    assert display.project(unrelated_c, unrelated_r, item).state == "done"
    out_explicit = display.project(explicit_c, explicit_r, item)
    assert (out_explicit.state, out_explicit.test, out_explicit.ahead) == (
        "test-queued",
        "queued",
        0,
    )

    run_running = test_environments.TestRunView(
        "r-1", "Suite", "running", None, "2026-12-28T00:00:00Z", None, unbound_c.id, None
    )
    truncated_running = test_environments.TestEnvironmentView(
        "lab", "Lab", "live", None, 2, 0, [run_running]
    )
    monkeypatch.setattr(
        child_display, "read_test_environments", lambda *_, **__: [truncated_running]
    )
    out_running = ChildDisplay([unbound_c]).project(unbound_c, unbound_r, item)
    assert (out_running.state, out_running.test, out_running.ahead) == ("waiting", "waiting", None)


def _write_disk_snapshot(
    data_dir,
    name: str,
    *,
    running: list[dict],
    queued: list[dict],
    expires_offset: int = 300,
) -> None:
    import time
    from datetime import UTC, datetime

    now = time.time()
    directory = data_dir / "run" / "test-environments.d"
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "environment": {"id": name, "label": name},
        "generated_at": datetime.fromtimestamp(now - 5, UTC).isoformat(),
        "expires_at": datetime.fromtimestamp(now + expires_offset, UTC).isoformat(),
        "running": running,
        "queued": queued,
    }
    (directory / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.skipif(
    not test_environments._SUPPORTS_DIR_FD,
    reason="snapshot reads require no-follow directory descriptors",
)
def test_real_disk_17th_file_withholds_unbound_rank_but_keeps_explicit_wait(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from datetime import UTC, datetime

    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-creds"))
    with test_environments._cache_lock:
        test_environments._cache.clear()
    item = _fixture_message()
    target_c, target_r = _fixture_child(labels=_delivered_fixture_labels())
    explicit_c, explicit_r = _fixture_child(labels=_delivered_fixture_labels())
    other_c, other_r = _fixture_child(labels=_delivered_fixture_labels())
    spec = ManualWaitSpec(
        id="w-17",
        session_id=explicit_c.id,
        host_id=explicit_c.host_id,
        cancel_gen=explicit_c.cancel_generation,
        archive_rev=explicit_c.archive_revision,
        declared_pos=explicit_c.next_position,
        summary="Wait",
        deadline_at=4_000_000_000,
    )
    explicit_c.labels.update(encode_wait_spec_labels(spec))
    explicit_c.labels[WAIT_TEST_KEY] = json.dumps(["w-17", "pool-00", "exp-1"])

    _write_disk_snapshot(
        tmp_path,
        "pool-00",
        running=[],
        queued=[
            {"id": "q-t", "label": "Suite", "status": "queued", "rank": 2, "session": target_c.id},
            {
                "id": "exp-1",
                "label": "Suite",
                "status": "queued",
                "rank": 2,
                "session": explicit_c.id,
            },
        ],
    )
    for idx in range(1, 16):
        _write_disk_snapshot(tmp_path, f"pool-{idx:02d}", running=[], queued=[])
    _write_disk_snapshot(
        tmp_path,
        "pool-16",
        running=[
            {
                "id": "r-17",
                "label": "Suite",
                "status": "running",
                "started_at": datetime.fromtimestamp(time.time() - 5, UTC).isoformat(),
                "session": target_c.id,
            }
        ],
        queued=[],
    )

    display = ChildDisplay([target_c, explicit_c, other_c])
    out_target = display.project(target_c, target_r, item)
    assert (out_target.state, out_target.test, out_target.ahead) == ("waiting", "waiting", None)
    assert display.project(other_c, other_r, item).state == "done"
    out_explicit = display.project(explicit_c, explicit_r, item)
    assert (out_explicit.state, out_explicit.test, out_explicit.ahead) == (
        "test-queued",
        "queued",
        1,
    )


@pytest.mark.skipif(
    not test_environments._SUPPORTS_DIR_FD,
    reason="snapshot reads require no-follow directory descriptors",
)
def test_real_disk_unranked_queued_entries_and_invalid_values(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-creds"))
    with test_environments._cache_lock:
        test_environments._cache.clear()
    item = _fixture_message()
    omitted_c, omitted_r = _fixture_child(labels=_delivered_fixture_labels())
    null_c, null_r = _fixture_child(labels=_delivered_fixture_labels())
    explicit_c, explicit_r = _fixture_child(labels=_delivered_fixture_labels())
    other_c, other_r = _fixture_child(labels=_delivered_fixture_labels())
    spec = ManualWaitSpec(
        id="w-unranked",
        session_id=explicit_c.id,
        host_id=explicit_c.host_id,
        cancel_gen=explicit_c.cancel_generation,
        archive_rev=explicit_c.archive_revision,
        declared_pos=explicit_c.next_position,
        summary="Wait",
        deadline_at=4_000_000_000,
    )
    explicit_c.labels.update(encode_wait_spec_labels(spec))
    explicit_c.labels[WAIT_TEST_KEY] = json.dumps(["w-unranked", "lab-omitted", "exp-unranked"])

    _write_disk_snapshot(
        tmp_path,
        "lab-omitted",
        running=[],
        queued=[
            {"id": "u-1", "label": "Suite", "status": "queued", "session": omitted_c.id},
            {
                "id": "exp-unranked",
                "label": "Suite",
                "status": "queued",
                "session": explicit_c.id,
            },
            {
                "id": "u-null",
                "label": "Suite",
                "status": "queued",
                "rank": None,
                "session": null_c.id,
            },
        ],
    )
    _write_disk_snapshot(
        tmp_path,
        "lab-expired",
        running=[],
        queued=[{"id": "exp-q", "label": "Suite", "status": "queued", "session": other_c.id}],
        expires_offset=-60,
    )

    display = ChildDisplay([omitted_c, null_c, explicit_c, other_c])
    out_omitted = display.project(omitted_c, omitted_r, item)
    assert (out_omitted.state, out_omitted.test, out_omitted.ahead) == (
        "test-queued",
        "queued",
        None,
    )
    out_null = display.project(null_c, null_r, item)
    assert (out_null.state, out_null.test, out_null.ahead) == ("test-queued", "queued", None)
    out_explicit = display.project(explicit_c, explicit_r, item)
    assert (out_explicit.state, out_explicit.test, out_explicit.ahead) == (
        "waiting",
        "waiting",
        None,
    )
    assert display.project(other_c, other_r, item).state == "done"
    assert ChildDisplay().project(omitted_c, omitted_r, item).state == "done"

    _write_disk_snapshot(
        tmp_path,
        "lab-omitted",
        running=[],
        queued=[
            {"id": "b1", "label": "Suite", "status": "queued", "rank": 0, "session": omitted_c.id},
            {
                "id": "b2",
                "label": "Suite",
                "status": "queued",
                "rank": -1,
                "session": omitted_c.id,
            },
            {
                "id": "b3",
                "label": "Suite",
                "status": "queued",
                "rank": True,
                "session": omitted_c.id,
            },
            {
                "id": "b4",
                "label": "Suite",
                "status": "queued",
                "rank": "2",
                "session": omitted_c.id,
            },
        ],
    )
    assert ChildDisplay([omitted_c]).project(omitted_c, omitted_r, item).state == "done"


@pytest.mark.skipif(
    not test_environments._SUPPORTS_DIR_FD,
    reason="snapshot reads require no-follow directory descriptors",
)
def test_real_disk_oversized_snapshot_withholds_unbound_rank_cold_and_cached(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from datetime import UTC, datetime

    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-creds"))
    with test_environments._cache_lock:
        test_environments._cache.clear()
    item = _fixture_message()
    target_c, target_r = _fixture_child(labels=_delivered_fixture_labels())
    explicit_c, explicit_r = _fixture_child(labels=_delivered_fixture_labels())
    spec = ManualWaitSpec(
        id="w-big",
        session_id=explicit_c.id,
        host_id=explicit_c.host_id,
        cancel_gen=explicit_c.cancel_generation,
        archive_rev=explicit_c.archive_revision,
        declared_pos=explicit_c.next_position,
        summary="Wait",
        deadline_at=4_000_000_000,
    )
    explicit_c.labels.update(encode_wait_spec_labels(spec))
    explicit_c.labels[WAIT_TEST_KEY] = json.dumps(["w-big", "a-good", "exp-big"])
    _write_disk_snapshot(
        tmp_path,
        "a-good",
        running=[],
        queued=[
            {
                "id": "q-big",
                "label": "Suite",
                "status": "queued",
                "rank": 2,
                "session": target_c.id,
            },
            {
                "id": "exp-big",
                "label": "Suite",
                "status": "queued",
                "rank": 2,
                "session": explicit_c.id,
            },
        ],
    )
    now = time.time()
    (tmp_path / "run" / "test-environments.d" / "b-big.json").write_text(
        json.dumps(
            {
                "version": 1,
                "environment": {"id": "b-big", "label": "b-big"},
                "generated_at": datetime.fromtimestamp(now - 5, UTC).isoformat(),
                "expires_at": datetime.fromtimestamp(now + 300, UTC).isoformat(),
                "running": [
                    {
                        "id": "r-big",
                        "label": "Suite",
                        "status": "running",
                        "started_at": datetime.fromtimestamp(now - 5, UTC).isoformat(),
                        "session": target_c.id,
                    }
                ],
                "queued": [],
                "pad": "x" * (66 * 1024),
            }
        ),
        encoding="utf-8",
    )
    for _ in range(2):
        display = ChildDisplay([target_c, explicit_c])
        out_t = display.project(target_c, target_r, item)
        out_e = display.project(explicit_c, explicit_r, item)
        assert (out_t.state, out_t.test, out_t.ahead) == ("waiting", "waiting", None)
        assert (out_e.state, out_e.test, out_e.ahead) == ("test-queued", "queued", 1)


def test_explicit_wait_mismatch_and_broken_fence_not_bypassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _fixture_message()
    conv, row = _fixture_child(labels=_delivered_fixture_labels())
    spec = ManualWaitSpec(
        id="w-1",
        session_id=conv.id,
        host_id=conv.host_id,
        cancel_gen=conv.cancel_generation,
        archive_rev=conv.archive_revision,
        declared_pos=conv.next_position,
        summary="Wait",
        deadline_at=4_000_000_000,
    )
    conv.labels.update(encode_wait_spec_labels(spec))
    conv.labels[WAIT_TEST_KEY] = json.dumps(["w-1", "lab", "expected-run"])
    other = test_environments.TestRunView(
        "other-run", "Suite", "running", None, "2026-12-28T00:00:00Z", None, conv.id, None
    )
    snap = test_environments.TestEnvironmentView("lab", "Lab", "live", None, 1, 0, [other])
    read = Mock(return_value=[snap])
    monkeypatch.setattr(child_display, "read_test_environments", read)

    mismatch = ChildDisplay([conv]).project(conv, row, item)
    assert (mismatch.state, mismatch.test, mismatch.ahead) == ("waiting", "waiting", None)

    read.reset_mock()
    broken = replace(conv, cancel_generation=conv.cancel_generation + 1)
    assert ChildDisplay([broken]).project(broken, row, item).state == "unverified"
    read.assert_not_called()

    # Valid explicit wait without WAIT_TEST_KEY may surface authorized unbound live test.
    no_bind, nb_row = _fixture_child(labels=_delivered_fixture_labels())
    nb_spec = spec.model_copy(update={"id": "w-2", "session_id": no_bind.id})
    no_bind.labels.update(encode_wait_spec_labels(nb_spec))
    nb_run = test_environments.TestRunView(
        "nb", "Suite", "queued", 2, None, None, no_bind.id, None
    )
    read.return_value = [
        test_environments.TestEnvironmentView("lab", "Lab", "live", None, 0, 1, [nb_run])
    ]
    # Present-but-empty explicit WAIT_TEST_KEY fails closed instead of falling back to unbound.
    empty_bind = replace(no_bind, labels={**no_bind.labels, WAIT_TEST_KEY: ""})
    out_empty = ChildDisplay([empty_bind]).project(empty_bind, nb_row, item)
    assert (out_empty.state, out_empty.test, out_empty.ahead) == ("waiting", None, None)

    out_nb = ChildDisplay([no_bind]).project(no_bind, nb_row, item)
    assert (out_nb.state, out_nb.test, out_nb.ahead) == ("test-queued", "queued", 1)


def test_background_work_and_handover_succeeded_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _fixture_message()
    c_bg, r_bg = _fixture_child(labels=_delivered_fixture_labels(), background_work_running=True)
    out_bg = ChildDisplay([c_bg]).project(c_bg, r_bg, item)
    assert (out_bg.state, out_bg.background) == ("waiting", True)

    c_cache, r_cache = _fixture_child(labels=_delivered_fixture_labels())
    _session_background_task_count_cache[c_cache.id] = 1
    try:
        out_cache = ChildDisplay([c_cache]).project(c_cache, r_cache, item)
        assert (out_cache.state, out_cache.background) == ("waiting", True)
    finally:
        _session_background_task_count_cache.pop(c_cache.id, None)

    c_shell, r_shell = _fixture_child(labels=_delivered_fixture_labels(), task_board_shell_count=1)
    assert (ChildDisplay([c_shell]).project(c_shell, r_shell, item).background) is True

    c_live, r_live = _fixture_child(
        labels=_delivered_fixture_labels(),
        task_board_liveness=Liveness(state="background"),
    )
    assert (ChildDisplay([c_live]).project(c_live, r_live, item).background) is True

    # Handover: superseded child stays unverified; successor never inherits old session's run.
    new_id = uuid.uuid4().hex
    old_c, old_r = _fixture_child(
        labels={
            **_delivered_fixture_labels(),
            HOST_LOAD_LABEL: "queued@host-1",
            SUCCEEDED_BY_LABEL_KEY: new_id,
        }
    )
    new_c, new_r = _fixture_child(conv_id=new_id, labels=_delivered_fixture_labels())
    old_run = test_environments.TestRunView(
        "old-run", "Suite", "running", None, "2026-12-28T00:00:00Z", None, old_c.id, None
    )
    monkeypatch.setattr(
        child_display,
        "read_test_environments",
        lambda *_, **__: [
            test_environments.TestEnvironmentView("lab", "Lab", "live", None, 1, 0, [old_run])
        ],
    )
    display = ChildDisplay([old_c, new_c])
    assert display.project(old_c, old_r, item).state == "unverified"
    assert display.project(new_c, new_r, item).state == "done"


def test_four_acp_counterexamples() -> None:
    # 1. Text-only wording never guesses testing/waiting/queued.
    c_text, r_text = _fixture_child(labels=_delivered_fixture_labels())
    msg = _fixture_message(
        text="[Antigravity background work still running after 30m] Tests queued #2."
    )
    out_text = ChildDisplay([c_text]).project(c_text, r_text, msg)
    assert (out_text.state, out_text.test, out_text.background, out_text.queue_reason) == (
        "done",
        None,
        False,
        None,
    )

    # 2. ACP idle/completed without full TurnIdentity stays unverified.
    c_inc, r_inc = _fixture_child(
        labels={
            "omnigent.subagent.terminal_status": "completed",
            SUBAGENT_DISPATCH_ID_LABEL_KEY: "w-acp",
            SUBAGENT_RESULT_ITEM_LABEL_KEY: "w-acp:completed:msg-1",
            "omnigent.subagent.delivered_id": "w-acp",
        }
    )
    assert ChildDisplay([c_inc]).project(c_inc, r_inc, _fixture_message()).state == "unverified"

    # 3. Missing runner/identity without startup_hold never infers queued.
    c_miss, r_miss = _fixture_child(
        labels={"omnigent.subagent.terminal_status": "completed"}, runner_id=None, live_status=None
    )
    out_miss = ChildDisplay([c_miss]).project(
        c_miss, r_miss.model_copy(update={"current_task_status": None}), None
    )
    assert out_miss.state == "unverified" and out_miss.queue_reason is None

    # 4. ACP permission/role boundaries and background work beating delivered.
    c_acp, r_acp = _fixture_child(labels=_delivered_fixture_labels(), live_status="running")
    r_acp = r_acp.model_copy(update={"current_task_status": "in_progress", "busy": True})
    descendant_id = uuid.uuid4().hex
    _session_status_cache[c_acp.id] = "running"
    try:
        for params, expected_state, expected_nr in (
            ({"phase": "acp_permission", "triage": {"state": "offered"}}, "parent", False),
            ({"phase": "acp_permission"}, "awaiting", False),
            ({"phase": "acp_permission", "async_kind": "approval"}, "working", True),
            ({"phase": "acp_permission", "target_session_id": descendant_id}, "working", False),
        ):
            pending_elicitations.record_publish(
                c_acp.id,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": "acp-card",
                    "params": params,
                },
            )
            out = ChildDisplay([c_acp]).project(c_acp, r_acp, None)
            assert (out.state, out.needs_response) == (expected_state, expected_nr)
    finally:
        pending_elicitations.resolve(c_acp.id, "acp-card")
        _session_status_cache.pop(c_acp.id, None)

    c_bg, r_bg = _fixture_child(labels=_delivered_fixture_labels(), background_work_running=True)
    out_bg = ChildDisplay([c_bg]).project(c_bg, r_bg, _fixture_message())
    assert (out_bg.state, out_bg.background) == ("waiting", True)
