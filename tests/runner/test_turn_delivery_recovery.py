"""Focused tests for pre-handoff turn delivery recovery and fn request reductions."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app
from omnigent.runner.native import orchestration as native_orch
from omnigent.runtime import pending_inputs
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import routes_core
from omnigent.server.routes.sessions import routes_hooks as hooks_routes
from omnigent.server.schemas import ElicitationResult, SessionEventInput
from omnigent.session_default_modes import SPEED_TIER_LABEL_KEY
from omnigent.session_wait import WAIT_SPEC_KEY
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import ARTIFACT_LINK_KEY_LABEL, DetachedCard
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.browser_agent_tools import BROWSER_AGENT_TOOLS_LABEL
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient


class _CountingLabelClient(NullServerClient):
    """Serve controlled /labels, /items, /collab-settings, and session metadata."""

    def __init__(
        self,
        *,
        labels_responses: list[httpx.Response] | None = None,
        default_labels: dict[str, str] | None = None,
        snapshot_body: dict[str, Any] | None = None,
    ) -> None:
        self.labels_responses = list(labels_responses or [])
        self.default_labels = default_labels if default_labels is not None else {}
        self.snapshot_body = snapshot_body
        self.requests: list[str] = []

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        self.requests.append(url)
        if url.endswith("/labels"):
            if self.labels_responses:
                return self.labels_responses.pop(0)
            return httpx.Response(200, json={"labels": dict(self.default_labels)})
        if url.endswith("/collab-settings"):
            return httpx.Response(200, json={"enabled": True})
        if "/items" in url:
            return httpx.Response(200, json={"data": [], "has_more": False})
        if self.snapshot_body is not None and url.startswith("/v1/sessions/"):
            return httpx.Response(200, json=dict(self.snapshot_body))
        return await super().get(url, **kwargs)


class _RecordingHarness(_ScriptedHarnessClient):
    def __init__(self, responses: list[str] | None = None) -> None:
        super().__init__(
            responses
            or [
                _sse({"type": "response.created", "response": {"id": "resp_ok"}}),
                _sse({"type": "response.completed", "response": {"id": "resp_ok"}}),
            ]
        )
        self.seen_texts: list[str] = []

    def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
        content = json.get("content") or []
        if content and isinstance(content[-1], dict):
            # Direct streams carry blocks, background turns carry messages.
            blocks = (
                content
                if content[-1].get("type") == "input_text"
                else content[-1].get("content") or []
            )
            if blocks and isinstance(blocks[0], dict) and "text" in blocks[0]:
                self.seen_texts.append(str(blocks[0]["text"]))
        return super().stream(method, url, json=json, timeout=timeout)


def _codex_app(
    server_client: httpx.AsyncClient,
    harness: _ScriptedHarnessClient | None = None,
) -> tuple[FastAPI, _RecordingHarness]:
    spec = AgentSpec(
        spec_version=1,
        name="codex-agent",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    client = harness if isinstance(harness, _RecordingHarness) else _RecordingHarness()
    app = create_runner_app(
        process_manager=_FakeProcessManager(client),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, client


def _user_msg(
    text: str,
    *,
    stable_id: str,
    pending_id: str | None = None,
    attempt_id: str | None = None,
    native_turn_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "agent_id": uuid.uuid4().hex,
        "harness": "codex-native",
        "stable_id": stable_id,
    }
    if pending_id is not None:
        body["pending_id"] = pending_id
    if attempt_id is not None:
        body["delivery_attempt_id"] = attempt_id
    if native_turn_labels is not None:
        body["native_turn_labels"] = native_turn_labels
    return body


async def _wait_until(predicate: Any, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_codex_turn_retries_transient_label_503_using_labeled_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two transient 503s recover once and deliver to the labeled bridge dir only."""
    sid = uuid.uuid4().hex
    codex_root = tmp_path / "codex-native"
    labeled_dir = codex_root / "labeled-bridge-dir"
    labeled_dir.mkdir(parents=True, mode=0o700)
    os.chmod(codex_root, 0o700)
    os.chmod(labeled_dir, 0o700)
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", codex_root)
    server = _CountingLabelClient(
        labels_responses=[
            httpx.Response(503, json={"detail": "busy"}),
            httpx.Response(503, json={"detail": "busy"}),
        ],
        default_labels={codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-alpha"},
    )
    written_dirs: list[Path] = []
    monkeypatch.setattr(runner_app, "_TURN_SETUP_RETRY_DELAYS_S", (0.01, 0.01, 0.01))
    monkeypatch.setattr(
        codex_bridge, "write_mcp_bridge_config", lambda path: written_dirs.append(path)
    )
    monkeypatch.setattr(
        native_orch,
        "codex_native_bridge_dir",
        lambda session_id, *, bridge_id=None: (
            labeled_dir if bridge_id == "bridge-alpha" else tmp_path / "wrong" / session_id
        ),
    )

    app, harness = _codex_app(server)  # type: ignore[arg-type]
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    events_published: list[dict[str, Any]] = []
    orig_create = app.state.session_event_queues

    async with _runner_client(app) as client:
        orig_create[sid] = asyncio.Queue()
        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("hello", stable_id="1" * 32, pending_id="pending_m1"),
        )
        assert resp.status_code == 202
        await _wait_until(lambda: len(harness.seen_texts) == 1)
        await _wait_until(lambda: sid not in app.state.active_turns)
        while not orig_create[sid].empty():
            events_published.append(orig_create[sid].get_nowait())

    assert harness.seen_texts == ["hello"]
    assert written_dirs == [labeled_dir]
    assert sum(url.endswith("/labels") for url in server.requests) == 3
    assert not any(ev.get("type") == "response.failed" for ev in events_published)


@pytest.mark.asyncio
async def test_codex_turn_exhausted_503_emits_undelivered_and_rolls_back_history(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Exhausted transient retries publish undelivered failure with full identity."""
    caplog.set_level(logging.CRITICAL, logger=runner_app.__name__)
    monkeypatch.setattr(runner_app._logger, "error", lambda *_args, **_kwargs: None)
    sid = uuid.uuid4().hex
    stable_id = "2" * 32
    pending_id = f"pending_{'a' * 32}"
    attempt_id = "b" * 32
    server = _CountingLabelClient(
        labels_responses=[httpx.Response(503, json={"detail": "down"}) for _ in range(5)],
    )
    monkeypatch.setattr(runner_app, "_TURN_SETUP_RETRY_DELAYS_S", (0.01, 0.01))
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    app, harness = _codex_app(server)  # type: ignore[arg-type]

    async with _runner_client(app) as client:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        app.state.session_event_queues[sid] = queue
        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg(
                "will-fail",
                stable_id=stable_id,
                pending_id=pending_id,
                attempt_id=attempt_id,
            ),
        )
        assert resp.status_code == 202
        await _wait_until(lambda: sid not in app.state.active_turns, timeout=15.0)
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())

    assert harness.seen_texts == []
    assert sum(url.endswith("/labels") for url in server.requests) == 3
    assert app.state.session_histories.get(sid) == []
    failed = [ev for ev in events if ev.get("type") == "response.failed"]
    assert failed
    failure = failed[0]
    assert failure.get("input_stable_id") == stable_id
    assert failure.get("pending_id") == pending_id
    assert failure.get("delivery_attempt_id") == attempt_id
    assert failure.get("response", {}).get("error", {}).get("undelivered") is True


@pytest.mark.asyncio
async def test_codex_turn_non_retryable_404_fails_fast(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A 404 label failure surfaces as 503 identity failure without retrying."""
    caplog.set_level(logging.CRITICAL, logger=runner_app.__name__)
    monkeypatch.setattr(runner_app._logger, "error", lambda *_args, **_kwargs: None)
    sid = uuid.uuid4().hex
    server = _CountingLabelClient(
        labels_responses=[
            httpx.Response(404, json={"detail": "missing"}),
            httpx.Response(404, json={"detail": "missing"}),
        ],
    )
    monkeypatch.setattr(runner_app, "_TURN_SETUP_RETRY_DELAYS_S", (0.5, 0.5))
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    app, harness = _codex_app(server)  # type: ignore[arg-type]

    async with _runner_client(app) as client:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        app.state.session_event_queues[sid] = queue
        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("missing-session", stable_id="3" * 32, pending_id="pending_404"),
        )
        assert resp.status_code == 202
        await _wait_until(lambda: sid not in app.state.active_turns, timeout=15.0)
        events = []
        while not queue.empty():
            events.append(queue.get_nowait())

    assert harness.seen_texts == []
    assert sum(url.endswith("/labels") for url in server.requests) == 1
    assert app.state.session_histories.get(sid) == []
    failed = [ev for ev in events if ev.get("type") == "response.failed"]
    assert failed
    assert failed[0].get("response", {}).get("error", {}).get("undelivered") is True


@pytest.mark.asyncio
async def test_fifo_order_and_duplicate_dedup_during_setup_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M2 buffers behind retrying M1 and duplicate M1 forwards are dropped."""
    sid = uuid.uuid4().hex
    codex_root = tmp_path / "codex-native"
    labeled_dir = codex_root / "bridge"
    labeled_dir.mkdir(parents=True, mode=0o700)
    os.chmod(codex_root, 0o700)
    os.chmod(labeled_dir, 0o700)
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", codex_root)
    release_labels = asyncio.Event()
    label_calls = 0

    class _GatedLabelClient(_CountingLabelClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal label_calls
            if url.endswith("/labels"):
                label_calls += 1
                if not release_labels.is_set():
                    return httpx.Response(503, json={"detail": "retry"})
                return httpx.Response(
                    200,
                    json={"labels": {codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-ok"}},
                )
            return await super().get(url, **kwargs)

    server = _GatedLabelClient()
    monkeypatch.setattr(runner_app, "_TURN_SETUP_RETRY_DELAYS_S", (0.02, 0.02, 0.02, 0.02))
    monkeypatch.setattr(codex_bridge, "write_mcp_bridge_config", lambda _path: None)
    monkeypatch.setattr(
        native_orch,
        "codex_native_bridge_dir",
        lambda _sid, *, bridge_id=None: labeled_dir,
    )
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    app, harness = _codex_app(server)  # type: ignore[arg-type]

    async with _runner_client(app) as client:
        r1 = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M1", stable_id="a" * 32, pending_id="pending_m1"),
        )
        assert r1.status_code == 202
        await _wait_until(lambda: label_calls >= 1)
        dup_pending = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M1", stable_id="a" * 32, pending_id="pending_m1"),
        )
        dup_stable = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M1", stable_id="a" * 32, pending_id="pending_m1_alt"),
        )
        r2 = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M2", stable_id="b" * 32, pending_id="pending_m2"),
        )
        assert dup_pending.status_code == 202 and dup_pending.json()["status"] == "duplicate"
        assert dup_stable.status_code == 202 and dup_stable.json()["status"] == "duplicate"
        assert r2.status_code == 202 and r2.json()["status"] == "buffered"
        release_labels.set()
        await _wait_until(lambda: len(harness.seen_texts) == 2)
        await _wait_until(lambda: sid not in app.state.active_turns)

    assert harness.seen_texts == ["M1", "M2"]


@pytest.mark.asyncio
async def test_interrupt_cancels_setup_retry_without_delivering_stale_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupting during retry backoff releases slot, drops history, and blocks M1/M2."""
    sid = uuid.uuid4().hex
    label_calls = 0

    class _SlowFailClient(_CountingLabelClient):
        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            nonlocal label_calls
            if url.endswith("/labels"):
                label_calls += 1
                return httpx.Response(503, json={"detail": "down"})
            return await super().get(url, **kwargs)

    server = _SlowFailClient()
    monkeypatch.setattr(runner_app, "_TURN_SETUP_RETRY_DELAYS_S", (5.0, 5.0))
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    app, harness = _codex_app(server)  # type: ignore[arg-type]

    async with _runner_client(app) as client:
        r1 = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M1", stable_id="c" * 32, pending_id="pending_m1"),
        )
        assert r1.status_code == 202
        await _wait_until(lambda: label_calls >= 1)
        r2 = await client.post(
            f"/v1/sessions/{sid}/events",
            json=_user_msg("M2", stable_id="d" * 32, pending_id="pending_m2"),
        )
        assert r2.status_code == 202
        cancel_resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json={"type": "subtree_cancel", "generation": 1},
        )
        assert cancel_resp.status_code == 200
        await _wait_until(lambda: sid not in app.state.active_turns)

    assert harness.seen_texts == []
    assert app.state.session_histories.get(sid) == []
    assert not app.state.session_message_buffers.get(sid)


@pytest.mark.asyncio
async def test_codex_native_reuses_ready_tools_on_ordinary_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ready Codex relay handles subsequent text without querying either catalog."""
    from omnigent.runner import tool_dispatch
    from omnigent.runner.mcp_manager import McpSchemasResult
    from omnigent.spec.types import MCPServerConfig

    sid = uuid.uuid4().hex
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
        mcp_servers=[MCPServerConfig(name="alpha", transport="registry")],
    )
    monkeypatch.setattr(codex_bridge, "write_mcp_bridge_config", lambda _path: None)
    bridge_root = tmp_path / "codex-native"
    bridge_root.mkdir(mode=0o700)
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", bridge_root)
    bridge_dir = bridge_root / sid
    bridge_dir.mkdir(mode=0o700)
    monkeypatch.setattr(
        native_orch, "codex_native_bridge_dir", lambda _sid, *, bridge_id=None: bridge_dir
    )
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    registry = Mock(return_value=[])
    discovery = AsyncMock(return_value=McpSchemasResult(schemas=[], tool_names=set(), failures={}))
    monkeypatch.setattr(tool_dispatch, "session_skill_registry", registry)
    monkeypatch.setattr(runner_app.ProxyMcpManager, "schemas_for", discovery)
    harness = _RecordingHarness()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=AsyncMock(return_value=spec),
        server_client=_CountingLabelClient(  # type: ignore[arg-type]
            snapshot_body={"agent_id": "codex-agent", "parent_session_id": None}
        ),
    )
    async with _runner_client(app) as client:
        for text in ("first", "next"):
            message = _user_msg(text, stable_id=uuid.uuid4().hex, native_turn_labels={})
            message.update(agent_id="codex-agent", harness_override="codex-native")
            response = await client.post(f"/v1/sessions/{sid}/events", json=message)
            assert response.status_code == 202
            await _wait_until(lambda: sid not in app.state.active_turns)
            assert harness.seen_texts[-1] == text
            assert registry.call_count == discovery.await_count == 1
        assert harness.seen_texts == ["first", "next"]
        await client.delete(f"/v1/sessions/{sid}")


@pytest.mark.asyncio
async def test_inband_labels_cached_bridge_dir_and_toplevel_status_avoid_fn_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """In-band turn labels, cached Codex bridge dir, and top-level status skip fn GETs."""
    sid = uuid.uuid4().hex
    codex_root = tmp_path / "codex-native"
    cached_dir = codex_root / "cached-codex-bridge"
    cached_dir.mkdir(parents=True, mode=0o700)
    os.chmod(codex_root, 0o700)
    os.chmod(cached_dir, 0o700)
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", codex_root)
    server = _CountingLabelClient(
        snapshot_body={"agent_id": "codex-agent", "parent_session_id": None}
    )
    monkeypatch.setattr(codex_bridge, "write_mcp_bridge_config", lambda _path: None)
    monkeypatch.setattr(
        native_orch,
        "codex_native_bridge_dir",
        lambda _sid, *, bridge_id=None: cached_dir,
    )
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    app_with_labels, harness_with_labels = _codex_app(server)  # type: ignore[arg-type]
    native_orch._AUTO_CODEX_BRIDGE_DIRS[sid] = cached_dir
    try:
        async with _runner_client(app_with_labels) as client:
            resp = await client.post(
                f"/v1/sessions/{sid}/events",
                json=_user_msg(
                    "fast-empty-labels",
                    stable_id="4" * 32,
                    native_turn_labels={},
                )
                | {"harness_override": "codex-native"},
            )
            assert resp.status_code == 202
            await _wait_until(lambda: len(harness_with_labels.seen_texts) == 1)
            await _wait_until(lambda: sid not in app_with_labels.state.active_turns)
            goal_resp = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "goal_get"},
            )
            assert goal_resp.status_code == 502
            status_resp = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert status_resp.status_code == 204
    finally:
        native_orch._AUTO_CODEX_BRIDGE_DIRS.pop(sid, None)

    assert not any(url.endswith("/labels") for url in server.requests), server.requests
    assert not any("/items" in url for url in server.requests), server.requests
    assert not any(url.endswith("/collab-settings") for url in server.requests), server.requests


def test_native_turn_labels_allowlist_and_permission_tier_skip() -> None:
    """Only allowlisted non-secret native setup labels travel in-band."""
    conv = Conversation(
        id="conv_allowlist",
        root_conversation_id="conv_allowlist",
        created_at=1,
        updated_at=2,
        agent_id="agent_1",
        harness_override="codex-native",
        labels={
            codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-1",
            SPEED_TIER_LABEL_KEY: "fast",
            BROWSER_AGENT_TOOLS_LABEL: "on",
            ARTIFACT_LINK_KEY_LABEL: "secret-key",
            WAIT_SPEC_KEY: '{"kind":"process"}',
            "omnigent.pinned.alice": "1",
        },
    )
    event = orchestration._build_native_terminal_message_event(
        conv,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ),
    )
    assert event["native_turn_labels"] == {
        codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-1",
        SPEED_TIER_LABEL_KEY: "fast",
        BROWSER_AGENT_TOOLS_LABEL: "on",
    }
    claude = dataclasses.replace(
        conv,
        harness_override="claude-native",
        labels={"omnigent.claude_native.bridge_id": "superseded"},
    )
    assert "native_turn_labels" not in orchestration._build_native_terminal_message_event(
        claude,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "resume"}]},
        ),
    )


@pytest.mark.asyncio
async def test_ensure_native_terminal_reused_skips_extra_conversation_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reused terminals carry X-Omnigent-Terminal-Reused and avoid re-reading conv."""
    conv = Conversation(
        id="conv_reused",
        root_conversation_id="conv_reused",
        created_at=1,
        updated_at=2,
        agent_id="agent_1",
        harness_override="codex-native",
        labels={codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-init"},
    )
    reused_headers = {"X-Omnigent-Terminal-Reused": "1"}
    get_calls = 0

    class _Store:
        def get_conversation(self, session_id: str) -> Conversation:
            nonlocal get_calls
            get_calls += 1
            return dataclasses.replace(
                conv,
                labels={codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-refreshed"},
            )

    captured_labels: list[dict[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/resources/terminals"):
            return httpx.Response(200, json={}, headers=reused_headers)
        captured_labels.append(json.loads(request.content)["native_turn_labels"])
        return httpx.Response(202, json={"status": "accepted"})

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(respond)
    ) as runner:
        await orchestration._dispatch_session_event_to_runner(
            conv.id,
            conv,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "one"}],
                    "stable_id": "5" * 32,
                },
            ),
            _Store(),  # type: ignore[arg-type]
            runner,
            agent_name="codex-agent",
            file_store=None,
            artifact_store=None,
        )
        assert get_calls == 0
        reused_headers.clear()
        await orchestration._dispatch_session_event_to_runner(
            conv.id,
            conv,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "two"}],
                    "stable_id": "6" * 32,
                },
            ),
            _Store(),  # type: ignore[arg-type]
            runner,
            agent_name="codex-agent",
            file_store=None,
            artifact_store=None,
        )
        assert get_calls == 1
    assert captured_labels == [
        {codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-init"},
        {codex_bridge.CODEX_NATIVE_BRIDGE_ID_LABEL_KEY: "bridge-refreshed"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"X-Omnigent-Permission-Tiers": "1"}])
async def test_get_session_labels_does_not_load_agent_bundle(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    """Current and older runners can fetch labels without resolving an agent."""
    conv = Conversation(
        id="conv_lbl",
        root_conversation_id="conv_lbl",
        created_at=1,
        updated_at=2,
        labels={"team": "core"},
    )
    resolve_calls = 0

    def fail_resolve(*args: Any, **kwargs: Any) -> str:
        nonlocal resolve_calls
        resolve_calls += 1
        return "codex-native"

    class _Store:
        def get_conversation(self, session_id: str) -> Conversation:
            return conv

    monkeypatch.setattr(routes_core, "_resolve_harness", fail_resolve)
    monkeypatch.setattr(
        routes_core,
        "_require_access_and_level",
        AsyncMock(return_value=SimpleNamespace(conversation=conv)),
    )
    monkeypatch.setattr(routes_core, "_get_user_id", lambda *_a, **_k: "owner@example.com")
    from omnigent.server.routes.sessions import create_sessions_router

    app = FastAPI()
    app.include_router(
        create_sessions_router(
            _Store(),  # type: ignore[arg-type]
            Mock(),
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    ) as client:
        resp = await client.get(
            "/v1/sessions/conv_lbl/labels",
            headers=headers,
        )
    assert resp.status_code == 200
    assert resp.json()["labels"] == {"team": "core"}
    assert resolve_calls == 0


@pytest.mark.asyncio
async def test_codex_card_answer_uses_confirmed_stream_retries_busy_and_keeps_stable_id(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex async card answers wait for stream confirmation and retry 409/503."""
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(harness_override="codex-native")
    elicitation_id = "elicit_codex_card_1"
    store.add_detached_card(
        DetachedCard(
            elicitation_id=elicitation_id,
            session_id=conv.id,
            kind="question",
            state="answered",
            mirror=False,
            params={"mode": "form", "message": "Pick one"},
            payload={"qid": "q123", "questions": [{"question": "Pick one"}]},
            grant_key=None,
            verdict={"action": "accept", "content": {"answers": "Option A"}},
            delivery_text="[System: answers to your question card #q123]\nOption A",
            created_at=1,
            expires_at=int(9e10),
        )
    )
    seen: list[tuple[bytes, str | None]] = []
    states_at_forward: list[str] = []
    states_before_retry: list[str] = []
    generations: list[object] = []

    def card_state() -> str:
        return next(
            r.state for r in store.list_detached_cards() if r.elicitation_id == elicitation_id
        )

    async def skip_backoff(_: float) -> None:
        states_before_retry.append(card_state())

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        generations.append(request.extensions.get("runner_tunnel_generation"))
        seen.append((request.url.query, payload.get("stable_id")))
        states_at_forward.append(card_state())
        if len(seen) == 1:
            return httpx.Response(409, json={"error": "runner_busy"})
        if len(seen) == 2:
            return httpx.Response(503, json={"detail": "labels unavailable"})
        return httpx.Response(
            200,
            text='data: {"type": "response.completed"}\n\n',
            headers={"content-type": "text/event-stream", "X-Omnigent-Pending-Input-Claim": "1"},
        )

    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_a, **_k: None)
    monkeypatch.setattr(
        orchestration,
        "_ensure_native_terminal_ready",
        AsyncMock(
            side_effect=[
                orchestration._NativeTerminalEnsureOutcome(error=None),
                orchestration._NativeTerminalEnsureOutcome(
                    error=None, reused=True, confirms_native_input=True, runner_generation=2
                ),
                orchestration._NativeTerminalEnsureOutcome(
                    error=None, reused=True, confirms_native_input=True, runner_generation=3
                ),
                orchestration._NativeTerminalEnsureOutcome(
                    error=None, reused=True, confirms_native_input=True, runner_generation=4
                ),
            ]
        ),
    )
    monkeypatch.setattr(orchestration, "_delivery_retry_sleep", skip_backoff)
    monkeypatch.setattr(hooks_routes, "_CARD_RETRY_INTERVAL_S", 0.01)

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(respond)
    ) as runner:
        monkeypatch.setattr(orchestration, "_get_runner_client", AsyncMock(return_value=runner))
        card = next(r for r in store.list_detached_cards() if r.elicitation_id == elicitation_id)
        try:
            await hooks_routes._deliver_card_verdict(
                card,
                card.delivery_text or "",
                granted=False,
                conversation_store=store,
                runner_router=None,
                result=ElicitationResult(action="accept", content={"answers": "Option A"}),
            )
        finally:
            for pid in pending_inputs.pending_ids(conv.id):
                pending_inputs.resolve(conv.id, pid)

    expected_sid = orchestration._card_answer_stable_id(conv.id, elicitation_id)
    assert states_at_forward == ["settled", "settled", "settled"]
    assert states_before_retry == ["answered", "answered", "answered"]
    assert generations == [2, 3, 4]
    assert seen == [
        (b"stream=true", expected_sid),
        (b"stream=true", expected_sid),
        (b"stream=true", expected_sid),
    ]
    assert not any(r.elicitation_id == elicitation_id for r in store.list_detached_cards())
    items = store.list_items(conv.id).data
    assert [it.data.model_dump().get("code") for it in items] == ["answer_delivered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_reply", [False, True])
async def test_codex_approval_receipt_after_runner_reconnect(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lost_reply: bool
) -> None:
    """An answered approval stays owed until a reconnected runner injects it."""
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(agent_id=uuid.uuid4().hex, harness_override="codex-native")
    text = "[System: approval card #a123]\nThe operation was approved."
    card = DetachedCard(
        elicitation_id="approval_reconnect",
        session_id=conv.id,
        kind="approval",
        state="answered",
        mirror=False,
        params={},
        payload={},
        grant_key=["test_tool", "/opt/work/example"],
        verdict={"action": "accept"},
        delivery_text=text,
        created_at=1,
        expires_at=int(9e10),
    )
    store.add_detached_card(card)
    bridge_root = tmp_path / "codex-native"
    bridge_root.mkdir(mode=0o700)
    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", bridge_root)
    bridge_dir = bridge_root / conv.id
    bridge_dir.mkdir(mode=0o700)
    monkeypatch.setattr(codex_bridge, "write_mcp_bridge_config", lambda _path: None)
    monkeypatch.setattr(native_orch, "codex_native_bridge_dir", lambda *_a, **_k: bridge_dir)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_a, **_k: None)
    monkeypatch.setattr(
        orchestration,
        "_ensure_native_terminal_ready",
        AsyncMock(
            return_value=orchestration._NativeTerminalEnsureOutcome(
                error=None, reused=True, confirms_native_input=True
            )
        ),
    )
    app, harness = _codex_app(_CountingLabelClient())  # type: ignore[arg-type]

    async def assert_waiting(_: float) -> None:
        assert [row.state for row in store.list_detached_cards()] == ["answered"]
        assert store.list_items(conv.id).data == []
        assert harness.seen_texts == []

    monkeypatch.setattr(orchestration, "_delivery_retry_sleep", assert_waiting)
    async with _runner_client(app) as runner:
        original_post = runner.post
        at_injection: list[str] = []

        async def post(*args: Any, **kwargs: Any) -> httpx.Response:
            at_injection.extend(row.state for row in store.list_detached_cards())
            response = await original_post(*args, **kwargs)
            if lost_reply:
                raise httpx.ReadError("connection lost after injection")
            return response

        monkeypatch.setattr(runner, "post", post)
        resolver = AsyncMock(side_effect=[None, runner])
        monkeypatch.setattr(orchestration, "_get_runner_client", resolver)
        try:
            await hooks_routes._deliver_card_verdict(
                card,
                text,
                granted=True,
                conversation_store=store,
                runner_router=None,
            )
        finally:
            for pending_id in pending_inputs.pending_ids(conv.id):
                pending_inputs.resolve(conv.id, pending_id)

    assert resolver.await_count == 2
    assert at_injection == ["settled"]
    assert harness.seen_texts == [text]
    saved = store.list_detached_cards()
    assert [(row.state, row.grant_key) for row in saved] == [("settled", card.grant_key)]
    if lost_reply:
        assert hooks_routes._has_terminal_answer_notice(card, text, store)
        await hooks_routes._deliver_card_verdict(
            saved[0], text, granted=True, conversation_store=store, runner_router=None
        )
        assert resolver.await_count == 2
        return
    assert [item.data.model_dump().get("code") for item in store.list_items(conv.id).data] == [
        "answer_delivered"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["codex_delivery_unconfirmed", "reply_lost", "queued", "cancelled"]
)
async def test_codex_card_uncertain_outcome_never_replays(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Uncertain codex card confirmation records delivery_uncertain and stops retrying."""
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(harness_override="codex-native")
    attempts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.url.query == b"stream=true"
        if case == "reply_lost":
            raise httpx.ReadError("stream closed")
        if case == "queued":
            return httpx.Response(202, json={"status": "queued"})
        if case == "cancelled":
            return httpx.Response(
                200,
                text='data: {"type":"response.cancelled"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            text=(
                'data: {"type":"response.failed","error":'
                '{"code":"codex_delivery_unconfirmed","message":"may have landed"}}\n\n'
            ),
            headers={"content-type": "text/event-stream"},
        )

    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_a, **_k: None)
    monkeypatch.setattr(
        orchestration,
        "_ensure_native_terminal_ready",
        AsyncMock(
            return_value=orchestration._NativeTerminalEnsureOutcome(
                error=None, reused=True, confirms_native_input=True
            )
        ),
    )
    monkeypatch.setattr(orchestration, "_DELIVER_RETRY_MAX_S", 0.0)

    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(respond)
    ) as runner:
        monkeypatch.setattr(orchestration, "_get_runner_client", AsyncMock(return_value=runner))
        try:
            outcome = await orchestration._deliver_with_retry(
                conv.id,
                "[System: answers to your question card #q1]",
                conversation_store=store,
                runner_router=None,
                persist_failure=False,
            )
        finally:
            for pid in pending_inputs.pending_ids(conv.id):
                pending_inputs.resolve(conv.id, pid)

    assert outcome is None
    assert attempts == 1
    failure_sse = (
        'data: {"type":"response.failed","error":{"code":"codex_delivery_unconfirmed"}}\n\n'
    )
    assert session_helpers._extract_claude_native_runner_failure(
        httpx.Response(200, text=failure_sse)
    ) == session_helpers._NativeRunnerFailure(
        '{"code": "codex_delivery_unconfirmed"}', uncertain=True, undelivered=False
    )
    items = store.list_items(conv.id).data
    assert [it.data.model_dump().get("code") for it in items] == ["answer_delivery_uncertain"]


@pytest.mark.asyncio
async def test_confirmed_spec_failure_keeps_unrun_input_out_of_history() -> None:
    sid = uuid.uuid4().hex
    harness = _RecordingHarness()
    app = create_runner_app(
        process_manager=_FakeProcessManager(harness),  # type: ignore[arg-type]
        spec_resolver=AsyncMock(side_effect=httpx.ReadTimeout("offline")),
        server_client=_CountingLabelClient(  # type: ignore[arg-type]
            snapshot_body={"agent_id": "codex-agent", "parent_session_id": None}
        ),
    )
    async with _runner_client(app) as client:
        reply = await client.post(
            f"/v1/sessions/{sid}/events?stream=true",
            json={
                **_user_msg("retry", stable_id="a" * 32, native_turn_labels={}),
                "confirm_delivery": True,
                "harness_override": "codex-native",
            },
        )
        assert reply.status_code == 200
        assert "undelivered" in reply.text
        assert not harness.seen_texts
        assert app.state.session_histories[sid] == []


@pytest.mark.asyncio
async def test_confirmed_stream_returns_409_when_runner_busy_and_rolls_back_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirmed stream requests refuse busy runners cleanly without buffering."""
    sid = uuid.uuid4().hex
    server = _CountingLabelClient(default_labels={})
    entered = asyncio.Event()

    class _BlockingHarness(_RecordingHarness):
        def stream(self, method: str, url: str, *, json: dict[str, Any], timeout: Any) -> Any:
            if not entered.is_set():

                class _Wait:
                    async def __aenter__(self) -> None:
                        entered.set()
                        await asyncio.Event().wait()

                    async def __aexit__(self, *_: Any) -> None:
                        pass

                return _Wait()
            return super().stream(method, url, json=json, timeout=timeout)

    app, harness = _codex_app(server, _BlockingHarness())  # type: ignore[arg-type]
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(codex_bridge, "write_mcp_bridge_config", lambda _path: None)

    async with _runner_client(app) as client:
        first_task = asyncio.create_task(
            client.post(
                f"/v1/sessions/{sid}/events?stream=true",
                json={
                    **_user_msg("first", stable_id="7" * 32, native_turn_labels={}),
                    "confirm_delivery": True,
                },
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=3)
        busy_resp = await client.post(
            f"/v1/sessions/{sid}/events?stream=true",
            json={
                **_user_msg("second", stable_id="8" * 32, native_turn_labels={}),
                "confirm_delivery": True,
            },
        )
        assert busy_resp.status_code == 409
        assert busy_resp.json()["error"] == "runner_busy"
        assert not app.state.session_message_buffers.get(sid)
        first_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first_task
        assert sid not in app.state.active_turns
        assert app.state.session_histories.get(sid) == []
        del harness
