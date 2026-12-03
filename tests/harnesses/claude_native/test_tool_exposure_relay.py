"""Behavior tests for the opt-in deferred-exposure MCP relay."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import threading
from pathlib import Path
from typing import Any, cast
from urllib import request

import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.tools.exposure import CALL_TOOL, CORE_TOOLS, SEARCH_TOOL, ToolSchema


@pytest.fixture(autouse=True)
def _allowed_bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_native_bridge, "acp_mcp_bridge_root", lambda: tmp_path)


def _tool(name: str, description: str | None = None) -> ToolSchema:
    return {
        "name": name,
        "description": description or f"Metadata for {name}",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string", "description": "Input value"}},
        },
    }


def _catalog() -> list[ToolSchema]:
    return [
        *[_tool(name) for name in sorted(CORE_TOOLS)],
        _tool("sys_host_load", "Read current host CPU and scheduling load"),
        _tool("sys_session_update", "Update a session model or project"),
        _tool("sys_standing_approval", "Read or change standing approvals"),
        _tool("browser_navigate", "Navigate the embedded browser"),
    ]


def _result_payload(result: dict[str, Any]) -> dict[str, Any]:
    content = result["content"]
    assert isinstance(content, list)
    text = content[0]["text"]
    assert isinstance(text, str)
    payload = json.loads(text)
    assert isinstance(payload, dict)
    return payload


async def _start_relay(
    bridge_dir: Path,
    tools: list[ToolSchema],
    calls: list[tuple[str, dict[str, object]]],
    *,
    meta_exposure: bool = True,
) -> claude_native_bridge.ClaudeNativeToolRelay:
    async def execute(name: str, arguments: dict[str, object]) -> object:
        calls.append((name, arguments))
        return {"executed": name, "arguments": arguments}

    return claude_native_bridge.start_tool_relay(
        bridge_dir=bridge_dir,
        tools=tools,
        tool_executor=execute,
        loop=asyncio.get_running_loop(),
        meta_exposure=meta_exposure,
    )


@pytest.mark.asyncio
async def test_meta_relay_advertises_core_and_searches_without_dispatch(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    try:
        listed = cast(
            "list[dict[str, Any]]",
            claude_native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)["tools"],
        )
        assert {tool["name"] for tool in listed} == {*CORE_TOOLS, SEARCH_TOOL, CALL_TOOL}

        search = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {"name": SEARCH_TOOL, "arguments": {"query": "host load"}},
            bridge_dir,
        )
        matches = _result_payload(search)["tools"]
        assert matches[0]["name"] == "sys_host_load"
        assert matches[0]["inputSchema"] == _tool("sys_host_load")["parameters"]
        assert calls == []

        alias_search = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {"name": SEARCH_TOOL, "arguments": {"query": "standing pass"}},
            bridge_dir,
        )
        assert "sys_standing_pass" not in {
            tool["name"] for tool in _result_payload(alias_search)["tools"]
        }
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_legacy_relay_keeps_the_single_catalog(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    tools = [_tool("sys_host_load")]
    relay = await _start_relay(bridge_dir, tools, calls, meta_exposure=False)
    try:
        listed = cast(
            "list[dict[str, Any]]",
            claude_native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)["tools"],
        )
        assert [tool["name"] for tool in listed] == ["sys_host_load"]
        relay_info = json.loads((bridge_dir / "tool_relay.json").read_text(encoding="utf-8"))
        assert "allowed_tools" not in relay_info

        wrapped = claude_native_bridge._call_mcp_tool(
            {"name": CALL_TOOL, "arguments": {"name": "sys_host_load", "arguments": {}}},
            bridge_dir,
        )
        assert wrapped["isError"] is True
        assert calls == []
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_call_tool_unwraps_before_timeout_and_dispatch_special_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    timeout_names: list[str] = []
    real_timeout = claude_native_bridge.shell_dispatch_timeout

    def recording_timeout(name: str, arguments: dict[str, object], timeout: float) -> float:
        timeout_names.append(name)
        return real_timeout(name, arguments, timeout)

    monkeypatch.setattr(claude_native_bridge, "shell_dispatch_timeout", recording_timeout)
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    try:
        assert claude_native_bridge._is_relay_tool_call(
            {"name": CALL_TOOL, "arguments": {"name": "sys_host_load", "arguments": {}}},
            bridge_dir,
        )
        result = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {
                "name": CALL_TOOL,
                "arguments": {"name": "sys_session_update", "arguments": {"title": "Renamed"}},
            },
            bridge_dir,
        )
        assert _result_payload(result) == {
            "executed": "sys_session_update",
            "arguments": {"title": "Renamed"},
        }
        assert calls == [("sys_session_update", {"title": "Renamed"})]
        assert timeout_names == ["sys_session_update"]

        for invalid in ("not_in_the_catalog", CALL_TOOL, SEARCH_TOOL):
            refused = claude_native_bridge._call_mcp_tool(
                {"name": CALL_TOOL, "arguments": {"name": invalid, "arguments": {}}},
                bridge_dir,
            )
            assert refused["isError"] is True
        assert len(calls) == 1
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_raw_http_tool_post_refuses_the_wrapper_before_execution(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    try:
        relay_info = json.loads((bridge_dir / "tool_relay.json").read_text(encoding="utf-8"))
        body = json.dumps(
            {"name": CALL_TOOL, "arguments": {"name": "sys_host_load", "arguments": {}}}
        ).encode("utf-8")
        http_request = request.Request(
            f"{relay_info['url']}/tool",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {relay_info['token']}",
                "Content-Type": "application/json",
            },
        )

        def post() -> tuple[dict[str, str], bytes]:
            with request.urlopen(http_request, timeout=5.0) as response:
                return dict(response.headers), response.read()

        headers, raw = await asyncio.to_thread(post)
        assert "X-Omnigent-Relay-Heartbeat" not in headers
        assert json.loads(raw)["isError"] is True
        assert calls == []
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_catalog_sync_removes_gated_tools_from_search_and_call(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    tools = _catalog()
    relay = await _start_relay(bridge_dir, tools, calls)
    try:
        before = claude_native_bridge._call_mcp_tool(
            {"name": SEARCH_TOOL, "arguments": {"query": "browser navigate"}}, bridge_dir
        )
        assert _result_payload(before)["tools"][0]["name"] == "browser_navigate"

        updated = [tool for tool in tools if tool["name"] != "browser_navigate"]
        relay.update_tools(updated, relay._tool_executor, meta_exposure=True)

        after = claude_native_bridge._call_mcp_tool(
            {"name": SEARCH_TOOL, "arguments": {"query": "browser navigate"}}, bridge_dir
        )
        assert _result_payload(after)["tools"] == []
        refused = claude_native_bridge._call_mcp_tool(
            {"name": CALL_TOOL, "arguments": {"name": "browser_navigate", "arguments": {}}},
            bridge_dir,
        )
        assert refused["isError"] is True
        assert calls == []
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_meta_refresh_freezes_descriptors_but_refreshes_search_data(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    try:
        before = claude_native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)
        updated = [*_catalog(), _tool("sys_flow_list", "List active scripted flows")]
        relay.update_tools(updated, relay._tool_executor, meta_exposure=True)
        after = claude_native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)

        assert after == before
        found = claude_native_bridge._call_mcp_tool(
            {"name": SEARCH_TOOL, "arguments": {"query": "flow list"}}, bridge_dir
        )
        assert _result_payload(found)["tools"][0]["name"] == "sys_flow_list"
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_legacy_real_meta_named_tool_is_not_intercepted(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, [_tool(CALL_TOOL)], calls, meta_exposure=False)
    try:
        direct = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {"name": CALL_TOOL, "arguments": {"value": "real"}},
            bridge_dir,
        )
        assert _result_payload(direct) == {
            "executed": CALL_TOOL,
            "arguments": {"value": "real"},
        }

        relay_info = json.loads((bridge_dir / "tool_relay.json").read_text(encoding="utf-8"))
        http_request = request.Request(
            f"{relay_info['url']}/tool",
            data=json.dumps({"name": CALL_TOOL, "arguments": {"value": "http"}}).encode(),
            method="POST",
            headers={
                "Authorization": f"Bearer {relay_info['token']}",
                "Content-Type": "application/json",
            },
        )

        def post() -> bytes:
            with request.urlopen(http_request, timeout=5.0) as response:
                return response.read()

        raw = await asyncio.to_thread(post)
        assert _result_payload(json.loads(raw)) == {
            "executed": CALL_TOOL,
            "arguments": {"value": "http"},
        }
        assert calls == [(CALL_TOOL, {"value": "real"}), (CALL_TOOL, {"value": "http"})]
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_core_tool_enabled_later_becomes_searchable(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    initial = [tool for tool in _catalog() if tool["name"] != "sys_session_rename"]
    relay = await _start_relay(bridge_dir, initial, calls)
    try:
        relay.update_tools(
            [*initial, _tool("sys_session_rename")],
            relay._tool_executor,
            meta_exposure=True,
        )
        result = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {"name": SEARCH_TOOL, "arguments": {"query": "sys_session_rename"}},
            bridge_dir,
        )
        assert _result_payload(result)["tools"][0]["name"] == "sys_session_rename"
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_refresh_preserves_connection_metadata_and_skips_env_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    before = copy.deepcopy(relay._relay_info)
    real_write = claude_native_bridge._write_private_file
    try:

        def unexpected_env_write(path: str | Path, *args: object, **kwargs: object) -> None:
            if Path(path).name == claude_native_bridge._TOOL_RELAY_ENV_FILE:
                raise AssertionError("refresh rewrote unchanged connection metadata")
            real_write(path, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(claude_native_bridge, "_write_private_file", unexpected_env_write)
        relay.update_tools(
            [*_catalog(), _tool("sys_flow_list")],
            relay._tool_executor,
            meta_exposure=True,
        )
        assert relay._relay_info["url"] == before["url"]
        assert relay._relay_info["updated_at"] == before["updated_at"]
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_failed_catalog_publish_leaves_live_state_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    before = copy.deepcopy(relay._relay_info)
    try:

        def fail_publish(*_args: object, **_kwargs: object) -> None:
            raise OSError("catalog publish failed")

        monkeypatch.setattr(claude_native_bridge, "_publish_tool_relay", fail_publish)
        with pytest.raises(OSError, match="catalog publish failed"):
            relay.update_tools(
                [*_catalog(), _tool("sys_flow_list")],
                relay._tool_executor,
                meta_exposure=True,
            )
        assert relay._relay_info == before
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_heartbeat_starts_only_after_a_valid_dispatch_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    started: list[object] = []

    class FakeHeartbeat:
        def __init__(self, token: object, *_args: object, **_kwargs: object) -> None:
            self.token = token

        def __enter__(self):
            if self.token is not None:
                started.append(self.token)
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(claude_native_bridge, "_McpProgressHeartbeat", FakeHeartbeat)
    try:
        for request_id, name, arguments in (
            ("search", SEARCH_TOOL, {"query": "host"}),
            ("invalid", CALL_TOOL, {"name": CALL_TOOL, "arguments": {}}),
            ("valid", "sys_host_load", {}),
        ):
            slots = threading.BoundedSemaphore(1)
            slots.acquire()
            await asyncio.to_thread(
                claude_native_bridge._handle_and_write_mcp_request,
                request_id,
                "tools/call",
                {"name": name, "arguments": arguments, "_meta": {"progressToken": request_id}},
                bridge_dir,
                threading.Lock(),
                False,
                slots,
            )
        assert started == ["valid"]
    finally:
        relay.close()


def test_metadata_read_error_answers_and_releases_the_request_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_resolve(*_args: object, **_kwargs: object) -> None:
        raise OSError("metadata read failed")

    monkeypatch.setattr(claude_native_bridge, "_resolve_mcp_tool_call", fail_resolve)
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        claude_native_bridge._handle_and_write_mcp_request(
            "broken-metadata",
            "tools/call",
            {"name": "sys_host_load", "arguments": {}},
            tmp_path / "bridge",
            threading.Lock(),
            False,
            slots,
        )

    assert slots.acquire(blocking=False)
    slots.release()
    response = json.loads(output.getvalue())
    assert response["id"] == "broken-metadata"
    assert "metadata read failed" in response["error"]["message"]


@pytest.mark.asyncio
async def test_hidden_alias_remains_directly_callable_but_not_searchable(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    bridge_dir = tmp_path / "bridge"
    relay = await _start_relay(bridge_dir, _catalog(), calls)
    try:
        result = await asyncio.to_thread(
            claude_native_bridge._call_mcp_tool,
            {"name": "sys_standing_pass", "arguments": {"op": "read"}},
            bridge_dir,
        )
        assert _result_payload(result)["executed"] == "sys_standing_pass"
        assert calls == [("sys_standing_pass", {"op": "read"})]
    finally:
        relay.close()
