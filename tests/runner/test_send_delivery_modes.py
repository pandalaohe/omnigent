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
import contextlib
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

        async def get_client(
            self,
            conversation_id: str,
            harness: str,
            *,
            env: dict[str, str] | None = None,
        ) -> httpx.AsyncClient:
            del conversation_id, harness, env

            def _handler(request: httpx.Request) -> httpx.Response:
                harness_posts.append(json.loads(request.content))
                code, body = harness_reply["next"]
                return httpx.Response(code, json=body)

            return httpx.AsyncClient(
                transport=httpx.MockTransport(_handler),
                base_url="http://harness",
            )

    pm = _FakePM()
    refused_pending = "pending_" + "a" * 32
    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json={"labels": {}, "claimed": refused_pending not in req.url.path}
            )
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
                'data: {"type": "response.completed", "response": {}, "input_received": true}\n\n'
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
            assert nat_s_ok.json()["input_received"] is True
            assert any(p.get("type") == "input_execution_result" for p in harness_posts)

            # pi-native supports strict steer via synchronous extension acks, carrying
            # expected_native_turn_id captured by the real external_session_status handler.
            app.state.session_harness_names["conv_pi_nat"] = "pi-native"
            app.state.native_pane_status["conv_pi_nat"] = "running"

            # Without a live turn_id, strict steer refuses closed as no_active_turn.
            pi_no_id = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer without id"}],
                    "delivery_mode": "steer",
                },
            )
            assert pi_no_id.status_code == 409
            assert pi_no_id.json()["reason"] == "no_active_turn"

            status_resp = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "running", "response_id": "pi-turn-42"},
                },
            )
            assert status_resp.status_code == 204
            pi_sse_reply: dict[str, str] = {
                "body": 'data: {"type": "response.completed", "response": {}}\n\n'
            }

            async def _pi_and_native_get_client(
                conversation_id: str,
                harness: str,
                *,
                env: dict[str, str] | None = None,
            ) -> httpx.AsyncClient:
                if harness == "pi-native":

                    def _pi_handler(request: httpx.Request) -> httpx.Response:
                        harness_posts.append(json.loads(request.content))
                        return httpx.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            content=pi_sse_reply["body"].encode("utf-8"),
                        )

                    return httpx.AsyncClient(
                        transport=httpx.MockTransport(_pi_handler),
                        base_url="http://harness",
                    )
                return await _native_get_client(conversation_id, harness, env=env)

            monkeypatch.setattr(pm, "get_client", _pi_and_native_get_client)
            posts_before = len(harness_posts)
            denied = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "delivery_mode": "steer",
                    "content": [{"type": "input_text", "text": "held peer"}],
                    "pending_id": refused_pending,
                    "delivery_attempt_id": "b" * 32,
                    "_peer_input_claim": True,
                },
            )
            assert denied.status_code == 409
            assert denied.json()["reason"] == "native_input_claim_refused"
            assert len(harness_posts) == posts_before
            pi_nat_ok = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer pi native"}],
                    "delivery_mode": "steer",
                },
            )
            assert pi_nat_ok.status_code == 202
            assert pi_nat_ok.json()["delivery_outcome"] == "steered"
            assert harness_posts[-1].get("strict_native_steer") is True
            assert harness_posts[-1].get("expected_native_turn_id") == "pi-turn-42"

            pi_sse_reply["body"] = (
                'data: {"type": "response.failed", "response": {"error": '
                '{"code": "compacting", "message": "Pi is compacting", "undelivered": true}}}\n\n'
            )
            pi_nat_ref = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer pi compacting"}],
                    "delivery_mode": "steer",
                },
            )
            assert pi_nat_ref.status_code == 409
            assert pi_nat_ref.json()["reason"] == "compacting"

            pi_sse_reply["body"] = (
                'data: {"type": "response.failed", "response": {"error": '
                '{"code": "native_input_delivery_uncertain", '
                '"message": "consumed without ack", "undelivered": false}}}\n\n'
            )
            pi_nat_ambig = await client.post(
                "/v1/sessions/conv_pi_nat/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "steer pi uncertain"}],
                    "delivery_mode": "steer",
                },
            )
            assert pi_nat_ambig.status_code == 502
            assert pi_nat_ambig.json()["error"] == "steer_ambiguous"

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


@pytest.mark.asyncio
async def test_runner_acp_timer_and_runtime_notice_queue_and_drain_in_fifo_turns() -> None:
    """Verified runtime notices and queued messages queue on ag-acp and drain in own turns."""
    from omnigent.runner.app import create_runner_app
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    harness_posts: list[dict[str, Any]] = []
    drained_turn_texts: list[str] = []

    class _FakePM(HarnessProcessManager):
        def __init__(self) -> None:
            super().__init__()
            self._sessions = {"conv_ag"}
            self._active = {"conv_ag"}

        def has_session(self, conversation_id: str) -> bool:
            return conversation_id in self._sessions

        def has_active_turn(self, conversation_id: str) -> bool:
            return conversation_id in self._active

        async def get_client(
            self,
            conversation_id: str,
            harness: str,
            *,
            env: dict[str, str] | None = None,
        ) -> httpx.AsyncClient:
            del conversation_id, harness, env

            def _handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content)
                harness_posts.append(body)
                if body.get("delivery_mode") == "steer":
                    return httpx.Response(200, json={"status": "steered"})
                if "conv_ag" in app.state.active_turns and "injection_id" in body:
                    return httpx.Response(204)
                # New turn started by _drain_next_turn: extract the latest user message text
                # from the history list and return SSE completion.
                content = body.get("content", [])
                if isinstance(content, list) and content:
                    last = content[-1]
                    if isinstance(last, dict) and last.get("type") == "message":
                        blocks = last.get("content", [])
                        text = (
                            blocks[0]["text"]
                            if isinstance(blocks, list)
                            and blocks
                            and isinstance(blocks[0], dict)
                            and "text" in blocks[0]
                            else str(blocks)
                        )
                    elif isinstance(last, dict) and "text" in last:
                        text = str(last["text"])
                    else:
                        text = str(last)
                else:
                    text = str(content)
                drained_turn_texts.append(text)
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=(
                        b'data: {"type": "response.created", "response": {"id": "resp_drain"}}\n\n'
                        b'data: {"type": "response.completed", "response": {}}\n\n'
                    ),
                )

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
    hold = asyncio.Event()

    async def _hold_turn() -> None:
        await hold.wait()

    turn_task = asyncio.create_task(_hold_turn())
    app.state.active_turns["conv_ag"] = turn_task
    app.state.live_response_id["conv_ag"] = "resp_ag_live_1"
    app.state.session_harness_names["conv_ag"] = "ag-acp"

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
            # 1. Verified timer notice (runtime_notice=True) queues, NEVER forwards mid-turn.
            timer_resp = await client.post(
                "/v1/sessions/conv_ag/events",
                json={
                    "type": "message",
                    "role": "user",
                    "is_meta": True,
                    "runtime_notice": True,
                    "content": [{"type": "input_text", "text": "[System: timer t1 fired]"}],
                },
            )
            assert timer_resp.status_code == 202
            assert harness_posts == []

            # 2. Server-verified sub-agent wake notice queues too.
            notice_resp = await client.post(
                "/v1/sessions/conv_ag/events",
                json={
                    "type": "message",
                    "role": "user",
                    "runtime_notice": True,
                    "content": [{"type": "input_text", "text": "[System: sub-agent done]"}],
                },
            )
            assert notice_resp.status_code == 202
            assert harness_posts == []

            # 3. Explicit delivery_mode="queue" from composer/MCP queues too.
            queued_resp = await client.post(
                "/v1/sessions/conv_ag/events",
                json={
                    "type": "message",
                    "role": "user",
                    "delivery_mode": "queue",
                    "content": [{"type": "input_text", "text": "queued follow-up"}],
                },
            )
            assert queued_resp.status_code == 202
            assert queued_resp.json()["delivery_outcome"] == "queued"
            assert harness_posts == []
            assert len(app.state.session_message_buffers["conv_ag"]) == 3

            # 4. Untrusted is_meta=True alone (without server-verified runtime_notice) is NOT
            #    treated as a runner notice; human default steer still forwards mid-turn.
            untrusted_meta = await client.post(
                "/v1/sessions/conv_ag/events",
                json={
                    "type": "message",
                    "role": "user",
                    "is_meta": True,
                    "content": [{"type": "input_text", "text": "untrusted meta"}],
                },
            )
            assert untrusted_meta.status_code == 202
            assert len(harness_posts) == 1
            assert harness_posts[0]["content"] == [
                {"type": "input_text", "text": "untrusted meta"}
            ]
            # Remove the untrusted_meta buffer entry (legacy default-mode steer is also buffered
            # until turn acks injection_id; here we test the three queued items draining next).
            app.state.session_message_buffers["conv_ag"].pop()

            # 5. Explicit strict steer forwards synchronously and succeeds without buffering.
            strict_steer = await client.post(
                "/v1/sessions/conv_ag/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "strict pivot"}],
                    "delivery_mode": "steer",
                },
            )
            assert strict_steer.status_code == 202
            assert strict_steer.json()["delivery_outcome"] == "steered"
            assert len(harness_posts) == 2
            assert harness_posts[1]["delivery_mode"] == "steer"
            assert len(app.state.session_message_buffers["conv_ag"]) == 3

            # 6. End the active turn and drain the runner queue: all three queued items
            #    (timer, sub-agent notice, explicit queued user message) must dispatch
            #    as THREE separate turns in FIFO order, never coalesced or dropped.
            hold.set()
            await turn_task
            app.state.active_turns.pop("conv_ag", None)
            app.state.live_response_id.pop("conv_ag", None)
            pm._active.discard("conv_ag")

            await app.state.check_and_start_next_turn("conv_ag")
            deadline = asyncio.get_running_loop().time() + 5.0
            while app.state.active_turns.get(
                "conv_ag"
            ) is not None or app.state.session_message_buffers.get("conv_ag"):
                assert asyncio.get_running_loop().time() < deadline
                next_task = app.state.active_turns.get("conv_ag")
                if next_task is not None:
                    await asyncio.wait_for(next_task, timeout=5.0)
                await asyncio.sleep(0.01)

            assert drained_turn_texts == [
                "[System: timer t1 fired]",
                "[System: sub-agent done]",
                "queued follow-up",
            ]
            assert "conv_ag" not in app.state.session_message_buffers
    finally:
        hold.set()
        await turn_task
        await server_client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("active_turn_id", "queued"),
    [(None, False), ("turn_live", True)],
    ids=["codex-runs-no-turn", "codex-turn-live"],
)
async def test_codex_queue_after_a_lost_terminal_edge_starts_the_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, active_turn_id: str | None, queued: bool
) -> None:
    """Queued input waits for a live Codex turn, but a stale running status does not hold it."""
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    app, _pm = await _build_app_for_spec(_harness_spec("codex-native"))
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id", lambda _bid: tmp_path
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id="conv_codex",
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thr_main",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )
    app.state.session_harness_names["conv_codex"] = "codex-native"
    app.state.native_pane_status["conv_codex"] = "running"

    async with _runner_client(app) as client:
        resp = await client.post(
            "/v1/sessions/conv_codex/events",
            json={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "next step"}],
                "delivery_mode": "queue",
            },
        )
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == ("queued" if queued else "accepted")
    assert bool(app.state.session_message_buffers.get("conv_codex")) is queued


@pytest.mark.asyncio
async def test_runner_guidance_ack_reaches_only_the_original_codex_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState, write_bridge_state
    from omnigent.inner.codex_native_executor import CodexNativeExecutor
    from tests.runner.conftest import _build_app_for_spec, _runner_client
    from tests.runner.native_helpers import _harness_spec

    session_id = "conv_codex_guidance"
    message_id = "3" * 32
    rpc: list[tuple[str, dict[str, Any]]] = []

    def entry(item: dict[str, Any], started: int, completed: int) -> dict[str, Any]:
        return {
            "turnId": "turn_original",
            "item": item,
            "startedAtMs": started,
            "completedAtMs": completed,
        }

    class _MockCodex:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            pass

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            rpc.append((method, params))
            if method == "thread/items/list":
                work = {
                    "type": "commandExecution",
                    "id": "check_result",
                    "source": "agent",
                    "status": "completed",
                    "exitCode": 0,
                    "aggregatedOutput": "private result",
                }
                receipt = {"type": "userMessage", "id": "guidance", "clientId": message_id}
                return {"result": {"data": [entry(work, 101, 102), entry(receipt, 99, 100)]}}
            if method == "thread/turns/list":
                return {"result": {"data": [{"id": "turn_original", "status": "completed"}]}}
            assert method == "turn/steer"
            return {"result": {"turnId": "turn_original"}}

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server.CodexAppServerClient", _MockCodex
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.bridge_dir_for_bridge_id", lambda _bid: tmp_path
    )
    write_bridge_state(
        tmp_path,
        CodexNativeBridgeState(
            session_id=session_id,
            socket_path=str(tmp_path / "app-server.sock"),
            thread_id="thread_original",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id="turn_original",
        ),
    )
    harness = ExecutorAdapter(executor_factory=lambda: CodexNativeExecutor(bridge_dir=tmp_path))
    harness_app = harness.build()
    harness_app.state.conversation_id = session_id
    app, pm = await _build_app_for_spec(_harness_spec("codex-native"))
    app.state.session_harness_names[session_id] = "codex-native"
    app.state.native_pane_status[session_id] = "running"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness_app), base_url="http://harness.test"
        ) as native_client,
        _runner_client(app) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("tunnel", 0)),
            base_url="http://runner.test",
        ) as tunnel_client,
    ):

        async def native(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
            return native_client

        monkeypatch.setattr(pm, "get_client", native)
        url = f"/v1/sessions/{session_id}/events"
        body = {
            "type": "message",
            "role": "user",
            "model": "fixture",
            "content": [{"type": "input_text", "text": "Check the existing result."}],
            "delivery_mode": "steer",
            "stable_id": message_id,
            "delivery_attempt_id": message_id,
            "_cancel_generation": 0,
        }
        for mismatch in (
            {"thread_id": "thread_other", "turn_id": "turn_original"},
            {"thread_id": "thread_original", "turn_id": "turn_other"},
        ):
            refused = await client.post(url, json={**body, "_decline_guidance_target": mismatch})
            assert refused.status_code == 409, refused.text
            assert refused.json()["reason"] == "approval_turn_changed"
        targeted = {
            **body,
            "_decline_guidance_target": {
                "thread_id": "thread_original",
                "turn_id": "turn_original",
            },
        }
        app.state.known_cancel_generation[session_id] = 1
        stale = await client.post(url, json=targeted)
        assert stale.status_code == 409
        assert stale.json()["error"] == "subtree_cancelled"
        assert rpc == []
        response = await client.post(url, json={**targeted, "_cancel_generation": 1})
        status_url = f"/v1/sessions/{session_id}/decline-guidance-progress"
        query = {
            "thread_id": "thread_original",
            "turn_id": "turn_original",
            "message_id": message_id,
        }
        direct = await client.get(status_url, params={**query, "cancel_generation": 1})
        assert direct.json() == {"status": "unavailable"}
        cancelled = await tunnel_client.get(status_url, params={**query, "cancel_generation": 0})
        assert cancelled.json() == {"status": "unavailable"}
        assert len(rpc) == 1
        for _ in range(2):
            observed = await tunnel_client.get(
                status_url, params={**query, "cancel_generation": 1}
            )
            assert observed.json() == {"status": "continued"}
            assert observed.headers["Cache-Control"] == "no-store"
    assert response.status_code == 202, response.text
    assert response.json()["decline_guidance_ack"] == message_id
    assert [method for method, _ in rpc] == [
        "turn/steer",
        "thread/turns/list",
        "thread/items/list",
        "thread/turns/list",
        "thread/items/list",
    ]
    assert rpc[0][1]["expectedTurnId"] == "turn_original"
    assert rpc[0][1]["clientUserMessageId"] == message_id
    assert rpc[2][1]["turnId"] == "turn_original"
    assert not app.state.session_message_buffers.get(session_id)


def _posted_body_text(body: dict[str, Any]) -> str:
    content = body.get("content", [])
    last = content[-1] if isinstance(content, list) and content else {}
    blocks = last.get("content", []) if isinstance(last, dict) else []
    return str(blocks[0]["text"]) if isinstance(blocks, list) and blocks else str(last)


async def _build_pi_native_app(
    conv_id: str,
    server_handler: Any,
    *,
    sse_frames: list[str] | None = None,
) -> tuple[Any, Any, Any, httpx.AsyncClient]:
    """Create a pi-native runner app using the shared scripted harness helpers."""
    from omnigent.runner.app import create_runner_app
    from omnigent.spec.types import AgentSpec, ExecutorSpec
    from tests.runner.conftest import (
        _FakeProcessManager,
        _ScriptedHarnessClient,
        _spec_resolver_returning,
        _sse,
    )

    class _RecordingHarnessClient(_ScriptedHarnessClient):
        def __init__(self, frames: list[str]) -> None:
            super().__init__(frames)
            self.delivered_texts: list[str] = []

        def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
            self.delivered_texts.append(_posted_body_text(json))
            return super().stream(method, url, json=json, timeout=timeout)

    frames = sse_frames or [
        _sse({"type": "response.created", "response": {"id": f"resp_{conv_id}"}}),
        _sse({"type": "response.completed", "response": {"id": f"resp_{conv_id}"}}),
    ]
    harness_client = _RecordingHarnessClient(frames)
    pm = _FakeProcessManager(harness_client)
    spec = AgentSpec(
        spec_version=1,
        name="pi-native-ui",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}),
    )
    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(server_handler),
        base_url="http://server",
    )
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=await _spec_resolver_returning(spec),
        server_client=server_client,
    )
    return app, pm, harness_client, server_client


@pytest.mark.asyncio
async def test_pi_native_pty_quiescence_idle_recovers_raced_queue_and_avoids_double_delivery() -> (
    None
):
    """PTY quiescence idle and failed edges rescue raced buffers cleanly once."""
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _runner_client

    conv_id = "conv_pi_pty_idle_race"
    inject_race = False
    session_get_calls = 0
    items_get_calls = 0
    race_injections = 0
    snapshot_entered = asyncio.Event()
    release_snapshot = asyncio.Event()

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        nonlocal inject_race, session_get_calls, items_get_calls, race_injections
        if request.method == "GET" and request.url.path == f"/v1/sessions/{conv_id}":
            session_get_calls += 1
            if inject_race:
                inject_race = False
                race_injections += 1
                # Simulate a post-turn PTY prompt redraw arriving while external_session_status
                # awaits _session_snapshot before _maybe_drain_queued_native_turn runs.
                snapshot_entered.set()
                await asyncio.wait_for(release_snapshot.wait(), timeout=5.0)
            return httpx.Response(
                200,
                json={"id": conv_id, "agent_id": "ag", "labels": {}, "claimed": True},
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{conv_id}/items":
            items_get_calls += 1
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={"id": conv_id, "labels": {}, "claimed": True})

    app, _pm, harness_client, server_client = await _build_pi_native_app(conv_id, _server_handler)
    ext_idle_task: asyncio.Task[httpx.Response] | None = None

    try:
        async with _runner_client(app, permission_harness="pi-native") as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert created.status_code == 201, created.text
            app.state.session_harness_names[conv_id] = "pi-native"
            publish = app.state.session_resource_registry._session_status_publisher
            assert publish is not None
            publish(conv_id, "running", None)
            assert app.state.native_pane_status[conv_id] == "running"

            q_resp = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "queued-1"}],
                    "delivery_mode": "queue",
                },
            )
            assert q_resp.status_code == 202, q_resp.text
            assert q_resp.json()["delivery_outcome"] == "queued"
            assert len(app.state.session_message_buffers[conv_id]) == 1
            assert harness_client.posted_bodies == []

            reset_resp = await client.post(
                f"/v1/sessions/{conv_id}/agent-cache/reset", json={"agent_id": "ag"}
            )
            assert reset_resp.status_code == 200
            app.state.session_harness_names[conv_id] = "pi-native"

            session_gets_before_ext_idle = session_get_calls
            items_gets_before_ext_idle = items_get_calls
            inject_race = True
            ext_idle_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={"type": "external_session_status", "data": {"status": "idle"}},
                )
            )
            await asyncio.wait_for(snapshot_entered.wait(), timeout=5.0)
            assert app.state.native_pane_status[conv_id] == "idle"
            assert len(app.state.session_message_buffers[conv_id]) == 1
            assert harness_client.posted_bodies == []

            publish(conv_id, "running", None)
            release_snapshot.set()
            ext_idle = await asyncio.wait_for(ext_idle_task, timeout=5.0)
            ext_idle_task = None
            inject_race = False
            assert ext_idle.status_code == 204
            assert race_injections == 1
            assert session_get_calls == session_gets_before_ext_idle + 1
            assert items_get_calls == items_gets_before_ext_idle
            assert app.state.native_pane_status[conv_id] == "running"
            assert len(app.state.session_message_buffers[conv_id]) == 1
            assert harness_client.posted_bodies == []

            # Repeated PTY quiescence idle edges alone must rescue the buffer once.
            publish(conv_id, "idle", None)
            publish(conv_id, "idle", None)
            await poll_until_async(
                lambda: (
                    len(harness_client.posted_bodies) == 1
                    and not app.state.session_message_buffers.get(conv_id)
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )

            # A subsequent external idle edge hits warm snapshot cache and skips /items.
            session_gets_before_second_idle = session_get_calls
            items_gets_before_second_idle = items_get_calls
            ext_idle_2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert ext_idle_2.status_code == 204
            assert session_get_calls == session_gets_before_second_idle
            assert items_get_calls == items_gets_before_second_idle
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert harness_client.delivered_texts == ["queued-1"]

            # PTY quiescence failed edge also drains a newly queued message once.
            publish(conv_id, "running", None)
            q_failed = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "queued-failed"}],
                    "delivery_mode": "queue",
                },
            )
            assert q_failed.status_code == 202
            assert q_failed.json()["delivery_outcome"] == "queued"
            publish(conv_id, "failed", None)
            await poll_until_async(
                lambda: (
                    len(harness_client.posted_bodies) == 2
                    and not app.state.session_message_buffers.get(conv_id)
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            assert harness_client.delivered_texts == [
                "queued-1",
                "queued-failed",
            ]
    finally:
        release_snapshot.set()
        if ext_idle_task is not None:
            ext_idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ext_idle_task
        await server_client.aclose()


@pytest.mark.asyncio
async def test_pi_native_followup_post_onto_orphaned_idle_buffer_drains_fifo() -> None:
    """A new POST onto an idle non-empty buffer returns queued and drains mixed inputs in FIFO."""
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _runner_client

    conv_id = "conv_pi_post_drain_fifo"
    app, _pm, harness_client, server_client = await _build_pi_native_app(
        conv_id,
        lambda _req: httpx.Response(200, json={"labels": {}, "claimed": True}),
    )

    try:
        async with _runner_client(app, permission_harness="pi-native") as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert created.status_code == 201, created.text
            app.state.session_harness_names[conv_id] = "pi-native"
            app.state.native_pane_status[conv_id] = "running"

            q1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "q1"}],
                    "delivery_mode": "queue",
                },
            )
            assert q1.status_code == 202
            assert q1.json()["delivery_outcome"] == "queued"

            # Default POST while running and buffer is already non-empty buffers behind q1
            # with honest delivery_outcome="queued" and respects running guard.
            d1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "d1"}],
                },
            )
            assert d1.status_code == 202
            assert d1.json()["delivery_outcome"] == "queued"
            assert len(app.state.session_message_buffers[conv_id]) == 2
            assert harness_client.posted_bodies == []

            # Simulate an orphaned buffer whose pane is now idle without firing a new idle edge.
            app.state.native_pane_status[conv_id] = "idle"
            d2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "d2"}],
                },
            )
            assert d2.status_code == 202
            assert d2.json()["delivery_outcome"] == "queued"

            # Only q1 starts; d1 and d2 must wait for new idle edges rather than steering q1.
            await poll_until_async(
                lambda: (
                    len(harness_client.delivered_texts) == 1
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert harness_client.delivered_texts == ["q1"]
            assert len(app.state.session_message_buffers[conv_id]) == 2

            publish = app.state.session_resource_registry._session_status_publisher
            assert publish is not None
            publish(conv_id, "idle", None)
            await poll_until_async(
                lambda: (
                    len(harness_client.delivered_texts) == 2
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            assert harness_client.delivered_texts == ["q1", "d1"]
            assert len(app.state.session_message_buffers[conv_id]) == 1

            publish(conv_id, "idle", None)
            await poll_until_async(
                lambda: (
                    len(harness_client.delivered_texts) == 3
                    and not app.state.session_message_buffers.get(conv_id)
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            assert harness_client.delivered_texts == ["q1", "d1", "d2"]
    finally:
        await server_client.aclose()


@pytest.mark.asyncio
async def test_pi_native_drain_guards_hold_active_turn_running_and_signin() -> None:
    """Recovery drains hold for active turn, sign-in hold, cancel hold, and running flip."""
    import time as _time

    from omnigent.runner.app import _SignInHold
    from tests.runner.conftest import _runner_client

    conv_id = "conv_pi_drain_guards"
    app, pm, harness_client, server_client = await _build_pi_native_app(
        conv_id,
        lambda _req: httpx.Response(200, json={"labels": {}, "claimed": True}),
    )
    hold = asyncio.Event()
    active_task = asyncio.create_task(hold.wait())
    try:
        async with _runner_client(app, permission_harness="pi-native") as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert created.status_code == 201, created.text
            app.state.session_harness_names[conv_id] = "pi-native"
            calls_before_guards = len(pm.get_client_calls)
            publish = app.state.session_resource_registry._session_status_publisher
            assert publish is not None

            # 1. Active turn guard holds PTY idle drain.
            app.state.active_turns[conv_id] = active_task
            app.state.session_message_buffers[conv_id] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "held-active"}],
                    "delivery_mode": "queue",
                }
            ]
            publish(conv_id, "idle", None)
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert len(app.state.session_message_buffers[conv_id]) == 1
            assert len(pm.get_client_calls) == calls_before_guards
            assert harness_client.posted_bodies == []

            # 2. Sign-in hold guard holds PTY idle drain and follow-up POST drain.
            app.state.active_turns.pop(conv_id, None)
            app.state.sign_in_holds[conv_id] = _SignInHold(
                deadline=_time.monotonic() + 60.0, waiting=True
            )
            publish(conv_id, "idle", None)
            post_during_hold = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "held-signin"}],
                },
            )
            assert post_during_hold.status_code == 202
            assert post_during_hold.json()["delivery_outcome"] == "queued"
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert len(app.state.session_message_buffers[conv_id]) == 2
            assert len(pm.get_client_calls) == calls_before_guards

            # 3. Running guard holds buffered follow-up POST drain even for default-mode head.
            app.state.sign_in_holds.pop(conv_id, None)
            app.state.session_message_buffers[conv_id] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "held-default-running"}],
                }
            ]
            publish(conv_id, "running", None)
            post_during_running = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "held-running-2"}],
                },
            )
            assert post_during_running.status_code == 202
            assert post_during_running.json()["delivery_outcome"] == "queued"
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert len(app.state.session_message_buffers[conv_id]) == 2
            assert len(pm.get_client_calls) == calls_before_guards

            # 4. Cancel hold prevents drain on idle.
            app.state.cancel_hold[conv_id] = (0, [])
            publish(conv_id, "idle", None)
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert len(app.state.session_message_buffers[conv_id]) == 2
            assert harness_client.posted_bodies == []
    finally:
        app.state.cancel_hold.pop(conv_id, None)
        hold.set()
        await active_task
        await server_client.aclose()


@pytest.mark.asyncio
async def test_pi_native_recovery_defers_during_external_settlement_and_running_flip() -> None:
    """Settlement holds queued turns from first lookup, and running flips hold via PTY trigger."""
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _runner_client

    conv_id = "conv_pi_settlement_defer"
    items_entered = asyncio.Event()
    release_items = asyncio.Event()
    gate_items = False
    session_get_entered = asyncio.Event()
    release_session_get = asyncio.Event()
    gate_session_get = False
    conv_id_for_gate = conv_id

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gate_session_get
        if request.method == "GET" and request.url.path == f"/v1/sessions/{conv_id_for_gate}":
            if gate_session_get:
                gate_session_get = False
                session_get_entered.set()
                await release_session_get.wait()
            return httpx.Response(
                200,
                json={
                    "id": conv_id_for_gate,
                    "agent_id": "ag",
                    "agent_name": "pi-worker",
                    "labels": {},
                    "claimed": True,
                },
            )
        if (
            request.method == "GET"
            and request.url.path == f"/v1/sessions/{conv_id_for_gate}/items"
        ):
            if gate_items:
                items_entered.set()
                await release_items.wait()
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={"id": conv_id_for_gate, "labels": {}, "claimed": True})

    app, _pm, harness_client, server_client = await _build_pi_native_app(conv_id, _server_handler)
    try:
        async with _runner_client(app, permission_harness="pi-native") as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert created.status_code == 201, created.text
            app.state.session_harness_names[conv_id] = "pi-native"
            publish = app.state.session_resource_registry._session_status_publisher
            assert publish is not None
            publish(conv_id, "running", None)

            q1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "after-settle-1"}],
                    "delivery_mode": "queue",
                },
            )
            assert q1.status_code == 202
            assert q1.json()["delivery_outcome"] == "queued"

            # Pause external_session_status on the FIRST lookup (_ensure_subagent_work_entry).
            reset_resp = await client.post(
                f"/v1/sessions/{conv_id}/agent-cache/reset", json={"agent_id": "ag"}
            )
            assert reset_resp.status_code == 200
            app.state.session_harness_names[conv_id] = "pi-native"
            gate_session_get = True
            settle_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {
                            "status": "idle",
                            "turn_completed": True,
                            "turn_outcome": "completed",
                            "output": "turn-1-done",
                        },
                    },
                )
            )
            await asyncio.wait_for(session_get_entered.wait(), timeout=2.0)

            # Both PTY quiescence idle and a follow-up POST must defer while settling.
            publish(conv_id, "idle", None)
            p2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "after-settle-2"}],
                },
            )
            assert p2.status_code == 202
            assert p2.json()["delivery_outcome"] == "queued"
            await app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            assert harness_client.delivered_texts == []
            assert len(app.state.session_message_buffers[conv_id]) == 2

            # Once settlement completes, after-settle-1 drains; after-settle-2 waits for next idle.
            gate_session_get = False
            release_session_get.set()
            settle_resp = await settle_task
            assert settle_resp.status_code == 204
            await poll_until_async(
                lambda: (
                    len(harness_client.delivered_texts) == 1
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            assert harness_client.delivered_texts == ["after-settle-1"]
            publish(conv_id, "idle", None)
            await poll_until_async(
                lambda: (
                    len(harness_client.delivered_texts) == 2
                    and not app.state.session_message_buffers.get(conv_id)
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
            assert harness_client.delivered_texts == [
                "after-settle-1",
                "after-settle-2",
            ]

            # Running flip while recovery via PTY publisher awaits ingest holds default head.
            flip_id = "conv_pi_running_flip"
            created_flip = await client.post(
                "/v1/sessions", json={"session_id": flip_id, "agent_id": "ag"}
            )
            assert created_flip.status_code == 201, created_flip.text
            app.state.session_harness_names[flip_id] = "pi-native"
            items_entered.clear()
            release_items.clear()
            conv_id_for_gate = flip_id
            gate_items = True
            holder_post = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{flip_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "holder"}],
                        "_cancel_generation": 0,
                    },
                )
            )
            await asyncio.wait_for(items_entered.wait(), timeout=2.0)
            app.state.known_cancel_generation[flip_id] = 1
            app.state.session_message_buffers[flip_id] = [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "default-held-on-flip"}],
                    "_cancel_generation": 1,
                }
            ]
            app.state.native_pane_status[flip_id] = "idle"
            # Trigger recovery through PTY publisher (twice to cover deduplication).
            publish(flip_id, "idle", None)
            publish(flip_id, "idle", None)
            await asyncio.sleep(0)
            publish(flip_id, "running", None)
            gate_items = False
            release_items.set()
            holder_resp = await holder_post
            assert holder_resp.status_code == 409
            await app.state.check_and_start_next_turn(flip_id, require_idle_native_pane=True)
            assert harness_client.delivered_texts == [
                "after-settle-1",
                "after-settle-2",
            ]
            assert len(app.state.session_message_buffers[flip_id]) == 1
    finally:
        release_session_get.set()
        release_items.set()
        await server_client.aclose()


@pytest.mark.asyncio
async def test_pi_native_recovery_drain_exits_cleanly_on_session_delete() -> None:
    """Delete exits parked drains and keeps old POST/settlement finalizers harmless."""
    from tests._helpers.polling import poll_until_async
    from tests.runner.conftest import _runner_client

    conv_id = "conv_pi_delete_ingest_cond"
    items_entered = asyncio.Event()
    release_items = asyncio.Event()
    gate_items = False
    session_entered = asyncio.Event()
    release_session = asyncio.Event()
    gate_session = False

    async def _server_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gate_items, gate_session
        if request.method == "GET" and request.url.path == f"/v1/sessions/{conv_id}":
            if gate_session:
                gate_session = False
                session_entered.set()
                await release_session.wait()
            return httpx.Response(
                200,
                json={
                    "id": conv_id,
                    "agent_id": "ag",
                    "agent_name": "pi-worker",
                    "labels": {},
                    "claimed": True,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{conv_id}/items":
            if gate_items:
                gate_items = False
                items_entered.set()
                await release_items.wait()
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={"id": conv_id, "labels": {}, "claimed": True})

    app, _pm, harness_client, server_client = await _build_pi_native_app(conv_id, _server_handler)
    try:
        async with _runner_client(app, permission_harness="pi-native") as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert created.status_code == 201, created.text
            app.state.session_harness_names[conv_id] = "pi-native"

            gate_items = True
            holder_post = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "holder"}],
                    },
                )
            )
            await asyncio.wait_for(items_entered.wait(), timeout=2.0)

            reset_resp = await client.post(
                f"/v1/sessions/{conv_id}/agent-cache/reset", json={"agent_id": "ag"}
            )
            assert reset_resp.status_code == 200
            app.state.session_harness_names[conv_id] = "pi-native"
            gate_session = True
            stale_settle = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "external_session_status",
                        "data": {
                            "status": "idle",
                            "turn_completed": True,
                            "turn_outcome": "completed",
                            "output": "old-done",
                        },
                    },
                )
            )
            await asyncio.wait_for(session_entered.wait(), timeout=2.0)

            drain_task = asyncio.create_task(
                app.state.check_and_start_next_turn(conv_id, require_idle_native_pane=True)
            )
            await asyncio.sleep(0)

            deleted = await client.delete(f"/v1/sessions/{conv_id}")
            assert deleted.status_code == 200
            await asyncio.wait_for(drain_task, timeout=2.0)

            # Recreate same session ID, release both old finalizers, then confirm fresh POST runs.
            recreated = await client.post(
                "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag"}
            )
            assert recreated.status_code == 201, recreated.text
            app.state.session_harness_names[conv_id] = "pi-native"

            gate_items = False
            gate_session = False
            release_items.set()
            release_session.set()
            stale_resp = await stale_settle
            assert stale_resp.status_code == 204
            holder_resp = await holder_post
            assert holder_resp.status_code == 404

            fresh_post = await asyncio.wait_for(
                client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "fresh-after-recreate"}],
                    },
                ),
                timeout=2.0,
            )
            assert fresh_post.status_code == 202
            assert fresh_post.json()["delivery_outcome"] == "started"
            await poll_until_async(
                lambda: (
                    "fresh-after-recreate" in harness_client.delivered_texts
                    and conv_id not in app.state.active_turns
                ),
                timeout_s=5.0,
            )
    finally:
        release_items.set()
        release_session.set()
        await server_client.aclose()
