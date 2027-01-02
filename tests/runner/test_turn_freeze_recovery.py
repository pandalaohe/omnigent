"""Regression tests for post-stream dispatch hang, 409 self-heal, and parent idle status."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, subagent_work
from omnigent.runner import tool_dispatch as runner_tool_dispatch
from omnigent.spec.types import AgentSpec
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


class _HangingDispatchStream:
    """Async SSE stream that emits scripted frames immediately."""

    def __init__(self, frames: list[str]) -> None:
        self._frames = frames
        self.status_code = 200
        self.headers = {"content-type": "text/event-stream"}

    async def __aenter__(self) -> _HangingDispatchStream:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for frame in self._frames:
            yield frame.encode()

    async def aiter_text(self) -> AsyncIterator[str]:
        for frame in self._frames:
            yield frame

    async def aread(self) -> bytes:
        return b""


class _HangingDispatchHarnessClient(_ScriptedHarnessClient):
    """Harness client returning scripted SSE frames and recording posted bodies."""

    def __init__(
        self,
        frames: list[str],
        *,
        injection_response: httpx.Response | None = None,
        hold_turn: asyncio.Event | None = None,
    ) -> None:
        super().__init__(frames)
        self._frames = list(frames)
        self._injection_response = injection_response
        self._hold_turn = hold_turn
        self.posted_bodies: list[dict[str, Any]] = []
        self.injected_bodies: list[dict[str, Any]] = []

    def stream(self, method: str, url: str, **kwargs: Any) -> Any:
        del method, url
        body = kwargs.get("json")
        if isinstance(body, dict):
            self.posted_bodies.append(body)
        if self._hold_turn is not None and len(self.posted_bodies) == 1:
            hold = self._hold_turn
            frames = list(self._frames)

            class _HeldStream(_HangingDispatchStream):
                async def aiter_text(self) -> AsyncIterator[str]:
                    yield frames[0]
                    await hold.wait()
                    for frame in frames[1:]:
                        yield frame

            return _HeldStream(frames)
        return _HangingDispatchStream(
            [
                _sse({"type": "response.created", "response": {"id": "resp_cont"}}),
                _sse({"type": "response.completed", "response": {"status": "completed"}}),
            ]
            if len(self.posted_bodies) > 1
            else self._frames
        )

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        if json.get("injection_id") is not None and self._injection_response is not None:
            self.injected_bodies.append(json)
            return self._injection_response
        return await super().post(url, json=json, timeout=timeout)


class _HungGetClientManager(_FakeProcessManager):
    """Process manager whose next get_client hangs and blocks post-cancel teardown."""

    def __init__(self, client: Any, *, release_cancel: asyncio.Event | None = None) -> None:
        super().__init__(client)
        self.hang_next_get_client = False
        self._release_cancel = release_cancel

    async def get_client(self, conv_id: str, *args: Any, **kwargs: Any) -> Any:
        if self.hang_next_get_client:
            self.hang_next_get_client = False
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if self._release_cancel is not None:
                    while not self._release_cancel.is_set():
                        with contextlib.suppress(asyncio.CancelledError):
                            await self._release_cancel.wait()
                raise
        return await super().get_client(conv_id, *args, **kwargs)


def _spec() -> AgentSpec:
    return AgentSpec(spec_version=1, name="test-agent")


async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
    del agent_id, session_id
    return _spec()


def _body_texts(body: dict[str, Any]) -> str:
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                parts.append(node["text"])
            if "content" in node:
                _walk(node["content"])
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(body.get("content", []))
    return " ".join(parts)


def test_is_no_active_turn_injection_conflict_matches_exact_message() -> None:
    """Only exact 409 conflict messages match; unrelated JSON fields never match."""
    match = runner_app._is_no_active_turn_injection_conflict
    assert match(
        httpx.Response(
            409, json={"error": {"code": "conflict", "message": "no active turn to inject into"}}
        )
    )
    assert match(httpx.Response(409, json={"error": "No active turn to inject into"}))
    assert match(httpx.Response(409, content=b"no active turn to inject into"))
    assert not match(
        httpx.Response(409, json={"error": {"code": "conflict", "message": "session busy"}})
    )
    assert not match(
        httpx.Response(
            409,
            json={
                "error": {"code": "conflict", "message": "session busy"},
                "detail": "no active turn to inject into",
            },
        )
    )
    assert not match(
        httpx.Response(
            409,
            json={"error": {"code": "other", "message": "no active turn to inject into"}},
        )
    )
    assert not match(
        httpx.Response(
            409,
            json={"note": "no active turn to inject into"},
        )
    )
    assert not match(httpx.Response(400, content=b"no active turn to inject into"))


@pytest.mark.asyncio
async def test_finish_harness_stream_cancels_hung_policy_and_tool_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dead-turn policy eval / tool dispatch cannot strand a closed SSE turn."""
    monkeypatch.setattr(runner_app, "_TURN_DISPATCH_CLOSE_GRACE_S", 0.05)
    monkeypatch.setattr(runner_app, "_MIRROR_DISPATCH_DRAIN_TIMEOUT_S", 0.5)
    monkeypatch.setattr(runner_app, "_DISPATCH_CANCEL_TIMEOUT_S", 0.2)

    policy_cancelled = asyncio.Event()
    tool_cancelled = asyncio.Event()
    mirror_finished = asyncio.Event()

    async def _hung_policy(**_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            policy_cancelled.set()
            raise

    async def _hung_tool(**_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            tool_cancelled.set()
            raise

    async def _fast_mirror(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(0.02)
        mirror_finished.set()

    monkeypatch.setattr(runner_app, "_evaluate_policy_via_omnigent", _hung_policy)
    monkeypatch.setattr(runner_tool_dispatch, "dispatch_tool_locally", _hung_tool)
    monkeypatch.setattr(runner_app, "_mint_acp_subagent_child", _fast_mirror)

    conv_id = "conv_hung_turn_dispatch"
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_hung_1"}}),
            _sse(
                {
                    "type": "policy_evaluation.requested",
                    "evaluation_id": "poleval_hung",
                    "phase": "PHASE_TOOL_CALL",
                    "data": {"name": "shell"},
                }
            ),
            _sse(
                {
                    "type": "subagent.started",
                    "child_key": "child-mirror-1",
                    "title": "Mirror",
                    "task": "track",
                }
            ),
            _sse(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "status": "action_required",
                        "call_id": "call_hung",
                        "name": "sys_read_inbox",
                        "arguments": "{}",
                    },
                }
            ),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        async with _runner_client(app) as client:
            async with asyncio.timeout(5.0):
                async with client.stream(
                    "POST",
                    f"/v1/sessions/{conv_id}/events?stream=true",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": "ag_1",
                        "model": "test-agent",
                        "harness": "openai-agents",
                        "content": [{"type": "input_text", "text": "go"}],
                    },
                ) as resp:
                    assert resp.status_code == 200
                    await resp.aread()

    assert policy_cancelled.is_set()
    assert tool_cancelled.is_set()
    assert mirror_finished.is_set()
    assert conv_id not in app.state.active_turns
    assert any(
        "Cancelling" in rec.getMessage() and "turn dispatch" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_finish_harness_stream_bounds_cancellation_resistant_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dispatch task that ignores cancellation cannot wedge stream teardown."""
    monkeypatch.setattr(runner_app, "_TURN_DISPATCH_CLOSE_GRACE_S", 0.03)
    monkeypatch.setattr(runner_app, "_MIRROR_DISPATCH_DRAIN_TIMEOUT_S", 0.1)
    monkeypatch.setattr(runner_app, "_DISPATCH_CANCEL_TIMEOUT_S", 0.08)

    release = asyncio.Event()

    async def _shielded_policy(**_kwargs: Any) -> None:
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()

    monkeypatch.setattr(runner_app, "_evaluate_policy_via_omnigent", _shielded_policy)
    conv_id = "conv_cancel_resistant_dispatch"
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_shielded_1"}}),
            _sse(
                {
                    "type": "policy_evaluation.requested",
                    "evaluation_id": "poleval_shielded",
                    "phase": "PHASE_TOOL_CALL",
                    "data": {"name": "shell"},
                }
            ),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            async with _runner_client(app) as client:
                async with asyncio.timeout(5.0):
                    async with client.stream(
                        "POST",
                        f"/v1/sessions/{conv_id}/events?stream=true",
                        json={
                            "type": "message",
                            "role": "user",
                            "agent_id": "ag_1",
                            "model": "test-agent",
                            "harness": "openai-agents",
                            "content": [{"type": "input_text", "text": "go"}],
                        },
                    ) as resp:
                        assert resp.status_code == 200
                        await resp.aread()
        assert conv_id not in app.state.active_turns
        assert any(
            "did not finish cancelling" in rec.getMessage() and "turn dispatch" in rec.getMessage()
            for rec in caplog.records
        )
    finally:
        release.set()
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_finish_harness_stream_bounds_hung_subagent_mirror(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A slow ACP subagent mirror detaches at cutoff so teardown ends without dropping delivery."""
    monkeypatch.setattr(runner_app, "_TURN_DISPATCH_CLOSE_GRACE_S", 0.05)
    monkeypatch.setattr(runner_app, "_MIRROR_DISPATCH_DRAIN_TIMEOUT_S", 0.05)
    monkeypatch.setattr(runner_app, "_DISPATCH_CANCEL_TIMEOUT_S", 0.2)

    mirror_cancelled = asyncio.Event()
    mirror_finished = asyncio.Event()
    release_mirror = asyncio.Event()

    async def _slow_mirror(*_args: Any, **_kwargs: Any) -> None:
        try:
            await release_mirror.wait()
            mirror_finished.set()
        except asyncio.CancelledError:
            mirror_cancelled.set()
            raise

    monkeypatch.setattr(runner_app, "_mint_acp_subagent_child", _slow_mirror)
    conv_id = "conv_hung_mirror"
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_mirror_1"}}),
            _sse(
                {
                    "type": "subagent.started",
                    "child_key": "child-hung-1",
                    "title": "Mirror",
                    "task": "track",
                }
            ),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            async with _runner_client(app) as client:
                async with asyncio.timeout(5.0):
                    async with client.stream(
                        "POST",
                        f"/v1/sessions/{conv_id}/events?stream=true",
                        json={
                            "type": "message",
                            "role": "user",
                            "agent_id": "ag_1",
                            "model": "test-agent",
                            "harness": "openai-agents",
                            "content": [{"type": "input_text", "text": "go"}],
                        },
                    ) as resp:
                        assert resp.status_code == 200
                        await resp.aread()

        assert not mirror_cancelled.is_set()
        assert not mirror_finished.is_set()
        assert conv_id not in app.state.active_turns
        assert any("subagent mirror" in rec.getMessage() for rec in caplog.records)
        release_mirror.set()
        await asyncio.wait_for(mirror_finished.wait(), timeout=2.0)
        assert not mirror_cancelled.is_set()
    finally:
        release_mirror.set()
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_finish_harness_stream_detaches_slow_completion_mirror(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A child completion mirror crossing the drain cutoff still finishes without cancellation."""
    monkeypatch.setattr(runner_app, "_TURN_DISPATCH_CLOSE_GRACE_S", 0.03)
    monkeypatch.setattr(runner_app, "_MIRROR_DISPATCH_DRAIN_TIMEOUT_S", 0.04)
    monkeypatch.setattr(runner_app, "_DISPATCH_CANCEL_TIMEOUT_S", 0.1)

    completion_cancelled = asyncio.Event()
    completion_finished = asyncio.Event()
    release_completion = asyncio.Event()

    async def _fast_mint(*_args: Any, **_kwargs: Any) -> str:
        return "child_slow_done"

    async def _slow_complete(*_args: Any, **_kwargs: Any) -> None:
        try:
            await release_completion.wait()
            completion_finished.set()
        except asyncio.CancelledError:
            completion_cancelled.set()
            raise

    monkeypatch.setattr(runner_app, "_mint_acp_subagent_child", _fast_mint)
    monkeypatch.setattr(runner_app, "_complete_acp_subagent_child", _slow_complete)
    conv_id = "conv_slow_complete_mirror"
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_mirror_done_1"}}),
            _sse(
                {
                    "type": "subagent.started",
                    "child_key": "child-slow-1",
                    "title": "Mirror",
                    "task": "track",
                }
            ),
            _sse(
                {
                    "type": "subagent.completed",
                    "child_key": "child-slow-1",
                    "ok": True,
                    "summary": "finished",
                }
            ),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ]
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            async with _runner_client(app) as client:
                async with asyncio.timeout(5.0):
                    async with client.stream(
                        "POST",
                        f"/v1/sessions/{conv_id}/events?stream=true",
                        json={
                            "type": "message",
                            "role": "user",
                            "agent_id": "ag_1",
                            "model": "test-agent",
                            "harness": "openai-agents",
                            "content": [{"type": "input_text", "text": "go"}],
                        },
                    ) as resp:
                        assert resp.status_code == 200
                        await resp.aread()
        assert conv_id not in app.state.active_turns
        assert not completion_cancelled.is_set()
        assert any("Detaching" in rec.getMessage() for rec in caplog.records)
        release_completion.set()
        await asyncio.wait_for(completion_finished.wait(), timeout=2.0)
        assert not completion_cancelled.is_set()
    finally:
        release_completion.set()
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["stuck_same_turn", "superseded_turn", "other_409"])
async def test_injection_409_no_active_turn_self_heals_only_stuck_owner(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """409 'no active turn to inject into' resyncs only when the same turn stays stuck."""
    monkeypatch.setattr(runner_app, "_INJECTION_CONFLICT_RESYNC_GRACE_S", 0.08)
    hold_turn = asyncio.Event()
    payload = (
        {"error": {"code": "conflict", "message": "no active turn to inject into"}}
        if scenario != "other_409"
        else {"error": {"code": "conflict", "message": "session busy"}}
    )
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_stuck_1"}}),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ],
        injection_response=httpx.Response(409, json=payload),
        hold_turn=hold_turn,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    conv_id = f"conv_409_{scenario}"
    base_msg = {
        "type": "message",
        "role": "user",
        "agent_id": "ag_1",
        "model": "test-agent",
        "harness": "openai-agents",
    }
    try:
        async with _runner_client(app) as client:
            await client.post("/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"})
            resp1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "first"}]},
            )
            assert resp1.status_code == 202
            for _ in range(100):
                if app.state.live_response_id.get(conv_id) == "resp_stuck_1":
                    break
                await asyncio.sleep(0.01)
            assert app.state.live_response_id.get(conv_id) == "resp_stuck_1"

            resp2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "second"}]},
            )
            assert resp2.status_code == 202
            assert resp2.json()["status"] == "buffered"
            assert len(hc.injected_bodies) == 1

            if scenario == "superseded_turn":
                app.state.turn_bind_epoch[conv_id] = app.state.turn_bind_epoch.get(conv_id, 0) + 1
                app.state.live_response_id[conv_id] = "resp_newer_2"

            if scenario == "stuck_same_turn":
                for _ in range(500):
                    if len(hc.posted_bodies) == 2:
                        break
                    await asyncio.sleep(0.02)
                assert len(hc.posted_bodies) == 2
                assert "injection_id" not in hc.posted_bodies[1]
                assert "second" in _body_texts(hc.posted_bodies[1])
            else:
                await asyncio.sleep(0.25)
                assert not hc.posted_bodies[1:]
                assert conv_id not in app.state.desynced_sessions
    finally:
        hold_turn.set()
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_injection_409_does_not_abort_healthy_draining_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 arriving while _finish_harness_stream drains a mirror POST keeps it alive."""
    monkeypatch.setattr(runner_app, "_INJECTION_CONFLICT_RESYNC_GRACE_S", 0.04)
    monkeypatch.setattr(runner_app, "_TURN_DISPATCH_CLOSE_GRACE_S", 0.05)
    monkeypatch.setattr(runner_app, "_MIRROR_DISPATCH_DRAIN_TIMEOUT_S", 1.0)
    mirror_started = asyncio.Event()
    mirror_cancelled = asyncio.Event()
    mirror_finished = asyncio.Event()
    release_mirror = asyncio.Event()

    async def _slow_mirror(*_args: Any, **_kwargs: Any) -> None:
        mirror_started.set()
        try:
            await release_mirror.wait()
            mirror_finished.set()
        except asyncio.CancelledError:
            mirror_cancelled.set()
            raise

    monkeypatch.setattr(runner_app, "_mint_acp_subagent_child", _slow_mirror)
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_drain_1"}}),
            _sse(
                {
                    "type": "subagent.started",
                    "child_key": "child-drain-1",
                    "title": "Drain",
                    "task": "track",
                }
            ),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ],
        injection_response=httpx.Response(
            409, json={"error": {"code": "conflict", "message": "no active turn to inject into"}}
        ),
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    conv_id = "conv_409_during_drain"
    base_msg = {
        "type": "message",
        "role": "user",
        "agent_id": "ag_1",
        "model": "test-agent",
        "harness": "openai-agents",
    }
    try:
        async with _runner_client(app) as client:
            await client.post("/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"})
            resp1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "first"}]},
            )
            assert resp1.status_code == 202
            await asyncio.wait_for(mirror_started.wait(), timeout=2.0)
            for _ in range(5):
                await asyncio.sleep(0)

            resp2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "second"}]},
            )
            assert resp2.status_code == 202
            await asyncio.sleep(0.15)
            assert not mirror_cancelled.is_set()
            release_mirror.set()
            for _ in range(100):
                if mirror_finished.is_set() and len(hc.posted_bodies) == 2:
                    break
                await asyncio.sleep(0.01)
            assert mirror_finished.is_set()
            assert not mirror_cancelled.is_set()
            assert len(hc.posted_bodies) == 2
            assert "second" in _body_texts(hc.posted_bodies[1])
    finally:
        release_mirror.set()
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_retired_stream_eof_does_not_cancel_newer_turn_409_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A superseded stream hitting EOF cannot cancel or mask a newer turn's 409 recovery."""
    monkeypatch.setattr(runner_app, "_INJECTION_CONFLICT_RESYNC_GRACE_S", 0.12)
    monkeypatch.setattr(runner_app, "_TURN_CANCEL_TIMEOUT_S", 0.1)
    release_old = asyncio.Event()
    release_new = asyncio.Event()
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_old_1"}}),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ],
        injection_response=httpx.Response(
            409, json={"error": {"code": "conflict", "message": "no active turn to inject into"}}
        ),
        hold_turn=release_old,
    )
    app = create_runner_app(
        process_manager=_FakeProcessManager(hc),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    conv_id = "conv_retired_eof_409"
    base_msg = {
        "type": "message",
        "role": "user",
        "agent_id": "ag_1",
        "model": "test-agent",
        "harness": "openai-agents",
    }

    async def _stuck_new_turn() -> None:
        while not release_new.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release_new.wait()

    try:
        async with _runner_client(app) as client:
            await client.post("/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"})
            resp1 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "old"}]},
            )
            assert resp1.status_code == 202
            for _ in range(100):
                if app.state.live_response_id.get(conv_id) == "resp_old_1":
                    break
                await asyncio.sleep(0.01)
            assert app.state.live_response_id.get(conv_id) == "resp_old_1"

            # Supersede slot with turn 2 before turn 1's stream reaches EOF.
            new_task = asyncio.create_task(_stuck_new_turn())
            app.state.active_turns[conv_id] = new_task
            app.state.turn_bind_epoch[conv_id] = app.state.turn_bind_epoch.get(conv_id, 0) + 1
            app.state.live_response_id[conv_id] = "resp_new_2"

            resp2 = await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={**base_msg, "content": [{"type": "input_text", "text": "second"}]},
            )
            assert resp2.status_code == 202
            assert len(hc.injected_bodies) == 1

            # Now let retired turn 1 reach EOF and enter _finish_harness_stream().
            release_old.set()
            for _ in range(500):
                if len(hc.posted_bodies) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(hc.posted_bodies) == 2
            assert "second" in _body_texts(hc.posted_bodies[1])
    finally:
        release_old.set()
        release_new.set()
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_injection_409_resync_bounds_hung_get_client_and_turn_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bounded interrupt get_client (even if cancel blocks) and turn cancel recover the slot."""
    monkeypatch.setattr(runner_app, "_INJECTION_CONFLICT_RESYNC_GRACE_S", 0.05)
    monkeypatch.setattr(runner_app, "_TURN_CANCEL_TIMEOUT_S", 0.08)
    release_turn = asyncio.Event()
    release_client = asyncio.Event()
    if hasattr(runner_app, "_INTERRUPT_GET_CLIENT_TIMEOUT_S"):
        monkeypatch.setattr(runner_app, "_INTERRUPT_GET_CLIENT_TIMEOUT_S", 0.08)
    else:
        orig_wait_for = asyncio.wait_for

        async def _short_wait_for(awaitable: Any, timeout: float | None = None) -> Any:
            if timeout == 3.0:
                timeout = 0.08
            return await orig_wait_for(awaitable, timeout=timeout)

        monkeypatch.setattr(asyncio, "wait_for", _short_wait_for)
    hc = _HangingDispatchHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_wedge_1"}}),
            _sse({"type": "response.completed", "response": {"status": "completed"}}),
        ],
        injection_response=httpx.Response(
            409, json={"error": {"code": "conflict", "message": "no active turn to inject into"}}
        ),
    )
    pm = _HungGetClientManager(hc, release_cancel=release_client)
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    conv_id = "conv_409_wedged_cancel"

    async def _cancel_resistant_turn() -> None:
        while not release_turn.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release_turn.wait()

    wedged_task = asyncio.create_task(_cancel_resistant_turn())
    app.state.active_turns[conv_id] = wedged_task
    app.state.live_response_id[conv_id] = "resp_wedge_1"
    app.state.turn_bind_epoch[conv_id] = 1
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
            async with _runner_client(app) as client:
                await client.post("/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"})
                # First let injection resolve hc normally, then hang get_client for interrupt.
                resp = await client.post(
                    f"/v1/sessions/{conv_id}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "agent_id": "ag_1",
                        "model": "test-agent",
                        "harness": "openai-agents",
                        "content": [{"type": "input_text", "text": "second"}],
                    },
                )
                assert resp.status_code == 202
                pm.hang_next_get_client = True
                for _ in range(200):
                    if len(hc.posted_bodies) == 1:
                        break
                    await asyncio.sleep(0.01)
                assert len(hc.posted_bodies) == 1
                assert "injection_id" not in hc.posted_bodies[0]
                assert "second" in _body_texts(hc.posted_bodies[0])
                assert any(
                    "forcing turn-slot cleanup" in rec.getMessage() for rec in caplog.records
                )
    finally:
        release_client.set()
        release_turn.set()
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_parent_turn_end_with_running_child_emits_idle_not_waiting() -> None:
    """Idle parent with active child and empty wake queue emits idle (sidebar rolls up)."""
    parent_id = "conv_parent_idle_child_running"
    child_id = "conv_child_still_running"
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    entry = subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="running-worker",
    )
    entry.status = "running"
    app.state.live_response_id[parent_id] = "resp_parent_1"
    try:
        app.state.on_proxy_stream_end(parent_id, owner_response_id="resp_parent_1")
        events = _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
        statuses = [ev["status"] for ev in events if ev.get("type") == "session.status"]
        assert statuses == ["idle"]
    finally:
        subagent_work.unregister_subagent_work(child_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("wake_outcome", ["batched", "failed"])
async def test_wake_pending_parent_settles_to_idle_when_wake_batched_or_failed(
    monkeypatch: pytest.MonkeyPatch,
    wake_outcome: str,
) -> None:
    """A parent waiting solely on a wake POST settles to idle if batched or failed."""
    parent_id = f"conv_parent_wake_{wake_outcome}"
    child_id = f"conv_child_wake_{wake_outcome}"
    wake_started = asyncio.Event()
    rewake_started = asyncio.Event()
    wake_gate = asyncio.Event()
    wake_calls = 0

    async def _fake_wake_post(*_args: Any, **_kwargs: Any) -> str:
        nonlocal wake_calls
        wake_calls += 1
        if wake_calls == 1:
            wake_started.set()
        else:
            rewake_started.set()
        await wake_gate.wait()
        return wake_outcome

    monkeypatch.setattr(runner_app, "_deliver_subagent_wake_post_outcome", _fake_wake_post)
    monkeypatch.setattr(runner_app, "_server_version", "0.3.0")
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = asyncio.Queue()
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_id,
        agent="worker",
        title="done-worker",
    )
    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_id}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "done"},
                },
            )
            assert resp.status_code == 204
            await asyncio.wait_for(wake_started.wait(), timeout=2.0)

            app.state.live_response_id[parent_id] = "resp_parent_wake"
            app.state.on_proxy_stream_end(parent_id, owner_response_id="resp_parent_wake")
            # Re-wake ran; wait for its new wake POST to start while staying gated.
            await asyncio.wait_for(rewake_started.wait(), timeout=2.0)
            pre_events = _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
            pre_statuses = [
                ev["status"] for ev in pre_events if ev.get("type") == "session.status"
            ]
            assert pre_statuses == ["waiting"]

            wake_gate.set()
            for _ in range(50):
                events = _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
                if any(
                    ev.get("type") == "session.status" and ev.get("status") == "idle"
                    for ev in events
                ):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"Parent stuck in waiting after wake outcome={wake_outcome!r}")
    finally:
        wake_gate.set()
        subagent_work.unregister_subagent_work(child_id)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(parent_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_outcome", ["batched", "failed", "delivered"])
async def test_overlapping_wake_attempt_ownership_ignores_stale_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    stale_outcome: str,
) -> None:
    """Late outcomes from superseded wake A cannot clear wake B or emit premature idle."""
    parent_id = f"conv_parent_overlap_{stale_outcome}"
    child_a = f"conv_child_overlap_a_{stale_outcome}"
    gate_a = asyncio.Event()
    gate_b = asyncio.Event()
    started_a = asyncio.Event()
    started_b = asyncio.Event()
    calls = 0

    async def _fake_wake_post(*_args: Any, **_kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        attempt = calls
        if attempt == 1:
            started_a.set()
            await gate_a.wait()
            return stale_outcome
        started_b.set()
        await gate_b.wait()
        return "batched"

    monkeypatch.setattr(runner_app, "_deliver_subagent_wake_post_outcome", _fake_wake_post)
    monkeypatch.setattr(runner_app, "_server_version", "0.3.0")
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    subagent_work._session_inboxes_ref[parent_id] = asyncio.Queue()
    subagent_work.register_subagent_work(
        parent_session_id=parent_id,
        child_session_id=child_a,
        agent="worker",
        title="first-worker",
    )
    try:
        async with _runner_client(app) as client:
            resp = await client.post(
                f"/v1/sessions/{child_a}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "output": "A_DONE"},
                },
            )
            assert resp.status_code == 204
            await asyncio.wait_for(started_a.wait(), timeout=2.0)

            # Turn end supersedes wake A with wake B while A is still in-flight.
            app.state.live_response_id[parent_id] = "resp_overlap_1"
            app.state.on_proxy_stream_end(parent_id, owner_response_id="resp_overlap_1")
            await asyncio.wait_for(started_b.wait(), timeout=2.0)
            initial = [
                ev["status"]
                for ev in _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
                if ev.get("type") == "session.status"
            ]
            assert initial == ["waiting"]

            # Late stale wake A completion must NOT publish idle or clear wake B.
            gate_a.set()
            await asyncio.sleep(0.05)
            after_stale = [
                ev["status"]
                for ev in _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
                if ev.get("type") == "session.status"
            ]
            assert after_stale == []

            # Settling wake B now transitions waiting -> idle.
            gate_b.set()
            for _ in range(50):
                events = _drain_session_event_queue(app.state.session_event_queues.get(parent_id))
                if any(
                    ev.get("type") == "session.status" and ev.get("status") == "idle"
                    for ev in events
                ):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(
                f"Wake B failed to settle parent after stale wake A returned {stale_outcome!r}"
            )
    finally:
        gate_a.set()
        gate_b.set()
        subagent_work.unregister_subagent_work(child_a)
        subagent_work._session_inboxes_ref.pop(parent_id, None)
        runner_app._session_event_queues_ref.pop(parent_id, None)
