"""Tests for ACP executor timeout configuration."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from omnigent.inner import acp_harness
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.runtime.harnesses import _scaffold

_TIMEOUT_ENV = "HARNESS_ACP_PROMPT_TIMEOUT_S"
_PRINT_TIMEOUT = (
    "from omnigent.inner.acp_executor import _PROMPT_TIMEOUT_SECONDS; "
    "print(_PROMPT_TIMEOUT_SECONDS)"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_handshake_and_auth_retry_use_agent_timeout(configured: bool) -> None:
    config = (
        AcpAgentConfig(command="x", omnigent_mcp=False, init_timeout_s=120.5)
        if configured
        else AcpAgentConfig(command="x", omnigent_mcp=False)
    )
    ex = AcpExecutor(config)
    methods: list[str] = []

    async def respond(msg: dict) -> None:
        method = msg["method"]
        methods.append(method)
        if method == "initialize":
            response = {"result": {"authMethods": [{"id": "cached_token"}]}}
        elif method == "session/new" and not ex._authenticated:
            response = {"error": {"code": -32000, "message": "Authentication required"}}
        else:
            response = {"result": {"sessionId": "session"}}
        ex._pending.pop(msg["id"]).set_result(response)

    with (
        patch.object(ex, "_send", side_effect=respond),
        patch.object(ex, "_rpc", wraps=ex._rpc) as rpc,
    ):
        await ex._ensure_initialized()
        assert await ex._ensure_session() == "session"
    assert methods == ["initialize", "session/new", "authenticate", "session/new"]
    assert [call.kwargs["timeout"] for call in rpc.call_args_list] == [
        120.5 if configured else 180.0
    ] * 4


@pytest.mark.asyncio
async def test_initialize_timeout_names_configured_deadline() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="silent acp", name="Silent", init_timeout_s=0.01))
    with patch.object(ex, "_send", new=AsyncMock()):
        with pytest.raises(TimeoutError, match=r"Silent.*initialize within 0\.01s"):
            await ex._ensure_initialized()
    assert not ex._pending


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["slow", "hang", "stop"])
async def test_initialize_slow_reply_hang_and_cancellation(outcome) -> None:
    # Scale the default to milliseconds; the peer answers after the old 30s cut.
    config = AcpAgentConfig(
        command="test-agent",
        omnigent_mcp=False,
        init_timeout_s=AcpAgentConfig(command="test-agent").init_timeout_s / 1000,
    )
    ex = AcpExecutor(config)
    started = asyncio.Event()
    replies = []

    async def respond(msg):
        started.set()
        if outcome == "slow":

            async def later():
                await asyncio.sleep(0.045)
                ex._pending[msg["id"]].set_result({"result": {}})

            replies.append(asyncio.create_task(later()))

    with patch.object(ex, "_send", side_effect=respond):
        task = asyncio.create_task(ex._ensure_initialized())
        await started.wait()
        if outcome == "stop":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "hang":
            with pytest.raises(TimeoutError, match="initialize"):
                await task
        else:
            await task
            assert ex._initialized
    assert not ex._pending
    await asyncio.gather(*replies)


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "bad", ""])
def test_harness_rejects_invalid_init_timeout(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    from omnigent.inner.acp_harness import _build_acp_executor

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "x")
    monkeypatch.setenv("HARNESS_ACP_INIT_TIMEOUT_S", value)
    with pytest.raises(ValueError):
        _build_acp_executor()


def _subprocess_env(value: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if value is None:
        env.pop(_TIMEOUT_ENV, None)
    else:
        env[_TIMEOUT_ENV] = value
    return env


def test_prompt_timeout_defaults_and_override() -> None:
    assert (
        subprocess.check_output(
            [sys.executable, "-c", _PRINT_TIMEOUT],
            env=_subprocess_env(None),
            text=True,
        ).strip()
        == "None"
    )
    assert (
        subprocess.check_output(
            [sys.executable, "-c", _PRINT_TIMEOUT],
            env=_subprocess_env("7200"),
            text=True,
        ).strip()
        == "7200.0"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("watchdog", [None, "idle", "absolute"])
async def test_acp_app_only_uses_explicit_harness_watchdogs(
    monkeypatch: pytest.MonkeyPatch, watchdog: str | None
) -> None:
    monkeypatch.setattr(_scaffold, "_TURN_IDLE_TIMEOUT_S", 0.02)
    monkeypatch.setattr(_scaffold, "_TURN_ABSOLUTE_TIMEOUT_S", 0.04)
    monkeypatch.setattr(
        _scaffold, "_CONFIGURED_TURN_IDLE_TIMEOUT", "0.02" if watchdog == "idle" else None
    )
    monkeypatch.setattr(
        _scaffold, "_CONFIGURED_TURN_ABSOLUTE_TIMEOUT", "0.04" if watchdog == "absolute" else None
    )
    monkeypatch.setattr(_scaffold, "_WEDGED_TURN_RECOVERY_RETRIES", 0)
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False))
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "s1"
    monkeypatch.setattr(executor, "close", AsyncMock())
    monkeypatch.setattr(acp_harness, "_build_acp_executor", lambda _extension: executor)
    replies: list[asyncio.TimerHandle] = []

    async def send(message: dict) -> None:
        if message.get("method") == "session/prompt":
            pending = executor._pending[message["id"]]
            replies.append(
                asyncio.get_running_loop().call_later(
                    0.10, pending.set_result, {"result": {"stopReason": "end_turn"}}
                )
            )

    monkeypatch.setattr(executor, "_send", send)
    try:
        app = acp_harness.create_app()
        app.state.conversation_id = "conv_acp"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await asyncio.wait_for(
                client.post(
                    "/v1/sessions/conv_acp/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "test-agent",
                        "content": [{"type": "input_text", "text": "Build"}],
                    },
                ),
                timeout=5.0,
            )
        response.raise_for_status()
        if watchdog is None:
            assert "event: response.completed" in response.text
        else:
            assert "event: response.failed" in response.text
            assert f"harness {watchdog} watchdog" in response.text
    finally:
        for reply in replies:
            reply.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["silent", "late-update", "pre-prompt", "acknowledged"])
async def test_acp_app_stop_completes_and_reaps_unconfirmed_turns(
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
) -> None:
    from omnigent.inner import acp_executor

    monkeypatch.setattr(acp_executor, "ACP_CANCEL_GRACE_SECONDS", 0.05)
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False))
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "s1"
    closed = asyncio.Event()
    close = AsyncMock(side_effect=closed.set)
    monkeypatch.setattr(executor, "close", close)
    factory = Mock(return_value=executor)
    monkeypatch.setattr(acp_harness, "_build_acp_executor", factory)

    prompt_sent = asyncio.Event()
    setting_up = asyncio.Event()
    finish_setup = asyncio.Event()
    methods: list[str] = []

    async def sync_tools() -> None:
        setting_up.set()
        await finish_setup.wait()

    if timing == "pre-prompt":
        monkeypatch.setattr(executor, "_sync_session_mcp_tools", sync_tools)

    async def send(message: dict) -> None:
        methods.append(message["method"])
        if message["method"] == "session/prompt":
            prompt_sent.set()
            if timing == "acknowledged" and methods.count("session/prompt") == 2:
                executor._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})
        elif timing == "late-update" and methods.count("session/cancel") == 1:
            executor._queue.put_nowait(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "s1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Late update"},
                        },
                    },
                }
            )
        elif timing == "acknowledged" and executor._active_prompt_future is not None:
            executor._active_prompt_future.set_result({"result": {"stopReason": "cancelled"}})

    monkeypatch.setattr(executor, "_send", send)
    app = acp_harness.create_app()
    app.state.conversation_id = "conv_acp"
    endpoint = "/v1/sessions/conv_acp/events"
    transport = httpx.ASGITransport(app=app)
    body = {
        "type": "message",
        "role": "user",
        "model": "test-agent",
        "content": [{"type": "input_text", "text": "Build"}],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        turn = asyncio.create_task(client.post(endpoint, json=body))
        try:
            started = setting_up if timing == "pre-prompt" else prompt_sent
            await asyncio.wait_for(started.wait(), timeout=5.0)
            interrupt = await client.post(endpoint, json={"type": "interrupt"})
            assert interrupt.status_code == 204
            finish_setup.set()
            response = await asyncio.wait_for(turn, timeout=5.0)
            assert "event: response.cancelled" in response.text
            if timing == "pre-prompt":
                assert "session/prompt" not in methods
            else:
                assert "session/cancel" in methods
            if timing == "acknowledged":
                follow_up = await asyncio.wait_for(client.post(endpoint, json=body), timeout=5.0)
                assert "event: response.completed" in follow_up.text
                factory.assert_called_once()
        finally:
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)

    if timing == "acknowledged":
        assert not closed.is_set()
    else:
        await asyncio.wait_for(closed.wait(), timeout=5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_at", ["setup", "write-lock"])
async def test_acp_app_stop_prevents_prompt_write(
    monkeypatch: pytest.MonkeyPatch, blocked_at: str
) -> None:
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False))
    stdin = Mock(drain=AsyncMock())
    executor._proc = Mock(returncode=None, stdin=stdin)
    executor._initialized = True
    executor._session_id = "s1"
    closed = asyncio.Event()
    monkeypatch.setattr(executor, "close", AsyncMock(side_effect=closed.set))
    monkeypatch.setattr(acp_harness, "_build_acp_executor", lambda _extension: executor)

    waiting = asyncio.Event()
    finish_setup = asyncio.Event()
    lock = executor._write_lock
    hold_write_lock = blocked_at == "write-lock"
    if hold_write_lock:
        await lock.acquire()
        send = executor._send

        async def observe_send(message: dict) -> None:
            if message["method"] == "session/prompt":
                waiting.set()
            await send(message)

        monkeypatch.setattr(executor, "_send", observe_send)
    else:
        interrupt_route = _scaffold.HarnessApp._handle_interrupt_event

        async def sync_tools() -> None:
            waiting.set()
            await finish_setup.wait()

        async def finish_setup_at_stop(harness: _scaffold.HarnessApp):
            response = await interrupt_route(harness)
            # Resume setup after the scaffold records Stop and before the
            # adapter's native interrupt task has a chance to run.
            finish_setup.set()
            return response

        monkeypatch.setattr(executor, "_sync_session_mcp_tools", sync_tools)
        monkeypatch.setattr(_scaffold.HarnessApp, "_handle_interrupt_event", finish_setup_at_stop)

    app = acp_harness.create_app()
    app.state.conversation_id = "conv_acp"
    endpoint = "/v1/sessions/conv_acp/events"
    message = {
        "type": "message",
        "role": "user",
        "model": "test-agent",
        "content": [{"type": "input_text", "text": "Build"}],
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        turn = asyncio.create_task(client.post(endpoint, json=message))
        stop: asyncio.Task[httpx.Response] | None = None
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5.0)
            stop = asyncio.create_task(client.post(endpoint, json={"type": "interrupt"}))
            if hold_write_lock:
                cancel_event = executor._turn_cancel_event
                assert cancel_event is not None
                await asyncio.wait_for(cancel_event.wait(), timeout=5.0)
                lock.release()
                hold_write_lock = False
            assert (await asyncio.wait_for(stop, timeout=5.0)).status_code == 204
            response = await asyncio.wait_for(turn, timeout=5.0)
            assert "event: response.cancelled" in response.text
            await asyncio.wait_for(closed.wait(), timeout=5.0)
        finally:
            if hold_write_lock:
                lock.release()
            tasks = [task for task in (turn, stop) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    methods = [json.loads(call.args[0])["method"] for call in stdin.write.call_args_list]
    assert "session/prompt" not in methods, methods


def test_prompt_timeout_malformed_value_fails_loud() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PRINT_TIMEOUT],
        env=_subprocess_env("not-a-number"),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert _TIMEOUT_ENV in result.stderr.strip().splitlines()[-1]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_prompt_timeout_rejects_non_positive_or_non_finite_values(value: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PRINT_TIMEOUT],
        env=_subprocess_env(value),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert _TIMEOUT_ENV in result.stderr.strip().splitlines()[-1]
