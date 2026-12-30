"""Exercise Codex input preparation through the runner event endpoint."""

import asyncio
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.harnesses.codex_native import app_server, bridge
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.native import orchestration
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.resource_registry import CODEX_NATIVE_TERMINAL_ROLE, SessionResourceRegistry
from omnigent.session_default_modes import SPEED_TIER_LABEL_KEY
from omnigent.spec.types import AgentSpec, ExecutorSpec, MCPServerConfig
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient, _sse
from tests.runner.helpers import make_test_terminal_instance
from tests.runner.test_comment_relay import (
    _relay_tool_names,
    _StubResourceRegistry,
    _switch_app,
    _SwitchableServerClient,
)


def _message(**labels: str) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "user",
        "agent_id": "agent",
        "harness_override": "codex-native",
        "stable_id": uuid.uuid4().hex,
        "native_turn_labels": labels,
        "content": [{"type": "input_text", "text": "Continue"}],
    }


def _harness() -> _ScriptedHarnessClient:
    return _ScriptedHarnessClient(
        [
            _sse({"type": "response.created", "response": {"id": "resp_1"}}),
            _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["refresh", "reset", "revoke"])
async def test_expired_catalog_does_not_block_warm_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    clock = [0.0]
    monkeypatch.setattr("omnigent.runner.proxy_mcp_manager.monotonic", lambda: clock[0])
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    sid = uuid.uuid4().hex
    relay = bridge.prepare_bridge_dir(sid) / "tool_relay.json"
    refresh = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    class Gateway(_SwitchableServerClient):
        async def post(self, url: str, **kwargs: Any) -> _SwitchableServerClient._Response:
            if kwargs.get("json", {}).get("method") != "tools/list":
                return self._Response({})
            if clock[0]:
                refresh.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            name = "new" if clock[0] else "old"
            return self._Response({"result": {"tools": [{"name": name}]}})

    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
        mcp_servers=[MCPServerConfig(name="tracker", transport="registry")],
    )
    harness = _harness()
    manager = _FakeProcessManager(harness)
    app = _switch_app(tmp_path, Gateway("agent"), {"agent": spec}, process_manager=manager)
    async with _runner_client(app) as client:
        try:
            url = f"/v1/sessions/{sid}/events"
            assert (await client.post(url, json=_message())).status_code == 202
            await poll_until_async(lambda: len(manager.cleared_in_flight) == 1, timeout_s=5)
            assert "tracker__old" in _relay_tool_names(relay)
            refreshed = asyncio.Event()
            rebuilding = asyncio.Event()
            resume = asyncio.Event()
            if action == "revoke":
                schemas_for = ProxyMcpManager.schemas_for

                async def rebuild(proxy: ProxyMcpManager, spec: AgentSpec) -> McpSchemasResult:
                    if refresh.is_set():
                        # Delay the foreground rebuild after the grant has changed.
                        rebuilding.set()
                        await resume.wait()
                    else:
                        task = asyncio.current_task()
                        assert task is not None
                        task.add_done_callback(lambda _: refreshed.set())
                    return await schemas_for(proxy, spec)

                monkeypatch.setattr(ProxyMcpManager, "schemas_for", rebuild)
            clock[0] = 65.0
            assert (await client.post(url, json=_message())).status_code == 202
            await asyncio.wait_for(refresh.wait(), timeout=5)
            await poll_until_async(lambda: len(harness.posted_bodies) == 2, timeout_s=5)
            if action == "revoke":
                await poll_until_async(lambda: len(manager.cleared_in_flight) == 2, timeout_s=5)
                change = asyncio.create_task(
                    client.post(url, json={**_message(), "allow_terminals": False})
                )
                try:
                    await asyncio.wait_for(rebuilding.wait(), timeout=5)
                    release.set()
                    await asyncio.wait_for(refreshed.wait(), timeout=5)
                    assert "tracker__new" not in _relay_tool_names(relay)
                finally:
                    resume.set()
                    response = await asyncio.wait_for(change, timeout=5)
                assert response.status_code == 202
                await poll_until_async(lambda: len(harness.posted_bodies) == 3, timeout_s=5)
                assert "tracker__new" in _relay_tool_names(relay)
                return
            if action == "reset":
                response = await client.post(
                    f"/v1/sessions/{sid}/agent-cache/reset", json={"agent_id": "agent"}
                )
                assert response.status_code == 200
                await asyncio.wait_for(cancelled.wait(), timeout=5)
                assert "tracker__new" not in _relay_tool_names(relay)
            else:
                release.set()
                await poll_until_async(
                    lambda: "tracker__new" in _relay_tool_names(relay), timeout_s=5
                )
            assert len(harness.posted_bodies) == 2
        finally:
            release.set()
            await client.delete(f"/v1/sessions/{sid}")


@pytest.mark.asyncio
@pytest.mark.parametrize("backend_exits", [False, True])
async def test_speed_tier_reuses_probe_only_with_live_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend_exits: bool
) -> None:
    sid = uuid.uuid4().hex
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridge")
    directory = bridge.prepare_bridge_dir(sid)
    monkeypatch.setitem(orchestration._AUTO_CODEX_BRIDGE_DIRS, sid, directory)
    state = bridge.CodexNativeBridgeState(
        session_id=sid,
        socket_path="ws://127.0.0.1:43210",
        thread_id="thread_codex",
        codex_home=str(directory / "codex-home"),
        active_turn_id=None,
    )
    if not backend_exits:
        bridge.write_bridge_state(directory, state)
    rpc = AsyncMock()
    rpc.request.return_value = {"result": {}}
    monkeypatch.setattr(app_server, "client_for_transport", Mock(return_value=rpc))
    spec = AgentSpec(
        spec_version=1, executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"})
    )
    harness = _harness()
    resources = _StubResourceRegistry(tmp_path)
    app = _switch_app(
        tmp_path,
        _SwitchableServerClient("agent"),
        {"agent": spec},
        resources,
        process_manager=_FakeProcessManager(harness),
    )
    release = asyncio.Event()
    alive = asyncio.Event()
    backend = Mock()
    backend.proc.returncode = None
    monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, sid, backend)

    async def probe() -> bool:
        if alive.is_set():
            if backend.proc.returncode is None:
                await release.wait()
            else:
                # Recovery encounters a replacement backend on the same pane.
                backend.proc.returncode = None
                bridge.write_bridge_state(directory, state)
        alive.set()
        return True

    pane = make_test_terminal_instance("codex", "main", tmp_path)
    registry = TerminalRegistry()
    registry._by_conversation[sid] = {("codex", "main"): pane}
    live = SessionResourceRegistry(registry)
    await live.observe_auxiliary_terminal(
        sid, "codex", "main", pane, resource_role=CODEX_NATIVE_TERMINAL_ROLE
    )
    monkeypatch.setattr(pane, "is_alive", probe)
    if backend_exits:
        # Lose the backend after the turn probe, before bridge publication.
        def lose_backend() -> None:
            if alive.is_set():
                backend.proc.returncode = 1

        monkeypatch.setattr(pane, "note_client_interaction", lose_backend)
    monkeypatch.setattr(resources, "terminal_registry", registry)
    monkeypatch.setattr(
        resources, "terminal_resource_role", live.terminal_resource_role, raising=False
    )
    monkeypatch.setattr(
        resources, "get_terminal_resource", live.get_terminal_resource, raising=False
    )
    async with _runner_client(app) as client:
        try:
            response = await client.post(
                f"/v1/sessions/{sid}/events", json=_message(**{SPEED_TIER_LABEL_KEY: "fast"})
            )
            assert response.status_code == 202
            await asyncio.wait_for(alive.wait(), timeout=5)
            await poll_until_async(lambda: len(harness.posted_bodies) == 1, timeout_s=5)
            rpc.request.assert_awaited_once_with(
                "thread/settings/update", {"threadId": "thread_codex", "serviceTier": "priority"}
            )
        finally:
            release.set()
            monkeypatch.setattr(resources, "terminal_registry", None)
            await client.delete(f"/v1/sessions/{sid}")
