"""Focused tests for Antigravity ACP mid-turn steering and client queueing.

Exercises the wire protocol verified on ``agy acp`` 1.5.20: sending a concurrent
``session/prompt`` while a turn is running causes ``agy`` to resolve the prior
prompt RPC immediately (``stopReason: "end_turn"``, partial step usage) and
continue the turn under the new prompt RPC until that RPC resolves.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from omnigent.inner import acp_executor as acp_executor_module
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import (
    InjectionDeliveryAmbiguous,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    TurnComplete,
)
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from tests._helpers.polling import poll_until_async


class _FakePipeProc:
    """In-memory stdio process pair driving ``AcpExecutor._read_stdout`` directly."""

    def __init__(self, on_send: Any) -> None:
        self.returncode: int | None = None
        self.pid = 424242
        self._stdout = asyncio.StreamReader()
        self._stderr = asyncio.StreamReader()
        self.stdout = self._stdout
        self.stderr = self._stderr
        self._on_send = on_send
        self.sent: list[dict[str, Any]] = []
        self.stdin = self

    def write(self, data: bytes) -> None:
        for line in data.decode("utf-8").splitlines():
            if not line.strip():
                continue
            msg = json.loads(line)
            self.sent.append(msg)
            self._on_send(msg)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def push_stdout(self, msg: dict[str, Any]) -> None:
        self._stdout.feed_data((json.dumps(msg) + "\n").encode("utf-8"))

    def close_stdout(self) -> None:
        self._stdout.feed_eof()
        self._stderr.feed_eof()
        self.returncode = 0


def _attach_fake_proc(
    ex: AcpExecutor,
    on_send: Any,
    *,
    session_id: str = "sess_steer_1",
) -> _FakePipeProc:
    proc = _FakePipeProc(on_send)
    ex._proc = proc  # type: ignore[assignment]
    ex._initialized = True
    ex._session_id = session_id
    ex._active_model = "gemini-4-neon"
    ex._stdout_eof_event = asyncio.Event()
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    return proc


def test_supports_live_message_queue_only_for_agy() -> None:
    agy_ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    generic_ex = AcpExecutor(AcpAgentConfig(command="other-agent --acp"))
    assert agy_ex.supports_live_message_queue() is True
    assert generic_ex.supports_live_message_queue() is False


@pytest.mark.asyncio
async def test_agy_acp_concurrent_prompt_steer_handoff_matches_recorded_protocol() -> None:
    """Replay the recorded ``agy acp`` 1.5.20 handoff: id=1 resolves on id=2, turn ends on id=2."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    tool_started = asyncio.Event()
    steer_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "call_step1",
                            "name": "run_command",
                            "status": "in_progress",
                            "kind": "execute",
                            "title": "sleep 6 && echo STEP1_DONE",
                            "rawInput": {"CommandLine": "sleep 6 && echo STEP1_DONE"},
                        },
                    },
                }
            )
            tool_started.set()
        elif len(prompt_ids) == 2:
            # Recorded agy 1.5.20 behaviour: prior prompt resolves immediately
            # with end_turn and partial usage while the tool finishes and the
            # steered prompt owns the rest of the turn.
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {
                        "stopReason": "end_turn",
                        "usage": {
                            "inputTokens": 23429,
                            "outputTokens": 135,
                            "cachedReadTokens": 0,
                            "cachedWriteTokens": 0,
                            "totalTokens": 23564,
                        },
                    },
                }
            )
            steer_sent.set()

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "Say ALPHA"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(tool_started.wait(), timeout=5.0)
        accepted = await ex.enqueue_session_message("sess", "Change plan: reply BANANA")
        assert accepted is True
        await asyncio.wait_for(steer_sent.wait(), timeout=5.0)
        # Turn must still be running (waiting on id=2), not ended by id=1's handoff.
        await asyncio.sleep(0.05)
        assert not turn_task.done()

        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess_steer_1",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call_step1",
                        "status": "completed",
                        "rawOutput": {"output": "STEP1_DONE\n", "exit_code": 0},
                    },
                },
            }
        )
        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess_steer_1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "BANANA"},
                    },
                },
            }
        )
        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "id": prompt_ids[1],
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 2381,
                        "outputTokens": 66,
                        "cachedReadTokens": 21372,
                        "cachedWriteTokens": 0,
                        "totalTokens": 23819,
                    },
                },
            }
        )
        await asyncio.wait_for(turn_task, timeout=5.0)

        assert any(isinstance(ev, ToolCallRequest) for ev in events)
        assert any(isinstance(ev, ToolCallComplete) for ev in events)
        text = "".join(ev.text for ev in events if isinstance(ev, TextChunk))
        assert text == "BANANA"
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "BANANA"
        assert completions[0].usage == {
            "model": "gemini-4-neon",
            "input_tokens": 23429 + 2381,
            "output_tokens": 135 + 66,
            "total_tokens": 23564 + 23819,
            "cache_read_input_tokens": 21372,
            "cache_creation_input_tokens": 0,
            "context_tokens": 23564 + 23819,
        }
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_chained_concurrent_steers() -> None:
    """Multiple sequential mid-turn steers chain handoffs cleanly within one turn."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        else:
            prev_id = prompt_ids[-2]
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prev_id,
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100}},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "steer 1") is True
        assert await ex.enqueue_session_message("sess", "steer 2") is True
        assert len(prompt_ids) == 3

        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess_steer_1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "FINAL"},
                    },
                },
            }
        )
        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "id": prompt_ids[2],
                "result": {"stopReason": "end_turn", "usage": {"inputTokens": 50}},
            }
        )
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "FINAL"
        assert completions[0].usage is not None
        assert completions[0].usage["input_tokens"] == 250
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_steer_rejected_by_jsonrpc_error_leaves_turn_intact() -> None:
    """A JSON-RPC error on concurrent prompt returns False and leaves the turn alive."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        else:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "turn already in progress"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "rejected steer") is False
        assert not turn_task.done()

        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess_steer_1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "ALPHA"},
                    },
                },
            }
        )
        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "id": prompt_ids[0],
                "result": {"stopReason": "end_turn"},
            }
        )
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "ALPHA"
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_steer_timeout_raises_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    """Silence after sending the concurrent prompt raises InjectionDeliveryAmbiguous."""
    monkeypatch.setattr(acp_executor_module, "_ACP_STEER_CONFIRM_TIMEOUT_SECONDS", 0.05)
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            prompt_ids.append(msg["id"])
            if len(prompt_ids) == 1:
                first_sent.set()

    proc = _attach_fake_proc(ex, on_send)
    turn_task = asyncio.create_task(
        _collect(ex.run_turn([{"role": "user", "content": "start"}], [], ""))
    )
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        with pytest.raises(InjectionDeliveryAmbiguous):
            await ex.enqueue_session_message("sess", "silent steer")
        # While the timed-out steer is still unresolved, a second overlapping
        # steer must refuse immediately without writing another session/prompt.
        sent_before = len(prompt_ids)
        assert await ex.enqueue_session_message("sess", "overlapping steer") is False
        assert len(prompt_ids) == sent_before
    finally:
        proc.close_stdout()
        await asyncio.gather(turn_task, return_exceptions=True)
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_steer_error_and_active_end_turn_in_same_burst() -> None:
    """Error on concurrent prompt followed immediately by active end_turn finishes cleanly."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            # Feed both the rejection of prompt #2 and completion of prompt #1
            # in a single stdout burst to verify wire-order single-writer ownership.
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "already finishing"},
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "ORIGINAL"},
                        },
                    },
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "end_turn"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "late steer") is False
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "ORIGINAL"
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_steer_blocked_on_write_lock_refuses_if_turn_completes() -> None:
    """Holding _write_lock while prompt #1 completes refuses steer without writing prompt #2."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            prompt_ids.append(msg["id"])
            if len(prompt_ids) == 1:
                first_sent.set()

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        await ex._write_lock.acquire()
        steer_task = asyncio.create_task(ex.enqueue_session_message("sess", "blocked steer"))
        await asyncio.sleep(0.02)
        # Original prompt finishes while steer is blocked on _write_lock.
        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "id": prompt_ids[0],
                "result": {"stopReason": "end_turn"},
            }
        )
        await asyncio.wait_for(turn_task, timeout=5.0)
        ex._write_lock.release()
        assert await asyncio.wait_for(steer_task, timeout=5.0) is False
        # Steer must never have written a second session/prompt.
        assert len(prompt_ids) == 1
    finally:
        if ex._write_lock.locked():
            ex._write_lock.release()
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_reverse_order_old_end_turn_then_new_error_completes_cleanly() -> None:
    """``old end_turn`` followed by ``new error`` in one burst rejects steer and completes turn."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "DONE_ORIGINAL"},
                        },
                    },
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 42}},
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "turn already ended"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "too late steer") is False
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "DONE_ORIGINAL"
        assert completions[0].usage is not None
        assert completions[0].usage["input_tokens"] == 42
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_post_write_eof_raises_ambiguous() -> None:
    """Stdout EOF after writing a steer prompt raises InjectionDeliveryAmbiguous."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        prompt_ids.append(msg["id"])
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            # Subprocess crashes / closes stdout right after steer prompt is written.
            proc_holder[0].close_stdout()

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    turn_task = asyncio.create_task(
        _collect(ex.run_turn([{"role": "user", "content": "start"}], [], ""))
    )
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        with pytest.raises(InjectionDeliveryAmbiguous):
            await ex.enqueue_session_message("sess", "steer before crash")
    finally:
        proc.close_stdout()
        await asyncio.gather(turn_task, return_exceptions=True)
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_adapter_preserves_image_blocks_on_steer() -> None:
    """Mixed text + image steer through ExecutorAdapter keeps image blocks in session/prompt."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_msgs: list[dict[str, Any]] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        prompt_msgs.append(msg)
        proc = proc_holder[0]
        if len(prompt_msgs) == 1:
            first_sent.set()
        elif len(prompt_msgs) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_msgs[0]["id"],
                    "result": {"stopReason": "end_turn"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    ex._image_supported = True
    proc_holder.append(proc)

    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    app = adapter.build()
    app.state.conversation_id = "conv_ag_acp_img"
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://harness") as client:
            turn_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_img/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "start",
                    },
                )
            )
            await asyncio.wait_for(first_sent.wait(), timeout=5.0)

            steer_resp = await client.post(
                "/v1/sessions/conv_ag_acp_img/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "ag-acp",
                    "content": [
                        {"type": "input_text", "text": "inspect this"},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,iVBORw0KGgo=",
                        },
                    ],
                    "delivery_mode": "steer",
                    "injection_id": "inj_img_1",
                },
            )
            assert steer_resp.status_code == 200
            assert steer_resp.json()["status"] == "steered"
            steer_blocks = prompt_msgs[1]["params"]["prompt"]
            assert any(
                b.get("type") == "text" and b.get("text") == "inspect this" for b in steer_blocks
            )
            assert any(
                b.get("type") == "image" and b.get("mimeType") == "image/png" for b in steer_blocks
            )

            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_msgs[1]["id"],
                    "result": {"stopReason": "end_turn"},
                }
            )
            assert (await asyncio.wait_for(turn_task, timeout=5.0)).status_code == 200
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_cancelled_prior_prompt_during_steer_raises_ambiguous() -> None:
    """``stopReason: cancelled`` on the prior prompt raises InjectionDeliveryAmbiguous."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        prompt_ids.append(msg["id"])
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "cancelled"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    turn_task = asyncio.create_task(
        _collect(ex.run_turn([{"role": "user", "content": "start"}], [], ""))
    )
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        with pytest.raises(InjectionDeliveryAmbiguous):
            await ex.enqueue_session_message("sess", "steer during cancel")
        await asyncio.wait_for(turn_task, timeout=5.0)
    finally:
        proc.close_stdout()
        await asyncio.gather(turn_task, return_exceptions=True)
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_post_write_cancel_raises_ambiguous() -> None:
    """Cancelling an in-flight steer after bytes are written raises InjectionDeliveryAmbiguous."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    second_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            prompt_ids.append(msg["id"])
            if len(prompt_ids) == 1:
                first_sent.set()
            elif len(prompt_ids) == 2:
                second_sent.set()
        elif msg.get("method") == "session/cancel" and prompt_ids:
            proc_holder[0].push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "cancelled"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    turn_task = asyncio.create_task(
        _collect(ex.run_turn([{"role": "user", "content": "start"}], [], ""))
    )
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        steer_task = asyncio.create_task(ex.enqueue_session_message("sess", "cancel mid-wait"))
        await asyncio.wait_for(second_sent.wait(), timeout=5.0)
        await asyncio.sleep(0.01)
        steer_task.cancel()
        with pytest.raises(InjectionDeliveryAmbiguous):
            await steer_task
    finally:
        proc.close_stdout()
        await asyncio.gather(turn_task, return_exceptions=True)
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_rejected_steer_preserves_background_wait() -> None:
    """A rejected steer after ``old end_turn`` still enters phase-2 background wait."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    tool_started = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "call_bg_1",
                            "name": "run_command",
                            "status": "in_progress",
                            "kind": "execute",
                            "title": "bg job",
                            "rawInput": {"CommandLine": "bg job"},
                        },
                    },
                }
            )
            tool_started.set()
        elif len(prompt_ids) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 77}},
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "already ended"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(tool_started.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "late steer") is False
        # Must stay in background wait while call_bg_1 is still in_progress.
        await poll_until_async(lambda: ex._post_prompt_wait_active, timeout_s=5.0)
        assert not turn_task.done()

        proc.push_stdout(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sess_steer_1",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call_bg_1",
                        "status": "completed",
                        "rawOutput": {"output": "bg done\n", "exit_code": 0},
                    },
                },
            }
        )
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].usage is not None
        assert completions[0].usage["input_tokens"] == 77
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_steer_refused_when_idle_or_in_post_prompt_wait() -> None:
    """Steering returns False without sending when idle or in phase-2 background wait."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    sent: list[dict[str, Any]] = []
    proc = _attach_fake_proc(ex, sent.append)
    try:
        assert await ex.enqueue_session_message("sess", "idle steer") is False
        assert sent == []

        ex._post_prompt_wait_active = True
        assert await ex.enqueue_session_message("sess", "phase2 steer") is False
        assert sent == []
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_strict_steer_through_executor_adapter() -> None:
    """``ExecutorAdapter`` returns 200 steered for ag-acp and 409 when idle."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "end_turn"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)

    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    app = adapter.build()
    app.state.conversation_id = "conv_ag_acp_steer"
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://harness") as client:
            idle_resp = await client.post(
                "/v1/sessions/conv_ag_acp_steer/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "ag-acp",
                    "content": "too early",
                    "delivery_mode": "steer",
                },
            )
            assert idle_resp.status_code == 409
            assert idle_resp.json()["reason"] == "no_active_turn"

            turn_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_steer/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "start",
                    },
                )
            )
            await asyncio.wait_for(first_sent.wait(), timeout=5.0)

            steer_resp = await client.post(
                "/v1/sessions/conv_ag_acp_steer/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "ag-acp",
                    "content": "pivot now",
                    "delivery_mode": "steer",
                    "injection_id": "inj_ag_1",
                },
            )
            assert steer_resp.status_code == 200
            assert steer_resp.json()["status"] == "steered"

            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "PIVOTED"},
                        },
                    },
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[1],
                    "result": {"stopReason": "end_turn"},
                }
            )
            turn_resp = await asyncio.wait_for(turn_task, timeout=5.0)
            assert turn_resp.status_code == 200
            assert "PIVOTED" in turn_resp.text
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_generic_acp_strict_steer_refused_as_harness_unsupported() -> None:
    """Non-agy generic ACP executors still refuse strict steer with 409 harness_unsupported."""
    generic_ex = AcpExecutor(AcpAgentConfig(command="other-agent --acp", omnigent_mcp=False))
    generic_started = asyncio.Event()
    generic_prompt_ids: list[int] = []

    def generic_on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            generic_prompt_ids.append(msg["id"])
            generic_started.set()

    generic_proc = _attach_fake_proc(generic_ex, generic_on_send, session_id="sess_gen_1")
    generic_adapter = ExecutorAdapter(executor_factory=lambda: generic_ex)
    generic_app = generic_adapter.build()
    generic_app.state.conversation_id = "conv_gen_acp_steer"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=generic_app), base_url="http://harness"
        ) as client:
            gen_turn = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_gen_acp_steer/events",
                    json={"type": "message", "role": "user", "model": "acp", "content": "go"},
                )
            )
            await asyncio.wait_for(generic_started.wait(), timeout=5.0)
            gen_steer = await client.post(
                "/v1/sessions/conv_gen_acp_steer/events",
                json={
                    "type": "message",
                    "role": "user",
                    "model": "acp",
                    "content": "steer",
                    "delivery_mode": "steer",
                    "injection_id": "inj_gen_1",
                },
            )
            assert gen_steer.status_code == 409
            assert gen_steer.json()["reason"] == "harness_unsupported"
            generic_proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": generic_prompt_ids[0],
                    "result": {"stopReason": "end_turn"},
                }
            )
            assert (await asyncio.wait_for(gen_turn, timeout=5.0)).status_code == 200
    finally:
        generic_proc.close_stdout()
        if generic_ex._reader_task:
            await asyncio.gather(generic_ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_rejected_steer_with_trailing_update_preserves_completion() -> None:
    """``old end_turn`` + ``new error`` + trailing update drains cleanly to TurnComplete."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/prompt":
            return
        req_id = msg["id"]
        prompt_ids.append(req_id)
        proc = proc_holder[0]
        if len(prompt_ids) == 1:
            first_sent.set()
        elif len(prompt_ids) == 2:
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 61}},
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": "already ended"},
                }
            )
            proc.push_stdout(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess_steer_1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "TRAILING_CHUNK"},
                        },
                    },
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    events: list[Any] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start"}], [], ""):
            events.append(ev)

    turn_task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=5.0)
        assert await ex.enqueue_session_message("sess", "late steer") is False
        await asyncio.wait_for(turn_task, timeout=5.0)
        completions = [ev for ev in events if isinstance(ev, TurnComplete)]
        assert len(completions) == 1
        assert completions[0].response == "TRAILING_CHUNK"
        assert completions[0].usage is not None
        assert completions[0].usage["input_tokens"] == 61
        assert not any(isinstance(ev, acp_executor_module.ExecutorError) for ev in events)
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_interrupt_after_steer_write_reports_ambiguous_not_refused() -> None:
    """Interrupting after a steer prompt write returns 502 steer_ambiguous, never 409."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    second_sent = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            prompt_ids.append(msg["id"])
            if len(prompt_ids) == 1:
                first_sent.set()
            elif len(prompt_ids) == 2:
                second_sent.set()
        elif msg.get("method") == "session/cancel" and prompt_ids:
            proc_holder[0].push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "cancelled"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    app = adapter.build()
    app.state.conversation_id = "conv_ag_acp_interrupt"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://harness"
        ) as client:
            turn_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_interrupt/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "start",
                    },
                )
            )
            await asyncio.wait_for(first_sent.wait(), timeout=5.0)

            steer_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_interrupt/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "steer before interrupt",
                        "delivery_mode": "steer",
                        "injection_id": "inj_int_1",
                    },
                )
            )
            await asyncio.wait_for(second_sent.wait(), timeout=5.0)
            await asyncio.sleep(0)

            int_resp = await client.post(
                "/v1/sessions/conv_ag_acp_interrupt/events",
                json={"type": "interrupt"},
            )
            assert int_resp.status_code == 204
            steer_resp = await asyncio.wait_for(steer_task, timeout=5.0)
            assert steer_resp.status_code == 502
            assert steer_resp.json()["error"] == "steer_ambiguous"
            await asyncio.wait_for(turn_task, timeout=5.0)
    finally:
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_agy_acp_interrupt_during_refusal_settlement_keeps_409() -> None:
    """Interrupting while awaiting ``injection_refuse`` keeps 409 instead of 502."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    first_sent = asyncio.Event()
    refuse_claim_started = asyncio.Event()
    prompt_ids: list[int] = []
    proc_holder: list[_FakePipeProc] = []

    def on_send(msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/prompt":
            prompt_ids.append(msg["id"])
            if len(prompt_ids) == 1:
                first_sent.set()
        elif msg.get("method") == "session/cancel" and prompt_ids:
            proc_holder[0].push_stdout(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_ids[0],
                    "result": {"stopReason": "cancelled"},
                }
            )

    proc = _attach_fake_proc(ex, on_send)
    proc_holder.append(proc)
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    app = adapter.build()
    app.state.conversation_id = "conv_ag_acp_refuse_int"

    # Put executor in phase-2 post-prompt wait so enqueue_session_message refuses
    # immediately (pre-write, returning False without writing a second session/prompt).
    orig_claim = None

    from omnigent.runtime.harnesses._scaffold import TurnContext

    orig_claim = TurnContext.claim_input_execution

    async def _holding_claim(self: TurnContext, request: Any, *, boundary: str) -> bool:
        if boundary == "injection_reserve":
            return True
        if boundary == "injection_refuse":
            refuse_claim_started.set()
            await asyncio.Event().wait()
        return await orig_claim(self, request, boundary=boundary)

    TurnContext.claim_input_execution = _holding_claim  # type: ignore[method-assign]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://harness"
        ) as client:
            turn_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_refuse_int/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "start",
                    },
                )
            )
            await asyncio.wait_for(first_sent.wait(), timeout=5.0)
            ex._post_prompt_wait_active = True

            steer_task = asyncio.create_task(
                client.post(
                    "/v1/sessions/conv_ag_acp_refuse_int/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "model": "ag-acp",
                        "content": "refused before write",
                        "delivery_mode": "steer",
                        "injection_id": "inj_ref_int_1",
                        "input_admission_required": True,
                        "input_id": "in_ref_1",
                    },
                )
            )
            await asyncio.wait_for(refuse_claim_started.wait(), timeout=5.0)
            assert len(prompt_ids) == 1

            int_resp = await client.post(
                "/v1/sessions/conv_ag_acp_refuse_int/events",
                json={"type": "interrupt"},
            )
            assert int_resp.status_code == 204
            steer_resp = await asyncio.wait_for(steer_task, timeout=5.0)
            assert steer_resp.status_code == 409
            assert steer_resp.json()["reason"] == "no_active_turn"
            assert len(prompt_ids) == 1
            await asyncio.wait_for(turn_task, timeout=5.0)
    finally:
        TurnContext.claim_input_execution = orig_claim  # type: ignore[method-assign]
        proc.close_stdout()
        if ex._reader_task:
            await asyncio.gather(ex._reader_task, return_exceptions=True)


async def _collect(ait: Any) -> list[Any]:
    return [item async for item in ait]
