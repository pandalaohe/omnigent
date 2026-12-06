"""Tests for the attention hub dispatcher, REST routes, runtime_notice, and sys_schedule."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from omnigent.child_checkin import FollowUp, encode_followup
from omnigent.db.db_models import SqlHost
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine, make_named_managed_session_maker
from omnigent.entities import Conversation
from omnigent.errors import WrongReplicaError
from omnigent.inner._acp_omnigent_mcp import _AGY_TOOL_PRIORITY_TIERS
from omnigent.permission_tiers import (
    PermissionTier,
    ResolvedPath,
    TrustedHostContext,
    Verdict,
    adapt_tool_call,
    decide_tier,
    load_rules,
    plan_visible_tool_names,
)
from omnigent.runner.tool_dispatch import _execute_schedule, should_dispatch_locally
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.attention.dispatcher import AttentionDispatcher
from omnigent.server.attention.hub import AttentionHub
from omnigent.server.attention.reminders import ReminderStore
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.peer_sweeper import PeerSweeper
from omnigent.server.schemas import SessionEventInput
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.task_board_store import TaskBoardStore
from omnigent.tools.exposure import CORE_TOOLS
from omnigent.tools.manager import ToolManager

_HOST_A = "aaaa0000000000000000000000000001"
_HOST_B = "bbbb0000000000000000000000000002"
_PROJ_1 = "cccc0000000000000000000000000001"


def _seed_host(uri: str, host_id: str, name: str) -> None:
    engine = get_or_create_engine(uri)
    maker = make_named_managed_session_maker(engine, query_name_prefix="test_seed_host")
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
    return create_app(
        agent_store=SqlAlchemyAgentStore(uri),
        conversation_store=SqlAlchemyConversationStore(uri),
        file_store=SqlAlchemyFileStore(uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
        server_config=server_config,
    )


def _utc(hour: int, minute: int, second: int = 0, day: int = 10) -> float:
    return datetime(2026, 6, day, hour, minute, second, tzinfo=UTC).timestamp()


def _make_conv(
    store: SqlAlchemyConversationStore,
    cid: str,
    *,
    host_id: str | None = None,
    runner_id: str | None = None,
    parent_id: str | None = None,
    project_id: str | None = None,
    archived: bool = False,
    labels: dict[str, str] | None = None,
) -> Conversation:
    conv = store.create_conversation(
        kind="sub_agent" if parent_id else "default",
        title=f"Session {cid}",
        conversation_id=cid,
        host_id=host_id,
        runner_id=runner_id,
        workspace="/opt/work/project" if host_id else None,
        parent_conversation_id=parent_id,
        project_id=project_id,
        labels=labels or {},
    )
    if archived:
        store.update_conversation(cid, archived=True)
        refreshed = store.get_conversation(cid)
        assert refreshed is not None
        return refreshed
    return conv


@pytest.mark.asyncio
async def test_dispatcher_merges_window_respects_idle_gate_and_cold_decision(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'hub.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    sid = "11111111111111111111111111111111"
    _seed_host(uri, _HOST_A, "host-a")
    _make_conv(conv_store, sid, host_id=_HOST_A)

    # Three reminders at 09:05, 09:20, 09:25 -> one merged 09:30 wake.
    for m, msg in ((5, "first"), (20, "second"), (25, "third")):
        reminders.create(
            RESERVED_USER_LOCAL,
            "user:local",
            target=f"session:{sid}",
            text=msg,
            when={"at": _utc(9, m)},
            now=_utc(9, 0),
        )

    state_box = {"tuple": ("busy", True)}
    posted: list[tuple[Any, str, SessionEventInput]] = []

    async def true_state(_conv: Conversation) -> tuple[str, bool | None]:
        return state_box["tuple"]

    async def post_event(
        req: Any, session_id: str, body: SessionEventInput, **_kw: Any
    ) -> dict[str, Any]:
        posted.append((req, session_id, body))
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        true_state=true_state,
        post_event=post_event,
    )

    # Tick at 09:30 while busy: reminders fire into 09:30 slot, delivery waits (0 attempts).
    stats = await dispatcher.tick(_utc(9, 30))
    assert stats["reminders_fired"] == 3
    assert stats["batches_deferred"] == 1
    assert posted == []
    pending = hub.list_deliveries(RESERVED_USER_LOCAL, target=f"session:{sid}", states={"pending"})
    assert len(pending) == 3
    assert all(d.attempts == 0 for d in pending)

    # Cold session (idle, runner_online=False) -> non-decision wake still waits.
    state_box["tuple"] = ("idle", False)
    stats = await dispatcher.tick(_utc(9, 31))
    assert stats["batches_deferred"] == 1
    assert posted == []

    # Warm idle (idle, runner_online=True): posts ONE merged runtime_notice in queue mode.
    state_box["tuple"] = ("idle", True)
    stats = await dispatcher.tick(_utc(9, 32))
    assert stats["batches_delivered"] == 1
    assert len(posted) == 1
    req, target_sid, body = posted[0]
    assert target_sid == sid
    assert getattr(req.state, "runtime_notice", False) is True
    assert body.data["delivery_mode"] == "queue"
    text = body.data["content"][0]["text"]
    assert text.startswith("[System: attention 09:30]\n")
    assert "first" in text and "second" in text and "third" in text

    delivered = hub.list_deliveries(
        RESERVED_USER_LOCAL, target=f"session:{sid}", states={"delivered"}
    )
    assert len(delivered) == 3
    assert len({d.batch_id for d in delivered}) == 1

    # Decision wake to a cold session (idle, runner_online=False) launches it.
    state_box["tuple"] = ("idle", False)
    hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{sid}",
        "reminder",
        "decision needed now",
        due_at=_utc(9, 35),
        urgency="decision",
        now=_utc(9, 35),
    )
    stats = await dispatcher.tick(_utc(9, 35))
    assert stats["batches_delivered"] == 1
    assert len(posted) == 2
    assert "decision needed now" in posted[1][2].data["content"][0]["text"]


@pytest.mark.asyncio
async def test_dispatcher_two_replicas_host_affinity_and_wrong_replica_handback(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'replicas.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)

    parent_a = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    child_a = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    sess_b = "cccccccccccccccccccccccccccccccc"
    _seed_host(uri, _HOST_A, "host-a")
    _seed_host(uri, _HOST_B, "host-b")
    _make_conv(conv_store, parent_a, host_id=_HOST_A)
    # Child inherits host-a from parent.
    _make_conv(conv_store, child_a, host_id=None, parent_id=parent_a)
    _make_conv(conv_store, sess_b, host_id=_HOST_B)

    d_child = hub.enqueue(
        RESERVED_USER_LOCAL, f"session:{child_a}", "reminder", "for child a", due_at=_utc(10, 0)
    )
    d_b = hub.enqueue(
        RESERVED_USER_LOCAL, f"session:{sess_b}", "reminder", "for b", due_at=_utc(10, 0)
    )

    posts_a: list[str] = []
    posts_b: list[str] = []
    raise_wrong_replica = {"flag": True}

    async def idle_state(_conv: Conversation) -> tuple[str, bool | None]:
        return "idle", True

    async def post_a(_req: Any, sid: str, _body: SessionEventInput, **_kw: Any) -> dict[str, Any]:
        if raise_wrong_replica["flag"]:
            raise WrongReplicaError("moved", host_id=_HOST_B)
        posts_a.append(sid)
        return {"forwarded": True}

    async def post_b(_req: Any, sid: str, _body: SessionEventInput, **_kw: Any) -> dict[str, Any]:
        posts_b.append(sid)
        return {"forwarded": True}

    replica_a = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=idle_state,
        post_event=post_a,
        owned_hosts=AsyncMock(side_effect=lambda keys: {k for k in keys if k == _HOST_A}),
        lease_owner="replica-a",
    )
    replica_b = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=idle_state,
        post_event=post_b,
        owned_hosts=AsyncMock(side_effect=lambda keys: {k for k in keys if k in {_HOST_B, "0"}}),
        lease_owner="replica-b",
    )

    # Replica A claims child_a (inherited host-a), hits WrongReplicaError -> hands back cleanly.
    stats_a = await replica_a.tick(_utc(10, 0))
    assert stats_a["batches_handed_back"] == 1
    row_child = hub.get_delivery(RESERVED_USER_LOCAL, d_child.id)
    assert row_child is not None and row_child.state == "pending" and row_child.attempts == 0

    # Replica B claims only sess_b (host-b) and delivers it.
    stats_b = await replica_b.tick(_utc(10, 0))
    assert stats_b["batches_delivered"] == 1
    assert posts_b == [sess_b]
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_b.id).state == "delivered"  # type: ignore[union-attr]

    # Now replica A succeeds for child_a.
    raise_wrong_replica["flag"] = False
    stats_a2 = await replica_a.tick(_utc(10, 1))
    assert stats_a2["batches_delivered"] == 1
    assert posts_a == [child_a]


@pytest.mark.asyncio
async def test_dispatcher_dead_targets_successor_fallback_and_inbox_notice(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'dead.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    project_store = SqlAlchemyProjectStore(uri)
    board_store = TaskBoardStore(uri)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)

    old_sid = "11111111111111111111111111111111"
    succ_sid = "22222222222222222222222222222222"
    dead_sid = "33333333333333333333333333333333"
    coord_sid = "44444444444444444444444444444444"

    project_store.create(
        _PROJ_1,
        "Core",
        RESERVED_USER_LOCAL,
        config={"orchestration": {"attention": {"coordinator_session_id": coord_sid}}},
    )
    _make_conv(conv_store, succ_sid)
    _make_conv(conv_store, old_sid, archived=True, labels={"omnigent.succeeded_by": succ_sid})
    _make_conv(conv_store, dead_sid, archived=True)
    _make_conv(conv_store, coord_sid, project_id=_PROJ_1)
    native = board_store.native_create(
        RESERVED_USER_LOCAL,
        "user:local",
        {"title": "Ship hub", "group": {"id": _PROJ_1, "name": "Core"}},
    )
    native_ref = f"native/{native['uid']}"

    # 1. Reminder targeting old_sid -> moves to succ_sid and fires.
    r_succ = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{old_sid}",
        text="follow successor",
        when={"at": _utc(10, 0)},
        now=_utc(9, 0),
    )
    # 2. Reminder targeting dead_sid with no successor -> deactivated + 1 system Inbox item.
    r_dead = reminders.create(
        RESERVED_USER_LOCAL,
        "user:local",
        target=f"session:{dead_sid}",
        text="orphan reminder",
        when={"at": _utc(10, 0)},
        now=_utc(9, 0),
    )
    # 3. Ref-bearing delivery targeting dead_sid -> re-resolves via §2.6 coordinator to coord_sid.
    d_ref = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{dead_sid}",
        "star",
        "starred task",
        ref=native_ref,
        due_at=_utc(10, 0),
    )
    # 4. Non-ref delivery targeting dead_sid -> fails + 1 system Inbox item.
    d_plain = hub.enqueue(
        RESERVED_USER_LOCAL,
        f"session:{dead_sid}",
        "reminder",
        "no fallback",
        due_at=_utc(10, 0),
    )

    delivered_to: list[str] = []

    async def idle_state(_conv: Conversation) -> tuple[str, bool | None]:
        return "idle", True

    async def post_event(
        _req: Any, sid: str, _body: SessionEventInput, **_kw: Any
    ) -> dict[str, Any]:
        delivered_to.append(sid)
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        task_board_store=board_store,
        project_store=project_store,
        true_state=idle_state,
        post_event=post_event,
    )

    await dispatcher.tick(_utc(10, 0))
    # r_succ moved to succ_sid; r_dead deactivated; d_ref moved to coord_sid; d_plain failed.
    assert reminders.get(RESERVED_USER_LOCAL, r_succ.id).target == f"session:{succ_sid}"  # type: ignore[union-attr]
    assert reminders.get(RESERVED_USER_LOCAL, r_dead.id).active is False  # type: ignore[union-attr]
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_ref.id).target == f"session:{coord_sid}"  # type: ignore[union-attr]
    assert hub.get_delivery(RESERVED_USER_LOCAL, d_plain.id).state == "failed"  # type: ignore[union-attr]

    # Second tick delivers the moved d_ref to coord_sid.
    await dispatcher.tick(_utc(10, 1))
    assert succ_sid in delivered_to
    assert coord_sid in delivered_to

    # Exactly two system Inbox notices (r_dead and d_plain).
    inbox_items, _ = inbox_store.list_for_user(RESERVED_USER_LOCAL)
    dedupes = {item.dedupe_key for item in inbox_items}
    assert f"dead-target:reminder:{r_dead.id}" in dedupes
    assert f"dead-target:delivery:{d_plain.id}" in dedupes


@pytest.mark.asyncio
async def test_dispatcher_user_target_quiet_hours_and_inbox_delivery(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'user_target.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)

    class _Prefs:
        def get(self, _owner: str) -> dict[str, Any]:
            return {
                "settings": {
                    "attention": {
                        "timezone": "UTC",
                        "quiet_hours": {"enabled": True, "start": "22:00", "end": "08:00"},
                    }
                }
            }

    d = hub.enqueue(
        RESERVED_USER_LOCAL,
        "user",
        "reminder",
        "Morning review",
        due_at=_utc(23, 0),
        now=_utc(23, 0),
    )
    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=_Prefs(),
        true_state=AsyncMock(return_value=("idle", True)),
        post_event=AsyncMock(return_value={"forwarded": True}),
    )

    # During quiet hours (23:00): held until 08:00 next day.
    stats = await dispatcher.tick(_utc(23, 0))
    assert stats["batches_deferred"] == 1
    row = hub.get_delivery(RESERVED_USER_LOCAL, d.id)
    assert row is not None and row.state == "pending" and row.window_at == _utc(8, 0, day=11)

    # At 08:00 next day: delivered to system Inbox.
    stats2 = await dispatcher.tick(_utc(8, 0, day=11))
    assert stats2["batches_delivered"] == 1
    items, _ = inbox_store.list_for_user(RESERVED_USER_LOCAL)
    assert len(items) == 1
    assert items[0].origin == "system"
    assert "Morning review" in items[0].body_md


def test_schedule_rest_routes_merge_suggestions_tasks_scope_and_gate(
    tmp_path: Path, runtime_init: None
) -> None:
    del runtime_init
    uri = f"sqlite:///{tmp_path / 'rest.db'}"
    app = _build_app(uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    task_store: SqlAlchemyScheduledTaskStore = app.state.scheduled_task_store
    sid = "55555555555555555555555555555555"
    _make_conv(
        conv_store,
        sid,
        labels={
            "omnigent.checkin.fu.abcd1234": encode_followup(
                FollowUp("abcd1234", int(_utc(9, 15)), "Check child progress")
            )
        },
    )
    # Seed an existing sys_reminder_set task firing at 09:15 (10 min from a 09:05 reminder).
    agent = app.state.agent_store.create(
        "66666666666666666666666666666666", "helper", "/opt/work/agent"
    )
    existing_task = task_store.create(
        "99999999999999999999999999999999",
        "Old reminder",
        "Ping me about PR",
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=15;COUNT=1",
        RESERVED_USER_LOCAL,
        agent.id,
        "UTC",
        kind="reminder",
        session_mode="continue",
        session_id=sid,
    )
    assert existing_task.next_run_at is not None

    with TestClient(app) as client:
        caps = client.get("/v1/info")
        assert caps.status_code == 200
        assert caps.json()["attention_hub_enabled"] is True

        # Create reminder 10 min before existing_task -> merge_suggestions includes existing_task.
        created = client.post(
            "/v1/me/schedule/reminders",
            json={
                "target": f"session:{sid}",
                "text": "Review PR",
                "when": {"at": float(existing_task.next_run_at - 600)},
            },
        )
        assert created.status_code == 200, created.text
        payload = created.json()
        rid = payload["reminder"]["id"]
        suggestion_ids = [s["id"] for s in payload["merge_suggestions"]]
        assert existing_task.id in suggestion_ids

        # Unified schedule view includes reminder, scheduled_task (can_merge), and follow-up.
        listed = client.get("/v1/me/schedule", params={"target": f"session:{sid}"})
        assert listed.status_code == 200
        body = listed.json()
        assert body["excluded_sources"] == ["flows"]
        origins = {item["origin"] for item in body["items"]}
        assert {"attention_reminder", "scheduled_task", "child_checkin_followup"} <= origins
        st_item = next(i for i in body["items"] if i["id"] == existing_task.id)
        assert st_item["can_merge"] is True
        fu_item = next(i for i in body["items"] if i["origin"] == "child_checkin_followup")
        assert fu_item["can_merge"] is False

        # target=user must not leak session-targeted scheduled tasks.
        user_schedule = client.get("/v1/me/schedule", params={"target": "user"})
        assert user_schedule.status_code == 200
        assert all(item["origin"] != "scheduled_task" for item in user_schedule.json()["items"])

        # Update & delete reminder.
        patched = client.patch(
            "/v1/me/schedule/reminders",
            params={"id": rid},
            json={"text": "Review PR updated"},
        )
        assert patched.status_code == 200
        assert patched.json()["reminder"]["text"] == "Review PR updated"

        deleted = client.delete("/v1/me/schedule/reminders", params={"id": rid})
        assert deleted.status_code == 200
        assert deleted.json()["reminder"]["active"] is False

    # Deployment gate attention_hub: false hides routes and reports capability false.
    gated_app = _build_app(uri, tmp_path, server_config={"attention_hub": False})
    with TestClient(gated_app) as gated_client:
        assert gated_client.get("/v1/info").json()["attention_hub_enabled"] is False
        assert gated_client.get("/v1/me/schedule").status_code == 404


def test_tasks_api_key_allows_schedule_read_and_refuses_reminder_writes(tmp_path: Path) -> None:
    from omnigent.server.auth import scope_allows

    assert scope_allows("tasks", "GET", "/v1/me/schedule") is True
    assert scope_allows("tasks", "POST", "/v1/me/schedule/reminders") is False
    assert scope_allows("tasks", "PATCH", "/v1/me/schedule/reminders") is False
    assert scope_allows("tasks", "DELETE", "/v1/me/schedule/reminders") is False


@pytest.mark.asyncio
async def test_runtime_notice_skips_human_input_and_cancel_turn_recovery(tmp_path: Path) -> None:
    from omnigent.server.scheduled.fire import SCHEDULED_TASK_RUN_LABEL_KEY

    uri = f"sqlite:///{tmp_path / 'notice.db'}"
    app = _build_app(uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    sid = "77777777777777777777777777777777"
    _make_conv(
        conv_store,
        sid,
        labels={SCHEDULED_TASK_RUN_LABEL_KEY: "run-abc"},
    )
    post_event = app.state.attention_post_event
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [
                {"type": "input_text", "text": "[System: attention 09:30]\n- [reminder] hi"}
            ],
            "delivery_mode": "queue",
        },
    )

    with patch(
        "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
    ) as cancel_mock:
        req = PeerSweeper._synthetic_request(sid, app, runtime_notice=True)
        with contextlib.suppress(Exception):
            await post_event(req, sid, body, acting_user_id=RESERVED_USER_LOCAL)
        cancel_mock.assert_not_awaited()
        conv = conv_store.get_conversation(sid)
        assert conv is not None
        assert conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY) == "run-abc"

    with patch(
        "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
    ) as cancel_mock:
        req_human = PeerSweeper._synthetic_request(sid, app, runtime_notice=False)
        with contextlib.suppress(Exception):
            await post_event(req_human, sid, body, acting_user_id=RESERVED_USER_LOCAL)
        cancel_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_sys_schedule_tool_registration_permissions_catalog_and_dispatch(
    tmp_path: Path,
) -> None:
    # ToolManager registration respects tool_groups.task_board.
    default_names = {
        s["function"]["name"]
        for s in ToolManager(AgentSpec(spec_version=1, skills_filter="none")).get_tool_schemas()
    }
    off_names = {
        s["function"]["name"]
        for s in ToolManager(
            AgentSpec(
                spec_version=1,
                skills_filter="none",
                tool_groups=ToolGroupsConfig(task_board=False),
            )
        ).get_tool_schemas()
    }
    assert "sys_schedule" in default_names
    assert "sys_schedule" not in off_names
    assert should_dispatch_locally("sys_schedule")
    from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas

    assert "sys_schedule" in {s["name"] for s in build_native_relay_tool_schemas(None)}

    # AGY catalog tier: optional settings tier beside sys_keep_warm_*, never core.
    assert "sys_schedule" not in CORE_TOOLS
    last_tier = _AGY_TOOL_PRIORITY_TIERS[-1]
    assert not last_tier.core
    assert "sys_schedule" in last_tier.patterns

    # Permission tiers: list is READ; add/update/cancel are OTHER (denied in plan, allowed auto).
    assert plan_visible_tool_names(("sys_schedule",)) == ("sys_schedule",)
    rules = load_rules()
    ctx = TrustedHostContext(
        host_id="test-host",
        platform="linux",
        cwd="/opt/work/project",
        workspace="/opt/work/project",
        home="/opt/home",
        shell="sh",
        control_paths=("/opt/work/control",),
        resolver=lambda path: ResolvedPath(
            path, "directory" if path == "/opt/work/project" else "new-file"
        ),
    )

    def decide(tier: PermissionTier, args: dict[str, Any]) -> Verdict:
        intent = adapt_tool_call("sys_schedule", args, ctx)
        return decide_tier(tier, intent, rules).action

    for tier in ("ask", "plan", "accept-edits", "auto", "full"):
        assert decide(tier, {"action": "list"}) == Verdict.ALLOW
    for write_args in (
        {"action": "add", "text": "ping", "when": {"at": 1700000000}},
        {"action": "update", "id": "r-1", "text": "pong"},
        {"action": "cancel", "id": "r-1"},
    ):
        assert decide("plan", write_args) == Verdict.DENY
        assert decide("auto", write_args) == Verdict.ALLOW
        assert decide("full", write_args) == Verdict.ALLOW

    # Runner dispatch round-trip against the live ASGI app.
    uri = f"sqlite:///{tmp_path / 'dispatch.db'}"
    app = _build_app(uri, tmp_path)
    sid = "88888888888888888888888888888888"
    _make_conv(app.state.conversation_store, sid, runner_id="runner-test")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        added_raw = await _execute_schedule(
            {"action": "add", "text": "Check CI", "when": {"at": _utc(10, 0)}},
            client,
            sid,
        )
        added = json.loads(added_raw)
        assert "reminder" in added
        rid = added["reminder"]["id"]
        assert added["reminder"]["target"] == f"session:{sid}"
        assert added["reminder"]["created_actor"] == f"session:{sid}"

        listed = json.loads(
            await _execute_schedule({"action": "list", "target": f"session:{sid}"}, client, sid)
        )
        assert any(r["id"] == rid for r in listed["reminders"])

        updated = json.loads(
            await _execute_schedule(
                {"action": "update", "id": rid, "text": "Check CI v2"}, client, sid
            )
        )
        assert updated["reminder"]["text"] == "Check CI v2"

        cancelled = json.loads(
            await _execute_schedule({"action": "cancel", "id": rid}, client, sid)
        )
        assert cancelled["reminder"]["active"] is False
