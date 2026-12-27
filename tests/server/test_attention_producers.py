"""Tests for attention hub producers (slice C2): ride-along, star, conditions, stall, merge."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from omnigent.child_checkin import FollowUp, encode_followup
from omnigent.db.db_models import SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.permission_tiers import (
    ResolvedPath,
    ToolKind,
    TrustedHostContext,
    adapt_tool_call,
)
from omnigent.permission_tiers.pi_light import plan_visible_tool_names
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.task_board_tools import execute_task_tool
from omnigent.runner.tool_dispatch import _execute_schedule
from omnigent.runtime import pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.attention import ride_along
from omnigent.server.attention.conditions import evaluate_item_conditions
from omnigent.server.attention.dispatcher import AttentionDispatcher
from omnigent.server.attention.hub import AttentionHub
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.attention.stall import (
    evaluate_done_unticked_for_items,
    evaluate_stalls_for_owner,
)
from omnigent.server.attention.star import (
    clear_archived_coordinators,
    enqueue_star_list,
    notify_star_change,
    resolve_star_target,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.auto_rotation import AUTO_ROTATION_STATE_PREFIX, record_auto_rotation_usage
from omnigent.server.routes._sessions.orchestration import (
    _dispatch_session_event_to_runner,
    _forward_event_to_runner,
    _persist_external_conversation_item,
    _persist_external_session_usage,
)
from omnigent.server.scheduled.schedule import timer_rule
from omnigent.server.schemas import SessionEventInput
from omnigent.server.task_board.models import parse_report
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    SIDE_CHAT_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    NewConversationItem,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.task_board_attention_store import AttentionStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.tools.builtins.schedule import SysScheduleTool, validate_schedule_arguments
from omnigent.tools.builtins.scheduled_tasks import SysReminderSetTool
from omnigent.tools.builtins.timer import SysTimerSetTool

_HOST_A = "aaaa0000000000000000000000000011"
_PROJ_1 = "cccc0000000000000000000000000011"


def _utc(hour: int, minute: int, second: int = 0, day: int = 10) -> float:
    return datetime(2026, 6, day, hour, minute, second, tzinfo=UTC).timestamp()


def _seed_host(uri: str, host_id: str, name: str = "host-a") -> None:
    engine = get_or_create_engine(uri)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_c2_seed_host")
    with maker("insert_host") as session:
        session.add(
            SqlHost(
                user_id=RESERVED_USER_LOCAL,
                name=name,
                host_id=host_id,
                status=encode_host_status("online"),
                created_at=1,
                updated_at=1,
            )
        )


def _build_app(
    uri: str,
    tmp_path: Path,
    *,
    server_config: dict[str, Any] | None = None,
) -> Any:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    cfg = {"attention_hub": True} if server_config is None else server_config
    return create_app(
        agent_store=SqlAlchemyAgentStore(uri),
        conversation_store=SqlAlchemyConversationStore(uri),
        file_store=SqlAlchemyFileStore(uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
        server_config=cfg,
    )


def _make_conv(
    store: SqlAlchemyConversationStore,
    cid: str,
    *,
    host_id: str | None = None,
    runner_id: str | None = None,
    parent_id: str | None = None,
    project_id: str | None = None,
    harness_override: str | None = None,
    labels: dict[str, str] | None = None,
    archived: bool = False,
) -> Conversation:
    conv = store.create_conversation(
        kind="sub_agent" if parent_id else "default",
        title=f"Session {cid[:8]}",
        conversation_id=cid,
        host_id=host_id,
        runner_id=runner_id,
        workspace="/opt/work/project" if host_id else None,
        parent_conversation_id=parent_id,
        project_id=project_id,
        harness_override=harness_override,
        labels=labels or {},
    )
    if archived:
        store.update_conversation(cid, archived=True)
        refreshed = store.get_conversation(cid)
        assert refreshed is not None
        return refreshed
    return conv


class _FakeRunnerClient:
    def __init__(
        self,
        *,
        status_code: int = 202,
        exc: Exception | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.exc = exc
        self.payload = payload if payload is not None else {"accepted": True}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def post(self, path: str, *, json: dict[str, Any], **_kwargs: Any) -> Any:
        self.calls.append((path, json))
        if self.exc is not None:
            raise self.exc
        return SimpleNamespace(
            status_code=self.status_code,
            text=str(self.payload),
            headers={},
            json=lambda: self.payload,
        )


def test_ride_along_eligibility_and_skip_list() -> None:
    plain = {"role": "user", "content": [{"type": "input_text", "text": "hello world"}]}
    assert ride_along.eligible("message", plain, {})
    assert not ride_along.eligible("session_message", plain, {})
    assert not ride_along.eligible("message", {**plain, "role": "assistant"}, {})
    assert not ride_along.eligible("message", {**plain, "peer_message_id": "pm-1"}, {})
    assert not ride_along.eligible("message", {**plain, "peer_delivery": {"attempt_id": "a"}}, {})
    assert not ride_along.eligible("message", {**plain, "is_meta": True}, {})
    assert not ride_along.eligible("message", {**plain, "_runtime_notice": True}, {})
    assert not ride_along.eligible("message", {**plain, "runtime_notice": True}, {})
    assert not ride_along.eligible("message", {**plain, "workflow_answer": True}, {})
    assert not ride_along.eligible("message", plain, {}, workflow_run_id="wf-1")
    assert not ride_along.eligible("message", plain, {SIDE_CHAT_LABEL_KEY: "true"})
    assert not ride_along.eligible(
        "message", plain, {"omnigent.codex_subagent_thread_id": "thread-1"}
    )
    for skipped_text in (
        "[System: attention 09:30]",
        "[System: shell] opened terminal",
        "[Peer message from session abc]",
        "/compact",
        "!ls -la",
        "   ",
    ):
        data = {"role": "user", "content": [{"type": "input_text", "text": skipped_text}]}
        assert not ride_along.eligible("message", data, {})


@pytest.mark.asyncio
async def test_sdk_ride_along_trailing_block_persistence_and_lease_rollback(
    db_uri: str,
) -> None:
    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)
    sid = "11111111111111111111111111111101"
    conv = _make_conv(conv_store, sid, harness_override="claude-sdk")

    # Enqueue one ride-along and one expired (>24h) ride-along.
    now = time.time()
    d_fresh = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-1: Ship C2",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
        now=now,
    )
    d_old = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "reminder",
        "stale ride-along",
        mode="ride_along",
        dedupe_key="stale-ride",
        now=now - 25 * 3600,
    )

    # 1. Peer message skips ride-along; delivery remains pending.
    peer_runner = _FakeRunnerClient()
    peer_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "[Peer message from s2]\nhello"}],
            "peer_delivery": {"attempt_id": "att-1"},
        },
    )
    await _forward_event_to_runner(
        sid, conv, peer_body, conv_store, peer_runner, attention_hub=hub
    )
    assert "[System: attention context]" not in json.dumps(peer_runner.calls[-1][1])
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_fresh.id).state == "pending"  # type: ignore[union-attr]

    # 2. Failed forward releases ride-along back to pending without incrementing attempts.
    fail_runner = _FakeRunnerClient(exc=httpx.ConnectError("runner down"))
    user_body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "please continue"}]},
    )
    with pytest.raises(OmnigentError):
        await _forward_event_to_runner(
            sid, conv, user_body, conv_store, fail_runner, attention_hub=hub
        )
    after_fail = hub.get_delivery(RESERVED_USER_LOCAL, d_fresh.id)
    assert after_fail is not None and after_fail.state == "pending" and after_fail.attempts == 0

    # 3. Successful forward attaches ONE trailing block to runner_body only; stored item clean.
    ok_runner = _FakeRunnerClient()
    user_body2 = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "next step"}]},
    )
    item_id = await _forward_event_to_runner(
        sid, conv, user_body2, conv_store, ok_runner, attention_hub=hub
    )
    sent_content = ok_runner.calls[-1][1]["content"]
    assert len(sent_content) == 2
    assert sent_content[0] == {"type": "input_text", "text": "next step"}
    assert sent_content[1]["type"] == "input_text"
    assert sent_content[1]["text"].startswith("[System: attention context]\n")
    assert "native/n-1: Ship C2" in sent_content[1]["text"]
    assert "stale ride-along" not in sent_content[1]["text"]

    # Original request body and persisted conversation item are unchanged.
    assert user_body2.data["content"] == [{"type": "input_text", "text": "next step"}]
    stored = conv_store.get_item(sid, item_id)
    assert stored is not None
    assert stored.data.content == [{"type": "input_text", "text": "next step"}]  # type: ignore[union-attr]
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_fresh.id).state == "delivered"  # type: ignore[union-attr]
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_old.id).state == "pending"  # type: ignore[union-attr]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "agent_name", "enabled"),
    [
        ("claude-native", "claude-native-ui", True),
        ("codex-native", "codex-native-ui", True),
        ("antigravity-native", "antigravity-native-ui", False),
    ],
)
async def test_native_ride_along_round_trip_and_allow_list(
    db_uri: str, harness: str, agent_name: str, enabled: bool
) -> None:
    pending_inputs.reset_for_tests()
    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)
    sid = uuid.uuid4().hex
    conv = _make_conv(conv_store, sid, harness_override=harness)
    deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-9: Keep going",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
    )
    stable_id = uuid.uuid4().hex
    original_content = [{"type": "input_text", "text": "run the checks"}]
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": list(original_content), "stable_id": stable_id},
    )
    runner = _FakeRunnerClient(status_code=202, payload={"accepted": True})
    try:
        result = await _dispatch_session_event_to_runner(
            sid,
            conv,
            body,
            conv_store,
            runner,
            agent_name=agent_name,
            file_store=None,
            artifact_store=None,
            created_by="user:alice",
            native_terminal_ready=True,
            attention_hub=hub,
        )
        assert result.pending_id is not None
        forwarded_content = runner.calls[-1][1]["content"]
        if enabled:
            assert len(forwarded_content) == 2
            assert forwarded_content[0]["text"].startswith("[System: attention context]\n")
            assert "native/n-9: Keep going" in forwarded_content[0]["text"]
            assert forwarded_content[1] == original_content[0]
            assert hub.get_delivery(RESERVED_USER_LOCAL, deliv.id).state == "delivered"  # type: ignore[union-attr]
            # Mirror echo arrives with prefix + user text; restoration recovers original bubble,
            # created_by, and stable_id.
            mirrored_text = "\n".join(block["text"] for block in forwarded_content)
            mirror_body = SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": mirrored_text}],
                    },
                    "response_id": f"native:{harness}:1",
                },
            )
            item_id, _ = await _persist_external_conversation_item(
                sid, conv, mirror_body, conv_store
            )
            assert item_id is not None
            persisted = conv_store.get_item(sid, item_id)
            assert persisted is not None
            assert persisted.data.content == original_content  # type: ignore[union-attr]
            assert persisted.created_by == "user:alice"
            assert persisted.id == stable_id
            assert not pending_inputs.has_pending(sid)
        else:
            # Unenabled harness (antigravity-native): ride-along waits and text is untouched.
            assert forwarded_content == original_content
            assert hub.get_delivery(RESERVED_USER_LOCAL, deliv.id).state == "pending"  # type: ignore[union-attr]
    finally:
        pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_native_failed_forward_releases_ride_along(db_uri: str) -> None:
    pending_inputs.reset_for_tests()
    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)
    sid = uuid.uuid4().hex
    conv = _make_conv(conv_store, sid, harness_override="codex-native")
    deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-2: Retry me",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
    )
    runner = _FakeRunnerClient(exc=httpx.ConnectError("tmux unreachable"))
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    )
    try:
        with pytest.raises(HTTPException):
            await _dispatch_session_event_to_runner(
                sid,
                conv,
                body,
                conv_store,
                runner,
                agent_name="codex-native-ui",
                file_store=None,
                artifact_store=None,
                native_terminal_ready=True,
                attention_hub=hub,
            )
        assert hub.get_delivery(RESERVED_USER_LOCAL, deliv.id).state == "pending"  # type: ignore[union-attr]
        assert not pending_inputs.has_pending(sid)
    finally:
        pending_inputs.reset_for_tests()


def test_star_routing_notices_coordinator_clear_and_session_archived_hook(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders

    proj = proj_store.create(name="Alpha", project_id=_PROJ_1, user_id=None)
    coord1 = "22222222222222222222222222222201"
    coord2 = "22222222222222222222222222222202"
    worker = "22222222222222222222222222222203"
    watcher = "22222222222222222222222222222204"
    _make_conv(conv_store, coord1, project_id=proj.id)
    _make_conv(conv_store, coord2, project_id=proj.id)
    _make_conv(conv_store, worker, project_id=proj.id)
    _make_conv(conv_store, watcher, project_id=proj.id)

    # Create native task with worker in workedBy, and set coord1 as coordinator.
    created = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{worker}",
        {"title": "Design C2", "group": {"id": proj.id, "name": proj.name}},
    )
    ref = f"native/{created['uid']}"

    client = TestClient(app)
    resp = client.post(
        f"/v1/projects/{proj.id}/attention/coordinator",
        json={"action": "claim", "session_id": coord1},
    )
    assert resp.status_code == 200
    assert (
        resolve_star_target(
            RESERVED_USER_LOCAL,
            ref,
            task_board_store=board,
            project_store=proj_store,
            conversation_store=conv_store,
        )
        == coord1
    )

    # Rotate coord1 -> coord2, then archive coord1: coordinator stays (chain ends in live coord2).
    conv_store.set_labels(coord1, {SUCCEEDED_BY_LABEL_KEY: coord2})
    # Also register a session_archived condition on coord1 targeting watcher.
    arch_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{watcher}",
        text="coord1 archived",
        when={"condition": {"kind": "session_archived", "session": coord1}},
    )
    conv_store.update_conversation(coord1, archived=True)
    # session_archived fired and deactivated the reminder!
    assert reminders.get(RESERVED_USER_LOCAL, arch_rem.id).active is False  # type: ignore[union-attr]
    watcher_deliveries = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{watcher}")
    assert any(
        d.kind == "condition" and "coord1 archived" in d.text and d.ref is None
        for d in watcher_deliveries
    )
    # Coordinator resolves to successor coord2 and was NOT cleared!
    assert (
        resolve_star_target(
            RESERVED_USER_LOCAL,
            ref,
            task_board_store=board,
            project_store=proj_store,
            conversation_store=conv_store,
        )
        == coord2
    )

    # Star via REST -> enqueues wake notice to coord2.
    star_resp = client.patch(
        "/v1/me/tasks/attention/item",
        params={"ref": ref},
        json={"star": 1, "reason": "top priority"},
    )
    assert star_resp.status_code == 200
    coord2_deliveries = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{coord2}")
    assert len(coord2_deliveries) == 1
    assert coord2_deliveries[0].kind == "star"
    assert "★+1" in coord2_deliveries[0].text
    assert "Design C2" in coord2_deliveries[0].text

    # Re-sending identical star value produces no duplicate wake.
    assert (
        client.patch(
            "/v1/me/tasks/attention/item", params={"ref": ref}, json={"star": 1}
        ).status_code
        == 200
    )
    assert len(hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{coord2}")) == 1

    # Archive coord2 (no successor): coordinator_session_id MUST be cleared on project!
    conv_store.update_conversation(coord2, archived=True)
    refreshed_proj = proj_store.get(proj.id, user_id=None)
    assert refreshed_proj is not None
    assert (
        refreshed_proj.config.get("orchestration", {})
        .get("attention", {})
        .get("coordinator_session_id")
        is None
    )
    # Star target now falls through to newest live workedBy session (worker).
    assert (
        resolve_star_target(
            RESERVED_USER_LOCAL,
            ref,
            task_board_store=board,
            project_store=proj_store,
            conversation_store=conv_store,
        )
        == worker
    )
    # Archiving worker leaves no live target (board only).
    conv_store.update_conversation(worker, archived=True)
    assert (
        notify_star_change(
            RESERVED_USER_LOCAL,
            "user:local",
            ref,
            0,
            "ev-none",
            hub=hub,
            task_board_store=board,
            project_store=proj_store,
            conversation_store=conv_store,
        )
        is None
    )
    # Direct helper call is idempotent on already-cleared projects.
    assert (
        clear_archived_coordinators(
            [coord2], conversation_store=conv_store, project_store=proj_store
        )
        == []
    )


@pytest.mark.asyncio
async def test_star_list_on_session_create_compaction_and_token_drop(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub

    proj = proj_store.create(name="Beta", project_id=_PROJ_1, user_id=None)
    t_plus = board.native_create(
        RESERVED_USER_LOCAL,
        "user:local",
        {"title": "Priority Alpha", "group": {"id": proj.id, "name": proj.name}},
    )
    t_minus = board.native_create(
        RESERVED_USER_LOCAL,
        "user:local",
        {"title": "Low Priority Beta", "group": {"id": proj.id, "name": proj.name}},
    )
    att.set(RESERVED_USER_LOCAL, "user:local", f"native/{t_plus['uid']}", star=1)
    att.set(RESERVED_USER_LOCAL, "user:local", f"native/{t_minus['uid']}", star=-1)

    # 1. Root session vs child session star list.
    root_sid = "33333333333333333333333333333301"
    child_sid = "33333333333333333333333333333302"
    root_conv = _make_conv(conv_store, root_sid, project_id=proj.id)
    child_conv = _make_conv(conv_store, child_sid, project_id=proj.id, parent_id=root_sid)
    assert (
        enqueue_star_list(
            child_conv, hub=hub, task_board_store=board, conversation_store=conv_store
        )
        is None
    )
    created_deliv = enqueue_star_list(
        root_conv, hub=hub, task_board_store=board, conversation_store=conv_store
    )
    assert created_deliv is not None
    assert created_deliv.mode == "ride_along" and created_deliv.kind == "star_list"
    assert f"native/{t_plus['uid']}" in created_deliv.text
    assert "do not dispatch unless asked" in created_deliv.text.lower()
    assert f"native/{t_minus['uid']}" in created_deliv.text

    # 2. HTTP POST /v1/sessions root create enqueues star_list; child create does not.
    client = TestClient(app)
    agent = app.state.agent_store.create(
        "66666666666666666666666666666601", "helper", "/opt/work/agent"
    )
    create_root = client.post(
        "/v1/sessions",
        json={"agent_id": agent.id, "project_id": proj.id, "title": "Root Create"},
    )
    assert create_root.status_code == 201
    created_root_sid = create_root.json()["id"]
    root_create_star = hub.list_deliveries(
        RESERVED_USER_LOCAL,
        target=f"session:{created_root_sid}",
        states={"pending"},
        mode="ride_along",
    )
    assert len(root_create_star) == 1 and root_create_star[0].kind == "star_list"
    assert f"native/{t_plus['uid']}" in root_create_star[0].text

    create_child = client.post(
        "/v1/sessions",
        json={
            "agent_id": agent.id,
            "project_id": proj.id,
            "parent_session_id": created_root_sid,
            "title": "Child Create",
        },
    )
    assert create_child.status_code == 201
    assert (
        hub.list_deliveries(
            RESERVED_USER_LOCAL,
            target=f"session:{create_child.json()['id']}",
            states={"pending"},
            mode="ride_along",
        )
        == []
    )

    # 3. Compaction intake route: first post enqueues star_list; deduplicated retry is a no-op.
    # Mark existing pending star_list delivered first so we can observe a new one on compaction.
    claimed = hub.claim_ride_along(root_sid, "test")
    assert claimed and claimed[0].lease_token
    hub.finalize([claimed[0].id], claimed[0].lease_token, True)

    comp_payload = {
        "type": "compaction",
        "data": {
            "summary": "compacted",
            "last_item_id": "item-1",
            "token_count": 400,
            "source_id": "cmp-1",
        },
    }
    comp_resp1 = client.post(f"/v1/sessions/{root_sid}/events", json=comp_payload)
    assert comp_resp1.status_code == 202
    assert comp_resp1.json()["replayed"] is False
    pending_after_1 = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{root_sid}", states={"pending"}, mode="ride_along"
    )
    assert len(pending_after_1) == 1
    assert pending_after_1[0].kind == "star_list"

    # Consume it, then replay exact same source_id -> deduplicated -> MUST NOT enqueue another!
    claimed2 = hub.claim_ride_along(root_sid, "test")
    assert claimed2 and claimed2[0].lease_token
    hub.finalize([claimed2[0].id], claimed2[0].lease_token, True)
    comp_resp2 = client.post(f"/v1/sessions/{root_sid}/events", json=comp_payload)
    assert comp_resp2.status_code == 202
    assert comp_resp2.json()["replayed"] is True
    assert (
        hub.list_deliveries(
            RESERVED_USER_LOCAL,
            target=f"session:{root_sid}",
            states={"pending"},
            mode="ride_along",
        )
        == []
    )

    # 3. Token-drop inference with auto-rotation DISABLED (antigravity-native, ag-acp, pi).
    for idx, harness in enumerate(("antigravity-native", "ag-acp", "pi"), start=10):
        sid = f"333333333333333333333333333333{idx:02d}"
        conv = _make_conv(conv_store, sid, project_id=proj.id, harness_override=harness)
        conv_store.set_labels(
            sid,
            {
                "omnigent.auto_rotation": "off",
                "omnigent.last_context_window": "200000",
            },
        )
        for tokens in (180000, 50000):
            await _persist_external_session_usage(
                sid,
                SessionEventInput(type="external_session_usage", data={"context_tokens": tokens}),
                conv_store,
                auto_rotation_app_state=app.state,
            )
        # Auto-rotation labels stay untouched when auto_rotation is off!
        labels = conv_store.get_conversation(sid).labels  # type: ignore[union-attr]
        assert not any(k.startswith(AUTO_ROTATION_STATE_PREFIX) for k in labels)
        pending_star = hub.list_deliveries(
            RESERVED_USER_LOCAL, target=f"session:{sid}", states={"pending"}, mode="ride_along"
        )
        assert len(pending_star) == 1 and pending_star[0].kind == "star_list"
        assert conv.id == sid

    # 4. Pi round compaction stats trigger star_list once after commit.
    pi_sid = "33333333333333333333333333333320"
    _make_conv(conv_store, pi_sid, project_id=proj.id, harness_override="pi")
    conv_store.set_labels(pi_sid, {"omnigent.auto_rotation": "off"})
    conv_store.append(
        pi_sid,
        [
            NewConversationItem(
                type="compaction",
                response_id="cmp_pi_1",
                data={"summary": "pi", "last_item_id": "item-0", "token_count": 300},
            )
        ],
    )
    enqueued_calls: list[str] = []
    record_auto_rotation_usage(
        pi_sid,
        {"context_tokens": 20000},
        conv_store,
        on_compaction=lambda c: enqueued_calls.append(c.id),
    )
    assert enqueued_calls == [pi_sid]
    # Second usage reading without a new compaction does not re-trigger.
    record_auto_rotation_usage(
        pi_sid,
        {"context_tokens": 25000},
        conv_store,
        on_compaction=lambda c: enqueued_calls.append(c.id),
    )
    assert enqueued_calls == [pi_sid]


@pytest.mark.asyncio
async def test_conditions_stalls_and_done_unticked(db_uri: str, tmp_path: Path) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders
    inbox: SqlAlchemyInboxItemStore = app.state.inbox_item_store

    _seed_host(db_uri, _HOST_A, "host-a")
    proj = proj_store.create(
        name="Gamma",
        project_id=_PROJ_1,
        user_id=None,
        config={
            "orchestration": {
                "attention": {
                    "stall_after_minutes": 60,
                    "max_nudges": 2,
                    "close_gate": "off",
                    "done_unticked_nudge": True,
                }
            }
        },
    )
    sid = "44444444444444444444444444444401"
    _make_conv(conv_store, sid, host_id=_HOST_A, project_id=proj.id)
    conv_store.set_session_live_status(sid, "idle")

    task = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        {
            "title": "Build evaluators",
            "group": {"id": proj.id, "name": proj.name},
            "owner": f"session:{sid}",
        },
    )
    ref = f"native/{task['uid']}"

    # Conditions: item_progress, checklist_complete, item_closed, session_idle, interval condition.
    rem_prog = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="now in-process",
        when={"condition": {"kind": "item_progress", "ref": ref, "state": "in-process"}},
    )
    rem_check = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="checklist done",
        when={"condition": {"kind": "checklist_complete", "ref": ref}},
    )
    rem_closed = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="item closed",
        when={"condition": {"kind": "item_closed", "ref": ref}},
    )
    # Interval-polled condition should NOT fire on event writes!
    t0 = _utc(9, 0)
    rem_interval = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="polled closed",
        when={"condition": {"kind": "item_closed", "ref": ref}, "every_minutes": 30},
        now=t0,
    )

    client = TestClient(app)
    # 1. Patch progress -> in-process fires item_progress.
    assert (
        client.patch(
            "/v1/me/tasks/native",
            params={"uid": task["uid"]},
            json={"progress": "in-process"},
        ).status_code
        == 200
    )
    assert reminders.get(RESERVED_USER_LOCAL, rem_prog.id).active is False  # type: ignore[union-attr]
    assert reminders.get(RESERVED_USER_LOCAL, rem_interval.id).active is True  # type: ignore[union-attr]

    # 2. Add 2 checklist lines, tick 1 (not complete), tick 2 -> checklist_complete fires.
    r_add1 = client.post(
        "/v1/me/tasks/attention/checklist", params={"ref": ref}, json={"text": "A"}
    )
    r_add2 = client.post(
        "/v1/me/tasks/attention/checklist", params={"ref": ref}, json={"text": "B"}
    )
    line1 = r_add1.json()["checklist"][0]["id"]
    line2 = r_add2.json()["checklist"][1]["id"]
    client.patch(
        "/v1/me/tasks/attention/checklist",
        params={"ref": ref, "line": line1},
        json={"done": True, "evidence": "ok"},
    )
    assert reminders.get(RESERVED_USER_LOCAL, rem_check.id).active is True  # type: ignore[union-attr]
    client.patch(
        "/v1/me/tasks/attention/checklist",
        params={"ref": ref, "line": line2},
        json={"done": True, "evidence": "ok"},
    )
    assert reminders.get(RESERVED_USER_LOCAL, rem_check.id).active is False  # type: ignore[union-attr]

    # 3. Stall nudges: 1 at 60m, 2 at 120m, stop after max_nudges=2; -1 item never nudged.
    base_now = time.time()
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 30 * 60,
        )
        == 0
    )
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 65 * 60,
        )
        == 1
    )
    # Still < 2*interval -> no second nudge yet.
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 100 * 60,
        )
        == 0
    )
    # At >= 2*interval -> nudge 2 fires.
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 125 * 60,
        )
        == 1
    )
    # At 3*interval -> stopped (max_nudges=2), item stays open (nothing auto-closes).
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 200 * 60,
        )
        == 0
    )
    assert board.get_item(RESERVED_USER_LOCAL, "native", task["uid"])["progress"] == "in-process"  # type: ignore[index]

    # Starred -1 item is never nudged.
    neg_task = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        {
            "title": "Low prio",
            "group": {"id": proj.id, "name": proj.name},
            "owner": f"session:{sid}",
        },
    )
    att.set(RESERVED_USER_LOCAL, "user:local", f"native/{neg_task['uid']}", star=-1)
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 500 * 60,
        )
        == 0
    )

    # 4. Untick line2 and close under close_gate=off with no reason -> done_unticked + item_closed.
    client.patch(
        "/v1/me/tasks/attention/checklist",
        params={"ref": ref, "line": line2},
        json={"done": False},
    )
    close_resp = client.post(
        "/v1/me/tasks/native/close",
        params={"uid": task["uid"]},
        json={"disposition": "done"},
    )
    assert close_resp.status_code == 200
    assert reminders.get(RESERVED_USER_LOCAL, rem_closed.id).active is False  # type: ignore[union-attr]
    # Interval-polled condition STILL active until dispatcher tick reaches t0 + 30m.
    assert reminders.get(RESERVED_USER_LOCAL, rem_interval.id).active is True  # type: ignore[union-attr]
    deliveries = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
    done_unticked = [d for d in deliveries if d.kind == "done_unticked" and d.ref == ref]
    assert len(done_unticked) == 1
    # Re-evaluating produces no second wake.
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [close_resp.json()],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
        )
        == 0
    )

    # 5. External source item closed with unticked checklist triggers done_unticked via PUT.
    ext_report = parse_report(
        json.dumps(
            {
                "@type": "Group",
                "uid": "ext-group",
                "updated": "2026-06-10T09:00:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": "ext-1",
                        "title": "External task",
                        "progress": "in-process",
                        "updated": "2026-06-10T09:00:00Z",
                        "omnigent.ai:workedBy": [
                            {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                        ],
                    }
                ],
            }
        ).encode(),
        "application/json",
        board.limits,
    )
    board.write(RESERVED_USER_LOCAL, "ext-src", ext_report)
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "ext-src/ext-1", "verify")
    put_resp = client.put(
        "/v1/me/tasks/sources/ext-src",
        content=json.dumps(
            {
                "@type": "Group",
                "uid": "ext-group",
                "updated": "2026-06-10T09:05:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": "ext-1",
                        "title": "External task",
                        "progress": "completed",
                        "updated": "2026-06-10T09:05:00Z",
                        "omnigent.ai:workedBy": [
                            {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                        ],
                    }
                ],
            }
        ),
        headers={"content-type": "application/json"},
    )
    assert put_resp.status_code == 200
    assert app.state.task_board_report_evaluator.wait_idle(timeout=5.0)
    ext_du = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref == "ext-src/ext-1"
    ]
    assert len(ext_du) == 1

    # 6. Dispatcher tick evaluates session_idle (persisted live_status) and interval conditions.
    rem_idle = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="session idle 20m",
        when={"condition": {"kind": "session_idle", "session": sid, "minutes": 20}},
    )
    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=None,
        task_board_store=board,
        project_store=proj_store,
        true_state=AsyncMock(return_value=("busy", True)),
        post_event=AsyncMock(return_value={"forwarded": True}),
    )
    # While live_status == running, session_idle does not fire even far in the future.
    conv_store.set_session_live_status(sid, "running")
    await dispatcher.tick(now=time.time() + 3600)
    assert reminders.get(RESERVED_USER_LOCAL, rem_idle.id).active is True  # type: ignore[union-attr]
    # Interval condition fired on tick!
    assert reminders.get(RESERVED_USER_LOCAL, rem_interval.id).active is False  # type: ignore[union-attr]

    # When persisted live_status == idle, session_idle fires and deactivates.
    conv_store.set_session_live_status(sid, "idle")
    await dispatcher.tick(now=time.time() + 3600)
    assert reminders.get(RESERVED_USER_LOCAL, rem_idle.id).active is False  # type: ignore[union-attr]
    # Direct item condition helper smoke check.
    assert (
        evaluate_item_conditions(
            RESERVED_USER_LOCAL,
            [ref],
            reminders=reminders,
            task_board_store=board,
            attention_store=att,
            conversation_store=conv_store,
        )
        == 0
    )


@pytest.mark.asyncio
async def test_suggest_merge_root_only_tool_dispatch_and_descriptions(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    task_store: SqlAlchemyScheduledTaskStore = app.state.scheduled_task_store
    reminders: ReminderStore = app.state.attention_reminders

    root_sid = "55555555555555555555555555555501"
    child_sid = "55555555555555555555555555555502"
    _seed_host(db_uri, _HOST_A, "host-a")
    _make_conv(
        conv_store,
        root_sid,
        host_id=_HOST_A,
        runner_id="runner-1",
        labels={
            "omnigent.checkin.fu.fu1": encode_followup(
                FollowUp("fu1", int(_utc(10, 20)), "check child")
            )
        },
    )
    _make_conv(conv_store, child_sid, host_id=_HOST_A, runner_id="runner-1", parent_id=root_sid)
    agent = app.state.agent_store.create(
        "66666666666666666666666666666602", "helper", "/opt/work/agent"
    )

    # Seed one legacy reminder, one one-shot timer, and one automation on root_sid.
    # Compute future fire times aligned to the next day at 10:15 / 10:20 / 10:25 UTC.
    now_dt = datetime.now(UTC)
    target_day = (
        datetime(now_dt.year, now_dt.month, now_dt.day, 10, 0, tzinfo=UTC).timestamp() + 86400
    )
    t_1020 = target_day + 20 * 60

    rem_task = task_store.create(
        scheduled_task_id="77777777777777777777777777777701",
        name="Reminder: check CI",
        prompt="check CI",
        rrule="FREQ=DAILY;BYHOUR=10;BYMINUTE=20;COUNT=1",
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=root_sid,
        host_id=_HOST_A,
        first_run_at=None,
        kind="reminder",
    )
    rem_fire = float(rem_task.next_run_at or t_1020)
    timer_task = task_store.create(
        scheduled_task_id="77777777777777777777777777777702",
        name="Timer: check deploy",
        prompt="[System: timer 77777777777777777777777777777702 fired]\nnote: 'check deploy'",
        rrule=timer_rule(1800, repeat=False),
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=root_sid,
        host_id=_HOST_A,
        first_run_at=int(rem_fire + 5 * 60),
        schedule_anchor=int(rem_fire + 5 * 60) - 1800,
        kind="timer",
    )
    auto_task = task_store.create(
        scheduled_task_id="77777777777777777777777777777703",
        name="Nightly sweep",
        prompt="run nightly",
        rrule="FREQ=DAILY;BYHOUR=10;BYMINUTE=25",
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=root_sid,
        host_id=_HOST_A,
        first_run_at=None,
        kind="automation",
    )

    client = TestClient(app, client=("127.0.0.1", 50000))

    # 1. Creating a reminder 5m away returns legacy-rem-1 and legacy-timer-1 in merge_suggestions.
    from omnigent.server.attention.hub import window_slot

    add_resp = client.post(
        "/v1/me/schedule/reminders",
        json={
            "target": f"session:{root_sid}",
            "text": "check status",
            "when": {"at": rem_fire - 5 * 60},
        },
    )
    assert add_resp.status_code == 200
    suggested_ids = {item["id"] for item in add_resp.json()["merge_suggestions"]}
    assert {rem_task.id, timer_task.id} <= suggested_ids
    assert auto_task.id not in suggested_ids

    # 2. POST /v1/me/schedule/suggest returns merge_suggestions + non_mergeable items.
    sug_resp = client.post("/v1/me/schedule/suggest", json={"target": f"session:{root_sid}"})
    assert sug_resp.status_code == 200
    sug_body = sug_resp.json()
    assert {item["id"] for item in sug_body["merge_suggestions"]} == {rem_task.id, timer_task.id}
    non_mergeable_ids = {item["id"] for item in sug_body["non_mergeable"]}
    assert auto_task.id in non_mergeable_ids
    assert "fu1" in non_mergeable_ids

    # 3. Child session is refused on POST /v1/me/schedule/merge (403, root-only).
    child_merge = client.post(
        "/v1/me/schedule/merge",
        json={"ids": [rem_task.id]},
        headers={ORCHESTRATION_SOURCE_HEADER: child_sid},
    )
    assert child_merge.status_code == 403
    assert "root" in json.dumps(child_merge.json()).lower()

    # 4. Root confirms merge: converts reminder + timer aligned to 30m window, skips automation/fu.
    merge_resp = client.post(
        "/v1/me/schedule/merge",
        json={"ids": [rem_task.id, timer_task.id, auto_task.id, "fu1"]},
        headers={ORCHESTRATION_SOURCE_HEADER: root_sid},
    )
    assert merge_resp.status_code == 200, merge_resp.text
    merge_body = merge_resp.json()
    merged_by_tid = {m["scheduled_task_id"]: m["reminder"] for m in merge_body["merged"]}
    assert set(merged_by_tid) == {rem_task.id, timer_task.id}
    assert merged_by_tid[rem_task.id]["next_due_at"] == window_slot(rem_fire, 30)
    assert merged_by_tid[timer_task.id]["next_due_at"] == window_slot(rem_fire + 5 * 60, 30)
    skipped_ids = {s["id"] for s in merge_body["skipped"]}
    assert {auto_task.id, "fu1"} <= skipped_ids
    # Original reminder and timer rows deleted; automation untouched.
    assert task_store.get(rem_task.id) is None
    assert task_store.get(timer_task.id) is None
    assert task_store.get(auto_task.id) is not None
    # Attention reminders exist for the converted items.
    all_rems = reminders.list(RESERVED_USER_LOCAL, target=f"session:{root_sid}")
    assert len(all_rems) == 3  # 1 created + 2 merged
    # History query includes delivered merges + window_minutes; default omits delivered.
    default_sched = client.get(f"/v1/me/schedule?target=session:{root_sid}")
    assert default_sched.status_code == 200
    assert default_sched.json()["window_minutes"] == 30
    assert not any(d["kind"] == "merge" for d in default_sched.json()["deliveries"])
    hist_sched = client.get(f"/v1/me/schedule?target=session:{root_sid}&include_history=true")
    assert hist_sched.status_code == 200
    assert hist_sched.json()["has_more_history"] is False
    merge_delivs = [d for d in hist_sched.json()["deliveries"] if d["kind"] == "merge"]
    assert len(merge_delivs) == 2
    assert all(d["state"] == "delivered" and d["batch_id"] is None for d in merge_delivs)
    # Pausing a reminder hides it from default schedule but keeps it visible with include_inactive.
    paused_id = all_rems[0].id
    pause_resp = client.patch(
        f"/v1/me/schedule/reminders?id={paused_id}",
        json={"active": False},
    )
    assert pause_resp.status_code == 200
    active_only = client.get(f"/v1/me/schedule?target=session:{root_sid}").json()["reminders"]
    assert all(r["id"] != paused_id for r in active_only)
    with_paused = client.get(
        f"/v1/me/schedule?target=session:{root_sid}&include_inactive=true"
    ).json()["reminders"]
    assert any(r["id"] == paused_id and r["active"] is False for r in with_paused)

    # 5. Tool validation, permission tiers, runner dispatch, and two description lines.
    assert (
        validate_schedule_arguments({"action": "suggest", "target": f"session:{root_sid}"})
        == "suggest"
    )
    assert validate_schedule_arguments({"action": "merge", "ids": ["a", "b"]}) == "merge"
    with pytest.raises(ValueError, match="ids"):
        validate_schedule_arguments({"action": "merge"})
    schema = SysScheduleTool().get_schema()
    assert "suggest" in schema["function"]["parameters"]["properties"]["action"]["enum"]
    assert "merge" in schema["function"]["parameters"]["properties"]["action"]["enum"]

    ctx = TrustedHostContext(
        host_id=_HOST_A,
        platform="linux",
        cwd="/opt/work/project",
        workspace="/opt/work/project",
        home="/opt/home",
        shell="sh",
        control_paths=("/opt/work/control",),
        resolver=lambda p: ResolvedPath(
            p, "directory" if p == "/opt/work/project" else "new-file"
        ),
    )
    assert adapt_tool_call("sys_schedule", {"action": "suggest"}, ctx).kind == ToolKind.READ
    assert (
        adapt_tool_call("sys_schedule", {"action": "merge", "ids": ["t1"]}, ctx).kind
        == ToolKind.OTHER
    )
    assert "sys_schedule" in plan_visible_tool_names(["sys_schedule"])

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as async_client:
        out = json.loads(
            await _execute_schedule(
                {"action": "suggest", "target": f"session:{root_sid}"},
                async_client,
                root_sid,
            )
        )
        assert "merge_suggestions" in out and "non_mergeable" in out

    assert "sys_schedule" in SysReminderSetTool.description()
    assert "30 minutes" in SysReminderSetTool.description()
    assert "sys_schedule" in SysTimerSetTool.description()
    assert "30 minutes" in SysTimerSetTool.description()


def test_long_ref_dedupe_keys_bounded_for_star_stall_and_done_unticked(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub

    proj = proj_store.create(
        name="LongRef",
        project_id=_PROJ_1,
        user_id=None,
        config={
            "orchestration": {
                "attention": {
                    "stall_after_minutes": 30,
                    "max_nudges": 2,
                    "done_unticked_nudge": True,
                }
            }
        },
    )
    sid = "88888888888888888888888888888801"
    _make_conv(conv_store, sid, project_id=proj.id)
    conv_store.set_session_live_status(sid, "idle")

    long_uid = "u" * 240  # source "ext-long/" (9) + 240 = 249 chars; with prefix/suffix > 255!
    long_ref = f"ext-long/{long_uid}"
    assert 245 < len(long_ref) <= 320

    report = parse_report(
        json.dumps(
            {
                "@type": "Group",
                "uid": "g-long",
                "updated": "2026-06-10T09:00:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": long_uid,
                        "title": "Long ref task",
                        "progress": "in-process",
                        "updated": "2026-06-10T09:00:00Z",
                        "omnigent.ai:owner": f"session:{sid}",
                        "omnigent.ai:workedBy": [
                            {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                        ],
                    }
                ],
            }
        ).encode(),
        "application/json",
        board.limits,
    )
    board.write(RESERVED_USER_LOCAL, "ext-long", report)
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", long_ref, "check long ref")

    # Star notice with long ref must succeed and keep full ref while dedupe_key <= 255.
    star_deliv = notify_star_change(
        RESERVED_USER_LOCAL,
        "user:local",
        long_ref,
        1,
        "event-id-long-0001",
        hub=hub,
        task_board_store=board,
        project_store=proj_store,
        conversation_store=conv_store,
    )
    assert star_deliv is not None
    assert star_deliv.ref == long_ref
    assert star_deliv.dedupe_key is not None and len(star_deliv.dedupe_key) <= 255

    # Stall nudge with long ref must succeed and keep full ref.
    base_now = time.time()
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 45 * 60,
        )
        == 1
    )

    # Done-unticked with long ref must succeed and keep full ref.
    completed_item = {
        "omnigent.ai:source": "ext-long",
        "uid": long_uid,
        "title": "Long ref task",
        "progress": "completed",
        "omnigent.ai:owner": f"session:{sid}",
    }
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [completed_item],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 50 * 60,
        )
        == 1
    )
    all_delivs = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
    assert {d.kind for d in all_delivs} == {"star", "stall", "done_unticked"}
    assert all(d.ref == long_ref for d in all_delivs)


@pytest.mark.asyncio
async def test_native_ambiguous_confirmation_and_lost_codex_reply_ride_along(
    db_uri: str,
) -> None:
    import asyncio

    from omnigent.server.routes._sessions.orchestration import (
        _NativeDeliveryUncertain,
        _NativeForwardReplyLost,
    )

    pending_inputs.reset_for_tests()
    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)

    # 1. Claude-native confirm_delivery=True + lost reply:
    #    raises _NativeDeliveryUncertain, keeps pending prefix, releases ride-along.
    claude_sid = uuid.uuid4().hex
    claude_conv = _make_conv(conv_store, claude_sid, harness_override="claude-native")
    claude_deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{claude_sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-c1: Claude uncertain",
        mode="ride_along",
        dedupe_key=f"star_list:{claude_sid}",
    )

    class _ConfirmingClaudeRunner(_FakeRunnerClient):
        async def post(self, path: str, *, json: dict[str, Any], **kwargs: Any) -> Any:
            if path == f"/v1/sessions/{claude_sid}/resources/terminals":
                return httpx.Response(
                    200, json={}, headers={"X-Omnigent-Confirm-Native-Input": "1"}
                )
            assert path == f"/v1/sessions/{claude_sid}/events?stream=true"
            assert json["confirm_delivery"] is True
            return await super().post(path, json=json, **kwargs)

    claude_runner = _ConfirmingClaudeRunner(exc=httpx.ReadTimeout("lost reply"))
    claude_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "confirm me"}],
            "confirm_delivery": True,
            "stable_id": uuid.uuid4().hex,
        },
    )
    with pytest.raises(_NativeDeliveryUncertain) as uncertain:
        await _dispatch_session_event_to_runner(
            claude_sid,
            claude_conv,
            claude_body,
            conv_store,
            claude_runner,
            agent_name="claude-native-ui",
            file_store=None,
            artifact_store=None,
            created_by="user:alice",
            attention_hub=hub,
        )
    assert isinstance(uncertain.value.__cause__, _NativeForwardReplyLost)
    assert uncertain.value.__cause__.__cause__ is claude_runner.exc
    # Ride-along MUST be released back to pending (not spent without positive confirmation).
    assert hub.get_delivery(RESERVED_USER_LOCAL, claude_deliv.id).state == "pending"  # type: ignore[union-attr]
    # Pending input metadata MUST remain enrolled so a late mirror echo still restores cleanly.
    assert pending_inputs.has_pending(claude_sid)

    # 2. Codex-native ordinary lost reply:
    #    raises _NativeForwardReplyLost, releases ride-along, AND keeps pending prefix
    #    so a late mirror echo restores clean bubble, created_by, and stable_id.
    codex_sid = uuid.uuid4().hex
    codex_conv = _make_conv(conv_store, codex_sid, harness_override="codex-native")
    codex_deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{codex_sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-x1: Codex late echo",
        mode="ride_along",
        dedupe_key=f"star_list:{codex_sid}",
    )
    codex_stable = uuid.uuid4().hex
    codex_orig = [{"type": "input_text", "text": "codex prompt"}]
    codex_runner = _FakeRunnerClient(exc=httpx.ReadTimeout("lost codex reply"))
    codex_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": list(codex_orig),
            "stable_id": codex_stable,
        },
    )
    with pytest.raises(_NativeForwardReplyLost):
        await _dispatch_session_event_to_runner(
            codex_sid,
            codex_conv,
            codex_body,
            conv_store,
            codex_runner,
            agent_name="codex-native-ui",
            file_store=None,
            artifact_store=None,
            created_by="user:bob",
            native_terminal_ready=True,
            attention_hub=hub,
        )
    assert hub.get_delivery(RESERVED_USER_LOCAL, codex_deliv.id).state == "pending"  # type: ignore[union-attr]
    assert pending_inputs.has_pending(codex_sid)
    forwarded_content = codex_runner.calls[-1][1]["content"]
    mirrored_text = "\n".join(block["text"] for block in forwarded_content)
    mirror_body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": mirrored_text}],
            },
            "response_id": "native:codex-native:late-1",
        },
    )
    item_id, _ = await _persist_external_conversation_item(
        codex_sid, codex_conv, mirror_body, conv_store
    )
    assert item_id is not None
    persisted = conv_store.get_item(codex_sid, item_id)
    assert persisted is not None
    assert persisted.data.content == codex_orig  # type: ignore[union-attr]
    assert persisted.created_by == "user:bob"
    assert persisted.id == codex_stable

    # 3. Cancellation during SDK forward releases claimed ride-along immediately.
    sdk_sid = uuid.uuid4().hex
    sdk_conv = _make_conv(conv_store, sdk_sid, harness_override="claude-sdk")
    sdk_deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sdk_sid}",
        "star_list",
        "Starred (+1) items for this project:\n- native/n-s1: Cancel me",
        mode="ride_along",
        dedupe_key=f"star_list:{sdk_sid}",
    )

    class _CancelRunner:
        async def post(self, *_args: Any, **_kwargs: Any) -> Any:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _forward_event_to_runner(
            sdk_sid,
            sdk_conv,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "go"}]},
            ),
            conv_store,
            _CancelRunner(),
            attention_hub=hub,
        )
    assert hub.get_delivery(RESERVED_USER_LOCAL, sdk_deliv.id).state == "pending"  # type: ignore[union-attr]
    pending_inputs.reset_for_tests()


def test_superseded_leased_star_list_does_not_return_to_pending_on_failure(db_uri: str) -> None:
    hub = AttentionHub(db_uri)
    sid = "88888888888888888888888888888802"
    now = time.time()
    d1 = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1): old list",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
        now=now,
    )
    claimed = hub.claim_ride_along(sid, "ride-along", now=now + 1)
    assert len(claimed) == 1 and claimed[0].id == d1.id and claimed[0].lease_token

    # Compaction refreshes star_list while d1 is leased -> d1 loses dedupe_key, d2 is pending.
    d2 = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1): fresh list",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
        now=now + 2,
    )
    assert d2.id != d1.id

    # In-flight send of d1 fails -> d1 must NOT return to pending alongside d2!
    hub.finalize([d1.id], claimed[0].lease_token, False, now=now + 3)
    d1_after = hub.get_delivery(RESERVED_USER_LOCAL, d1.id)
    d2_after = hub.get_delivery(RESERVED_USER_LOCAL, d2.id)
    assert d1_after is not None and d1_after.state == "cancelled"
    assert d2_after is not None and d2_after.state == "pending"

    next_claim = hub.claim_ride_along(sid, "ride-along", now=now + 4)
    assert [row.id for row in next_claim] == [d2.id]


def test_coordinator_clear_ignores_unrelated_archive_and_non_archived_endpoints(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store

    proj = proj_store.create(
        name="CoordGuard",
        project_id=_PROJ_1,
        user_id=None,
        config={
            "orchestration": {
                "attention": {"coordinator_session_id": "99999999999999999999999999999999"}
            }
        },
    )
    unrelated_sid = "88888888888888888888888888888803"
    _make_conv(conv_store, unrelated_sid, project_id=proj.id)

    # Archiving an unrelated session in the project must NOT clear a missing coordinator marker.
    conv_store.update_conversation(unrelated_sid, archived=True)
    refreshed = proj_store.get(proj.id, user_id=None)
    assert refreshed is not None
    assert (
        refreshed.config.get("orchestration", {})
        .get("attention", {})
        .get("coordinator_session_id")
        == "99999999999999999999999999999999"
    )


@pytest.mark.asyncio
async def test_session_idle_requires_explicit_idle_status_and_rotates_cursor_past_200(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders
    inbox: SqlAlchemyInboxItemStore = app.state.inbox_item_store

    _seed_host(db_uri, _HOST_A, "host-a")
    unset_sid = "88888888888888888888888888888804"
    busy_sid = "88888888888888888888888888888805"
    idle_sid = "88888888888888888888888888888806"
    _make_conv(conv_store, unset_sid, host_id=_HOST_A)  # live_status stays None
    _make_conv(conv_store, busy_sid, host_id=_HOST_A)
    _make_conv(conv_store, idle_sid, host_id=_HOST_A)
    conv_store.set_session_live_status(busy_sid, "running")
    conv_store.set_session_live_status(idle_sid, "idle")

    # 1. Unset live_status (None) must NOT match session_idle.
    rem_unset = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{idle_sid}",
        text="unset should not fire",
        when={"condition": {"kind": "session_idle", "session": unset_sid, "minutes": 15}},
    )

    # 2. Seed > 200 active session_idle reminders across 2 owners so first 200 are busy and
    #    the last ones are idle (sorted by id asc).
    from omnigent.db.db_models import SqlAttentionReminder, current_workspace_id
    from omnigent.db.utils import run_write_transaction

    now_ts = time.time()

    def _seed_many(session: Any) -> None:
        ws = current_workspace_id()
        for i in range(205):
            owner_key = "owner-a" if i < 150 else "owner-b"
            is_target = i >= 200
            watched = idle_sid if is_target else busy_sid
            session.add(
                SqlAttentionReminder(
                    workspace_id=ws,
                    id=f"r-{i:04d}",
                    owner_id=owner_key,
                    target=f"session:{idle_sid}",
                    ref=None,
                    text=f"idle check {i}",
                    when={
                        "condition": {"kind": "session_idle", "session": watched, "minutes": 15}
                    },
                    condition_kind="session_idle",
                    condition_ref=f"session:{watched}",
                    next_due_at=None,
                    active=True,
                    created_actor="user:test",
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )

    run_write_transaction(reminders._writes, "seed_205_session_idle", _seed_many)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=None,
        task_board_store=app.state.task_board_store,
        project_store=app.state.project_store,
        true_state=AsyncMock(return_value=("busy", True)),
        post_event=AsyncMock(return_value={"forwarded": True}),
    )

    future_ts = now_ts + 3600
    await dispatcher.tick(now=future_ts)
    assert reminders.get(RESERVED_USER_LOCAL, rem_unset.id).active is True  # type: ignore[union-attr]
    # Tick 2 advances cursor past the first 200 busy reminders and fires r-0200..r-0204!
    await dispatcher.tick(now=future_ts + 60)
    assert reminders.get("owner-b", "r-0200").active is False  # type: ignore[union-attr]
    assert reminders.get("owner-b", "r-0204").active is False  # type: ignore[union-attr]
    assert reminders.get(RESERVED_USER_LOCAL, rem_unset.id).active is True  # type: ignore[union-attr]


def test_stall_and_done_unticked_limits_survive_30_day_delivery_housekeeping(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub

    proj = proj_store.create(
        name="DurableLimits",
        project_id=_PROJ_1,
        user_id=None,
        config={
            "orchestration": {
                "attention": {
                    "stall_after_minutes": 60,
                    "max_nudges": 2,
                    "close_gate": "off",
                    "done_unticked_nudge": True,
                }
            }
        },
    )
    sid = "88888888888888888888888888888807"
    _make_conv(conv_store, sid, project_id=proj.id)
    conv_store.set_session_live_status(sid, "idle")

    open_task = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        {
            "title": "Stalled task",
            "group": {"id": proj.id, "name": proj.name},
            "owner": f"session:{sid}",
        },
    )
    done_task = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        {
            "title": "Completed unticked",
            "group": {"id": proj.id, "name": proj.name},
            "owner": f"session:{sid}",
        },
    )
    open_ref = f"native/{open_task['uid']}"
    done_ref = f"native/{done_task['uid']}"
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", done_ref, "unticked line")
    closed = board.native_close(
        RESERVED_USER_LOCAL, f"session:{sid}", done_task["uid"], "done", close_gate="off"
    )

    base_now = time.time()
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 65 * 60,
        )
        == 1
    )
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 125 * 60,
        )
        == 1
    )
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [closed],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 130 * 60,
        )
        == 1
    )

    # Deliver all 3 wakes and run 40-day housekeeping to prune every terminal delivery row!
    deliveries = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
    assert len(deliveries) == 3
    token, batch = hub.claim_group(
        0, [d.id for d in deliveries], lease_owner="test", now=base_now + 180 * 60
    )
    assert token and len(batch) == 3
    hub.finalize(
        [d.id for d in batch], token, True, batch_id="b-prune-test", now=base_now + 180 * 60
    )

    pruned = hub.prune_housekeeping(base_now + 40 * 86400)
    assert pruned["deliveries_pruned"] == 3
    assert hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}") == []

    # After 40-day delivery pruning, neither stall nudges nor done_unticked may re-fire!
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 40 * 86400 + 60,
        )
        == 0
    )
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [closed],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=base_now + 40 * 86400 + 60,
        )
        == 0
    )
    # User-facing attention events must not expose internal nudge-ledger markers.
    assert not any(
        ev["kind"] in {"stall_nudge", "done_unticked"}
        for ev in att.events(RESERVED_USER_LOCAL, open_ref)
        + att.events(RESERVED_USER_LOCAL, done_ref)
    )


def test_merge_atomic_repeating_timer_cadence_and_tasks_key_denial(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import APIRouter, FastAPI, Request
    from fastapi.responses import JSONResponse

    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.api_key_store import UserApiKeyStore
    from omnigent.server.attention.hub import window_slot
    from omnigent.server.attention.merge import merge_scheduled_tasks
    from omnigent.server.auth import AccountAuthenticationMiddleware
    from omnigent.server.routes.attention_schedule import add_attention_schedule_routes
    from tests.server.routes.test_usage_read_auth import _provider

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    task_store: SqlAlchemyScheduledTaskStore = app.state.scheduled_task_store
    reminders: ReminderStore = app.state.attention_reminders
    hub: AttentionHub = app.state.attention_hub

    _seed_host(db_uri, _HOST_A, "host-a")
    sid = "88888888888888888888888888888808"
    _make_conv(conv_store, sid, host_id=_HOST_A, runner_id="runner-1")
    agent = app.state.agent_store.create(
        "66666666666666666666666666666609", "helper", "/opt/work/agent"
    )

    now_ts = _utc(9, 10)
    upcoming_fire = _utc(9, 15)  # 5 minutes from now on a 60-minute repeating timer!
    rep_timer = task_store.create(
        scheduled_task_id="88888888888888888888888888888811",
        name="Hourly check",
        prompt="hourly check",
        rrule=timer_rule(3600, repeat=True),
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=sid,
        host_id=_HOST_A,
        first_run_at=int(upcoming_fire),
        schedule_anchor=int(upcoming_fire) - 3600,
        kind="timer",
    )
    submin_timer = task_store.create(
        scheduled_task_id="88888888888888888888888888888812",
        name="Sub-minute timer",
        prompt="sub-minute",
        rrule=timer_rule(1830, repeat=True),
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=sid,
        host_id=_HOST_A,
        first_run_at=int(upcoming_fire),
        schedule_anchor=int(upcoming_fire) - 1830,
        kind="timer",
    )

    result = merge_scheduled_tasks(
        RESERVED_USER_LOCAL,
        "user:local",
        [rep_timer.id, submin_timer.id],
        reminders=reminders,
        scheduled_task_store=task_store,
        session_lookup=conv_store.get_conversation,
        check_task_owner=False,
        window_minutes=30,
        now=now_ts,
    )
    # 1. Repeating 60m timer preserves upcoming unrounded occurrence 09:15 (aligned at delivery!).
    assert len(result["merged"]) == 1
    merged_rem = result["merged"][0]["reminder"]
    assert merged_rem["when"] == {"every_minutes": 60}
    assert merged_rem["next_due_at"] == upcoming_fire
    assert window_slot(upcoming_fire, 30) == _utc(9, 30)
    assert task_store.get(rep_timer.id) is None

    # 2. Sub-minute repeating timer (1830s) is rejected and NOT deleted!
    assert len(result["skipped"]) == 1
    assert result["skipped"][0]["id"] == submin_timer.id
    assert result["skipped"][0]["reason"] == "sub_minute_interval_unsupported"
    assert task_store.get(submin_timer.id) is not None

    # 2b. Paused task is skipped inside the atomic lock with no orphaned attention reminder.
    task_store.update(submin_timer.id, state="paused")
    before_count = len(reminders.list(RESERVED_USER_LOCAL, target=f"session:{sid}"))
    paused_res = merge_scheduled_tasks(
        RESERVED_USER_LOCAL,
        "user:local",
        [submin_timer.id],
        reminders=reminders,
        scheduled_task_store=task_store,
        session_lookup=conv_store.get_conversation,
        check_task_owner=False,
        window_minutes=30,
        now=now_ts,
    )
    assert paused_res["merged"] == []
    assert paused_res["skipped"] == [
        {"id": submin_timer.id, "kind": "timer", "reason": "task_state_paused"}
    ]
    assert len(reminders.list(RESERVED_USER_LOCAL, target=f"session:{sid}")) == before_count

    # 3. Authenticated tasks-scoped API key is denied on POST /suggest and POST /merge.
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("owner-c2", "synthetic-hash")
    key_store = UserApiKeyStore(db_uri)
    with account_authority_scope(None, None):
        _, token = key_store.create(
            "owner-c2", name="schedule-reader", scopes=("tasks",), expires_at=None, now=1
        )
    provider = _provider()
    provider.set_account_check(accounts.accepts_generation)
    provider.set_api_key_store(key_store.resolve, key_store.touch)

    auth_app = FastAPI()
    auth_app.state.conversation_store = conv_store
    auth_app.state.scheduled_task_store = task_store

    @auth_app.exception_handler(OmnigentError)
    async def _handle_err(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code})

    auth_app.add_middleware(AccountAuthenticationMiddleware, auth_provider=provider)
    router = APIRouter()
    add_attention_schedule_routes(router, hub, reminders, provider)
    auth_app.include_router(router, prefix="/v1")
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "")
    with TestClient(
        auth_app,
        base_url="https://omni.example.test",
        headers={"Authorization": "Bearer " + token},
    ) as auth_client:
        assert auth_client.get("/v1/me/schedule").status_code == 200
        assert auth_client.post("/v1/me/schedule/suggest", json={}).status_code in (401, 403)
        assert auth_client.post("/v1/me/schedule/merge", json={"ids": ["x"]}).status_code in (
            401,
            403,
        )


@pytest.mark.asyncio
async def test_r2_cancel_during_ride_along_claim_releases_lease(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)
    sid = uuid.uuid4().hex
    conv = _make_conv(conv_store, sid, harness_override="claude-sdk")
    deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1): cancel mid-claim",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
    )

    entered = threading.Event()
    proceed = threading.Event()
    real_claim = ride_along.claim_for_session

    def _slow_claim(h: AttentionHub | None, session_id: str, **kwargs: Any) -> Any:
        entered.set()
        proceed.wait(timeout=5.0)
        return real_claim(h, session_id, **kwargs)

    monkeypatch.setattr(ride_along, "claim_for_session", _slow_claim)
    task = asyncio.create_task(
        _forward_event_to_runner(
            sid,
            conv,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
            ),
            conv_store,
            _FakeRunnerClient(),
            attention_hub=hub,
        )
    )
    from tests._helpers.polling import poll_until_async

    assert await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await poll_until_async(
        lambda: (
            (row := hub.get_delivery(RESERVED_USER_LOCAL, deliv.id)) is not None
            and row.state == "pending"
        ),
        timeout_s=5.0,
    )


@pytest.mark.asyncio
async def test_r2_unrelated_mirror_cannot_consume_ambiguous_prefixed_entry_and_cancel_keeps_it(
    db_uri: str,
) -> None:
    import asyncio

    from omnigent.server.routes._sessions.orchestration import _NativeForwardReplyLost

    pending_inputs.reset_for_tests()
    conv_store = SqlAlchemyConversationStore(db_uri)
    hub = AttentionHub(db_uri)

    # 1. Codex lost reply keeps forward_ambiguous prefixed entry; an unrelated terminal echo
    #    arriving first must NOT consume it or steal its stable_id.
    sid = uuid.uuid4().hex
    conv = _make_conv(conv_store, sid, harness_override="codex-native")
    hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1): guard fifo",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
    )
    stable_id = uuid.uuid4().hex
    orig = [{"type": "input_text", "text": "composer prompt"}]
    runner = _FakeRunnerClient(exc=httpx.ReadTimeout("lost"))
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": list(orig), "stable_id": stable_id},
    )
    with pytest.raises(_NativeForwardReplyLost):
        await _dispatch_session_event_to_runner(
            sid,
            conv,
            body,
            conv_store,
            runner,
            agent_name="codex-native-ui",
            file_store=None,
            artifact_store=None,
            created_by="user:bob",
            native_terminal_ready=True,
            attention_hub=hub,
        )
    # Unrelated user message typed directly in tmux arrives first.
    unrelated_body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "typed directly in terminal"}],
            },
            "response_id": "native:codex-native:unrelated-1",
        },
    )
    unrelated_id, _ = await _persist_external_conversation_item(
        sid, conv, unrelated_body, conv_store
    )
    assert unrelated_id is not None and unrelated_id != stable_id
    assert pending_inputs.has_pending(sid)

    # Now the delayed prefixed echo arrives and MUST restore original content + stable_id!
    forwarded_content = runner.calls[-1][1]["content"]
    mirrored_text = "\n".join(block["text"] for block in forwarded_content)
    delayed_body = SessionEventInput(
        type="external_conversation_item",
        data={
            "item_type": "message",
            "item_data": {
                "role": "user",
                "content": [{"type": "input_text", "text": mirrored_text}],
            },
            "response_id": "native:codex-native:delayed-2",
        },
    )
    delayed_id, _ = await _persist_external_conversation_item(sid, conv, delayed_body, conv_store)
    assert delayed_id == stable_id
    persisted = conv_store.get_item(sid, delayed_id)
    assert persisted is not None
    assert persisted.data.content == orig  # type: ignore[union-attr]
    assert persisted.created_by == "user:bob"

    # 2. Cancellation during in-flight native POST preserves forward_ambiguous metadata and
    #    releases ride-along.
    sid2 = uuid.uuid4().hex
    conv2 = _make_conv(conv_store, sid2, harness_override="codex-native")
    d2 = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid2}",
        "star_list",
        "Starred (+1): cancel native post",
        mode="ride_along",
        dedupe_key=f"star_list:{sid2}",
    )

    class _CancelNativeRunner:
        async def post(self, *_args: Any, **_kwargs: Any) -> Any:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _dispatch_session_event_to_runner(
            sid2,
            conv2,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "in flight"}]},
            ),
            conv_store,
            _CancelNativeRunner(),
            agent_name="codex-native-ui",
            file_store=None,
            artifact_store=None,
            native_terminal_ready=True,
            attention_hub=hub,
        )
    assert hub.get_delivery(RESERVED_USER_LOCAL, d2.id).state == "pending"  # type: ignore[union-attr]
    assert pending_inputs.has_pending(sid2)
    pending_inputs.reset_for_tests()


@pytest.mark.asyncio
async def test_r2_malformed_session_ref_cannot_starve_stall_or_session_idle(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.db.db_models import SqlAttentionReminder, current_workspace_id
    from omnigent.db.utils import run_write_transaction
    from omnigent.server.task_board.models import ReportError

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders
    inbox: SqlAlchemyInboxItemStore = app.state.inbox_item_store

    _seed_host(db_uri, _HOST_A, "host-a")
    proj = proj_store.create(
        name="MalformedGuard",
        project_id=_PROJ_1,
        user_id=None,
        config={"orchestration": {"attention": {"stall_after_minutes": 30, "max_nudges": 2}}},
    )
    valid_sid = "88888888888888888888888888888820"
    _make_conv(conv_store, valid_sid, host_id=_HOST_A, project_id=proj.id)
    conv_store.set_session_live_status(valid_sid, "idle")

    # 1. Condition validation rejects malformed non-UUID session ids at creation.
    with pytest.raises(ReportError):
        reminders.create(
            RESERVED_USER_LOCAL,
            "user:local",
            target=f"session:{valid_sid}",
            text="bad session id",
            when={"condition": {"kind": "session_idle", "session": "not-a-uuid", "minutes": 15}},
        )
    with pytest.raises(ReportError):
        reminders.create(
            RESERVED_USER_LOCAL,
            "user:local",
            target=f"session:{valid_sid}",
            text="bad archived session id",
            when={"condition": {"kind": "session_archived", "session": "not-a-uuid"}},
        )

    # 2. Seed an external item with a malformed session owner ahead of a valid stalled item.
    report = parse_report(
        json.dumps(
            {
                "@type": "Group",
                "uid": "g-mal",
                "updated": "2026-06-10T09:00:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": "a-bad-owner",
                        "title": "Bad owner",
                        "progress": "in-process",
                        "updated": "2026-06-10T09:00:00Z",
                        "omnigent.ai:owner": "session:not-a-valid-uuid",
                    },
                    {
                        "@type": "Task",
                        "uid": "b-good-owner",
                        "title": "Good owner",
                        "progress": "in-process",
                        "updated": "2026-06-10T09:00:00Z",
                        "omnigent.ai:owner": f"session:{valid_sid}",
                        "omnigent.ai:group": {"id": proj.id, "name": proj.name},
                    },
                ],
            }
        ).encode(),
        "application/json",
        board.limits,
    )
    board.write(RESERVED_USER_LOCAL, "ext-mal", report)

    # 3. Seed a malformed stored session_idle reminder ahead of a valid one.
    now_ts = time.time()

    def _seed_malformed(session: Any) -> None:
        ws = current_workspace_id()
        session.add(
            SqlAttentionReminder(
                workspace_id=ws,
                id="r-0000-malformed",
                owner_id=RESERVED_USER_LOCAL,
                target=f"session:{valid_sid}",
                ref=None,
                text="malformed stored",
                when={
                    "condition": {"kind": "session_idle", "session": "not-a-uuid", "minutes": 15}
                },
                condition_kind="session_idle",
                condition_ref="session:not-a-uuid",
                next_due_at=None,
                active=True,
                created_actor="user:local",
                created_at=now_ts,
                updated_at=now_ts,
            )
        )
        session.add(
            SqlAttentionReminder(
                workspace_id=ws,
                id="r-0001-valid",
                owner_id=RESERVED_USER_LOCAL,
                target=f"session:{valid_sid}",
                ref=None,
                text="valid stored",
                when={"condition": {"kind": "session_idle", "session": valid_sid, "minutes": 15}},
                condition_kind="session_idle",
                condition_ref=f"session:{valid_sid}",
                next_due_at=None,
                active=True,
                created_actor="user:local",
                created_at=now_ts,
                updated_at=now_ts,
            )
        )

    run_write_transaction(reminders._writes, "seed_malformed_and_valid", _seed_malformed)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox,
        user_preferences_store=None,
        task_board_store=board,
        project_store=proj_store,
        true_state=AsyncMock(return_value=("busy", True)),
        post_event=AsyncMock(return_value={"forwarded": True}),
    )
    stats = await dispatcher.tick(now=now_ts + 3600)
    assert stats["stalls_enqueued"] == 1
    assert stats["conditions_fired"] == 1
    assert reminders.get(RESERVED_USER_LOCAL, "r-0001-valid").active is False  # type: ignore[union-attr]


def test_r2_repeating_timer_preserves_unrounded_cadence_and_merge_rollback_and_backfill(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.attention.hub import window_slot
    from omnigent.server.attention.merge import merge_scheduled_tasks

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    task_store: SqlAlchemyScheduledTaskStore = app.state.scheduled_task_store
    reminders: ReminderStore = app.state.attention_reminders
    hub: AttentionHub = app.state.attention_hub

    _seed_host(db_uri, _HOST_A, "host-a")
    sid = "88888888888888888888888888888821"
    _make_conv(conv_store, sid, host_id=_HOST_A, runner_id="runner-1")
    agent = app.state.agent_store.create(
        "66666666666666666666666666666621", "helper", "/opt/work/agent"
    )

    # 1. 45-min repeating timer due at 09:05 -> occ1 aligns to 09:30, occ2 (09:50) aligns to 10:00!
    t_0900 = _utc(9, 0)
    t_0905 = _utc(9, 5)
    t_0950 = _utc(9, 50)
    timer45 = task_store.create(
        scheduled_task_id="88888888888888888888888888888822",
        name="Every 45m",
        prompt="check 45m",
        rrule=timer_rule(45 * 60, repeat=True),
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=sid,
        host_id=_HOST_A,
        first_run_at=int(t_0905),
        schedule_anchor=int(t_0905) - 45 * 60,
        kind="timer",
    )
    merged = merge_scheduled_tasks(
        RESERVED_USER_LOCAL,
        "user:local",
        [timer45.id],
        reminders=reminders,
        scheduled_task_store=task_store,
        session_lookup=conv_store.get_conversation,
        check_task_owner=False,
        window_minutes=30,
        now=t_0900,
    )
    assert len(merged["merged"]) == 1
    rem_id = merged["merged"][0]["reminder"]["id"]
    rem = reminders.get(RESERVED_USER_LOCAL, rem_id)
    assert rem is not None and rem.next_due_at == t_0905

    # Advance occurrence 1 at 09:05 -> delivery window 09:30, next_due_at == 09:50!
    d1 = reminders.advance_and_enqueue(rem, now=t_0905, window_minutes=30)
    assert d1 is not None and d1.window_at == _utc(9, 30)
    rem_after_1 = reminders.get(RESERVED_USER_LOCAL, rem_id)
    assert rem_after_1 is not None and rem_after_1.next_due_at == t_0950

    # Advance occurrence 2 at 09:50 -> delivery window 10:00 (NOT 10:30)!
    d2 = reminders.advance_and_enqueue(rem_after_1, now=t_0950, window_minutes=30)
    assert d2 is not None and d2.window_at == _utc(10, 0)

    # 2. Merge fault after reminder flush rolls back BOTH reminder insert and task deletion;
    #    second confirmation converts once and competing repeat skips cleanly.
    timer_rb = task_store.create(
        scheduled_task_id="88888888888888888888888888888823",
        name="Rollback timer",
        prompt="rollback check",
        rrule="FREQ=DAILY;BYHOUR=10;BYMINUTE=20;COUNT=1",
        user_id=RESERVED_USER_LOCAL,
        agent_id=agent.id,
        timezone="UTC",
        session_mode="continue",
        session_id=sid,
        host_id=_HOST_A,
        first_run_at=None,
        kind="reminder",
    )
    before_rems = len(reminders.list(RESERVED_USER_LOCAL, target=f"session:{sid}"))

    def _boom_epoch() -> int:
        raise RuntimeError("simulated post-flush fault")

    import omnigent.server.attention.merge as merge_mod

    monkeypatch.setattr(merge_mod, "now_epoch", _boom_epoch)
    with pytest.raises(RuntimeError, match="simulated post-flush fault"):
        merge_scheduled_tasks(
            RESERVED_USER_LOCAL,
            "user:local",
            [timer_rb.id],
            reminders=reminders,
            scheduled_task_store=task_store,
            session_lookup=conv_store.get_conversation,
            check_task_owner=False,
            window_minutes=30,
            now=t_0900,
        )
    assert len(reminders.list(RESERVED_USER_LOCAL, target=f"session:{sid}")) == before_rems
    assert task_store.get(timer_rb.id) is not None

    monkeypatch.undo()
    # Competing second merge after successful first skips cleanly.
    first_ok = merge_scheduled_tasks(
        RESERVED_USER_LOCAL,
        "user:local",
        [timer_rb.id],
        reminders=reminders,
        scheduled_task_store=task_store,
        session_lookup=conv_store.get_conversation,
        check_task_owner=False,
        window_minutes=30,
        now=t_0900,
    )
    assert len(first_ok["merged"]) == 1
    second_skip = merge_scheduled_tasks(
        RESERVED_USER_LOCAL,
        "user:local",
        [timer_rb.id],
        reminders=reminders,
        scheduled_task_store=task_store,
        session_lookup=conv_store.get_conversation,
        check_task_owner=False,
        window_minutes=30,
        now=t_0900,
    )
    assert second_skip["merged"] == []
    assert second_skip["skipped"] == [{"id": timer_rb.id, "reason": "not_found_or_followup"}]

    # 3. Coordinator clear with a REAL archived coordinator outside the batch does NOT clear!
    proj = proj_store.create(name="ArchivedCoord", project_id=_PROJ_1, user_id=None)
    old_coord = "88888888888888888888888888888824"
    unrelated = "88888888888888888888888888888825"
    _make_conv(conv_store, old_coord, project_id=proj.id, archived=True)
    _make_conv(conv_store, unrelated, project_id=proj.id)
    proj_store.transform_config(
        proj.id,
        user_id=None,
        expected_revision=None,
        transform=lambda cfg: {
            **cfg,
            "orchestration": {"attention": {"coordinator_session_id": old_coord}},
        },
    )
    assert (
        clear_archived_coordinators(
            [unrelated], conversation_store=conv_store, project_store=proj_store
        )
        == []
    )
    # 4. Pre-existing done_unticked delivery without durable marker is backfilled before pruning.
    legacy_task = board.native_create(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        {
            "title": "Legacy done",
            "group": {"id": proj.id, "name": proj.name},
            "owner": f"session:{sid}",
        },
    )
    legacy_ref = f"native/{legacy_task['uid']}"
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", legacy_ref, "check me")
    legacy_closed = board.native_close(
        RESERVED_USER_LOCAL, f"session:{sid}", legacy_task["uid"], "done", close_gate="off"
    )
    legacy_now = time.time()
    legacy_deliv = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "done_unticked",
        "pre-existing delivery",
        ref=legacy_ref,
        dedupe_key=f"done_unticked:{legacy_ref}",
        now=legacy_now,
    )
    # Run evaluator while legacy delivery exists -> must backfill durable marker!
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [legacy_closed],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=legacy_now + 10,
        )
        == 0
    )
    tok, b = hub.claim_group(0, [legacy_deliv.id], lease_owner="test", now=legacy_now + 3600)
    hub.finalize([x.id for x in b], tok, True, batch_id="b-leg", now=legacy_now + 3600)
    hub.prune_housekeeping(legacy_now + 40 * 86400)
    # After pruning legacy delivery, durable backfill prevents re-firing!
    assert (
        evaluate_done_unticked_for_items(
            RESERVED_USER_LOCAL,
            [legacy_closed],
            hub=hub,
            task_board_store=board,
            attention_store=att,
            project_store=proj_store,
            conversation_store=conv_store,
            now=legacy_now + 40 * 86400 + 60,
        )
        == 0
    )
    assert window_slot(t_0905, 30) == _utc(9, 30)


def test_r2_star_list_finalize_sql_predicate_prevents_superseded_pending(db_uri: str) -> None:
    import concurrent.futures
    import threading

    hub = AttentionHub(db_uri)
    sid = "88888888888888888888888888888826"
    now = time.time()
    d1 = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "star_list",
        "Starred (+1): race v1",
        mode="ride_along",
        dedupe_key=f"star_list:{sid}",
        now=now,
    )
    claimed = hub.claim_ride_along(sid, "ride-along", now=now + 1)
    assert len(claimed) == 1 and claimed[0].lease_token
    token = claimed[0].lease_token

    # Run replacement enqueue and failed finalize concurrently across two transactions.
    barrier = threading.Barrier(2)

    def _replace() -> str:
        barrier.wait(timeout=5.0)
        d_new = hub.enqueue(
            RESERVED_USER_LOCAL,
            f"session:{sid}",
            "star_list",
            "Starred (+1): race v2",
            mode="ride_along",
            dedupe_key=f"star_list:{sid}",
            now=now + 2,
        )
        return d_new.id

    def _fail_finalize() -> int:
        barrier.wait(timeout=5.0)
        return hub.finalize([d1.id], token, False, now=now + 3)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_rep = pool.submit(_replace)
        f_fin = pool.submit(_fail_finalize)
        d2_id = f_rep.result(timeout=15.0)
        f_fin.result(timeout=15.0)

    # Regardless of serialization order, AT MOST ONE pending star_list row exists!
    pending = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{sid}", states={"pending"}, mode="ride_along"
    )
    assert len(pending) == 1
    assert pending[0].id == d2_id
    assert "race v2" in pending[0].text


def test_source_report_evaluates_only_changed_items_bounded(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reporting one changed item in a 2000-item source must stay O(1) and off read_committed."""
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders

    _seed_host(db_uri, _HOST_A, "host-a")
    proj = proj_store.create(
        name="LargeBoard",
        project_id="cccc0000000000000000000000000060",
        user_id=None,
        config={"orchestration": {"attention": {"done_unticked_nudge": True}}},
    )
    sid = "88888888888888888888888888888860"
    _make_conv(conv_store, sid, host_id=_HOST_A, project_id=proj.id)

    # Seed 2,000 committed items (600 completed, 1,400 open) in one external source.
    seed_entries = [
        {
            "@type": "Task",
            "uid": f"item-{idx:04d}",
            "title": f"Task {idx}",
            "progress": "completed" if idx < 600 else "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": proj.id, "name": proj.name},
            "omnigent.ai:workedBy": [
                {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
            ],
        }
        for idx in range(2000)
    ]
    seed_report = parse_report(
        json.dumps(
            {
                "@type": "Group",
                "uid": "large-group",
                "updated": "2026-06-10T09:00:00Z",
                "entries": seed_entries,
            }
        ).encode(),
        "application/json",
        board.limits,
    )
    board.write(
        RESERVED_USER_LOCAL,
        "large-src",
        seed_report,
        now=datetime(2026, 6, 10, 9, 0, tzinfo=UTC),
    )

    target_uid = "item-1999"
    target_ref = f"large-src/{target_uid}"
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", target_ref, "verify checklist")
    rem_closed = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="target closed",
        when={"condition": {"kind": "item_closed", "ref": target_ref}},
    )

    counts = {
        "read_committed": 0,
        "board_reads": 0,
        "hub_reads": 0,
        "reminder_reads": 0,
        "conv_reads": 0,
        "project_reads": 0,
    }
    orig_read_committed = board.read_committed
    orig_get_conv = conv_store.get_conversation
    orig_get_proj = proj_store.get

    class _CountingMaker:
        def __init__(self, inner: Any, key: str) -> None:
            self._inner = inner
            self._key = key

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            counts[self._key] += 1
            return self._inner(*args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def _counted_read_committed(*args: Any, **kwargs: Any) -> Any:
        counts["read_committed"] += 1
        return orig_read_committed(*args, **kwargs)

    def _counted_get_conv(*args: Any, **kwargs: Any) -> Any:
        counts["conv_reads"] += 1
        return orig_get_conv(*args, **kwargs)

    def _counted_get_proj(*args: Any, **kwargs: Any) -> Any:
        counts["project_reads"] += 1
        return orig_get_proj(*args, **kwargs)

    monkeypatch.setattr(board, "read_committed", _counted_read_committed)
    monkeypatch.setattr(board, "_reads", _CountingMaker(board._reads, "board_reads"))
    monkeypatch.setattr(hub, "_reads", _CountingMaker(hub._reads, "hub_reads"))
    monkeypatch.setattr(reminders, "_reads", _CountingMaker(reminders._reads, "reminder_reads"))
    monkeypatch.setattr(conv_store, "get_conversation", _counted_get_conv)
    monkeypatch.setattr(proj_store, "get", _counted_get_proj)

    client = TestClient(app)
    started = time.perf_counter()
    put_resp = client.put(
        "/v1/me/tasks/sources/large-src",
        content=json.dumps(
            {
                "@type": "Group",
                "uid": "large-group",
                "updated": "2026-06-10T09:05:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": target_uid,
                        "title": "Task 1999",
                        "progress": "completed",
                        "updated": "2026-06-10T09:05:00Z",
                        "omnigent.ai:group": {"id": proj.id, "name": proj.name},
                        "omnigent.ai:workedBy": [
                            {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                        ],
                    }
                ],
            }
        ),
        headers={"content-type": "application/json"},
    )
    assert put_resp.status_code == 200
    evaluator = getattr(app.state, "task_board_report_evaluator", None)
    if evaluator is not None:
        assert evaluator.wait_idle(timeout=5.0)
    elapsed = time.perf_counter() - started

    total_reads = (
        counts["board_reads"]
        + counts["hub_reads"]
        + counts["reminder_reads"]
        + counts["conv_reads"]
        + counts["project_reads"]
    )
    assert counts["read_committed"] == 0, f"unexpected read_committed calls: {counts}"
    assert total_reads <= 15, f"unbounded read sessions: {counts} ({elapsed:.3f}s)"
    assert elapsed < 1.0, f"report evaluation too slow: {elapsed:.3f}s ({counts})"

    deliveries = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
    done_unticked = [d for d in deliveries if d.kind == "done_unticked" and d.ref == target_ref]
    assert len(done_unticked) == 1
    assert reminders.get(RESERVED_USER_LOCAL, rem_closed.id).active is False  # type: ignore[union-attr]

    # Unchanged full-source re-report triggers zero attention evaluation reads.
    for key in counts:
        counts[key] = 0
    all_entries = [
        {**entry, "progress": "completed", "updated": "2026-06-10T09:05:00Z"}
        if entry["uid"] == target_uid
        else entry
        for entry in seed_entries
    ]
    unchanged_resp = client.put(
        "/v1/me/tasks/sources/large-src",
        content=json.dumps(
            {
                "@type": "Group",
                "uid": "large-group",
                "updated": "2026-06-10T09:05:00Z",
                "entries": all_entries,
            }
        ),
        headers={"content-type": "application/json"},
    )
    assert unchanged_resp.status_code == 200
    assert unchanged_resp.json()["unchanged"] == 2000
    if evaluator is not None:
        assert evaluator.wait_idle(timeout=5.0)
    assert counts == {
        "read_committed": 0,
        "board_reads": 0,
        "hub_reads": 0,
        "reminder_reads": 0,
        "conv_reads": 0,
        "project_reads": 0,
    }

    # Full-source report with 1999 unchanged + 1 newly completed item still touches only 1 item.
    second_uid = "item-1998"
    second_ref = f"large-src/{second_uid}"
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", second_ref, "check second")
    for key in counts:
        counts[key] = 0
    full_with_one_change = [
        {**entry, "progress": "completed", "updated": "2026-06-10T09:10:00Z"}
        if entry["uid"] == second_uid
        else entry
        for entry in all_entries
    ]
    started_full = time.perf_counter()
    full_resp = client.put(
        "/v1/me/tasks/sources/large-src",
        content=json.dumps(
            {
                "@type": "Group",
                "uid": "large-group",
                "updated": "2026-06-10T09:10:00Z",
                "entries": full_with_one_change,
            }
        ),
        headers={"content-type": "application/json"},
    )
    assert full_resp.status_code == 200
    assert full_resp.json()["applied"] == 1
    assert full_resp.json()["unchanged"] == 1999
    if evaluator is not None:
        assert evaluator.wait_idle(timeout=5.0)
    elapsed_full = time.perf_counter() - started_full
    assert counts["read_committed"] == 0, f"unexpected read_committed on full report: {counts}"
    assert (
        counts["board_reads"]
        + counts["hub_reads"]
        + counts["reminder_reads"]
        + counts["conv_reads"]
        + counts["project_reads"]
        <= 15
    ), f"unbounded read sessions on full report: {counts}"
    assert elapsed_full < 1.0
    second_du = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref == second_ref
    ]
    assert len(second_du) == 1
    if evaluator is not None:
        evaluator.shutdown()


def test_source_report_snapshot_and_coalesced_background_job(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshots evaluate only delta on publish; bursts coalesce off the request path."""
    import threading

    from omnigent.stores.task_board_snapshots import digest

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders
    evaluator = app.state.task_board_report_evaluator

    _seed_host(db_uri, _HOST_A, "host-a")
    proj = proj_store.create(
        name="SnapBoard",
        project_id="cccc0000000000000000000000000061",
        user_id=None,
        config={"orchestration": {"attention": {"done_unticked_nudge": True}}},
    )
    sid = "88888888888888888888888888888861"
    _make_conv(conv_store, sid, host_id=_HOST_A, project_id=proj.id)

    def _snap_body(
        tasks: list[dict[str, Any]],
        *,
        snap_id: str,
        base_id: str | None,
        seq: int,
        stamp: str,
        op: str,
        entries: list[dict[str, Any]] | None = None,
        removed: list[str] | None = None,
        source_gen: str | None = None,
        chunk_index: int | None = None,
        chunk_count: int = 1,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "@type": "Group",
            "uid": "snap-feed",
            "updated": stamp,
            "sequence": seq,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": stamp, "timeZone": "UTC"},
        }
        doc = {
            "group": meta,
            "tasks": sorted(tasks, key=lambda item: item["uid"]),
            "removedUids": sorted(removed or []),
        }
        header: dict[str, Any] = {
            "id": snap_id,
            "baseId": base_id,
            "chunkCount": chunk_count,
            "expectedTaskCount": len(tasks) - len(removed or []),
            "contentHash": digest(doc),
            "coverageFrom": "2026-06-01",
            "coverageTo": "2026-06-30",
            "operation": op,
        }
        if source_gen is not None:
            header["sourceGeneration"] = source_gen
        if chunk_index is not None:
            header["chunkIndex"] = chunk_index
        if op == "append" and removed:
            header["removedUids"] = list(removed)
        return {
            **meta,
            "entries": list(entries or []),
            "omnigent.ai:sourceDisplay": {
                **meta["omnigent.ai:sourceDisplay"],
                "snapshot": header,
            },
        }

    base_tasks = [
        {
            "@type": "Task",
            "uid": f"snap-{idx}",
            "title": f"Snap {idx}",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": proj.id, "name": proj.name},
            "omnigent.ai:workedBy": [
                {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
            ],
        }
        for idx in range(5)
    ]
    client = TestClient(app)
    b1 = client.put(
        "/v1/me/tasks/sources/snap-src",
        json=_snap_body(
            base_tasks,
            snap_id="s1",
            base_id=None,
            seq=1,
            stamp="2026-06-10T09:00:00Z",
            op="begin",
        ),
    )
    assert b1.status_code == 200
    gen = b1.json()["snapshot"]["sourceGeneration"]
    assert (
        client.put(
            "/v1/me/tasks/sources/snap-src",
            json=_snap_body(
                base_tasks,
                snap_id="s1",
                base_id=None,
                seq=1,
                stamp="2026-06-10T09:00:00Z",
                op="append",
                entries=base_tasks,
                source_gen=gen,
                chunk_index=0,
            ),
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/v1/me/tasks/sources/snap-src",
            json=_snap_body(
                base_tasks,
                snap_id="s1",
                base_id=None,
                seq=1,
                stamp="2026-06-10T09:00:00Z",
                op="publish",
                source_gen=gen,
            ),
        ).status_code
        == 200
    )
    assert evaluator.wait_idle(timeout=5.0)

    # Add checklist on snap-0 and item_closed reminder on snap-1 (which will be removed).
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "snap-src/snap-0", "finish review")
    rem_removed = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="snap-1 gone",
        when={"condition": {"kind": "item_closed", "ref": "snap-src/snap-1"}},
    )
    updated_0 = {
        **base_tasks[0],
        "progress": "completed",
        "updated": "2026-06-10T09:05:00Z",
    }
    snap2_tasks = [updated_0, *base_tasks[1:]]
    assert (
        client.put(
            "/v1/me/tasks/sources/snap-src",
            json=_snap_body(
                snap2_tasks,
                snap_id="s2",
                base_id="s1",
                seq=2,
                stamp="2026-06-10T09:05:00Z",
                op="begin",
                removed=["snap-1"],
                source_gen=gen,
            ),
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/v1/me/tasks/sources/snap-src",
            json=_snap_body(
                snap2_tasks,
                snap_id="s2",
                base_id="s1",
                seq=2,
                stamp="2026-06-10T09:05:00Z",
                op="append",
                entries=[updated_0],
                removed=["snap-1"],
                source_gen=gen,
                chunk_index=0,
            ),
        ).status_code
        == 200
    )
    # While staging, neither done_unticked nor item_closed has fired.
    assert evaluator.wait_idle(timeout=5.0)
    assert reminders.get(RESERVED_USER_LOCAL, rem_removed.id).active is True  # type: ignore[union-attr]
    assert (
        client.put(
            "/v1/me/tasks/sources/snap-src",
            json=_snap_body(
                snap2_tasks,
                snap_id="s2",
                base_id="s1",
                seq=2,
                stamp="2026-06-10T09:05:00Z",
                op="publish",
                removed=["snap-1"],
                source_gen=gen,
            ),
        ).status_code
        == 200
    )
    assert evaluator.wait_idle(timeout=5.0)
    assert reminders.get(RESERVED_USER_LOCAL, rem_removed.id).active is False  # type: ignore[union-attr]
    snap_du = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref == "snap-src/snap-0"
    ]
    assert len(snap_du) == 1

    # Coalescing & non-blocking request path: block first background pass, send 3 rapid PUTs.
    first_entered = threading.Event()
    release_first = threading.Event()
    pass_count = 0
    orig_eval = evaluator._evaluate_batch

    def _gated_eval(batch: Any, **kwargs: Any) -> None:
        nonlocal pass_count
        pass_count += 1
        if pass_count == 1:
            first_entered.set()
            release_first.wait(timeout=5.0)
        orig_eval(batch, **kwargs)

    monkeypatch.setattr(evaluator, "_evaluate_batch", _gated_eval)

    def _burst_payload(uid: str, progress: str, updated: str) -> dict[str, Any]:
        return {
            "@type": "Group",
            "uid": "burst-group",
            "updated": updated,
            "entries": [
                {
                    "@type": "Task",
                    "uid": uid,
                    "title": f"Burst {uid}",
                    "progress": progress,
                    "updated": updated,
                    "omnigent.ai:group": {"id": proj.id, "name": proj.name},
                    "omnigent.ai:workedBy": [
                        {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                    ],
                }
            ],
        }

    # Trigger pass 1 (blocks on release_first); PUT must still return immediately.
    assert (
        client.put(
            "/v1/me/tasks/sources/burst-src",
            json=_burst_payload("b-1", "in-process", "2026-06-10T09:00:00Z"),
        ).status_code
        == 200
    )
    assert first_entered.wait(timeout=5.0)
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "burst-src/b-2", "pending item")
    # While pass 1 is blocked, send 3 rapid updates on burst-src: b-2 completed, b-3 completed,
    # then b-3 reopened (latest-wins -> b-3 must NOT fire done_unticked, b-2 MUST fire!).
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "burst-src/b-3", "reopened item")
    for payload in (
        _burst_payload("b-2", "completed", "2026-06-10T09:01:00Z"),
        _burst_payload("b-3", "completed", "2026-06-10T09:02:00Z"),
        _burst_payload("b-3", "in-process", "2026-06-10T09:03:00Z"),
    ):
        assert client.put("/v1/me/tasks/sources/burst-src", json=payload).status_code == 200

    release_first.set()
    assert evaluator.wait_idle(timeout=5.0)
    # 3 queued reports coalesced into 1 follow-up pass (total 2 passes, not 4!).
    assert pass_count == 2
    burst_du = {
        d.ref
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref and d.ref.startswith("burst-src/")
    }
    assert burst_du == {"burst-src/b-2"}
    evaluator.shutdown()


@pytest.mark.asyncio
async def test_r1_review_snapshot_retry_worker_handoff_locked_timestamp_and_tick_revalidation(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify R1 fixes: begin/publish retries, locked write ts, worker drain, tick checks."""
    from omnigent.server.attention.stall import (
        _completed_unticked_refs,
        evaluate_stalls_and_done_unticked_tick,
    )
    from omnigent.stores.task_board_snapshots import digest

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    board: TaskBoardStore = app.state.task_board_store
    att = AttentionStore("", board=board)
    hub: AttentionHub = app.state.attention_hub
    evaluator = app.state.task_board_report_evaluator

    _seed_host(db_uri, _HOST_A, "host-a")
    proj = proj_store.create(
        name="ReviewBoard",
        project_id="cccc0000000000000000000000000062",
        user_id=None,
        config={
            "orchestration": {
                "attention": {
                    "done_unticked_nudge": True,
                    "stall_after_minutes": 60,
                    "max_nudges": 2,
                }
            }
        },
    )
    sid = "88888888888888888888888888888862"
    _make_conv(conv_store, sid, host_id=_HOST_A, project_id=proj.id)
    conv_store.set_session_live_status(sid, "idle")

    # 1. PUT leaves timestamp assignment inside store.write (no pre-lock now arg).
    write_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    orig_write = board.write

    def _spy_write(*args: Any, **kwargs: Any) -> Any:
        write_calls.append((args, kwargs))
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(board, "write", _spy_write)

    def _snap_body(
        tasks: list[dict[str, Any]],
        *,
        snap_id: str,
        base_id: str | None,
        seq: int,
        stamp: str,
        op: str,
        entries: list[dict[str, Any]] | None = None,
        source_gen: str | None = None,
        chunk_index: int | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "@type": "Group",
            "uid": "r1-feed",
            "updated": stamp,
            "sequence": seq,
            "omnigent.ai:sourceDisplay": {"version": 1, "asOf": stamp, "timeZone": "UTC"},
        }
        doc = {
            "group": meta,
            "tasks": sorted(tasks, key=lambda item: item["uid"]),
            "removedUids": [],
        }
        header: dict[str, Any] = {
            "id": snap_id,
            "baseId": base_id,
            "chunkCount": 1,
            "expectedTaskCount": len(tasks),
            "contentHash": digest(doc),
            "coverageFrom": "2026-06-01",
            "coverageTo": "2026-06-30",
            "operation": op,
        }
        if source_gen is not None:
            header["sourceGeneration"] = source_gen
        if chunk_index is not None:
            header["chunkIndex"] = chunk_index
        return {
            **meta,
            "entries": list(entries or []),
            "omnigent.ai:sourceDisplay": {
                **meta["omnigent.ai:sourceDisplay"],
                "snapshot": header,
            },
        }

    # 2. begin -> append -> retry begin -> publish must NOT drop staged delta; retry publish is 0.
    task_v1 = {
        "@type": "Task",
        "uid": "r1-1",
        "title": "Retry begin task",
        "progress": "completed",
        "updated": "2026-06-10T09:00:00Z",
        "omnigent.ai:group": {"id": proj.id, "name": proj.name},
        "omnigent.ai:workedBy": [{"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}],
    }
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "r1-snap/r1-1", "verify")
    client = TestClient(app)
    begin_payload = _snap_body(
        [task_v1], snap_id="rs1", base_id=None, seq=1, stamp="2026-06-10T09:00:00Z", op="begin"
    )
    b_resp = client.put("/v1/me/tasks/sources/r1-snap", json=begin_payload)
    assert b_resp.status_code == 200
    assert len(write_calls[-1][0]) == 3 and "now" not in write_calls[-1][1]
    gen = b_resp.json()["snapshot"]["sourceGeneration"]
    assert (
        client.put(
            "/v1/me/tasks/sources/r1-snap",
            json=_snap_body(
                [task_v1],
                snap_id="rs1",
                base_id=None,
                seq=1,
                stamp="2026-06-10T09:00:00Z",
                op="append",
                entries=[task_v1],
                source_gen=gen,
                chunk_index=0,
            ),
        ).status_code
        == 200
    )
    # Replay begin after append: staged delta must survive.
    assert client.put("/v1/me/tasks/sources/r1-snap", json=begin_payload).status_code == 200
    pub_payload = _snap_body(
        [task_v1],
        snap_id="rs1",
        base_id=None,
        seq=1,
        stamp="2026-06-10T09:00:00Z",
        op="publish",
        source_gen=gen,
    )
    assert client.put("/v1/me/tasks/sources/r1-snap", json=pub_payload).status_code == 200
    assert evaluator.wait_idle(timeout=5.0)
    du = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref == "r1-snap/r1-1"
    ]
    assert len(du) == 1

    # Publish replay schedules zero additional work.
    eval_calls = 0
    orig_eval = evaluator._evaluate_batch

    def _count_eval(batch: Any, **kwargs: Any) -> None:
        nonlocal eval_calls
        eval_calls += 1
        orig_eval(batch, **kwargs)

    monkeypatch.setattr(evaluator, "_evaluate_batch", _count_eval)
    assert client.put("/v1/me/tasks/sources/r1-snap", json=pub_payload).status_code == 200
    assert evaluator.wait_idle(timeout=5.0)
    assert eval_calls == 0

    # Already-nudged item is excluded in SQL by _completed_unticked_refs.
    assert _completed_unticked_refs(board, RESERVED_USER_LOCAL) == []

    # 3. Transient failure retries once and succeeds; shutdown(wait=True) drains accepted work.
    att.checklist_add(RESERVED_USER_LOCAL, "user:local", "r1-retry/rt-1", "verify retry")
    attempts = 0

    def _flaky_eval(batch: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient db error")
        orig_eval(batch, **kwargs)

    monkeypatch.setattr(evaluator, "_evaluate_batch", _flaky_eval)
    assert (
        client.put(
            "/v1/me/tasks/sources/r1-retry",
            json={
                "@type": "Group",
                "uid": "rt-g",
                "updated": "2026-06-10T09:10:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": "rt-1",
                        "title": "Retry task",
                        "progress": "completed",
                        "updated": "2026-06-10T09:10:00Z",
                        "omnigent.ai:group": {"id": proj.id, "name": proj.name},
                        "omnigent.ai:workedBy": [
                            {"session": f"session:{sid}", "from": "2026-06-10T09:00:00Z"}
                        ],
                    }
                ],
            },
        ).status_code
        == 200
    )
    evaluator.shutdown(wait=True)
    assert attempts == 2
    rt_du = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "done_unticked" and d.ref == "r1-retry/rt-1"
    ]
    assert len(rt_du) == 1

    # 4. 60s tick caches session lookups across many open items AND revalidates items closed
    # during await owned_hosts so they are not nudged.
    monkeypatch.setattr(board, "write", orig_write)
    open_entries = [
        {
            "@type": "Task",
            "uid": f"open-{idx:02d}",
            "title": f"Open {idx}",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": proj.id, "name": proj.name},
            "omnigent.ai:owner": f"session:{sid}",
        }
        for idx in range(20)
    ]
    board.write(
        RESERVED_USER_LOCAL,
        "tick-src",
        parse_report(
            json.dumps(
                {
                    "@type": "Group",
                    "uid": "tick-g",
                    "updated": "2026-06-10T09:00:00Z",
                    "entries": open_entries,
                }
            ).encode(),
            "application/json",
            board.limits,
        ),
    )

    conv_lookups = 0
    orig_get_conv = conv_store.get_conversation

    def _counted_conv(session_id: str) -> Any:
        nonlocal conv_lookups
        conv_lookups += 1
        return orig_get_conv(session_id)

    monkeypatch.setattr(conv_store, "get_conversation", _counted_conv)

    async def _owned_hosts_closing_item(keys: Any) -> Any:
        # Close open-00 while host ownership is being resolved.
        board.write(
            RESERVED_USER_LOCAL,
            "tick-src",
            parse_report(
                json.dumps(
                    {
                        "@type": "Group",
                        "uid": "tick-g",
                        "updated": "2026-06-10T09:05:00Z",
                        "entries": [
                            {
                                **open_entries[0],
                                "progress": "completed",
                                "updated": "2026-06-10T09:05:00Z",
                            }
                        ],
                    }
                ).encode(),
                "application/json",
                board.limits,
            ),
        )
        return set(keys)

    tick_stats = await evaluate_stalls_and_done_unticked_tick(
        hub=hub,
        task_board_store=board,
        project_store=proj_store,
        conversation_store=conv_store,
        permission_store=None,
        user_preferences_store=None,
        owned_hosts=_owned_hosts_closing_item,
        target_host_key=lambda ws, target: f"{ws}:{_HOST_A}",
        now=time.time() + 7200,
    )
    # Only the 19 still-open items should be nudged; open-00 closed during owned_hosts.
    assert tick_stats["stalls_enqueued"] == 19
    stall_refs = {
        d.ref
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}")
        if d.kind == "stall" and d.ref and d.ref.startswith("tick-src/")
    }
    assert "tick-src/open-00" not in stall_refs
    assert len(stall_refs) == 19
    # Session lookups were cached per unique session (well below 20 items).
    assert conv_lookups <= 6

    # 5. Persistent failure merged with a newer pending batch preserves retry budget (bounded).
    from omnigent.server.attention.stall import SourceReportAttentionEvaluator

    eval2 = SourceReportAttentionEvaluator()
    fail_passes = 0

    def _always_fail_and_queue(batch: Any, **kwargs: Any) -> None:
        nonlocal fail_passes
        fail_passes += 1
        if fail_passes == 1:
            # Queue a second report while pass 1 is active so failure merges into pending.
            eval2.record_report_outcome(
                workspace_id=0,
                owner=RESERVED_USER_LOCAL,
                source_id="retry-cap-src",
                report=parse_report(
                    json.dumps(
                        {
                            "@type": "Group",
                            "uid": "rc-g",
                            "updated": "2026-06-10T09:11:00Z",
                            "entries": [
                                {
                                    "@type": "Task",
                                    "uid": "rc-2",
                                    "title": "RC 2",
                                    "progress": "completed",
                                    "updated": "2026-06-10T09:11:00Z",
                                }
                            ],
                        }
                    ).encode(),
                    "application/json",
                    board.limits,
                ),
                outcome=board.write(
                    RESERVED_USER_LOCAL,
                    "retry-cap-src",
                    parse_report(
                        json.dumps(
                            {
                                "@type": "Group",
                                "uid": "rc-g",
                                "updated": "2026-06-10T09:11:00Z",
                                "entries": [
                                    {
                                        "@type": "Task",
                                        "uid": "rc-2",
                                        "title": "RC 2",
                                        "progress": "completed",
                                        "updated": "2026-06-10T09:11:00Z",
                                    }
                                ],
                            }
                        ).encode(),
                        "application/json",
                        board.limits,
                    ),
                ),
                write_timestamp=time.time(),
                task_board_store=board,
                hub=hub,
                reminders=app.state.attention_reminders,
                conversation_store=conv_store,
            )
        raise RuntimeError("persistent error")

    monkeypatch.setattr(eval2, "_evaluate_batch", _always_fail_and_queue)
    first_report = parse_report(
        json.dumps(
            {
                "@type": "Group",
                "uid": "rc-g",
                "updated": "2026-06-10T09:10:00Z",
                "entries": [
                    {
                        "@type": "Task",
                        "uid": "rc-1",
                        "title": "RC 1",
                        "progress": "completed",
                        "updated": "2026-06-10T09:10:00Z",
                    }
                ],
            }
        ).encode(),
        "application/json",
        board.limits,
    )
    eval2.record_report_outcome(
        workspace_id=0,
        owner=RESERVED_USER_LOCAL,
        source_id="retry-cap-src",
        report=first_report,
        outcome=board.write(RESERVED_USER_LOCAL, "retry-cap-src", first_report),
        write_timestamp=time.time(),
        task_board_store=board,
        hub=hub,
        reminders=app.state.attention_reminders,
        conversation_store=conv_store,
    )
    assert eval2.wait_idle(timeout=5.0)
    eval2.shutdown(wait=True)
    # Pass 1 fails (retries=0 -> merges with retries=1); pass 2 fails (retries=1 -> stops).
    assert fail_passes == 2


def _linked_task_app(db_uri: str, tmp_path: Path, project_id: str) -> Any:
    app = _build_app(db_uri, tmp_path)
    app.state.project_store.create(
        name=f"Linked {project_id[-4:]}",
        project_id=project_id,
        user_id=None,
        config={"orchestration": {"attention": {"stall_after_minutes": 60, "max_nudges": 2}}},
    )
    return app


def _write_linked_task(board: TaskBoardStore, source: str, entry: dict[str, Any]) -> None:
    board.write(
        RESERVED_USER_LOCAL,
        source,
        parse_report(
            json.dumps(
                {
                    "@type": "Group",
                    "uid": f"{source}-group",
                    "updated": entry["updated"],
                    "entries": [entry],
                }
            ).encode(),
            "application/json",
            board.limits,
        ),
    )


def _stall_count(app: Any, now: float) -> int:
    board: TaskBoardStore = app.state.task_board_store
    return evaluate_stalls_for_owner(
        RESERVED_USER_LOCAL,
        hub=app.state.attention_hub,
        task_board_store=board,
        attention_store=AttentionStore("", board=board),
        project_store=app.state.project_store,
        conversation_store=app.state.conversation_store,
        now=now,
    )


def _stall_targets(app: Any, ref: str) -> list[str]:
    return [
        delivery.target
        for delivery in app.state.attention_hub.list_deliveries(RESERVED_USER_LOCAL)
        if delivery.kind == "stall" and delivery.ref == ref
    ]


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("qualified", [False, True], ids=["bare-uid", "qualified-ref"])
@pytest.mark.parametrize("restarted", [False, True], ids=["owner", "successor"])
async def test_projectless_native_task_lifecycle(
    db_uri: str, tmp_path: Path, qualified: bool, restarted: bool
) -> None:
    app = _build_app(db_uri, tmp_path)
    conversations = app.state.conversation_store
    previous = _make_conv(conversations, uuid.uuid4().hex, runner_id="example-runner")
    board: TaskBoardStore = app.state.task_board_store
    private = board.native_create(
        "other@example.test", "user:other@example.test", {"title": "Another account"}
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def call(session_id: str, action: str, **fields: object) -> dict[str, Any]:
            return json.loads(
                await execute_task_tool(
                    {"action": action, **fields}, server_client=client, conversation_id=session_id
                )
            )

        created = await call(
            previous.id,
            "create",
            title="Review tasks",
            series="Inbox",
            owner=f"session:{previous.id}",
        )
        assert "uid" in created, created
        uid = created["uid"]
        ref = f"native/{uid}" if qualified else uid
        assert "omnigent.ai:project" not in created
        assert created["omnigent.ai:group"]["name"] == "Inbox"

        listed = await call(previous.id, "list", source="native")
        assert [entry["uid"] for entry in listed["items"]] == [uid]
        updated = await call(previous.id, "update", ref=ref, title="Review open tasks")
        assert updated.get("title") == "Review open tasks", updated

        current = previous
        if restarted:
            current = _make_conv(conversations, uuid.uuid4().hex, runner_id="example-runner")
            conversations.set_labels(previous.id, {SUCCEEDED_BY_LABEL_KEY: current.id})
            conversations.update_conversation(previous.id, archived=True)
        conversations.set_session_live_status(current.id, "idle")

        listed = await call(current.id, "list", source="native")
        assert [entry["uid"] for entry in listed["items"]] == [uid]
        assert listed["items"][0]["omnigent.ai:owner"] == f"session:{previous.id}"
        private_uid = private["uid"]
        private_ref = f"native/{private_uid}" if qualified else private_uid
        for action, fields in [
            ("get", {}),
            ("update", {"title": "Unavailable"}),
            ("close", {"disposition": "done"}),
        ]:
            denied = await call(current.id, action, ref=private_ref, **fields)
            assert denied.get("status_code") == 404, denied

        fetched = await call(current.id, "get", ref=ref)
        assert fetched.get("uid") == uid, fetched
        assert fetched["title"] == "Review open tasks"
        updated = await call(current.id, "update", ref=ref, progress="in-process")
        assert updated.get("progress") == "in-process", updated

        stalled_at = time.time() + 3 * 60 * 60
        assert _stall_count(app, stalled_at) == 1
        assert _stall_targets(app, f"native/{uid}") == [f"session:{current.id}"]

        closed = await call(current.id, "close", ref=ref, disposition="done")
        assert closed.get("progress") == "completed", closed
        listed = await call(current.id, "list", source="native", state="open")
        assert listed["items"] == []
        assert _stall_count(app, stalled_at + 24 * 60 * 60) == 0
        assert _stall_targets(app, f"native/{uid}") == [f"session:{current.id}"]


@pytest.mark.parametrize(
    ("use_series_group", "worker_has_project", "stall_after_minutes"),
    [
        pytest.param(False, False, 60, id="legacy-project-group"),
        pytest.param(True, True, 60, id="external-series-with-project"),
        pytest.param(True, False, 120, id="external-series-without-project"),
    ],
)
def test_stall_fires_for_a_task_linked_only_through_a_work_span(
    db_uri: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    use_series_group: bool,
    worker_has_project: bool,
    stall_after_minutes: int,
) -> None:
    project_id = "cccc0000000000000000000000000081"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    worker = "88888888888888888888888888888881"
    _make_conv(conv_store, worker, project_id=project_id if worker_has_project else None)
    conv_store.set_session_live_status(worker, "idle")
    source = "kit-example" if use_series_group else "span-src"
    uid = "EXM-001@example" if use_series_group else "span-1"
    _write_linked_task(
        app.state.task_board_store,
        source,
        {
            "@type": "Task",
            "uid": uid,
            "title": "Worked by a session, owned by nobody",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": "EXM" if use_series_group else project_id},
            "omnigent.ai:workedBy": [{"session": worker, "from": "2026-06-10T09:00:00Z"}],
        },
    )

    base_now = time.time()
    assert _stall_count(app, base_now + (stall_after_minutes - 30) * 60) == 0
    assert _stall_count(app, base_now + (stall_after_minutes + 5) * 60) == 1
    assert _stall_targets(app, f"{source}/{uid}") == [f"session:{worker}"]
    assert "Could not evaluate stall nudge" not in caplog.text


def test_stall_waits_while_any_linked_session_works(db_uri: str, tmp_path: Path) -> None:
    project_id = "cccc0000000000000000000000000082"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    board: TaskBoardStore = app.state.task_board_store
    owner_sid = "88888888888888888888888888888882"
    worker = "88888888888888888888888888888883"
    for sid in (owner_sid, worker):
        _make_conv(conv_store, sid, project_id=project_id)
    conv_store.set_session_live_status(owner_sid, "idle")
    conv_store.set_session_live_status(worker, "running")
    entry = {
        "@type": "Task",
        "uid": "shared-1",
        "title": "Owned by one session, worked by another",
        "progress": "in-process",
        "updated": "2026-06-10T09:00:00Z",
        "omnigent.ai:group": {"id": project_id},
        "omnigent.ai:owner": f"session:{owner_sid}",
        "omnigent.ai:workedBy": [{"session": worker, "from": "2026-06-10T09:00:00Z"}],
    }
    _write_linked_task(board, "shared-src", entry)

    base_now = time.time()
    # The owner is idle, but the non-owner linked session is working: no stall.
    assert _stall_count(app, base_now + 65 * 60) == 0
    # The worker's span ended 10 minutes ago: its activity counts, so still no stall.
    conv_store.set_session_live_status(worker, "idle")
    entry["omnigent.ai:workedBy"] = [
        {"session": worker, "from": "2026-06-10T09:00:00Z", "to": _iso(base_now + 55 * 60)}
    ]
    entry["updated"] = "2026-06-10T09:01:00Z"
    _write_linked_task(board, "shared-src", entry)
    assert _stall_count(app, base_now + 65 * 60) == 0
    # Every linked session idle past the threshold: the stall fires to the owner.
    assert _stall_count(app, base_now + 120 * 60) == 1
    assert _stall_targets(app, "shared-src/shared-1") == [f"session:{owner_sid}"]


def test_stall_skips_a_shelved_task(db_uri: str, tmp_path: Path) -> None:
    project_id = "cccc0000000000000000000000000083"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    sid = "88888888888888888888888888888884"
    _make_conv(conv_store, sid, project_id=project_id)
    conv_store.set_session_live_status(sid, "idle")
    _write_linked_task(
        app.state.task_board_store,
        "shelf-src",
        {
            "@type": "Task",
            "uid": "shelf-1",
            "title": "Explicitly shelved",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "keywords": {"shelved": True},
            "omnigent.ai:group": {"id": project_id},
            "omnigent.ai:owner": f"session:{sid}",
        },
    )
    assert _stall_count(app, time.time() + 65 * 60) == 0


@pytest.mark.asyncio
async def test_stall_tick_batches_distinct_sessions_and_refreshes_after_host_check(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Sequence

    from omnigent.server.attention.stall import evaluate_stalls_and_done_unticked_tick
    from omnigent.server.auth import LEVEL_OWNER

    project_id = uuid.uuid4().hex
    app = _linked_task_app(db_uri, tmp_path, project_id)
    store: SqlAlchemyConversationStore = app.state.conversation_store
    board: TaskBoardStore = app.state.task_board_store
    ids = [uuid.uuid4().hex for _ in range(8)]
    for index, sid in enumerate(ids):
        _make_conv(store, sid, project_id=project_id)
        store.set_session_live_status(sid, "idle")
        _write_linked_task(
            board,
            f"batch-{index}",
            {
                "@type": "Task",
                "uid": "linked",
                "title": "Check session activity",
                "progress": "in-process",
                "updated": "2026-06-10T09:00:00Z",
                "omnigent.ai:group": {"id": project_id},
                "omnigent.ai:owner": f"session:{uuid.UUID(sid)}",
            },
        )

    single = Mock(wraps=store.get_conversation)
    bulk = Mock(wraps=store.get_conversations)
    monkeypatch.setattr(store, "get_conversation", single)
    monkeypatch.setattr(store, "get_conversations", bulk)
    permissions = Mock()
    permissions.list_for_session.return_value = ([], None)

    async def owned(keys: Sequence[str]) -> Sequence[str]:
        store.set_session_live_status(ids[0], "running")
        other = SimpleNamespace(level=LEVEL_OWNER, user_id="other@example.com")
        permissions.list_for_session.side_effect = lambda sid, **kw: (
            [other] if sid == ids[1] else [],
            None,
        )
        return keys

    stats = await evaluate_stalls_and_done_unticked_tick(
        hub=app.state.attention_hub,
        task_board_store=board,
        project_store=app.state.project_store,
        conversation_store=store,
        permission_store=permissions,
        user_preferences_store=None,
        owned_hosts=owned,
        target_host_key=lambda ws, target: f"{ws}:{_HOST_A}",
        now=time.time() + 7200,
    )
    assert stats["stalls_enqueued"] == len(ids) - 2
    assert _stall_targets(app, "batch-0/linked") == []
    assert _stall_targets(app, "batch-1/linked") == []
    assert [set(call.args[0]) for call in bulk.call_args_list] == [set(ids), set(ids)]
    single.assert_not_called()


@pytest.mark.asyncio
async def test_stall_tick_reads_follow_changed_rows_not_board_size(
    db_uri: str, tmp_path: Path
) -> None:
    from sqlalchemy import event

    from omnigent.db.db_models import SqlTaskBoardItem
    from omnigent.server.attention.stall import (
        StallCandidateIndex,
        evaluate_stalls_and_done_unticked_tick,
    )

    project_id = "cccc0000000000000000000000000084"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    board: TaskBoardStore = app.state.task_board_store
    sid = "88888888888888888888888888888885"
    _make_conv(conv_store, sid, project_id=project_id)
    conv_store.set_session_live_status(sid, "idle")
    _write_linked_task(
        board,
        "cost-src",
        {
            "@type": "Task",
            "uid": "linked-1",
            "title": "The one linked task",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": project_id},
            "omnigent.ai:workedBy": [{"session": sid, "from": "2026-06-10T09:00:00Z"}],
        },
    )
    # No commit-lag overlap, so a steady tick re-reads nothing written before the previous one.
    index = StallCandidateIndex(overlap_seconds=0.0)

    async def owned(keys: Any) -> Any:
        return set(keys)

    async def tick() -> dict[str, int]:
        return await evaluate_stalls_and_done_unticked_tick(
            hub=app.state.attention_hub,
            task_board_store=board,
            project_store=app.state.project_store,
            conversation_store=conv_store,
            permission_store=None,
            user_preferences_store=None,
            owned_hosts=owned,
            target_host_key=lambda ws, target: f"{ws}:{_HOST_A}",
            now=time.time(),
            candidate_index=index,
        )

    engine = get_or_create_engine(db_uri)

    async def measured_tick() -> tuple[int, int]:
        counts = {"statements": 0, "rows": 0}

        def on_statement(*_: Any) -> None:
            counts["statements"] += 1

        def on_load(*_: Any) -> None:
            counts["rows"] += 1

        event.listen(engine, "before_cursor_execute", on_statement)
        event.listen(SqlTaskBoardItem, "load", on_load)
        try:
            await tick()
        finally:
            event.remove(engine, "before_cursor_execute", on_statement)
            event.remove(SqlTaskBoardItem, "load", on_load)
        return counts["statements"], counts["rows"]

    await tick()
    small = await measured_tick()
    # 2,000 unrelated rows: open tasks no session works on and closed tasks.
    stamp = "2026-06-10T09:00:00Z"
    for name, progress in (("idle-src", "needs-action"), ("closed-src", "completed")):
        _write_entries = [
            {
                "@type": "Task",
                "uid": f"{name}-{index_:04d}",
                "title": f"Unrelated {index_}",
                "progress": progress,
                "updated": stamp,
            }
            for index_ in range(1000)
        ]
        board.write(
            RESERVED_USER_LOCAL,
            name,
            parse_report(
                json.dumps(
                    {
                        "@type": "Group",
                        "uid": f"{name}-g",
                        "updated": stamp,
                        "entries": _write_entries,
                    }
                ).encode(),
                "application/json",
                board.limits,
            ),
        )
    await tick()  # absorbs the new rows once, as any change is absorbed
    large = await measured_tick()
    # A steady tick reads only the linked candidate: to pick its session, then to revalidate.
    assert small[1] == 2
    assert large == small


def test_stall_targets_the_most_recently_working_span_session(db_uri: str, tmp_path: Path) -> None:
    project_id = "cccc0000000000000000000000000085"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    earlier = "88888888888888888888888888888886"
    later = "88888888888888888888888888888887"
    for sid in (earlier, later):
        _make_conv(conv_store, sid, project_id=project_id)
        conv_store.set_session_live_status(sid, "idle")
    # A source may list spans in any order; the newest work decides the target.
    _write_linked_task(
        app.state.task_board_store,
        "order-src",
        {
            "@type": "Task",
            "uid": "order-1",
            "title": "Spans out of order",
            "progress": "in-process",
            "updated": "2026-06-10T09:00:00Z",
            "omnigent.ai:group": {"id": project_id},
            "omnigent.ai:workedBy": [
                {"session": later, "from": "2026-06-10T08:00:00Z", "to": "2026-06-10T08:30:00Z"},
                {"session": earlier, "from": "2026-06-10T06:00:00Z", "to": "2026-06-10T06:30:00Z"},
            ],
        },
    )
    assert _stall_count(app, time.time() + 65 * 60) == 1
    assert _stall_targets(app, "order-src/order-1") == [f"session:{later}"]


def test_stall_skips_only_the_item_with_an_unreadable_time(db_uri: str, tmp_path: Path) -> None:
    project_id = "cccc0000000000000000000000000086"
    app = _linked_task_app(db_uri, tmp_path, project_id)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    board: TaskBoardStore = app.state.task_board_store
    sid = "88888888888888888888888888888888"
    _make_conv(conv_store, sid, project_id=project_id)
    conv_store.set_session_live_status(sid, "idle")
    base = {
        "progress": "in-process",
        "omnigent.ai:source": "direct-src",
        "omnigent.ai:group": {"id": project_id},
        "omnigent.ai:owner": f"session:{sid}",
    }
    items = [
        {**base, "uid": "bad", "title": "Bad time", "updated": "not a time"},
        {**base, "uid": "good", "title": "Good time", "updated": "2026-06-10T09:00:00Z"},
    ]
    assert (
        evaluate_stalls_for_owner(
            RESERVED_USER_LOCAL,
            hub=app.state.attention_hub,
            task_board_store=board,
            attention_store=AttentionStore("", board=board),
            project_store=app.state.project_store,
            conversation_store=conv_store,
            open_items=items,
            now=time.time() + 65 * 60,
        )
        == 1
    )
    assert _stall_targets(app, "direct-src/good") == [f"session:{sid}"]


def test_stall_activity_counts_both_ends_of_a_work_span() -> None:
    from omnigent.server.attention.stall import _span_activity

    # A source may send an end earlier than the start; the later of the two still counts.
    item = {
        "omnigent.ai:workedBy": [
            {"session": "s1", "from": "2026-06-10T09:00:00Z", "to": "2026-06-10T08:00:00Z"}
        ]
    }
    assert _span_activity(item) == datetime(2026, 6, 10, 9, tzinfo=UTC).timestamp()


@pytest.mark.asyncio
async def test_reminder_who_what_how_and_receipt_lifecycle(db_uri: str, tmp_path: Path) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    inbox_store = SqlAlchemyInboxItemStore(db_uri)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders

    _seed_host(db_uri, _HOST_A, "host-a")
    sender_sid = "111111111111111111111111111111a1"
    worker_sid = "222222222222222222222222222222b2"
    coord_sid = "333333333333333333333333333333c3"
    project = proj_store.create(
        name="Alpha",
        project_id="cccc0000000000000000000000000099",
        config={"orchestration": {"attention": {"coordinator_session_id": coord_sid}}},
        user_id=None,
    )
    _make_conv(conv_store, sender_sid, runner_id="runner-test", project_id=project.id)
    _make_conv(conv_store, worker_sid, runner_id="runner-test", project_id=project.id)
    _make_conv(conv_store, coord_sid, runner_id="runner-test", project_id=project.id)

    client = TestClient(app, client=("127.0.0.1", 50000))
    fire_at = _utc(9, 10)

    # Reject session_queue channel when target is user.
    bad = client.post(
        "/v1/me/schedule/reminders",
        json={
            "target": "user",
            "text": "invalid channel",
            "when": {"at": fire_at},
            "action": "review_close",
            "channel": "session_queue",
        },
    )
    assert bad.status_code == 422

    # 1. Sender -> project coordinator via session_queue with review_close + 120m confirm.
    created_coord = client.post(
        "/v1/me/schedule/reminders",
        headers={ORCHESTRATION_SOURCE_HEADER: sender_sid},
        json={
            "target": f"coordinator:{project.id}",
            "ref": "native/t-1",
            "text": "Check test results and close if green",
            "when": {"at": fire_at},
            "action": "review_close",
            "channel": "session_queue",
            "confirm_after_minutes": 120,
        },
    )
    assert created_coord.status_code == 200, created_coord.text
    coord_rem = created_coord.json()["reminder"]
    assert coord_rem["target"] == f"coordinator:{project.id}"
    assert coord_rem["action"] == "review_close"
    assert coord_rem["channel"] == "session_queue"
    assert coord_rem["confirm_after_minutes"] == 120
    assert coord_rem["when"] == {"at": fire_at}

    # 2. User -> worker via inbox channel (delivers to user inbox with formatted action).
    created_inbox = client.post(
        "/v1/me/schedule/reminders",
        json={
            "target": f"session:{worker_sid}",
            "ref": "native/t-2",
            "text": "Verify checklist items",
            "when": {"at": fire_at},
            "action": "check_checklist",
            "channel": "inbox",
            "confirm_after_minutes": 60,
        },
    )
    assert created_inbox.status_code == 200, created_inbox.text
    inbox_rem = created_inbox.json()["reminder"]
    assert inbox_rem["channel"] == "inbox"

    # 3. User -> user via daily_digest channel (folds into digest, no immediate wake).
    created_digest = client.post(
        "/v1/me/schedule/reminders",
        json={
            "target": "user",
            "ref": "native/t-3",
            "text": "Review weekly backlog",
            "when": {"at": fire_at},
            "action": "continue_next",
            "channel": "daily_digest",
        },
    )
    assert created_digest.status_code == 200, created_digest.text
    digest_rem = created_digest.json()["reminder"]
    assert digest_rem["channel"] == "daily_digest"

    posted: list[tuple[str, SessionEventInput]] = []

    async def true_state(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    async def post_event(
        _req: Any, session_id: str, body: SessionEventInput, **_kw: Any
    ) -> dict[str, Any]:
        posted.append((session_id, body))
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        task_board_store=app.state.task_board_store,
        project_store=proj_store,
        true_state=true_state,
        post_event=post_event,
    )

    # Tick at 09:30: coordinator fires to coord_sid; inbox delivers to user inbox;
    # daily_digest reminder enqueues a mode='digest' row without waking or posting to inbox.
    stats = await dispatcher.tick(_utc(9, 30))
    assert stats["reminders_fired"] == 3
    assert len(posted) == 1
    assert posted[0][0] == coord_sid
    wake_text = posted[0][1].data["content"][0]["text"]
    assert "Review & close" in wake_text
    assert "Check test results and close if green" in wake_text
    assert "(delivery_id:" in wake_text

    # Coordinator delivery got a one-shot receipt_timeout scheduled at 09:30 + 120m = 11:30.
    coord_deliveries = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{coord_sid}", states={"delivered"}
    )
    assert len(coord_deliveries) == 1
    coord_delivery = coord_deliveries[0]
    timeout_row = hub.get_by_dedupe_key(
        RESERVED_USER_LOCAL, f"receipt_timeout:{coord_delivery.id}"
    )
    assert timeout_row is not None
    assert timeout_row.state == "pending"
    assert timeout_row.due_at == pytest.approx(_utc(11, 30))

    # Daily digest reminder is pending in mode='digest' and rendered into digest preview.
    digest_pending = hub.list_deliveries(
        RESERVED_USER_LOCAL, target="user", states={"pending"}, mode="digest"
    )
    assert len(digest_pending) == 1
    assert digest_pending[0].reminder_id == digest_rem["id"]
    from omnigent.server.attention.digests import render_digest
    from omnigent.server.task_board.settings import DigestSettings

    rendered = render_digest(
        RESERVED_USER_LOCAL,
        DigestSettings.model_validate(
            {
                "id": "daily-1",
                "name": "Morning digest",
                "schedule": {"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", "timezone": "UTC"},
                "include": ["starred"],
                "target": "user",
            }
        ),
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        project_store=proj_store,
        hub=hub,
        now=_utc(9, 30),
    )
    assert rendered.empty is False
    assert rendered.would_send is True
    assert "Review weekly backlog" in rendered.body_md
    assert digest_pending[0].id in rendered.digest_reminder_ids

    # Inbox reminder delivered with action prefix and scheduled its own 60m timeout (10:30).
    inbox_deliveries = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target="user", states={"delivered"})
        if d.reminder_id == inbox_rem["id"]
    ]
    assert len(inbox_deliveries) == 1
    inbox_delivery = inbox_deliveries[0]
    assert "Check checklist" in inbox_delivery.text
    inbox_timeout = hub.get_by_dedupe_key(
        RESERVED_USER_LOCAL, f"receipt_timeout:{inbox_delivery.id}"
    )
    assert inbox_timeout is not None
    assert inbox_timeout.state == "pending"

    # Coordinator session sends a 'done' receipt via REST (same route sys_schedule receipt calls).
    rcpt_resp = client.post(
        "/v1/me/schedule/reminders/receipt",
        headers={ORCHESTRATION_SOURCE_HEADER: coord_sid},
        json={
            "delivery_id": coord_delivery.id,
            "status": "done",
            "note": "Tests green, task closed",
        },
    )
    assert rcpt_resp.status_code == 200, rcpt_resp.text
    receipt = rcpt_resp.json()["receipt"]
    assert receipt["status"] == "done"
    assert receipt["note"] == "Tests green, task closed"
    assert receipt["sender"] == f"session:{sender_sid}"
    assert receipt["sender_notified"] is True

    # Timeout for coordinator delivery was cancelled on receipt.
    timeout_after = hub.get_by_dedupe_key(
        RESERVED_USER_LOCAL, f"receipt_timeout:{coord_delivery.id}"
    )
    assert timeout_after is not None
    assert timeout_after.state == "cancelled"

    # Sender session receives a 'receipt' delivery on the next window tick.
    sender_receipts = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{sender_sid}", states={"pending"}
    )
    assert len(sender_receipts) == 1
    assert sender_receipts[0].kind == "receipt"
    assert "done" in sender_receipts[0].text
    assert "Tests green, task closed" in sender_receipts[0].text

    # Meanwhile, inbox_delivery gets NO receipt by 10:35 -> timeout fires and surfaces in schedule.
    await dispatcher.tick(_utc(10, 35))
    sched_after_timeout = client.get("/v1/me/schedule?include_inactive=true&include_history=true")
    assert sched_after_timeout.status_code == 200
    sched_data = sched_after_timeout.json()
    unconfirmed = sched_data.get("unconfirmed_deliveries") or []
    assert any(u["delivery_id"] == inbox_delivery.id for u in unconfirmed)
    coord_rem_row = next(r for r in sched_data["reminders"] if r["id"] == coord_rem["id"])
    assert coord_rem_row["last_receipt"]["status"] == "done"

    # User snoozes the unconfirmed inbox delivery for 60m -> clears unconfirmed and re-queues.
    snooze_resp = client.post(
        "/v1/me/schedule/reminders/receipt",
        json={
            "delivery_id": inbox_delivery.id,
            "status": "snoozed",
            "snooze_minutes": 60,
        },
    )
    assert snooze_resp.status_code == 200, snooze_resp.text
    snooze_receipt = snooze_resp.json()["receipt"]
    assert snooze_receipt["status"] == "snoozed"
    assert snooze_receipt["snooze_delivery_id"] is not None
    sched_after_snooze = client.get("/v1/me/schedule?include_inactive=true&include_history=true")
    assert not any(
        u["delivery_id"] == inbox_delivery.id
        for u in (sched_after_snooze.json().get("unconfirmed_deliveries") or [])
    )


def test_reminder_fire_and_receipt_cost_flat_with_2000_unrelated_rows(
    tmp_path: Path,
) -> None:
    from sqlalchemy import event

    from omnigent.db.db_models import (
        SqlAttentionDelivery,
        SqlAttentionReminder,
        SqlTaskBoardAttentionEvent,
    )

    def _measure(seed_count: int, inactive_count: int, name: str) -> tuple[int, int, int, int]:
        uri = f"sqlite:///{tmp_path / f'{name}.db'}"
        app = _build_app(uri, tmp_path / name)
        hub: AttentionHub = app.state.attention_hub
        reminders: ReminderStore = app.state.attention_reminders
        now = _utc(10, 0)

        # Seed unrelated attention events, PENDING deliveries (to expose scans), and inactive rems.
        with hub._writes("seed_unrelated") as session:
            for idx in range(seed_count):
                session.add(
                    SqlTaskBoardAttentionEvent(
                        workspace_id=0,
                        owner_id=RESERVED_USER_LOCAL,
                        ref=f"native/unrelated-{idx}",
                        event_id=f"ev-{idx}",
                        time=now - 3600,
                        actor="user:local",
                        kind="star",
                        payload={"star": 1},
                    )
                )
                session.add(
                    SqlAttentionDelivery(
                        workspace_id=0,
                        id=f"dlv-unrel-{idx}",
                        owner_id=RESERVED_USER_LOCAL,
                        target="user",
                        kind="reminder",
                        ref=f"native/unrelated-{idx}",
                        dedupe_key=f"unrelated:{idx}",
                        text="Unrelated pending delivery",
                        due_at=now + 7200,
                        window_at=now + 7200,
                        urgency="normal",
                        mode="wake",
                        state="pending",
                        attempts=0,
                        next_attempt_at=now + 7200,
                        created_actor="user:local",
                        created_at=now - 60,
                        updated_at=now - 60,
                    )
                )
            for idx in range(inactive_count):
                session.add(
                    SqlAttentionReminder(
                        workspace_id=0,
                        id=f"r-inact-{idx}",
                        owner_id=RESERVED_USER_LOCAL,
                        target="user",
                        ref=f"native/inact-{idx}",
                        text="Old inactive reminder",
                        when={"at": now - 86400},
                        next_due_at=None,
                        active=False,
                        created_actor="user:local",
                        created_at=now - 86400,
                        updated_at=now - 86400,
                    )
                )

        rem = reminders.create(
            RESERVED_USER_LOCAL,
            "user:local",
            target="user",
            ref="native/target-item",
            text="Check build",
            when={"at": now},
            action="review_close",
            channel="inbox",
            confirm_after_minutes=120,
            now=now - 60,
        )
        client = TestClient(app)

        queries: list[str] = []

        def _before_exec(_conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
            queries.append(stmt)

        event.listen(reminders._engine, "before_cursor_execute", _before_exec)
        try:
            queries.clear()
            delivery = reminders.advance_and_enqueue(rem, now=now)
            assert delivery is not None
            fire_stmts = len(queries)

            # Deliver via hub finalization (atomically stores last_delivery_id + receipt_timeout).
            tok, leased = hub.claim_group(
                0, [delivery.id], lease_owner="test-worker", lease_seconds=60, now=now
            )
            assert len(leased) == 1
            assert (
                hub.finalize(
                    [delivery.id],
                    tok,
                    True,
                    now=now,
                    on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
                        s, rows, now=now
                    ),
                )
                == 1
            )

            queries.clear()
            receipt = reminders.record_receipt(
                RESERVED_USER_LOCAL,
                "user:local",
                reminder_id=rem.id,
                status="seen",
                now=now + 60,
            )
            assert receipt["status"] == "seen"
            assert receipt["delivery_id"] == delivery.id
            receipt_stmts = len(queries)

            queries.clear()
            sched_resp = client.get("/v1/me/schedule")
            assert sched_resp.status_code == 200
            sched_stmts = len(queries)

            queries.clear()
            receipts = reminders.list_receipts_for_refs(
                RESERVED_USER_LOCAL, ["native/target-item"]
            )
            assert "native/target-item" in receipts
            read_stmts = len(queries)
        finally:
            event.remove(reminders._engine, "before_cursor_execute", _before_exec)
        return fire_stmts, receipt_stmts, sched_stmts, read_stmts

    small = _measure(10, 10, "cost_small")
    large = _measure(2000, 200, "cost_large")
    assert large == small

    # Also verify SQLite query plans and bounded index work for schedule deliveries,
    # due digests, and unconfirmed lookups (no full-backlog temp B-tree or time-index walk).
    plan_uri = f"sqlite:///{tmp_path / 'cost_plan.db'}"
    plan_app = _build_app(plan_uri, tmp_path / "cost_plan")
    plan_hub: AttentionHub = plan_app.state.attention_hub
    plan_rem: ReminderStore = plan_app.state.attention_reminders
    now = _utc(10, 0)
    with plan_hub._writes("seed_plan") as session:
        for idx in range(2000):
            session.add(
                SqlTaskBoardAttentionEvent(
                    workspace_id=0,
                    owner_id=RESERVED_USER_LOCAL,
                    ref=f"native/plan-ev-{idx}",
                    event_id=f"pev-{idx}",
                    time=now - idx,
                    actor="user:local",
                    kind="star",
                    payload={"star": 1},
                )
            )
            session.add(
                SqlAttentionDelivery(
                    workspace_id=0,
                    id=f"dlv-plan-{idx:04d}",
                    owner_id=RESERVED_USER_LOCAL,
                    target="user",
                    kind="reminder",
                    ref=f"native/plan-{idx}",
                    dedupe_key=f"plan:{idx}",
                    text="Queued reminder",
                    due_at=now + 3600 + idx,
                    window_at=now + 3600 + idx,
                    urgency="normal",
                    mode="digest" if idx % 2 == 0 else "wake",
                    state="pending",
                    attempts=0,
                    next_attempt_at=now + 3600 + idx,
                    created_actor="user:local",
                    created_at=now - 60,
                    updated_at=now - 60,
                )
            )

    plans: list[tuple[str, list[str]]] = []

    def _capture_plan(conn: Any, _cursor: Any, stmt: str, params: Any, *_args: Any) -> None:
        if not stmt.lstrip().upper().startswith("SELECT"):
            return
        raw_cur = conn.connection.cursor()
        try:
            plan_rows = raw_cur.execute(f"EXPLAIN QUERY PLAN {stmt}", params).fetchall()
            plans.append((stmt, [str(row[-1]) for row in plan_rows]))
        finally:
            raw_cur.close()

    event.listen(plan_hub._engine, "before_cursor_execute", _capture_plan)
    try:
        plans.clear()
        assert plan_hub.list_pending_digest_deliveries(RESERVED_USER_LOCAL, "user", now=now) == []
        digest_plans = [detail for _s, details in plans for detail in details]
        assert any("ix_attention_deliveries_caps" in d for d in digest_plans), digest_plans
        assert not any("TEMP B-TREE" in d for d in digest_plans), digest_plans

        plans.clear()
        assert plan_rem.list_unconfirmed_deliveries(RESERVED_USER_LOCAL) == []
        unconf_plans = [detail for _s, details in plans for detail in details]
        assert not any("ix_task_board_attention_events_time" in d for d in unconf_plans), (
            unconf_plans
        )
        assert not any("TEMP B-TREE" in d for d in unconf_plans), unconf_plans

        plans.clear()
        got = plan_hub.list_deliveries(
            RESERVED_USER_LOCAL, states={"pending", "leased", "expired", "failed"}, limit=200
        )
        assert len(got) == 200
        sched_plans = [detail for _s, details in plans for detail in details]
        assert not any("TEMP B-TREE" in d for d in sched_plans), sched_plans
    finally:
        event.remove(plan_hub._engine, "before_cursor_execute", _capture_plan)


@pytest.mark.asyncio
async def test_sys_schedule_receipt_action_validation_and_dispatch(
    db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders
    sid = "444444444444444444444444444444d4"
    _make_conv(conv_store, sid, runner_id="runner-test")
    rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        ref="native/t-rcpt",
        text="Ack me",
        when={"at": _utc(10, 0)},
        action="answer_question",
        channel="session_queue",
        now=_utc(9, 0),
    )
    deliv = reminders.advance_and_enqueue(rem, now=_utc(10, 0))
    assert deliv is not None
    tok, _leased = hub.claim_group(
        0, [deliv.id], lease_owner="w1", lease_seconds=60, now=_utc(10, 0)
    )
    assert (
        hub.finalize(
            [deliv.id],
            tok,
            True,
            now=_utc(10, 0),
            on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
                s, rows, now=_utc(10, 0)
            ),
        )
        == 1
    )

    assert (
        validate_schedule_arguments(
            {"action": "receipt", "reminder_id": rem.id, "status": "seen", "note": "On it"}
        )
        == "receipt"
    )
    with pytest.raises(ValueError, match="delivery_id or reminder_id"):
        validate_schedule_arguments({"action": "receipt", "status": "seen"})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        raw = await _execute_schedule(
            {"action": "receipt", "reminder_id": rem.id, "status": "seen", "note": "On it"},
            client,
            sid,
        )
    parsed = json.loads(raw)
    assert parsed["receipt"]["status"] == "seen"
    assert parsed["receipt"]["note"] == "On it"
    assert parsed["receipt"]["reminder_id"] == rem.id
    assert parsed["receipt"]["delivery_id"] == deliv.id


@pytest.mark.asyncio
async def test_r1_review_coordinator_occurrence_receipt_digest_and_channel_patch(
    db_uri: str, tmp_path: Path
) -> None:
    from omnigent.server.attention.digests import MAX_DIGEST_INBOX_BODY_BYTES, _run_one_digest
    from omnigent.server.auth import scope_allows
    from omnigent.server.task_board.models import ReportError
    from omnigent.server.task_board.settings import DigestSettings, PersonalAttentionSettings
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    inbox_store = SqlAlchemyInboxItemStore(db_uri)
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders

    _seed_host(db_uri, _HOST_A, "host-a")
    acct_owner = "user:acct-owner"
    coord_sid = "555555555555555555555555555555e5"
    watched_sid = "666666666666666666666666666666f6"
    _make_conv(conv_store, coord_sid, host_id=_HOST_A, runner_id="runner-a")
    _make_conv(conv_store, watched_sid, runner_id="runner-a")
    acct_proj = proj_store.create(
        name="AcctProj",
        project_id="dddd0000000000000000000000000088",
        config={"orchestration": {"attention": {"coordinator_session_id": coord_sid}}},
        user_id=acct_owner,
    )
    local_proj = proj_store.create(
        name="LocalProj",
        project_id="dddd0000000000000000000000000077",
        config={"orchestration": {"attention": {"coordinator_session_id": coord_sid}}},
        user_id=None,
    )

    # 1. Host lookup resolves account-owned coordinator project & inbox channel routes locally.
    posted: list[tuple[str, SessionEventInput]] = []

    async def true_state(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    async def post_event(
        _req: Any, session_id: str, body: SessionEventInput, **_kw: Any
    ) -> dict[str, Any]:
        posted.append((session_id, body))
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=prefs_store,
        task_board_store=app.state.task_board_store,
        project_store=proj_store,
        true_state=true_state,
        post_event=post_event,
    )
    from omnigent.server.attention.dispatcher import host_ownership_key

    assert dispatcher._target_host_key(
        0, f"coordinator:{acct_proj.id}", owner_id=acct_owner
    ) == host_ownership_key(0, _HOST_A)
    assert dispatcher._target_host_key(
        0, f"coordinator:{acct_proj.id}", owner_id=acct_owner, channel="inbox"
    ) == host_ownership_key(0, None)

    # Archive hook in app.py passes project_store -> fires directly to live coordinator.
    arch_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"coordinator:{local_proj.id}",
        text="Watched session archived",
        when={"condition": {"kind": "session_archived", "session": watched_sid}},
        now=_utc(9, 0),
    )
    conv_store.update_conversation(watched_sid, archived=True)
    arch_deliveries = [
        d
        for d in hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{coord_sid}")
        if d.reminder_id == arch_rem.id
    ]
    assert len(arch_deliveries) == 1

    # 2. Occurrence-scoped receipts: reject pending/non-reminder/mismatched/cross-owner;
    #    acknowledging D2 leaves D1 timeout pending; snooze on coordinator preserves coord target.
    recurring = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"coordinator:{local_proj.id}",
        ref="native/rec-1",
        text="Recurring check",
        when={"every_minutes": 60},
        confirm_after_minutes=120,
        now=_utc(9, 0),
    )
    # Undelivered reminder rejected on reminder_id shorthand.
    with pytest.raises(ReportError) as exc_undeliv:
        reminders.record_receipt(
            RESERVED_USER_LOCAL, "user:local", reminder_id=recurring.id, status="seen"
        )
    assert exc_undeliv.value.status == 409

    # Non-reminder (star) delivery rejected even if delivered.
    star_d = hub.enqueue(
        RESERVED_USER_LOCAL,
        target="user",
        kind="star",
        text="Star notice",
        created_actor="system",
        now=_utc(9, 0),
    )
    tok_s, _ = hub.claim_group(0, [star_d.id], lease_owner="w", lease_seconds=60, now=_utc(9, 0))
    hub.finalize([star_d.id], tok_s, True, now=_utc(9, 0))
    with pytest.raises(ReportError, match="reminder or condition"):
        reminders.record_receipt(
            RESERVED_USER_LOCAL, "user:local", delivery_id=star_d.id, status="seen"
        )

    # Fire & deliver two occurrences D1 and D2 of recurring reminder.
    d1 = reminders.advance_and_enqueue(
        recurring, now=_utc(10, 0), delivery_target=f"session:{coord_sid}"
    )
    assert d1 is not None
    # Pending D1 rejected before delivery.
    with pytest.raises(ReportError) as exc_pend:
        reminders.record_receipt(
            RESERVED_USER_LOCAL, "user:local", delivery_id=d1.id, status="seen"
        )
    assert exc_pend.value.status == 409

    t1, _ = hub.claim_group(0, [d1.id], lease_owner="w", lease_seconds=60, now=_utc(10, 0))
    hub.finalize(
        [d1.id],
        t1,
        True,
        now=_utc(10, 0),
        on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
            s, rows, now=_utc(10, 0)
        ),
    )
    rec_after_1 = reminders.get(RESERVED_USER_LOCAL, recurring.id)
    assert rec_after_1 is not None
    d2 = reminders.advance_and_enqueue(
        rec_after_1, now=_utc(11, 0), delivery_target=f"session:{coord_sid}"
    )
    assert d2 is not None
    t2, _ = hub.claim_group(0, [d2.id], lease_owner="w", lease_seconds=60, now=_utc(11, 0))
    hub.finalize(
        [d2.id],
        t2,
        True,
        now=_utc(11, 0),
        on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
            s, rows, now=_utc(11, 0)
        ),
    )

    # Cross-owner receipt attempt denied (404) & tasks key scope denies receipt route.
    with pytest.raises(ReportError) as exc_cross:
        reminders.record_receipt("user:other", "user:other", delivery_id=d2.id, status="seen")
    assert exc_cross.value.status == 404
    assert scope_allows("tasks", "POST", "/v1/me/schedule/reminders/receipt") is False

    # Snooze via reminder_id resolves to D2 only, leaves D1 timeout pending, keeps coord target.
    rcpt_d2 = reminders.record_receipt(
        RESERVED_USER_LOCAL,
        "user:local",
        reminder_id=recurring.id,
        status="snoozed",
        snooze_minutes=60,
        conversation_store=conv_store,
        project_store=proj_store,
        now=_utc(11, 5),
    )
    assert rcpt_d2["delivery_id"] == d2.id
    to1 = hub.get_by_dedupe_key(RESERVED_USER_LOCAL, f"receipt_timeout:{d1.id}")
    to2 = hub.get_by_dedupe_key(RESERVED_USER_LOCAL, f"receipt_timeout:{d2.id}")
    assert to1 is not None and to1.state == "pending"
    assert to2 is not None and to2.state == "cancelled"
    snooze_d = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{coord_sid}", states={"pending"}
    )
    assert any(d.id == rcpt_d2["snooze_delivery_id"] for d in snooze_d)

    # 3. Legacy target-only PATCH recomputes inherited channel vs preserves explicit channel.
    inferred_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target="user",
        text="Inferred channel",
        when={"at": _utc(15, 0)},
        now=_utc(9, 0),
    )
    assert inferred_rem.channel == "inbox"
    moved_inferred = reminders.update(
        RESERVED_USER_LOCAL, inferred_rem.id, target=f"session:{coord_sid}", now=_utc(9, 1)
    )
    assert moved_inferred.channel == "session_queue"

    explicit_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target="user",
        text="Explicit inbox",
        when={"at": _utc(15, 0)},
        channel="inbox",
        now=_utc(9, 0),
    )
    moved_explicit = reminders.update(
        RESERVED_USER_LOCAL, explicit_rem.id, target=f"session:{coord_sid}", now=_utc(9, 1)
    )
    assert moved_explicit.channel == "inbox"

    # 4. Daily digest: future snoozed excluded; overflow stays pending; session digest starts
    #    receipt_timeout only when wake is accepted.
    future_dig = hub.enqueue(
        RESERVED_USER_LOCAL,
        target="user",
        kind="reminder",
        text="Future snoozed digest item",
        due_at=_utc(14, 0),
        mode="digest",
        created_actor="user:local",
        now=_utc(9, 0),
    )
    assert not any(
        d.id == future_dig.id
        for d in hub.list_pending_digest_deliveries(RESERVED_USER_LOCAL, "user", now=_utc(10, 0))
    )

    # Fill user digest near 12 KiB so the overflow reminder does not fit and remains pending.
    big_rem_ids: list[str] = []
    for idx in range(16):
        d_item = hub.enqueue(
            RESERVED_USER_LOCAL,
            target="user",
            kind="reminder",
            text=f"Item {idx}: " + ("x" * 950),
            due_at=_utc(9, 0) + idx,
            mode="digest",
            created_actor="user:local",
            now=_utc(9, 0),
        )
        big_rem_ids.append(d_item.id)
    user_digest = DigestSettings.model_validate(
        {
            "id": "dig-cap",
            "name": "Cap digest",
            "schedule": {"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", "timezone": "UTC"},
            "include": ["starred"],
            "target": "user",
            "next_run_at": _utc(9, 0),
            "schedule_anchor_at": _utc(8, 0),
        }
    )
    sess_digest = DigestSettings.model_validate(
        {
            "id": "dig-sess",
            "name": "Session digest",
            "schedule": {"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", "timezone": "UTC"},
            "include": ["starred"],
            "target": f"session:{coord_sid}",
            "next_run_at": _utc(9, 0),
            "schedule_anchor_at": _utc(8, 0),
        }
    )
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "attention",
        PersonalAttentionSettings(digests=[user_digest, sess_digest]).model_dump(),
    )
    for did in ("dig-cap", "dig-sess"):
        prefs_store.update_digest_runtime(
            RESERVED_USER_LOCAL,
            did,
            next_run_at=_utc(9, 0),
            schedule_anchor_at=_utc(8, 0),
        )
    env_after_arm = prefs_store.get(RESERVED_USER_LOCAL)
    assert env_after_arm is not None
    personal_after_arm = PersonalAttentionSettings.model_validate(
        env_after_arm["settings"]["attention"]
    )
    user_digest_live = next(d for d in personal_after_arm.digests if d.id == "dig-cap")
    assert _run_one_digest(
        owner=RESERVED_USER_LOCAL,
        digest=user_digest_live,
        personal=personal_after_arm,
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        permission_store=None,
        project_store=proj_store,
        inbox_item_store=inbox_store,
        hub=hub,
        user_preferences_store=prefs_store,
        now=_utc(9, 5),
    )
    still_pending_user = {
        d.id
        for d in hub.list_pending_digest_deliveries(RESERVED_USER_LOCAL, "user", now=_utc(9, 5))
    }
    assert big_rem_ids[-1] in still_pending_user
    assert big_rem_ids[0] not in still_pending_user
    inbox_items, _ = inbox_store.list_for_user(RESERVED_USER_LOCAL, limit=50)
    cap_item = next(i for i in inbox_items if i.title == "Cap digest")
    assert len(cap_item.body_md.encode("utf-8")) <= MAX_DIGEST_INBOX_BODY_BYTES

    # Session digest reminder: timeout NOT scheduled until session wake is accepted.
    sess_dig_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{coord_sid}",
        ref="native/sdig-1",
        text="Session digest item",
        when={"at": _utc(9, 0)},
        channel="daily_digest",
        confirm_after_minutes=90,
        now=_utc(8, 0),
    )
    sess_dig_d = reminders.advance_and_enqueue(sess_dig_rem, now=_utc(9, 0))
    assert sess_dig_d is not None
    env_after_user_dig = prefs_store.get(RESERVED_USER_LOCAL)
    assert env_after_user_dig is not None
    personal_after_user_dig = PersonalAttentionSettings.model_validate(
        env_after_user_dig["settings"]["attention"]
    )
    sess_digest_live = next(d for d in personal_after_user_dig.digests if d.id == "dig-sess")
    assert _run_one_digest(
        owner=RESERVED_USER_LOCAL,
        digest=sess_digest_live,
        personal=personal_after_user_dig,
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        permission_store=None,
        project_store=proj_store,
        inbox_item_store=inbox_store,
        hub=hub,
        user_preferences_store=prefs_store,
        now=_utc(9, 5),
    )
    # Before wake acceptance: no receipt_timeout yet!
    assert hub.get_by_dedupe_key(RESERVED_USER_LOCAL, f"receipt_timeout:{sess_dig_d.id}") is None
    # Deliver the session digest wake via dispatcher -> timeout starts now!
    await dispatcher.tick(_utc(9, 30))
    sess_dig_to = hub.get_by_dedupe_key(RESERVED_USER_LOCAL, f"receipt_timeout:{sess_dig_d.id}")
    assert sess_dig_to is not None
    assert sess_dig_to.state == "pending"
    assert sess_dig_to.due_at == pytest.approx(_utc(11, 0))


@pytest.mark.asyncio
async def test_r2_review_fixes_receipt_pointer_digest_reservation_patch_and_conditions(
    db_uri: str, tmp_path: Path
) -> None:
    import asyncio
    from collections.abc import Sequence

    from omnigent.server.attention.conditions import evaluate_tick_conditions
    from omnigent.server.attention.digests import (
        MAX_DIGEST_SESSION_TEXT_LEN,
        _run_one_digest,
        render_digest,
    )
    from omnigent.server.attention.dispatcher import host_ownership_key
    from omnigent.server.task_board.models import ReportError
    from omnigent.server.task_board.settings import DigestSettings, PersonalAttentionSettings
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    app = _build_app(db_uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    proj_store: SqlAlchemyProjectStore = app.state.project_store
    inbox_store = SqlAlchemyInboxItemStore(db_uri)
    prefs_store = SqlAlchemyUserPreferencesStore(db_uri)
    hub: AttentionHub = app.state.attention_hub
    reminders: ReminderStore = app.state.attention_reminders

    _seed_host(db_uri, _HOST_A, "host-a")
    sid = "777777777777777777777777777777a7"
    _make_conv(conv_store, sid, host_id=_HOST_A, runner_id="runner-a")
    acct_owner = "user:r2-acct"
    acct_proj = proj_store.create(
        name="R2AcctProj",
        project_id="eeee0000000000000000000000000099",
        config={"orchestration": {"attention": {"coordinator_session_id": sid}}},
        user_id=acct_owner,
    )

    # 1. Acknowledging older occurrence D1 after D2 was delivered must NOT rewind last_delivery_id.
    rec = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        ref="native/r2-occ",
        text="Check occurrences",
        when={"every_minutes": 60},
        confirm_after_minutes=90,
        now=_utc(9, 0),
    )
    d1 = reminders.advance_and_enqueue(rec, now=_utc(10, 0))
    assert d1 is not None
    t1, _ = hub.claim_group(0, [d1.id], lease_owner="w", lease_seconds=60, now=_utc(10, 0))
    hub.finalize(
        [d1.id],
        t1,
        True,
        now=_utc(10, 0),
        on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
            s, rows, now=_utc(10, 0)
        ),
    )
    rec1 = reminders.get(RESERVED_USER_LOCAL, rec.id)
    assert rec1 is not None
    d2 = reminders.advance_and_enqueue(rec1, now=_utc(11, 0))
    assert d2 is not None
    t2, _ = hub.claim_group(0, [d2.id], lease_owner="w", lease_seconds=60, now=_utc(11, 0))
    hub.finalize(
        [d2.id],
        t2,
        True,
        now=_utc(11, 0),
        on_delivered=lambda s, rows: reminders.on_deliveries_finalized_in_session(
            s, rows, now=_utc(11, 0)
        ),
    )
    # Ack older D1 explicitly -> last_delivery_id stays D2.
    reminders.record_receipt(
        RESERVED_USER_LOCAL, "user:local", delivery_id=d1.id, status="seen", now=_utc(11, 5)
    )
    rec_after_d1 = reminders.get(RESERVED_USER_LOCAL, rec.id)
    assert rec_after_d1 is not None and rec_after_d1.last_delivery_id == d2.id
    # Subsequent reminder_id shorthand must target D2 and cancel D2's timeout.
    rcpt_short = reminders.record_receipt(
        RESERVED_USER_LOCAL, "user:local", reminder_id=rec.id, status="done", now=_utc(11, 6)
    )
    assert rcpt_short["delivery_id"] == d2.id
    to2 = hub.get_by_dedupe_key(RESERVED_USER_LOCAL, f"receipt_timeout:{d2.id}")
    assert to2 is not None and to2.state == "cancelled"

    # Legacy delivered occurrence without last_delivery_id in _meta still resolves on shorthand.
    leg_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        ref="native/r2-legacy",
        text="Legacy delivered reminder",
        when={"at": _utc(10, 0)},
        now=_utc(9, 0),
    )
    leg_d = reminders.advance_and_enqueue(leg_rem, now=_utc(10, 0))
    assert leg_d is not None
    tl, _ = hub.claim_group(0, [leg_d.id], lease_owner="w", lease_seconds=60, now=_utc(10, 0))
    # Finalize without on_delivered callback to simulate a pre-S15 delivered row.
    hub.finalize([leg_d.id], tl, True, now=_utc(10, 0))
    leg_after = reminders.get(RESERVED_USER_LOCAL, leg_rem.id)
    assert leg_after is not None and leg_after.last_delivery_id is None
    leg_rcpt = reminders.record_receipt(
        RESERVED_USER_LOCAL, "user:local", reminder_id=leg_rem.id, status="seen", now=_utc(10, 5)
    )
    assert leg_rcpt["delivery_id"] == leg_d.id

    # 2. Target-only PATCH to user must reject explicit channel="session_queue" with 422.
    exp_q = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        text="Explicit session queue",
        when={"at": _utc(16, 0)},
        channel="session_queue",
        now=_utc(9, 0),
    )
    with pytest.raises(ReportError) as exc_q:
        reminders.update(RESERVED_USER_LOCAL, exp_q.id, target="user", now=_utc(9, 1))
    assert exc_q.value.status == 422

    # 3. 1,000-char session digest reminder fits (bounded) and does not block shorter items.
    long_dig = hub.enqueue(
        RESERVED_USER_LOCAL,
        target=f"session:{sid}",
        kind="reminder",
        text="L" * 1000,
        due_at=_utc(9, 0),
        mode="digest",
        created_actor="user:local",
        now=_utc(9, 0),
    )
    short_dig = hub.enqueue(
        RESERVED_USER_LOCAL,
        target=f"session:{sid}",
        kind="reminder",
        text="Short follow-up",
        due_at=_utc(9, 1),
        mode="digest",
        created_actor="user:local",
        now=_utc(9, 0),
    )
    sess_digest = DigestSettings.model_validate(
        {
            "id": "r2-sdig",
            "name": "R2 Session Digest",
            "schedule": {"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", "timezone": "UTC"},
            "include": ["starred"],
            "target": f"session:{sid}",
            "next_run_at": _utc(9, 0),
            "schedule_anchor_at": _utc(8, 0),
        }
    )
    rendered = render_digest(
        owner=RESERVED_USER_LOCAL,
        digest=sess_digest,
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        permission_store=None,
        project_store=proj_store,
        hub=hub,
        now=_utc(9, 5),
    )
    assert len(rendered.session_text) <= MAX_DIGEST_SESSION_TEXT_LEN
    assert long_dig.id in rendered.digest_reminder_ids
    assert short_dig.id in rendered.digest_reminder_ids

    # 4. Session digest reserves folded children until parent wake accepts, releasing on failure.
    prefs_store.patch_namespace(
        RESERVED_USER_LOCAL,
        "attention",
        PersonalAttentionSettings(digests=[sess_digest]).model_dump(),
    )
    prefs_store.update_digest_runtime(
        RESERVED_USER_LOCAL, "r2-sdig", next_run_at=_utc(9, 0), schedule_anchor_at=_utc(8, 0)
    )
    sdig_rem = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{sid}",
        ref="native/r2-sdig",
        text="Folded confirm reminder",
        when={"at": _utc(9, 0)},
        channel="daily_digest",
        confirm_after_minutes=60,
        now=_utc(8, 0),
    )
    sdig_child = reminders.advance_and_enqueue(sdig_rem, now=_utc(9, 0))
    assert sdig_child is not None
    # Cancel the extra long/short test items so only sdig_child is folded.
    hub.cancel_for_reminder(RESERVED_USER_LOCAL, "nonexistent")
    with hub._writes("clear_extra_dig") as session:
        from sqlalchemy import update

        from omnigent.db.db_models import SqlAttentionDelivery

        session.execute(
            update(SqlAttentionDelivery)
            .where(SqlAttentionDelivery.id.in_([long_dig.id, short_dig.id]))
            .values(state="cancelled")
        )
    env_p = prefs_store.get(RESERVED_USER_LOCAL)
    assert env_p is not None
    pers_p = PersonalAttentionSettings.model_validate(env_p["settings"]["attention"])
    live_sd = next(d for d in pers_p.digests if d.id == "r2-sdig")
    assert _run_one_digest(
        owner=RESERVED_USER_LOCAL,
        digest=live_sd,
        personal=pers_p,
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        permission_store=None,
        project_store=proj_store,
        inbox_item_store=inbox_store,
        hub=hub,
        user_preferences_store=prefs_store,
        now=_utc(9, 5),
    )
    # While parent wake is pending, child must NOT be delivered yet (receipt rejected with 409).
    with pytest.raises(ReportError) as exc_early:
        reminders.record_receipt(
            RESERVED_USER_LOCAL, "user:local", delivery_id=sdig_child.id, status="seen"
        )
    assert exc_early.value.status == 409

    # If the parent digest wake expires, the reserved child returns to pending.
    assert hub.expire_stale(_utc(9, 5) + 48 * 3600) >= 1
    pending_again = hub.list_pending_digest_deliveries(
        RESERVED_USER_LOCAL, f"session:{sid}", now=_utc(9, 5) + 48 * 3600
    )
    assert any(d.id == sdig_child.id for d in pending_again)

    # 5. Interval & session_idle conditions pass owner_id and channel into target_host_key.
    reminders.create(
        acct_owner,
        acct_owner,
        target=f"coordinator:{acct_proj.id}",
        text="Interval coord condition",
        when={
            "condition": {"kind": "session_idle", "session": sid, "minutes": 15},
            "every_minutes": 30,
        },
        now=_utc(9, 0),
    )
    reminders.create(
        acct_owner,
        acct_owner,
        target=f"session:{sid}",
        text="Idle inbox condition",
        when={"condition": {"kind": "session_idle", "session": sid, "minutes": 15}},
        channel="inbox",
        now=_utc(9, 0),
    )
    seen_host_keys: list[tuple[str, str | None, str | None, str]] = []

    async def fake_owned(keys: Sequence[str]) -> list[str]:
        return []  # Inspect computed keys without executing evaluation.

    def spy_host_key(
        ws: int, target: str, *, owner_id: str | None = None, channel: str | None = None
    ) -> str:
        from omnigent.server.attention.dispatcher import AttentionDispatcher

        disp = AttentionDispatcher(
            hub=hub,
            reminders=reminders,
            conversation_store=conv_store,
            permission_store=None,
            inbox_item_store=inbox_store,
            user_preferences_store=prefs_store,
            task_board_store=app.state.task_board_store,
            project_store=proj_store,
            true_state=lambda _c: asyncio.sleep(0, result=("idle", True)),
            post_event=lambda *_a, **_k: asyncio.sleep(0, result={"forwarded": True}),
        )
        key = disp._target_host_key(ws, target, owner_id=owner_id, channel=channel)
        seen_host_keys.append((target, owner_id, channel, key))
        return key

    await evaluate_tick_conditions(
        now=_utc(10, 0),
        reminders=reminders,
        task_board_store=app.state.task_board_store,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=prefs_store,
        project_store=proj_store,
        target_host_key=spy_host_key,
        owned_hosts=fake_owned,
    )
    coord_key_calls = [
        k
        for t, o, c, k in seen_host_keys
        if t == f"coordinator:{acct_proj.id}" and o == acct_owner
    ]
    assert coord_key_calls == [host_ownership_key(0, _HOST_A)]
    inbox_key_calls = [
        k for t, o, c, k in seen_host_keys if t == f"session:{sid}" and c == "inbox"
    ]
    assert inbox_key_calls == [host_ownership_key(0, None)]


def test_star_and_close_grouped_native_task_without_project_through_full_app(
    db_uri: str, tmp_path: Path
) -> None:
    """Full app maps InvalidUuidError to 404; grouped projectless tasks must star and close."""
    app = _build_app(db_uri, tmp_path)
    client = TestClient(app)

    created = client.post(
        "/v1/me/tasks/native",
        json={
            "title": "Grouped task",
            "project": None,
            "group": {"id": "kit-45032f", "name": "kit release"},
        },
    )
    assert created.status_code == 200
    uid = created.json()["uid"]
    ref = f"native/{uid}"

    starred = client.patch(
        "/v1/me/tasks/attention/item",
        params={"ref": ref},
        json={"star": 1, "reason": "important"},
    )
    assert starred.status_code == 200

    att_item = client.get("/v1/me/tasks/attention/item", params={"ref": ref})
    assert att_item.status_code == 200
    att_list = client.get("/v1/me/tasks/attention")
    assert att_list.status_code == 200

    closed = client.post(
        "/v1/me/tasks/native/close",
        params={"uid": uid},
        json={"disposition": "done", "reason": "done"},
    )
    assert closed.status_code == 200
    assert closed.json()["progress"] == "completed"
