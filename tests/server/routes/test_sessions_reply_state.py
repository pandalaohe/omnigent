"""Reply-state classification and its server lifecycle contract."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Conversation, NewConversationItem, ScheduledTask
from omnigent.entities.conversation import MessageData
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes._sessions import helpers
from omnigent.server.session_reply_state import (
    REPLY_STATE_GENERATION_LABEL,
    REPLY_STATE_KEYS,
    REPLY_STATE_LABEL,
    REPLY_STATE_PENDING_LABEL,
    REPLY_STATE_RESPONSE_LABEL,
    REPLY_STATE_TURN_LABEL,
    classify_reply_state,
)
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from tests.server.helpers import PERMISSION_TIERS_HEADERS


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("I finished the patch. Should I open it for review?", "needs_reply"),
        ("改动已经完成。要继续跑完整测试吗？", "needs_reply"),
        ("Please confirm before I proceed.", "needs_reply"),
        ("請回覆「繼續」。", "needs_reply"),
        ("回复「继续」。", "needs_reply"),
        ("Choose one\n**A.** Apply the patch\n**B.** Keep the current behavior", "needs_reply"),
        ("A、直接提交\nB、先跑测试", "unknown"),
        ("Please choose\nOption 1: apply the patch\nOption 2: defer the change", "needs_reply"),
        ("The checks are running in the background.", "background_running"),
        ("后台验证还在跑，结束后会自动继续。", "background_running"),
        ("构建在后台运行。", "background_running"),
        ("I'll report back when it finishes.", "background_running"),
        ("I will continue once the job ends. Please choose A or B.", "needs_reply"),
        ("Fixed the route. All checks passed.", "done_for_review"),
        ("I’ve implemented the missing field.", "done_for_review"),
        ("修复已完成，测试全部通过。", "done_for_review"),
        ("The background job finished. Ready for review.", "done_for_review"),
        ("The checks did not pass.", "unknown"),
        ("1. The route\n2. The tests", "unknown"),
        ('The log contained "Please confirm" before the process exited.', "unknown"),
        ("日志里显示「请确认」，检查已经完成。", "done_for_review"),
        ("日志里助手回复「请确认」，检查已经完成。", "done_for_review"),
        ("The log contains `` `action` Please confirm ``.", "unknown"),
        ("## What changed?\nThe route now returns a status.", "unknown"),
        ("**为什么会卡住？**\n因为进程已退出。", "unknown"),
        ("**Should I deploy?**\nThe release has already gone out.", "unknown"),
        ("**要继续吗？**\n原来的工作已经完成。", "done_for_review"),
        ("A. Fixed the route\nB. Completed the tests", "done_for_review"),
        ("A、已修复入口\nB、已完成验证", "done_for_review"),
        ("Which option would you prefer?\nA. Keep it\nB. Remove it", "needs_reply"),
        ("请选择：\nA、保留\nB、移除", "needs_reply"),
        ("> Should I continue?\n\nThe log is attached.", "unknown"),
        ("```text\nPlease confirm?\n```\nPath: `/search?q=example`.", "unknown"),
        ("", "unknown"),
    ],
)
def test_reply_state_heuristics(message: str, expected: str) -> None:
    assert classify_reply_state(message) == expected


def _append_reply(
    store: SqlAlchemyConversationStore, session_id: str, turn: str, text: str = "要继续吗？"
) -> Conversation:
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=turn,
                data=MessageData(
                    role="assistant",
                    agent="test-agent",
                    content=[{"type": "output_text", "text": text}],
                ),
            )
        ],
    )
    conv = store.get_conversation(session_id)
    assert conv is not None
    return conv


@pytest.fixture
async def native_session(
    db_uri: str, tmp_path: Path
) -> AsyncIterator[tuple[SqlAlchemyConversationStore, str, httpx.AsyncClient]]:
    store = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        user_preferences_store=preferences,
    )
    agent_id = generate_agent_id()
    agents.create(agent_id, name="test-agent", bundle_location="test:///bundle")
    conv = store.create_conversation(
        agent_id=agent_id, title="Test session", harness_override="claude-native"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=PERMISSION_TIERS_HEADERS,
    ) as client:
        try:
            yield store, conv.id, client
        finally:
            await asyncio.wrap_future(session_live_state.submit("test barrier", lambda: None))
            await asyncio.wrap_future(session_live_state.submit_reply_work(lambda: None))
            session_live_state.configure(None)


async def _drain_reply_work() -> None:
    await asyncio.wrap_future(session_live_state.submit("test barrier", lambda: None))
    await asyncio.wrap_future(session_live_state.submit_reply_work(lambda: None))


async def _post_native(client, session_id, event_type, **data):
    response = await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": event_type, "data": data}
    )
    assert response.status_code == 202, response.text
    await _drain_reply_work()


@pytest.mark.parametrize("arrival", ["already-visible", "progress-first"])
async def test_claude_stop_reconciles_only_its_confirmed_phaseless_item(native_session, arrival):
    store, session_id, client = native_session
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert prefs.status_code == 200
    _append_reply(store, session_id, "turn", "Please confirm.")

    async def mirror(source_id, text):
        await _post_native(
            client,
            session_id,
            "external_conversation_item",
            response_id="turn",
            source_id=source_id,
            item_type="message",
            item_data={
                "role": "assistant",
                "agent": "test-agent",
                "content": [{"type": "output_text", "text": text}],
            },
        )

    if arrival == "already-visible":
        await mirror("final:0:message", "Fixed the route.")
    await _post_native(
        client,
        session_id,
        "external_session_status",
        status="idle",
        response_id="turn",
        turn_completed=True,
        final_item_source_id="final:0:message",
    )
    if arrival == "progress-first":
        await mirror("progress:0:message", "Please confirm.")
        labels = store.get_conversation(session_id).labels
        assert REPLY_STATE_LABEL not in labels
        assert REPLY_STATE_PENDING_LABEL in labels
        await mirror("final:0:message", "Fixed the route.")
    labels = store.get_conversation(session_id).labels
    assert labels[REPLY_STATE_LABEL] == "done_for_review"
    assert REPLY_STATE_PENDING_LABEL not in labels


@pytest.mark.parametrize("delayed_edge", ["completion-before-start", "start", "completion"])
async def test_reply_order_uses_transcript_sequence_when_edges_reorder(
    native_session, delayed_edge
):
    store, session_id, client = native_session
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert prefs.status_code == 200
    _append_reply(store, session_id, "a")
    await _post_native(
        client, session_id, "external_session_status", status="running", response_id="a"
    )
    _append_reply(store, session_id, "b")
    if delayed_edge != "completion-before-start":
        await _post_native(
            client, session_id, "external_session_status", status="running", response_id="b"
        )
    # Without running B above, A still owns the replica's active-response cache.
    await _post_native(
        client,
        session_id,
        "external_session_status",
        status="idle",
        response_id="b",
        turn_completed=True,
        output="Fixed the route.",
    )
    assert store.get_conversation(session_id).labels.get(REPLY_STATE_TURN_LABEL) == "b"
    # Neither B's delayed start nor a stale edge for A may erase the completed B.
    await _post_native(
        client, session_id, "external_session_status", status="running", response_id="b"
    )
    if delayed_edge == "start":
        await _post_native(
            client, session_id, "external_session_status", status="running", response_id="a"
        )
    else:
        await _post_native(
            client,
            session_id,
            "external_session_status",
            status="idle",
            response_id="a",
            turn_completed=True,
            output="Please confirm.",
        )
    labels = store.get_conversation(session_id).labels
    assert labels[REPLY_STATE_TURN_LABEL] == "b"
    assert labels[REPLY_STATE_LABEL] == "done_for_review"


async def test_idle_reply_uses_cleared_blocked_on_before_live_state_write(
    native_session, monkeypatch
):
    store, session_id, client = native_session
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert prefs.status_code == 200
    _append_reply(store, session_id, "turn")
    store.set_blocked_on(session_id, "approval")
    # Hold the status writer's parked-reason clear until after reply work runs.
    pending_clear = Mock()
    monkeypatch.setattr(session_live_state, "persist_blocked_on", pending_clear)
    await _post_native(
        client,
        session_id,
        "external_session_status",
        status="idle",
        response_id="turn",
        turn_completed=True,
        output="Fixed the route.",
    )
    pending_clear.assert_called_with(session_id, None)
    current = store.get_conversation(session_id)
    assert current.blocked_on == "approval"
    assert current.labels[REPLY_STATE_LABEL] == "done_for_review"


async def test_reply_tier_off_preserves_labels_without_queuing_work(native_session, monkeypatch):
    store, session_id, client = native_session
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert prefs.status_code == 200
    _append_reply(store, session_id, "a")
    await _post_native(
        client,
        session_id,
        "external_session_status",
        status="idle",
        response_id="a",
        turn_completed=True,
        output="Please confirm.",
    )
    original = store.get_conversation_labels(session_id, keys=tuple(REPLY_STATE_KEYS))
    assert original[REPLY_STATE_LABEL] == "needs_reply"
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": False}}
    )
    assert prefs.status_code == 200
    response = await client.get("/v1/sessions")
    row = next(row for row in response.json()["data"] if row["id"] == session_id)
    assert row.get("reply_state") is None
    submit = session_live_state.submit_reply_work
    read_labels = store.get_conversation_labels
    queued = Mock(wraps=submit)
    lookup = Mock(wraps=read_labels)
    monkeypatch.setattr(session_live_state, "submit_reply_work", queued)
    monkeypatch.setattr(store, "get_conversation_labels", lookup)
    _append_reply(store, session_id, "b")
    for status in ("running", "idle"):
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_session_status",
                "data": {
                    "status": status,
                    "response_id": "b",
                    "turn_completed": status == "idle",
                    "output": "Fixed the route.",
                },
            },
        )
        assert response.status_code == 202
    await asyncio.wrap_future(submit(lambda: None))
    queued.assert_not_called()
    lookup.assert_not_called()
    assert read_labels(session_id, keys=tuple(REPLY_STATE_KEYS)) == original
    prefs = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert prefs.status_code == 200
    _append_reply(store, session_id, "c")
    await _post_native(
        client,
        session_id,
        "external_session_status",
        status="idle",
        response_id="c",
        turn_completed=True,
        output="Fixed the route.",
    )
    assert read_labels(session_id, keys=tuple(REPLY_STATE_KEYS))[REPLY_STATE_TURN_LABEL] == "c"


async def test_native_stop_uses_confirmed_output_and_reconciles_a_late_final_item(native_session):
    store, session_id, client = native_session
    preference = await client.patch(
        "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
    )
    assert preference.status_code == 200

    async def post(event_type: str, **data: object) -> None:
        response = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": event_type, "data": data}
        )
        assert response.status_code == 202, response.text
        await _drain_reply_work()

    await post("external_session_status", status="running", response_id="has-output")
    _append_reply(store, session_id, "has-output", text="Please reply before I continue.")
    await post(
        "external_session_status",
        status="idle",
        response_id="has-output",
        turn_completed=True,
        output="Fixed the route.",
    )
    assert store.get_conversation(session_id).labels[REPLY_STATE_LABEL] == "done_for_review"
    assert REPLY_STATE_PENDING_LABEL not in store.get_conversation(session_id).labels

    await post("external_session_status", status="running", response_id="late-final")
    _append_reply(store, session_id, "late-final", text="Please reply before I continue.")
    await post(
        "external_session_status", status="idle", response_id="late-final", turn_completed=True
    )
    assert REPLY_STATE_LABEL not in store.get_conversation(session_id).labels
    await post(
        "external_conversation_item",
        response_id="late-final",
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": "test-agent",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "Can you wait?"}],
        },
    )
    assert REPLY_STATE_LABEL not in store.get_conversation(session_id).labels
    await post(
        "external_conversation_item",
        response_id="late-final",
        item_type="message",
        item_data={
            "role": "assistant",
            "agent": "test-agent",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": "The tests passed."}],
        },
    )
    assert store.get_conversation(session_id).labels[REPLY_STATE_TURN_LABEL] == "late-final"
    assert store.get_conversation(session_id).labels[REPLY_STATE_LABEL] == "unknown"


async def test_native_completion_lists_reply_state_and_start_clears_without_recency_bump(
    native_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, session_id, client = native_session
    conv = store.get_conversation(session_id)
    assert conv is not None
    before = _append_reply(store, conv.id, "first-turn")
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: before.updated_at + 120,
    )
    async with asyncio.timeout(10):

        async def post_status(status: str, turn: str, **data: object) -> None:
            response = await client.post(
                f"/v1/sessions/{conv.id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": status, "response_id": turn, **data},
                },
            )
            assert response.status_code == 202, response.text
            await _drain_reply_work()

        # The default completes without sampling the transcript.
        inspect_reply = Mock(wraps=session_live_state._reply_message)
        monkeypatch.setattr(session_live_state, "_reply_message", inspect_reply)
        await post_status("idle", "first-turn", turn_completed=True)
        inspect_reply.assert_not_called()
        disabled = store.get_conversation(conv.id)
        assert disabled is not None
        assert REPLY_STATE_LABEL not in disabled.labels

        preference_response = await client.patch(
            "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
        )
        assert preference_response.status_code == 200, preference_response.text
        await post_status("idle", "first-turn")
        inspect_reply.assert_not_called()
        await post_status(
            "idle", "first-turn", turn_completed=True, turn_id="native-turn", output="要继续吗？"
        )
        finished = store.get_conversation(conv.id)
        assert finished is not None
        assert finished.labels[REPLY_STATE_LABEL] == "needs_reply"
        assert finished.labels[REPLY_STATE_TURN_LABEL] == "native-turn"
        assert finished.updated_at == before.updated_at
        response = await client.get("/v1/sessions")
        assert response.status_code == 200, response.text
        assert (
            next(row for row in response.json()["data"] if row["id"] == conv.id)["reply_state"]
            == "needs_reply"
        )

        second = _append_reply(store, conv.id, "second-turn")
        await post_status("running", "second-turn")
        started = store.get_conversation(conv.id)
        assert started is not None
        assert REPLY_STATE_LABEL not in started.labels
        assert REPLY_STATE_TURN_LABEL not in started.labels
        assert started.updated_at == second.updated_at
        await post_status("idle", "first-turn", turn_completed=True)
        stale = store.get_conversation(conv.id)
        assert stale is not None
        assert REPLY_STATE_LABEL not in stale.labels

        store.update_conversation(conv.id, harness_override="kimi-native")
        _append_reply(store, conv.id, "second-turn")
        await post_status("idle", "second-turn")
        await post_status("idle", "first-turn", turn_completed=True)
        latest = store.get_conversation(conv.id)
        assert latest is not None
        assert latest.labels[REPLY_STATE_TURN_LABEL] == "second-turn"
        assert latest.labels[REPLY_STATE_LABEL] == "needs_reply"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("child", None),
        ("side_chat", None),
        ("legacy_side_chat", None),
        ("archived", None),
        ("active_child", None),
        ("waiting_child", None),
        ("persisted_running_child", None),
        ("persisted_waiting_child", None),
        ("background", None),
        ("waiting", None),
        ("goal", None),
        ("runner_count", None),
        ("elicitation", None),
        ("blocked", None),
        ("timer", None),
        ("near_reminder", None),
        ("far_reminder", "needs_reply"),
        ("paused_timer", "needs_reply"),
        ("automation", "needs_reply"),
        ("unrelated_timer", "needs_reply"),
    ],
)
def test_reply_state_suppression(db_uri: str, case: str, expected: str | None) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.initialize(
        RESERVED_USER_LOCAL, {"version": 1, "settings": {"task_board": {"replyTier": True}}}
    )
    scheduled_store = Mock(spec=ScheduledTaskStore)
    scheduled_store.list_session_wakes.return_value = []
    session_live_state.configure(store, scheduled_store, user_preferences_store=preferences)
    try:
        parent = store.create_conversation()
        conv = store.create_conversation(
            parent_conversation_id=parent.id if case == "child" else None,
            side_chat_parent_id=parent.id if case == "side_chat" else None,
            labels={"omnigent.side_chat": "1"} if case == "legacy_side_chat" else None,
        )
        _append_reply(store, conv.id, "turn")
        store.set_session_live_status(conv.id, "waiting" if case == "waiting" else "idle")
        if case == "archived":
            store.update_conversation(conv.id, archived=True)
        if case in ("active_child", "waiting_child"):
            child = store.create_conversation(parent_conversation_id=conv.id)
            session_live_state.record_child_status(
                child.id, conv.id, "waiting" if case == "waiting_child" else "running", handoffs=0
            )
        if case in ("persisted_running_child", "persisted_waiting_child"):
            child = store.create_conversation(parent_conversation_id=conv.id, kind="sub_agent")
            replica_store = SqlAlchemyConversationStore(db_uri)
            replica_store.set_session_live_status(
                child.id, "waiting" if case == "persisted_waiting_child" else "running"
            )
            assert not session_live_state.has_active_child(conv.id)
        if case == "background":
            store.set_background_work_running(conv.id, True)
        if case == "goal":
            store.set_labels(conv.id, {"omnigent.goal_state": "active"})
        if case == "elicitation":
            store.set_pending_elicitation_count(conv.id, 1)
        if case == "blocked":
            store.set_blocked_on(conv.id, "permission")
        if case in (
            "timer",
            "near_reminder",
            "far_reminder",
            "paused_timer",
            "automation",
            "unrelated_timer",
        ):
            kind = "reminder" if case.endswith("_reminder") else "timer"
            task = ScheduledTask(
                id="schedule",
                name="Wake",
                prompt="Continue",
                rrule="FREQ=DAILY",
                user_id=None,
                agent_id="agent",
                timezone="UTC",
                created_at=1,
                session_mode="continue",
                session_id=parent.id if case == "unrelated_timer" else conv.id,
                state="paused" if case == "paused_timer" else "active",
                kind="automation" if case == "automation" else kind,
                next_run_at=int(session_live_state.time.time())
                + 86400
                + (60 if case == "far_reminder" else 0),
            )
            scheduled_store.list_session_wakes.side_effect = (
                lambda session_id, *, reminder_due_by: (
                    [task]
                    if task.session_id == session_id
                    and task.state == "active"
                    and (
                        task.kind == "timer"
                        or (task.kind == "reminder" and task.next_run_at <= reminder_due_by)
                    )
                    else []
                )
            )
        future = session_live_state.persist_reply_state(
            conv.id,
            completed=True,
            response_id="turn",
            background_task_count=int(case == "runner_count"),
        )
        assert future is not None
        future.result(timeout=5)
        scheduled_store.list.assert_not_called()
        after = store.get_conversation(conv.id)
        assert after is not None
        assert after.labels.get(REPLY_STATE_LABEL) == expected
        assert after.labels.get(REPLY_STATE_TURN_LABEL) == ("turn" if expected else None)
    finally:
        session_live_state.configure(None)


@pytest.mark.parametrize("key", [*sorted(REPLY_STATE_KEYS), "OMNIGENT.RÉPLY_STATE "])
def test_client_cannot_seed_reply_state_labels(key: str) -> None:
    from omnigent.errors import OmnigentError

    with pytest.raises(OmnigentError, match="server-internal"):
        helpers._reject_server_reserved_label_seed({key: "needs_reply"}, at_creation=True)
    with pytest.raises(OmnigentError, match="server-internal"):
        helpers._reject_server_reserved_label_seed({key: "needs_reply"})


@pytest.mark.parametrize("completed", [False, True], ids=["clear", "complete"])
def test_older_turn_cannot_mutate_newer_generation(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, completed: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.initialize(
        RESERVED_USER_LOCAL, {"version": 1, "settings": {"task_board": {"replyTier": True}}}
    )
    conv = store.create_conversation()
    store.set_session_live_status(conv.id, "idle")
    session_live_state.configure(store, user_preferences_store=preferences)
    try:
        _append_reply(store, conv.id, "old-turn")
        _append_reply(store, conv.id, "delayed-start")
        _append_reply(store, conv.id, "new-turn")
        start = session_live_state.persist_reply_state(conv.id, response_id="old-turn")
        assert start is not None
        start.result(timeout=5)
        assert store.get_conversation_labels(conv.id, keys=(REPLY_STATE_GENERATION_LABEL,)) == {
            REPLY_STATE_GENERATION_LABEL: "position:0"
        }

        newer = {
            REPLY_STATE_LABEL: "done_for_review",
            REPLY_STATE_TURN_LABEL: "new-turn",
            REPLY_STATE_RESPONSE_LABEL: "new-turn",
            REPLY_STATE_GENERATION_LABEL: "position:2",
        }
        mutation = store.mutate_label_group
        replica = SqlAlchemyConversationStore(db_uri)

        def intercept(session_id, prefix, change):
            # A different replica commits after the stale worker's reads and
            # before its transaction can inspect the current generation.
            replica.set_labels(session_id, newer)
            return mutation(session_id, prefix, change)

        monkeypatch.setattr(store, "mutate_label_group", intercept)
        delayed = session_live_state.persist_reply_state(
            conv.id,
            completed=completed,
            response_id="old-turn" if completed else "delayed-start",
            output="Please reply.",
        )
        assert delayed is not None
        delayed.result(timeout=5)
        assert store.get_conversation_labels(conv.id, keys=tuple(newer)) == newer
    finally:
        session_live_state.configure(None)


def test_disabled_reply_tier_reads_only_its_namespace(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    conv = store.create_conversation()
    sessions = Mock(wraps=store.get_conversation)
    namespace_read = Mock(wraps=preferences.reply_tier_enabled)
    old_envelope_read = Mock(wraps=preferences.get)
    monkeypatch.setattr(store, "get_conversation", sessions)
    monkeypatch.setattr(preferences, "get", old_envelope_read)
    monkeypatch.setattr(preferences, "reply_tier_enabled", namespace_read)
    session_live_state.configure(store, user_preferences_store=preferences)
    try:
        assert session_live_state.persist_reply_state(conv.id, response_id="turn") is None
        namespace_read.assert_called_once_with(RESERVED_USER_LOCAL)
        old_envelope_read.assert_not_called()
        sessions.assert_not_called()
    finally:
        session_live_state.configure(None)
