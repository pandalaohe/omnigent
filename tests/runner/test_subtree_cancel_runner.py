"""Runner tests for subtree cancel fencing, control protocol, and late-wake suppression."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.responses import JSONResponse, Response

from omnigent.host.frames import CAP_SUBTREE_CANCEL, HOST_CAPABILITIES
from omnigent.runner import create_runner_app, flows, subagent_work, tool_dispatch
from omnigent.runner.session_init_protocol import (
    SESSION_INIT_PROTOCOL_VERSION,
    RunnerSessionInitEnvelope,
    RunnerSessionInitSnapshot,
)
from omnigent.runner.session_runtime_lifecycle import SessionRuntimeLifecycle
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import (
    _build_app_for_spec,
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _spec_resolver_returning,
)
from tests.runner.helpers import NullServerClient
from tests.runner.native_helpers import _harness_spec


class _RecordingServerClient(NullServerClient):
    """Server client stub that captures POSTs and can script history/admission responses."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.gets: list[str] = []
        self.history_items: dict[str, list[dict[str, Any]]] = {}
        self.on_get: Any = None
        self.on_post: Any = None

    async def get(self, url: str, **kwargs: Any) -> Any:
        self.gets.append(url)
        if self.on_get is not None:
            result = self.on_get(url, kwargs)
            if asyncio.iscoroutine(result):
                result = await result
            if result is not None:
                return result
        for sid, items in self.history_items.items():
            if url == f"/v1/sessions/{sid}/items":
                return httpx.Response(
                    200,
                    json={"data": items, "has_more": False},
                    request=httpx.Request("GET", f"http://server{url}"),
                )
        return await super().get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> Any:
        payload = kwargs.get("json")
        if isinstance(payload, dict):
            self.posts.append((url, payload))
        if self.on_post is not None:
            result = self.on_post(url, kwargs)
            if asyncio.iscoroutine(result):
                result = await result
            if result is not None:
                return result
        return httpx.Response(
            200,
            json={"queued": True, "forwarded": True},
            request=httpx.Request("POST", f"http://server{url}"),
        )


def _init_body(
    session_id: str,
    *,
    cancel_generation: int = 0,
    resume_interrupted_turn: bool = False,
    recovery_id: str | None = None,
    require_recovery_admission: bool = False,
) -> dict[str, Any]:
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=session_id,
        agent_id="agent-1",
        resume_interrupted_turn=resume_interrupted_turn,
        recovery_id=recovery_id,
        require_recovery_admission=require_recovery_admission,
        snapshot=RunnerSessionInitSnapshot(
            created_at=1,
            updated_at=1,
            workspace="/opt/work/project",
            cancel_generation=cancel_generation,
            labels={},
        ),
    )
    return {
        "session_id": session_id,
        "agent_id": "agent-1",
        "session_init": envelope.model_dump(),
    }


def _msg_body(
    text: str,
    *,
    cancel_generation: int | None = None,
    pending_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "message",
        "content": [{"type": "input_text", "text": text}],
    }
    if cancel_generation is not None:
        body["_cancel_generation"] = cancel_generation
    if pending_id is not None:
        body["pending_id"] = pending_id
    return body


def _cleanup_parent_work(parent_id: str) -> None:
    for cid in list(subagent_work._subagent_work_by_parent.pop(parent_id, ())):
        subagent_work._subagent_work_by_child.pop(cid, None)


def test_capability_constant_advertised() -> None:
    assert CAP_SUBTREE_CANCEL == "subtree_cancel_v1"
    assert CAP_SUBTREE_CANCEL in HOST_CAPABILITIES


def test_lifecycle_observe_cancel_generation_bumps_turn_only() -> None:
    lc = SessionRuntimeLifecycle()
    rt_before = lc.runtime_token("s1")
    turn_before = lc.turn_token("s1")
    lc.observe_cancel_generation("s1", 2)
    assert lc.cancel_generation("s1") == 2
    assert lc.runtime_token("s1") == rt_before
    assert lc.turn_token("s1") != turn_before
    assert lc.turn_start_error("s1", turn_before) is not None
    assert lc.turn_superseded_by_cancel("s1", turn_before) is True
    assert lc.turn_superseded_by_cancel("s1", lc.turn_token("s1")) is False


@pytest.mark.asyncio
async def test_r1_1_refused_native_stop_keeps_hold_until_release() -> None:
    """R1-1: 409 stop keeps held queue, blocks drain, release discards ids."""
    app, _pm = await _build_app_for_spec(_harness_spec("claude-native"))
    app.state.session_message_buffers["s1"] = [
        _msg_body("queued-1", cancel_generation=0, pending_id="pend-1"),
        _msg_body("queued-2", cancel_generation=0, pending_id="pend-2"),
    ]
    native_runner = app.state.native_interrupt_runner
    native_runner.stop = AsyncMock(
        return_value=JSONResponse(status_code=409, content={"error": "pane_refused"})
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
        )
        assert resp.status_code == 409
        assert app.state.session_message_buffers.get("s1") in (None, [])
        assert "s1" in app.state.cancel_hold
        assert app.state.cancel_hold["s1"][0] == 1
        assert len(app.state.cancel_hold["s1"][1]) == 2
        assert app.state.known_cancel_generation["s1"] == 1

        # R2-5: drain while held starts nothing.
        await app.state.check_and_start_next_turn("s1")
        assert "s1" not in app.state.active_turns

        # Release discards the hold and reports pending ids once.
        rel = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel_release", "generation": 1},
        )
        assert rel.status_code == 200
        assert rel.json() == {"released": True, "discarded": ["pend-1", "pend-2"]}
        assert "s1" not in app.state.cancel_hold


@pytest.mark.asyncio
async def test_r2_1_r2_8_ordinary_stop_ignores_cancel_fields_and_keeps_queue() -> None:
    """R2-1/R2-8: ordinary stop_session ignores cancel fields and keeps queue."""
    app, _pm = await _build_app_for_spec(_harness_spec("pi"))
    app.state.session_message_buffers["s1"] = [
        _msg_body("keep-me", cancel_generation=0, pending_id="pend-keep")
    ]
    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "stop_session", "generation": 5, "cancel_queued": True},
        )
        assert resp.status_code == 204
    assert app.state.known_cancel_generation.get("s1", 0) == 0
    assert len(app.state.session_message_buffers.get("s1", [])) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["antigravity-native", "opencode-native"])
async def test_r2_2_concurrent_init_and_subtree_cancel_no_deadlock(
    harness: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-2: concurrent init + subtree_cancel with a queued exclusive waiter finishes in time."""
    spec = _harness_spec(harness)
    init_entered = asyncio.Event()
    release_init = asyncio.Event()

    async def slow_spec_resolver(_agent_id: str, _conv_id: str | None) -> Any:
        init_entered.set()
        await release_init.wait()
        return spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=slow_spec_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    app.state.native_interrupt_runner._owned_native_stop = AsyncMock(
        return_value=Response(status_code=204)
    )
    monkeypatch.setattr(
        "omnigent.usage_export.runtime.prepare_capture", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "omnigent.runner.app._launch_native_terminal",
        AsyncMock(return_value=True),
    )

    async def hold_exclusive_waiter() -> None:
        async with app.state.cli_runtime_lock("s1").exclusive():
            await asyncio.sleep(0)

    async with _runner_client(app) as client:
        init_task = asyncio.create_task(
            client.post("/v1/sessions", json=_init_body("s1", cancel_generation=0))
        )
        await asyncio.wait_for(init_entered.wait(), timeout=2.0)

        # Queue an exclusive waiter behind init's shared runtime lock (FIFO order).
        excl_task = asyncio.create_task(hold_exclusive_waiter())
        await asyncio.sleep(0)

        cancel_task = asyncio.create_task(
            client.post(
                "/v1/sessions/s1/events",
                json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
            )
        )
        await poll_until_async(
            lambda: app.state.known_cancel_generation.get("s1", 0) >= 1,
            timeout_s=2.0,
        )
        release_init.set()

        init_resp, _, cancel_resp = await asyncio.wait_for(
            asyncio.gather(init_task, excl_task, cancel_task),
            timeout=5.0,
        )
        assert init_resp.status_code in (200, 201, 409)
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["confirmed"] is True


@pytest.mark.asyncio
async def test_r2_4_direct_start_history_load_stale_refused_without_history_or_running() -> None:
    """R2-4/F-4: cancel during direct-start history load refuses 409 with no history/running."""
    started_history_get = asyncio.Event()
    release_history_get = asyncio.Event()
    server = _RecordingServerClient()

    async def on_get(url: str, _kwargs: dict[str, Any]) -> Any:
        if url.endswith("/items"):
            started_history_get.set()
            await release_history_get.wait()
            return httpx.Response(200, json={"data": [], "has_more": False})
        return None

    server.on_get = on_get
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("pi")),
        server_client=server,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        msg_task = asyncio.create_task(
            client.post("/v1/sessions/s1/events", json=_msg_body("hello", cancel_generation=0))
        )
        await asyncio.wait_for(started_history_get.wait(), timeout=2.0)

        cancel_resp = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
        )
        assert cancel_resp.status_code == 200
        release_history_get.set()

        msg_resp = await asyncio.wait_for(msg_task, timeout=2.0)
        assert msg_resp.status_code == 409
        assert msg_resp.json()["error"] == "subtree_cancelled"

    assert "s1" not in app.state.active_turns
    assert not app.state.session_histories.get("s1")
    events = _drain_session_event_queue(app.state.session_event_queues.get("s1"))
    assert not any(
        e.get("type") == "session.status" and e.get("status") == "running" for e in events
    )


@pytest.mark.asyncio
async def test_r2_4_claude_pending_prompt_await_cancels_before_buffer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """R2-4: cancel arriving during Claude pending-prompt history load refuses 409."""
    server = _RecordingServerClient()
    spec = _harness_spec("claude-native")
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
        server_client=server,  # type: ignore[arg-type]
    )
    app.state.native_interrupt_runner.stop = AsyncMock(return_value=Response(status_code=204))
    app.state.session_histories["s1"] = []
    monkeypatch.setattr(
        "omnigent.runner.app._launch_native_terminal",
        AsyncMock(return_value=True),
    )

    # Seed harness name via init.
    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json=_init_body("s1", cancel_generation=0))
        monkeypatch.setattr(
            "omnigent.harnesses.claude_native.bridge.has_pending_user_prompt",
            lambda _bdir: True,
        )
        monkeypatch.setattr(
            "omnigent.harnesses.claude_native.bridge.bridge_dir_for_conversation_id",
            lambda _sid: tmp_path,
        )
        # Patch _load_history_as_input via server history GET by clearing cached history.
        app.state.session_histories.pop("s1", None)
        started_load = asyncio.Event()
        release_load = asyncio.Event()

        async def slow_get(url: str, _kwargs: dict[str, Any]) -> Any:
            if url.endswith("/items"):
                started_load.set()
                await release_load.wait()
                return httpx.Response(
                    200,
                    json={"data": [], "has_more": False},
                    request=httpx.Request("GET", f"http://server{url}"),
                )
            return httpx.Response(
                200,
                json={"labels": {}},
                request=httpx.Request("GET", f"http://server{url}"),
            )

        server.on_get = slow_get
        msg_task = asyncio.create_task(
            client.post(
                "/v1/sessions/s1/events",
                json=_msg_body("late-claude", cancel_generation=0, pending_id="p-late"),
            )
        )
        await asyncio.wait_for(started_load.wait(), timeout=2.0)

        cancel_resp = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
        )
        assert cancel_resp.status_code == 200
        release_load.set()

        msg_resp = await asyncio.wait_for(msg_task, timeout=2.0)
        assert msg_resp.status_code == 409
        assert msg_resp.json()["error"] == "subtree_cancelled"
        assert not app.state.session_message_buffers.get("s1")


@pytest.mark.asyncio
async def test_r2_4_codex_side_chat_idle_publish_and_inflight_submit_quiesce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-4/F-4: idle side-chat cancel publishes generation; in-flight submit is quiesced first."""
    from types import SimpleNamespace

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    submit_entered = asyncio.Event()
    release_submit = asyncio.Event()
    events_order: list[str] = []

    class _FakeSideClient:
        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

    async def fake_submit(*_args: Any, **_kwargs: Any) -> None:
        events_order.append("submit_start")
        submit_entered.set()
        await release_submit.wait()
        events_order.append("submit_end")

    async def fake_interrupt(*_args: Any, **_kwargs: Any) -> None:
        events_order.append("interrupt")

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.client_for_transport",
        lambda *_a, **_kw: _FakeSideClient(),
    )
    monkeypatch.setattr("omnigent.harnesses.codex_native.side_chat.submit_side_turn", fake_submit)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.side_chat.interrupt_side_turn", fake_interrupt
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: SimpleNamespace(
            session_id="parent", socket_path="/tmp/codex.sock", thread_id="thr_parent"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_active_child_turns",
        lambda _dir: {"thr_child_2": {"turn_id": "turn_99"}},
    )

    async with _runner_client(app) as client:
        # 1. Idle side chat: cancel publishes gen 1 even without active turn.
        idle_cancel = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "subtree_cancel",
                "generation": 1,
                "codex_side_thread_id": "thr_child_1",
                "codex_side_session_id": "child_1",
            },
        )
        assert idle_cancel.status_code == 200
        assert idle_cancel.json()["confirmed"] is True
        assert app.state.known_cancel_generation["child_1"] == 1

        stale_submit = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "too late"}],
                "codex_side_thread_id": "thr_child_1",
                "codex_side_session_id": "child_1",
                "_cancel_generation": 0,
            },
        )
        assert stale_submit.status_code == 409
        assert stale_submit.json()["error"] == "subtree_cancelled"

        # 2. In-flight submit_side_turn: cancel waits for quiesce, then interrupts.
        submit_task = asyncio.create_task(
            client.post(
                "/v1/sessions/parent/events",
                json={
                    "type": "message",
                    "content": [{"type": "input_text", "text": "running"}],
                    "codex_side_thread_id": "thr_child_2",
                    "codex_side_session_id": "child_2",
                    "_cancel_generation": 0,
                },
            )
        )
        await asyncio.wait_for(submit_entered.wait(), timeout=2.0)

        cancel_task = asyncio.create_task(
            client.post(
                "/v1/sessions/parent/events",
                json={
                    "type": "subtree_cancel",
                    "generation": 1,
                    "codex_side_thread_id": "thr_child_2",
                    "codex_side_session_id": "child_2",
                },
            )
        )
        await poll_until_async(
            lambda: app.state.known_cancel_generation.get("child_2", 0) >= 1,
            timeout_s=2.0,
        )
        assert "interrupt" not in events_order
        release_submit.set()

        sub_resp, can_resp = await asyncio.wait_for(
            asyncio.gather(submit_task, cancel_task), timeout=3.0
        )
        assert sub_resp.status_code == 202
        assert can_resp.status_code == 200
        assert events_order == ["submit_start", "submit_end", "interrupt"]


@pytest.mark.asyncio
async def test_r2_5_drain_drops_stale_bodies_and_busy_requeue_refused() -> None:
    """R2-5/F-4: drain drops stale buffered items; busy-pane requeue refused under hold."""
    app, _pm = await _build_app_for_spec(_harness_spec("pi"))
    app.state.known_cancel_generation["s1"] = 2
    app.state.session_message_buffers["s1"] = [
        _msg_body("stale-1", cancel_generation=1, pending_id="p1")
    ]
    await app.state.check_and_start_next_turn("s1")
    assert "s1" not in app.state.active_turns
    assert not app.state.session_message_buffers.get("s1")


@pytest.mark.asyncio
async def test_f1_waiting_parent_disposes_children_and_publishes_idle() -> None:
    """F-1 (runner half): waiting parent with running child publishes idle on subtree_cancel."""
    app, _pm = await _build_app_for_spec(_harness_spec("pi"))
    app.state.turn_stamp["parent"] = 0
    entry = subagent_work.register_subagent_work(
        parent_session_id="parent",
        child_session_id="child-f1",
        agent="worker",
        title="task",
    )
    entry.status = "running"

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "subtree_cancel",
                "generation": 1,
                "mode": "interrupt",
                "op": "parent:1",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["confirmed"] is True

    assert entry.disposed_reason == "subtree_cancelled"
    assert entry.delivered is True
    events = _drain_session_event_queue(app.state.session_event_queues.get("parent"))
    assert any(e.get("type") == "session.status" and e.get("status") == "idle" for e in events)
    _cleanup_parent_work("parent")


@pytest.mark.asyncio
async def test_f3_init_recovery_and_catchup_blocked_by_cancel_during_await() -> None:
    """F-3: cancel arriving during recovery/admit or catch-up history GET starts no turn."""
    admit_entered = asyncio.Event()
    release_admit = asyncio.Event()
    catchup_entered = asyncio.Event()
    release_catchup = asyncio.Event()
    server = _RecordingServerClient()

    async def on_post(url: str, _kwargs: dict[str, Any]) -> Any:
        if url.endswith("/recovery/admit"):
            admit_entered.set()
            await release_admit.wait()
            return httpx.Response(
                200,
                json={"admitted": True},
                request=httpx.Request("POST", f"http://server{url}"),
            )
        return None

    async def on_get(url: str, _kwargs: dict[str, Any]) -> Any:
        if url == "/v1/sessions/s-catchup/items":
            catchup_entered.set()
            await release_catchup.wait()
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "item_u1",
                            "type": "message",
                            "data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": "replay"}],
                            },
                        }
                    ],
                    "has_more": False,
                },
                request=httpx.Request("GET", f"http://server{url}"),
            )
        return None

    server.on_post = on_post
    server.on_get = on_get
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("pi")),
        server_client=server,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        # 1. Init recovery blocked when cancel lands during recovery/admit POST.
        init_task = asyncio.create_task(
            client.post(
                "/v1/sessions",
                json=_init_body(
                    "s-rec",
                    cancel_generation=0,
                    resume_interrupted_turn=True,
                    recovery_id="rec-1",
                    require_recovery_admission=True,
                ),
            )
        )
        await asyncio.wait_for(admit_entered.wait(), timeout=2.0)
        cancel_resp = await client.post(
            "/v1/sessions/s-rec/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
        )
        assert cancel_resp.status_code == 200
        release_admit.set()
        init_resp = await asyncio.wait_for(init_task, timeout=2.0)
        assert init_resp.status_code in (200, 201)
        assert "s-rec" not in app.state.active_turns

        # 2. Catch-up scan blocked when cancel lands during history GET.
        app.state.session_histories["s-catchup"] = []
        catchup_task = asyncio.create_task(app.state.catch_up_scan())
        await asyncio.wait_for(catchup_entered.wait(), timeout=2.0)
        cancel_resp2 = await client.post(
            "/v1/sessions/s-catchup/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
        )
        assert cancel_resp2.status_code == 200
        release_catchup.set()
        await asyncio.wait_for(catchup_task, timeout=2.0)
        assert "s-catchup" not in app.state.active_turns


@pytest.mark.asyncio
async def test_f4_stream_branch_and_shortcuts_refuse_stale_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-4: stream=true direct start and /clear shortcut refuse stale stamps."""
    app, _pm = await _build_app_for_spec(_harness_spec("pi"))
    app.state.known_cancel_generation["s-stream"] = 2
    app.state.session_histories["s-stream"] = []

    called_rotate = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "omnigent.runner.app._run_pending_rotation",
        called_rotate,
        raising=False,
    )

    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json=_init_body("s-stream", cancel_generation=2))
        stream_resp = await client.post(
            "/v1/sessions/s-stream/events?stream=true",
            json=_msg_body("stale stream", cancel_generation=1),
        )
        assert stream_resp.status_code == 409
        assert stream_resp.json()["error"] == "subtree_cancelled"

        clear_resp = await client.post(
            "/v1/sessions/s-stream/events",
            json=_msg_body("/clear", cancel_generation=1),
        )
        assert clear_resp.status_code == 409
        assert clear_resp.json()["error"] == "subtree_cancelled"


@pytest.mark.asyncio
async def test_f5_overlapping_controls_merge_hold_and_normalise_generation() -> None:
    """F-5 (runner half): gen-1 control after gen-2 hold normalises and keeps ids."""
    app, _pm = await _build_app_for_spec(_harness_spec("claude-native"))
    app.state.session_message_buffers["s1"] = [
        _msg_body("msg-gen2", cancel_generation=1, pending_id="p-gen2")
    ]
    native_runner = app.state.native_interrupt_runner
    native_runner.stop = AsyncMock(
        return_value=JSONResponse(status_code=409, content={"error": "busy"})
    )

    async with _runner_client(app) as client:
        r2 = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel", "generation": 2, "mode": "stop", "op": "r:2"},
        )
        assert r2.status_code == 409
        assert app.state.cancel_hold["s1"][0] == 2

        # Older overlapping op sends generation=1 while stop succeeds now.
        native_runner.stop = AsyncMock(return_value=Response(status_code=204))
        r1 = await client.post(
            "/v1/sessions/s1/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "c:1"},
        )
        assert r1.status_code == 200
        body = r1.json()
        assert body["confirmed"] is True
        assert body["confirmed_generation"] == 2
        assert body["discarded"] == ["p-gen2"]
        assert app.state.cancel_confirmed["s1"] == 2


@pytest.mark.asyncio
async def test_f6_setup_phase_turn_unwinds_and_quiesce_timeout_503() -> None:
    """F-6: setup-phase turn unwinds without delivery; stuck commit_in_flight returns 503."""
    setup_entered = asyncio.Event()
    never_finishes = asyncio.Event()
    spec = _harness_spec("pi")

    async def slow_resolver(_agent_id: str, _conv_id: str | None) -> Any:
        setup_entered.set()
        await never_finishes.wait()
        return spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=slow_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    app.state.session_histories["s-setup"] = []

    async with _runner_client(app) as client:
        msg_resp = await client.post(
            "/v1/sessions/s-setup/events",
            json={**_msg_body("slow-setup", cancel_generation=0), "agent_id": "agent-1"},
        )
        assert msg_resp.status_code == 202
        await asyncio.wait_for(setup_entered.wait(), timeout=2.0)

        cancel_resp = await asyncio.wait_for(
            client.post(
                "/v1/sessions/s-setup/events",
                json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
            ),
            timeout=2.0,
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["confirmed"] is True
        assert "s-setup" not in app.state.active_turns

        # Stuck native delivery → 503 quiesce_timeout, hold kept.
        app.state.subtree_cancel_quiesce_timeout_s = 0.05
        app.state.session_message_buffers["s-stuck"] = [
            _msg_body("held-q", cancel_generation=0, pending_id="p-stuck")
        ]
        app.state.commits_in_flight["s-stuck"] = 1
        timeout_resp = await client.post(
            "/v1/sessions/s-stuck/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
        )
        assert timeout_resp.status_code == 503
        assert timeout_resp.json()["error"] == "quiesce_timeout"
        assert "s-stuck" in app.state.cancel_hold
        app.state.commits_in_flight.pop("s-stuck", None)


@pytest.mark.asyncio
async def test_f9_antigravity_placeholder_returns_409_then_200(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F-9: AG native stub with placeholder conversation id + live turn → 409, then 200."""
    from types import SimpleNamespace

    app, _pm = await _build_app_for_spec(
        _harness_spec("antigravity-native"),
        terminal_registry=TerminalRegistry(),
    )
    app.state.native_pane_status["s-ag"] = "running"

    bridge_state = SimpleNamespace(
        session_id="s-ag",
        conversation_id="pending-session-placeholder",
        port=4000,
        csrf_token="tok",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge.read_bridge_state",
        lambda _dir: bridge_state,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge.is_placeholder_conversation_id",
        lambda cid: str(cid).startswith("pending-"),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.rpc.resolve_language_server_port",
        lambda *_a, **_kw: 4000,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.rpc.force_stop_cascade_tree",
        lambda *_a, **_kw: True,
    )

    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json=_init_body("s-ag", cancel_generation=0))
        app.state.native_pane_status["s-ag"] = "running"

        first = await client.post(
            "/v1/sessions/s-ag/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
        )
        assert first.status_code == 409
        assert first.json()["error"] == "ag_conversation_pending"
        assert "s-ag" in app.state.cancel_hold

        # Real conversation id arrives → retry succeeds 200.
        bridge_state.conversation_id = "real-cascade-123"
        second = await client.post(
            "/v1/sessions/s-ag/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "stop", "op": "r:1"},
        )
        assert second.status_code == 200
        assert second.json()["confirmed"] is True


@pytest.mark.asyncio
async def test_shared_runner_sibling_isolation() -> None:
    """Cancelling child A on a shared runner leaves independent sibling B running & buffered."""
    app, _pm = await _build_app_for_spec(_harness_spec("pi"))
    sibling_task = asyncio.create_task(asyncio.sleep(30))
    app.state.active_turns["sib-b"] = sibling_task
    app.state.session_message_buffers["sib-b"] = [_msg_body("sib-q", cancel_generation=0)]
    app.state.session_message_buffers["child-a"] = [
        _msg_body("child-q", cancel_generation=0, pending_id="p-a")
    ]
    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                "/v1/sessions/child-a/events",
                json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
            )
            assert resp.status_code == 200
            assert resp.json()["discarded"] == ["p-a"]
        assert not sibling_task.done()
        assert app.state.known_cancel_generation.get("sib-b", 0) == 0
        assert len(app.state.session_message_buffers["sib-b"]) == 1
    finally:
        sibling_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sibling_task


@pytest.mark.asyncio
async def test_s2c_r2_6_old_completion_suppressed_after_new_human_message_new_work_wakes() -> None:
    """R2-6 (runner half): old child suppressed after cancel + new turn; new work wakes."""
    server = _RecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("pi")),
        server_client=server,  # type: ignore[arg-type]
    )
    app.state.session_inboxes["parent"] = asyncio.Queue()
    app.state.turn_stamp["parent"] = 0
    old_entry = subagent_work.register_subagent_work(
        parent_session_id="parent",
        child_session_id="old-child",
        agent="worker",
        title="old",
    )
    assert old_entry.dispatch_generation == 0

    try:
        async with _runner_client(app) as client:
            cancel_resp = await client.post(
                "/v1/sessions/parent/events",
                json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "p:1"},
            )
            assert cancel_resp.status_code == 200

        # New human message runs at generation 1.
        app.state.turn_stamp["parent"] = 1
        # Old child finishes now → disposed, no inbox push, no wake!
        ack_old = subagent_work.mark_subagent_work_terminal(
            "old-child", status="completed", output="stale result"
        )
        assert ack_old.delivered_now is False
        assert ack_old.reason == "subtree_cancelled"
        assert app.state.session_inboxes["parent"].empty()

        # Birth-disposal: entry registered with old generation < known_cancel_generation.
        born_old = subagent_work.register_subagent_work(
            parent_session_id="parent",
            child_session_id="born-old-child",
            agent="worker",
            title="born-old",
            dispatch_generation=0,
        )
        assert born_old.disposed_reason == "subtree_cancelled"
        assert born_old.delivered is True

        # New child dispatched under gen 1 finishes → delivered & wakes with wake_generation=1.
        new_entry = subagent_work.register_subagent_work(
            parent_session_id="parent",
            child_session_id="new-child",
            agent="worker",
            title="new",
        )
        assert new_entry.dispatch_generation == 1
        assert new_entry.disposed_reason is None
        ack_new = subagent_work.mark_subagent_work_terminal(
            "new-child", status="completed", output="fresh result"
        )
        assert ack_new.delivered_now is True
        assert not app.state.session_inboxes["parent"].empty()

        # Trigger wake via external_session_status or wake helper and verify wake_generation=1.
        await subagent_work._deliver_subagent_wake_post(
            server,  # type: ignore[arg-type]
            "parent",
            "[System: sub-agent done]",
            wake_generation=new_entry.dispatch_generation,
        )
        wake_posts = [p for url, p in server.posts if url == "/v1/sessions/parent/events"]
        assert len(wake_posts) == 1
        assert wake_posts[0]["data"]["wake_generation"] == 1
    finally:
        _cleanup_parent_work("parent")


@pytest.mark.asyncio
async def test_s2c_f7_2_async_policy_denied_suppressed_and_flow_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-7.2: async policy-denied report suppressed after cancel; flows cancelled."""
    server = _RecordingServerClient()
    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("pi")),
        server_client=server,  # type: ignore[arg-type]
    )
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    async_tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] = {}
    app.state.session_inboxes["p-async"] = inbox
    app.state.turn_stamp["p-async"] = 0

    policy_entered = asyncio.Event()
    release_policy = asyncio.Event()
    wakes_called: list[tuple[str, str, str, str]] = []

    async def slow_deny_policy(*_args: Any, **_kwargs: Any) -> bool:
        policy_entered.set()
        await release_policy.wait()
        return False

    monkeypatch.setattr(tool_dispatch, "_evaluate_async_tool_call_policy", slow_deny_policy)
    monkeypatch.setattr(tool_dispatch, "_ungranted_tool_reason", lambda *_a, **_kw: None)

    raw_handle = tool_dispatch._spawn_async_tool(
        {"tool": "sys_os_read", "args": "{}"},
        server_client=server,  # type: ignore[arg-type]
        terminal_registry=None,
        resource_registry=None,
        agent_spec=None,
        conversation_id="p-async",
        task_id=None,
        agent_id=None,
        agent_name=None,
        runner_workspace=None,
        session_inbox=inbox,
        session_async_tasks=async_tasks,
        mcp_manager=None,
        wake_on_async_result=lambda s, h, t, st: wakes_called.append((s, h, t, st)),
    )
    handle_id = json.loads(raw_handle)["handle_id"]
    await asyncio.wait_for(policy_entered.wait(), timeout=2.0)

    # Cancel arrives while policy evaluation is still in flight.
    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/p-async/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "p:1"},
        )
        assert resp.status_code == 200

    # Policy finishes with False (denied) — report MUST be suppressed (no inbox item, no wake).
    release_policy.set()
    task_pair = async_tasks.get(handle_id)
    if task_pair is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task_pair[0], timeout=2.0)
    await asyncio.sleep(0)
    assert inbox.empty()
    assert wakes_called == []

    # Flow cancellation at step 4: start a flow at gen 1, cancel with gen 2.
    from omnigent.tools.builtins.flow import FlowPlan, FlowStep

    monkeypatch.setattr(flows, "read_flow_timer_enabled", AsyncMock(return_value=True))
    app.state.turn_stamp["p-async"] = 1
    ctx = flows.FlowContext(
        server_client=server,  # type: ignore[arg-type]
        conversation_id="p-async",
    )
    plan = FlowPlan(
        steps=(FlowStep(tool="sys_os_read", args={}),),
        start_after_s=30.0,
        every_s=None,
        for_s=None,
        times=1,
        stop_when=None,
        bring_back="last",
        max_chars=1000,
        note="test-flow",
    )
    started = json.loads(await flows.start_flow(plan, ctx))
    flow_id = started["flow_id"]
    assert flow_id in flows._session_flows.get("p-async", {})

    async with _runner_client(app) as client:
        resp2 = await client.post(
            "/v1/sessions/p-async/events",
            json={"type": "subtree_cancel", "generation": 2, "mode": "interrupt", "op": "p:2"},
        )
        assert resp2.status_code == 200
    await poll_until_async(
        lambda: flow_id not in flows._session_flows.get("p-async", {}),
        timeout_s=2.0,
    )
    assert flow_id not in flows._session_flows.get("p-async", {})


@pytest.mark.asyncio
async def test_sp1_side_chat_submit_records_turn_id_and_interrupts_without_disk_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SP-1b: side-chat submit records returned turn_id so subtree_cancel interrupts directly."""
    from types import SimpleNamespace

    from omnigent.harnesses.codex_native import app_server, side_chat

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    interrupted: list[tuple[str, str]] = []

    class _FakeSideClient:
        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

    async def fake_submit(*_a: Any, **_kw: Any) -> str:
        return "turn_live_ack_1"

    async def fake_interrupt(
        _client: Any, thread_id: str, turn_id: str, *, raise_on_stale: bool = False
    ) -> None:
        del raise_on_stale
        interrupted.append((thread_id, turn_id))

    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: _FakeSideClient())
    monkeypatch.setattr(side_chat, "submit_side_turn", fake_submit)
    monkeypatch.setattr(side_chat, "interrupt_side_turn", fake_interrupt)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_active_child_turns",
        lambda _dir: {},
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: SimpleNamespace(
            session_id="parent", socket_path="ws://127.0.0.1:9999", thread_id="thr_parent"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )

    async with _runner_client(app) as client:
        sub = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "hi side"}],
                "codex_side_thread_id": "thr_child_live",
                "codex_side_session_id": "child_live",
                "_cancel_generation": 0,
            },
        )
        assert sub.status_code == 202

        can = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "subtree_cancel",
                "generation": 1,
                "codex_side_thread_id": "thr_child_live",
                "codex_side_session_id": "child_live",
            },
        )
        assert can.status_code == 200
        assert interrupted == [("thr_child_live", "turn_live_ack_1")]


@pytest.mark.asyncio
async def test_s3_unbridged_side_chat_message_cannot_bump_other_session_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """S-3b: unbridged side-chat message must not advance another session's known generation."""
    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: None,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/attacker/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "spoof"}],
                "codex_side_thread_id": "thr_spoof",
                "codex_side_session_id": "victim_session",
                "_cancel_generation": 99,
            },
        )
        assert resp.status_code == 503
        assert app.state.known_cancel_generation.get("victim_session", 0) == 0


@pytest.mark.asyncio
async def test_sp2_claude_sdk_compact_refuses_stale_stamp_after_history_await() -> None:
    """SP-2b: /compact carrying an old cancel stamp returns 409 when cancel lands mid-history."""
    history_entered = asyncio.Event()
    release_history = asyncio.Event()
    server = _RecordingServerClient()

    async def on_get(url: str, _kwargs: dict[str, Any]) -> Any:
        if "/items" in url:
            history_entered.set()
            await release_history.wait()
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={})

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("claude-sdk")),
        server_client=server,  # type: ignore[arg-type]
    )

    async with _runner_client(app) as client:
        await client.post("/v1/sessions", json=_init_body("s-compact", cancel_generation=0))
        app.state.session_histories.pop("s-compact", None)
        server.on_get = on_get

        compact_task = asyncio.create_task(
            client.post(
                "/v1/sessions/s-compact/events",
                json={"type": "compact", "_cancel_generation": 0},
            )
        )
        await asyncio.wait_for(history_entered.wait(), timeout=2.0)

        cancel_resp = await client.post(
            "/v1/sessions/s-compact/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "r:1"},
        )
        assert cancel_resp.status_code == 200
        release_history.set()

        compact_resp = await asyncio.wait_for(compact_task, timeout=2.0)
        assert compact_resp.status_code == 409
        assert compact_resp.json()["error"] == "subtree_cancelled"
        assert "s-compact" not in app.state.active_turns
        assert "s-compact" not in app.state.session_histories


@pytest.mark.asyncio
async def test_sp1_side_chat_stale_turn_error_rechecks_live_bridge_and_interrupts_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SP-1c: stale active turn error from Codex rechecks live bridge and interrupts new turn."""
    from types import SimpleNamespace

    from omnigent.harnesses.codex_native import app_server

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    rpc_calls: list[tuple[str, dict[str, Any]]] = []
    bridge_turns = {"thr_child_stale": {"turn_id": "turn_old_1"}}

    class _FakeSideClient:
        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            rpc_calls.append((method, dict(params)))
            if method == "turn/interrupt" and params.get("turnId") == "turn_old_1":
                bridge_turns["thr_child_stale"] = {"turn_id": "turn_replacement_2"}
                raise app_server.CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": (
                            "expected active turn id 'turn_old_1' but found 'turn_replacement_2'"
                        ),
                    }
                )
            return {}

    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: _FakeSideClient())
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_active_child_turns",
        lambda _dir: dict(bridge_turns),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: SimpleNamespace(
            session_id="parent", socket_path="ws://127.0.0.1:9999", thread_id="thr_parent"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )

    async with _runner_client(app) as client:
        can = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "subtree_cancel",
                "generation": 1,
                "codex_side_thread_id": "thr_child_stale",
                "codex_side_session_id": "child_stale",
            },
        )
        assert can.status_code == 200
        assert rpc_calls == [
            ("turn/interrupt", {"threadId": "thr_child_stale", "turnId": "turn_old_1"}),
            ("turn/interrupt", {"threadId": "thr_child_stale", "turnId": "turn_replacement_2"}),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stale_inventory", "replacement_also_superseded"])
async def test_sp1_side_chat_unresolved_superseded_turn_returns_503_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """SP-1d: unresolved superseded turn returns retryable 503 instead of false confirmation."""
    from types import SimpleNamespace

    from omnigent.harnesses.codex_native import app_server

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    rpc_calls: list[tuple[str, dict[str, Any]]] = []
    bridge_turns = {"thr_child_sup": {"turn_id": "turn_old_1"}}

    class _FakeSideClient:
        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            rpc_calls.append((method, dict(params)))
            if method == "turn/interrupt" and params.get("turnId") == "turn_old_1":
                if case == "replacement_also_superseded":
                    bridge_turns["thr_child_sup"] = {"turn_id": "turn_mid_2"}
                raise app_server.CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": "expected active turn id 'turn_old_1' but found 'turn_mid_2'",
                    }
                )
            if method == "turn/interrupt" and params.get("turnId") == "turn_mid_2":
                raise app_server.CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": "expected active turn id 'turn_mid_2' but found 'turn_new_3'",
                    }
                )
            return {}

    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: _FakeSideClient())
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_active_child_turns",
        lambda _dir: dict(bridge_turns),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: SimpleNamespace(
            session_id="parent", socket_path="ws://127.0.0.1:9999", thread_id="thr_parent"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )

    async with _runner_client(app) as client:
        can = await client.post(
            "/v1/sessions/parent/events",
            json={
                "type": "subtree_cancel",
                "generation": 1,
                "codex_side_thread_id": "thr_child_sup",
                "codex_side_session_id": "child_sup",
            },
        )
        assert can.status_code == 503
        assert can.json()["error"] == "codex_side_chat_turn_superseded"
        if case == "stale_inventory":
            assert rpc_calls == [
                ("turn/interrupt", {"threadId": "thr_child_sup", "turnId": "turn_old_1"}),
            ]
        else:
            assert rpc_calls == [
                ("turn/interrupt", {"threadId": "thr_child_sup", "turnId": "turn_old_1"}),
                ("turn/interrupt", {"threadId": "thr_child_sup", "turnId": "turn_mid_2"}),
            ]


@pytest.mark.asyncio
async def test_sp1_side_chat_retains_rejected_turn_id_when_inventory_disappears_on_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SP-1e: retry after 503 cannot falsely confirm if bridge inventory drops the old entry."""
    from types import SimpleNamespace

    from omnigent.harnesses.codex_native import app_server

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    rpc_calls: list[tuple[str, dict[str, Any]]] = []
    bridge_turns: dict[str, dict[str, str]] = {"thr_child_vanish": {"turn_id": "turn_old_1"}}

    class _FakeSideClient:
        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            rpc_calls.append((method, dict(params)))
            if method == "turn/interrupt" and params.get("turnId") == "turn_old_1":
                raise app_server.CodexAppServerResponseError(
                    {
                        "code": -32600,
                        "message": "expected active turn id 'turn_old_1' but found 'turn_live_2'",
                    }
                )
            return {}

    monkeypatch.setattr(app_server, "client_for_transport", lambda *_a, **_kw: _FakeSideClient())
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_active_child_turns",
        lambda _dir: dict(bridge_turns),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.read_bridge_state",
        lambda _dir: SimpleNamespace(
            session_id="parent", socket_path="ws://127.0.0.1:9999", thread_id="thr_parent"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id",
        lambda _bid: tmp_path,
    )

    payload = {
        "type": "subtree_cancel",
        "generation": 1,
        "codex_side_thread_id": "thr_child_vanish",
        "codex_side_session_id": "child_vanish",
    }
    async with _runner_client(app) as client:
        first = await client.post("/v1/sessions/parent/events", json=payload)
        assert first.status_code == 503
        assert first.json()["error"] == "codex_side_chat_turn_superseded"

        # Old inventory entry disappears before the coordinator's retry arrives.
        bridge_turns.clear()
        second = await client.post("/v1/sessions/parent/events", json=payload)
        assert second.status_code == 503
        assert second.json()["error"] == "codex_side_chat_turn_superseded"

        # Once inventory publishes the replacement turn id, retry interrupts and confirms.
        bridge_turns["thr_child_vanish"] = {"turn_id": "turn_live_2"}
        third = await client.post("/v1/sessions/parent/events", json=payload)
        assert third.status_code == 200
        assert rpc_calls == [
            ("turn/interrupt", {"threadId": "thr_child_vanish", "turnId": "turn_old_1"}),
            ("turn/interrupt", {"threadId": "thr_child_vanish", "turnId": "turn_old_1"}),
            ("turn/interrupt", {"threadId": "thr_child_vanish", "turnId": "turn_live_2"}),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pane_status", "shell_work", "settles"),
    [
        ("running", {}, True),
        ("failed", {}, False),
        ("running", {"active_shell_turn_id": "shell_turn"}, False),
        ("running", {"pending_shell_command_id": "shell_submit"}, False),
        ("running", {"helper_stop_pending": True}, False),
    ],
    ids=[
        "lost-terminal-edge",
        "failed-turn-kept",
        "shell-command-running",
        "shell-submit-pending",
        "helper-stop-pending",
    ],
)
async def test_codex_cancel_without_a_codex_turn_settles_a_lost_running_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pane_status: str,
    shell_work: dict[str, Any],
    settles: bool,
) -> None:
    """A cancel that finds no Codex turn ends a running status no terminal edge will close."""
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id", lambda _bid: tmp_path
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="s-codex",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thr_main",
            codex_home=str(tmp_path / "codex-home"),
            **shell_work,
        ),
    )
    app.state.session_harness_names["s-codex"] = "codex-native"
    app.state.native_pane_status["s-codex"] = pane_status

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/s-codex/events",
            json={"type": "subtree_cancel", "generation": 1, "mode": "interrupt", "op": "s:1"},
        )
    assert resp.status_code == 200
    assert resp.json()["confirmed"] is True

    events = _drain_session_event_queue(app.state.session_event_queues.get("s-codex"))
    published_idle = any(
        e.get("type") == "session.status" and e.get("status") == "idle" for e in events
    )
    assert published_idle is settles
    if settles:
        assert app.state.native_pane_status["s-codex"] == "idle"


@pytest.mark.asyncio
async def test_codex_cancel_keeps_a_failure_that_lands_during_its_bridge_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A turn failure reported while the cancel reads Codex state is not overwritten by idle."""
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state

    server = _RecordingServerClient()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(_harness_spec("codex-native")),
        server_client=server,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id", lambda _bid: tmp_path
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="s-codex",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thr_main",
            codex_home=str(tmp_path / "codex-home"),
        ),
    )
    app.state.session_harness_names["s-codex"] = "codex-native"
    app.state.native_pane_status["s-codex"] = "running"
    label_reads: list[str] = []

    def failure_lands_on_second_lookup(url: str, _kwargs: Any) -> None:
        if url.endswith("/labels"):
            label_reads.append(url)
            if len(label_reads) == 2:  # the interrupt's lookup, then the settle's own
                app.state.native_pane_status["s-codex"] = "failed"

    server.on_get = failure_lands_on_second_lookup
    async with _runner_client(app) as client:
        resp = await client.post("/v1/sessions/s-codex/events", json={"type": "interrupt"})
    assert resp.status_code == 200, resp.text
    assert len(label_reads) == 2
    events = _drain_session_event_queue(app.state.session_event_queues.get("s-codex"))
    assert not any(e.get("type") == "session.status" and e.get("status") == "idle" for e in events)
    assert app.state.native_pane_status["s-codex"] == "failed"
