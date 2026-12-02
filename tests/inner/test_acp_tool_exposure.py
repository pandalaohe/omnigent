"""Behavior tests for ag-acp deferred tool exposure and ACP ingress."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from omnigent.inner._acp_omnigent_mcp import (
    OmnigentAcpMcp,
    _advertised_tools,
    _fit_agy_mcp_catalog,
    _prepare_tools,
    _tools_fingerprint,
)
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ToolCallComplete, ToolCallRequest
from omnigent.tools.exposure import CALL_TOOL, CORE_TOOLS, SEARCH_TOOL, ToolSchema


def _tool(name: str) -> ToolSchema:
    return {
        "name": name,
        "description": f"Metadata for {name}",
        "parameters": {"type": "object", "properties": {}},
    }


def _catalog() -> list[ToolSchema]:
    return [
        *[_tool(name) for name in sorted(CORE_TOOLS)],
        _tool("sys_host_load"),
        _tool("sys_session_create"),
        _tool("browser_navigate"),
    ]


def _seed_bridge(ex: AcpExecutor) -> None:
    ex._mcp_server_names = frozenset({"omnigent"})
    ex._mcp._published_tool_names = frozenset({*CORE_TOOLS, SEARCH_TOOL, CALL_TOOL})
    ex._refresh_bridge_tool_aliases()


def _wrapper_update(tool: str = "sys_host_load") -> dict[str, object]:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": "call-1",
        "name": "mcp_omnigent_call_tool",
        "title": "Run mcp_omnigent_call_tool",
        "kind": "other",
        "rawInput": {"name": tool, "arguments": {"value": "inner"}},
    }


def test_agy_defaults_to_meta_and_legacy_keeps_the_fitted_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _catalog()
    monkeypatch.delenv("OMNIGENT_TOOL_EXPOSURE", raising=False)

    allowed = _prepare_tools(tools, compact_for_agy=True)
    advertised = _advertised_tools(allowed, compact_for_agy=True)

    assert allowed == tools
    assert {tool["name"] for tool in advertised} == {*CORE_TOOLS, SEARCH_TOOL, CALL_TOOL}
    assert _prepare_tools(tools, compact_for_agy=False) == tools
    assert _advertised_tools(tools, compact_for_agy=False) == tools

    monkeypatch.setenv("OMNIGENT_TOOL_EXPOSURE", "legacy")
    expected = _fit_agy_mcp_catalog(tools)
    legacy = _prepare_tools(tools, compact_for_agy=True)
    assert legacy == expected
    assert _advertised_tools(legacy, compact_for_agy=True) == expected


@pytest.mark.asyncio
async def test_meta_sync_updates_allowed_tools_without_list_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_TOOL_EXPOSURE", raising=False)

    class FakeRelay:
        def __init__(self) -> None:
            self.updates: list[tuple[list[ToolSchema], bool]] = []
            self.tool_executor = None

        def update_tools(self, tools, tool_executor, *, meta_exposure: bool) -> None:
            self.tool_executor = tool_executor
            self.updates.append((tools, meta_exposure))

    relay = FakeRelay()
    mcp = OmnigentAcpMcp()
    mcp._relay = relay  # type: ignore[assignment]
    initial = _catalog()
    mcp._published_tools_json = _tools_fingerprint(
        _advertised_tools(initial, compact_for_agy=True)
    )
    mcp._published_allowed_tools_json = _tools_fingerprint(initial)
    mcp._published_tool_names = frozenset(
        tool["name"] for tool in _advertised_tools(initial, compact_for_agy=True)
    )
    monkeypatch.setattr(
        mcp,
        "_notify_tools_changed",
        lambda _bridge_dir: (_ for _ in ()).throw(AssertionError("list_changed was sent")),
    )
    mcp._bridge_dir = tmp_path / "bridge"

    updated = [tool for tool in initial if tool["name"] != "browser_navigate"]
    executor = AsyncMock()
    await mcp.sync_tools(tools=updated, tool_executor=executor, compact_for_agy=True)

    assert relay.updates == [(updated, True)]
    assert mcp._notification_pending is False
    assert mcp.advertised_tool_names == frozenset({*CORE_TOOLS, SEARCH_TOOL, CALL_TOOL})


def test_acp_extract_and_permission_binding_use_the_inner_call() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", host_permission_tier=True))
    _seed_bridge(ex)
    update = _wrapper_update()

    assert ex._extract_tool_call({"toolCall": update}) == (
        "sys_host_load",
        {"value": "inner"},
    )

    ex._session_id = "session-1"
    ex._active_prompt_request_id = 1
    ex._permission_calls["call-1"] = {
        key: update[key] for key in ("kind", "name", "title", "rawInput")
    }
    bound = ex._bound_permission_call(
        {
            "sessionId": "session-1",
            "toolCall": {"toolCallId": "call-1", "rawInput": update["rawInput"]},
        }
    )
    assert bound == {
        "call_id": "call-1",
        "name": "sys_host_load",
        "arguments": {"value": "inner"},
        "bridge_tool": True,
    }


@pytest.mark.asyncio
async def test_dispatch_bridge_tool_unwraps_before_review_and_execution() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex._tool_executor = AsyncMock(return_value={"ok": True})
    ex._session_id = "session-1"
    ex._active_prompt_request_id = 7
    ex._evaluate_permission = AsyncMock(return_value=(True, None, None))  # type: ignore[method-assign]

    result = await ex._dispatch_bridge_tool(
        CALL_TOOL, {"name": "sys_host_load", "arguments": {"value": "inner"}}
    )

    assert result == {"ok": True}
    ex._tool_executor.assert_awaited_once_with("sys_host_load", {"value": "inner"})
    await_args = ex._evaluate_permission.await_args
    assert await_args is not None
    bound_call = await_args.args[1]
    assert bound_call["name"] == "sys_host_load"
    assert bound_call["arguments"] == {"value": "inner"}


def test_tool_events_carry_inner_name_and_search_is_internal() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    _seed_bridge(ex)

    request = ex._handle_session_update(_wrapper_update())[0]
    assert isinstance(request, ToolCallRequest)
    assert request.name == "sys_host_load"
    assert request.args == {"value": "inner"}
    assert "internally_executed" not in request.metadata

    complete = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call-1",
            "status": "completed",
            "rawOutput": {"ok": True},
        }
    )[0]
    assert isinstance(complete, ToolCallComplete)
    assert complete.name == "sys_host_load"

    search = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "search-1",
            "name": "mcp_omnigent_search_tools",
            "title": "Run mcp_omnigent_search_tools",
            "kind": "other",
            "rawInput": {"query": "host load"},
        }
    )[0]
    assert isinstance(search, ToolCallRequest)
    assert search.name == SEARCH_TOOL
    assert search.metadata == {"call_id": "search-1", "internally_executed": True}


class _RecordingCtx:
    def __init__(self) -> None:
        self.response_id = "response"
        self.emitted: list[object] = []

    def emit(self, event: object) -> None:
        self.emitted.append(event)


@pytest.mark.asyncio
async def test_search_never_enters_dispatch_correlation_and_observer_sees_inner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.runtime.harnesses._executor_adapter as adapter_module
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    _seed_bridge(ex)
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    ctx = _RecordingCtx()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "test-model"

    search = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "search-1",
            "name": "mcp_omnigent_search_tools",
            "rawInput": {"query": "host load"},
        }
    )[0]
    call = ex._handle_session_update(_wrapper_update())[0]
    adapter._translate_event(search, ctx)  # type: ignore[arg-type]
    adapter._translate_event(call, ctx)  # type: ignore[arg-type]

    assert list(adapter._pending_mcp_call_ids) == ["call-1"]
    assert adapter._pr_tool_calls["call-1"] == ("sys_host_load", {"value": "inner"})

    async def fake_bridge(*_args: object, call_id: str, **_kwargs: object) -> dict[str, object]:
        assert call_id == "call-1"
        return {"ok": True}

    monkeypatch.setattr(adapter_module, "_bridge_one_dispatch", fake_bridge)
    await adapter._stable_tool_executor("sys_host_load", {"value": "inner"})
    assert list(adapter._pending_mcp_call_ids) == []
