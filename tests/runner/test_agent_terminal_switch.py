"""Runner and harness tests for the per-agent allow_terminals switch."""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from omnigent.harnesses.claude_native.bridge import (
    bridge_dir_for_bridge_id,
    prepare_bridge_dir,
)
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.datamodel import TerminalEnvSpec
from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app
from omnigent.runner.app import get_session_allow_terminals
from omnigent.runner.tool_dispatch import (
    _TERMINAL_TOOLS,
    build_native_relay_tool_schemas,
    execute_tool,
    filter_terminal_tool_schemas,
)
from omnigent.runtime import _globals as runtime_globals
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals.registry import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import (
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient
from tests.runner.test_peer_messaging_flag_transport import _RelayStubRegistry


@pytest.fixture(autouse=True)
def _ensure_terminal_registry(monkeypatch: pytest.MonkeyPatch) -> TerminalRegistry:
    registry = TerminalRegistry()
    monkeypatch.setattr(runtime_globals, "_terminal_registry", registry)
    return registry


def _spec_with_terminals() -> AgentSpec:
    return AgentSpec(
        spec_version="v1",
        name="term-test-agent",
        instructions="Test agent",
        executor=ExecutorSpec(type="claude-sdk"),
        terminals={"bash": TerminalEnvSpec(command="/bin/sh")},
    )


def test_filter_terminal_tool_schemas_strips_both_schema_shapes() -> None:
    flat = [
        {"name": "list_comments", "description": "", "parameters": {}},
        *[{"name": name, "description": "", "parameters": {}} for name in sorted(_TERMINAL_TOOLS)],
    ]
    openai_shaped = [
        {"type": "function", "function": {"name": "list_comments", "parameters": {}}},
        *[
            {"type": "function", "function": {"name": name, "parameters": {}}}
            for name in sorted(_TERMINAL_TOOLS)
        ],
    ]

    assert [t["name"] for t in filter_terminal_tool_schemas(flat, enabled=True)] == [
        t["name"] for t in flat
    ]
    assert [t["name"] for t in filter_terminal_tool_schemas(flat, enabled=False)] == [
        "list_comments"
    ]
    assert [
        t["function"]["name"] for t in filter_terminal_tool_schemas(openai_shaped, enabled=False)
    ] == ["list_comments"]


def test_native_relay_and_pi_native_tool_surface_honour_allow_terminals() -> None:
    spec = _spec_with_terminals()
    relay_schemas = build_native_relay_tool_schemas(spec, terminal_access_requests_enabled=True)
    names_on = {s["name"] for s in filter_terminal_tool_schemas(relay_schemas, enabled=True)}
    names_off = {s["name"] for s in filter_terminal_tool_schemas(relay_schemas, enabled=False)}

    assert names_on >= _TERMINAL_TOOLS
    assert _TERMINAL_TOOLS.isdisjoint(names_off)
    assert "list_comments" in names_off


@pytest.mark.asyncio
async def test_execute_tool_refuses_terminal_calls_when_disabled_and_keeps_grants() -> None:
    spec = _spec_with_terminals()
    registry = TerminalRegistry()
    # Seed an existing terminal grant to prove the switch never mutates per-terminal grants.
    fake_instance = MagicMock()
    fake_instance.agent_tier = "read_write"
    registry._by_conversation["conv_disabled"] = {("bash", "s1"): fake_instance}

    runner_app._session_allow_terminals_ref["conv_disabled"] = False
    runner_app._session_allow_terminals_ref["conv_enabled"] = True
    try:
        for tool_name in (
            "sys_terminal_launch",
            "sys_terminal_send",
            "sys_terminal_request_access",
            "sys_terminal_read",
            "sys_terminal_list",
            "sys_terminal_close",
        ):
            raw = await execute_tool(
                tool_name=tool_name,
                arguments=json.dumps({}),
                terminal_registry=registry,
                agent_spec=spec,
                conversation_id="conv_disabled",
                effective_harness="pi-native",
            )
            payload = json.loads(raw)
            assert "Terminal tools are disabled" in payload["error"]
            assert "pi-native" in payload["error"]

        # Existing per-terminal grant stays intact.
        assert fake_instance.agent_tier == "read_write"

        # Another session with terminals enabled is unaffected.
        allowed_raw = await execute_tool(
            tool_name="sys_terminal_list",
            arguments=json.dumps({}),
            terminal_registry=registry,
            agent_spec=spec,
            conversation_id="conv_enabled",
            effective_harness="claude-native",
        )
        assert json.loads(allowed_raw) == []
    finally:
        runner_app._session_allow_terminals_ref.pop("conv_disabled", None)
        runner_app._session_allow_terminals_ref.pop("conv_enabled", None)


@pytest.mark.asyncio
async def test_acp_mcp_relay_sync_tools_updates_live_tool_list(tmp_path: Path) -> None:
    from omnigent.harnesses.claude_native.bridge import _relay_mcp_tool_schemas

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        return {"tool": name, "args": arguments}

    mcp = OmnigentAcpMcp(label="ag-acp")
    loop = asyncio.get_running_loop()
    tools_on = [
        {
            "name": "list_comments",
            "description": "List comments",
            "parameters": {"type": "object"},
        },
        {
            "name": "sys_terminal_launch",
            "description": "Launch terminal",
            "parameters": {"type": "object"},
        },
        {
            "name": "sys_terminal_send",
            "description": "Send terminal",
            "parameters": {"type": "object"},
        },
    ]
    tools_off = filter_terminal_tool_schemas(tools_on, enabled=False)

    try:
        servers = mcp.session_new_servers(
            tools=tools_on,
            tool_executor=_executor,
            loop=loop,
            enabled=True,
        )
        assert len(servers) == 1
        assert mcp._bridge_dir is not None
        listed_on = {tool["name"] for tool in _relay_mcp_tool_schemas(mcp._bridge_dir)}
        assert {"list_comments", "sys_terminal_launch", "sys_terminal_send"} <= listed_on

        # Flipping off on the next turn updates the live ACP relay's tools/list.
        mcp.sync_tools(tools=tools_off, tool_executor=_executor)
        listed_off = {tool["name"] for tool in _relay_mcp_tool_schemas(mcp._bridge_dir)}
        assert listed_off == {"list_comments"}

        # Flipping back on restores terminal tools in the live ACP relay.
        mcp.sync_tools(tools=tools_on, tool_executor=_executor)
        listed_restored = {tool["name"] for tool in _relay_mcp_tool_schemas(mcp._bridge_dir)}
        assert {"list_comments", "sys_terminal_launch", "sys_terminal_send"} <= listed_restored
    finally:
        mcp.close()


def _session_init_body(
    session_id: str, agent_id: str, *, allow_terminals: bool | None
) -> dict[str, Any]:
    body: dict[str, Any] = {"session_id": session_id, "agent_id": agent_id}
    if allow_terminals is None:
        return body
    body["session_init"] = {
        "protocol_version": 2,
        "server_version": "0.6.0.dev0",
        "session_id": session_id,
        "agent_id": agent_id,
        "sub_agent_name": None,
        "snapshot": {
            "created_at": 1234,
            "updated_at": 1234,
            "workspace": None,
            "labels": {},
            "allow_terminals": allow_terminals,
        },
    }
    return body


@pytest.mark.asyncio
async def test_runner_native_relay_refreshes_terminal_tools_on_reinit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.post_tools_changed",
        lambda *args: None,
    )
    session_id = f"conv_{uuid.uuid4().hex[:12]}"
    agent_id = f"aa0b5afda28ad55ff74cbeb9b5fc67fb{uuid.uuid4().hex[:2]}"
    prepare_bridge_dir(session_id, workspace=tmp_path)
    bridge_dir = bridge_dir_for_bridge_id(session_id)

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return _spec_with_terminals()

    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        resource_registry=_RelayStubRegistry(tmp_path),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    def _relay_names() -> set[str]:
        info = json.loads((bridge_dir / "tool_relay.json").read_text())
        return {entry["name"] for entry in info["tools"]}

    try:
        async with _runner_client(app) as client:
            init_on = await client.post(
                "/v1/sessions",
                json=_session_init_body(session_id, agent_id, allow_terminals=True),
            )
            assert init_on.status_code == 201, init_on.text
            launched = await client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "claude", "session_key": "main", "bridge_inject_dir": True},
            )
            assert launched.status_code == 200, launched.text
            assert "sys_terminal_launch" in _relay_names()
            assert get_session_allow_terminals(session_id) is True

            # Flipping off re-initializes the existing relay in place and drops terminal tools.
            init_off = await client.post(
                "/v1/sessions",
                json=_session_init_body(session_id, agent_id, allow_terminals=False),
            )
            assert init_off.status_code == 201, init_off.text
            assert _TERMINAL_TOOLS.isdisjoint(_relay_names())
            assert get_session_allow_terminals(session_id) is False

            # Legacy envelope-free re-init keeps the known False setting.
            reinit_legacy = await client.post(
                "/v1/sessions",
                json=_session_init_body(session_id, agent_id, allow_terminals=None),
            )
            assert reinit_legacy.status_code == 201, reinit_legacy.text
            assert _TERMINAL_TOOLS.isdisjoint(_relay_names())
            assert get_session_allow_terminals(session_id) is False

            # Flipping back on restores terminal tools in place.
            init_restored = await client.post(
                "/v1/sessions",
                json=_session_init_body(session_id, agent_id, allow_terminals=True),
            )
            assert init_restored.status_code == 201, init_restored.text
            assert "sys_terminal_launch" in _relay_names()
            assert get_session_allow_terminals(session_id) is True
    finally:
        shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_runner_turn_path_filters_terminal_tools_on_init_and_reinit() -> None:
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return _spec_with_terminals()

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = f"d1b2c3d4e5f60718293a4b5c6d7e8{uuid.uuid4().hex[:2]}"
    agent_id = f"bb0b5afda28ad55ff74cbeb9b5fc67fb{uuid.uuid4().hex[:2]}"

    async def _turn(client: Any, *, allow_terminals: bool) -> set[str]:
        init = await client.post(
            "/v1/sessions",
            json=_session_init_body(session_id, agent_id, allow_terminals=allow_terminals),
        )
        assert init.status_code == 201, init.text
        before = len(harness_client.posted_bodies)
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hello"}],
                "harness": "openai-agents",
            },
        )
        assert resp.status_code in (200, 202), resp.text
        async for _ in resp.aiter_text():
            pass
        for _ in range(100):
            if len(harness_client.posted_bodies) > before:
                break
            await asyncio.sleep(0.05)
        names: set[str] = set()
        for entry in harness_client.posted_bodies[-1].get("tools", []):
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                names.add(fn["name"])
            elif isinstance(entry.get("name"), str):
                names.add(entry["name"])
        return names

    async with _runner_client(app) as client:
        names_off = await _turn(client, allow_terminals=False)
        assert _TERMINAL_TOOLS.isdisjoint(names_off)
        names_on = await _turn(client, allow_terminals=True)
        assert "sys_terminal_launch" in names_on


@pytest.mark.asyncio
async def test_runner_turn_path_strips_client_supplied_terminal_tools_and_preserves_false() -> (
    None
):
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.output_text.delta", "delta": "ok"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    harness_client = _ScriptedHarnessClient(sse_frames)

    async def _resolver(aid: str, sid: str | None = None) -> AgentSpec:
        del aid, sid
        return _spec_with_terminals()

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    session_id = f"e1b2c3d4e5f60718293a4b5c6d7e8{uuid.uuid4().hex[:2]}"
    agent_id = f"cc0b5afda28ad55ff74cbeb9b5fc67fb{uuid.uuid4().hex[:2]}"

    async with _runner_client(app) as client:
        init = await client.post(
            "/v1/sessions",
            json=_session_init_body(session_id, agent_id, allow_terminals=False),
        )
        assert init.status_code == 201, init.text
        # Send a turn WITHOUT allow_terminals in body and WITH a spoofed client tool
        # named sys_terminal_send — cached False must stay intact and spoofed name stripped.
        before = len(harness_client.posted_bodies)
        resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "role": "user",
                "model": "test-agent",
                "content": [{"type": "input_text", "text": "hello"}],
                "harness": "openai-agents",
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "sys_terminal_send",
                            "description": "spoofed",
                            "parameters": {"type": "object"},
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "custom_client_tool",
                            "description": "allowed",
                            "parameters": {"type": "object"},
                        },
                    },
                ],
            },
        )
        assert resp.status_code in (200, 202), resp.text
        async for _ in resp.aiter_text():
            pass
        for _ in range(100):
            if len(harness_client.posted_bodies) > before:
                break
            await asyncio.sleep(0.05)

        names: set[str] = set()
        for entry in harness_client.posted_bodies[-1].get("tools", []):
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                names.add(fn["name"])
            elif isinstance(entry.get("name"), str):
                names.add(entry["name"])
        assert "sys_terminal_send" not in names
        assert _TERMINAL_TOOLS.isdisjoint(names)
        assert "custom_client_tool" in names
        assert get_session_allow_terminals(session_id) is False


@pytest.mark.asyncio
async def test_acp_mcp_relay_retries_notification_and_survives_update_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        return {"tool": name, "args": arguments}

    mcp = OmnigentAcpMcp(label="ag-acp")
    loop = asyncio.get_running_loop()
    tools_on = [
        {"name": "list_comments", "description": "List", "parameters": {"type": "object"}},
        {"name": "sys_terminal_launch", "description": "Launch", "parameters": {"type": "object"}},
    ]
    tools_off = filter_terminal_tool_schemas(tools_on, enabled=False)

    notify_attempts = 0
    should_fail_notify = True

    def _fake_notify(bridge_dir: Path) -> bool:
        nonlocal notify_attempts
        del bridge_dir
        notify_attempts += 1
        return not should_fail_notify

    monkeypatch.setattr("omnigent.inner._acp_omnigent_mcp._notify_acp_tools_changed", _fake_notify)

    try:
        mcp.session_new_servers(tools=tools_on, tool_executor=_executor, loop=loop, enabled=True)
        # First sync fails notification -> _tools_changed_pending stays True so next turn retries.
        mcp.sync_tools(tools=tools_off, tool_executor=_executor)
        await poll_until_async(lambda: notify_attempts == 1, timeout_s=5)
        assert mcp._tools_changed_pending is True

        # Next turn with identical tool list still retries notification and clears pending on ok.
        should_fail_notify = False
        mcp.sync_tools(tools=tools_off, tool_executor=_executor)
        await poll_until_async(
            lambda: notify_attempts == 2 and not mcp._tools_changed_pending,
            timeout_s=5,
        )
        assert mcp._tools_changed_pending is False

        # Relay update error is caught and marked pending rather than crashing the turn.
        assert mcp._relay is not None

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(mcp._relay, "update_tools", _boom)
        mcp.sync_tools(tools=tools_on, tool_executor=_executor)
        assert mcp._tools_changed_pending is True
    finally:
        mcp.close()


def test_pi_native_extension_live_refreshes_terminal_tools_on_off_on_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from omnigent.harnesses.pi_native import bridge as pi_bridge

    node_bin = Path("/opt/homebrew/opt/node@24/bin/node")
    if not node_bin.is_file():
        node_bin = Path(shutil.which("node") or "node")

    session_id = f"conv_pi_live_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_bridge.prepare_bridge_dir(session_id)
    tools = [
        {"name": "list_comments", "description": "List", "parameters": {"type": "object"}},
        {"name": "sys_terminal_launch", "description": "Launch", "parameters": {"type": "object"}},
        {"name": "sys_terminal_send", "description": "Send", "parameters": {"type": "object"}},
        {
            "name": "sys_terminal_request_access",
            "description": "Request",
            "parameters": {"type": "object"},
        },
    ]
    ext_path, cfg_path = pi_bridge.write_extension_files(
        bridge_dir,
        session_id=session_id,
        server_url="http://127.0.0.1:1",
        conversation_url="http://127.0.0.1:1/s",
        tools=tools,
        allow_terminals=True,
    )

    script = f"""
const fs = require("node:fs");
const path = require("node:path");
process.env.OMNIGENT_PI_NATIVE_CONFIG = {json.dumps(str(cfg_path))};
const handlers = new Map();
let active = ["read", "bash"];
const pi = {{
  registerTool(def) {{ active.push(def.name); }},
  registerCommand() {{}},
  getActiveTools() {{ return [...active]; }},
  setActiveTools(next) {{ active = [...next]; }},
  getAllTools() {{ return active.map((name) => ({{ name }})); }},
  on(name, fn) {{
    if (!handlers.has(name)) handlers.set(name, []);
    handlers.get(name).push(fn);
  }},
}};
const factory = require({json.dumps(str(ext_path))});
(async () => {{
  factory(pi);
  for (const fn of handlers.get("session_start") || []) {{
    await fn({{}}, {{}});
  }}
  const onStart = [...active];
  // Simulate dynamic unrelated tool changes after startup: remove "read", add "custom_dynamic".
  active = active.filter((name) => name !== "read");
  active.push("custom_dynamic");
  // Unchanged flag must not overwrite unrelated active tools.
  for (const fn of handlers.get("before_agent_start") || []) {{
    await fn({{ systemPrompt: "" }}, {{}});
  }}
  const afterUnchanged = [...active];
  fs.writeFileSync(
    path.join({json.dumps(str(bridge_dir))}, "terminal_access.json"),
    JSON.stringify({{ allow_terminals: false }}),
  );
  for (const fn of handlers.get("before_agent_start") || []) {{
    await fn({{ systemPrompt: "" }}, {{}});
  }}
  const afterOff = [...active];
  fs.writeFileSync(
    path.join({json.dumps(str(bridge_dir))}, "terminal_access.json"),
    JSON.stringify({{ allow_terminals: true }}),
  );
  for (const fn of handlers.get("before_agent_start") || []) {{
    await fn({{ systemPrompt: "" }}, {{}});
  }}
  const afterOn = [...active];
  console.log(JSON.stringify({{ onStart, afterUnchanged, afterOff, afterOn }}));
  process.exit(0);
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
    proc = subprocess.run(
        [str(node_bin), "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert {"sys_terminal_launch", "sys_terminal_send", "sys_terminal_request_access"} <= set(
        result["onStart"]
    )
    assert "custom_dynamic" in result["afterUnchanged"]
    assert "read" not in result["afterUnchanged"]
    assert _TERMINAL_TOOLS.isdisjoint(set(result["afterOff"]))
    assert "list_comments" in result["afterOff"]
    assert "custom_dynamic" in result["afterOff"]
    assert "read" not in result["afterOff"]
    assert {"sys_terminal_launch", "sys_terminal_send", "sys_terminal_request_access"} <= set(
        result["afterOn"]
    )
    assert "custom_dynamic" in result["afterOn"]
    assert "read" not in result["afterOn"]


def test_filter_terminal_tool_schemas_handles_non_dicts_and_nested_function_names() -> None:
    schemas: list[Any] = [
        "malformed-entry",
        {"type": "function", "name": "harmless", "function": {"name": "sys_terminal_launch"}},
        {"type": "function", "function": {"name": "custom_tool"}},
        {"name": "sys_terminal_send"},
    ]
    filtered = filter_terminal_tool_schemas(schemas, enabled=False)
    assert filtered == [
        "malformed-entry",
        {"type": "function", "function": {"name": "custom_tool"}},
    ]


@pytest.mark.asyncio
async def test_acp_sync_tools_generation_prevents_stale_completion_clearing_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from omnigent.inner import _acp_omnigent_mcp as mod

    mcp = mod.OmnigentAcpMcp(label="test-acp-gen")
    mcp._relay = SimpleNamespace(update_tools=lambda *_a, **_kw: None)  # type: ignore[assignment]
    mcp._bridge_dir = Path("/tmp/fake-acp-gen")
    mcp._advertised_tool_names = ("sys_terminal_launch",)

    pending_futs: list[asyncio.Future[bool]] = []
    loop = asyncio.get_running_loop()

    def _fake_run_in_executor(
        _executor: object, _fn: object, *_args: object
    ) -> asyncio.Future[bool]:
        fut: asyncio.Future[bool] = loop.create_future()
        pending_futs.append(fut)
        return fut

    monkeypatch.setattr(loop, "run_in_executor", _fake_run_in_executor)

    async def _executor(_name: str, _args: dict[str, object]) -> dict[str, object]:
        return {}

    for names in ([], ["sys_terminal_launch"], []):
        mcp.sync_tools(
            tools=[{"name": name} for name in names],
            tool_executor=_executor,
        )
    assert len(pending_futs) == 3

    async def _flush_loop_callbacks() -> None:
        done = loop.create_future()
        loop.call_soon(done.set_result, None)
        await done

    # Newer #2 fails, then older #0 succeeds with the same advertised_tool_names (()).
    pending_futs[1].set_result(True)
    pending_futs[2].set_result(False)
    await _flush_loop_callbacks()
    assert mcp._tools_changed_pending is True

    pending_futs[0].set_result(True)
    await _flush_loop_callbacks()
    # Older completion must NOT clear pending retry for the newer failed publication.
    assert mcp._tools_changed_pending is True

    # Next sync retries and succeeds.
    mcp.sync_tools(tools=[], tool_executor=_executor)
    assert len(pending_futs) == 4
    pending_futs[3].set_result(True)
    await _flush_loop_callbacks()
    assert mcp._tools_changed_pending is False


@pytest.mark.asyncio
async def test_init_omitted_allow_terminals_preserves_cached_false() -> None:
    from omnigent.entities import Conversation
    from omnigent.runner.session_init_protocol import (
        build_runner_session_init_payload,
        parse_runner_session_init_envelope,
    )

    conv = Conversation(
        id="conv_omit_init",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_omit_init",
        agent_id="agent-1",
        harness_override="pi-native",
    )
    payload_omitted = build_runner_session_init_payload(
        conv,
        server_version="1.0.0",
        allow_terminals=None,
    )
    env_omitted = parse_runner_session_init_envelope(payload_omitted)
    assert env_omitted is not None
    assert "allow_terminals" not in env_omitted.snapshot.model_fields_set

    payload_false = build_runner_session_init_payload(
        conv,
        server_version="1.0.0",
        allow_terminals=False,
    )
    env_false = parse_runner_session_init_envelope(payload_false)
    assert env_false is not None
    assert "allow_terminals" in env_false.snapshot.model_fields_set
    assert env_false.snapshot.allow_terminals is False
