"""Focused tests for explicit ``queue`` / ``steer`` delivery modes and strict steer boundaries.

Covers:
1. ``ExecutorAdapter`` + ``HarnessScaffold`` synchronous strict steer resolution
   (unsupported harness like ``ag-acp`` -> 409 ``harness_unsupported``; active
   steerable harness -> 200 ``steered``; stale/idle turn -> 409 ``no_active_turn``;
   default ``delivery_mode=None`` keeps 204 behaviour unchanged).
2. ``CodexNativeExecutor`` strict steer refuses stale/missing active turn without
   falling back to ``turn/start``.
3. Runner ``post_session_events`` enforcing ``queue`` (never mid-turn inject; drains
   on turn end for both SDK/ACP and native panes) and strict ``steer`` (refuses idle,
   awaiting approval, dialog open, slash commands, and non-steerable harnesses without
   buffering).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.inner.executor import (
    EnqueuedContent,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    TextChunk,
    ToolSpec,
    TurnComplete,
)
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter


class _GateExecutor(Executor):
    """Minimal in-process executor whose turn blocks on an asyncio Event."""

    def __init__(self, *, steerable: bool, accept_steer: bool = True) -> None:
        self._steerable = steerable
        self._accept_steer = accept_steer
        self.turn_started = asyncio.Event()
        self.release_turn = asyncio.Event()
        self.steered_messages: list[EnqueuedContent] = []

    def supports_live_message_queue(self) -> bool:
        return self._steerable

    async def enqueue_session_message(self, session_key: str, content: EnqueuedContent) -> bool:
        del session_key
        if not self._steerable or not self._accept_steer:
            return False
        self.steered_messages.append(content)
        return True

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        del messages, tools, system_prompt, config
        self.turn_started.set()
        await self.release_turn.wait()
        yield TextChunk(text="done")
        yield TurnComplete(response=None)


@pytest.mark.asyncio
async def test_scaffold_strict_steer_refuses_unsupported_harness_synchronously() -> None:
    """A strict steer to an executor without live steering returns 409 ``harness_unsupported``."""
    executor = _GateExecutor(steerable=False)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    app = adapter.build()
    app.state.conversation_id = "conv_acp_test"
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://harness") as client:
        turn_task = asyncio.create_task(
            client.post(
                "/v1/sessions/conv_acp_test/events",
                json={"type": "message", "role": "user", "model": "ag-acp", "content": "start"},
            )
        )
        await asyncio.wait_for(executor.turn_started.wait(), timeout=5.0)

        steer_resp = await client.post(
            "/v1/sessions/conv_acp_test/events",
            json={
                "type": "message",
                "role": "user",
                "model": "ag-acp",
                "content": "stop now",
                "delivery_mode": "steer",
                "injection_id": "inj_strict_1",
            },
        )
        assert steer_resp.status_code == 409
        body = steer_resp.json()
        assert body["error"] == "steer_refused"
        assert body["reason"] == "harness_unsupported"

        # Default (delivery_mode omitted) keeps legacy 204 behaviour unchanged.
        default_resp = await client.post(
            "/v1/sessions/conv_acp_test/events",
            json={
                "type": "message",
                "role": "user",
                "model": "ag-acp",
                "content": "legacy nudge",
                "injection_id": "inj_legacy_1",
            },
        )
        assert default_resp.status_code == 204

        executor.release_turn.set()
        turn_resp = await asyncio.wait_for(turn_task, timeout=5.0)
        assert turn_resp.status_code == 200


@pytest.mark.asyncio
async def test_scaffold_strict_steer_accepts_steerable_and_refuses_idle_or_rejected() -> None:
    """Strict steer returns 200 on accept, 409 ``no_active_turn`` when idle or rejected."""
    executor = _GateExecutor(steerable=True, accept_steer=True)
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    app = adapter.build()
    app.state.conversation_id = "conv_steer_test"
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://harness") as client:
        # Idle -> 409 no_active_turn (must NOT start a new turn).
        idle_resp = await client.post(
            "/v1/sessions/conv_steer_test/events",
            json={
                "type": "message",
                "role": "user",
                "model": "pi",
                "content": "steer idle",
                "delivery_mode": "steer",
            },
        )
        assert idle_resp.status_code == 409
        assert idle_resp.json()["reason"] == "no_active_turn"
        assert not executor.turn_started.is_set()

        # Start active turn.
        turn_task = asyncio.create_task(
            client.post(
                "/v1/sessions/conv_steer_test/events",
                json={"type": "message", "role": "user", "model": "pi", "content": "work"},
            )
        )
        await asyncio.wait_for(executor.turn_started.wait(), timeout=5.0)

        # Steer accepted -> 200 steered.
        ok_resp = await client.post(
            "/v1/sessions/conv_steer_test/events",
            json={
                "type": "message",
                "role": "user",
                "model": "pi",
                "content": "change course",
                "delivery_mode": "steer",
                "injection_id": "inj_strict_ok",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "steered"
        assert executor.steered_messages == ["change course"]

        # Executor refuses (e.g. turn ended in vendor runtime) -> 409 no_active_turn.
        executor._accept_steer = False
        rej_resp = await client.post(
            "/v1/sessions/conv_steer_test/events",
            json={
                "type": "message",
                "role": "user",
                "model": "pi",
                "content": "too late",
                "delivery_mode": "steer",
                "injection_id": "inj_strict_rej",
            },
        )
        assert rej_resp.status_code == 409
        assert rej_resp.json()["error"] == "steer_refused"
        assert rej_resp.json()["reason"] == "no_active_turn"

        executor.release_turn.set()
        turn_resp = await asyncio.wait_for(turn_task, timeout=5.0)
        assert turn_resp.status_code == 200


@pytest.mark.asyncio
async def test_codex_native_strict_steer_never_falls_back_to_turn_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``strict_steer=True``, stale ``turn/steer`` refuses instead of ``turn/start``."""
    from omnigent.harnesses.codex_native.app_server import CodexAppServerResponseError
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
    from omnigent.inner import codex_native_executor as mod

    bridge_dir = tmp_path / "codex_bridge"
    bridge_dir.mkdir()
    state = CodexNativeBridgeState(
        session_id="conv_codex_strict",
        thread_id="thread_1",
        socket_path=str(tmp_path / "codex.sock"),
        codex_home=str(tmp_path / "codex_home"),
        active_turn_id="turn_1",
    )
    write_bridge_state(bridge_dir, state)

    methods: list[str] = []

    class _FakeClient:
        async def request(
            self, method: str, params: dict[str, Any], **_kwargs: Any
        ) -> dict[str, Any]:
            methods.append(method)
            if method == "turn/steer":
                raise CodexAppServerResponseError(
                    {"code": -32600, "message": "no active turn to steer"}
                )
            raise AssertionError(f"unexpected RPC {method}")

        async def close(self) -> None:
            return None

    async def _fake_connect(_state: Any) -> _FakeClient:
        return _FakeClient()

    monkeypatch.setattr(mod, "_connect_to_app_server", _fake_connect)
    monkeypatch.setattr(mod, "_require_codex_binding", lambda *_a, **_k: None)

    executor = mod.CodexNativeExecutor(bridge_dir=bridge_dir)
    events = [
        ev
        async for ev in executor.run_turn(
            messages=[Message(role="user", content="steer now")],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(extra={"delivery_mode": "steer"}),
        )
    ]
    assert methods == ["turn/steer"]
    assert any(isinstance(ev, ExecutorError) and ev.code == "no_active_turn" for ev in events)


@pytest.mark.asyncio
async def test_runner_post_session_events_enforces_queue_and_strict_steer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner ``post_session_events`` honours ``queue`` and strict ``steer``."""
    from omnigent.runner.app import create_runner_app
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    harness_posts: list[dict[str, Any]] = []
    harness_reply: dict[str, tuple[int, dict[str, Any]]] = {
        "next": (
            409,
            {"error": "steer_refused", "reason": "harness_unsupported", "detail": "no steer"},
        )
    }

    class _FakePM(HarnessProcessManager):
        def __init__(self) -> None:
            self._sessions = {"conv_sdk"}
            self._active = {"conv_sdk"}

        def has_session(self, conversation_id: str) -> bool:
            return conversation_id in self._sessions

        def has_active_turn(self, conversation_id: str) -> bool:
            return conversation_id in self._active

        async def get_client(self, conversation_id: str, harness: str) -> httpx.AsyncClient:
            del conversation_id, harness

            def _handler(request: httpx.Request) -> httpx.Response:
                harness_posts.append(json.loads(request.content))
                code, body = harness_reply["next"]
                return httpx.Response(code, json=body)

            return httpx.AsyncClient(
                transport=httpx.MockTransport(_handler),
                base_url="http://harness",
            )

    pm = _FakePM()
    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"labels": {}, "claimed": True})
        ),
        base_url="http://server",
    )
    app = create_runner_app(process_manager=pm, server_client=server_client)
    # Seed an active turn for conv_sdk.
    hold = asyncio.Event()

    async def _hold_turn() -> None:
        await hold.wait()

    turn_task = asyncio.create_task(_hold_turn())
    app.state.active_turns["conv_sdk"] = turn_task
    app.state.live_response_id["conv_sdk"] = "resp_live_1"

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
            # 1. queue mode during active turn: buffered, NEVER forwarded to harness.
            q_resp = await client.post(
                "/v1/sessions/conv_sdk/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "run next"}],
                    "delivery_mode": "queue",
                },
            )
            assert q_resp.status_code == 202
            assert q_resp.json()["delivery_outcome"] == "queued"
            assert harness_posts == []
            assert len(app.state.session_message_buffers["conv_sdk"]) == 1

            # 2. steer mode when harness refuses (e.g. ag-acp) -> 409, NOT buffered.
            s_ref = await client.post(
                "/v1/sessions/conv_sdk/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "stop now"}],
                    "delivery_mode": "steer",
                },
            )
            assert s_ref.status_code == 409
            assert s_ref.json()["error"] == "steer_refused"
            assert s_ref.json()["reason"] == "harness_unsupported"
            assert len(harness_posts) == 1
            assert harness_posts[0]["delivery_mode"] == "steer"
            assert len(app.state.session_message_buffers["conv_sdk"]) == 1

            # 3. steer mode when harness accepts -> 202 steered, NOT buffered.
            harness_reply["next"] = (200, {"status": "steered"})
            s_ok = await client.post(
                "/v1/sessions/conv_sdk/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "pivot now"}],
                    "delivery_mode": "steer",
                },
            )
            assert s_ok.status_code == 202
            assert s_ok.json()["delivery_outcome"] == "steered"
            assert len(app.state.session_message_buffers["conv_sdk"]) == 1

            # Legacy 204 harness (does not confirm steer) -> 502 steer_unconfirmed.
            harness_reply["next"] = (204, {})
            s_legacy = await client.post(
                "/v1/sessions/conv_sdk/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "legacy 204"}],
                    "delivery_mode": "steer",
                },
            )
            assert s_legacy.status_code == 502
            assert s_legacy.json()["error"] == "steer_ambiguous"
            assert s_legacy.json()["reason"] == "steer_unconfirmed"

            # 4. steer mode when idle -> 409 no_active_turn.
            s_idle = await client.post(
                "/v1/sessions/conv_idle/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer idle"}],
                    "delivery_mode": "steer",
                },
            )
            assert s_idle.status_code == 409
            assert s_idle.json()["reason"] == "no_active_turn"

            # 5. Native pane running + queue mode -> buffered without starting run_turn,
            #    strict steer while running -> posts strict_native_steer synchronously,
            #    and steer mode on native idle -> 409 no_active_turn.
            app.state.session_harness_names["conv_nat"] = "claude-native"
            app.state.native_pane_status["conv_nat"] = "running"
            nat_q = await client.post(
                "/v1/sessions/conv_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "wait for next turn"}],
                    "delivery_mode": "queue",
                },
            )
            assert nat_q.status_code == 202
            assert nat_q.json()["delivery_outcome"] == "queued"
            assert len(app.state.session_message_buffers["conv_nat"]) == 1

            # Native strict steer refused by executor (SSE response.failed) -> 409 with code.
            native_sse_reply: dict[str, str] = {
                "body": (
                    'data: {"type": "response.failed", "response": {"error": '
                    '{"code": "blocked_on_prompt", "message": "Claude prompt is open"}}}\n\n'
                )
            }

            async def _native_get_client(
                conversation_id: str,
                harness: str,
                *,
                env: dict[str, str] | None = None,
            ) -> httpx.AsyncClient:
                del conversation_id, env
                if harness == "claude-native":

                    def _nat_handler(request: httpx.Request) -> httpx.Response:
                        harness_posts.append(json.loads(request.content))
                        return httpx.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            content=native_sse_reply["body"].encode("utf-8"),
                        )

                    return httpx.AsyncClient(
                        transport=httpx.MockTransport(_nat_handler),
                        base_url="http://harness",
                    )
                return await _FakePM.get_client(pm, "conv_sdk", harness)

            monkeypatch.setattr(pm, "get_client", _native_get_client)

            nat_s_ref = await client.post(
                "/v1/sessions/conv_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer prompt open"}],
                    "delivery_mode": "steer",
                },
            )
            assert nat_s_ref.status_code == 409
            assert nat_s_ref.json()["error"] == "steer_refused"
            assert nat_s_ref.json()["reason"] == "blocked_on_prompt"
            assert harness_posts[-1].get("strict_native_steer") is True
            assert "delivery_mode" not in harness_posts[-1]

            import time as _time

            native_sse_reply["body"] = (
                'data: {"type": "response.created", "response": {"id": "resp_nat_1"}}\n\n'
                f'data: {{"type": "input.execution.claim", "claim_id": "clm_1", '
                f'"claim": {{"input_id": "pend_1", "boundary": "native_delivery", '
                f'"turn_id": "resp_nat_1", "delivery_attempt_id": "att_1", '
                f'"admission_deadline": {_time.time() + 30.0}}}}}\n\n'
                'data: {"type": "response.completed", "response": {}}\n\n'
            )
            nat_s_ok = await client.post(
                "/v1/sessions/conv_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer running native"}],
                    "pending_id": "pend_1",
                    "delivery_mode": "steer",
                },
            )
            assert nat_s_ok.status_code == 202
            assert nat_s_ok.json()["delivery_outcome"] == "steered"
            assert any(p.get("type") == "input_execution_result" for p in harness_posts)

            # pi-native uses async inbox polling without synchronous delivery ack -> refused.
            app.state.session_harness_names["conv_pi_nat"] = "pi-native"
            app.state.native_pane_status["conv_pi_nat"] = "running"
            pi_nat_ref = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer pi native"}],
                    "delivery_mode": "steer",
                },
            )
            assert pi_nat_ref.status_code == 409
            assert pi_nat_ref.json()["reason"] == "harness_unsupported"

            app.state.native_pane_status["conv_nat"] = "idle"
            nat_s_idle = await client.post(
                "/v1/sessions/conv_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer idle native"}],
                    "delivery_mode": "steer",
                },
            )
            assert nat_s_idle.status_code == 409
            assert nat_s_idle.json()["reason"] == "no_active_turn"
    finally:
        hold.set()
        await turn_task
        await server_client.aclose()


@pytest.mark.asyncio
async def test_pi_rpc_strict_steer_awaits_vendor_ack_without_failing_turn() -> None:
    """Pi RPC strict steer waits for JSON-RPC response and never fails the active turn."""
    from omnigent.inner.pi_executor import PiExecutor, _PiSessionState

    sent: list[dict[str, Any]] = []

    class _FakeRpc:
        async def send_command(self, cmd: dict[str, Any]) -> None:
            sent.append(cmd)
            cmd_id = cmd["id"]
            waiter = state.steer_waiters[cmd_id]
            # First steer accepted, second steer refused by Pi.
            waiter.set_result(len(sent) == 1)

    executor = PiExecutor.__new__(PiExecutor)
    state = _PiSessionState(rpc=_FakeRpc(), peer_turn_active=True)  # type: ignore[arg-type]
    executor._session_states = {"sk": state}

    assert await executor.enqueue_strict_steer("sk", "pivot now") is True
    assert await executor.enqueue_strict_steer("sk", "too late") is False
    assert sent[0]["type"] == "steer" and sent[0]["id"].startswith("steer_")
    assert state.steer_waiters == {}

    # Idle (peer_turn_active=False) refuses immediately without writing to stdin.
    state.peer_turn_active = False
    assert await executor.enqueue_strict_steer("sk", "idle steer") is False
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_codex_side_child_refuses_strict_steer() -> None:
    """Codex side-child forwarding refuses ``delivery_mode='steer'`` with 409."""
    from omnigent.entities.conversation import Conversation
    from omnigent.server.routes._sessions.common import _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY
    from omnigent.server.routes._sessions.orchestration import (
        SteerRefusedError,
        _forward_codex_side_chat_turn,
    )
    from omnigent.server.routes.sessions import SessionEventInput

    conv = Conversation(
        id="conv_side_child",
        title="Side",
        agent_id="agent_1",
        parent_conversation_id="conv_parent",
        root_conversation_id="conv_parent",
        created_at=0,
        updated_at=0,
        labels={_CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: "thread_side_1"},
    )
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: (_ for _ in ()).throw(AssertionError("called"))
        ),
        base_url="http://runner",
    )
    try:
        with pytest.raises(SteerRefusedError) as exc_info:
            await _forward_codex_side_chat_turn(
                conv,
                SessionEventInput(
                    type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": "steer side"}],
                        "delivery_mode": "steer",
                    },
                ),
                runner_client,
            )
        assert exc_info.value.reason == "harness_unsupported"
    finally:
        await runner_client.aclose()
