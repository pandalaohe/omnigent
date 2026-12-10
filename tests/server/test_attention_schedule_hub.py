"""Tests for the attention hub dispatcher, REST routes, runtime_notice, and sys_schedule."""

from __future__ import annotations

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
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.inner._acp_omnigent_mcp import (
    _AGY_MCP_CATALOG_BUDGET_BYTES,
    _AGY_TOOL_PRIORITY_TIERS,
    _fit_agy_mcp_catalog,
)
from omnigent.permission_tiers import (
    PermissionTier,
    ResolvedPath,
    TrustedHostContext,
    Verdict,
    adapt_tool_call,
    decide_tier,
    load_rules,
)
from omnigent.permission_tiers.pi_light import plan_visible_tool_names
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


def test_tasks_api_key_allows_schedule_read_and_refuses_reminder_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import APIRouter, FastAPI, Request
    from fastapi.responses import JSONResponse

    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.api_key_store import UserApiKeyStore
    from omnigent.server.auth import AccountAuthenticationMiddleware, scope_allows
    from omnigent.server.routes.attention_schedule import add_attention_schedule_routes
    from tests.server.routes.test_usage_read_auth import _provider

    assert scope_allows("tasks", "GET", "/v1/me/schedule") is True
    assert scope_allows("tasks", "POST", "/v1/me/schedule/reminders") is False
    assert scope_allows("tasks", "PATCH", "/v1/me/schedule/reminders") is False
    assert scope_allows("tasks", "DELETE", "/v1/me/schedule/reminders") is False

    uri = f"sqlite:///{tmp_path / 'tasks-key.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    accounts = SqlAlchemyAccountStore(uri)
    accounts.create_user_with_password("owner", "synthetic-hash")
    key_store = UserApiKeyStore(uri)
    with account_authority_scope(None, None):
        _, token = key_store.create(
            "owner", name="schedule-reader", scopes=("tasks",), expires_at=None, now=1
        )
    provider = _provider()
    provider.set_account_check(accounts.accepts_generation)
    provider.set_api_key_store(key_store.resolve, key_store.touch)

    app = FastAPI()
    app.state.conversation_store = SqlAlchemyConversationStore(uri)
    app.state.scheduled_task_store = SqlAlchemyScheduledTaskStore(uri)

    @app.exception_handler(OmnigentError)
    async def _handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"code": exc.code})

    app.add_middleware(AccountAuthenticationMiddleware, auth_provider=provider)
    router = APIRouter()
    add_attention_schedule_routes(router, hub, reminders, provider)
    app.include_router(router, prefix="/v1")
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "")
    with TestClient(
        app, base_url="https://omni.example.test", headers={"Authorization": "Bearer " + token}
    ) as client:
        assert client.get("/v1/me/schedule").status_code == 200
        assert client.post(
            "/v1/me/schedule/reminders",
            json={"target": "user", "text": "denied", "when": {"at": _utc(10, 0)}},
        ).status_code in (401, 403)
        assert client.patch(
            "/v1/me/schedule/reminders", params={"id": "r-1"}, json={"text": "denied"}
        ).status_code in (401, 403)
        assert client.delete("/v1/me/schedule/reminders", params={"id": "r-1"}).status_code in (
            401,
            403,
        )


@pytest.mark.asyncio
async def test_runtime_notice_skips_human_input_and_cancel_turn_recovery(tmp_path: Path) -> None:
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.server.scheduled.fire import SCHEDULED_TASK_RUN_LABEL_KEY

    uri = f"sqlite:///{tmp_path / 'notice.db'}"
    app = _build_app(uri, tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    sid = "77777777777777777777777777777777"
    _make_conv(
        conv_store,
        sid,
        labels={SCHEDULED_TASK_RUN_LABEL_KEY: "run-abc", HOST_LOAD_LABEL: f"queued@{_HOST_A}"},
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
        ack = await post_event(req, sid, body, acting_user_id=RESERVED_USER_LOCAL)
        assert ack["queued"] is True and ack["pending_id"]
        cancel_mock.assert_not_awaited()
        conv = conv_store.get_conversation(sid)
        assert conv is not None
        assert conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY) == "run-abc"

    with patch(
        "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
    ) as cancel_mock:
        req_human = PeerSweeper._synthetic_request(sid, app, runtime_notice=False)
        ack_human = await post_event(req_human, sid, body, acting_user_id=RESERVED_USER_LOCAL)
        assert ack_human["queued"] is True and ack_human["pending_id"]
        assert cancel_mock.await_count >= 1

    # Client-authored runtime_notice=True on an ordinary Request (runtime_notice=False)
    # is stripped and DOES cancel turn recovery.
    spoof_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "spoof"}],
            "delivery_mode": "queue",
            "runtime_notice": True,
        },
    )
    with patch(
        "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
    ) as cancel_mock:
        req_spoof = PeerSweeper._synthetic_request(sid, app, runtime_notice=False)
        ack_spoof = await post_event(
            req_spoof, sid, spoof_body, acting_user_id=RESERVED_USER_LOCAL
        )
        assert ack_spoof["queued"] is True and ack_spoof["pending_id"]
        assert cancel_mock.await_count >= 1

    # Replay via StartupInputContext must NOT trust client-authored body.data["runtime_notice"].
    from starlette.datastructures import Headers

    from omnigent.server.startup_inputs import StartupInputContext

    sid2 = "77777777777777777777777777777778"
    _make_conv(conv_store, sid2, labels={SCHEDULED_TASK_RUN_LABEL_KEY: "run-def"})
    replay_body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "client authored initial input"}],
            "delivery_mode": "queue",
            "runtime_notice": True,
        },
    )
    with patch(
        "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
    ) as cancel_mock:
        replay_ctx = StartupInputContext(
            app=app,
            headers=Headers(),
            user_id=RESERVED_USER_LOCAL,
            input_id="a" * 32,
            recovery_id=None,
        )
        with pytest.raises(OmnigentError) as exc_info:
            await post_event(replay_ctx, sid2, replay_body, acting_user_id=RESERVED_USER_LOCAL)
        assert exc_info.value.code == ErrorCode.RUNNER_UNAVAILABLE
        cancel_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", ["server", "runner"])
async def test_saved_runtime_notice_replays_with_its_notice_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: str
) -> None:
    from omnigent.entities.conversation import MessageData
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

    app = _build_app(f"sqlite:///{tmp_path / 'replay.db'}", tmp_path)
    conv_store: SqlAlchemyConversationStore = app.state.conversation_store
    sid = "7777777777777777777777777777777a"
    token = "fixture-runner-token"
    _make_conv(
        conv_store,
        sid,
        runner_id=token_bound_runner_id(token),
        labels={HOST_LOAD_LABEL: f"queued@{_HOST_A}"},
    )
    request = PeerSweeper._synthetic_request(sid, app, runtime_notice=sender == "server")
    if sender == "runner":
        request.scope["headers"] = [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), token.encode())]
    text = "[System: sub-agent child finished]"
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            "runtime_notice": True,
        },
    )
    ack = await app.state.attention_post_event(
        request, sid, body, acting_user_id=RESERVED_USER_LOCAL
    )
    assert ack["queued"] is True and ack["pending_id"]
    conv_store.delete_label(sid, HOST_LOAD_LABEL)

    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    try:
        with patch(
            "omnigent.server.turn_recovery.cancel_turn_recovery", new_callable=AsyncMock
        ) as cancel_mock:
            assert await app.state.host_load_inputs.deliver_session(app, sid) == 1
        # The replay reaches the runner and the transcript as the notice it was accepted as.
        [turn] = [event for event in forwarded if text in json.dumps(event)]
        assert turn.get("runtime_notice") is True
        [saved] = [
            item
            for item in conv_store.list_items(sid).data
            if isinstance(item.data, MessageData) and text in json.dumps(item.data.content)
        ]
        assert saved.data.runtime_notice is True
        if sender == "server":
            cancel_mock.assert_not_awaited()
        assert conv_store.list_pending_inputs(sid) == []
    finally:
        await runner.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server_notice, queued", [(True, 1), (False, 1), (True, 100)], ids=["notice", "user", "full"]
)
async def test_a_saved_server_notice_leaves_an_unfinished_turn_recovery_alone(
    tmp_path: Path, server_notice: bool, queued: int
) -> None:
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        StartupInputOptions,
    )
    from omnigent.server.turn_recovery import RECOVERY_INPUT_LABEL, ensure_turn_recovery_input
    from omnigent.stores.conversation_store import MAX_PENDING_INPUTS, PENDING_INPUT_RESPONSE_ID

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'recovery.db'}")
    recovery_id = "c" * 32
    conv = store.create_conversation(agent_id="a" * 32, labels={RECOVERY_INPUT_LABEL: recovery_id})
    notice = MessageData(
        role="user",
        content=[{"type": "input_text", "text": "[System: attention 09:30]"}],
        runtime_notice=server_notice,
        startup_options=StartupInputOptions(
            runtime_notice=server_notice, notice_item=server_notice
        ),
    )
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=notice,
            )
            for _ in range(queued)
        ],
    )
    await ensure_turn_recovery_input(store, conv)
    label = store.get_conversation(conv.id).labels[RECOVERY_INPUT_LABEL]
    if not server_notice:
        assert label.startswith("cancelled:")
        return
    assert label == recovery_id
    # The continuation is saved behind the notices, or once a full queue drains.
    assert (store.get_item(conv.id, recovery_id) is not None) == (queued < MAX_PENDING_INPUTS)


@pytest.mark.asyncio
async def test_a_restart_keeps_a_submitted_notice_marker(tmp_path: Path) -> None:
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        StartupInputOptions,
    )
    from omnigent.runtime import pending_inputs
    from omnigent.server.startup_inputs import restore_pending_inputs
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'restore.db'}")
    conv = store.create_conversation()
    [saved] = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                stable_id="d" * 32,
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "[System: sub-agent finished]"}],
                    runtime_notice=True,
                    startup_options=StartupInputOptions(notice_item=True, notice_turn=True),
                ),
            )
        ],
    )
    await restore_pending_inputs(store, conv.id)
    pending_id = pending_inputs.pending_id_for_stable_id(conv.id, saved.id)
    assert pending_id is not None
    restored = pending_inputs.resolve(conv.id, pending_id)
    # The native echo of a notice sent before the restart still lands as a notice.
    assert restored is not None and restored.notice_item is True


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

    # AGY catalog tier: optional settings tier beside sys_keep_warm_*, never core,
    # and the real catalog fitter stays within budget and sheds sys_schedule before core tools.
    assert "sys_schedule" not in CORE_TOOLS
    last_tier = _AGY_TOOL_PRIORITY_TIERS[-1]
    assert not last_tier.core
    assert "sys_schedule" in last_tier.patterns
    full_catalog: list[dict[str, Any]] = [
        dict(s["function"])
        for s in ToolManager(AgentSpec(spec_version=1, skills_filter="none")).get_tool_schemas()
    ]
    from omnigent.inner._acp_omnigent_mcp import _advertised_tools, _prepare_tools

    allowed = _prepare_tools(full_catalog, compact_for_agy=True)
    advertised = _advertised_tools(allowed, compact_for_agy=True)
    assert "sys_schedule" in {t["name"] for t in allowed}
    assert "sys_schedule" not in {t["name"] for t in advertised}
    # Under legacy budget pressure, sys_schedule is shed before core tools.
    pressured_catalog = [
        *full_catalog,
        *(
            {
                "name": f"mcp__ext__tool_{idx:02d}",
                "description": f"External tool {idx}",
                "parameters": {
                    "type": "object",
                    "properties": {
                        f"arg_{k}": {"type": "string", "description": "p" * 80} for k in range(12)
                    },
                },
            }
            for idx in range(50)
        ),
    ]
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import _json_size

    fitted = _fit_agy_mcp_catalog(pressured_catalog)
    fitted_names = {t["name"] for t in fitted}
    assert "sys_session_rename" in fitted_names
    assert "sys_schedule" not in fitted_names
    assert (
        _json_size({"tools": [_mcp_tool_schema_from_spec(t) for t in fitted]})
        <= _AGY_MCP_CATALOG_BUDGET_BYTES
    )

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


@pytest.mark.asyncio
async def test_dead_target_fallback_rejects_cross_owner_worked_by_and_successor(
    tmp_path: Path,
) -> None:
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    uri = f"sqlite:///{tmp_path / 'cross-owner.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    perm_store = SqlAlchemyPermissionStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    board_store = TaskBoardStore(uri)

    # Alice owns dead_sid; Bob owns bob_live_sid.
    dead_sid = "11111111111111111111111111111111"
    bob_live_sid = "22222222222222222222222222222222"
    _make_conv(
        conv_store,
        dead_sid,
        archived=True,
        labels={"omnigent.succeeded_by": bob_live_sid},
    )
    _make_conv(conv_store, bob_live_sid)
    perm_store.grant("alice", dead_sid, LEVEL_OWNER)
    perm_store.grant("bob", bob_live_sid, LEVEL_OWNER)

    # External feeder item owned by Alice carries a workedBy pointing at Bob's live session.
    from omnigent.server.task_board.models import TaskBoardLimits, parse_report

    board_store.write(
        "alice",
        "feeder",
        parse_report(
            json.dumps(
                {
                    "@type": "Group",
                    "uid": "g-feeder-1",
                    "updated": "2026-12-06T00:00:00Z",
                    "entries": [
                        {
                            "@type": "Task",
                            "uid": "t-1",
                            "updated": "2026-12-06T00:00:00Z",
                            "title": "Cross-owner ref",
                            "omnigent.ai:workedBy": [
                                {
                                    "session": f"session:{bob_live_sid}",
                                    "from": "2026-12-06T00:00:00Z",
                                }
                            ],
                        }
                    ],
                }
            ).encode("utf-8"),
            "application/jscalendar+json",
            TaskBoardLimits(),
        ),
    )

    t0 = _utc(9, 0)
    deliv = hub.enqueue(
        "alice",
        f"session:{dead_sid}",
        "star",
        "check cross-owner guard",
        ref="feeder/t-1",
        due_at=t0,
        now=t0,
    )
    posted: list[tuple[str, str]] = []

    async def _post(
        _req: Any, sid: str, _body: SessionEventInput, **kwargs: Any
    ) -> dict[str, Any]:
        posted.append((sid, str(kwargs.get("acting_user_id"))))
        return {"forwarded": True}

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=perm_store,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        task_board_store=board_store,
        true_state=_idle,
        post_event=_post,
    )
    await dispatcher.tick(now=t0 + 1800)

    # Bob's session must NEVER receive Alice's wake; Alice receives a dead-target Inbox notice.
    assert posted == []
    after = hub.get_delivery("alice", deliv.id)
    assert after is not None and after.state == "failed"
    notice = inbox_store.get_by_dedupe_key("alice", f"dead-target:delivery:{deliv.id}")
    assert notice is not None and notice.origin == "system"


@pytest.mark.asyncio
async def test_lost_ack_reconciles_via_stable_batch_id_without_double_post(
    tmp_path: Path,
) -> None:
    from omnigent.entities.conversation import MessageData, NewConversationItem
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    uri = f"sqlite:///{tmp_path / 'lost-ack.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    sid = "33333333333333333333333333333333"
    _make_conv(conv_store, sid)

    t0 = _utc(10, 0)
    deliv = hub.enqueue("alice", f"session:{sid}", "reminder", "once only", due_at=t0, now=t0)
    calls: list[str] = []
    mode = "sdk_reject_after_persist"

    async def _post_flaky(
        _req: Any, target_sid: str, body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        stable_id = str(body.data["stable_id"])
        calls.append(stable_id)
        if mode == "sdk_reject_after_persist":
            # SDK path persists the user item BEFORE runner forwarding, then runner rejects.
            conv_store.append(
                target_sid,
                [
                    NewConversationItem(
                        type="message",
                        response_id=f"turn_{stable_id}",
                        stable_id=stable_id,
                        data=MessageData(role="user", content=body.data["content"]),
                    )
                ],
            )
            raise RuntimeError("runner rejected after pre-forward persist")
        if mode == "accepted_then_reply_lost":
            # Runner accepted and produced a following assistant item before HTTP reply was lost.
            conv_store.append(
                target_sid,
                [
                    NewConversationItem(
                        type="message",
                        response_id=f"turn_{stable_id}",
                        stable_id=stable_id,
                        data=MessageData(role="user", content=body.data["content"]),
                    ),
                    NewConversationItem(
                        type="message",
                        response_id=f"turn_{stable_id}",
                        data=MessageData(
                            role="assistant",
                            agent="assistant",
                            content=[{"type": "output_text", "text": "ack"}],
                        ),
                    ),
                ],
            )
            raise RuntimeError("simulated lost ack after runner accepted")
        return {"forwarded": True}

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    dispatcher_a = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post_flaky,
        lease_owner="replica-a",
    )
    dispatcher_b = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post_flaky,
        lease_owner="replica-b",
    )

    # 1. SDK pre-forward persistence followed by runner rejection must NOT reconcile as delivered.
    await dispatcher_a.tick(now=t0 + 1800)
    assert len(calls) == 1
    mid = hub.get_delivery("alice", deliv.id)
    assert mid is not None and mid.state == "pending" and mid.batch_id == calls[0]

    # 2. Next tick retries instead of falsely accepting the pre-forward item;
    # this time the runner accepts and emits an assistant item before reply loss.
    mode = "accepted_then_reply_lost"
    await dispatcher_b.tick(now=t0 + 1800 + 120)
    assert len(calls) == 2

    # 3. Third tick reconciles the accepted turn WITHOUT posting again.
    await dispatcher_a.tick(now=t0 + 1800 + 120 + 360)
    assert len(calls) == 2
    done = hub.get_delivery("alice", deliv.id)
    assert done is not None and done.state == "delivered" and done.batch_id == calls[0]

    # 4. A verified non-failed PENDING_INPUT_RESPONSE_ID hold also reconciles without re-posting.
    sid2 = "33333333333333333333333333333334"
    _make_conv(conv_store, sid2)
    deliv2 = hub.enqueue("alice", f"session:{sid2}", "reminder", "held hold", due_at=t0, now=t0)
    calls2: list[str] = []

    async def _post_hold_then_drop(
        _req: Any, target_sid: str, body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        stable_id = str(body.data["stable_id"])
        calls2.append(stable_id)
        conv_store.append(
            target_sid,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    stable_id=stable_id,
                    status="incomplete",
                    data=MessageData(role="user", content=body.data["content"]),
                )
            ],
        )
        raise RuntimeError("reply lost after hold persisted")

    disp_hold = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post_hold_then_drop,
    )
    await disp_hold.tick(now=t0 + 1800)
    assert len(calls2) == 1
    await disp_hold.tick(now=t0 + 1800 + 120)
    assert len(calls2) == 1
    done2 = hub.get_delivery("alice", deliv2.id)
    assert done2 is not None and done2.state == "delivered" and done2.batch_id == calls2[0]


@pytest.mark.asyncio
async def test_startup_held_pending_id_marks_delivered_with_single_owner(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'startup-hold.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    sid = "44444444444444444444444444444444"
    _make_conv(conv_store, sid)

    t0 = _utc(10, 0)
    deliv = hub.enqueue(
        "alice", f"session:{sid}", "reminder", "held behind startup", due_at=t0, now=t0
    )
    calls = 0

    async def _post_held(
        _req: Any, _sid: str, _body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"queued": True, "pending_id": "pending-xyz"}

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post_held,
    )
    stats = await dispatcher.tick(now=t0 + 1800)
    assert stats["batches_delivered"] == 1
    assert calls == 1
    done = hub.get_delivery("alice", deliv.id)
    assert done is not None and done.state == "delivered"

    # Subsequent tick does not re-post.
    await dispatcher.tick(now=t0 + 3600)
    assert calls == 1


@pytest.mark.asyncio
async def test_mixed_decision_and_normal_batch_does_not_let_normal_bypass_gates(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'mixed-batch.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    sid = "55555555555555555555555555555555"
    _make_conv(conv_store, sid)

    # 23:00 UTC is inside default quiet hours (22:00-08:00), and runner is offline.
    t_quiet = _utc(23, 0)
    d_dec = hub.enqueue(
        "alice",
        f"session:{sid}",
        "star",
        "decision item",
        due_at=t_quiet,
        urgency="decision",
        now=t_quiet,
    )
    d_norm = hub.enqueue(
        "alice",
        f"session:{sid}",
        "reminder",
        "normal item",
        due_at=t_quiet - 1800,
        urgency="normal",
        now=t_quiet - 1800,
    )
    posted_texts: list[str] = []

    async def _post(
        _req: Any, _sid: str, body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        posted_texts.append(body.data["content"][0]["text"])
        return {"forwarded": True}

    async def _cold_idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", False)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_cold_idle,
        post_event=_post,
    )
    await dispatcher.tick(now=t_quiet)

    assert len(posted_texts) == 1
    assert "decision item" in posted_texts[0]
    assert "normal item" not in posted_texts[0]
    after_dec = hub.get_delivery("alice", d_dec.id)
    after_norm = hub.get_delivery("alice", d_norm.id)
    assert after_dec is not None and after_dec.state == "delivered"
    assert after_norm is not None and after_norm.state == "pending"


@pytest.mark.asyncio
async def test_dead_target_inbox_failure_does_not_lose_delivery_or_reminder(
    tmp_path: Path,
) -> None:
    uri = f"sqlite:///{tmp_path / 'dead-atomic.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    dead_sid = "66666666666666666666666666666666"
    _make_conv(conv_store, dead_sid, archived=True)

    t0 = _utc(9, 0)
    rem = reminders.create(
        "alice",
        "user:alice",
        target=f"session:{dead_sid}",
        text="dead rem",
        when={"at": t0},
        now=t0 - 60,
    )
    deliv = hub.enqueue("alice", f"session:{dead_sid}", "star", "dead deliv", due_at=t0, now=t0)

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    async def _noop(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_noop,
    )

    # First tick fails inside create_system_in_transaction -> transaction rolls back completely.
    with patch.object(
        inbox_store, "create_system_in_transaction", side_effect=RuntimeError("transient db error")
    ):
        await dispatcher.tick(now=t0 + 1800)

    rem_after_err = reminders.get("alice", rem.id)
    deliv_after_err = hub.get_delivery("alice", deliv.id)
    assert rem_after_err is not None and rem_after_err.active is True
    assert deliv_after_err is not None and deliv_after_err.state == "pending"
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:reminder:{rem.id}") is None
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:delivery:{deliv.id}") is None

    # Next tick succeeds atomically: both transitions AND both Inbox notices commit.
    await dispatcher.tick(now=t0 + 1800 + 120)
    rem_done = reminders.get("alice", rem.id)
    deliv_done = hub.get_delivery("alice", deliv.id)
    assert rem_done is not None and rem_done.active is False
    assert deliv_done is not None and deliv_done.state == "failed"
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:reminder:{rem.id}") is not None
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:delivery:{deliv.id}") is not None


@pytest.mark.asyncio
async def test_large_user_inbox_batch_splits_and_delivers_all_20_reminders(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'user-split.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)

    t0 = _utc(10, 0)
    ids = [
        hub.enqueue(
            "alice",
            "user",
            "reminder",
            f"rem-{idx:02d}-" + ("z" * 900),
            due_at=t0 + idx,
            now=t0,
        ).id
        for idx in range(20)
    ]

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    async def _noop(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_noop,
    )
    await dispatcher.tick(now=t0 + 1800)

    for did in ids:
        row = hub.get_delivery("alice", did)
        assert row is not None and row.state == "delivered"
    items, _ = inbox_store.list_for_user("alice", limit=50)
    assert len(items) >= 2
    combined = "\n".join(item.body_md for item in items)
    for idx in range(20):
        assert f"rem-{idx:02d}-" in combined


@pytest.mark.asyncio
async def test_unowned_backlog_over_200_does_not_starve_owned_host(tmp_path: Path) -> None:
    from omnigent.server.scheduled.schedule import host_ownership_key

    uri = f"sqlite:///{tmp_path / 'starvation.db'}"
    _seed_host(uri, _HOST_A, "host-a")
    _seed_host(uri, _HOST_B, "host-b")
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)

    sid_other = "aaaa1111111111111111111111111111"
    sid_owned = "bbbb2222222222222222222222222222"
    _make_conv(conv_store, sid_other, host_id=_HOST_B)
    _make_conv(conv_store, sid_owned, host_id=_HOST_A)

    t0 = _utc(9, 0)
    # Seed 210 older due deliveries on unowned _HOST_B, then 1 newer due delivery on owned _HOST_A.
    for idx in range(210):
        hub.enqueue(
            "alice",
            f"session:{sid_other}",
            "reminder",
            f"unowned-{idx}",
            due_at=t0 - 3600 + idx,
            now=t0 - 3600,
        )
    owned_deliv = hub.enqueue(
        "alice",
        f"session:{sid_owned}",
        "reminder",
        "owned-work",
        due_at=t0,
        now=t0,
    )
    posted: list[str] = []

    async def _post(
        _req: Any, sid: str, _body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        posted.append(sid)
        return {"forwarded": True}

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    owned_key = host_ownership_key(0, _HOST_A)

    async def _only_host_a(keys: Any) -> set[str]:
        return {k for k in keys if k == owned_key}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post,
        owned_hosts=_only_host_a,
    )
    stats = await dispatcher.tick(now=t0 + 1800)
    assert stats["batches_delivered"] == 1
    assert posted == [sid_owned]
    after = hub.get_delivery("alice", owned_deliv.id)
    assert after is not None and after.state == "delivered"


@pytest.mark.asyncio
async def test_event_route_require_owner_rejects_edit_shared_successor_redirect(
    tmp_path: Path,
) -> None:
    from fastapi import HTTPException

    from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    uri = f"sqlite:///{tmp_path / 'redirect-owner.db'}"
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(uri)
    perm_store = SqlAlchemyPermissionStore(uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(uri),
        conversation_store=conv_store,
        file_store=SqlAlchemyFileStore(uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifacts, tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=perm_store,
        scheduled_task_store=SqlAlchemyScheduledTaskStore(uri),
    )
    old_sid = "cccc1111111111111111111111111111"
    bob_sid = "cccc2222222222222222222222222222"
    _make_conv(conv_store, old_sid, archived=True, labels={"omnigent.succeeded_by": bob_sid})
    _make_conv(conv_store, bob_sid)
    perm_store.grant("alice", old_sid, LEVEL_OWNER)
    perm_store.grant("bob", bob_sid, LEVEL_OWNER)
    perm_store.grant("alice", bob_sid, LEVEL_EDIT)

    req = PeerSweeper._synthetic_request(old_sid, app, runtime_notice=True)
    req.state.require_owner = True
    body = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "[System: attention 10:00]\n- hi"}],
            "delivery_mode": "queue",
        },
    )
    with pytest.raises((OmnigentError, HTTPException)) as exc_info:
        await app.state.attention_post_event(req, old_sid, body, acting_user_id="alice")
    exc = exc_info.value
    if isinstance(exc, OmnigentError):
        assert exc.code == ErrorCode.FORBIDDEN
    else:
        assert exc.status_code == 403


@pytest.mark.asyncio
async def test_reclaimed_and_fresh_normal_batches_each_check_wake_cap(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'per-batch-cap.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    sid = "dddd1111111111111111111111111111"
    _make_conv(conv_store, sid)

    # Default wake_cap_hour is 2. Deliver 1 prior batch in the same hour so only 1 slot remains.
    t0 = _utc(10, 0)
    prior = hub.enqueue(
        "alice", f"session:{sid}", "reminder", "prior", due_at=t0 - 1800, now=t0 - 1800
    )
    p_tok, _ = hub.claim_group(0, [prior.id], lease_owner="r0", now=t0 - 1800)
    hub.finalize([prior.id], p_tok, True, batch_id="0" * 32, now=t0 - 1800)

    # Seed 1 reclaimed stamped normal delivery + 1 fresh normal delivery due in the same window.
    reclaimed = hub.enqueue("alice", f"session:{sid}", "reminder", "reclaimed", due_at=t0, now=t0)
    r_tok, _ = hub.claim_group(0, [reclaimed.id], lease_owner="r0", now=t0 + 1800)
    hub.prepare_dispatch([reclaimed.id], r_tok, "1" * 32, lease_seconds=60, now=t0 + 1800)
    hub.finalize(
        [reclaimed.id], r_tok, False, batch_id="1" * 32, preserve_batch_id=True, now=t0 + 1800
    )

    fresh = hub.enqueue("alice", f"session:{sid}", "reminder", "fresh", due_at=t0 - 1, now=t0 - 1)
    posted_texts: list[str] = []

    async def _post(
        _req: Any, _sid: str, body: SessionEventInput, **_kwargs: Any
    ) -> dict[str, Any]:
        posted_texts.append(body.data["content"][0]["text"])
        return {"forwarded": True}

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=None,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_post,
    )
    await dispatcher.tick(now=t0 + 1800 + 120)

    # Only 1 of the 2 normal batches may post (reaching 2/h cap); the 2nd must defer.
    assert len(posted_texts) == 1
    r_after = hub.get_delivery("alice", reclaimed.id)
    f_after = hub.get_delivery("alice", fresh.id)
    assert r_after is not None and f_after is not None
    assert {r_after.state, f_after.state} == {"delivered", "pending"}


@pytest.mark.asyncio
async def test_dead_target_inbox_failure_on_final_attempt_stays_retryable(tmp_path: Path) -> None:
    from omnigent.server.attention.hub import MAX_DELIVERY_ATTEMPTS

    uri = f"sqlite:///{tmp_path / 'final-attempt-dead.db'}"
    hub = AttentionHub(uri)
    reminders = ReminderStore(uri, hub=hub)
    conv_store = SqlAlchemyConversationStore(uri)
    inbox_store = SqlAlchemyInboxItemStore(uri)
    dead_sid = "eeee1111111111111111111111111111"
    _make_conv(conv_store, dead_sid, archived=True)

    t0 = _utc(9, 0)
    deliv = hub.enqueue("alice", f"session:{dead_sid}", "star", "last chance", due_at=t0, now=t0)
    # Burn MAX_DELIVERY_ATTEMPTS - 1 prior runner failures so attempts == 4.
    ts = t0 + 1800
    for _ in range(MAX_DELIVERY_ATTEMPTS - 1):
        tok, _ = hub.claim_group(0, [deliv.id], lease_owner="r0", now=ts)
        hub.finalize([deliv.id], tok, False, now=ts)
        ts += 4000
    pre = hub.get_delivery("alice", deliv.id)
    assert pre is not None and pre.attempts == MAX_DELIVERY_ATTEMPTS - 1 and pre.state == "pending"

    async def _idle(_conv: Conversation) -> tuple[str, bool | None]:
        return ("idle", True)

    async def _noop(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"forwarded": True}

    dispatcher = AttentionDispatcher(
        hub=hub,
        reminders=reminders,
        conversation_store=conv_store,
        permission_store=None,
        inbox_item_store=inbox_store,
        user_preferences_store=None,
        true_state=_idle,
        post_event=_noop,
    )
    with patch.object(
        inbox_store,
        "create_system_in_transaction",
        side_effect=RuntimeError("transient inbox err"),
    ):
        await dispatcher.tick(now=ts)

    # Must stay pending (retryable), NOT terminal failed without an Inbox notice!
    mid = hub.get_delivery("alice", deliv.id)
    assert mid is not None and mid.state == "pending"
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:delivery:{deliv.id}") is None

    await dispatcher.tick(now=ts + 120)
    done = hub.get_delivery("alice", deliv.id)
    assert done is not None and done.state == "failed"
    assert inbox_store.get_by_dedupe_key("alice", f"dead-target:delivery:{deliv.id}") is not None
