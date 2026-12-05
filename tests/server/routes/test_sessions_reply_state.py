"""Reply-state classification and its server lifecycle contract."""

from __future__ import annotations

import asyncio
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
    REPLY_STATE_LABEL,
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
        ("**A.** Apply the patch\n**B.** Keep the current behavior", "needs_reply"),
        ("A、直接提交\nB、先跑测试", "needs_reply"),
        ("Option 1: apply the patch\nOption 2: defer the change", "needs_reply"),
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
        ("> Should I continue?\n\nThe log is attached.", "unknown"),
        ("```text\nPlease confirm?\n```\nPath: `/search?q=example`.", "unknown"),
        ("", "unknown"),
    ],
)
def test_reply_state_heuristics(message: str, expected: str) -> None:
    assert classify_reply_state(message) == expected


def _append_reply(store: SqlAlchemyConversationStore, session_id: str, turn: str) -> Conversation:
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=turn,
                data=MessageData(
                    role="assistant",
                    agent="test-agent",
                    content=[{"type": "output_text", "text": "要继续吗？"}],
                ),
            )
        ],
    )
    conv = store.get_conversation(session_id)
    assert conv is not None
    return conv


async def test_native_completion_lists_reply_state_and_start_clears_without_recency_bump(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    before = _append_reply(store, conv.id, "first-turn")
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: before.updated_at + 120,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=PERMISSION_TIERS_HEADERS,
    ) as client:

        async def post_status(status: str, turn: str, **data: object) -> None:
            response = await client.post(
                f"/v1/sessions/{conv.id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": status, "response_id": turn, **data},
                },
            )
            assert response.status_code == 202, response.text
            await asyncio.wrap_future(session_live_state.submit("test barrier", lambda: None))

        # The default completes without sampling the transcript.
        inspect_reply = Mock(wraps=helpers._latest_assistant_reply_from_store)
        monkeypatch.setattr(helpers, "_latest_assistant_reply_from_store", inspect_reply)
        await post_status("idle", "first-turn", turn_completed=True)
        assert not any(
            call.kwargs.get("latest_turn_only") for call in inspect_reply.call_args_list
        )
        disabled = store.get_conversation(conv.id)
        assert disabled is not None
        assert REPLY_STATE_LABEL not in disabled.labels

        preference_response = await client.patch(
            "/v1/me/preferences/task_board", json={"value": {"replyTier": True}}
        )
        assert preference_response.status_code == 200, preference_response.text
        await post_status("idle", "first-turn")
        assert not any(
            call.kwargs.get("latest_turn_only") for call in inspect_reply.call_args_list
        )
        await post_status("idle", "first-turn", turn_completed=True, turn_id="native-turn")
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

        await post_status("running", "second-turn")
        started = store.get_conversation(conv.id)
        assert started is not None
        assert REPLY_STATE_LABEL not in started.labels
        assert REPLY_STATE_TURN_LABEL not in started.labels
        assert started.updated_at == before.updated_at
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
    scheduled_store.list.return_value = []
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
            # Model the store's kinds filter so a recurring automation never participates.
            scheduled_store.list.side_effect = lambda *, kinds: (
                [task] if task.kind in kinds else []
            )
        future = session_live_state.persist_reply_state(
            conv.id,
            completed=True,
            response_id="turn",
            background_task_count=int(case == "runner_count"),
        )
        assert future is not None
        assert future.result(timeout=5)
        after = store.get_conversation(conv.id)
        assert after is not None
        assert after.labels.get(REPLY_STATE_LABEL) == expected
        assert after.labels.get(REPLY_STATE_TURN_LABEL) == ("turn" if expected else None)
    finally:
        session_live_state.configure(None)
