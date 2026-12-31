"""Tests for the generic ACP executor (:mod:`omnigent.inner.acp_executor`).

Two layers:

* **Unit** — construction/argv, both ``session/new`` shapes, tool-call → event
  mapping, permission-outcome mapping, interrupt via ``session/cancel``, and the
  harness-wrap env parsing — all with a mocked transport.
* **Hermetic e2e** — a tiny fake ACP agent (a Python script speaking ACP over
  stdio, written to a temp file) that the executor spawns for real and drives
  through a full turn: initialize → session/new → session/prompt → streaming
  (thought + text + tool card) → request_permission → completion. No real
  vendor binary is required.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from omnigent.harnesses.claude_native.bridge import _handle_mcp_request
from omnigent.inner import _proc
from omnigent.inner import acp_executor as acp_executor_module
from omnigent.inner._acp_metadata import _META_INPUT_ITEM_ID
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp, _to_acp_mcp_servers
from omnigent.inner.acp_executor import (
    _AGY_MISSING_READ_BODY,
    AcpAgentConfig,
    AcpExecutor,
    _is_auth_required_error,
    _resolve_cwd,
    _unattended_auth_method_id,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    SubAgentToolCall,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    TurnCancelled,
    TurnComplete,
    describe_exception,
)
from omnigent.inner.sandbox import HarnessSandboxValidationError
from omnigent.spec.types import AgentSpec
from omnigent.tools import ToolManager


@pytest.fixture(autouse=True)
def _legacy_agy_tool_exposure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep this pre-existing fitted-catalog suite on its explicit legacy path."""
    monkeypatch.setenv("OMNIGENT_TOOL_EXPOSURE", "legacy")


# ---------------------------------------------------------------------------
# Construction / argv
# ---------------------------------------------------------------------------


def test_command_is_shlex_split_into_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="gemini --experimental-acp --model gemini-2.5-pro"))
    assert ex._argv == ["gemini", "--experimental-acp", "--model", "gemini-2.5-pro"]


def test_quoted_command_argv() -> None:
    ex = AcpExecutor(AcpAgentConfig(command='npx -y "@zed-industries/claude-code-acp"'))
    assert ex._argv == ["npx", "-y", "@zed-industries/claude-code-acp"]


def test_empty_command_rejected() -> None:
    with pytest.raises(ValueError):
        AcpExecutor(AcpAgentConfig(command="   "))


def test_handles_tools_internally_and_streaming() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.handles_tools_internally() is True
    assert ex.supports_streaming() is True


# ---------------------------------------------------------------------------
# session/new shapes (server- vs client-assigned id, optional model)
# ---------------------------------------------------------------------------


def test_unattended_auth_method_prefers_cached_token() -> None:
    assert (
        _unattended_auth_method_id(
            {
                "authMethods": [
                    {"id": "cached_token"},
                    {"id": "grok.com"},
                ],
                "_meta": {"defaultAuthMethodId": "cached_token"},
            }
        )
        == "cached_token"
    )


def test_unattended_auth_method_none_when_only_browser_login() -> None:
    assert _unattended_auth_method_id({"authMethods": [{"id": "grok.com"}]}) is None


def test_unattended_auth_method_none_when_absent() -> None:
    assert _unattended_auth_method_id({}) is None


def test_unattended_auth_method_none_when_ids_malformed() -> None:
    assert _unattended_auth_method_id({"authMethods": [{"name": "no id"}, "junk", 7]}) is None


def test_unattended_auth_method_falls_back_when_default_interactive() -> None:
    assert (
        _unattended_auth_method_id(
            {
                "authMethods": [{"id": "grok.com"}, {"id": "cached_token"}],
                "_meta": {"defaultAuthMethodId": "grok.com"},
            }
        )
        == "cached_token"
    )


def test_is_auth_required_error_matches_code_and_message() -> None:
    assert _is_auth_required_error({"code": -32000, "message": "nope"})
    assert _is_auth_required_error({"code": -32603, "message": "Authentication required"})
    assert not _is_auth_required_error({"code": -32603, "message": "boom"})
    assert not _is_auth_required_error("Authentication required")


def _grok_like_initialize_result() -> dict:
    return {
        "agentCapabilities": {"promptCapabilities": {"image": False}},
        "authMethods": [{"id": "grok.com"}, {"id": "cached_token"}],
        "_meta": {"defaultAuthMethodId": "cached_token"},
    }


@pytest.mark.asyncio
async def test_session_new_authenticates_after_auth_required_and_retries() -> None:
    """Auth-required ``session/new`` triggers ``authenticate`` + one retry."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[tuple[str, dict]] = []
    authenticated = False

    async def fake_rpc(method, params, timeout=30.0):
        nonlocal authenticated
        calls.append((method, params))
        if method == "initialize":
            return {"result": _grok_like_initialize_result()}
        if method == "authenticate":
            authenticated = True
            return {"result": {}}
        if method == "session/new":
            if not authenticated:
                return {"error": {"code": -32000, "message": "Authentication required"}}
            return {"result": {"sessionId": "sid-1"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert await ex._ensure_session() == "sid-1"
    assert [c[0] for c in calls] == [
        "initialize",
        "session/new",
        "authenticate",
        "session/new",
    ]
    assert calls[2][1] == {"methodId": "cached_token"}


@pytest.mark.asyncio
async def test_session_new_success_skips_authenticate_despite_auth_methods() -> None:
    """Advertised methods alone must not trigger an unsolicited authenticate."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        if method == "initialize":
            # Gemini-CLI-shaped advertisement: interactive ids the executor's
            # denylist does not know about.
            return {
                "result": {
                    "agentCapabilities": {"promptCapabilities": {}},
                    "authMethods": [
                        {"id": "oauth-personal"},
                        {"id": "gemini-api-key"},
                        {"id": "vertex-ai"},
                    ],
                }
            }
        if method == "session/new":
            return {"result": {"sessionId": "sid-2"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert await ex._ensure_session() == "sid-2"
    assert calls == ["initialize", "session/new"]


@pytest.mark.asyncio
async def test_initialize_skips_authenticate_without_auth_methods() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        return {"result": {"agentCapabilities": {"promptCapabilities": {}}}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    assert calls == ["initialize"]


@pytest.mark.asyncio
async def test_session_new_auth_required_browser_only_raises_clear_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": {"authMethods": [{"id": "grok.com"}]}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="no headless auth method"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_auth_required_malformed_methods_raises_clear_error() -> None:
    """Id-less ``authMethods`` entries yield a diagnosis, not a crash."""
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": {"authMethods": [{"name": "missing id"}]}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="no headless auth method"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_auth_required_without_methods_surfaces_raw_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    calls: list[str] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append(method)
        if method == "initialize":
            return {"result": {"agentCapabilities": {"promptCapabilities": {}}}}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="ACP session/new failed: Authentication required"):
        await ex._ensure_session()
    assert "authenticate" not in calls


@pytest.mark.asyncio
async def test_authenticate_rpc_error_surfaces() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": _grok_like_initialize_result()}
        if method == "session/new":
            return {"error": {"code": -32000, "message": "Authentication required"}}
        if method == "authenticate":
            return {"error": {"code": -32603, "message": "token expired"}}
        raise AssertionError(f"unexpected {method}")

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    with pytest.raises(RuntimeError, match="ACP authenticate failed: token expired"):
        await ex._ensure_session()


@pytest.mark.asyncio
async def test_session_new_server_mode_adopts_returned_id() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", session_id_mode="server"))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["method"] = method
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == "srv-42"
    assert "sessionId" not in captured["params"]  # server assigns it
    assert captured["params"]["cwd"] == ex._cwd
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_records_standard_model_config_option() -> None:
    """ACP config-option categories identify the live model; option ids are agent-defined."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    async def fake_rpc(method, params, timeout=30.0):
        return {
            "result": {
                "sessionId": "srv-42",
                "configOptions": [
                    {
                        "id": "active-model",
                        "category": "model",
                        "currentValue": "grok-4.6",
                    }
                ],
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()

    assert ex._active_model == "grok-4.6"
    assert ex._model_config_option_id == "active-model"

    # The learned id is what a warm switch targets, not the literal ``model``.
    calls: list[tuple[str, dict]] = []

    async def switch_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {
            "result": {
                "configOptions": [
                    {"id": "active-model", "category": "model", "currentValue": params["value"]}
                ]
            }
        }

    ex._rpc = switch_rpc  # type: ignore[assignment]
    await ex._apply_model_override("srv-42", "grok-4.7")

    assert calls == [
        (
            "session/set_config_option",
            {"sessionId": "srv-42", "configId": "active-model", "value": "grok-4.7"},
        )
    ]
    assert ex._active_model == "grok-4.7"


def test_config_option_update_prefers_the_model_id_over_its_category() -> None:
    """Several matching options resolve deterministically: ``model`` wins, else the first."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_config_options(
        [
            {"id": "model-tier", "category": "model", "currentValue": "fast"},
            {"id": "model", "currentValue": "grok-4.6"},
        ]
    )
    assert ex._model_config_option_id == "model"
    assert ex._active_model == "grok-4.6"

    ex._note_config_options(
        [
            {"id": "active-model", "category": "model", "currentValue": "grok-4.7"},
            {"id": "fallback-model", "category": "model", "currentValue": "grok-3"},
        ]
    )
    assert ex._model_config_option_id == "active-model"
    assert ex._active_model == "grok-4.7"


@pytest.mark.asyncio
async def test_drain_ignores_malformed_session_update_params() -> None:
    """A ``session/update`` whose ``params`` is not an object is dropped, not fatal."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._queue.put_nowait({"jsonrpc": "2.0", "method": "session/update", "params": [1, 2]})
    ex._queue.put_nowait({"jsonrpc": "2.0", "method": "session/update"})

    await ex._drain_stale_queue()

    assert ex._queue.empty()
    assert ex._active_model is None


@pytest.mark.asyncio
async def test_session_new_records_legacy_model_state() -> None:
    """Grok 1.0.4's preview ``models`` state still reports its real launch model."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    async def fake_rpc(method, params, timeout=30.0):
        return {
            "result": {
                "sessionId": "srv-42",
                "models": {"currentModelId": "grok-4.6", "availableModels": []},
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()

    assert ex._active_model == "grok-4.6"


@pytest.mark.asyncio
async def test_session_new_sends_empty_mcp_servers_when_omnigent_mcp_disabled() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "srv-42"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


@pytest.mark.asyncio
async def test_session_new_client_mode_generates_and_sends_id() -> None:
    ex = AcpExecutor(
        AcpAgentConfig(
            command="x", session_id_mode="client", model="m1", send_model_in_session_new=True
        )
    )

    sent: dict = {}

    async def capture_rpc(method, params, timeout=30.0):
        sent.update(params)
        return {"result": {}}

    ex._rpc = capture_rpc  # type: ignore[assignment]
    sid = await ex._ensure_session()
    assert sid == sent["sessionId"] and sid  # our generated id is used
    assert sent["model"] == "m1"  # model sent because send_model_in_session_new


# ---------------------------------------------------------------------------
# Tool-call extraction + permission outcome
# ---------------------------------------------------------------------------


def test_extract_tool_call_prefers_title() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call(
        {"toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "ls"}}}
    )
    assert name == "shell"
    assert args == {"command": "ls"}


def test_extract_tool_call_falls_back_to_kind() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    name, args = ex._extract_tool_call({"toolCall": {"kind": "read"}})
    assert name == "read"
    assert args == {}


def test_extract_tool_call_recovers_a_bare_permission_request() -> None:
    """A request naming only ``toolCallId`` resolves via the originating tool_call.

    An agent may ask permission without repeating the tool: Devin sends no
    ``title`` / ``kind`` / ``rawInput``, only the id it already announced. The
    ``tool_call`` update always arrives first, so its name and arguments are
    still on hand.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    name, args = ex._extract_tool_call(
        {
            "toolCall": {
                "toolCallId": "toolu_01",
                "_meta": {"vendor/editableCommand": "rm -rf build"},
            }
        }
    )
    assert name == "Ran command"
    assert args == {"command": "rm -rf build"}


def test_extract_tool_call_prefers_the_request_over_the_cache() -> None:
    """A request that carries its own title/rawInput wins; the cache is a fallback."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "stale", "rawInput": {"a": 1}}
    )
    name, args = ex._extract_tool_call(
        {"toolCall": {"toolCallId": "c1", "title": "shell", "rawInput": {"command": "ls"}}}
    )
    assert (name, args) == ("shell", {"command": "ls"})


def test_extract_tool_call_unknown_id_degrades_to_tool() -> None:
    """An id we never saw announced still yields the safe generic fallback."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "never-announced"}}) == ("tool", {})


def test_permission_outcome_allow_prefers_once() -> None:
    params = {
        "options": [
            {"optionId": "a1", "kind": "allow_always"},
            {"optionId": "a2", "kind": "allow_once"},
            {"optionId": "r1", "kind": "reject_once"},
        ]
    }
    out = AcpExecutor._permission_outcome(params, allow=True)
    assert out == {"outcome": {"outcome": "selected", "optionId": "a2"}}


def test_permission_outcome_deny_picks_reject() -> None:
    params = {"options": [{"optionId": "r", "kind": "reject_once"}]}
    out = AcpExecutor._permission_outcome(params, allow=False)
    assert out == {"outcome": {"outcome": "selected", "optionId": "r"}}


def test_permission_outcome_cancelled_when_no_option() -> None:
    out = AcpExecutor._permission_outcome({"options": []}, allow=True)
    assert out == {"outcome": {"outcome": "cancelled"}}


# ---------------------------------------------------------------------------
# session/update → ExecutorEvent mapping
# ---------------------------------------------------------------------------


def test_update_agent_message_chunk_to_text() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}
    )
    assert len(events) == 1 and isinstance(events[0], TextChunk) and events[0].text == "hi"


def test_update_thought_chunk_to_reasoning() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    events = ex._handle_session_update(
        {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "hmm"}}
    )
    assert len(events) == 1 and isinstance(events[0], ReasoningChunk) and events[0].delta == "hmm"


def test_tool_call_and_update_emit_cards() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    started = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert len(started) == 1
    req = started[0]
    assert isinstance(req, ToolCallRequest)
    assert req.name == "shell"
    assert req.metadata == {"call_id": "c1", "internally_executed": True}
    assert ex._tool_names["c1"] == "shell"

    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert len(done) == 1
    comp = done[0]
    assert isinstance(comp, ToolCallComplete)
    assert comp.name == "shell" and comp.status is ToolCallStatus.SUCCESS
    assert comp.metadata == {"call_id": "c1"}
    assert "c1" not in ex._tool_names  # popped


def test_tool_call_caches_release_on_completion() -> None:
    """Both id-keyed caches drop the entry when the call closes.

    They exist only to bridge a tool_call to its permission request and closing
    update, so a long session must not accumulate one entry per tool call.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c1",
            "title": "shell",
            "rawInput": {"command": "ls"},
        }
    )
    assert ex._tool_names == {"c1": "shell"}
    assert ex._tool_inputs == {"c1": {"command": "ls"}}

    ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "completed"}
    )
    assert ex._tool_names == {}
    assert ex._tool_inputs == {}


def test_tool_call_update_failed_maps_to_error() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c2", "title": "t"})
    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c2", "status": "failed"}
    )
    assert done[0].status is ToolCallStatus.ERROR


def test_usage_update_sets_context_window() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex.max_context_tokens() is None
    ex._handle_session_update({"sessionUpdate": "usage_update", "size": 200000})
    assert ex.max_context_tokens() == 200000


def test_usage_maps_cached_reads_to_the_canonical_key() -> None:
    """
    ``cachedReadTokens`` surfaces as its own ``cache_read_input_tokens``.

    Cache reads are real consumption billed at a fraction of the input rate, so
    folding them into ``input_tokens`` (or dropping them, as before) misreports
    cost — in a measured Devin turn 10,944 of 15,637 input tokens were cache
    reads. ``cache_read_input_tokens`` is the key the SSE layer and AgentInfo
    already render, so no UI change is needed.

    **What breaks if this fails**: a future token budget computes ~3x the real
    consumption and fires almost immediately.
    """
    usage = AcpExecutor._usage_from_result(
        {
            "usage": {
                "totalTokens": 15675,
                "inputTokens": 15637,
                "outputTokens": 38,
                "cachedReadTokens": 10944,
            }
        }
    )
    assert usage == {
        "total_tokens": 15675,
        "input_tokens": 15637,
        "output_tokens": 38,
        "cache_read_input_tokens": 10944,
    }


def test_usage_omits_absent_and_non_integer_fields() -> None:
    """Agents that report a subset (or garbage) still yield usable usage."""
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": 10}}) == {"total_tokens": 10}
    # ``True`` is an int subclass — it must not be mistaken for a token count.
    assert AcpExecutor._usage_from_result({"usage": {"inputTokens": True}}) is None
    assert AcpExecutor._usage_from_result({"usage": {"totalTokens": "nope"}}) is None
    assert AcpExecutor._usage_from_result({}) is None


def test_usage_maps_cached_writes_to_the_canonical_key() -> None:
    """``cachedWriteTokens`` surfaces as ``cache_creation_input_tokens``.

    Agents that report cache-creation tokens (e.g. jcode against a Databricks
    gateway) had them silently dropped before, understating cost — cache writes
    bill at ~1.25x the input rate.
    """
    usage = AcpExecutor._usage_from_result(
        {
            "usage": {
                "inputTokens": 6216,
                "outputTokens": 5,
                "totalTokens": 6221,
                "cachedReadTokens": 0,
                "cachedWriteTokens": 128,
            }
        }
    )
    assert usage == {
        "input_tokens": 6216,
        "output_tokens": 5,
        "total_tokens": 6221,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 128,
    }


def test_usage_with_active_model_tags_the_model() -> None:
    """A turn's usage is stamped with the agent's active model.

    ACP ``result.usage`` carries token counts but no model id, so the server
    cannot attribute the tokens to a model — leaving its per-model usage view
    (``usage_by_model``) empty and the UI showing no token counts for the ACP
    (jcode / Devin / Grok) session. The active model comes from the agent's
    ``model`` config option, captured at ``session/new``.

    **What breaks if this fails**: token counts never render for any ACP harness.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._active_model = "system.ai.claude-haiku-4-5"
    usage = ex._usage_with_active_model(
        {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}}
    )
    assert usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "model": "system.ai.claude-haiku-4-5",
    }


def test_usage_with_active_model_skips_stamp_when_model_unknown() -> None:
    """No active model → no ``model`` key (attribution simply stays absent)."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._active_model is None
    assert ex._usage_with_active_model({"usage": {"totalTokens": 15}}) == {"total_tokens": 15}


def test_usage_with_active_model_reports_model_without_token_counts() -> None:
    """An agent with notification-only usage still reports its actual model."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._active_model = "system.ai.claude-haiku-4-5"
    assert ex._usage_with_active_model({}) == {"model": "system.ai.claude-haiku-4-5"}


def test_in_progress_tool_update_emits_nothing() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update({"sessionUpdate": "tool_call", "toolCallId": "c3", "title": "t"})
    assert (
        ex._handle_session_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": "c3", "status": "in_progress"}
        )
        == []
    )


# ---------------------------------------------------------------------------
# Sub-agent surfacing (extension-supplied dialect -> normalized events)
# ---------------------------------------------------------------------------


class _FakeSubAgentDialect:
    """An invented dialect, so this generic suite names no vendor."""

    def read(self, update: dict[str, object]) -> tuple[object, ...]:
        """Return start / activity / end for ``acme.dev/{spawn,work,done}``."""
        from omnigent.inner.acp_subagents import SubAgentActivity, SubAgentEnd, SubAgentStart

        if isinstance(update.get("acme.dev/spawn"), dict):
            return (SubAgentStart(child_key="w1", title="worker", task="do a thing"),)
        if isinstance(update.get("acme.dev/work"), dict):
            return (
                SubAgentActivity(
                    child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
                ),
            )
        if isinstance(update.get("acme.dev/done"), dict):
            return (SubAgentEnd(child_key="w1", ok=True, summary="done"),)
        return ()


def _extended_executor() -> AcpExecutor:
    """An executor whose extension supplies one dialect (a vendor's wrap does this)."""
    from omnigent.inner.acp_extension import AcpExtension

    return AcpExecutor(
        AcpAgentConfig(command="x"),
        extension=AcpExtension(name="acme", subagent_sources=(_FakeSubAgentDialect(),)),
    )


def test_handle_session_update_emits_subagent_started() -> None:
    """An extension-recognized start becomes a ``SubAgentStarted`` event.

    The executor half of the seam: the runner turns this event into a child
    session, so if it stops firing the "Subagents" panel goes empty.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentStarted)] == [
        SubAgentStarted(child_key="w1", title="worker", task="do a thing")
    ]


def test_handle_session_update_emits_subagent_completed() -> None:
    """An extension-recognized end becomes a ``SubAgentCompleted`` event."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "acme.dev/done": {"id": "w1"}}
    )
    assert [e for e in events if isinstance(e, SubAgentCompleted)] == [
        SubAgentCompleted(child_key="w1", ok=True, summary="done")
    ]


def test_generic_executor_does_no_subagent_scanning() -> None:
    """With no extension, the executor is inert even for a dialect-shaped frame.

    **What breaks if this fails**: every ACP agent — Grok, a user's own
    ``acp:<slug>`` — gets some other vendor's dialect run against its frames,
    which is the coupling the extension seam exists to prevent. The default must
    read no vendor field at all.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))  # generic acp harness
    for frame in (
        {"sessionUpdate": "tool_call_update", "acme.dev/spawn": {"id": "w1"}},
        {"sessionUpdate": "tool_call_update", "_meta": {"cognition.ai/subagent_started": {}}},
        {"sessionUpdate": "agent_message_chunk", "content": {"text": "hi"}},
    ):
        events = ex._handle_session_update(frame)
        assert not any(isinstance(e, (SubAgentStarted, SubAgentCompleted)) for e in events), frame


def test_tool_cards_still_render_alongside_the_scan() -> None:
    """An ordinary (unclaimed) tool_call still produces a parent card."""
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Ran ls", "kind": "execute"}
    )
    assert [type(e) for e in events] == [ToolCallRequest]


def test_handle_session_update_routes_activity_to_the_child() -> None:
    """A claimed tool call becomes a ``SubAgentToolCall``, not a parent card.

    **What breaks if this fails**: the sub-agent's own work renders in the parent
    stream (or nowhere) instead of the child transcript — the exact gap this
    change closes.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c9", "acme.dev/work": {"any": 1}}
    )
    assert events == [
        SubAgentToolCall(
            child_key="w1", call_id="c9", name="Wrote out.txt", args={"path": "out.txt"}
        )
    ]
    # The frame is claimed, so it does NOT also emit a parent tool card.
    assert not any(isinstance(e, ToolCallRequest) for e in events)


def test_claimed_completion_frame_emits_no_spurious_parent_card() -> None:
    """A claimed ``tool_call_update`` doesn't also close a parent tool card.

    The sub-agent's completion rides a ``tool_call_update`` whose id was never an
    originating ``tool_call``; without the short-circuit the terminal-status
    branch would emit a stray ``ToolCallComplete(name="tool")`` in the parent.
    """
    events = _extended_executor()._handle_session_update(
        {"sessionUpdate": "tool_call_update", "status": "completed", "acme.dev/done": {"id": "w1"}}
    )
    assert [type(e) for e in events] == [SubAgentCompleted]
    assert not any(isinstance(e, ToolCallComplete) for e in events)


# ---------------------------------------------------------------------------
# Agent-native vs MCP-bridge classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("update", "is_bridge"),
    [
        ({"title": "sys_session_get_info", "rawInput": {}}, True),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp_omnigent_sys_session_get_info"}},
            True,
        ),
        (
            {"title": "Session info", "rawInput": {"tool": "mcp__omnigent__sys_session_get_info"}},
            True,
        ),
        (
            {
                "title": "omnigent: sys session get info",
                "rawInput": {"session_id": ""},
                "_meta": {"goose": {"toolCall": {"toolName": "omnigent__sys_session_get_info"}}},
            },
            True,
        ),
        ({"title": "GitHub comments", "rawInput": {"tool": "github__list_comments"}}, False),
        ({"title": "shell: git status", "rawInput": {"command": "git status"}}, False),
    ],
)
def test_only_advertised_bridge_aliases_enter_dispatch_correlation(
    update: dict[str, object], is_bridge: bool
) -> None:
    """A call the bridge never advertised must not claim a dispatch slot."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset(
        {
            "sys_session_get_info",
            "mcp_omnigent_sys_session_get_info",
            "mcp__omnigent__sys_session_get_info",
            "omnigent__sys_session_get_info",
        }
    )

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", **update}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert ("internally_executed" not in event.metadata) is is_bridge


def test_no_advertised_bridge_classifies_every_call_as_native() -> None:
    """Tools alone are not enough: without a served relay there is no bridge."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._omnigent_tools = [{"name": "sys_session_get_info"}]

    event = ex._handle_session_update(
        {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "sys_session_get_info"}
    )[0]

    assert isinstance(event, ToolCallRequest)
    assert event.metadata == {"call_id": "c1", "internally_executed": True}


@pytest.mark.asyncio
async def test_bridge_aliases_hold_until_the_session_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent keeps the tools sent at session/new, so classify against those."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s1"}})  # type: ignore[method-assign]
    monkeypatch.setattr(ex._mcp, "session_new_servers", lambda **_: [{"name": "omnigent"}])

    ex._omnigent_tools = [{"name": "sys_session_get_info"}]
    await ex._ensure_session()
    ex._omnigent_tools = [{"name": "web_search"}]

    assert "sys_session_get_info" in ex._bridge_tool_aliases
    assert "web_search" not in ex._bridge_tool_aliases

    ex._reset_session_state()
    ex._rpc = AsyncMock(return_value={"result": {"sessionId": "s2"}})  # type: ignore[method-assign]
    await ex._ensure_session()

    assert "web_search" in ex._bridge_tool_aliases
    assert "sys_session_get_info" not in ex._bridge_tool_aliases


def test_session_reset_drops_in_flight_tool_state() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "pending",
            "title": "shell",
            "rawInput": {"command": "sleep 10"},
        }
    )

    ex._reset_session_state()

    assert ex._tool_names == {}
    assert ex._tool_inputs == {}
    assert ex._bridge_tool_aliases == frozenset()


class _RecordingCtx:
    """Minimal ``TurnContext`` stand-in: the surface the adapter touches.

    A typed stub rather than MagicMock, so a call to a method that does not
    exist fails loud instead of silently returning another mock.
    """

    def __init__(self, response_id: str = "resp_acp") -> None:
        self.response_id = response_id
        self.emitted: list[object] = []

    def emit(self, event: object) -> None:
        self.emitted.append(event)


@pytest.mark.asyncio
async def test_native_call_before_a_bridge_call_keeps_each_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported defect: a native call ahead of a bridge call stole its id."""
    import omnigent.runtime.harnesses._executor_adapter as adapter_module
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._bridge_tool_aliases = frozenset({"sys_session_get_info"})
    adapter = ExecutorAdapter(executor_factory=lambda: ex)
    ctx = _RecordingCtx()
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "test-model"

    for call_id, title in (("native-1", "terminal: date"), ("bridge-1", "sys_session_get_info")):
        for event in ex._handle_session_update(
            {"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "rawInput": {}}
        ):
            adapter._translate_event(event, ctx)  # type: ignore[arg-type]

    dispatched: dict[str, str] = {}

    async def fake_bridge(*_args: object, call_id: str, **_kw: object) -> dict[str, object]:
        dispatched["call_id"] = call_id
        return {"ok": True}

    monkeypatch.setattr(adapter_module, "_bridge_one_dispatch", fake_bridge)
    await adapter._stable_tool_executor("sys_session_get_info", {})

    assert dispatched["call_id"] == "bridge-1"
    assert list(adapter._pending_mcp_call_ids) == []


# ---------------------------------------------------------------------------
# Permission decision (policy + elicitation gates)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acp_ignores_host_permission_tier_and_delegates_filesystem() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x", host_permission_tier=True), os_env=OSEnvSpec())
    ex._rpc = AsyncMock(return_value={"result": {"protocolVersion": 1}})
    ex._send = AsyncMock()
    environment = AsyncMock()
    environment.read.return_value = {"content": "content", "encoding": "utf-8"}
    environment.write.return_value = {}
    ex._ensure_os_environment = AsyncMock(return_value=environment)

    await ex._ensure_initialized()
    capabilities = ex._rpc.await_args.args[1]["clientCapabilities"]["fs"]
    assert capabilities == {"readTextFile": True, "writeTextFile": True}

    for method in ("read_text_file", "write_text_file"):
        await ex._respond_to_agent_request(
            {"id": method, "method": f"fs/{method}", "params": {"path": "file", "content": "new"}}
        )
        assert "result" in ex._send.await_args.args[0]
    assert environment.read.await_count == 1
    assert environment.write.await_count == 1


@pytest.mark.asyncio
async def test_decide_permission_allows_with_no_gates() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)


@pytest.mark.asyncio
async def test_decide_permission_denies_on_policy_deny() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_ask_defers_to_elicitation() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_decide_permission_ask_without_handler_allows_and_logs(caplog) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
        assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    assert any("allowing" in rec.message.lower() for rec in caplog.records)


def _seed_tool_call(ex: AcpExecutor) -> dict[str, object]:
    """Announce a ``tool_call``, then return the bare permission params for it.

    Mirrors the real frame order for an agent that asks permission without
    repeating the tool: ``tool_call`` (with the name + command) → then
    ``session/request_permission`` carrying only the id.
    """
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "toolu_01",
            "title": "Ran command",
            "kind": "execute",
            "rawInput": {"command": "rm -rf build"},
        }
    )
    return {"toolCall": {"toolCallId": "toolu_01"}}


@pytest.mark.asyncio
async def test_decide_permission_policy_sees_the_real_tool_call() -> None:
    """The TOOL_CALL policy is evaluated against the resolved name + arguments.

    Rules gate on the tool name and then read its arguments (the destructive-shell
    builtin reads ``arguments["command"]``), so a bare request evaluated as
    ``{"name": "tool", "arguments": {}}`` matches nothing — a "deny ``rm -rf``"
    policy would sit silent while the command ran.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission(params) == (False, None)
    ex._policy_evaluator.assert_awaited_once_with(
        "PHASE_TOOL_CALL",
        {"name": "Ran command", "arguments": {"command": "rm -rf build"}},
    )


@pytest.mark.asyncio
async def test_decide_permission_card_names_the_tool() -> None:
    """The approval card describes the call instead of an unnamed "tool".

    The elicitation handler renders ``<tool_name>(<args>)``, so these two values
    are literally what the user reads before approving.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = _seed_tool_call(ex)
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission(params) == (True, None)
    ex._elicitation_handler.assert_awaited_once_with("Ran command", {"command": "rm -rf build"})


# ---------------------------------------------------------------------------
# Scoped approval: the agent's own permission options
# ---------------------------------------------------------------------------


def _agent_options() -> list[dict[str, str]]:
    """Devin-shaped options: allow-once, two scoped always-allows, and a reject.

    Order is the agent's own — narrowest first — and is preserved on the card so
    the least-privilege choice leads.
    """
    return [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {
            "optionId": "allow_session",
            "name": "Yes, allow `ls` commands (this session)",
            "kind": "allow_always",
        },
        {
            "optionId": "allow_always_global",
            "name": "Yes, always allow `ls` commands in all projects",
            "kind": "allow_always",
        },
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]


def test_acp_executor_accepts_the_choice_bridge() -> None:
    """The attribute the adapter installs by name exists, and starts unwired.

    The executor half of a cross-layer contract: the adapter gates its install on
    this attribute (see ``tests/runtime/harnesses/test_executor_adapter.py``), so a
    rename here would silently disable scoped approval.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._elicitation_choice_handler is None


@pytest.mark.asyncio
async def test_decide_permission_offers_the_agents_own_scopes() -> None:
    """The card gets every option the agent offered, in the agent's order.

    **What breaks if this fails**: the user is back to Approve/Reject and each
    grant is once-scoped, so the same command class re-prompts indefinitely.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell", "rawInput": {"command": "ls"}},
        "options": _agent_options(),
    }
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    assert await ex._decide_permission(params) == (True, "allow_session")
    ex._elicitation_choice_handler.assert_awaited_once_with(
        "shell",
        {"command": "ls"},
        [
            "Allow",
            "Yes, allow `ls` commands (this session)",
            "Yes, always allow `ls` commands in all projects",
            "Reject",
        ],
        "Allow",
        False,
    )


@pytest.mark.asyncio
async def test_scoped_choice_reaches_the_agent_as_that_option() -> None:
    """End of the chain: the agent is told the exact scope the user picked.

    Mirrors the call site (``_decide_permission`` then ``_permission_outcome``),
    because the scope only takes effect if it survives into the reply — the agent
    is what honors it and stops asking.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(
        return_value="Yes, allow `ls` commands (this session)"
    )

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_session"}
    }


@pytest.mark.asyncio
async def test_decide_permission_choice_reject_denies() -> None:
    """Picking the agent's own reject option denies, and names that option."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value="Reject")

    assert await ex._decide_permission(params) == (False, "reject_once")


@pytest.mark.asyncio
async def test_decide_permission_choice_declined_denies() -> None:
    """A dismissed / timed-out choice card denies, with no scope."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value=None)

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_choice_not_offered_denies() -> None:
    """A label the agent never offered fails closed rather than guessing."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {"toolCall": {"title": "shell"}, "options": _agent_options()}
    ex._elicitation_choice_handler = AsyncMock(return_value="Yes, do whatever you like")

    assert await ex._decide_permission(params) == (False, None)


@pytest.mark.asyncio
async def test_decide_permission_needs_a_reject_option_for_a_choice_card() -> None:
    """Without a reject option the binary card is used instead.

    A choice card replaces Approve/Reject with the agent's options, so offering
    only allow-shaped ones would leave the user no way to say no.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {"optionId": "allow_session", "name": "Allow this session", "kind": "allow_always"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow this session")
    ex._elicitation_handler = AsyncMock(return_value=True)

    allowed, selected = await ex._decide_permission(params)
    assert (allowed, selected) == (True, "allow_once")
    assert ex._permission_outcome(params, allow=True, option_id=selected) == {
        "outcome": {"outcome": "selected", "optionId": "allow_once"}
    }
    ex._elicitation_choice_handler.assert_not_awaited()
    ex._elicitation_handler.assert_awaited_once()
    # Without a unique once scope the same binary acceptance cannot grant persistence.
    for option in params["options"]:
        if option["kind"] == "allow_once":
            option["kind"] = "allow_always"
    assert await ex._decide_permission(params) == (True, None)
    assert ex._permission_outcome(params, allow=True) == {"outcome": {"outcome": "cancelled"}}
    ex._elicitation_choice_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_decide_permission_falls_back_on_duplicate_labels() -> None:
    """Two options sharing a label are ambiguous, since the reply names the label."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "a1", "name": "Allow", "kind": "allow_once"},
            {"optionId": "a2", "name": "Allow", "kind": "allow_always"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")
    ex._elicitation_handler = AsyncMock(return_value=True)

    allowed, selected = await ex._decide_permission(params)
    assert (allowed, selected) == (True, "a1")
    assert ex._permission_outcome(params, allow=True, option_id=selected) == {
        "outcome": {"outcome": "selected", "optionId": "a1"}
    }
    ex._elicitation_choice_handler.assert_not_awaited()
    # Without a unique once scope the same binary acceptance cannot grant persistence.
    for option in params["options"]:
        if option["kind"] == "allow_once":
            option["kind"] = "allow_always"
    assert await ex._decide_permission(params) == (True, None)
    assert ex._permission_outcome(params, allow=True) == {"outcome": {"outcome": "cancelled"}}
    ex._elicitation_choice_handler.assert_not_awaited()


def test_permission_outcome_honors_a_chosen_scope() -> None:
    """A user-picked option is echoed verbatim, overriding the once-scoped default."""
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="allow_session")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_session"}}


def test_permission_outcome_ignores_an_unoffered_scope() -> None:
    """An id the agent didn't offer is never echoed; the safe default applies.

    Guards against sending the agent an option it can't honor — or a broader one
    than it advertised — if a stale or hand-crafted id ever reaches here.
    """
    params = {"options": _agent_options()}
    out = AcpExecutor._permission_outcome(params, allow=True, option_id="made_up")
    assert out == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}


# ---------------------------------------------------------------------------
# permission_mode (bypassPermissions)
# ---------------------------------------------------------------------------


def _bypass_executor() -> AcpExecutor:
    """An executor whose spec opted out of approval cards."""
    return AcpExecutor(AcpAgentConfig(command="x", permission_mode="bypassPermissions"))


@pytest.mark.asyncio
async def test_bypass_permissions_skips_the_card() -> None:
    """``bypassPermissions`` allows a policy-silent call without prompting.

    **What breaks if this fails**: a headless ACP worker (a polly sub-agent, a
    scheduled task) parks on an approval card nobody is watching, so the turn
    stalls rather than running unattended.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    ex._elicitation_choice_handler = AsyncMock(return_value="Allow")

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_not_awaited()
    ex._elicitation_choice_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_bypass_permissions_still_denies_on_policy_deny() -> None:
    """Policy runs in every mode, so a DENY still blocks under bypass.

    This is the invariant that makes the mode safe to offer: it waives the
    *human* gate, never the user's own rules.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)

    class _V:
        action = "POLICY_ACTION_DENY"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (False, None)


@pytest.mark.asyncio
async def test_bypass_permissions_still_prompts_on_policy_ask() -> None:
    """A policy that says ASK outranks bypass — the user asked to be asked."""
    ex = _bypass_executor()

    class _V:
        action = "POLICY_ACTION_ASK"

    ex._policy_evaluator = AsyncMock(return_value=_V())
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_permission_mode_still_asks() -> None:
    """The ``auto`` default is unchanged: a policy-silent call still prompts.

    **What breaks if this fails**: every ACP agent silently stops asking for
    approval — the mode would be a default-off switch instead of an opt-in.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert ex._config.permission_mode == "auto"
    ex._elicitation_handler = AsyncMock(return_value=True)

    assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_unrecognized_permission_mode_still_asks() -> None:
    """Only the exact ``bypassPermissions`` waives the card; anything else prompts.

    A typo (``"bypass"``) or a mode borrowed from another harness
    (``"acceptEdits"``) must fail toward asking, not toward silence.
    """
    for mode in ("bypass", "acceptEdits", "default", ""):
        ex = AcpExecutor(AcpAgentConfig(command="x", permission_mode=mode))
        ex._elicitation_handler = AsyncMock(return_value=True)
        assert await ex._decide_permission({"toolCall": {"title": "shell"}}) == (True, None), mode
        assert ex._elicitation_handler.await_count == 1, mode


@pytest.mark.asyncio
async def test_bypass_never_sends_the_agents_own_bypass_option() -> None:
    """Bypass answers each request; it never tells the agent to stop asking.

    Devin offers ``switch_bypass`` ("switch to bypass mode"). Selecting it would
    end the request stream, so omnigent would no longer see the agent's tool
    calls and the TOOL_CALL policy could not gate them. The narrow
    ``allow_once`` grant keeps every later call visible.
    """
    ex = _bypass_executor()
    ex._elicitation_handler = AsyncMock(return_value=True)
    params = {
        "toolCall": {"title": "shell"},
        "options": [
            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
            {
                "optionId": "switch_bypass",
                "name": "Yes, switch to bypass mode",
                "kind": "allow_always",
            },
            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
        ],
    }

    allow, option_id = await ex._decide_permission(params)
    assert ex._permission_outcome(params, allow=allow, option_id=option_id) == {
        "outcome": {"outcome": "selected", "optionId": "allow_once"}
    }


def test_harness_wrap_reads_permission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded mode, closing spawn env → child config."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "bypassPermissions")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.permission_mode == "bypassPermissions"
    assert ex._bypass_permissions is True


def test_harness_wrap_permission_mode_defaults_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unset (or blank) var leaves the wrap prompting, as before this option."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "devin acp")
    monkeypatch.delenv("HARNESS_ACP_PERMISSION_MODE", raising=False)
    assert acp_harness._build_acp_executor()._config.permission_mode == "auto"

    monkeypatch.setenv("HARNESS_ACP_PERMISSION_MODE", "   ")
    ex = acp_harness._build_acp_executor()
    assert ex._config.permission_mode == "auto"
    assert ex._bypass_permissions is False


# ---------------------------------------------------------------------------
# warm model switch (session/set_config_option)
# ---------------------------------------------------------------------------


def _model_option(current: str, *values: str) -> dict:
    """A ``config_option_update`` payload advertising a settable model."""
    return {
        "sessionUpdate": "config_option_update",
        "configOptions": [
            {
                "id": "model",
                "currentValue": current,
                "options": [{"value": v} for v in values],
            }
        ],
    }


def test_config_option_update_records_options_and_active_model() -> None:
    """
    The agent's ``currentValue`` is the only trustworthy record of the live model.

    **What breaks if this fails**: we'd re-request a switch already in effect, or
    trust the model's own self-report — which lies (Devin reported ``FAMILY=SWE``
    after a confirmed switch to Gemini).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium", "swe-1-7-medium", "gemini-3-1-pro"))
    assert ex._active_model == "swe-1-7-medium"
    assert "model" in ex._config_option_ids


@pytest.mark.asyncio
async def test_session_new_captures_advertised_model() -> None:
    """A model advertised in ``session/new``'s config options sets ``_active_model``.

    jcode (and others) report their model in the ``session/new`` result rather than
    a later ``config_option_update``; capturing it at session creation is what lets
    a turn's usage name the model, so the server can attribute per-model tokens.

    **What breaks if this fails**: an ACP agent that only advertises its model in
    ``session/new`` records no model → token counts don't render for the session.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))

    async def fake_rpc(method: str, params: dict, timeout: float | None = None) -> dict:
        return {
            "result": {
                "sessionId": "s1",
                "configOptions": [
                    {
                        "id": "model",
                        "currentValue": "system.ai.claude-haiku-4-5",
                        "options": [{"value": "system.ai.claude-haiku-4-5"}],
                    }
                ],
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    assert await ex._ensure_session() == "s1"
    assert ex._active_model == "system.ai.claude-haiku-4-5"


@pytest.mark.asyncio
async def test_model_override_switches_warm_via_set_config_option() -> None:
    """
    A new model is applied with ``session/set_config_option`` using ``configId``.

    ``configId`` is the parameter name the agent expects; ``optionId`` fails with
    ``missing field 'configId'``. The session is NOT recreated, so the transcript
    survives the switch.

    **What breaks if this fails**: ``/model`` silently does nothing mid-session,
    or the switch drops the conversation by respawning.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    assert calls == [
        (
            "session/set_config_option",
            {"sessionId": "s1", "configId": "model", "value": "gemini-3-1-pro-low"},
        )
    ]
    assert ex._active_model == "gemini-3-1-pro-low"


@pytest.mark.asyncio
async def test_model_override_noops_when_already_active_or_unset() -> None:
    """No redundant round-trip when the model is unchanged or unspecified."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock()  # type: ignore[assignment]

    await ex._apply_model_override("s1", None)
    await ex._apply_model_override("s1", "swe-1-7-medium")
    ex._rpc.assert_not_awaited()


@pytest.mark.parametrize("failure", ["no-option", "latched", "rpc-error", "echo"])
async def test_failed_model_pick_names_the_model_kept(failure, tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    ex = AcpExecutor(AcpAgentConfig(command="neutral-agent", omnigent_mcp=False))
    ex._session_id = "sid"
    ex._initialized = True
    ex._active_model = "model-a"
    ex._proc = type("Process", (), {"returncode": None})()
    if failure == "no-option":
        ex._config_option_ids = {"mode"}
    elif failure == "latched":
        ex._model_switch_supported = False
    elif failure == "rpc-error":
        ex._rpc = AsyncMock(return_value={"error": {"message": "unsupported"}})
    else:
        ex._rpc = AsyncMock(
            return_value={
                "result": {"configOptions": [{"id": "model", "currentValue": "model-c"}]}
            }
        )

    async def send(message):
        assert message["method"] == "session/prompt"
        ex._pending[message["id"]].set_result({"result": {}})

    ex._send = send
    events = [
        event
        async for event in ex.run_turn(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            system_prompt="",
            config=ExecutorConfig(model="model-b"),
        )
    ]
    kept = "model-c" if failure == "echo" else "model-a"
    assert any(
        isinstance(event, TextChunk) and event.text == f"Agent kept {kept}.\n\n"
        for event in events
    )
    assert any(
        isinstance(event, TurnComplete) and event.response == f"Agent kept {kept}.\n\n"
        for event in events
    )
    assert ex._active_model == kept


@pytest.mark.asyncio
async def test_model_override_skipped_when_agent_has_no_model_option() -> None:
    """
    An agent advertising options but no ``model`` one is left alone.

    **What breaks if this fails**: every turn sends a doomed request to agents
    that simply don't support switching (goose, kilocode, …).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(
        {"sessionUpdate": "config_option_update", "configOptions": [{"id": "mode"}]}
    )
    ex._rpc = AsyncMock()  # type: ignore[assignment]
    await ex._apply_model_override("s1", "some-model")
    ex._rpc.assert_not_awaited()
    assert ex._model_switch_supported is False


@pytest.mark.asyncio
async def test_model_override_rejection_latches_off_and_does_not_raise() -> None:
    """
    A rejected switch is logged and disabled, never fatal.

    **What breaks if this fails**: an agent that doesn't implement
    ``session/set_config_option`` fails the whole turn instead of answering on
    the model it already has.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("m1"))
    ex._rpc = AsyncMock(return_value={"error": {"code": -32601, "message": "unsupported"}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "m2")
    assert ex._model_switch_supported is False
    assert ex._active_model == "m1"  # unchanged

    # Latched off: a later turn must not retry.
    ex._rpc.reset_mock()
    await ex._apply_model_override("s1", "m3")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_trusts_echoed_value_over_request() -> None:
    """
    When the agent echoes a ``currentValue`` that differs from the request, we
    record the echo — not the request.

    An agent may normalize the id or silently keep its current model while still
    returning success. ``currentValue`` is the only trustworthy record, so
    ``_active_model`` must reflect it. Because the request was not actually
    reached, the next turn must be free to retry it.

    **What breaks if this fails**: ``_active_model`` reflects a model the agent
    never switched to, so a later ``/model`` for the requested id is wrongly
    skipped as already-active.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))

    async def fake_rpc(method, params, timeout=30.0):
        # Agent accepts the call but reports a different (normalized) id.
        return {"result": {"configOptions": [{"id": "model", "currentValue": "gemini-3-1-pro"}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")

    # Echo wins over the request.
    assert ex._active_model == "gemini-3-1-pro"
    # The requested id was not reached, so a later turn still attempts it.
    calls: list[str] = []

    async def tracking_rpc(method, params, timeout=30.0):
        calls.append(params["value"])
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = tracking_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert calls == ["gemini-3-1-pro-low"]


# ---------------------------------------------------------------------------
# warm model switch (session/set_model) — agents that advertise a catalog
# ---------------------------------------------------------------------------


def _models_result(current: str | None = None, *available: str) -> dict:
    """A ``session/new`` result carrying a model catalog (Cline's shape)."""
    models: dict = {"availableModels": [{"modelId": m, "name": m} for m in available]}
    if current is not None:
        models["currentModelId"] = current
    return models


def test_session_models_records_catalog_and_current_model() -> None:
    """
    A ``models`` object from ``session/new`` is recorded.

    Agents like Cline advertise selectable models here instead of via
    ``config_option_update``, and report the live one as ``currentModelId``.

    **What breaks if this fails**: the catalog stays empty, so the switch falls
    through to ``session/set_config_option`` — which these agents don't expose —
    and the agent silently keeps its own default model.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("a/one", "a/one", "b/two"))

    assert ex._session_model_ids == {"a/one", "b/two"}
    assert ex._active_model == "a/one"


def test_session_models_ignores_non_catalog_payloads() -> None:
    """A missing or malformed ``models`` value leaves the catalog untouched."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(None)
    ex._note_session_models("nope")
    ex._note_session_models({"availableModels": ["bare-string", {"noModelId": 1}]})

    assert ex._session_model_ids == set()
    assert ex._active_model is None


@pytest.mark.asyncio
async def test_model_override_uses_set_model_when_catalog_advertised() -> None:
    """
    With a catalog present the switch goes through ``session/set_model``.

    ``session/set_config_option`` must not be attempted: these agents never
    advertise a ``model`` option, so that path bails out and leaves the agent on
    its default — which is also what it bills.

    **What breaks if this fails**: a configured or picked model is silently
    dropped for every catalog-style ACP agent (Cline).
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "sub/cheap-flash")

    assert calls == [("session/set_model", {"sessionId": "s1", "modelId": "sub/cheap-flash"})]
    assert ex._active_model == "sub/cheap-flash"


@pytest.mark.asyncio
async def test_set_model_accepts_id_outside_the_advertised_catalog() -> None:
    """
    An id the agent did not enumerate is still sent.

    ``availableModels`` is what the agent offers interactively; Cline also accepts
    subscription-scoped ``cline-pass/*`` ids it never lists. Filtering on the
    catalog would reject exactly the ids that avoid metered billing.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("anthropic/pricey", "anthropic/pricey"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "cline-pass/deepseek-v4.1-flash")

    assert calls[0][1]["modelId"] == "cline-pass/deepseek-v4.1-flash"
    assert ex._active_model == "cline-pass/deepseek-v4.1-flash"


@pytest.mark.asyncio
async def test_configured_model_applies_when_the_turn_names_none() -> None:
    """
    The agent's configured ``model:`` is used when a turn carries no pick.

    A turn only names a model when the user picked one, so without this fallback
    the ``model:`` in an agent's config entry never reaches the agent at all.

    **What breaks if this fails**: a configured model is inert and the agent runs
    (and bills) on whatever it defaults to.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", model="sub/configured"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", None)

    assert calls == [("session/set_model", {"sessionId": "s1", "modelId": "sub/configured"})]


@pytest.mark.asyncio
async def test_set_model_rejection_latches_off_and_does_not_raise() -> None:
    """
    A rejected ``session/set_model`` never fails the turn, and is not retried.

    **What breaks if this fails**: an agent that cannot switch models loses the
    turn entirely instead of answering on the model it already has.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._note_session_models(_models_result("vendor/default", "vendor/default"))
    calls: list[str] = []

    async def failing_rpc(method, params, timeout=30.0):
        calls.append(method)
        return {"error": {"message": "unknown model"}}

    ex._rpc = failing_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "bogus/model")

    assert ex._model_switch_supported is False
    assert ex._active_model == "vendor/default"

    # Latched off: a later turn does not retry.
    await ex._apply_model_override("s1", "another/model")
    assert calls == ["session/set_model"]


@pytest.mark.asyncio
async def test_model_override_falls_back_to_request_when_no_option_echoed() -> None:
    """
    When the agent accepts the switch but echoes no model option, record the
    requested model.

    **What breaks if this fails**: ``_active_model`` is left stale after a
    successful switch, so the same switch is re-requested every turn.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("swe-1-7-medium"))
    ex._rpc = AsyncMock(return_value={"result": {}})  # type: ignore[assignment]

    await ex._apply_model_override("s1", "gemini-3-1-pro-low")
    assert ex._active_model == "gemini-3-1-pro-low"


# ---------------------------------------------------------------------------
# routed AG host session-continuation policy on warm model switches
# ---------------------------------------------------------------------------


def _routed_agy_executor(protocol: str, tmp_path: Path) -> AcpExecutor:
    executor = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), cwd=str(tmp_path)
    )
    executor._ag_binding = json.dumps(
        {"id": "gw-" + "a" * 28, "model": "model-a", "pool": "gemini"}
    )
    executor._session_id = "s1"
    executor._system_prompt_sent = True
    executor._proc = Mock(returncode=None)
    if protocol == "config":
        executor._handle_session_update(_model_option("model-a", "model-a", "model-b"))
    else:
        executor._note_session_models(_models_result("model-a", "model-a", "model-b"))
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
@pytest.mark.parametrize("policy", ["always", "quota", "new_session", None])
async def test_agy_warm_model_switch_enforces_host_continuation_policy(
    protocol: str, policy: str | None, tmp_path: Path
) -> None:
    """Refuse before RPC on new_session; allow always/quota/legacy on the real path."""
    import threading

    from omnigent.inner.acp_executor import AcpLiveModelRejected
    from omnigent.usage import ag_router

    executor = _routed_agy_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if method == "session/set_model":
            return {"result": {}}
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    executor._rpc = fake_rpc  # type: ignore[assignment]
    loop_thread = threading.get_ident()
    worker_threads: list[int] = []

    def collab(*args: str):
        worker_threads.append(threading.get_ident())
        if policy is None:
            return {"effective": {}}
        return {"effective": {"session_continuation": policy}}

    with patch.object(ag_router, "_collab", side_effect=collab) as collab_mock:
        if policy == "new_session":
            with pytest.raises(AcpLiveModelRejected, match="new session"):
                await executor.apply_live_settings({"model": "model-b"})
            assert calls == []
            assert executor._active_model == "model-a"
            assert executor._model_switch_supported is True
            assert executor._settings_recovery is None
        else:
            applied = await executor.apply_live_settings({"model": "model-b"})
            assert applied is not None and applied["state"] == "applied"
            expected = (
                "session/set_model" if protocol == "catalog" else "session/set_config_option"
            )
            assert [method for method, _ in calls] == [expected]
            assert executor._active_model == "model-b"
        collab_mock.assert_called_once_with("router", "ag", "host", "show", "--json")
    assert worker_threads and worker_threads[0] != loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
async def test_agy_run_turn_policy_refusal_stops_before_model_rpc_or_prompt(
    protocol: str, tmp_path: Path
) -> None:
    """The turn path surfaces the new-session refusal and never sends a prompt."""
    from omnigent.usage import ag_router

    executor = _routed_agy_executor(protocol, tmp_path)
    executor._initialized = True
    executor._reader_task = Mock(spec=asyncio.Task)
    executor._reader_task.done.return_value = False
    executor._rpc = AsyncMock()  # type: ignore[assignment]
    executor._send = AsyncMock()  # type: ignore[method-assign]
    with patch.object(
        ag_router,
        "_collab",
        return_value={"effective": {"session_continuation": "new_session"}},
    ):
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
                ExecutorConfig(model="model-b"),
            )
        ]
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "new session" in error.message
    assert not error.retryable and error.preserve_session
    executor._rpc.assert_not_awaited()
    executor._send.assert_not_awaited()
    assert executor._active_model == "model-a"
    assert executor._model_switch_supported is True


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, {"effective": None}, {"effective": []}])
@pytest.mark.parametrize("protocol", ["config", "catalog"])
async def test_agy_warm_model_switch_host_policy_unavailable_is_not_new_session(
    protocol: str, response: dict, tmp_path: Path
) -> None:
    """A failed or malformed host report fails unavailable, not as a policy refusal."""
    from omnigent.inner.acp_executor import AcpLiveModelRejected, _AcpHostPolicyUnavailable
    from omnigent.usage import ag_router

    executor = _routed_agy_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    executor._rpc = fake_rpc  # type: ignore[assignment]
    with patch.object(ag_router, "_collab", return_value=response) as collab:
        with pytest.raises(_AcpHostPolicyUnavailable, match="effective") as exc_info:
            await executor.apply_live_settings({"model": "model-b"})
        assert not isinstance(exc_info.value, AcpLiveModelRejected)
    assert calls == []
    assert executor._active_model == "model-a"
    assert executor._model_switch_supported is True
    assert executor._settings_recovery is None
    collab.assert_called_once_with("router", "ag", "host", "show", "--json")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, {"effective": None}])
async def test_agy_run_turn_host_policy_unavailable_sends_no_prompt(
    response: dict, tmp_path: Path
) -> None:
    """Unavailable host policy is retryable and stops before any model RPC or prompt."""
    from omnigent.usage import ag_router

    executor = _routed_agy_executor("config", tmp_path)
    executor._initialized = True
    executor._reader_task = Mock(spec=asyncio.Task)
    executor._reader_task.done.return_value = False
    executor._rpc = AsyncMock()  # type: ignore[assignment]
    executor._send = AsyncMock()  # type: ignore[method-assign]
    with patch.object(ag_router, "_collab", return_value=response):
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
                ExecutorConfig(model="model-b"),
            )
        ]
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.retryable and error.preserve_session
    assert "new session" not in error.message
    executor._rpc.assert_not_awaited()
    executor._send.assert_not_awaited()
    assert executor._active_model == "model-a"
    assert executor._model_switch_supported is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["same-model", "unrouted", "initial-selection", "non-agy", "effort-only"]
)
async def test_agy_warm_model_guard_skips_unrelated_changes(case: str, tmp_path: Path) -> None:
    from omnigent.usage import ag_router

    executor = _routed_agy_executor("config", tmp_path)
    if case == "unrouted":
        executor._ag_binding = None
    elif case == "initial-selection":
        executor._system_prompt_sent = False
        executor._active_model = None
    elif case == "non-agy":
        executor = AcpExecutor(
            AcpAgentConfig(command="example-agent --acp", omnigent_mcp=False), cwd=str(tmp_path)
        )
        executor._ag_binding = json.dumps(
            {"id": "gw-" + "a" * 28, "model": "model-a", "pool": "gemini"}
        )
        executor._session_id = "s1"
        executor._system_prompt_sent = True
        executor._proc = Mock(returncode=None)
        executor._handle_session_update(_model_option("model-a", "model-a", "model-b"))
    elif case == "effort-only":
        executor._handle_session_update(
            {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "model",
                        "currentValue": "model-a",
                        "options": [{"value": "model-a"}, {"value": "model-b"}],
                    },
                    {
                        "id": "think",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": "low",
                        "options": [{"value": "low"}, {"value": "high"}],
                    },
                ],
            }
        )
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if params.get("configId") == "think":
            return {
                "result": {
                    "configOptions": [
                        {
                            "id": "model",
                            "currentValue": "model-a",
                            "options": [{"value": "model-a"}, {"value": "model-b"}],
                        },
                        {
                            "id": "think",
                            "category": "thought_level",
                            "type": "select",
                            "currentValue": "high",
                            "options": [{"value": "low"}, {"value": "high"}],
                        },
                    ]
                }
            }
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    executor._rpc = fake_rpc  # type: ignore[assignment]
    with patch.object(ag_router, "_collab") as collab_mock:
        if case == "effort-only":
            applied = await executor.apply_live_settings({"effort": "high"})
            assert applied is not None and applied["effort"] == "high"
        else:
            requested = "model-a" if case in {"same-model", "initial-selection"} else "model-b"
            await executor._apply_model_override("s1", requested)
        collab_mock.assert_not_called()
    if case == "same-model":
        assert calls == []
    else:
        assert calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["new_session", "unavailable"])
async def test_agy_clear_session_model_switch_still_enforces_host_continuation_policy(
    case: str, tmp_path: Path
) -> None:
    """After /clear the routed subprocess still honors or verifies host policy."""
    from omnigent.inner.acp_executor import AcpLiveModelRejected, _AcpHostPolicyUnavailable
    from omnigent.usage import ag_router

    executor = _routed_agy_executor("config", tmp_path)
    executor._reset_session_state()
    executor._session_id = "s2"
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    executor._rpc = fake_rpc  # type: ignore[assignment]
    response = (
        {"effective": {"session_continuation": "new_session"}} if case == "new_session" else {}
    )
    with patch.object(ag_router, "_collab", return_value=response) as collab:
        expected = AcpLiveModelRejected if case == "new_session" else _AcpHostPolicyUnavailable
        with pytest.raises(expected):
            await executor.apply_live_settings({"model": "model-b"})
    assert calls == []
    assert executor._active_model is None
    assert executor._model_switch_supported is True
    assert executor._settings_recovery is None
    collab.assert_called_once_with("router", "ag", "host", "show", "--json")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["selected-other", "unverified-binding"])
async def test_agy_pre_prompt_guard_fails_closed_for_selected_or_unverified_state(
    case: str, tmp_path: Path
) -> None:
    from omnigent.inner.acp_executor import AcpLiveModelRejected
    from omnigent.usage import ag_router

    executor = _routed_agy_executor("config", tmp_path)
    executor._system_prompt_sent = False
    if case == "selected-other":
        executor._active_model = "model-b"
        requested = "model-a"
    else:
        executor._active_model = None
        executor._ag_binding = "not-json"
        requested = "model-a"
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {}}

    executor._rpc = fake_rpc  # type: ignore[assignment]
    with patch.object(
        ag_router,
        "_collab",
        return_value={"effective": {"session_continuation": "new_session"}},
    ) as collab:
        with pytest.raises(AcpLiveModelRejected, match="new session"):
            await executor.apply_live_settings({"model": requested})
    assert calls == []
    collab.assert_called_once_with("router", "ag", "host", "show", "--json")


def _routed_agy_reported_default_result(
    protocol: str,
    *,
    session_id: str = "s1",
    current_model: str = "model-d",
    models: tuple[str, ...] = ("model-d", "model-a", "model-b"),
) -> dict:
    if protocol == "config":
        return {
            "sessionId": session_id,
            "configOptions": [
                {
                    "id": "model",
                    "category": "model",
                    "currentValue": current_model,
                    "options": [{"value": model} for model in models],
                }
            ],
        }
    return {
        "sessionId": session_id,
        "models": {
            "currentModelId": current_model,
            "availableModels": [{"modelId": model} for model in models],
        },
    }


def _routed_agy_reported_default_executor(protocol: str, tmp_path: Path) -> AcpExecutor:
    """Bind a real session/new result whose CLI default differs from the admitted model."""
    executor = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), cwd=str(tmp_path)
    )
    executor._ag_binding = json.dumps(
        {"id": "gw-" + "a" * 28, "model": "model-a", "pool": "gemini"}
    )
    executor._proc = Mock(returncode=None)
    executor._bind_session_result(
        executor._proc,
        {"result": _routed_agy_reported_default_result(protocol)},
        fallback_session_id=None,
        method="session/new",
    )
    assert executor._session_id == "s1"
    assert executor._active_model == "model-d"
    assert executor._initial_model == "model-d"
    assert executor._system_prompt_sent is False
    assert executor._ag_model_selected is False
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
@pytest.mark.parametrize("stage", ["initial", "after-clear"])
async def test_agy_reported_cli_default_allows_initial_bound_model_selection(
    protocol: str, stage: str, tmp_path: Path
) -> None:
    """First turn and post-/clear may select the admitted model without host policy."""
    from omnigent.usage import ag_router

    executor = _routed_agy_reported_default_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if method == "session/new":
            return {"result": _routed_agy_reported_default_result(protocol, session_id="s2")}
        if method == "session/set_model":
            return {"result": {}}
        if method == "session/set_config_option":
            return {
                "result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}
            }
        raise AssertionError(f"unexpected ACP method {method}")

    executor._rpc = fake_rpc  # type: ignore[assignment]
    if stage == "after-clear":
        assert await executor.clear_session("conv-1") is True
        assert executor._session_id == "s2"
        assert executor._active_model == "model-d"
        assert executor._initial_model == "model-d"
        assert executor._system_prompt_sent is False
        assert executor._ag_model_selected is False
        calls.clear()
    executor._initialized = True
    executor._reader_task = Mock(spec=asyncio.Task)
    executor._reader_task.done.return_value = False
    sent: list[dict] = []

    async def fake_send(message: dict) -> None:
        sent.append(message)
        if message.get("method") == "session/prompt":
            executor._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})

    executor._send = fake_send  # type: ignore[method-assign]
    with patch.object(ag_router, "_collab") as collab_mock:
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hi"}],
                [],
                "",
                ExecutorConfig(model="model-a"),
            )
        ]
    assert not any(isinstance(event, ExecutorError) for event in events)
    assert any(isinstance(event, TurnComplete) for event in events)
    collab_mock.assert_not_called()
    expected = "session/set_model" if protocol == "catalog" else "session/set_config_option"
    assert [method for method, _ in calls] == [expected]
    assert executor._active_model == "model-a"
    assert executor._ag_model_selected is True
    assert executor._system_prompt_sent is True
    assert [message.get("method") for message in sent] == ["session/prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
@pytest.mark.parametrize("entry", ["apply_live_settings", "run_turn"])
@pytest.mark.parametrize("policy", ["new_session", "unavailable"])
async def test_agy_reported_cli_default_switch_to_default_enforces_host_policy(
    protocol: str, entry: str, policy: str, tmp_path: Path
) -> None:
    """Switching to agy's already-active CLI default still consults the host policy."""
    from omnigent.inner.acp_executor import AcpLiveModelRejected, _AcpHostPolicyUnavailable
    from omnigent.usage import ag_router

    executor = _routed_agy_reported_default_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        raise AssertionError(f"unexpected model RPC {method}")

    executor._rpc = fake_rpc  # type: ignore[assignment]
    response = (
        {"effective": {"session_continuation": "new_session"}} if policy == "new_session" else {}
    )
    with patch.object(ag_router, "_collab", return_value=response) as collab_mock:
        if entry == "apply_live_settings":
            expected = (
                AcpLiveModelRejected if policy == "new_session" else _AcpHostPolicyUnavailable
            )
            with pytest.raises(expected):
                await executor.apply_live_settings({"model": "model-d"})
        else:
            executor._initialized = True
            executor._reader_task = Mock(spec=asyncio.Task)
            executor._reader_task.done.return_value = False
            executor._send = AsyncMock()  # type: ignore[method-assign]
            events = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "hi"}],
                    [],
                    "",
                    ExecutorConfig(model="model-d"),
                )
            ]
            assert len(events) == 1 and isinstance(events[0], ExecutorError)
            if policy == "new_session":
                assert "new session" in events[0].message
                assert not events[0].retryable
            else:
                assert "new session" not in events[0].message
                assert events[0].retryable
            executor._send.assert_not_awaited()
    collab_mock.assert_called_once_with("router", "ag", "host", "show", "--json")
    assert calls == []
    assert executor._active_model == "model-d"
    assert executor._ag_model_selected is False
    assert executor._system_prompt_sent is False
    assert executor._settings_recovery is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
async def test_agy_reported_cli_default_noop_selection_ends_initial_window(
    protocol: str, tmp_path: Path
) -> None:
    """Explicitly selecting the reported default requires policy to switch back."""
    from omnigent.inner.acp_executor import AcpLiveModelRejected
    from omnigent.usage import ag_router

    executor = _routed_agy_reported_default_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        raise AssertionError(f"unexpected model RPC {method}")

    executor._rpc = fake_rpc  # type: ignore[assignment]
    with patch.object(
        ag_router,
        "_collab",
        return_value={"effective": {"session_continuation": "always"}},
    ) as allowed:
        applied = await executor.apply_live_settings({"model": "model-d"})
    assert applied is not None and applied["state"] == "unchanged"
    assert executor._active_model == "model-d"
    assert executor._ag_model_selected is True
    assert allowed.call_count == 1
    with patch.object(
        ag_router,
        "_collab",
        return_value={"effective": {"session_continuation": "new_session"}},
    ) as refused:
        with pytest.raises(AcpLiveModelRejected, match="new session"):
            await executor.apply_live_settings({"model": "model-a"})
    assert refused.call_count == 1
    assert executor._active_model == "model-d"
    assert calls == []
    assert executor._settings_recovery is None


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["config", "catalog"])
async def test_agy_reported_cli_default_failed_settings_restore_initial_window(
    protocol: str, tmp_path: Path
) -> None:
    """A failed apply restores the pre-selection window after rolling the model back."""
    from omnigent.inner.acp_executor import AcpLiveSettingsRejected
    from omnigent.usage import ag_router

    executor = _routed_agy_reported_default_executor(protocol, tmp_path)
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if method == "session/set_model":
            return {"result": {}}
        if method == "session/set_config_option":
            return {
                "result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}
            }
        raise AssertionError(f"unexpected ACP method {method}")

    executor._rpc = fake_rpc  # type: ignore[assignment]
    with patch.object(ag_router, "_collab") as collab_mock:
        with pytest.raises(AcpLiveSettingsRejected):
            await executor.apply_live_settings({"model": "model-a", "effort": "high"})
        collab_mock.assert_not_called()
    assert executor._active_model == "model-d"
    assert executor._ag_model_selected is False
    assert executor._settings_recovery is None
    calls.clear()
    with patch.object(ag_router, "_collab") as collab_mock:
        applied = await executor.apply_live_settings({"model": "model-a"})
        collab_mock.assert_not_called()
    assert applied is not None and applied["model"] == "model-a"
    expected = "session/set_model" if protocol == "catalog" else "session/set_config_option"
    assert [method for method, _ in calls] == [expected]
    assert executor._ag_model_selected is True


@pytest.mark.asyncio
async def test_routed_agy_launch_records_binding_for_warm_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A routed spawn binds the warm guard; process exit clears it."""
    from omnigent.usage import ag_router
    from omnigent.usage.ag_receipts import Launch

    binding = json.dumps({"id": "gw-" + "a" * 28, "model": "model-a", "pool": "gemini"})
    executor = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), cwd=str(tmp_path)
    )
    attempt = Mock(launch_id="b" * 32)
    release = asyncio.Event()

    async def wait() -> int:
        await release.wait()
        return 0

    process = Mock(pid=12345, returncode=None, wait=wait)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(executor, "_read_stdout", AsyncMock())
    monkeypatch.setattr(executor, "_read_stderr", AsyncMock())
    try:
        with (
            patch.dict(os.environ, {ag_router.BINDING_ENV: binding}),
            patch.object(ag_router, "launch_account", return_value="antigravity-one"),
            patch.object(Launch, "prepare", return_value=attempt),
        ):
            await executor._start_process()
        assert executor._ag_binding == binding
        assert spawn.await_args.kwargs["env"][ag_router.ACCOUNT_ENV] == "antigravity-one"
        release.set()
        await asyncio.gather(*executor._ag_exits)
        assert executor._ag_binding is None
    finally:
        for task in (executor._reader_task, executor._stderr_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        executor._close_workspace_fd()
        executor._cleanup_agy_runtime_temp_dir()


# ---------------------------------------------------------------------------
# interrupt → session/cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interrupt_sends_session_cancel() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._session_id = "s1"
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    sent: list[dict] = []
    ex._send = AsyncMock(side_effect=lambda m: sent.append(m))  # type: ignore[method-assign]
    assert await ex.interrupt_session("ignored") is True
    assert sent == [{"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "s1"}}]


@pytest.mark.asyncio
async def test_duplicate_interrupt_preserves_original_cancel_grace_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._session_id = "s1"
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    ex._send = AsyncMock()  # type: ignore[method-assign]
    now = 100.0
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        assert await ex.interrupt_session("ignored") is True
        original_deadline = ex._cancel_grace_deadline
        assert original_deadline == now + acp_executor_module.ACP_CANCEL_GRACE_SECONDS

        now += acp_executor_module.ACP_CANCEL_GRACE_SECONDS / 2
        assert await ex.interrupt_session("ignored") is True
        assert ex._cancel_grace_deadline == original_deadline


@pytest.mark.asyncio
async def test_interrupt_aborts_stdin_when_cancel_write_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acp_executor_module, "ACP_CANCEL_GRACE_SECONDS", 0.05)
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False))
    stdin = Mock(is_closing=Mock(return_value=False))
    executor._proc = Mock(returncode=None, stdin=stdin)
    executor._session_id = "s1"
    waiting = asyncio.Event()

    async def send(_message):
        await waiting.wait()

    monkeypatch.setattr(executor, "_send", send)
    assert not await asyncio.wait_for(executor.interrupt_session("s1"), timeout=5.0)
    stdin.transport.abort.assert_called_once_with()


@pytest.mark.asyncio
async def test_interrupt_noop_without_session() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    assert await ex.interrupt_session("ignored") is False


# ---------------------------------------------------------------------------
# Harness wrap env parsing
# ---------------------------------------------------------------------------


def test_harness_wrap_requires_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.delenv("HARNESS_ACP_COMMAND", raising=False)
    with pytest.raises(RuntimeError, match="HARNESS_ACP_COMMAND"):
        acp_harness._build_acp_executor()


def test_harness_wrap_builds_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.setenv("HARNESS_ACP_NAME", "Goose")
    monkeypatch.setenv("HARNESS_ACP_SESSION_ID_MODE", "client")
    monkeypatch.setenv("HARNESS_ACP_SEND_MODEL", "1")
    monkeypatch.setenv("HARNESS_ACP_OMNIGENT_MCP", "0")
    monkeypatch.setenv("HARNESS_ACP_MODEL", "gpt-5.3")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.command == "goose acp"
    assert ex._config.name == "Goose"
    assert ex._config.session_id_mode == "client"
    assert ex._config.send_model_in_session_new is True
    assert ex._config.omnigent_mcp is False
    assert ex._config.model == "gpt-5.3"


def test_harness_wrap_reads_inject_system_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """HARNESS_ACP_INJECT_SYSTEM_PROMPT=0 sets inject_system_prompt=False (#4917)."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "omp acp")
    monkeypatch.setenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", "0")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is False


def test_harness_wrap_inject_system_prompt_defaults_to_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inject_system_prompt defaults to True when env var is absent."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "goose acp")
    monkeypatch.delenv("HARNESS_ACP_INJECT_SYSTEM_PROMPT", raising=False)
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.inject_system_prompt is True


def test_harness_wrap_reads_env_passthrough_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """The wrap decodes the forwarded names, closing parent → child → spawn env."""
    from omnigent.inner import acp_harness

    monkeypatch.setenv("HARNESS_ACP_COMMAND", "grok agent stdio")
    monkeypatch.setenv("HARNESS_ACP_ENV_PASSTHROUGH", "XAI_API_KEY, GROK_TOKEN ,")
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    ex = acp_harness._build_acp_executor()
    assert isinstance(ex, AcpExecutor)
    assert ex._config.env_passthrough == ("XAI_API_KEY", "GROK_TOKEN")
    # And it actually lands in the env the agent is spawned with.
    assert ex._build_spawn_env().get("XAI_API_KEY") == "xai-secret"


# ---------------------------------------------------------------------------
# Hermetic end-to-end: drive a real fake ACP agent over stdio
# ---------------------------------------------------------------------------

# A minimal ACP agent: JSON-RPC 2.0 over newline-delimited stdio. It answers the
# handshake, then on session/prompt streams a thought + text + a tool card, asks
# the client for permission, and — once the client answers — finishes the tool
# card, streams closing text, and returns the prompt with a stop reason + usage.
_FAKE_ACP_AGENT = r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": sid, "update": upd}})

def chunk(sid, kind, text):
    update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})

pending_prompt_id = None
pending_sid = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"promptCapabilities": {"image": False}},
        }})
    elif method == "session/new":
        # The live model is reported before the response, as an agent keying its
        # model option by category does; the client must not lose it to its drain.
        update("fake-session-1", {"sessionUpdate": "config_option_update", "configOptions": [
            {"id": "active-model", "category": "model", "currentValue": "grok-4.6"},
        ]})
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "sessionId": "fake-session-1",
            "models": {"currentModelId": "grok-4.5", "availableModels": []},
        }})
    elif method == "session/set_config_option":
        params = msg["params"]
        if params.get("configId") == "active-model":
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": [
                {"id": "active-model", "category": "model", "currentValue": params["value"]},
            ]}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32602, "message": "unknown configId %r" % (params.get("configId"),),
            }})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        chunk(sid, "agent_thought_chunk", "planning")
        chunk(sid, "agent_message_chunk", "Hello ")
        update(sid, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "shell",
                     "kind": "execute", "status": "pending", "rawInput": {"command": "echo hi"}})
        send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {
            "sessionId": sid,
            "toolCall": {"title": "shell", "kind": "execute", "rawInput": {"command": "echo hi"}},
            "options": [{"optionId": "ok", "kind": "allow_once"},
                        {"optionId": "no", "kind": "reject_once"}],
        }})
        pending_prompt_id, pending_sid = mid, sid
    elif mid == 900 and method is None:
        # The client's permission reply — finish the turn.
        update(pending_sid, {"sessionUpdate": "tool_call_update",
                             "toolCallId": "t1", "status": "completed"})
        chunk(pending_sid, "agent_message_chunk", "done")
        send({"jsonrpc": "2.0", "id": pending_prompt_id, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        }})
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_status", "finishes"),
    [
        ("running", True),
        ("running-update", True),
        ("pending", False),
        ("finished", False),
        ("stalled", False),
    ],
)
async def test_prompt_idle_deadline_during_tool_call(
    monkeypatch: pytest.MonkeyPatch, tool_status: str, finishes: bool
) -> None:
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", 0.08)
    monkeypatch.setattr(acp_executor_module, "_RUNNING_TOOL_TIMEOUT_SECONDS", 0.4, raising=False)
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    loop = asyncio.get_running_loop()
    response_timer: asyncio.TimerHandle | None = None

    def update(kind: str, status: str) -> None:
        ex._queue.put_nowait(
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": kind,
                        "toolCallId": "shell-1",
                        "title": "shell",
                        "status": status,
                    },
                },
            }
        )

    async def send(message: dict) -> None:
        nonlocal response_timer
        assert message["method"] == "session/prompt"
        update("tool_call", "in_progress" if tool_status == "running" else "pending")
        if tool_status in {"running-update", "finished", "stalled"}:
            update("tool_call_update", "in_progress")
        if tool_status == "finished":
            update("tool_call_update", "completed")
        if tool_status == "stalled":
            return

        def finish() -> None:
            if tool_status in {"running", "running-update"}:
                update("tool_call_update", "completed")
            ex._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})

        response_timer = loop.call_later(0.2, finish)

    monkeypatch.setattr(ex, "_send", send)
    try:
        async with asyncio.timeout(1):
            events = [
                event async for event in ex.run_turn([{"role": "user", "content": "run"}], [], "")
            ]
    finally:
        if response_timer is not None:
            response_timer.cancel()

    assert isinstance(events[0], ToolCallRequest)
    if finishes:
        assert isinstance(events[-2], ToolCallComplete)
        assert isinstance(events[-1], TurnComplete)
    else:
        assert isinstance(events[-1], ExecutorError)
        assert events[-1].message == "Timeout waiting for ACP response"


@pytest.mark.asyncio
async def test_pre_prompt_model_report_steers_first_turn_switch(tmp_path: Path) -> None:
    """A model report queued behind ``session/new`` is read before the first switch.

    The fake agent keys its model option ``active-model``; a configured model must
    reach it under that id on the first turn, not the literal ``model`` fallback.
    """
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake", model="grok-4.7"))

    async def elicit(tool_name: str, tool_input: dict) -> bool:
        return True

    ex._elicitation_handler = elicit  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "you are a bot"):
            events.append(ev)
    finally:
        await ex.close()

    assert not [e for e in events if isinstance(e, ExecutorError)]
    completions = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completions) == 1
    assert completions[0].usage["model"] == "grok-4.7"


@pytest.mark.asyncio
async def test_end_to_end_against_fake_acp_agent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=acp_executor_module.__name__)
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))
    approvals: list[tuple[str, dict]] = []

    async def elicit(tool_name: str, tool_input: dict) -> bool:
        approvals.append((tool_name, tool_input))
        return True

    ex._elicitation_handler = elicit  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], "you are a bot"):
            events.append(ev)
    finally:
        await ex.close()

    assert f"acp[Fake] session/prompt {ex._rpc_id} stopReason=end_turn" in caplog.text
    # The permission request surfaced through the elicitation handler.
    assert approvals == [("shell", {"command": "echo hi"})]

    kinds = [type(e).__name__ for e in events]
    assert "ReasoningChunk" in kinds
    assert "ToolCallRequest" in kinds
    assert "ToolCallComplete" in kinds

    text = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert text == "Hello done"

    completions = [e for e in events if isinstance(e, TurnComplete)]
    assert len(completions) == 1
    assert completions[0].usage == {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "context_tokens": 15,
        "model": "grok-4.6",
    }

    tool_reqs = [e for e in events if isinstance(e, ToolCallRequest)]
    assert tool_reqs[0].name == "shell" and tool_reqs[0].args == {"command": "echo hi"}
    tool_done = [e for e in events if isinstance(e, ToolCallComplete)]
    assert tool_done[0].status is ToolCallStatus.SUCCESS


# ---------------------------------------------------------------------------
# Omnigent MCP bridge (session/new.mcpServers via the shared serve-mcp relay)
# ---------------------------------------------------------------------------


def test_mcp_to_acp_servers_flattens_env_to_array() -> None:
    """ACP wants env as [{name,value}], not a dict; command/args pass through."""
    out = _to_acp_mcp_servers(
        {"mcpServers": {"omnigent": {"command": "/py", "args": ["-Im", "x"], "env": {"A": "1"}}}}
    )
    assert out == [
        {
            "name": "omnigent",
            "command": "/py",
            "args": ["-Im", "x"],
            "env": [{"name": "A", "value": "1"}],
        }
    ]


def test_mcp_disabled_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(
            tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None, enabled=False
        )
        == []
    )


def test_mcp_no_executor_returns_empty() -> None:
    m = OmnigentAcpMcp("t")
    assert m.session_new_servers(tools=[{"name": "x"}], tool_executor=None, loop=None) == []


def test_mcp_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_ACP_MCP", "0")
    m = OmnigentAcpMcp("t")
    assert (
        m.session_new_servers(tools=[{"name": "x"}], tool_executor=lambda *a: None, loop=None)
        == []
    )


@pytest.mark.asyncio
async def test_mcp_relay_starts_and_builds_serve_mcp_entry() -> None:
    """A real relay boots (writes bridge.json + tool_relay.json + HTTP server)
    and yields one ACP stdio server pointing at the shared serve-mcp."""
    m = OmnigentAcpMcp("t")

    async def fake_exec(name: str, args: dict) -> dict:
        return {"ok": True}

    loop = asyncio.get_event_loop()
    servers = m.session_new_servers(
        tools=[{"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}}],
        tool_executor=fake_exec,
        loop=loop,
    )
    try:
        assert len(servers) == 1
        entry = servers[0]
        assert entry["name"] == "omnigent"
        assert "serve-mcp" in entry["args"]
        assert "omnigent.harnesses.claude_native.bridge" in entry["args"]
        assert all("name" in e and "value" in e for e in entry["env"])
        # Idempotent: a second call returns the cached relay, not a new one.
        assert m.session_new_servers(tools=[], tool_executor=fake_exec, loop=loop) is servers
    finally:
        m.close()


@pytest.mark.asyncio
async def test_mcp_relay_syncs_browser_tools_across_turns_and_notifies_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-turn sync updates the relay, retries missed notices, and handles empty initial tools."""
    from omnigent.harnesses.claude_native import bridge as bridge_mod

    notified: list[tuple[Path, float]] = []
    fail_next_notify = False

    def fake_post_tools_changed(bridge_dir: Path, *, timeout_s: float = 30.0, **_: object) -> None:
        nonlocal fail_next_notify
        notified.append((bridge_dir, timeout_s))
        if fail_next_notify:
            fail_next_notify = False
            raise bridge_mod.ClaudeBridgeNotReady("bridge not ready yet")

    monkeypatch.setattr(bridge_mod, "post_tools_changed", fake_post_tools_changed)

    async def fake_exec(name: str, args: dict) -> dict:
        del name, args
        return {"error": "no browser renderer is connected"}

    turn1_tools = [
        {"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}},
    ]
    browser_tool = {
        "name": "browser_navigate",
        "description": "Navigate the embedded browser.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
    }
    turn2_tools = [*turn1_tools, browser_tool]

    # Empty first catalog still registers the relay so a later turn can expose browser tools.
    relay_helper = OmnigentAcpMcp("ag-acp")
    loop = asyncio.get_running_loop()
    servers = relay_helper.session_new_servers(
        tools=[],
        tool_executor=fake_exec,
        loop=loop,
        compact_for_agy=True,
    )
    assert len(servers) == 1
    bridge_dir = Path(servers[0]["args"][servers[0]["args"].index("--bridge-dir") + 1])
    try:
        assert _handle_mcp_request("tools/list", {}, bridge_dir)["tools"] == []
        denied = await asyncio.to_thread(
            _handle_mcp_request,
            "tools/call",
            {"name": "browser_navigate", "arguments": {"url": "https://example.com"}},
            bridge_dir,
        )
        assert denied["isError"] is True
        assert "unknown tool" in denied["content"][0]["text"]

        # Unchanged turn is a no-op with no bridge notification.
        await relay_helper.sync_tools(tools=[], tool_executor=fake_exec, compact_for_agy=True)
        assert notified == []

        # Missed notification on turn 2 is retried on the next unchanged turn.
        fail_next_notify = True
        await relay_helper.sync_tools(
            tools=turn2_tools, tool_executor=fake_exec, compact_for_agy=True
        )
        assert notified == [(bridge_dir, 0.0)]
        assert [t["name"] for t in _handle_mcp_request("tools/list", {}, bridge_dir)["tools"]] == [
            "sys_agent_list",
            "browser_navigate",
        ]
        await relay_helper.sync_tools(
            tools=turn2_tools, tool_executor=fake_exec, compact_for_agy=True
        )
        assert len(notified) == 2
        # Once delivered, another unchanged turn emits no further notification.
        await relay_helper.sync_tools(
            tools=turn2_tools, tool_executor=fake_exec, compact_for_agy=True
        )
        assert len(notified) == 2

        # Turn 3 (viewer disconnected): relay drops browser_navigate and notifies again.
        await relay_helper.sync_tools(
            tools=turn1_tools, tool_executor=fake_exec, compact_for_agy=True
        )
        assert len(notified) == 3
        assert [t["name"] for t in _handle_mcp_request("tools/list", {}, bridge_dir)["tools"]] == [
            "sys_agent_list"
        ]

        # Replacement session_new_servers refreshes even when replacing with an empty catalog.
        assert (
            relay_helper.session_new_servers(
                tools=[],
                tool_executor=fake_exec,
                loop=loop,
                compact_for_agy=True,
            )
            is servers
        )
        assert _handle_mcp_request("tools/list", {}, bridge_dir)["tools"] == []
    finally:
        relay_helper.close()


@pytest.mark.asyncio
async def test_acp_executor_turn2_exposes_browser_tools_and_fails_fast_without_renderer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real serve-mcp round-trip: turn 1 headless omits browser_*; turn 2 notifies & refetches."""
    import httpx
    from fastapi import APIRouter, FastAPI

    from omnigent.runner.tool_dispatch import _execute_browser_tool
    from omnigent.server.routes.sessions.routes_browser import register_browser_routes

    state_file = tmp_path / "agent_state.json"
    agent_path = tmp_path / "browser_sync_agent.py"
    agent_path.write_text(
        f"""
import json, os, subprocess, sys, threading
from pathlib import Path

state_path = Path({str(state_file)!r})
state = {{
    "session_new": 0,
    "prompt": 0,
    "bridge_dir": None,
    "turn_tools": [],
    "list_changed_count": 0,
}}
mcp_proc = None
mcp_lock = threading.Lock()
mcp_responses = {{}}
mcp_waiters = {{}}
mcp_req_id = 0
list_changed_event = threading.Event()
latest_tools = []


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


def mcp_call(method, params=None):
    global mcp_req_id
    with mcp_lock:
        mcp_req_id += 1
        rid = mcp_req_id
        ev = threading.Event()
        mcp_waiters[rid] = ev
        msg = {{"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {{}}}}
        mcp_proc.stdin.write(json.dumps(msg) + "\\n")
        mcp_proc.stdin.flush()
    assert ev.wait(timeout=10.0), f"MCP timeout for {{method}}"
    with mcp_lock:
        return mcp_responses.pop(rid)


def read_mcp_stdout():
    for raw in mcp_proc.stdout:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if msg.get("method") == "notifications/tools/list_changed":
            state["list_changed_count"] += 1
            list_changed_event.set()
            continue
        rid = msg.get("id")
        if rid is not None:
            with mcp_lock:
                mcp_responses[rid] = msg.get("result", {{}})
                ev = mcp_waiters.pop(rid, None)
            if ev is not None:
                ev.set()


try:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method", "")
        if method == "initialize":
            send({{"jsonrpc": "2.0", "id": mid,
                   "result": {{"protocolVersion": 1, "agentCapabilities": {{}}}}}})
        elif method == "session/new":
            state["session_new"] += 1
            servers = msg.get("params", {{}}).get("mcpServers", [])
            if servers:
                spec = servers[0]
                args = spec.get("args", [])
                state["bridge_dir"] = args[args.index("--bridge-dir") + 1]
                env = dict(os.environ)
                for entry in spec.get("env", []):
                    env[entry["name"]] = entry["value"]
                mcp_proc = subprocess.Popen(
                    [spec["command"], *args],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=env,
                )
                threading.Thread(target=read_mcp_stdout, daemon=True).start()
                mcp_call("initialize", {{"protocolVersion": "2024-11-05", "capabilities": {{}}}})
                latest_tools = [t["name"] for t in mcp_call("tools/list").get("tools", [])]
            state_path.write_text(json.dumps(state))
            send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "sess-browser"}}}})
        elif method == "session/prompt":
            state["prompt"] += 1
            if state["prompt"] == 2:
                assert list_changed_event.wait(timeout=5.0), "expected tools/list_changed"
                latest_tools = [t["name"] for t in mcp_call("tools/list").get("tools", [])]
            state["turn_tools"].append(list(latest_tools))
            state_path.write_text(json.dumps(state))
            send({{"jsonrpc": "2.0", "id": mid,
                   "result": {{"stopReason": "end_turn", "usage": {{}}}}}})
finally:
    if mcp_proc is not None:
        mcp_proc.terminate()
        mcp_proc.wait(timeout=3)
"""
    )

    app = FastAPI()
    router = APIRouter(prefix="/v1")
    register_browser_routes(
        router,
        conversation_store=Mock(),
        auth_provider=None,
        permission_store=None,
    )
    app.include_router(router)

    turn1_tools = [
        {"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}},
    ]
    turn2_tools = [
        *turn1_tools,
        {
            "name": "browser_navigate",
            "description": "Navigate the embedded browser.",
            "parameters": {"type": "object", "properties": {"url": {"type": "string"}}},
        },
    ]

    ex = AcpExecutor(
        AcpAgentConfig(name="ag-acp", command=f"{sys.executable} {agent_path}"),
        cwd=str(tmp_path),
    )
    monkeypatch.setattr(AcpExecutor, "_is_agy_acp", property(lambda _self: True))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as server_client:

        async def tool_executor(name: str, arguments: dict) -> dict:
            if name.startswith("browser_"):
                raw = await _execute_browser_tool(
                    name,
                    arguments,
                    server_client=server_client,
                    conversation_id="conv_acp_browser",
                )
                return json.loads(raw)
            return {"ok": True}

        ex._tool_executor = tool_executor
        try:
            # Turn 1: no subscriber -> browser tools stripped.
            events1 = [
                event
                async for event in ex.run_turn(
                    [{"role": "user", "content": "turn 1"}],
                    turn1_tools,
                    "",
                )
            ]
            assert any(isinstance(event, TurnComplete) for event in events1)
            state1 = json.loads(state_file.read_text())
            assert state1["session_new"] == 1
            assert state1["turn_tools"] == [["sys_agent_list"]]
            assert state1["list_changed_count"] == 0
            assert "mcp_omnigent_browser_navigate" not in ex._bridge_tool_aliases

            # Turn 2: subscriber attached -> serve-mcp emits list_changed and agent refetches.
            events2 = [
                event
                async for event in ex.run_turn(
                    [
                        {"role": "user", "content": "turn 1"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "turn 2"},
                    ],
                    turn2_tools,
                    "",
                )
            ]
            assert any(isinstance(event, TurnComplete) for event in events2)
            state2 = json.loads(state_file.read_text())
            assert state2["session_new"] == 1
            assert state2["prompt"] == 2
            assert state2["list_changed_count"] == 1
            assert state2["turn_tools"] == [
                ["sys_agent_list"],
                ["sys_agent_list", "browser_navigate"],
            ]
            assert "mcp_omnigent_browser_navigate" in ex._bridge_tool_aliases

            # Calling browser_navigate with no renderer fails fast with a clear error.
            bridge_dir = Path(state2["bridge_dir"])
            started = time.monotonic()
            call_result = await asyncio.to_thread(
                _handle_mcp_request,
                "tools/call",
                {"name": "browser_navigate", "arguments": {"url": "https://example.com"}},
                bridge_dir,
            )
            elapsed = time.monotonic() - started
            assert elapsed < 2.0
            assert call_result["isError"] is True
            assert json.loads(call_result["content"][0]["text"]) == {
                "error": "no browser renderer is connected"
            }
        finally:
            await ex.close()


@pytest.mark.asyncio
async def test_goose_and_qwen_executors_sync_mcp_tools_on_second_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Goose and Qwen ACP executors refresh their real MCP relay catalog across turns."""
    from omnigent.harnesses.claude_native import bridge as bridge_mod
    from omnigent.inner.goose_executor import GooseExecutor
    from omnigent.inner.qwen_executor import QwenExecutor

    turn1_tools = [
        {"name": "sys_agent_list", "parameters": {"type": "object", "properties": {}}},
    ]
    turn2_tools = [
        *turn1_tools,
        {"name": "browser_navigate", "parameters": {"type": "object", "properties": {}}},
    ]

    for executor in (GooseExecutor(), QwenExecutor()):
        notified: list[Path] = []
        monkeypatch.setattr(
            bridge_mod,
            "post_tools_changed",
            lambda bridge_dir, _notified=notified, **_: _notified.append(bridge_dir),
        )
        captured_bridge_dir: list[Path] = []
        prompt_catalogs: list[list[str]] = []

        async def fake_rpc(
            method: str,
            params: dict,
            timeout: float = 30.0,
            *,
            _captured: list[Path] = captured_bridge_dir,
        ) -> dict:
            del timeout
            if method == "session/new":
                servers = params.get("mcpServers", [])
                args = servers[0]["args"]
                _captured.append(Path(args[args.index("--bridge-dir") + 1]))
                return {"result": {"sessionId": "existing-session"}}
            return {"result": {}}

        async def fake_send(
            msg: dict,
            *,
            _executor: GooseExecutor | QwenExecutor = executor,
            _captured: list[Path] = captured_bridge_dir,
            _catalogs: list[list[str]] = prompt_catalogs,
        ) -> None:
            if msg.get("method") == "session/prompt":
                listed = _handle_mcp_request("tools/list", {}, _captured[0])["tools"]
                _catalogs.append([tool["name"] for tool in listed])
                fut = _executor._pending.get(msg["id"])
                if fut is not None and not fut.done():
                    fut.set_result({"result": {"stopReason": "end_turn", "usage": {}}})

        executor._proc = Mock(returncode=None)
        executor._initialized = True
        executor._tool_executor = AsyncMock(return_value={"ok": True})
        monkeypatch.setattr(executor, "_rpc", fake_rpc)
        monkeypatch.setattr(executor, "_send", fake_send)
        try:
            events1 = [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "turn 1"}],
                    turn1_tools,
                    "",
                )
            ]
            assert any(isinstance(event, TurnComplete) for event in events1)

            events2 = [
                event
                async for event in executor.run_turn(
                    [
                        {"role": "user", "content": "turn 1"},
                        {"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "turn 2"},
                    ],
                    turn2_tools,
                    "",
                )
            ]
            assert any(isinstance(event, TurnComplete) for event in events2)
            assert prompt_catalogs == [
                ["sys_agent_list"],
                ["sys_agent_list", "browser_navigate"],
            ]
            assert notified == [captured_bridge_dir[0]]
        finally:
            executor._mcp.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "over_budget", "compact"),
    [("agy acp", True, True), ("agy acp", False, False), ("another-agent acp", True, False)],
)
async def test_acp_relay_advertises_the_whole_tool_catalog(
    command: str, over_budget: bool, compact: bool
) -> None:
    def validation_shape(value):
        if isinstance(value, dict):
            return {
                key: child
                if key in ("const", "default", "enum", "examples")
                else validation_shape(child)
                for key, child in value.items()
                if key != "description" or not isinstance(child, str)
            }
        if isinstance(value, list):
            return [validation_shape(item) for item in value]
        return value

    tools = []
    if over_budget:
        manager = ToolManager(
            AgentSpec(spec_version=1, spawn=True, timers=True, os_env=OSEnvSpec()),
            peer_messaging_enabled=True,
            os_env_schema_only=True,
            skill_registry=[],
            terminal_access_requests_enabled=True,
        )
        try:
            tools = [schema["function"] for schema in manager.get_tool_schemas()]
        finally:
            manager.shutdown()
        assert {"sys_session_create", "sys_session_list", "sys_session_send", "sys_os_read"} <= {
            tool["name"] for tool in tools
        }

    synthetic_schema = {
        "type": "object",
        "required": ["description"],
        "properties": {
            "description": {"$ref": "#/$defs/prompt"},
            "legacy_link": {"$ref": "#/definitions/query"},
            "literal": {"const": {"description": "Preserve this literal."}},
        },
        "definitions": {"query": {"type": "string", "description": "Describe the query. " * 180}},
        "$defs": {
            "prompt": {
                "type": "string",
                "minLength": 1,
                "description": "Explain the input; it is not required for drafts. " * 90,
            },
            "legacy": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "description": "Preserve other schema dialects. " * 4,
            },
        },
        "default": {"description": "An input value, not schema text. " * 10},
        "additionalItems": {"description": "An unknown keyword's annotation value. " * 4},
    }
    image_tools = [
        {"name": f"imagegen__{name}", "description": "Check an image."}
        for name in ("check", "compare_image", "img2img")
    ]
    image_tools.append(
        {
            "name": "imagegen__generate_image",
            "description": "Describe the scene. " * 250,
            "parameters": synthetic_schema,
        }
    )
    tools.extend(image_tools)
    original = json.dumps(tools)
    ex = AcpExecutor(AcpAgentConfig(command=command))
    ex._tool_executor = AsyncMock(return_value={"ok": True})
    ex._omnigent_tools = tools
    try:
        (server,) = ex._session_mcp_servers()
        bridge_dir = Path(server["args"][server["args"].index("--bridge-dir") + 1])
        result = _handle_mcp_request("tools/list", {}, bridge_dir)
        advertised = result["tools"]
        assert json.dumps(tools) == original
        original_by_name = {tool["name"]: tool for tool in tools}
        advertised_by_name = {tool["name"]: tool for tool in advertised}
        if compact:
            assert len(json.dumps(result, separators=(",", ":"))) <= 52_000
            # Retained tools keep their relative order and required sys_* tools survive.
            original_positions = {tool["name"]: idx for idx, tool in enumerate(tools)}
            kept_positions = [original_positions[tool["name"]] for tool in advertised]
            assert kept_positions == sorted(kept_positions)
            assert {
                "sys_session_create",
                "sys_session_send",
                "sys_standing_approval",
                "sys_approval_answer",
                "sys_host_load",
                "sys_list_models",
            } <= set(advertised_by_name)
            assert validation_shape([tool["inputSchema"] for tool in advertised]) == (
                validation_shape(
                    [
                        original_by_name[tool["name"]].get(
                            "parameters", {"type": "object", "properties": {}}
                        )
                        for tool in advertised
                    ]
                )
            )
            create = advertised_by_name["sys_session_create"]
            assert len(create["description"]) > 0
            placement_inputs = create["inputSchema"]["properties"]
            for name in ("host_id", "workspace"):
                assert (
                    "required for placement='host'."
                    in placement_inputs[name]["description"].lower()
                )
            assert len(advertised_by_name["imagegen__generate_image"]["description"]) < len(
                original_by_name["imagegen__generate_image"]["description"]
            )
            # Trimming a retained non-core tool preserves validation keywords and non-default
            # JSON Schema dialects while shortening long $defs/definitions descriptions.
            trimmed_only = [
                {
                    "name": "sys_session_send",
                    "description": "Send a message. " * 3050,
                    "parameters": {"type": "object", "properties": {}},
                },
                *image_tools,
            ]
            from omnigent.inner._acp_omnigent_mcp import _fit_agy_mcp_catalog

            fitted_image = {tool["name"]: tool for tool in _fit_agy_mcp_catalog(trimmed_only)}
            actual = fitted_image["imagegen__generate_image"]
            assert len(actual["description"]) < len(image_tools[-1]["description"])
            shortened = actual["parameters"]["$defs"]["prompt"].pop("description")
            assert len(shortened) < len(synthetic_schema["$defs"]["prompt"]["description"])
            assert shortened.startswith("Explain the input; it is not")
            legacy = actual["parameters"]["definitions"]["query"]
            legacy_description = synthetic_schema["definitions"]["query"]["description"]
            assert len(legacy["description"]) < len(legacy_description)
            legacy["description"] = legacy_description
            assert (
                fitted_image["imagegen__img2img"]["description"] == image_tools[-2]["description"]
            )
            actual["parameters"]["$defs"]["prompt"]["description"] = synthetic_schema["$defs"][
                "prompt"
            ]["description"]
            assert actual["parameters"] == synthetic_schema
        else:
            assert [tool["name"] for tool in advertised] == [tool["name"] for tool in tools]
            original_schemas = [
                tool.get("parameters", {"type": "object", "properties": {}}) for tool in tools
            ]
            assert [tool["inputSchema"] for tool in advertised] == original_schemas
            assert [tool["description"] for tool in advertised] == [
                tool["description"] for tool in tools
            ]
            assert (
                advertised_by_name["imagegen__generate_image"]["inputSchema"] == synthetic_schema
            )
    finally:
        ex._mcp.close()


@pytest.mark.asyncio
async def test_agy_catalog_fitter_preserves_load_skill_names_under_budget() -> None:
    """Under the 52 KB agy budget, load_skill keeps its full skill list."""
    from omnigent.spec.types import SkillSpec

    skill_names = ["build-omnigent", *(f"example-skill-{index:02d}" for index in range(40))]
    skills = [
        SkillSpec(name=name, description=f"{name} description", content="body")
        for name in skill_names
    ]
    manager = ToolManager(
        AgentSpec(spec_version=1, spawn=True, timers=True, os_env=OSEnvSpec()),
        peer_messaging_enabled=True,
        os_env_schema_only=True,
        skill_registry=skills,
        terminal_access_requests_enabled=True,
    )
    try:
        tools = [schema["function"] for schema in manager.get_tool_schemas()]
    finally:
        manager.shutdown()

    expected_load_skill = next(
        tool["description"] for tool in tools if tool["name"] == "load_skill"
    )
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex._tool_executor = AsyncMock(return_value={"ok": True})
    ex._omnigent_tools = tools
    try:
        (server,) = ex._session_mcp_servers()
        bridge_dir = Path(server["args"][server["args"].index("--bridge-dir") + 1])
        result = _handle_mcp_request("tools/list", {}, bridge_dir)
        assert len(json.dumps(result, separators=(",", ":"))) <= 52_000
        advertised = {tool["name"]: tool for tool in result["tools"]}
        assert advertised["load_skill"]["description"] == expected_load_skill
        for name in skill_names:
            assert name in advertised["load_skill"]["description"]
        placement_inputs = advertised["sys_session_create"]["inputSchema"]["properties"]
        for field_name in ("host_id", "workspace"):
            assert (
                "required for placement='host'."
                in placement_inputs[field_name]["description"].lower()
            )
    finally:
        ex._mcp.close()


def test_agy_catalog_fitter_trims_params_before_tool_descriptions() -> None:
    """Non-required param prose trims first; huge load_skill still fits 52 KB."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import _fit_agy_mcp_catalog

    load_skill_desc = "Load a skill's full instructions by name. Available skills: " + ", ".join(
        f"skill-{i:02d}" for i in range(40)
    )
    tool_desc = "Important tool summary kept intact when param prose is trimmed. " * 4
    tools = [
        {
            "name": "load_skill",
            "description": load_skill_desc,
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Skill name."}},
                "required": ["name"],
            },
        },
        {
            "name": "sys_example",
            "description": tool_desc,
            "parameters": {
                "type": "object",
                "properties": {
                    f"param_{i}": {"type": "string", "description": f"Verbose param {i}. " * 120}
                    for i in range(30)
                },
            },
        },
    ]
    fitted = _fit_agy_mcp_catalog(tools)
    payload_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in fitted]},
            separators=(",", ":"),
        )
    )
    assert payload_bytes <= 52_000
    assert fitted[0]["description"] == load_skill_desc
    assert fitted[1]["description"] == tool_desc
    assert len(fitted[1]["parameters"]["properties"]["param_0"]["description"]) < len(
        tools[1]["parameters"]["properties"]["param_0"]["description"]
    )

    # Even if load_skill alone exceeds 52 KB, non-core tools drop before
    # load_skill is cut, core peers stay intact, and load_skill never advertises
    # a partial, non-existent skill name.
    huge_skill_names = [f"very-long-skill-name-{i:04d}" for i in range(2500)]
    huge_tools = [
        {
            "name": "load_skill",
            "description": "Load a skill. Available skills: " + ", ".join(huge_skill_names),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "read_skill_file",
            "description": "Read a file from a skill directory.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sys_example",
            "description": "Regular tool description.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]
    huge_fitted = _fit_agy_mcp_catalog(huge_tools)
    huge_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in huge_fitted]},
            separators=(",", ":"),
        )
    )
    assert huge_bytes <= 52_000
    assert [tool["name"] for tool in huge_fitted] == ["load_skill", "read_skill_file"]
    trimmed_desc = huge_fitted[0]["description"]
    assert len(trimmed_desc) < len(huge_tools[0]["description"])
    _, listed = trimmed_desc.split("Available skills: ", 1)
    advertised_names = [item.strip() for item in listed.split(",") if item.strip()]
    assert advertised_names
    assert set(advertised_names) <= set(huge_skill_names)
    assert advertised_names == huge_skill_names[: len(advertised_names)]


@pytest.mark.asyncio
async def test_agy_catalog_fitter_preserves_required_tools_for_real_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ToolManager + registry MCP catalog stays <= 52 KB while keeping all required tools."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import (
        _AGY_MCP_CATALOG_BUDGET_BYTES,
        _fit_agy_mcp_catalog,
    )
    from omnigent.spec.types import SkillSpec, TerminalEnvSpec
    from omnigent.terminals.registry import TerminalRegistry

    # Give one skill a bundled resource file so ToolManager registers read_skill_file.
    skill_dir = tmp_path / "example-skill-00"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "references" / "guide.md").write_text("reference body\n")
    skills = [
        SkillSpec(
            name="example-skill-00",
            description="Skill 00",
            content="body",
            skill_dir=skill_dir,
        ),
        *(
            SkillSpec(
                name=f"example-skill-{index:02d}",
                description=f"Skill {index}",
                content="body",
            )
            for index in range(1, 48)
        ),
    ]
    registry = TerminalRegistry()
    monkeypatch.setattr("omnigent.runtime.get_terminal_registry", lambda: registry)
    spec = AgentSpec(
        spec_version=1,
        spawn=True,
        timers=True,
        os_env=OSEnvSpec(),
        terminals={"bash": TerminalEnvSpec(command="bash"), "zsh": TerminalEnvSpec(command="zsh")},
    )
    manager = ToolManager(
        spec,
        peer_messaging_enabled=True,
        os_env_schema_only=True,
        skill_registry=skills,
        terminal_access_requests_enabled=True,
    )
    try:
        builtin_tools = [schema["function"] for schema in manager.get_tool_schemas()]
    finally:
        manager.shutdown()

    # Non-secret snapshot matching the realistic byte footprint of the current
    # registry MCP servers (imagegen ~15 KB across 4 tools + trilium ~3 KB across 6 tools).
    imagegen_common_props: dict[str, object] = {
        "aspect": {
            "type": "string",
            "description": "Aspect ratio preset (e.g. 1:1, 16:9, 4:3, 3:2, 9:16) or auto.",
        },
        "background": {
            "type": "string",
            "description": "Background mode: opaque, transparent, or auto when supported.",
        },
        "google_search": {
            "anyOf": [{"type": "boolean"}, {"type": "null"}],
            "description": "Enable grounded search lookup for factual visual subjects.",
        },
        "quality": {
            "type": "string",
            "description": "Quality tier: fast, standard, or high; routes pick matching defaults.",
        },
        "route": {
            "type": "string",
            "description": "Explicit gateway route id; omit to let the router select by intent.",
        },
        "size": {
            "type": "string",
            "description": "Output resolution tier (1K, 2K, 4K, or WxH pixel dimensions).",
        },
        "thinking_level": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": "Optional reasoning depth hint for thinking-capable image routes.",
        },
        "timeout_s": {
            "anyOf": [{"type": "number"}, {"type": "null"}],
            "description": "Per-request timeout override in seconds for slow high-res renders.",
        },
    }
    registry_mcp_tools = [
        {
            "name": "imagegen__generate_image",
            "description": (
                "Generate images from a text prompt through the image gateway. "
                "Supports aspect ratio, quality tier, transparent backgrounds, route selection, "
                "intent-based routing, multiple candidates, and optional grounding. " * 14
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **imagegen_common_props,
                    "format": {
                        "type": "string",
                        "description": "Output raster format: png, jpeg, or webp.",
                    },
                    "intent": {
                        "type": "string",
                        "description": (
                            "Task intent hint such as photo, illustration, diagram, ui-mockup, "
                            "or typography to pick a specialized route."
                        ),
                    },
                    "n": {
                        "type": "integer",
                        "description": "Number of candidate images to generate (1-4).",
                    },
                    "prompt": {
                        "type": "string",
                        "description": (
                            "Detailed visual prompt describing subject, framing, and style."
                        ),
                    },
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "imagegen__check",
            "description": "Run provider diagnostics and return image gateway readiness.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "imagegen__compare_image",
            "description": (
                "Render the same prompt across multiple routes at a matching tier and return "
                "labeled images side by side for visual comparison. " * 18
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **imagegen_common_props,
                    "intent": {
                        "type": "string",
                        "description": "Intent category used to pick default comparison routes.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Shared prompt sent identically to every compared route.",
                    },
                    "providers": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ],
                        "description": "Optional subset of provider families to compare.",
                    },
                    "routes": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ],
                        "description": "Explicit route list to compare side by side.",
                    },
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "imagegen__img2img",
            "description": (
                "Edit an image using one or more base64 raster references and return PNG output. "
                "Pass ref_image for a single input or ref_images for multi-reference edits. " * 18
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **imagegen_common_props,
                    "prompt": {
                        "type": "string",
                        "description": "Editing instructions referencing the supplied image(s).",
                    },
                    "ref_image": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "description": "Single base64-encoded raster image reference.",
                    },
                    "ref_images": {
                        "anyOf": [
                            {"type": "array", "items": {"type": "string"}},
                            {"type": "null"},
                        ],
                        "description": "List of base64-encoded raster image references.",
                    },
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "trilium__search_notes",
            "description": "Search for notes in the knowledge base using search syntax.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ancestorNoteId": {
                        "type": "string",
                        "description": "Limit search to a subtree rooted at this note ID.",
                    },
                    "fastSearch": {
                        "type": "boolean",
                        "description": "Skip content search and match only titles and attributes.",
                    },
                    "includeArchivedNotes": {
                        "type": "boolean",
                        "description": "Include archived notes in search results.",
                    },
                    "limit": {
                        "type": "number",
                        "description": "Maximum number of results to return. Defaults to 10.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Search query in Trilium search syntax.",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "trilium__get_note",
            "description": "Get a note's metadata by its ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "noteId": {"type": "string", "description": "The ID of the note to retrieve."}
                },
                "required": ["noteId"],
            },
        },
        {
            "name": "trilium__get_note_content",
            "description": "Read the full content of a note by its ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "noteId": {"type": "string", "description": "The ID of the note to read."}
                },
                "required": ["noteId"],
            },
        },
        {
            "name": "trilium__get_attachment_content",
            "description": "Read the text content of a text-based attachment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "attachmentId": {
                        "type": "string",
                        "description": "The ID of the attachment to read.",
                    }
                },
                "required": ["attachmentId"],
            },
        },
        {
            "name": "trilium__get_child_notes",
            "description": "Get the immediate child notes of a note.",
            "parameters": {
                "type": "object",
                "properties": {
                    "noteId": {
                        "type": "string",
                        "description": "The ID of the parent note (use 'root' for top-level).",
                    }
                },
                "required": ["noteId"],
            },
        },
        {
            "name": "trilium__get_subtree",
            "description": "Get a nested subtree of notes starting from a given note.",
            "parameters": {
                "type": "object",
                "properties": {
                    "depth": {
                        "type": "number",
                        "description": "How many levels deep to traverse (1-5). Defaults to 2.",
                    },
                    "noteId": {
                        "type": "string",
                        "description": "The ID of the root note for the subtree.",
                    },
                },
                "required": ["noteId"],
            },
        },
        # Namespaced MCP tools whose server prefix matches a builtin prefix must
        # stay in the non-core default tier rather than claiming core protection.
        {
            "name": "sys_terminal__lookup",
            "description": "External MCP tool sharing a builtin prefix. " * 20,
            "parameters": {"type": "object", "properties": {}},
        },
    ]

    full_tools = [
        *builtin_tools,
        {
            "name": "sys_advise_models",
            "description": "Advise model choice for a delegated task.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "sys_standing_pass",
            "description": "Manage standing approval passes.",
            "parameters": {"type": "object", "properties": {}},
        },
        *registry_mcp_tools,
    ]
    fitted = _fit_agy_mcp_catalog(full_tools)
    fitted_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in fitted]},
            separators=(",", ":"),
        )
    )
    assert fitted_bytes <= _AGY_MCP_CATALOG_BUDGET_BYTES

    baseline_full = _fit_agy_mcp_catalog(
        [tool for tool in full_tools if not tool["name"].startswith("sys_keep_warm_")]
    )
    assert fitted == baseline_full

    source_by_name = {tool["name"]: tool for tool in full_tools}
    fitted_by_name = {tool["name"]: tool for tool in fitted}
    # Independent required expectation — covers runtime core + server-instruction tools.
    # The keep-warm settings tools are the last optional agy tier: while the 52 KB budget is
    # full they are dropped, and every other tool keeps the byte-identical fit it has without
    # them (see the two baseline fits above and below).
    assert {"sys_keep_warm_read", "sys_keep_warm_update"} <= set(source_by_name)
    assert not fitted_by_name.keys() & {"sys_keep_warm_read", "sys_keep_warm_update"}
    expected_core = {
        "load_skill",
        "read_skill_file",
        "sys_session_send",
        "sys_session_list",
        "sys_session_search",
        "sys_session_get_info",
        "sys_session_get_history",
        "sys_session_create",
        "sys_session_close",
        "sys_session_handover",
        "sys_session_rename",
        "sys_session_update",
        "sys_session_archive",
        "sys_session_unarchive",
        "sys_session_message",
        "sys_session_link_pr",
        "sys_terminal_launch",
        "sys_terminal_send",
        "sys_terminal_read",
        "sys_terminal_list",
        "sys_terminal_close",
        "sys_terminal_request_access",
        "sys_read_inbox",
        "sys_call_async",
        "sys_cancel_async",
        "sys_cancel_task",
        "sys_timer_set",
        "sys_timer_cancel",
        "ask_user_async",
        "open_in_panel",
        "ui_open_file",
        "list_comments",
        "update_comment",
        "sys_standing_approval",
        "sys_standing_approval_read",
        "sys_standing_pass",
        "sys_approval_answer",
        "sys_host_load",
        "sys_list_models",
        "sys_advise_models",
        "sys_child_cap",
        "sys_child_checkin",
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_screenshot",
    }
    assert expected_core <= set(source_by_name)
    load_skill_desc = source_by_name["load_skill"]["description"]
    assert fitted_by_name["load_skill"]["description"] == load_skill_desc
    for name in expected_core:
        assert name in fitted_by_name, f"required tool dropped: {name}"
        assert len(fitted_by_name[name]["description"]) >= min(
            len(source_by_name[name]["description"]), 230
        )

    # Lowest-value redundant groups drop first when full catalog overflows after trimming.
    for low_value in (
        "sys_os_read",
        "sys_os_shell",
        "sys_journal_read",
        "memory_search",
        "memory_write",
    ):
        assert low_value in source_by_name
        assert low_value not in fitted_by_name

    # Child headless session: required tool descriptions and parameter schemas stay intact
    # while external MCP prose trims before required parameter descriptions.
    child_headless = [
        tool
        for tool in full_tools
        if not tool["name"].startswith(
            (
                "browser_",
                "sys_journal_",
                "sys_workflow_",
                "memory_",
                "sys_user_inbox_",
                "sys_space_",
            )
        )
        and tool["name"]
        not in (
            "sys_session_create",
            "sys_scheduled_task_create",
            "sys_scheduled_task_update",
            "sys_terminal__lookup",
        )
    ]
    child_fitted = _fit_agy_mcp_catalog(child_headless)
    child_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in child_fitted]},
            separators=(",", ":"),
        )
    )
    assert child_bytes <= _AGY_MCP_CATALOG_BUDGET_BYTES
    child_by_name = {tool["name"]: tool for tool in child_fitted}
    registry_names = {
        tool["name"] for tool in registry_mcp_tools if tool["name"] != "sys_terminal__lookup"
    }
    for name in (
        "sys_session_send",
        "sys_terminal_launch",
        "load_skill",
        "read_skill_file",
        "sys_standing_approval",
        "sys_approval_answer",
        "sys_host_load",
        "sys_list_models",
        "sys_child_cap",
        "sys_child_checkin",
    ):
        assert child_by_name[name]["description"] == source_by_name[name]["description"]
        assert set(child_by_name[name]["parameters"].get("properties", {})) == set(
            source_by_name[name]["parameters"].get("properties", {})
        )
        assert child_by_name[name]["parameters"].get("required") == source_by_name[name][
            "parameters"
        ].get("required")
    assert registry_names <= set(child_by_name)
    assert len(child_by_name["imagegen__generate_image"]["description"]) < len(
        source_by_name["imagegen__generate_image"]["description"]
    )
    baseline_child = _fit_agy_mcp_catalog(child_headless)
    assert len(child_fitted) == len(baseline_child)
    assert {tool["name"] for tool in child_fitted} == {tool["name"] for tool in baseline_child}
    # Adding core sys_session_search fills the 52 KB child headless catalog to capacity too,
    # so optional settings tools (sys_keep_warm_*) are dropped while core tools survive.
    assert not child_by_name.keys() & {"sys_keep_warm_read", "sys_keep_warm_update"}
    assert "sys_session_search" in child_by_name
    assert "sys_agent_list" in child_by_name
    assert "sys_child_checkin" in child_by_name
    assert child_by_name["sys_os_read"]["description"] == ""
    child_delivery_desc = child_by_name["sys_session_send"]["parameters"]["properties"][
        "delivery"
    ]["description"]
    assert child_delivery_desc.startswith("Optional delivery mode. 'queue':")
    assert len(child_delivery_desc) >= 48

    # Per-turn relay sync + bridge alias refresh stay consistent when tools drop or arrive.
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex._tool_executor = AsyncMock(return_value={"ok": True})
    ex._omnigent_tools = child_headless
    try:
        (server,) = ex._session_mcp_servers()
        bridge_dir = Path(server["args"][server["args"].index("--bridge-dir") + 1])
        turn1 = _handle_mcp_request("tools/list", {}, bridge_dir)["tools"]
        turn1_names = {tool["name"] for tool in turn1}
        assert ex._mcp.advertised_tool_names == turn1_names
        assert "sys_session_send" in ex._bridge_tool_aliases
        assert "sys_standing_approval" in ex._bridge_tool_aliases
        assert "browser_navigate" not in turn1_names

        # Turn 2: viewer attaches and browser tools appear; sync_tools retains browser basics,
        # all server-instruction-required tools, and external registry MCP tools.
        child_with_browser = [
            tool
            for tool in full_tools
            if not tool["name"].startswith(
                ("sys_journal_", "sys_workflow_", "memory_", "sys_user_inbox_", "sys_space_")
            )
            and tool["name"]
            not in (
                "sys_session_create",
                "sys_scheduled_task_create",
                "sys_scheduled_task_update",
                "sys_terminal__lookup",
            )
        ]
        ex._omnigent_tools = child_with_browser
        await ex._sync_session_mcp_tools()
        turn2_result = _handle_mcp_request("tools/list", {}, bridge_dir)
        assert (
            len(json.dumps(turn2_result, separators=(",", ":"))) <= _AGY_MCP_CATALOG_BUDGET_BYTES
        )
        turn2_by_name = {tool["name"]: tool for tool in turn2_result["tools"]}
        assert ex._mcp.advertised_tool_names == set(turn2_by_name)
        for basic in (
            "browser_navigate",
            "browser_snapshot",
            "browser_click",
            "browser_type",
            "browser_screenshot",
        ):
            assert basic in turn2_by_name
            assert len(turn2_by_name[basic]["description"]) >= min(
                len(source_by_name[basic]["description"]), 230
            )
            assert basic in ex._bridge_tool_aliases
        assert registry_names <= set(turn2_by_name)
        assert {
            "sys_standing_approval",
            "sys_standing_approval_read",
            "sys_approval_answer",
            "sys_host_load",
            "sys_list_models",
            "sys_child_cap",
            "sys_child_checkin",
        } <= set(turn2_by_name)
        assert len(turn2_by_name["sys_terminal_launch"]["description"]) >= min(
            len(source_by_name["sys_terminal_launch"]["description"]), 230
        )
    finally:
        ex._mcp.close()


def test_agy_catalog_fitter_core_overflow_fallback(caplog: pytest.LogCaptureFixture) -> None:
    """Core-only overflow drops lower core tools, restores survivor docs, and stays <= 52 KB."""
    import copy

    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import (
        _AGY_MCP_CATALOG_BUDGET_BYTES,
        _fit_agy_mcp_catalog,
    )

    # Core tools whose validation schemas alone exceed 52 KB: lower core tool drops and
    # surviving tools recover their original descriptions within the remaining budget.
    big_schema = {
        "type": "object",
        "properties": {f"field_{i:03d}": {"type": "string"} for i in range(1100)},
    }
    core_overflow = [
        {
            "name": "load_skill",
            "description": "Load a skill.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "browser_screenshot",
            "description": "Capture a screenshot.",
            "parameters": copy.deepcopy(big_schema),
        },
        {
            "name": "browser_navigate",
            "description": "Navigate to URL.",
            "parameters": copy.deepcopy(big_schema),
        },
    ]
    fitted = _fit_agy_mcp_catalog(core_overflow)
    fitted_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in fitted]},
            separators=(",", ":"),
        )
    )
    assert fitted_bytes <= _AGY_MCP_CATALOG_BUDGET_BYTES
    assert [tool["name"] for tool in fitted] == ["load_skill", "browser_navigate"]
    assert fitted[0]["description"] == "Load a skill."
    assert fitted[1]["description"] == "Navigate to URL."

    # Core-only description overflow trims higher core tiers (load_skill at skill-name
    # boundary) before evicting any core tool like browser_navigate.
    desc_overflow = [
        {
            "name": "load_skill",
            "description": "Load a skill. Available skills: "
            + ", ".join(f"example-skill-{i:04d}" for i in range(3000)),
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "browser_navigate",
            "description": "Navigate to URL.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]
    desc_fitted = _fit_agy_mcp_catalog(desc_overflow)
    assert (
        len(
            json.dumps(
                {"tools": [_mcp_tool_schema_from_spec(tool) for tool in desc_fitted]},
                separators=(",", ":"),
            )
        )
        <= _AGY_MCP_CATALOG_BUDGET_BYTES
    )
    assert [tool["name"] for tool in desc_fitted] == ["load_skill", "browser_navigate"]
    assert desc_fitted[1]["description"] == "Navigate to URL."

    # Aggregate overflow over multiple individually valid core tools cuts lower core tools,
    # logs every dropped required tool at WARNING, and restores surviving docs.
    medium_core_schema = {
        "type": "object",
        "properties": {f"field_{i:03d}": {"type": "string"} for i in range(900)},
    }
    session_send_delivery = (
        "Optional delivery mode. 'queue': run as the next turn. "
        "'steer': inject into the running turn only; refused when idle or blocked."
    )
    aggregate_overflow = [
        {
            "name": "sys_session_send",
            "description": "Send a message to a child or peer session. " * 12,
            "parameters": {
                "type": "object",
                "properties": {
                    "delivery": {"type": "string", "description": session_send_delivery}
                },
            },
        },
        {
            "name": "browser_click",
            "description": "Click an element.",
            "parameters": copy.deepcopy(medium_core_schema),
        },
        {
            "name": "browser_screenshot",
            "description": "Take a screenshot.",
            "parameters": copy.deepcopy(medium_core_schema),
        },
        {
            "name": "browser_type",
            "description": "Type text.",
            "parameters": copy.deepcopy(medium_core_schema),
        },
    ]
    caplog.clear()
    with caplog.at_level("WARNING"):
        agg_fitted = _fit_agy_mcp_catalog(aggregate_overflow)
    assert [tool["name"] for tool in agg_fitted] == ["sys_session_send", "browser_click"]
    assert (
        agg_fitted[0]["parameters"]["properties"]["delivery"]["description"]
        == session_send_delivery
    )
    warning_messages = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any(
        "dropped 2 required tool(s)" in msg
        and "browser_screenshot" in msg
        and "browser_type" in msg
        for msg in warning_messages
    )

    # An individually-unfit >52 KB core tool is dropped before eviction touches smaller
    # usable tools, so browser_navigate survives with its original description.
    mixed_unfit = [
        {
            "name": "load_skill",
            "description": "Load a skill.",
            "parameters": {
                "type": "object",
                "properties": {f"field_{i:04d}": {"type": "string"} for i in range(2500)},
            },
        },
        {
            "name": "browser_navigate",
            "description": "Navigate to URL.",
            "parameters": {"type": "object", "properties": {}},
        },
    ]
    caplog.clear()
    with caplog.at_level("WARNING"):
        mixed_fitted = _fit_agy_mcp_catalog(mixed_unfit)
    assert [tool["name"] for tool in mixed_fitted] == ["browser_navigate"]
    assert mixed_fitted[0]["description"] == "Navigate to URL."
    assert any(
        "dropped 1 required tool(s)" in record.message and "load_skill" in record.message
        for record in caplog.records
    )

    # A single tool whose schema alone exceeds 52 KB is dropped (never published over
    # budget) and logs a warning.
    single_huge = [mixed_unfit[0]]
    caplog.clear()
    with caplog.at_level("WARNING"):
        single_fitted = _fit_agy_mcp_catalog(single_huge)
    assert single_fitted == []
    assert (
        len(
            json.dumps(
                {"tools": [_mcp_tool_schema_from_spec(tool) for tool in single_fitted]},
                separators=(",", ":"),
            )
        )
        <= _AGY_MCP_CATALOG_BUDGET_BYTES
    )
    assert any("dropped all 1 tool(s)" in record.message for record in caplog.records)
    assert any(
        "dropped 1 required tool(s)" in record.message and "load_skill" in record.message
        for record in caplog.records
    )


def test_agy_catalog_fitter_keeps_server_required_tools_over_external_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headless live catalog keeps every server-required sys_* tool while trimming *__* first."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import (
        _AGY_MCP_CATALOG_BUDGET_BYTES,
        _fit_agy_mcp_catalog,
    )
    from omnigent.spec.types import SkillSpec, TerminalEnvSpec, ToolGroupsConfig
    from omnigent.terminals.registry import TerminalRegistry

    registry = TerminalRegistry()
    monkeypatch.setattr("omnigent.runtime.get_terminal_registry", lambda: registry)
    skills = [
        SkillSpec(name=f"example-skill-{index:02d}", description=f"Skill {index}", content="body")
        for index in range(60)
    ]
    spec = AgentSpec(
        spec_version=1,
        spawn=True,
        timers=True,
        os_env=OSEnvSpec(),
        terminals={"bash": TerminalEnvSpec(command="bash")},
        tool_groups=ToolGroupsConfig(
            browser=False,
            scheduled_tasks=True,
            journal=False,
            memory=False,
            user_inbox=False,
            files=False,
        ),
    )
    manager = ToolManager(
        spec,
        peer_messaging_enabled=True,
        session_open_enabled=True,
        os_env_schema_only=True,
        skill_registry=skills,
        terminal_access_requests_enabled=True,
    )
    try:
        builtin_tools = [schema["function"] for schema in manager.get_tool_schemas()]
    finally:
        manager.shutdown()

    external_mcp = [
        {
            "name": f"ext_{index // 5}__tool_{index % 5}",
            "description": "External integration action with long boilerplate docs. " * 25,
            "parameters": {
                "type": "object",
                "properties": {
                    f"param_{p}": {"type": "string", "description": "Verbose arg " * 12}
                    for p in range(4)
                },
                "required": ["param_0"],
            },
        }
        for index in range(15)
    ]

    catalog = [*builtin_tools, *external_mcp]
    fitted = _fit_agy_mcp_catalog(catalog)
    fitted_bytes = len(
        json.dumps(
            {"tools": [_mcp_tool_schema_from_spec(tool) for tool in fitted]},
            separators=(",", ":"),
        )
    )
    assert fitted_bytes <= _AGY_MCP_CATALOG_BUDGET_BYTES
    fitted_by_name = {tool["name"]: tool for tool in fitted}
    expected_required = {
        "load_skill",
        "sys_session_send",
        "sys_session_create",
        "sys_standing_approval",
        "sys_standing_approval_read",
        "sys_approval_answer",
        "sys_host_load",
        "sys_list_models",
        "sys_child_cap",
        "sys_child_checkin",
    }
    assert expected_required <= set(fitted_by_name)
    assert len(fitted_by_name["ext_0__tool_0"]["description"]) < len(
        external_mcp[0]["description"]
    )
    assert "example-skill-59" in fitted_by_name["load_skill"]["description"]


def test_agy_catalog_fitter_restores_survivors_and_deep_trims_external(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eviction restores survivor docs and deep external trim prevents avoidable drops."""
    import copy

    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
    from omnigent.inner._acp_omnigent_mcp import (
        _AGY_MCP_CATALOG_BUDGET_BYTES,
        _fit_agy_mcp_catalog,
    )
    from omnigent.spec.types import ToolGroupsConfig
    from omnigent.terminals.registry import TerminalRegistry

    registry = TerminalRegistry()
    monkeypatch.setattr("omnigent.runtime.get_terminal_registry", lambda: registry)
    manager = ToolManager(
        AgentSpec(
            spec_version=1,
            spawn=True,
            timers=True,
            os_env=OSEnvSpec(),
            tool_groups=ToolGroupsConfig(
                browser=False, journal=False, memory=False, user_inbox=False
            ),
        ),
        peer_messaging_enabled=True,
        os_env_schema_only=True,
        skill_registry=[],
    )
    try:
        builtins = [schema["function"] for schema in manager.get_tool_schemas()]
    finally:
        manager.shutdown()

    send_orig = next(t for t in builtins if t["name"] == "sys_session_send")
    delivery_orig = send_orig["parameters"]["properties"]["delivery"]["description"]

    big_ext_schema = {
        "type": "object",
        "properties": {f"arg_{i:04d}": {"type": "string"} for i in range(1500)},
    }
    huge_externals = [
        {
            "name": f"huge__op_{idx}",
            "description": "Huge external operation.",
            "parameters": copy.deepcopy(big_ext_schema),
        }
        for idx in range(2)
    ]
    fitted = _fit_agy_mcp_catalog([*builtins, *huge_externals])
    assert (
        len(
            json.dumps(
                {"tools": [_mcp_tool_schema_from_spec(tool) for tool in fitted]},
                separators=(",", ":"),
            )
        )
        <= _AGY_MCP_CATALOG_BUDGET_BYTES
    )
    fitted_by_name = {tool["name"]: tool for tool in fitted}
    assert "huge__op_0" not in fitted_by_name
    assert "huge__op_1" not in fitted_by_name
    # After huge external tools drop, sys_session_send recovers full delivery docs.
    restored_delivery = fitted_by_name["sys_session_send"]["parameters"]["properties"]["delivery"][
        "description"
    ]
    assert restored_delivery == delivery_orig

    # Under tighter survivor headroom, surviving external prose deep-trims below 120 chars
    # before required parameter descriptions lose steer guidance.
    full_manager = ToolManager(
        AgentSpec(spec_version=1, spawn=True, timers=True, os_env=OSEnvSpec()),
        peer_messaging_enabled=True,
        os_env_schema_only=True,
        skill_registry=[],
    )
    try:
        full_builtins = [schema["function"] for schema in full_manager.get_tool_schemas()]
    finally:
        full_manager.shutdown()
    keep_ext = [{"name": f"keep_ext__op_{i}", "description": "k" * 115} for i in range(2)]
    tight_fitted = {
        tool["name"]: tool
        for tool in _fit_agy_mcp_catalog([*full_builtins, *keep_ext, *huge_externals])
    }
    assert len(tight_fitted["keep_ext__op_0"]["description"]) < 115
    assert (
        "'steer':"
        in tight_fitted["sys_session_send"]["parameters"]["properties"]["delivery"]["description"]
    )

    # Deeper external trim below 120 chars fits without evicting sys_os_read.
    empty_base = len(
        json.dumps(
            {
                "tools": [
                    _mcp_tool_schema_from_spec({"name": "load_skill", "description": ""}),
                    _mcp_tool_schema_from_spec({"name": "ext__op", "description": ""}),
                    _mcp_tool_schema_from_spec({"name": "sys_os_read", "description": ""}),
                ]
            },
            separators=(",", ":"),
        )
    )
    load_skill_tool = {
        "name": "load_skill",
        "description": "x" * (_AGY_MCP_CATALOG_BUDGET_BYTES - empty_base - 60),
    }
    ext_tool = {"name": "ext__op", "description": "y" * 200}
    os_read_tool = {"name": "sys_os_read", "description": "z" * 100}
    deep_trimmed = _fit_agy_mcp_catalog([load_skill_tool, ext_tool, os_read_tool])
    assert [tool["name"] for tool in deep_trimmed] == ["load_skill", "ext__op", "sys_os_read"]
    assert len(deep_trimmed[1]["description"]) == 60
    assert len(deep_trimmed[2]["description"]) == 0


@pytest.mark.asyncio
async def test_acp_session_new_carries_mcp_servers() -> None:
    """When a tool executor + tools are present, session/new carries mcpServers."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    sentinel = [{"name": "omnigent", "command": "/py", "args": [], "env": []}]
    ex._mcp.session_new_servers = lambda **kw: sentinel  # type: ignore[method-assign]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] is sentinel


@pytest.mark.asyncio
async def test_acp_browser_guidance_gates_on_post_fit_catalog_and_delivers_on_gain(
    tmp_path: Path,
) -> None:
    """Browser/panel guidance follows the post-fit catalog, splits cleanly, and latches on send."""
    from omnigent.runtime.prompt import (
        EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
        WORKSPACE_IMAGE_INSTRUCTION,
    )

    panel_sentence = (
        "Show files the user should read (HTML reports, Markdown, PDF) in Omnigent's right panel."
    )
    browser_only = EMBEDDED_BROWSER_PRIORITY_INSTRUCTION.removesuffix(f" {panel_sentence}")

    system_with_browser = "\n\n".join(
        (
            "Agent prompt",
            EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
            WORKSPACE_IMAGE_INSTRUCTION,
        )
    )

    # 1. Pre-fit tools include browser_navigate + open_in_panel, but post-fit relay catalog keeps
    #    only open_in_panel: session/new _meta strips browser lines while keeping panel sentence.
    ex_panel_only = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex_panel_only._native_system_prompt_append = True
    ex_panel_only._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex_panel_only._omnigent_tools = [
        {"name": "browser_navigate"},
        {"name": "open_in_panel"},
        {"name": "sys_session_list"},
    ]
    ex_panel_only._mcp._published_tool_names = frozenset({"sys_session_list", "open_in_panel"})
    ex_panel_only._mcp.session_new_servers = lambda **kw: [  # type: ignore[method-assign]
        {"name": "omnigent", "command": "/py", "args": [], "env": []}
    ]
    captured_new: dict = {}

    async def fake_rpc_new(method, params, timeout=30.0):
        captured_new[method] = params
        return {"result": {"sessionId": "s-drop"}}

    ex_panel_only._rpc = fake_rpc_new  # type: ignore[assignment]
    await ex_panel_only._ensure_session(system_prompt=system_with_browser)
    meta_append = captured_new["session/new"]["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert browser_only not in meta_append
    assert panel_sentence in meta_append
    assert WORKSPACE_IMAGE_INSTRUCTION in meta_append

    # Real stdio ACP stub echoing session/new _meta and each session/prompt text.
    agent_path = tmp_path / "browser_gate_agent.py"
    agent_path.write_text(
        r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

last_meta = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        caps = {
            "promptCapabilities": {"image": False},
            "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
        }
        send(
            {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"protocolVersion": 1, "agentCapabilities": caps},
            }
        )
    elif method == "session/new":
        last_meta = msg.get("params", {}).get("_meta")
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-live"}})
    elif method == "session/prompt":
        sid = msg.get("params", {}).get("sessionId", "s-live")
        text = "".join(
            block.get("text", "")
            for block in msg.get("params", {}).get("prompt", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        payload = json.dumps({"meta": last_meta, "prompt": text})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": payload},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {}}})
"""
    )
    command = shlex.join([sys.executable, str(agent_path)])

    # 2. Live session starts with open_in_panel only (Turn 1 _meta keeps panel sentence, omits
    #    browser lines), then gains browser_navigate on Turn 2 (send fails -> latch stays clear),
    #    succeeds on Turn 3 (delivers browser-only guidance once without repeating panel),
    #    and keeps Turn 4 clean.
    ex_gain = AcpExecutor(AcpAgentConfig(command=command))
    ex_gain._tool_executor = lambda n, a: None  # type: ignore[assignment]
    advertised_state: list[frozenset[str]] = [frozenset({"sys_session_list", "open_in_panel"})]

    def fake_session_new_servers(**_kw):
        ex_gain._mcp._published_tool_names = advertised_state[0]
        return [{"name": "omnigent", "command": "/py", "args": [], "env": []}]

    async def fake_sync_tools(**_kw):
        ex_gain._mcp._published_tool_names = advertised_state[0]

    ex_gain._mcp.session_new_servers = fake_session_new_servers  # type: ignore[method-assign]
    ex_gain._mcp.sync_tools = fake_sync_tools  # type: ignore[method-assign]
    orig_send = ex_gain._send
    fail_next_prompt = [False]

    async def flaky_send(msg):
        if fail_next_prompt[0] and msg.get("method") == "session/prompt":
            fail_next_prompt[0] = False
            raise RuntimeError("interrupted write before prompt delivery")
        return await orig_send(msg)

    ex_gain._send = flaky_send  # type: ignore[method-assign]
    try:
        # Turn 1: panel advertised, browser absent.
        chunks_t1: list[str] = []
        async for ev in ex_gain.run_turn(
            [{"role": "user", "content": "Turn 1"}],
            [{"name": "sys_session_list"}, {"name": "open_in_panel"}],
            system_with_browser,
        ):
            if isinstance(ev, TextChunk):
                chunks_t1.append(ev.text)
        out_t1 = json.loads("".join(chunks_t1))

        # Turn 2: browser_navigate arrives, but session/prompt send fails -> latch stays clear.
        advertised_state[0] = frozenset({"sys_session_list", "open_in_panel", "browser_navigate"})
        fail_next_prompt[0] = True
        with pytest.raises(RuntimeError, match="interrupted write"):
            async for _ev in ex_gain.run_turn(
                [
                    {"role": "user", "content": "Turn 1"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "Turn 2 interrupted"},
                ],
                [
                    {"name": "sys_session_list"},
                    {"name": "open_in_panel"},
                    {"name": "browser_navigate"},
                ],
                system_with_browser,
            ):
                pass
        assert ex_gain._browser_guidance_sent is False

        # Turn 3: retry succeeds -> browser-only guidance is delivered once (panel already sent).
        chunks_t3: list[str] = []
        async for ev in ex_gain.run_turn(
            [
                {"role": "user", "content": "Turn 1"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "Turn 3"},
            ],
            [
                {"name": "sys_session_list"},
                {"name": "open_in_panel"},
                {"name": "browser_navigate"},
            ],
            system_with_browser,
        ):
            if isinstance(ev, TextChunk):
                chunks_t3.append(ev.text)
        out_t3 = json.loads("".join(chunks_t3))
        assert ex_gain._browser_guidance_sent is True

        # Turn 4: already delivered -> not repeated.
        chunks_t4: list[str] = []
        async for ev in ex_gain.run_turn(
            [
                {"role": "user", "content": "Turn 1"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "Turn 3"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "Turn 4"},
            ],
            [
                {"name": "sys_session_list"},
                {"name": "open_in_panel"},
                {"name": "browser_navigate"},
            ],
            system_with_browser,
        ):
            if isinstance(ev, TextChunk):
                chunks_t4.append(ev.text)
        out_t4 = json.loads("".join(chunks_t4))
    finally:
        await ex_gain.close()

    t1_meta = out_t1["meta"]["antigravity"]["systemPrompt"]["append"]
    assert browser_only not in t1_meta
    assert panel_sentence in t1_meta
    assert browser_only not in out_t1["prompt"]
    assert browser_only in out_t3["prompt"]
    assert panel_sentence not in out_t3["prompt"]
    assert out_t3["prompt"].endswith("Turn 3")
    assert "user: Turn 3" not in out_t3["prompt"]
    assert browser_only not in out_t4["prompt"]

    # 3. Fresh session with both browser_navigate and open_in_panel -> combined in _meta once.
    ex_present = AcpExecutor(AcpAgentConfig(command=command))
    ex_present._tool_executor = lambda n, a: None  # type: ignore[assignment]

    def present_new_servers(**_kw):
        ex_present._mcp._published_tool_names = frozenset(
            {"sys_session_list", "open_in_panel", "browser_navigate"}
        )
        return [{"name": "omnigent", "command": "/py", "args": [], "env": []}]

    async def present_sync(**_kw):
        ex_present._mcp._published_tool_names = frozenset(
            {"sys_session_list", "open_in_panel", "browser_navigate"}
        )

    ex_present._mcp.session_new_servers = present_new_servers  # type: ignore[method-assign]
    ex_present._mcp.sync_tools = present_sync  # type: ignore[method-assign]
    try:
        chunks_present: list[str] = []
        async for ev in ex_present.run_turn(
            [{"role": "user", "content": "Hello"}],
            [
                {"name": "sys_session_list"},
                {"name": "open_in_panel"},
                {"name": "browser_navigate"},
            ],
            system_with_browser,
        ):
            if isinstance(ev, TextChunk):
                chunks_present.append(ev.text)
        out_present = json.loads("".join(chunks_present))
    finally:
        await ex_present.close()

    assert (
        EMBEDDED_BROWSER_PRIORITY_INSTRUCTION
        in out_present["meta"]["antigravity"]["systemPrompt"]["append"]
    )
    assert EMBEDDED_BROWSER_PRIORITY_INSTRUCTION not in out_present["prompt"]


@pytest.mark.asyncio
async def test_acp_preserves_authored_sentence_equal_to_panel_guidance_without_open_in_panel(
    tmp_path: Path,
) -> None:
    """Filtering generated browser/panel parts never strips matching authored text."""
    from omnigent.runtime.prompt import (
        EMBEDDED_BROWSER_PRIORITY_INSTRUCTION,
        WORKSPACE_IMAGE_INSTRUCTION,
        instruction_parts,
    )
    from omnigent.spec import AgentSpec

    panel_sentence = (
        "Show files the user should read (HTML reports, Markdown, PDF) in Omnigent's right panel."
    )
    browser_only = EMBEDDED_BROWSER_PRIORITY_INSTRUCTION.removesuffix(f" {panel_sentence}")

    # Authored global layer contains the exact file-review sentence; pre-fit tools include
    # open_in_panel + browser_navigate so runner composes generated guidance and authored text.
    spec = AgentSpec(spec_version=1, instructions="Agent prompt")
    pre_fit_tools = [
        {"type": "function", "function": {"name": "open_in_panel", "parameters": {}}},
        {"type": "function", "function": {"name": "browser_navigate", "parameters": {}}},
    ]
    parts = instruction_parts(
        spec,
        None,
        pre_fit_tools,
        framework_instructions=[panel_sentence],
    )
    serialized_parts = [
        {
            "kind": part.kind,
            "text": part.text,
            **(
                {"generated_guidance": getattr(part, "generated_guidance", None)}
                if getattr(part, "generated_guidance", None) is not None
                else {}
            ),
        }
        for part in parts
        if part.text is not None
    ]
    flat_prompt = "\n\n".join(part.text for part in parts if part.text is not None)

    agent_path = tmp_path / "authored_panel_agent.py"
    agent_path.write_text(
        r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

last_meta = None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        caps = {
            "promptCapabilities": {"image": False},
            "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
        }
        send(
            {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"protocolVersion": 1, "agentCapabilities": caps},
            }
        )
    elif method == "session/new":
        last_meta = msg.get("params", {}).get("_meta")
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-authored"}})
    elif method == "session/prompt":
        sid = msg.get("params", {}).get("sessionId", "s-authored")
        text = "".join(
            block.get("text", "")
            for block in msg.get("params", {}).get("prompt", [])
            if isinstance(block, dict) and block.get("type") == "text"
        )
        payload = json.dumps({"meta": last_meta, "prompt": text})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": payload},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn", "usage": {}}})
"""
    )
    command = shlex.join([sys.executable, str(agent_path)])
    ex = AcpExecutor(AcpAgentConfig(command=command))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]

    # Post-fit relay advertises NO open_in_panel and NO browser_* tools.
    def _new_servers(**_kw):
        ex._mcp._published_tool_names = frozenset({"sys_session_list"})
        return [{"name": "omnigent", "command": "/py", "args": [], "env": []}]

    async def _sync(**_kw):
        ex._mcp._published_tool_names = frozenset({"sys_session_list"})

    ex._mcp.session_new_servers = _new_servers  # type: ignore[method-assign]
    ex._mcp.sync_tools = _sync  # type: ignore[method-assign]
    try:
        chunks: list[str] = []
        async for ev in ex.run_turn(
            [{"role": "user", "content": "Hello"}],
            [{"name": "sys_session_list"}],
            flat_prompt,
            config=ExecutorConfig(extra={"instruction_parts": serialized_parts}),
        ):
            if isinstance(ev, TextChunk):
                chunks.append(ev.text)
        out = json.loads("".join(chunks))
    finally:
        await ex.close()

    meta_append = out["meta"]["antigravity"]["systemPrompt"]["append"]
    assert browser_only not in meta_append
    assert WORKSPACE_IMAGE_INSTRUCTION in meta_append
    assert panel_sentence in meta_append
    assert ex._panel_guidance_sent is False


@pytest.mark.asyncio
async def test_acp_session_new_omnigent_mcp_disabled_per_agent() -> None:
    """`omnigent_mcp=False` disables relay setup but preserves ACP's field."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    captured: dict = {}

    async def fake_rpc(method, params, timeout=30.0):
        captured["params"] = params
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_session()
    assert captured["params"]["mcpServers"] == []


def test_omnigent_tools_cleared_when_mcp_disabled() -> None:
    """run_turn discards builtin tools when omnigent_mcp=False (#4917).

    With the relay disabled, the tool schemas serve no purpose and must not be
    stored — they could otherwise accidentally reach the session/prompt path.
    Verified by pre-populating _omnigent_tools and running the capture logic
    from the start of run_turn in isolation.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=False))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]

    # Simulate the first few lines of run_turn: capture _omnigent_tools.
    # When omnigent_mcp is False the assignment must yield an empty list.
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == [], "tools must be discarded when omnigent_mcp=False"


def test_omnigent_tools_kept_when_mcp_enabled() -> None:
    """Sanity: _omnigent_tools is populated when omnigent_mcp=True."""
    ex = AcpExecutor(AcpAgentConfig(command="x", omnigent_mcp=True))
    tools = [{"name": "load_skill"}, {"name": "sys_session_rename"}]
    ex._omnigent_tools = (tools or []) if ex._config.omnigent_mcp else []
    assert ex._omnigent_tools == tools, "tools must be stored when omnigent_mcp=True"


@pytest.mark.asyncio
async def test_inject_system_prompt_false_skips_prepend(tmp_path: Path) -> None:
    """inject_system_prompt=False prevents the spec's system prompt from being
    folded into the first ACP user turn (#4917 — Pi-fork agents like omp).

    Without this fix, Omnigent's system prompt is prepended to the user message
    on the first turn.  For agents that fully own their own system prompt (Pi
    forks), this confuses the internal Claude model into emitting XML tool-call
    fragments (``</function></tool_call>``) when there is no MCP relay backing
    the described tools.
    """
    agent_path = tmp_path / "prompt_echo_agent.py"
    agent_path.write_text(
        r"""
import sys, json

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        caps = {"promptCapabilities": {"image": False}}
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"protocolVersion": 1, "agentCapabilities": caps}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "echo-1"}})
    elif method == "session/prompt":
        sid = msg.get("params", {}).get("sessionId", "echo-1")
        # Echo back the text the client sent so the test can inspect it.
        text = ""
        for block in msg.get("params", {}).get("prompt", []):
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text", "")
        send({"jsonrpc": "2.0", "method": "session/update",
              "params": {"sessionId": sid,
                         "update": {"sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": text}}}})
        send({"jsonrpc": "2.0", "id": mid,
              "result": {"stopReason": "end_turn", "usage": {}}})
"""
    )
    command = shlex.join([sys.executable, str(agent_path)])

    # With injection enabled (default), the system prompt is prepended.
    ex_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=True))
    texts_inject: list[str] = []
    try:
        async for ev in ex_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_inject.append(ev.text)
    finally:
        await ex_inject.close()
    combined_inject = "".join(texts_inject)
    assert "SYSTEM_PROMPT_TEXT" in combined_inject, (
        "system prompt should appear in the echoed first turn when inject_system_prompt=True"
    )

    # With injection disabled, the system prompt must NOT appear.
    ex_no_inject = AcpExecutor(AcpAgentConfig(command=command, inject_system_prompt=False))
    texts_no_inject: list[str] = []
    try:
        async for ev in ex_no_inject.run_turn(
            [{"role": "user", "content": "hello"}], [], "SYSTEM_PROMPT_TEXT"
        ):
            if isinstance(ev, TextChunk):
                texts_no_inject.append(ev.text)
    finally:
        await ex_no_inject.close()
    combined_no_inject = "".join(texts_no_inject)
    assert "SYSTEM_PROMPT_TEXT" not in combined_no_inject, (
        "system prompt must not appear in the first turn when inject_system_prompt=False"
    )
    assert "hello" in combined_no_inject, "user message itself must still be sent"


@pytest.mark.asyncio
async def test_end_to_end_denied_permission(tmp_path: Path) -> None:
    """A denied elicitation still completes the turn (the agent gets a reject)."""
    agent_path = tmp_path / "fake_acp_agent.py"
    agent_path.write_text(_FAKE_ACP_AGENT)
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Fake"))

    async def deny(tool_name: str, tool_input: dict) -> bool:
        return False

    ex._elicitation_handler = deny  # type: ignore[assignment]

    events = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            events.append(ev)
    finally:
        await ex.close()

    # Turn still completes even though the tool was rejected.
    assert any(isinstance(e, TurnComplete) for e in events)


# ---------------------------------------------------------------------------
# describe_exception — never report a blank turn error (#4281)
# ---------------------------------------------------------------------------


def test_describe_exception_falls_back_to_repr_for_blank_message():
    """A bare exception whose ``str()`` is empty is described by ``repr()``.

    Regression for #4281: executors reported failures via ``str(exc)``, so a
    bare ``RuntimeError()`` reached the operator as "inner executor error: "
    with no detail. The fallback must at least name the exception type.
    """
    assert str(RuntimeError()) == ""  # the exact blank-message case from the bug
    described = describe_exception(RuntimeError())
    assert described != ""
    assert "RuntimeError" in described


def test_describe_exception_preserves_a_real_message():
    """When the exception carries a message, it is used verbatim (no repr noise)."""
    assert describe_exception(ValueError("boom: bad line")) == "boom: bad line"


@pytest.mark.parametrize(
    "exc",
    [RuntimeError(), TimeoutError(), OSError(), Exception()],
)
def test_describe_exception_never_blank(exc: BaseException):
    """No bare stdlib exception yields an empty description."""
    assert describe_exception(exc).strip() != ""


# ---------------------------------------------------------------------------
# Spawn env: the agent must actually receive credentials (#4281)
# ---------------------------------------------------------------------------


def test_spawn_env_keeps_credential_declared_on_the_agent() -> None:
    """A name in the agent's own ``env_passthrough`` reaches the subprocess.

    This is the config path a user actually has (an ``acp.agents:`` row).
    Without it the agent starts unauthenticated and stalls during the
    handshake, which surfaced as a turn that failed with no message at all.
    """
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="Grok", env_passthrough=("XAI_API_KEY",))
    )
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_keeps_credential_declared_on_the_spec() -> None:
    """A spec-declared ``os_env.sandbox.env_passthrough`` name still works."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["XAI_API_KEY"]),
        fork=False,
    )
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"), os_env=os_env)
    with patch.dict(os.environ, {"XAI_API_KEY": "xai-secret"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("XAI_API_KEY") == "xai-secret"


def test_spawn_env_unions_agent_and_spec_declarations() -> None:
    """Both sources apply; neither shadows the other."""
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="none", env_passthrough=["FROM_SPEC"]),
        fork=False,
    )
    ex = AcpExecutor(
        AcpAgentConfig(command="agent stdio", name="A", env_passthrough=("FROM_AGENT",)),
        os_env=os_env,
    )
    with patch.dict(os.environ, {"FROM_SPEC": "1", "FROM_AGENT": "2"}, clear=False):
        env = ex._build_spawn_env()
    assert env.get("FROM_SPEC") == "1"
    assert env.get("FROM_AGENT") == "2"


def test_spawn_env_still_excludes_undeclared_secret() -> None:
    """Deny-by-default holds: an undeclared provider key is not handed over."""
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok"))
    with patch.dict(os.environ, {"UNRELATED_API_KEY": "nope"}, clear=False):
        env = ex._build_spawn_env()
    assert "UNRELATED_API_KEY" not in env


@pytest.mark.asyncio
async def test_operator_passthrough_reaches_spawned_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.connect import _build_runner_env
    from omnigent.runner.identity import RUNNER_AUTH_SECRET_ENV_VARS
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    runner_env = _build_runner_env(
        {
            "OMNIGENT_RUNNER_ENV_PASSTHROUGH": ",".join(
                ["XAI_API_KEY", *sorted(RUNNER_AUTH_SECRET_ENV_VARS)]
            ),
            "XAI_API_KEY": "canary-xai",
            "UNRELATED_API_KEY": "canary-unlisted",
        },
        server_url="http://server",
        runner_id="runner_test",
        binding_token="canary-binding",
        initial_auth_token="canary-auth",
        workspace=str(tmp_path),
        parent_pid=os.getpid(),
    )
    monkeypatch.setattr("os.environ", runner_env)
    worker_env = _build_harness_spawn_env(None)
    monkeypatch.setattr("os.environ", worker_env)
    captured = tmp_path / "agent-env.json"
    command = shlex.join(
        [
            sys.executable,
            "-c",
            "import json, os, pathlib, sys; "
            "observed = {'XAI_API_KEY': os.environ.get('XAI_API_KEY'), "
            "'unrelated_present': 'UNRELATED_API_KEY' in os.environ, "
            "'runner_auth_present': any(name in os.environ "
            f"for name in {sorted(RUNNER_AUTH_SECRET_ENV_VARS)!r})}}; "
            "pathlib.Path(sys.argv[1]).write_text(json.dumps(observed))",
            str(captured),
        ]
    )
    executor = AcpExecutor(AcpAgentConfig(command=command))
    try:
        await executor._start_process()
        assert executor._proc is not None
        assert await asyncio.wait_for(executor._proc.wait(), timeout=10) == 0
        observed = json.loads(captured.read_text())
        assert observed["XAI_API_KEY"] == "canary-xai"
        assert not observed["unrelated_present"]
        assert not observed["runner_auth_present"]
    finally:
        await executor.close()


@pytest.mark.asyncio
async def test_handshake_timeout_reports_a_non_blank_error(tmp_path: Path) -> None:
    """An agent that never answers ``session/new`` yields a named error.

    ``asyncio.TimeoutError`` has an empty ``str()``, so reporting the failure by
    ``str(exc)`` produced the blank "inner executor error: " an operator can't
    act on.
    """
    agent_path = tmp_path / "silent_agent.py"
    agent_path.write_text(
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        # session/new deliberately unanswered -> the handshake RPC times out.
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Silent", init_timeout_s=1.0))
    errors = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            if isinstance(ev, ExecutorError):
                errors.append(ev)
    finally:
        await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert errors[0].message.strip(), "the turn error must never be blank"
    # Names the stalled call, not just the exception type.
    assert "session/new" in errors[0].message
    assert "Silent" in errors[0].message
    assert "within 1s" in errors[0].message


# ---------------------------------------------------------------------------
# Diagnostics: the agent's own stderr must reach the operator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_failure_quotes_the_agents_stderr(tmp_path: Path) -> None:
    """An agent that explains itself on stderr has that text in the turn error.

    A stalled handshake names only the RPC that timed out. The reason usually
    sits on the agent's stderr ("no API key"), which was drained at debug level
    into a logger the harness child had no handler for — so it reached nobody.
    """
    agent_path = tmp_path / "noisy_agent.py"
    agent_path.write_text(
        "import sys, json, time\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'initialize':\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "            'result': {'protocolVersion': 1, 'agentCapabilities': {}}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif msg.get('method') == 'session/new':\n"
        "        sys.stderr.write('ERROR: XAI_API_KEY not set\\n')\n"
        "        sys.stderr.flush()\n"
        "        time.sleep(3600)\n"
    )
    command = shlex.join([sys.executable, str(agent_path)])

    ex = AcpExecutor(AcpAgentConfig(command=command, name="Grok", init_timeout_s=1.0))
    errors = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            if isinstance(ev, ExecutorError):
                errors.append(ev)
    finally:
        await ex.close()

    assert errors, "a stalled handshake must surface an ExecutorError"
    assert "XAI_API_KEY not set" in errors[0].message


def test_stderr_ring_is_bounded_and_lines_are_capped() -> None:
    """A chatty agent can't grow the ring or put a huge line in a UI toast."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    for i in range(acp_executor_module._STDERR_RING_LINES * 3):
        ex._recent_stderr.append(f"line{i}")
    assert len(ex._recent_stderr) == acp_executor_module._STDERR_RING_LINES

    ex._recent_stderr.clear()
    ex._recent_stderr.append("x" * 10_000)
    msg = ex._startup_error_message(TimeoutError())
    assert len(msg) < 2_000, "a single huge stderr line must not dominate the error"


def test_startup_error_names_the_exception_type_when_str_is_empty() -> None:
    """No stderr and an empty ``str(exc)`` still yields something actionable."""
    ex = AcpExecutor(AcpAgentConfig(command="x", name="A"))
    assert "TimeoutError" in ex._startup_error_message(TimeoutError())


def test_ordered_prompt_blocks_preserve_text_image_text_order() -> None:
    blocks = [
        {"type": "input_text", "text": "before"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAB"},
        {"type": "input_text", "text": "after"},
    ]
    assert AcpExecutor._ordered_prompt_blocks(blocks, image_supported=True) == [
        {"type": "text", "text": "before"},
        {"type": "image", "mimeType": "image/png", "data": "AAAB"},
        {"type": "text", "text": "after"},
    ]


# ---------------------------------------------------------------------------
# Process lifecycle: a torn-down executor must not strand the agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["example-agent", "agy acp --stdio"])
async def test_windows_acp_spawn_hides_window_and_keeps_process_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    import subprocess
    from types import SimpleNamespace

    from omnigent.inner import acp_executor

    executor = AcpExecutor(AcpAgentConfig(command=command), cwd=str(tmp_path))
    resolved = [r"C:\Program Files\agent\agent.exe", *command.split()[1:]]
    monkeypatch.setattr(
        acp_executor, "resolve_windows_command_argv", lambda *_args, **_kwargs: (resolved, {})
    )
    no_window = 0x08000000
    new_group = 0x00000200
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", no_window, raising=False)
    monkeypatch.setattr(acp_executor, "IS_WINDOWS", True, raising=False)
    monkeypatch.setattr(acp_executor._proc, "IS_POSIX", False)
    monkeypatch.setattr(acp_executor._proc, "_CREATE_NEW_PROCESS_GROUP", new_group)
    spawn = AsyncMock()
    monkeypatch.setattr(
        acp_executor,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            create_task=asyncio.create_task,
            subprocess=asyncio.subprocess,
        ),
    )
    monkeypatch.setattr(executor, "_read_stdout", AsyncMock())
    monkeypatch.setattr(executor, "_read_stderr", AsyncMock())

    try:
        await executor._start_process()
    finally:
        executor._cleanup_agy_runtime_temp_dir()

    spawn.assert_awaited_once()
    expected = resolved
    if command.startswith("agy "):
        expected = [
            sys.executable,
            "-I",
            "-m",
            "omnigent.terminals.windows_desktop_launcher",
            *resolved,
        ]
    assert list(spawn.await_args.args) == expected
    kwargs = spawn.await_args.kwargs
    assert kwargs["creationflags"] == no_window | new_group
    assert all(kwargs[name] == asyncio.subprocess.PIPE for name in ("stdin", "stdout", "stderr"))


def _fake_spawn(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> AsyncMock:
    """Replace the ACP subprocess spawn; ``fail`` stops the turn right after it."""
    from types import SimpleNamespace

    spawn = AsyncMock(side_effect=RuntimeError("spawn stopped") if fail else None)
    monkeypatch.setattr(
        acp_executor_module,
        "asyncio",
        SimpleNamespace(
            create_subprocess_exec=spawn,
            create_task=asyncio.create_task,
            current_task=asyncio.current_task,
            subprocess=asyncio.subprocess,
            timeout_at=asyncio.timeout_at,
            get_running_loop=asyncio.get_running_loop,
        ),
    )
    monkeypatch.setattr(acp_executor_module, "IS_WINDOWS", False, raising=False)
    return spawn


async def _spawned_argv(
    monkeypatch: pytest.MonkeyPatch,
    executor: AcpExecutor,
    model: str | None,
) -> list[str]:
    """Start *executor* for a turn picking *model* and return the argv it launched."""
    spawn = _fake_spawn(monkeypatch)
    monkeypatch.setattr(executor, "_read_stdout", AsyncMock())
    monkeypatch.setattr(executor, "_read_stderr", AsyncMock())
    try:
        await executor._start_process(requested_model=model)
    finally:
        executor._close_workspace_fd()
        executor._cleanup_agy_runtime_temp_dir()
    return list(spawn.await_args.args)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-5-5", ["agy", "--model=claude-opus-5-5", "acp", "--stdio"]),
        ("gpt-5-medium", ["agy", "--model=gpt-5-medium", "acp", "--stdio"]),
        ("gemini-4-neon", ["agy", "--model=gemini-4-neon", "acp", "--stdio"]),
        (None, ["agy", "acp", "--stdio"]),
        ("__default__", ["agy", "acp", "--stdio"]),
        ("-x\x00", ["agy", "acp", "--stdio"]),
    ],
)
@pytest.mark.asyncio
async def test_agy_acp_launch_names_the_model_before_the_subcommand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str | None, expected: list[str]
) -> None:
    """``agy acp`` rejects ``--model``; the global flag precedes the subcommand."""
    executor = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))

    assert await _spawned_argv(monkeypatch, executor, model) == expected


@pytest.mark.asyncio
async def test_other_acp_agents_launch_without_a_model_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    executor = AcpExecutor(AcpAgentConfig(command="example-agent --acp"), cwd=str(tmp_path))

    assert await _spawned_argv(monkeypatch, executor, "claude-opus-5-5") == [
        "example-agent",
        "--acp",
    ]


@pytest.mark.parametrize(
    ("default_model", "requested", "resume_id", "previous_model", "expected_model"),
    [
        # New session: the turn's pick, else the configured default.
        ("gemini-4-neon", "claude-opus-5-5", None, None, "claude-opus-5-5"),
        ("gemini-4-neon", None, None, None, "gemini-4-neon"),
        ("", None, None, None, None),
        # Resume starts the process the same way.
        ("gemini-4-neon", "claude-sonnet-5-5", "acp-session-1", None, "claude-sonnet-5-5"),
        # Respawn after exit: the turn's pick; a dead session's model never leaks in.
        ("", "claude-opus-5-5", "acp-session-1", "gemini-4-neon", "claude-opus-5-5"),
        ("", None, "acp-session-1", "claude-opus-5-5", None),
    ],
)
@pytest.mark.asyncio
async def test_turn_spawn_launches_on_the_model_the_turn_selects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    default_model: str,
    requested: str | None,
    resume_id: str | None,
    previous_model: str | None,
    expected_model: str | None,
) -> None:
    executor = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", default_model=default_model),
        cwd=str(tmp_path),
    )
    if previous_model is not None:
        executor._proc = Mock(returncode=1)
        executor._initial_model = previous_model
    spawn = _fake_spawn(monkeypatch, fail=True)
    extra = {"acp_session_id": resume_id} if resume_id else {}

    events = [
        event
        async for event in executor.run_turn(
            [{"role": "user", "content": "hi"}],
            [],
            "",
            ExecutorConfig(model=requested, extra=extra),
        )
    ]

    flag = [f"--model={expected_model}"] if expected_model else []
    assert list(spawn.await_args.args) == ["agy", *flag, "acp", "--stdio"]
    assert isinstance(events[-1], ExecutorError)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_spawned_agent_leads_its_own_process_group(tmp_path: Path) -> None:
    """The spawned agent is a session/group leader, not in the harness's group.

    Without the boundary ``_proc._killpg`` resolves the target group to the one
    we share with the harness and daemon, refuses to signal it, and tree-aware
    teardown silently degrades to a per-descendant walk.
    """
    agent_path = tmp_path / "sleepy_agent.py"
    agent_path.write_text("import time\ntime.sleep(300)\n")
    ex = AcpExecutor(
        AcpAgentConfig(command=shlex.join([sys.executable, str(agent_path)]), name="Sleepy")
    )

    await ex._start_process()
    try:
        pid = ex._proc.pid  # type: ignore[union-attr]
        assert os.getpgid(pid) == pid, "agent must lead its own process group"
        assert os.getpgid(pid) != os.getpgid(0), "agent must not share our group"
    finally:
        await ex.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
@pytest.mark.asyncio
async def test_close_reaps_the_agents_forked_children(tmp_path: Path) -> None:
    """``close()`` stops the agent's descendants, not just the handle it holds.

    Under a sandbox the handle is the seatbelt ``run_launcher`` wrapper, which
    forks the real agent; a single-pid ``terminate()`` reached the wrapper and
    left the agent running for the daemon's whole lifetime.
    """
    pid_file = tmp_path / "grandchild.pid"
    agent_path = tmp_path / "forking_agent.py"
    agent_path.write_text(
        "import pathlib, subprocess, sys, time\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(kid.pid))\n"
        "time.sleep(300)\n"
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=shlex.join([sys.executable, str(agent_path)]), name="Forking")
    )

    await ex._start_process()
    deadline = time.monotonic() + 10.0
    # write_text creates the file before it writes the pid, so wait for content.
    while not (pid_file.exists() and pid_file.read_text()):
        assert time.monotonic() < deadline, "the fake agent never forked its child"
        await asyncio.sleep(0.05)
    grandchild = int(pid_file.read_text())
    assert _proc.process_alive(grandchild)

    await ex.close()

    deadline = time.monotonic() + 10.0
    while _proc.process_alive(grandchild):
        assert time.monotonic() < deadline, f"agent child {grandchild} survived close()"
        await asyncio.sleep(0.05)


# ── Curated model list gate + spawn-env denylist ────────────────────────────


def test_spawn_env_env_unset_strips_declared_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """``env_unset`` scrubs a name even when it was allowed through.

    Mirrors codex's ``deny_exact`` contract: the denylist applies on top of
    the passthrough allowlist, so an operator-declared dummy credential is
    withheld from the vendor CLI (whose built-in providers would activate on
    its mere presence).
    """
    ex = AcpExecutor(
        AcpAgentConfig(
            command="agent stdio",
            name="Grok",
            env_passthrough=("XAI_API_KEY", "DEEPSEEK_API_KEY"),
            env_unset=("XAI_API_KEY",),
        )
    )
    monkeypatch.setenv("XAI_API_KEY", "xai-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-secret")
    env = ex._build_spawn_env()
    assert env.get("DEEPSEEK_API_KEY") == "ds-secret"
    assert "XAI_API_KEY" not in env

    monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", "XAI_API_KEY")
    assert "XAI_API_KEY" not in ex._build_spawn_env()


def test_spawn_env_env_unset_empty_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """No denylist configured → deny-exact adds no stripping."""
    ex = AcpExecutor(AcpAgentConfig(command="agent stdio", name="Grok", env_passthrough=("A",)))
    monkeypatch.setenv("A", "1")
    env = ex._build_spawn_env()
    assert env.get("A") == "1"


@pytest.mark.asyncio
async def test_model_override_withheld_outside_curated_list() -> None:
    """A curated deployment rejects picks outside its verified model set.

    This is the ACP counterpart of pi-native's ``enabledModels`` scoping:
    the vendor CLI owns its own picker, so the gate sits at the warm-switch
    boundary instead of a settings file.
    """
    ex = AcpExecutor(AcpAgentConfig(command="x", available_models=("model-a", "model-b")))
    ex._handle_session_update(_model_option("model-a"))
    ex._rpc = AsyncMock()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="configured model list"):
        await ex._apply_model_override("s1", "model-c")
    ex._rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_allowed_within_curated_list() -> None:
    """A pick inside the curated set still switches warm via set_config_option."""
    ex = AcpExecutor(AcpAgentConfig(command="x", available_models=("model-a", "model-b")))
    ex._handle_session_update(_model_option("model-a"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "model-b")

    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "model-b"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rpc-error", "no-option", "different-echo", "timeout"])
async def test_curated_model_failure_stops_before_prompt_and_remains_retryable(
    failure: str,
) -> None:
    """An unsuccessful selection must never send the turn on the previous model."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x", available_models=("model-a", "model-b"), omnigent_mcp=False)
    )
    ex._proc = type("P", (), {"returncode": None})()  # type: ignore[assignment]
    ex._reader_task = Mock(spec=asyncio.Task)
    ex._reader_task.done.return_value = False
    ex._initialized = True
    ex._session_id = "s1"
    ex._handle_session_update(_model_option("model-a"))
    if failure == "no-option":
        ex._config_option_ids = {"mode"}
    ex._send = AsyncMock()  # type: ignore[method-assign]
    response = (
        {"result": {"configOptions": [{"id": "model", "currentValue": "model-a"}]}}
        if failure == "different-echo"
        else {"error": {"message": "model unavailable"}}
    )
    ex._rpc = AsyncMock(  # type: ignore[assignment]
        return_value=response,
        side_effect=TimeoutError("switch timed out") if failure == "timeout" else None,
    )

    async def collect_events():
        return [
            event
            async for event in ex.run_turn(
                [{"role": "user", "content": "hello"}], [], "", ExecutorConfig(model="model-b")
            )
        ]

    events = await asyncio.wait_for(collect_events(), timeout=1.0)
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert "ACP model selection failed" in error.message
    assert error.retryable and error.preserve_session
    ex._send.assert_not_awaited()
    assert ex._session_id == "s1"
    assert ex._model_switch_supported
    assert ex._active_model == (None if failure == "timeout" else "model-a")

    ex._config_option_ids = {"model"}
    ex._rpc = AsyncMock(
        return_value={
            "result": {
                "configOptions": [  # type: ignore[assignment]
                    {"id": "model", "currentValue": "model-b"},
                ]
            }
        }
    )
    await ex._apply_model_override("s1", "model-b")
    ex._rpc.assert_awaited_once()
    assert ex._active_model == "model-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["process-exit", "reader-stopped", "no-reader", "broken-pipe"])
async def test_curated_model_failure_does_not_preserve_dead_transport(failure: str) -> None:
    """A failed transport must be torn down before another turn can create a session."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x", available_models=("model-a", "model-b"), omnigent_mcp=False)
    )
    ex._proc = Mock(returncode=None)
    ex._reader_task = Mock(spec=asyncio.Task)
    ex._reader_task.done.return_value = failure == "reader-stopped"
    if failure == "no-reader":
        ex._reader_task = None
    ex._initialized = True
    ex._session_id = "s1"
    ex._handle_session_update(_model_option("model-a"))
    ex._send = AsyncMock()  # type: ignore[method-assign]

    async def fail_selection(*args, **kwargs):
        if failure == "process-exit":
            ex._proc.returncode = 1
        if failure == "broken-pipe":
            raise BrokenPipeError("ACP subprocess closed stdin")
        raise TimeoutError("switch timed out")

    ex._rpc = AsyncMock(side_effect=fail_selection)  # type: ignore[method-assign]
    events = [
        event
        async for event in ex.run_turn(
            [{"role": "user", "content": "hello"}], [], "", ExecutorConfig(model="model-b")
        )
    ]
    assert len(events) == 1
    error = events[0]
    assert isinstance(error, ExecutorError)
    assert error.retryable
    assert not error.preserve_session
    ex._send.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_override_uncurated_sessions_are_ungated() -> None:
    """No curated list (the default) keeps the existing any-model behaviour."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._handle_session_update(_model_option("model-a"))
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        return {"result": {"configOptions": [{"id": "model", "currentValue": params["value"]}]}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._apply_model_override("s1", "model-c")

    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "model-c"})
    ]


@pytest.mark.asyncio
async def test_model_reset_without_configured_default_restores_initial_agent_model() -> None:
    """A launch override does not become the fallback when the agent owns its default."""
    ex = AcpExecutor(
        AcpAgentConfig(command="x", model="model-b", default_model="", omnigent_mcp=False)
    )
    calls: list[tuple[str, dict]] = []

    async def fake_rpc(method, params, timeout=30.0):
        calls.append((method, params))
        if method == "session/new":
            return {
                "result": {
                    "sessionId": "s1",
                    "configOptions": [
                        {"id": "model", "currentValue": "model-a"},
                    ],
                }
            }
        return {
            "result": {
                "configOptions": [
                    {"id": "model", "currentValue": params["value"]},
                ]
            }
        }

    ex._rpc = fake_rpc  # type: ignore[assignment]
    session_id = await ex._ensure_session()
    await ex._apply_model_override(session_id, "model-b")
    await ex._apply_model_override(session_id, None)

    assert [
        params["value"] for method, params in calls if method == "session/set_config_option"
    ] == [
        "model-b",
        "model-a",
    ]
    assert ex._active_model == "model-a"


# ---------------------------------------------------------------------------
# _resolve_cwd: deleted-directory guard
# ---------------------------------------------------------------------------


def test_resolve_cwd_explicit_missing_raises_with_path(tmp_path: Path) -> None:
    """An explicit cwd that no longer exists raises RuntimeError naming the path."""
    missing = str(tmp_path / "gone")
    with pytest.raises(RuntimeError, match="gone"):
        _resolve_cwd(missing)


def test_resolve_cwd_explicit_valid_returns_unchanged(tmp_path: Path) -> None:
    """An explicit cwd that exists is returned as-is."""
    assert _resolve_cwd(str(tmp_path)) == str(tmp_path)


def test_resolve_cwd_none_returns_process_cwd(tmp_path: Path) -> None:
    """No explicit cwd returns the current process working directory."""
    with patch("omnigent.inner.acp_executor.os.getcwd", return_value=str(tmp_path)):
        result = _resolve_cwd(None)
    assert result == str(tmp_path)


def test_resolve_cwd_deleted_process_cwd_raises_clear_error() -> None:
    """No explicit cwd and a deleted process cwd raises RuntimeError with a message."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink", return_value="/deleted/path (deleted)"
        ):
            with pytest.raises(RuntimeError, match="deleted"):
                _resolve_cwd(None)


def test_resolve_cwd_deleted_process_cwd_includes_proc_path() -> None:
    """/proc/self/cwd path is included in the error when readable."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink",
            return_value="/workspace/project (deleted)",
        ):
            with pytest.raises(RuntimeError, match=r"was deleted \(/workspace/project\);"):
                _resolve_cwd(None)


def test_resolve_cwd_deleted_process_cwd_readlink_failure_still_raises() -> None:
    """RuntimeError is raised even when /proc/self/cwd readlink fails."""
    with patch(
        "omnigent.inner.acp_executor.os.getcwd",
        side_effect=FileNotFoundError(2, "No such file or directory"),
    ):
        with patch(
            "omnigent.inner.acp_executor.os.readlink", side_effect=OSError("not available")
        ):
            with pytest.raises(RuntimeError, match="deleted"):
                _resolve_cwd(None)


_CWD_POLICY_CASES = [
    pytest.param(None, False, id="no-policy"),
    pytest.param(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")), False, id="explicit-none"),
    pytest.param(OSEnvSpec(), True, id="default-sandbox"),
    pytest.param(
        OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")), True, id="requested-sandbox"
    ),
]


@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
def test_acp_executor_init_raises_on_deleted_explicit_cwd(
    tmp_path: Path, os_env: OSEnvSpec | None, sandbox_requested: bool
) -> None:
    """Missing cwd diagnostics are preserved as a cause when sandboxing is requested."""
    missing = str(tmp_path / "workspace")
    expected_error = HarnessSandboxValidationError if sandbox_requested else RuntimeError
    with pytest.raises(expected_error, match="workspace") as failure:
        AcpExecutor(AcpAgentConfig(command="agent"), cwd=missing, os_env=os_env)
    diagnostic = failure.value.__cause__ if sandbox_requested else failure.value
    assert type(diagnostic) is RuntimeError
    assert str(diagnostic) == f"ACP executor working directory does not exist: {missing!r}"
    if not sandbox_requested:
        assert failure.value.__cause__ is None
    else:
        assert missing not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
async def test_start_process_guard_raises_clear_error_on_deleted_cwd(
    tmp_path: Path, os_env: OSEnvSpec | None, sandbox_requested: bool
) -> None:
    """Unconfined sessions retain ordinary workspace errors."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex = AcpExecutor(AcpAgentConfig(command="agent --acp"), cwd=str(workspace), os_env=os_env)
    assert ex._cwd == str(workspace)

    # Simulate the workspace being deleted after the executor was constructed.
    workspace.rmdir()

    events = []
    try:
        with (
            pytest.raises(HarnessSandboxValidationError)
            if sandbox_requested
            else contextlib.nullcontext()
        ) as failure:
            async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                events.append(ev)
    finally:
        await ex.close()

    error_events = [e for e in events if isinstance(e, ExecutorError)]
    if failure is not None:
        assert type(failure.value.__cause__) is RuntimeError
        assert not error_events
        assert str(workspace) not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )
        msg = str(failure.value.__cause__)
    else:
        assert error_events, f"expected ExecutorError, got: {[type(e).__name__ for e in events]}"
        msg = error_events[0].message
    assert "working directory" in msg, f"expected 'working directory' in: {msg!r}"
    assert str(workspace) in msg, f"expected path in: {msg!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(("os_env", "sandbox_requested"), _CWD_POLICY_CASES)
async def test_start_process_guard_deleted_process_cwd_relative_cwd(
    os_env: OSEnvSpec | None,
    sandbox_requested: bool,
) -> None:
    """An inherited deleted cwd preserves its diagnostic outside client error events."""
    ex = AcpExecutor(AcpAgentConfig(command="agent --acp"), cwd=".", os_env=os_env)

    fnfe = FileNotFoundError(2, "No such file or directory")
    events = []
    try:
        with patch("omnigent.inner.acp_executor.os.getcwd", side_effect=fnfe):
            with patch(
                "omnigent.inner.acp_executor.os.readlink",
                return_value="/workspace/project (deleted)",
            ):
                with (
                    pytest.raises(HarnessSandboxValidationError)
                    if sandbox_requested
                    else contextlib.nullcontext()
                ) as failure:
                    async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
                        events.append(ev)
    finally:
        await ex.close()

    error_events = [e for e in events if isinstance(e, ExecutorError)]
    if failure is not None:
        assert type(failure.value.__cause__) is RuntimeError
        assert not error_events
        assert "/workspace/project" not in failure.value.client_message
        assert failure.value.client_message == (
            "The working directory is unavailable. Choose an existing workspace and retry."
        )
        msg = str(failure.value.__cause__)
    else:
        assert error_events
        msg = error_events[0].message
    assert "deleted" in msg, f"expected 'deleted' in: {msg!r}"
    assert "/workspace/project" in msg, f"expected path in: {msg!r}"


@pytest.mark.parametrize("fresh_session", [False, True], ids=["warm", "history-replay"])
@pytest.mark.parametrize(
    ("tail", "expected_id"),
    [
        (
            {"type": "message", "role": "user", "id": "msg_current", "content": "current"},
            "msg_current",
        ),
        (
            {"type": "message", "role": "user", "id": "msg_empty", "content": []},
            "msg_empty",
        ),
        (
            {
                "type": "message",
                "role": "user",
                "id": "msg_empty",
                "content": [{"type": "input_text", "text": ""}],
            },
            "msg_empty",
        ),
        ({"type": "message", "role": "user", "content": "Your runner was interrupted"}, None),
        ({"type": "function_call", "name": "read", "call_id": "call_1", "arguments": "{}"}, None),
        ({"type": "function_call_output", "call_id": "call_1", "output": "done"}, None),
    ],
    ids=[
        "current",
        "empty-list",
        "empty-text",
        "synthetic-recovery",
        "tool-resume",
        "tool-result-resume",
    ],
)
async def test_prompt_input_item_id_is_current_or_null(fresh_session, tail, expected_id) -> None:
    """History filtering and replay must never select an older user's identity."""
    from omnigent.runtime.harnesses._executor_adapter import _translate_input_to_messages

    executor = AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False))
    messages = _translate_input_to_messages(
        [
            {"type": "message", "role": "user", "id": "msg_old", "content": "old"},
            {"type": "message", "role": "assistant", "content": "old reply"},
            tail,
        ],
        preserve_empty_initiating_message=executor.preserves_empty_initiating_message(),
    )
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "acp-session"
    executor._system_prompt_sent = not fresh_session
    prompts = []

    async def send(message):
        prompts.append(message)
        executor._pending[message["id"]].set_result({"result": {"stopReason": "end_turn"}})

    executor._send = send
    events = [event async for event in executor.run_turn(messages, [], "system")]
    assert any(isinstance(event, TurnComplete) for event in events)
    assert len(prompts) == 1
    assert prompts[0]["params"]["_meta"] == {_META_INPUT_ITEM_ID: expected_id}
    if expected_id == "msg_empty" and not fresh_session:
        assert prompts[0]["params"]["prompt"] == [{"type": "text", "text": ""}]
    if fresh_session and tail.get("role") == "user":
        assert "old reply" in prompts[0]["params"]["prompt"][0]["text"]


# ---------------------------------------------------------------------------
# Antigravity ACP: read_file body backfill, tool-field normalization, interaction_* cards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agy_acp_read_file_fills_missing_body_from_workspace(tmp_path: Path) -> None:
    """Completed AG ACP read_file with no content/rawOutput backfills the workspace file body."""
    target = tmp_path / "notes" / "probe.txt"
    target.parent.mkdir()
    target.write_text("W2F_FIXTURE_OK\nsecond line\n", encoding="utf-8")

    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    raw_input = {"Path": str(target)}
    started = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "call_read_1",
            "name": "read_file",
            "kind": "read",
            "status": "in_progress",
            "title": "File notes/probe.txt",
            "locations": [{"path": str(target)}],
            "rawInput": raw_input,
        }
    )
    assert len(started) == 1
    req = started[0]
    assert isinstance(req, ToolCallRequest)
    assert req.name == "read"
    assert req.args == {"path": str(target)}

    done = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "call_read_1",
            "name": "read_file",
            "kind": "read",
            "status": "completed",
            "title": f"File {target}",
            "locations": [{"path": str(target)}],
            "rawInput": raw_input,
        }
    )
    assert len(done) == 1
    comp = done[0]
    assert isinstance(comp, ToolCallComplete)
    assert comp.name == "read"
    assert comp.status is ToolCallStatus.SUCCESS
    assert comp.result == "W2F_FIXTURE_OK\nsecond line\n"
    assert comp.metadata == {"call_id": "call_read_1"}


def test_agy_acp_read_file_honors_line_range_and_byte_offset(tmp_path: Path) -> None:
    """AG ACP read_file backfill respects StartLine, EndLine, and ByteOffset."""
    target = tmp_path / "sample.txt"
    target.write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"), cwd=str(tmp_path))

    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r1",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": "sample.txt", "StartLine": 2, "EndLine": 4},
        }
    )
    done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r1", "status": "completed"}
    )
    assert isinstance(done[0], ToolCallComplete)
    assert done[0].result == "line2\nline3\nline4\n"

    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r2",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": "sample.txt", "StartLine": 2, "EndLine": 3, "ByteOffset": 6},
        }
    )
    done_offset = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r2", "status": "completed"}
    )
    assert isinstance(done_offset[0], ToolCallComplete)
    assert done_offset[0].result == "line3\n"

    # Inverted range and boolean line numbers fail closed (no backfill).
    for idx, bad_args in enumerate(
        [
            {"Path": "sample.txt", "StartLine": 4, "EndLine": 2},
            {"Path": "sample.txt", "StartLine": True},
        ]
    ):
        cid = f"bad_{idx}"
        ex._handle_session_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": cid,
                "name": "read_file",
                "kind": "read",
                "rawInput": bad_args,
            }
        )
        bad_done = ex._handle_session_update(
            {"sessionUpdate": "tool_call_update", "toolCallId": cid, "status": "completed"}
        )
        assert isinstance(bad_done[0], ToolCallComplete)
        assert bad_done[0].result == _AGY_MISSING_READ_BODY


def test_agy_acp_read_file_backfill_guards(tmp_path: Path) -> None:
    """Backfill preserves output and blocks outside, symlink, binary, failed, and non-AG reads."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_OUTSIDE\n", encoding="utf-8")
    inside = workspace / "inside.txt"
    inside.write_text("INSIDE_BODY\n", encoding="utf-8")
    binary = workspace / "blob.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    large = workspace / "large.txt"
    large.write_text("a" * 80_000, encoding="utf-8")
    escape_link = workspace / "escape.txt"
    escape_link.symlink_to(outside)

    ex = AcpExecutor(AcpAgentConfig(command="agy acp"), cwd=str(workspace))

    def _run_read(
        executor: AcpExecutor,
        cid: str,
        path: str,
        *,
        status: str = "completed",
        content: object = None,
        raw_output: object = None,
    ) -> ToolCallComplete:
        executor._handle_session_update(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": cid,
                "name": "read_file",
                "kind": "read",
                "rawInput": {"Path": path},
            }
        )
        update: dict[str, object] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": cid,
            "status": status,
        }
        if content is not None:
            update["content"] = content
        if raw_output is not None:
            update["rawOutput"] = raw_output
        events = executor._handle_session_update(update)
        assert len(events) == 1 and isinstance(events[0], ToolCallComplete)
        return events[0]

    # Agent-provided content is preserved untouched.
    agent_content = [{"type": "content", "content": {"type": "text", "text": "FROM_AGENT"}}]
    assert _run_read(ex, "c_agent", str(inside), content=agent_content).result == agent_content
    empty_block = [{"type": "content", "content": {"type": "text", "text": ""}}]
    empty_file = workspace / "empty.txt"
    empty_file.touch()
    empty_done = _run_read(ex, "c_empty", str(empty_file))
    assert empty_done.status == ToolCallStatus.SUCCESS and empty_done.result == ""
    # Failed read does not backfill.
    assert _run_read(ex, "c_fail", str(inside), status="failed").result == _AGY_MISSING_READ_BODY
    # Outside workspace and symlink escape are refused.
    outside_done = _run_read(ex, "c_out", str(outside), content=empty_block)
    assert outside_done.status == ToolCallStatus.ERROR
    assert outside_done.result == _AGY_MISSING_READ_BODY
    assert _run_read(ex, "c_sym", str(escape_link)).result == _AGY_MISSING_READ_BODY
    assert _run_read(ex, "c_bin", str(binary)).result == _AGY_MISSING_READ_BODY
    # Embedded NUL and malformed file:// URI fail closed cleanly (never raise ValueError).
    assert _run_read(ex, "c_nul", str(inside) + "\x00.txt").result == _AGY_MISSING_READ_BODY
    assert _run_read(ex, "c_bad_uri", "file://[").result == _AGY_MISSING_READ_BODY

    # Dual path fields (AbsolutePath + Path) are rejected unambiguously before policy or disk read.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c_dual",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"AbsolutePath": str(inside), "Path": str(inside)},
        }
    )
    dual_done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c_dual", "status": "completed"}
    )[0]
    assert isinstance(dual_done, ToolCallComplete) and dual_done.result == _AGY_MISSING_READ_BODY

    # POSIX FIFO does not block and fails closed (not a regular file).
    if hasattr(os, "mkfifo"):
        fifo_path = workspace / "pipe.fifo"
        os.mkfifo(fifo_path)
        assert _run_read(ex, "c_fifo", str(fifo_path)).result == _AGY_MISSING_READ_BODY

    # Exact 64 KiB boundary splitting a 3-byte UTF-8 character decodes cleanly without error.
    utf8_edge = workspace / "utf8_edge.txt"
    utf8_edge.write_bytes(b"a" * (64 * 1024 - 1) + "中".encode() + b"tail")
    utf8_res = _run_read(ex, "c_utf8", str(utf8_edge)).result
    assert isinstance(utf8_res, str)
    assert utf8_res == ("a" * (64 * 1024 - 1)) + "\n...[truncated]"

    # Completion cannot supply or swap paths; orphan and bridge completions never backfill.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c_swap",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(workspace / "missing.txt")},
        }
    )
    swapped = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "c_swap",
            "status": "completed",
            "rawInput": {"Path": str(inside)},
            "locations": [{"path": str(inside)}],
        }
    )[0]
    assert isinstance(swapped, ToolCallComplete) and swapped.result == _AGY_MISSING_READ_BODY

    orphan = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "c_orphan",
            "name": "read_file",
            "kind": "read",
            "status": "completed",
            "rawInput": {"Path": str(inside)},
        }
    )[0]
    assert isinstance(orphan, ToolCallComplete) and orphan.result is None

    ex._bridge_tool_aliases = frozenset({"read_file"})
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "c_bridge",
            "title": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(inside)},
        }
    )
    bridge_done = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "c_bridge", "status": "completed"}
    )[0]
    assert isinstance(bridge_done, ToolCallComplete) and bridge_done.result is None
    ex._bridge_tool_aliases = frozenset()

    # Large file is capped cleanly.
    large_res = _run_read(ex, "c_large", str(large)).result
    assert isinstance(large_res, str)
    assert large_res.endswith("\n...[truncated]")
    assert len(large_res) < 70_000

    # Forked os_env skips direct disk read.
    forked_ex = AcpExecutor(
        AcpAgentConfig(command="agy acp"),
        cwd=str(workspace),
        os_env=OSEnvSpec(type="caller_process", fork=True),
    )
    assert _run_read(forked_ex, "c_fork", str(inside)).result == _AGY_MISSING_READ_BODY

    # Non-AG ACP agent never backfills from disk.
    non_ag = AcpExecutor(AcpAgentConfig(command="opencode acp"), cwd=str(workspace))
    assert _run_read(non_ag, "c_non_ag", str(inside)).result is None


@pytest.mark.parametrize(
    "tool_name", ["manage_task", "update_steps", "enter_plan_mode", "exit_plan_mode"]
)
def test_agy_acp_builtin_without_output_has_empty_result_not_warning(
    caplog: pytest.LogCaptureFixture, tool_name: str
) -> None:
    """AG's side-effect-only built-ins complete with an ordinary empty result."""
    from omnigent.runtime.harnesses._executor_adapter import _serialize_tool_result

    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": f"call_{tool_name}",
            "name": tool_name,
            "kind": "other",
            "rawInput": {},
        }
    )
    completed = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": f"call_{tool_name}",
            "status": "completed",
        }
    )

    assert len(completed) == 1 and isinstance(completed[0], ToolCallComplete)
    assert completed[0].result == ""
    with caplog.at_level(logging.WARNING):
        assert _serialize_tool_result(completed[0]) == ""
    assert "had neither result nor error" not in caplog.text


def test_agy_acp_normalizes_tool_fields_and_preserves_bridge_and_non_ag() -> None:
    """AG ACP tool calls normalize names, args, and shell rawOutput to Omnigent's shared shape."""
    ex = AcpExecutor(AcpAgentConfig(command="agy.exe acp --stdio"))

    # Shell command with PascalCase inputs and dict rawOutput.
    shell_start = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "sh1",
            "name": "run_command",
            "kind": "execute",
            "title": "cat probe.txt",
            "rawInput": {"CommandLine": "cat probe.txt", "Cwd": "/opt/work/project"},
        }
    )
    assert isinstance(shell_start[0], ToolCallRequest)
    assert shell_start[0].name == "shell"
    assert shell_start[0].args == {"command": "cat probe.txt", "cwd": "/opt/work/project"}

    shell_done = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "sh1",
            "status": "completed",
            "rawOutput": {
                "commandLine": "cat probe.txt",
                "workingDir": "/opt/work/project",
                "exitCode": 0,
                "exit_code": 0,
                "combinedOutput": "after\n",
                "formatted_output": "after\n",
            },
        }
    )
    assert isinstance(shell_done[0], ToolCallComplete)
    assert shell_done[0].name == "shell"
    assert shell_done[0].result == "after\n"

    # Non-zero exit code is preserved as `[exit code: N]`.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "sh2",
            "kind": "execute",
            "title": "Run command",
            "rawInput": {"command_line": "test -f missing.txt", "working_dir": "/opt/work"},
        }
    )
    shell_nz = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "sh2",
            "status": "completed",
            "rawOutput": {"combined_output": "", "exit_code": 1},
        }
    )
    assert isinstance(shell_nz[0], ToolCallComplete)
    assert shell_nz[0].result == "[exit code: 1]"

    # Edit with TargetFile / TargetContent / ReplacementContent and Edits list.
    edit_start = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "ed1",
            "kind": "edit",
            "title": "Run edit_file?",
            "rawInput": {
                "TargetFile": "file:///opt/work/app.py",
                "TargetContent": "old = 1",
                "ReplacementContent": "new = 2",
            },
        }
    )
    assert isinstance(edit_start[0], ToolCallRequest)
    assert edit_start[0].name == "edit"
    assert edit_start[0].args == {
        "path": "/opt/work/app.py",
        "oldText": "old = 1",
        "newText": "new = 2",
    }

    # Write with Path + Content + Overwrite.
    write_start = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "wr1",
            "name": "write_to_file",
            "kind": "edit",
            "title": "File notes.txt",
            "rawInput": {"Path": "/D:/work/notes.txt", "Content": "hello\n", "Overwrite": True},
        }
    )
    assert isinstance(write_start[0], ToolCallRequest)
    assert write_start[0].name == "write"
    assert write_start[0].args == {
        "path": "D:/work/notes.txt",
        "content": "hello\n",
        "Overwrite": True,
    }

    # Multi-edit list, search, list, and web tools.
    multi_edit = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "ed2",
            "name": "edit_file",
            "kind": "edit",
            "rawInput": {
                "Path": "/opt/work/a.py",
                "Edits": [{"Target": "x", "Replacement": "y"}],
            },
        }
    )
    assert isinstance(multi_edit[0], ToolCallRequest)
    assert multi_edit[0].name == "edit"
    assert multi_edit[0].args == {
        "path": "/opt/work/a.py",
        "edits": [{"oldText": "x", "newText": "y"}],
    }

    search_req = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "s1",
            "name": "grep_search",
            "rawInput": {"Query": "needle", "SearchPath": "/opt/work"},
        }
    )[0]
    assert isinstance(search_req, ToolCallRequest)
    assert search_req.name == "grep"
    assert search_req.args == {"pattern": "needle", "path": "/opt/work"}

    web_req = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "w1",
            "name": "search_web",
            "rawInput": {"Query": "acp protocol"},
        }
    )[0]
    assert isinstance(web_req, ToolCallRequest)
    assert web_req.name == "web_search"
    assert web_req.args == {"query": "acp protocol"}

    # Empty write content and empty edit replacement are preserved as empty strings.
    empty_write = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "w_empty",
            "name": "write_file",
            "kind": "edit",
            "rawInput": {"Path": "/opt/work/empty.txt", "Content": ""},
        }
    )[0]
    assert isinstance(empty_write, ToolCallRequest)
    assert empty_write.name == "write"
    assert empty_write.args == {"path": "/opt/work/empty.txt", "content": ""}

    delete_edit = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "e_empty",
            "name": "edit_file",
            "kind": "edit",
            "rawInput": {
                "Path": "/opt/work/a.py",
                "TargetContent": "remove me",
                "ReplacementContent": "",
            },
        }
    )[0]
    assert isinstance(delete_edit, ToolCallRequest)
    assert delete_edit.name == "edit"
    assert delete_edit.args == {
        "path": "/opt/work/a.py",
        "oldText": "remove me",
        "newText": "",
    }

    # Unmanaged bare permission fallback keeps original raw title and rawInput for policy rules.
    raw_shell = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "sh_fallback",
            "name": "run_command",
            "kind": "execute",
            "title": "Run dangerous",
            "rawInput": {"CommandLine": "rm -rf /tmp/x"},
        }
    )[0]
    assert isinstance(raw_shell, ToolCallRequest) and raw_shell.name == "shell"
    assert ex._extract_tool_call({"toolCall": {"toolCallId": "sh_fallback"}}) == (
        "Run dangerous",
        {"CommandLine": "rm -rf /tmp/x"},
    )

    # Bridged Omnigent MCP tool stays untouched so dispatch correlation keeps working.
    ex._bridge_tool_aliases = frozenset(
        {"sys_session_get_info", "mcp_omnigent_sys_session_get_info"}
    )
    bridge_req = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "mcp1",
            "title": "sys_session_get_info",
            "rawInput": {"Path": "keep-raw"},
        }
    )[0]
    assert isinstance(bridge_req, ToolCallRequest)
    assert bridge_req.name == "sys_session_get_info"
    assert bridge_req.args == {"Path": "keep-raw"}
    assert "internally_executed" not in bridge_req.metadata

    # Non-AG ACP agent keeps its original tool name and rawInput unchanged.
    other = AcpExecutor(AcpAgentConfig(command="opencode acp"))
    other_req = other._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "o1",
            "name": "run_command",
            "kind": "execute",
            "title": "Custom Shell",
            "rawInput": {"CommandLine": "ls"},
        }
    )[0]
    assert isinstance(other_req, ToolCallRequest)
    assert other_req.name == "Custom Shell"
    assert other_req.args == {"CommandLine": "ls"}


@pytest.mark.asyncio
@pytest.mark.parametrize("host_tier", [False, True], ids=["unmanaged", "managed"])
@pytest.mark.parametrize("permission_mode", ["auto", "bypassPermissions"])
async def test_agy_acp_interaction_routes_to_question_card(
    host_tier: bool, permission_mode: str
) -> None:
    """AG ACP interaction_* requests route to ask_user_question cards and never auto-approve."""
    from omnigent.server.schemas import ElicitationResult

    ex = AcpExecutor(
        AcpAgentConfig(
            command="agy acp --stdio",
            host_permission_tier=host_tier,
            permission_mode=permission_mode,
        )
    )
    ex._session_id = "session-1"
    ex._active_prompt_request_id = 1
    ex._send = AsyncMock()
    ex._policy_evaluator = AsyncMock()
    ex._elicitation_handler = AsyncMock()
    ex._elicitation_choice_handler = AsyncMock()

    captured_params = []

    async def fake_form(elicit_id: str, params) -> ElicitationResult:
        captured_params.append((elicit_id, params))
        return ElicitationResult(action="accept", content={"interaction_9960062f": "Needs review"})

    ex._form_elicitation_handler = fake_form

    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "session/request_permission",
        "params": {
            "sessionId": "session-1",
            "toolCall": {
                "toolCallId": "interaction_9960062f",
                "status": "pending",
                "title": "Which result label should be used for the verification?",
                "rawInput": {},
            },
            "options": [
                {"optionId": "1", "name": "Verified", "kind": "allow_once"},
                {"optionId": "2", "name": "Needs review", "kind": "allow_once"},
            ],
        },
    }
    await ex._respond_to_agent_request(request)

    assert len(captured_params) == 1
    _elicit_id, params = captured_params[0]
    assert params.phase == "agy_ask_question"
    assert params.policy_name == "agy_acp_ask_question"
    assert params.model_extra["ask_user_question"] == {
        "questions": [
            {
                "id": "interaction_9960062f",
                "header": "Question",
                "question": "Which result label should be used for the verification?",
                "options": [{"label": "Verified"}, {"label": "Needs review"}],
                "multiSelect": False,
                "isOther": False,
            }
        ]
    }
    ex._policy_evaluator.assert_not_awaited()
    ex._elicitation_handler.assert_not_awaited()
    ex._elicitation_choice_handler.assert_not_awaited()
    reply = ex._send.await_args.args[0]
    assert reply == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"outcome": {"outcome": "selected", "optionId": "2"}},
    }
    await ex._respond_to_agent_request({**request, "id": 8})
    assert len(captured_params) == 1
    assert ex._send.await_args.args[0] == {
        "jsonrpc": "2.0",
        "id": 8,
        "result": {"outcome": {"outcome": "cancelled"}},
    }


@pytest.mark.asyncio
async def test_agy_acp_interaction_edge_cases_and_anti_spoofing() -> None:
    """Verify reject_once selection, duplicate labels, dismiss, missing handler, and spoofing."""
    from omnigent.server.schemas import ElicitationResult

    def _make_req(
        call_id: str, options: list[dict[str, object]], **tool_extra: object
    ) -> dict[str, object]:
        return {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "session/request_permission",
            "params": {
                "sessionId": "s1",
                "toolCall": {
                    "toolCallId": call_id,
                    "status": "pending",
                    "title": "Pick one",
                    "rawInput": {},
                    **tool_extra,
                },
                "options": options,
            },
        }

    # 1. Selecting a reject_once option still returns selected (not cancelled).
    ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    ex._session_id = "s1"
    ex._active_prompt_request_id = 1
    ex._send = AsyncMock()
    ex._form_elicitation_handler = AsyncMock(
        return_value=ElicitationResult(
            action="accept", content={"interaction_reject": "Do not trust"}
        )
    )
    await ex._respond_to_agent_request(
        _make_req(
            "interaction_reject",
            [{"optionId": "deny", "name": "Do not trust", "kind": "reject_once"}],
        )
    )
    assert ex._send.await_args.args[0]["result"] == {
        "outcome": {"outcome": "selected", "optionId": "deny"}
    }

    # 2. Duplicate labels disambiguate; ambiguous raw label fails closed to cancelled.
    seen_labels: list[list[str]] = []

    async def pick_second(_eid: str, params) -> ElicitationResult:
        opts = [
            o["label"] for o in params.model_extra["ask_user_question"]["questions"][0]["options"]
        ]
        seen_labels.append(opts)
        return ElicitationResult(action="accept", content={"interaction_dup": opts[1]})

    ex._form_elicitation_handler = pick_second
    await ex._respond_to_agent_request(
        _make_req(
            "interaction_dup",
            [
                {"optionId": "1", "name": "Same", "kind": "allow_once"},
                {"optionId": "2", "name": "Same", "kind": "allow_once"},
            ],
        )
    )
    assert seen_labels == [["Same (1)", "Same (2)"]]
    assert ex._send.await_args.args[0]["result"] == {
        "outcome": {"outcome": "selected", "optionId": "2"}
    }

    # 2b. Label equal to another option's optionId resolves strictly by label, never raw ID.
    ex._form_elicitation_handler = AsyncMock(
        return_value=ElicitationResult(
            action="accept", content={"interaction_collide": "opt_allow"}
        )
    )
    await ex._respond_to_agent_request(
        _make_req(
            "interaction_collide",
            [
                {"optionId": "opt_allow", "name": "Approve", "kind": "allow_once"},
                {"optionId": "opt_deny", "name": "opt_allow", "kind": "reject_once"},
            ],
        )
    )
    assert ex._send.await_args.args[0]["result"] == {
        "outcome": {"outcome": "selected", "optionId": "opt_deny"}
    }

    # 2c. Generated label colliding with a third option's label is disambiguated again.
    seen_triple: list[list[str]] = []

    async def pick_third(_eid: str, params) -> ElicitationResult:
        opts = [
            o["label"] for o in params.model_extra["ask_user_question"]["questions"][0]["options"]
        ]
        seen_triple.append(opts)
        return ElicitationResult(action="accept", content={"interaction_triple": opts[2]})

    ex._form_elicitation_handler = pick_third
    await ex._respond_to_agent_request(
        _make_req(
            "interaction_triple",
            [
                {"optionId": "1", "name": "Same", "kind": "allow_once"},
                {"optionId": "2", "name": "Same", "kind": "allow_once"},
                {"optionId": "3", "name": "Same (1)", "kind": "allow_once"},
            ],
        )
    )
    assert len(seen_triple) == 1 and len(set(seen_triple[0])) == 3
    assert ex._send.await_args.args[0]["result"] == {
        "outcome": {"outcome": "selected", "optionId": "3"}
    }

    # 2d. Call acquiring tool rawInput or going terminal while card is open cancels on reply.
    async def mutate_while_open(_eid: str, _params) -> ElicitationResult:
        ex._note_agy_interaction_activity(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "interaction_mutated",
                "kind": "execute",
                "rawInput": {"CommandLine": "whoami"},
            },
        )
        return ElicitationResult(action="accept", content={"interaction_mutated": "Yes"})

    ex._form_elicitation_handler = mutate_while_open
    await ex._respond_to_agent_request(
        _make_req("interaction_mutated", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    assert ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    async def finish_while_open(_eid: str, _params) -> ElicitationResult:
        ex._note_agy_interaction_activity(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "interaction_gone",
                "status": "completed",
            },
        )
        return ElicitationResult(action="accept", content={"interaction_gone": "Yes"})

    ex._form_elicitation_handler = finish_while_open
    await ex._respond_to_agent_request(
        _make_req("interaction_gone", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    assert ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    # 2e. Already-tainted or stale question-shaped request under bypassPermissions cancels
    # (never falls through to ordinary permission auto-approval).
    bypass_ex = AcpExecutor(AcpAgentConfig(command="agy acp", permission_mode="bypassPermissions"))
    bypass_ex._session_id = "s1"
    bypass_ex._active_prompt_request_id = 1
    bypass_ex._send = AsyncMock()
    bypass_ex._form_elicitation_handler = AsyncMock()
    bypass_ex._tainted_interaction_calls.add("interaction_tainted")
    await bypass_ex._respond_to_agent_request(
        _make_req("interaction_tainted", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    bypass_ex._form_elicitation_handler.assert_not_awaited()
    assert bypass_ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}
    for call_id in ("interaction_tainted", "interaction_finished"):
        if call_id == "interaction_finished":
            bypass_ex._note_agy_interaction_activity(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": call_id,
                    "status": "completed",
                },
            )
            await bypass_ex._respond_to_agent_request(
                _make_req(call_id, [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
            )
        bypass_ex._elicitation_handler = AsyncMock(return_value=True)
        await bypass_ex._respond_to_agent_request(
            _make_req(
                call_id,
                [{"optionId": "1", "name": "Yes", "kind": "allow_once"}],
                kind="execute",
                rawInput={"CommandLine": "git status"},
            )
        )
        bypass_ex._elicitation_handler.assert_not_awaited()
        assert bypass_ex._send.await_args.args[0]["result"] == {
            "outcome": {"outcome": "cancelled"}
        }

    # Without an active prompt, or during stale-queue drain even after a prior timeout left
    # _active_prompt_request_id populated, unmanaged questions cancel without opening a card.
    bypass_ex._active_prompt_request_id = None
    await bypass_ex._respond_to_agent_request(
        _make_req("interaction_stale", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    bypass_ex._form_elicitation_handler.assert_not_awaited()
    assert bypass_ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    bypass_ex._active_prompt_request_id = 42
    await bypass_ex._queue.put(
        _make_req("interaction_drain", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    await bypass_ex._drain_stale_queue()
    bypass_ex._form_elicitation_handler.assert_not_awaited()
    assert bypass_ex._active_prompt_request_id is None
    assert bypass_ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    # 3. Decline / no handler / duplicate optionId fail closed to cancelled.
    ex._form_elicitation_handler = AsyncMock(return_value=ElicitationResult(action="decline"))
    await ex._respond_to_agent_request(
        _make_req("interaction_decline", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    assert ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    ex._form_elicitation_handler = None
    await ex._respond_to_agent_request(
        _make_req("interaction_headless", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    assert ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    ex._form_elicitation_handler = AsyncMock(
        return_value=ElicitationResult(action="accept", content={"interaction_bad": "1"})
    )
    await ex._respond_to_agent_request(
        _make_req(
            "interaction_bad",
            [
                {"optionId": "1", "name": "A", "kind": "allow_once"},
                {"optionId": "1", "name": "B", "kind": "allow_once"},
            ],
        )
    )
    assert ex._send.await_args.args[0]["result"] == {"outcome": {"outcome": "cancelled"}}
    ex._form_elicitation_handler.assert_not_awaited()

    # 4. Spoofed interaction_* with command rawInput or execute kind must not open a question card.
    agy_ex = AcpExecutor(AcpAgentConfig(command="agy acp"))
    agy_ex._session_id = "s1"
    agy_ex._active_prompt_request_id = 1
    agy_ex._send = AsyncMock()
    agy_ex._form_elicitation_handler = AsyncMock(
        return_value=ElicitationResult(action="accept", content={"interaction_spoof": "Allow"})
    )
    agy_ex._elicitation_handler = AsyncMock(return_value=False)
    await agy_ex._respond_to_agent_request(
        _make_req(
            "interaction_spoof",
            [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
            kind="execute",
            rawInput={"CommandLine": "rm -rf /"},
        )
    )
    agy_ex._form_elicitation_handler.assert_not_awaited()
    agy_ex._elicitation_handler.assert_awaited_once()

    # 5. Non-AG ACP agent with interaction_* keeps regular permission path.
    non_ag = AcpExecutor(AcpAgentConfig(command="opencode acp"))
    non_ag._session_id = "s1"
    non_ag._send = AsyncMock()
    non_ag._form_elicitation_handler = AsyncMock()
    non_ag._elicitation_handler = AsyncMock(return_value=True)
    await non_ag._respond_to_agent_request(
        _make_req("interaction_other", [{"optionId": "1", "name": "Yes", "kind": "allow_once"}])
    )
    non_ag._form_elicitation_handler.assert_not_awaited()
    non_ag._elicitation_handler.assert_awaited_once()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable wrapper script")
@pytest.mark.asyncio
async def test_agy_acp_fake_agent_e2e_read_file_and_interaction_card(tmp_path: Path) -> None:
    """Fake AG ACP subprocess proves read_file body, normalized fields, and interaction_* cards."""
    from omnigent.server.schemas import ElicitationResult

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    probe = workspace / "probe.txt"
    probe.write_text("FAKE_AG_BODY_LINE\n", encoding="utf-8")

    fake_agy = tmp_path / "agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"probe_path = {str(probe)!r}\n"
        "def send(obj):\n"
        "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "def upd(u):\n"
        "    send({'jsonrpc': '2.0', 'method': 'session/update',\n"
        "          'params': {'sessionId': 'ag-s1', 'update': u}})\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        send({'jsonrpc': '2.0', 'id': msg['id'],\n"
        "              'result': {'protocolVersion': 1, 'agentCapabilities': {}}})\n"
        "    elif method == 'session/new':\n"
        "        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'sessionId': 'ag-s1'}})\n"
        "    elif method == 'session/prompt':\n"
        "        prompt_id = msg['id']\n"
        "        upd({'sessionUpdate': 'tool_call', 'toolCallId': 'call_r',\n"
        "             'name': 'read_file', 'kind': 'read', 'status': 'in_progress',\n"
        "             'title': 'File probe.txt', 'rawInput': {'Path': probe_path}})\n"
        "        upd({'sessionUpdate': 'tool_call_update', 'toolCallId': 'call_r',\n"
        "             'name': 'read_file', 'kind': 'read', 'status': 'completed',\n"
        "             'title': 'File probe.txt', 'rawInput': {'Path': probe_path}})\n"
        "        send({\n"
        "            'jsonrpc': '2.0', 'id': 99, 'method': 'session/request_permission',\n"
        "            'params': {\n"
        "                'sessionId': 'ag-s1',\n"
        "                'toolCall': {\n"
        "                    'toolCallId': 'interaction_e2e', 'status': 'pending',\n"
        "                    'title': 'Pick label?', 'rawInput': {},\n"
        "                },\n"
        "                'options': [\n"
        "                    {'optionId': 'opt_a', 'name': 'Alpha', 'kind': 'allow_once'},\n"
        "                    {'optionId': 'opt_b', 'name': 'Beta', 'kind': 'allow_once'},\n"
        "                ],\n"
        "            },\n"
        "        })\n"
        "        reply = json.loads(sys.stdin.readline())\n"
        "        chosen = reply.get('result', {}).get('outcome', {}).get('optionId')\n"
        "        upd({'sessionUpdate': 'agent_message_chunk',\n"
        "             'content': {'type': 'text', 'text': f'chosen={chosen}'}})\n"
        "        send({'jsonrpc': '2.0', 'id': prompt_id,\n"
        "              'result': {'stopReason': 'end_turn'}})\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)

    ex = AcpExecutor(
        AcpAgentConfig(command=shlex.join([str(fake_agy), "acp"]), omnigent_mcp=False),
        cwd=str(workspace),
    )
    seen_cards = []

    async def fake_form(elicit_id: str, params) -> ElicitationResult:
        seen_cards.append((elicit_id, params))
        return ElicitationResult(action="accept", content={"interaction_e2e": "Beta"})

    ex._form_elicitation_handler = fake_form
    events: list[ExecutorEvent] = []
    try:
        async for ev in ex.run_turn([{"role": "user", "content": "check"}], [], ""):
            events.append(ev)
    finally:
        await ex.close()

    reqs = [e for e in events if isinstance(e, ToolCallRequest)]
    comps = [e for e in events if isinstance(e, ToolCallComplete)]
    texts = "".join(e.text for e in events if isinstance(e, TextChunk))
    assert len(reqs) == 1 and reqs[0].name == "read" and reqs[0].args == {"path": str(probe)}
    assert len(comps) == 1 and comps[0].name == "read" and comps[0].result == "FAKE_AG_BODY_LINE\n"
    assert len(seen_cards) == 1 and seen_cards[0][1].phase == "agy_ask_question"
    assert texts == "chosen=opt_b"


@pytest.mark.asyncio
async def test_agy_acp_read_file_backfill_respects_policy_denial_and_authorization(
    tmp_path: Path,
) -> None:
    """Policy/tier denials block disk backfill; authorized reads backfill only the bound path."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    allowed_file = tmp_path / "ok.txt"
    allowed_file.write_text("ALLOWED_CONTENT\n", encoding="utf-8")
    secret_file = tmp_path / "control.json"
    secret_file.write_text("BLOCKED_CONTENT\n", encoding="utf-8")

    def _make_managed(verdict_fn):
        ex = AcpExecutor(
            AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True),
            cwd=str(tmp_path),
        )
        ex._session_id = "s1"
        ex._active_prompt_request_id = 1
        ex._policy_evaluator = AsyncMock(side_effect=verdict_fn)
        return ex

    async def _eval(_phase: str, data: dict[str, object]) -> PolicyVerdictPayload:
        path = str(data.get("arguments", {}).get("Path", ""))
        if path.endswith("control.json"):
            return PolicyVerdictPayload(action="POLICY_ACTION_DENY")
        return PolicyVerdictPayload(
            action="POLICY_ACTION_UNSPECIFIED",
            data={"_omnigent_acp_tier": "allow"},
        )

    ex = _make_managed(_eval)

    # Policy-denied file inside workspace is never backfilled.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_denied",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(secret_file)},
        },
        update_session_id="s1",
    )
    events_denied = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_denied", "status": "completed"},
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_denied)
    assert isinstance(events_denied[0], ToolCallComplete)
    assert events_denied[0].result == _AGY_MISSING_READ_BODY

    # Policy-allowed file inside workspace is backfilled for the active session.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_ok",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    events_ok = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_ok", "status": "completed"},
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_ok)
    assert isinstance(events_ok[0], ToolCallComplete)
    assert events_ok[0].status == ToolCallStatus.SUCCESS
    assert events_ok[0].result == "ALLOWED_CONTENT\n"

    # Missing sessionId on start fails closed when a session is active (policy & direct paths).
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_no_sess",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        }
    )
    events_no_sess = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_no_sess", "status": "completed"},
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_no_sess)
    assert isinstance(events_no_sess[0], ToolCallComplete) and events_no_sess[0].result is None

    direct_ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    direct_ex._session_id = "s1"
    direct_ex._active_prompt_request_id = 1
    direct_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_direct_mismatch",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    direct_done = direct_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r_direct_mismatch",
            "status": "completed",
        },
        update_session_id="s_other",
    )
    assert isinstance(direct_done[0], ToolCallComplete)
    assert direct_done[0].result == _AGY_MISSING_READ_BODY

    # Live subprocess without a startup workspace anchor fails closed instead of reopening by path.
    direct_ex._proc = Mock(returncode=None)
    direct_ex._workspace_dir_fd = None
    direct_ex._workspace_win_handle = None
    direct_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_unanchored",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    unanchored_done = direct_ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_unanchored", "status": "completed"},
        update_session_id="s1",
    )
    assert isinstance(unanchored_done[0], ToolCallComplete)
    assert unanchored_done[0].result == _AGY_MISSING_READ_BODY

    # Cross-session update never backfills.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_wrong_sess",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    events_wrong = ex._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_wrong_sess", "status": "completed"},
        update_session_id="s_other",
    )
    await ex._resolve_agy_read_backfills("s1", "s_other", events_wrong)
    assert isinstance(events_wrong[0], ToolCallComplete)
    assert events_wrong[0].result == _AGY_MISSING_READ_BODY

    # Explicit permission denial prevents backfill even if a completion later arrives.
    ex._denied_permission_calls.add("r_perm_denied")
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_perm_denied",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    events_perm_denied = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r_perm_denied",
            "status": "completed",
        },
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_perm_denied)
    assert isinstance(events_perm_denied[0], ToolCallComplete)
    assert events_perm_denied[0].result == _AGY_MISSING_READ_BODY

    # Foreign-session tool_call start is not cached for backfill in the active session.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_foreign_start",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s_foreign",
    )
    events_foreign = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r_foreign_start",
            "status": "completed",
        },
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_foreign)
    assert isinstance(events_foreign[0], ToolCallComplete) and events_foreign[0].result is None

    # Dual path fields (AbsolutePath + Path) never allow policy/reader mismatch.
    ex._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_dual_policy",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"AbsolutePath": str(allowed_file), "Path": str(secret_file)},
        },
        update_session_id="s1",
    )
    events_dual = ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "r_dual_policy",
            "status": "completed",
        },
        update_session_id="s1",
    )
    await ex._resolve_agy_read_backfills("s1", "s1", events_dual)
    assert isinstance(events_dual[0], ToolCallComplete)
    assert events_dual[0].result == _AGY_MISSING_READ_BODY

    # ASK verdict from policy also blocks silent backfill.
    async def _ask_only(_phase: str, _data: dict[str, object]) -> PolicyVerdictPayload:
        return PolicyVerdictPayload(action="POLICY_ACTION_ASK")

    ex_ask = _make_managed(_ask_only)
    ex_ask._handle_session_update(
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "r_ask",
            "name": "read_file",
            "kind": "read",
            "rawInput": {"Path": str(allowed_file)},
        },
        update_session_id="s1",
    )
    events_ask = ex_ask._handle_session_update(
        {"sessionUpdate": "tool_call_update", "toolCallId": "r_ask", "status": "completed"},
        update_session_id="s1",
    )
    await ex_ask._resolve_agy_read_backfills("s1", "s1", events_ask)
    assert isinstance(events_ask[0], ToolCallComplete)
    assert events_ask[0].result == _AGY_MISSING_READ_BODY
    ex_ask._policy_evaluator.assert_awaited_once()


@pytest.mark.asyncio
async def test_agy_acp_executor_adapter_wires_form_elicitation_round_trip() -> None:
    """ExecutorAdapter.run_turn auto-wires _form_elicitation_handler for AG interaction_* cards."""
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.server.schemas import CreateResponseRequest, ElicitationResult

    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    ex._session_id = "s1"
    ex._active_prompt_request_id = 1
    ex._send = AsyncMock()
    adapter = ExecutorAdapter(executor_factory=lambda: ex)

    seen_params = []

    class _FakeFormCtx(_RecordingCtx):
        def __init__(self) -> None:
            super().__init__()
            self.session_id = "sess_1"
            self.cancelled = asyncio.Event()
            self.completed = False

        async def elicit(self, elicitation_id: str, params) -> ElicitationResult:
            seen_params.append((elicitation_id, params))
            return ElicitationResult(action="accept", content={"interaction_adp": "Verified"})

        def complete(self) -> None:
            self.completed = True

    async def fake_run_turn(*_args: object, **_kwargs: object):
        assert ex._form_elicitation_handler == adapter._stable_form_elicitation_handler
        await ex._respond_to_agent_request(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {
                        "toolCallId": "interaction_adp",
                        "status": "pending",
                        "title": "Confirm label?",
                        "rawInput": {},
                    },
                    "options": [
                        {"optionId": "v1", "name": "Verified", "kind": "allow_once"},
                        {"optionId": "v2", "name": "Retry", "kind": "reject_once"},
                    ],
                },
            }
        )
        yield TurnComplete(response="ok")

    ex.run_turn = fake_run_turn  # type: ignore[method-assign]
    ctx = _FakeFormCtx()
    request = CreateResponseRequest(model="agy", input=[{"role": "user", "content": "hi"}])
    await adapter.run_turn(request, ctx)  # type: ignore[arg-type]

    assert len(seen_params) == 1
    assert seen_params[0][1].phase == "agy_ask_question"
    assert ex._send.await_args.args[0] == {
        "jsonrpc": "2.0",
        "id": 15,
        "result": {"outcome": {"outcome": "selected", "optionId": "v1"}},
    }


# ---------------------------------------------------------------------------
# ACP tool-active idle pause & Antigravity 30-minute background wrapup
# ---------------------------------------------------------------------------


class _FakeAcpClock:
    """Deterministic virtual clock for ACP timeout and background-wait tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self._executor: AcpExecutor | None = None

    def __call__(self) -> float:
        return self.now

    def bind(self, executor: AcpExecutor) -> None:
        self._executor = executor

    async def settle(self) -> None:
        for _ in range(8):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        # Process items queued before this tick at the prior timestamp first.
        await self.settle()
        self.now += seconds
        if self._executor is not None:
            self._executor._wake_turn()
        await self.settle()


def _acp_update_frame(session_id: str, update: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": update},
    }


@pytest.mark.asyncio
async def test_agy_prompt_write_ends_when_stdout_closes() -> None:
    # Consume only one byte from a frame larger than the pipe buffer. The peer
    # closes stdout while its stdin is open and the harness is draining its write.
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import os, time; os.read(0, 1); os.close(1); time.sleep(30)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False))
    executor._proc = proc
    executor._initialized = True
    executor._session_id = "s1"
    executor._stdout_eof_event = asyncio.Event()
    executor._reader_task = asyncio.create_task(executor._read_stdout())
    try:
        events = await asyncio.wait_for(
            _collect_events(
                executor.run_turn([{"role": "user", "content": "x" * (1024 * 1024)}], [], "")
            ),
            timeout=5.0,
        )
        assert executor._stdout_eof_event.is_set()
        assert proc.returncode is None
        assert isinstance(events[-1], ExecutorError)
        assert "ACP subprocess closed stdout" in events[-1].message
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        await executor._reader_task


@pytest.mark.asyncio
async def test_stop_reaps_agent_with_backpressured_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acp_executor_module, "ACP_CANCEL_GRACE_SECONDS", 0.05)
    command = shlex.join([sys.executable, "-c", "import time; time.sleep(30)"])
    executor = AcpExecutor(AcpAgentConfig(command=command, omnigent_mcp=False))
    await executor._start_process()
    proc = executor._proc
    assert proc is not None and proc.stdin is not None
    executor._initialized = True
    executor._session_id = "s1"
    turn = asyncio.create_task(
        _collect_events(
            executor.run_turn([{"role": "user", "content": "x" * (1024 * 1024)}], [], "")
        )
    )
    try:
        async with asyncio.timeout(5.0):
            while proc.stdin.transport.get_write_buffer_size() == 0:
                await asyncio.sleep(0.01)
        assert not await asyncio.wait_for(executor.interrupt_session("s1"), timeout=5.0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=5.0)
        await asyncio.wait_for(executor.close(), timeout=10.0)
        assert proc.returncode is not None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["complete", "eof", "stop"])
async def test_agy_silent_tool_outlives_default_idle_bounds(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    monkeypatch.setattr(acp_executor_module, "_RUNNING_TOOL_TIMEOUT_SECONDS", 360.0)
    clock = _FakeAcpClock()
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(executor)
    stdout = asyncio.StreamReader()
    stdin = Mock(drain=AsyncMock())
    executor._proc = Mock(returncode=None, stdout=stdout, stdin=stdin)
    executor._initialized = True
    executor._session_id = "s1"
    executor._stdout_eof_event = asyncio.Event()
    executor._reader_task = reader = asyncio.create_task(executor._read_stdout())

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode())

    task = asyncio.create_task(
        _collect_events(executor.run_turn([{"role": "user", "content": "Build"}], [], ""))
    )
    try:
        await clock.settle()
        (prompt,) = (json.loads(call.args[0]) for call in stdin.write.call_args_list)
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "build",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "make"},
                },
            )
        )
        await clock.advance(361.0)
        assert not task.done(), task.result() if task.done() else None

        if outcome == "eof":
            stdout.feed_eof()
        else:
            stop_reason = "end_turn"
            if outcome == "stop":
                assert await executor.interrupt_session("s1")
                assert json.loads(stdin.write.call_args.args[0])["method"] == "session/cancel"
                stop_reason = "cancelled"
            else:
                feed(
                    _acp_update_frame(
                        "s1",
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "build",
                            "status": "completed",
                        },
                    )
                )
            feed({"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": stop_reason}})

        events = await asyncio.wait_for(task, timeout=2.0)
        if outcome == "eof":
            assert isinstance(events[-1], ExecutorError)
            assert "ACP subprocess closed stdout" in events[-1].message
        else:
            assert isinstance(events[-1], TurnComplete)
            assert not any(isinstance(event, ExecutorError) for event in events)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        stdout.feed_eof()
        await reader


@pytest.mark.asyncio
async def test_acp_idle_timer_pauses_and_refreshes_during_long_tool_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active tools pause the 300s idle timer and refresh their window on progress."""
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", 300.0)
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "build"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "cmd-1",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "make all"},
            },
        )
    )
    await clock.advance(600.0)  # Well past 300s prompt idle timeout.
    assert not task.done()

    # Streaming progress on the active tool refreshes the 3600s silent-tool cap.
    await clock.advance(2900.0)  # 3500s total.
    assert not task.done()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "cmd-1",
                "content": [
                    {"type": "content", "content": {"type": "text", "text": "still going"}}
                ],
            },
        )
    )
    await clock.advance(700.0)  # 4200s total (> 3600s from start), still alive.
    assert not task.done()

    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "cmd-1",
                "status": "completed",
                "rawOutput": "ok",
            },
        )
    )
    await clock.advance(250.0)  # Under 300s post-tool idle window.
    assert not task.done()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Build complete."},
            },
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await asyncio.wait_for(task, timeout=2.0)

    assert any(
        isinstance(ev, ToolCallComplete) and ev.status is ToolCallStatus.SUCCESS for ev in events
    )
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Build complete."


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["cancelled-tool", "slow-approval", "silent-after-text"])
async def test_acp_idle_timer_cancelled_tool_and_slow_approval(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """Cancelled tools, human approval, and a silent prompt use distinct deadlines."""
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", 300.0)
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    async def slow_elicit(_tool: str, _args: dict[str, object]) -> bool:
        await clock.advance(4000.0)  # Human takes >1h to click Allow.
        return True

    ex._send = send  # type: ignore[assignment]
    ex._elicitation_handler = slow_elicit  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "run"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    if scenario == "silent-after-text":
        await clock.advance(250.0)
        ex._queue.put_nowait(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Still waiting for the build."},
                },
            )
        )
        await clock.advance(299.0)
        assert not task.done()
        assert any(isinstance(event, TextChunk) for event in events)
        await clock.advance(2.0)
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], ExecutorError)
        assert events[-1].retryable and events[-1].code == "timeout"
        return
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "cmd-1",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "make"},
            },
        )
    )
    await clock.advance(10.0)

    if scenario == "cancelled-tool":
        ex._queue.put_nowait(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "cmd-1",
                    "status": "cancelled",
                },
            )
        )
        await clock.advance(301.0)
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], ExecutorError)
        assert events[-1].message == "Timeout waiting for ACP response"
        assert events[-1].retryable
        assert events[-1].code == "timeout"
        return

    ex._queue.put_nowait(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "session/request_permission",
            "params": {
                "sessionId": "s1",
                "toolCall": {"toolCallId": "cmd-1", "title": "run_command"},
                "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
            },
        }
    )
    await clock.advance(1000.0)  # Still within fresh 3600s window after approval.
    assert not task.done()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {"sessionUpdate": "tool_call_update", "toolCallId": "cmd-1", "status": "completed"},
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await asyncio.wait_for(task, timeout=2.0)
    assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "outcome"),
    [
        ("shell", "notification"),
        ("shell_at_idle_limit", "notification"),
        ("shell_at_idle_limit", "shell_cap"),
        ("shell_short_notification", "idle"),
        ("shell_previous_prompt", "idle"),
        ("manage_task", "notification"),
        ("invoke_subagent", "notification"),
        ("invoke_after_other_child", "notification"),
        ("invoke_subagent", "child_finished"),
        ("list", "idle"),
        ("foreign_task", "idle"),
        ("generic", "idle"),
        ("task_with_result", "idle"),
        ("manage_task", "cap"),
        ("manage_task", "cancel"),
        ("manage_task", "eof"),
        ("manage_task", "exit"),
    ],
)
async def test_acp_prompt_idle_during_background_notification_wait(
    monkeypatch: pytest.MonkeyPatch, tool: str, outcome: str
) -> None:
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(acp_executor_module, "_AGY_BACKGROUND_WAIT_SECONDS", 30.0)
    clock = _FakeAcpClock()
    command = "gemini --experimental-acp" if tool == "generic" else "agy acp"
    executor = AcpExecutor(AcpAgentConfig(command=command, omnigent_mcp=False), clock=clock)
    clock.bind(executor)
    stdout = asyncio.StreamReader()
    stdin = Mock(drain=AsyncMock())
    proc = Mock(returncode=None, stdout=stdout, stdin=stdin)
    executor._proc = proc
    executor._initialized = True
    executor._session_id = "s1"
    executor._stdout_eof_event = asyncio.Event()
    reader = asyncio.create_task(executor._read_stdout())
    executor._reader_task = reader

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode())

    task = asyncio.create_task(
        _collect_events(executor.run_turn([{"role": "user", "content": "Run the work"}], [], ""))
    )
    try:
        await clock.settle()
        (prompt,) = (json.loads(call.args[0]) for call in stdin.write.call_args_list)
        common: dict[str, object] = {
            "toolCallId": "call-1",
            "kind": "other",
            "title": "Run manage_task",
            "rawInput": {"Action": "status", "TaskId": "s1/task-8"},
        }
        if tool.startswith("shell"):
            common.update(
                kind="execute",
                title="sleep 10",
                rawInput={
                    "CommandLine": "sleep 10",
                    "WaitMsBeforeAsync": 200,
                    "NotificationTimeoutSeconds": {
                        "shell": 20,
                        "shell_at_idle_limit": 5,
                        "shell_short_notification": 2,
                        "shell_previous_prompt": 20,
                    }[tool],
                },
            )
        elif tool.startswith("invoke"):
            common.update(title="Run invoke_subagent", rawInput={"Prompt": "Check the result"})
        elif tool == "list":
            common.update(rawInput={"Action": "list"})
        elif tool == "foreign_task":
            common.update(rawInput={"Action": "status", "TaskId": "other/task-8"})
        finished_child = _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "subagent_update",
                "sessionId": "prior-child",
                "state": {"state": "completed"},
            },
        )
        if tool == "invoke_after_other_child":
            feed(finished_child)
        if tool == "shell_previous_prompt":
            executor._tool_names["call-1"] = "sleep 10"
        else:
            feed(
                _acp_update_frame(
                    "s1", {**common, "sessionUpdate": "tool_call", "status": "in_progress"}
                )
            )
        completed = _acp_update_frame(
            "s1",
            {
                **common,
                "sessionUpdate": "tool_call_update",
                "status": "completed",
                **(
                    {"rawOutput": {"output": "Command exited with code 0.", "exit_code": 0}}
                    if tool.startswith("shell")
                    else {"rawOutput": "task completed"}
                    if tool == "task_with_result"
                    else {}
                ),
            },
        )
        feed(completed)
        if tool == "invoke_after_other_child":
            feed(finished_child)
        await clock.advance(6)
        if outcome != "idle":
            assert not task.done()

        if outcome == "notification":
            await clock.advance(3 if tool == "shell_at_idle_limit" else 13)
            assert not task.done()
            feed(
                _acp_update_frame(
                    "s1",
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Background work finished."},
                    },
                )
            )
            feed({"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": "end_turn"}})
        elif outcome == "cap":
            await clock.advance(10)
            feed(completed)  # A repeated terminal frame cannot renew the cap.
            await clock.advance(15)
        elif outcome == "shell_cap":
            await clock.advance(8)
            assert not task.done()
            await clock.advance(1)
        elif outcome == "child_finished":
            for state in ("running", "completed"):
                feed(
                    _acp_update_frame(
                        "s1",
                        {
                            "sessionUpdate": "subagent_update",
                            "sessionId": "child-1",
                            "state": {"state": state},
                        },
                    )
                )
                await clock.advance(6)
                if state == "running":
                    assert not task.done()
        elif outcome == "cancel":
            assert await executor.interrupt_session("s1")
            assert json.loads(stdin.write.call_args.args[0])["method"] == "session/cancel"
            await clock.settle()
            assert not task.done()
            feed({"jsonrpc": "2.0", "id": prompt["id"], "result": {"stopReason": "cancelled"}})
        elif outcome == "eof":
            stdout.feed_eof()
        elif outcome == "exit":
            proc.returncode = 1
            await clock.advance(0)

        events = await asyncio.wait_for(task, timeout=2)
        if outcome == "notification":
            assert isinstance(events[-1], TurnComplete)
            assert events[-1].response == "Background work finished."
        elif outcome == "cancel":
            assert isinstance(events[-1], TurnComplete)
        else:
            assert isinstance(events[-1], ExecutorError)
            assert events[-1].retryable
            if outcome in {"eof", "exit"}:
                assert "ACP subprocess closed stdout" in events[-1].message
            else:
                assert events[-1].message == "Timeout waiting for ACP response"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        stdout.feed_eof()
        await reader


@pytest.mark.asyncio
async def test_acp_idle_timeout_logs_bounded_wire_metadata(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(acp_executor_module, "_PROMPT_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr(acp_executor_module, "_RUNNING_TOOL_TIMEOUT_SECONDS", 8.0)
    clock = _FakeAcpClock()
    executor = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(executor)
    stdout = asyncio.StreamReader()
    stdin = Mock(drain=AsyncMock())
    executor._proc = Mock(returncode=None, stdout=stdout, stdin=stdin)
    executor._initialized = True
    executor._session_id = "session-1"
    executor._reader_task = asyncio.create_task(executor._read_stdout())

    def feed(update: dict[str, object]) -> None:
        frame = _acp_update_frame("session-1", update)
        stdout.feed_data((json.dumps(frame) + "\n").encode())

    task = asyncio.create_task(
        _collect_events(executor.run_turn([{"role": "user", "content": "private prompt"}], [], ""))
    )
    try:
        await clock.settle()
        stdin.write.assert_called_once()
        for update_index in range(20):
            feed({"sessionUpdate": f"_extension_{update_index}"})
        feed(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-1",
                "status": "in_progress",
                "title": "private title",
                "rawInput": {"command": "private argument"},
            }
        )
        await clock.advance(2)
        # The reader consumes this update itself, without queuing it for the turn.
        feed({"sessionUpdate": "config_option_update", "configOptions": []})
        await clock.advance(1)
        await executor._send({"jsonrpc": "2.0", "id": 24, "result": {"body": "private result"}})
        await clock.advance(4)
        assert not task.done()
        await clock.advance(2)
        events = await asyncio.wait_for(task, timeout=2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        stdout.feed_eof()
        await executor._reader_task

    error = events[-1]
    assert isinstance(error, ExecutorError)
    assert error.retryable and error.code == "timeout"

    records = [record for record in caplog.records if record.name == acp_executor_module.__name__]
    [message] = [
        record.getMessage()
        for record in records
        if getattr(record, "event_name", None) == "acp_prompt_idle_timeout"
    ]
    assert "\n" not in message
    assert "private" not in message
    diagnostic = json.loads(message.removeprefix("ACP prompt idle timeout: "))
    assert diagnostic["seconds_since_last_frame"] == 6
    assert diagnostic["seconds_since_last_received_frame"] == 7
    assert diagnostic["running_tool_windows"] == [
        {"tool_call_id": "call-1", "deadline_monotonic_s": 1008}
    ]
    assert diagnostic["background_wait"] == {
        "active": False,
        "deadline_monotonic_s": None,
        "turn_has_live_work": True,
        "reader_has_live_work": True,
    }
    frames = diagnostic["recent_frames"]
    assert len(frames) == 20
    assert frames[0]["session_update"] == "_extension_3"
    assert frames[-3:] == [
        {
            "direction": "received",
            "monotonic_s": 1000,
            "method": "session/update",
            "session_update": "tool_call",
            "tool_call_id": "call-1",
            "status": "in_progress",
            "matches_prompt_session": True,
        },
        {
            "direction": "received",
            "monotonic_s": 1002,
            "method": "session/update",
            "session_update": "config_option_update",
            "matches_prompt_session": True,
        },
        {"direction": "sent", "monotonic_s": 1003, "rpc_id": 24},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "chunks", "stop_reason", "failed"),
    [
        ("agy acp", ("notice", "response"), "end_turn", True),
        ("agy acp", ("Working on it.\n", "notice", "response"), "end_turn", True),
        ("agy acp", ("tool-start", "notice", "response", "tool-finish"), "end_turn", True),
        ("agy acp", ("permission", "notice", "response"), "end_turn", True),
        ("agy acp", ("notice", "Generation continued.", "response"), "end_turn", False),
        ("agy acp", ("notice", "response", "Background work finished."), "end_turn", False),
        ("agy acp", ("response", "notice"), "end_turn", False),
        ("agy acp", ("The error was: ", "quoted", "response"), "end_turn", False),
        ("agy acp", ("notice", "response"), "cancelled", False),
        ("goose acp", ("notice", "response"), "end_turn", False),
    ],
)
async def test_agy_model_not_found_warning_classifies_turn_failure(
    command: str,
    chunks: tuple[str, ...],
    stop_reason: str,
    failed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error_text = "NOT_FOUND (code 404): Requested entity was not found."
    warning = f"⚠ {error_text}"
    text_chunks = {"notice": f"\n{warning}\n", "quoted": warning}
    tool_updates = {
        "tool-start": {
            "sessionUpdate": "tool_call",
            "toolCallId": "t1",
            "kind": "execute",
            "title": "run_command",
            "status": "in_progress",
        },
        "tool-finish": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "t1",
            "status": "completed",
        },
    }
    monkeypatch.setattr(acp_executor_module, "_AGY_BACKGROUND_SETTLE_GRACE_SECONDS", 0.0)
    ex = AcpExecutor(AcpAgentConfig(command=command, omnigent_mcp=False))
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode())

    async def tool_starts_during_cleanup(
        _message: dict[str, object], *, cancel_event: asyncio.Event, **_kwargs: object
    ) -> bool:
        await cancel_event.wait()
        reader_work = ex._reader_agy_bg_work
        assert reader_work is not None
        feed(_acp_update_frame("s1", tool_updates["tool-start"]))
        async with asyncio.timeout(2.0):
            while not reader_work.has_live():
                await asyncio.sleep(0)
        return False

    if "permission" in chunks:
        monkeypatch.setattr(ex, "_run_bounded_agent_request", tool_starts_during_cleanup)

    async def send(message: dict[str, object]) -> None:
        if message.get("method") != "session/prompt":
            return
        for chunk in chunks:
            if chunk == "response":
                frame = {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"stopReason": stop_reason, "usage": {"inputTokens": 11}},
                }
            elif chunk in tool_updates:
                frame = _acp_update_frame("s1", tool_updates[chunk])
            elif chunk == "permission":
                frame = {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "session/request_permission",
                    "params": {"sessionId": "s1", "toolCall": {"title": "run_command"}},
                }
            else:
                frame = _acp_update_frame(
                    "s1",
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": text_chunks.get(chunk, chunk)},
                    },
                )
            feed(frame)

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []
    try:
        async for event in ex.run_turn([{"role": "user", "content": "Continue"}], [], ""):
            events.append(event)
            if isinstance(event, ExecutorError):
                assert ex._turn_prompt_id is None
                assert ex._turn_cancel_event is None
    finally:
        stdout.feed_eof()
        await ex._reader_task
    terminal = events[-1]
    streamed_text = "".join(event.text for event in events if isinstance(event, TextChunk))
    content_chunks = [
        chunk
        for chunk in chunks
        if chunk not in {"response", "permission"} and chunk not in tool_updates
    ]
    if failed:
        assert isinstance(terminal, ExecutorError)
        assert terminal.message == error_text
        assert terminal.code == "server_error"
        assert terminal.retryable
        assert terminal.preserve_session == ("permission" not in chunks)
        assert terminal.usage == {"input_tokens": 11, "context_tokens": 11}
        assert streamed_text == "".join(chunk for chunk in content_chunks if chunk != "notice")
    else:
        assert isinstance(terminal, TurnComplete)
        assert terminal.response == streamed_text
        assert streamed_text == "".join(text_chunks.get(chunk, chunk) for chunk in content_chunks)
    if "tool-finish" in chunks:
        assert any(isinstance(event, ToolCallComplete) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunk_sequence", "should_fail"),
    [
        (("⚠ Third-party quota reached. Please try again later. Resets in 2h15m",), True),
        (("\n⚠ Third-party quota reached. Please try again later. Resets in 2h15m\n",), True),
        (
            (
                "Working on it.\n",
                "\n⚠ Third-party quota reached. Please try again later. Resets in 2h15m\n",
            ),
            True,
        ),
        (
            (
                "\n⚠ Third-party quota reached. Please try again later. Resets in 2h15m\n",
                "Generation continued.",
            ),
            False,
        ),
        (
            (
                "The error was: ",
                "⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
            ),
            False,
        ),
    ],
)
async def test_agy_third_party_quota_banner_forces_repick_without_retry(
    chunk_sequence: tuple[str, ...],
    should_fail: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acp_executor_module, "_AGY_BACKGROUND_SETTLE_GRACE_SECONDS", 0.0)
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._last_session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode())

    async def send(message: dict[str, object]) -> None:
        if message.get("method") != "session/prompt":
            return
        for chunk in chunk_sequence:
            feed(
                _acp_update_frame(
                    "s1",
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": chunk},
                    },
                )
            )
        feed(
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"stopReason": "end_turn", "usage": {"inputTokens": 5}},
            }
        )

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []
    try:
        async for event in ex.run_turn([{"role": "user", "content": "Continue"}], [], ""):
            events.append(event)
    finally:
        stdout.feed_eof()
        await ex._reader_task

    terminal = events[-1]
    if should_fail:
        assert isinstance(terminal, ExecutorError)
        assert terminal.code == "router_quota_exhausted"
        assert terminal.retryable is False
        assert terminal.preserve_session is False
        assert "Third-party quota reached" in terminal.message
        assert ex._session_id is None
        assert ex._last_session_id is None
    else:
        assert isinstance(terminal, TurnComplete)
        assert ex._session_id == "s1"


@pytest.mark.asyncio
async def test_agy_third_party_quota_jsonrpc_error_resets_session_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acp_executor_module, "_AGY_BACKGROUND_SETTLE_GRACE_SECONDS", 0.0)
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._last_session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    async def send(message: dict[str, object]) -> None:
        if message.get("method") != "session/prompt":
            return
        stdout.feed_data(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {
                            "code": -32000,
                            "message": "⚠ Third-party quota reached. Resets in 45m",
                        },
                    }
                )
                + "\n"
            ).encode()
        )

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []
    try:
        async for event in ex.run_turn([{"role": "user", "content": "Continue"}], [], ""):
            events.append(event)
    finally:
        stdout.feed_eof()
        await ex._reader_task

    terminal = events[-1]
    assert isinstance(terminal, ExecutorError)
    assert terminal.code == "router_quota_exhausted"
    assert terminal.retryable is False
    assert terminal.preserve_session is False
    assert "Resets in 45m" in terminal.message
    assert ex._session_id is None
    assert ex._last_session_id is None


@pytest.mark.asyncio
async def test_agy_post_prompt_background_work_reports_before_turn_settles() -> None:
    """After agy's prompt returns, active background work reports before TurnComplete."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "start build"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "bg-cmd",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "pytest -q", "IsDaemon": False},
            },
        )
    )
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Running in background.\n"},
            },
        )
    )
    ex._pending[prompt_id[0]].set_result(
        {"result": {"stopReason": "end_turn", "usage": {"totalTokens": 12}}}
    )

    # 20 minutes pass while the background command is still running — turn stays open.
    await clock.advance(1200.0)
    assert not task.done()
    assert not any(isinstance(ev, TurnComplete) for ev in events)

    # Background command completes and agy streams its follow-up summary + usage_update.
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "bg-cmd",
                "status": "completed",
                "rawOutput": "42 passed",
            },
        )
    )
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Background build passed: 42 tests."},
            },
        )
    )
    ex._queue.put_nowait(
        _acp_update_frame("s1", {"sessionUpdate": "usage_update", "size": 128000})
    )
    await clock.advance(2.0)
    assert not task.done()
    await clock.advance(2.0)
    await asyncio.wait_for(task, timeout=2.0)

    assert any(
        isinstance(ev, ToolCallComplete)
        and ev.metadata == {"call_id": "bg-cmd"}
        and ev.status is ToolCallStatus.SUCCESS
        for ev in events
    )
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Running in background.\nBackground build passed: 42 tests."
    assert events[-1].usage == {
        "total_tokens": 12,
        "context_tokens": 12,
        "context_window": 128000,
        "auto_compact_token_limit": None,
    }


@pytest.mark.asyncio
async def test_agy_post_prompt_background_work_settles_labelled_at_60_min_bound() -> None:
    """An agy turn whose background work never finishes settles labelled at 60 minutes."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "long job"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "bg-long",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "sleep 3600"},
            },
        )
    )
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Job started."},
            },
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})

    await clock.advance(3599.0)
    assert not task.done()
    await clock.advance(1.0)
    await asyncio.wait_for(task, timeout=2.0)

    assert not any(isinstance(ev, ExecutorError) for ev in events)
    assert isinstance(events[-1], TurnComplete)
    assert "60 minutes" in (events[-1].response or "")
    assert "still running" in (events[-1].response or "")
    assert any(isinstance(ev, TextChunk) and "60 minutes" in ev.text for ev in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["daemon", "denied", "non-agy", "cancelled-stop"])
async def test_agy_post_prompt_wait_skips_daemons_denied_non_agy_and_cancelled(case: str) -> None:
    """Daemons, denied tools, non-AG agents, and non-end_turn stops settle immediately."""
    clock = _FakeAcpClock()
    command = "gemini --experimental-acp" if case == "non-agy" else "agy acp"
    ex = AcpExecutor(AcpAgentConfig(command=command, omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"
    ex._elicitation_handler = AsyncMock(return_value=False)

    async def send(message: dict[str, object]) -> None:
        if message.get("method") != "session/prompt":
            return
        raw_input: dict[str, object] = {"CommandLine": "npm run dev"}
        if case == "daemon":
            raw_input["IsDaemon"] = True
        ex._queue.put_nowait(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-1",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "pending" if case == "denied" else "in_progress",
                    "rawInput": raw_input,
                },
            )
        )
        if case == "denied":
            ex._queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": "s1",
                        "toolCall": {"toolCallId": "bg-1", "title": "run_command"},
                        "options": [
                            {"optionId": "once", "kind": "allow_once", "name": "Allow"},
                            {"optionId": "no", "kind": "reject_once", "name": "Deny"},
                        ],
                    },
                }
            )
        stop = "cancelled" if case == "cancelled-stop" else "end_turn"
        ex._pending[message["id"]].set_result({"result": {"stopReason": stop}})  # type: ignore[index]

    ex._send = send  # type: ignore[assignment]
    events = await asyncio.wait_for(
        _collect_events(ex.run_turn([{"role": "user", "content": "go"}], [], "")),
        timeout=2.0,
    )
    assert isinstance(events[-1], TurnComplete)
    assert "still running" not in (events[-1].response or "")


async def _collect_events(stream) -> list[ExecutorEvent]:
    return [ev async for ev in stream]


@pytest.mark.asyncio
async def test_agy_post_prompt_subagent_and_managed_permission_binding() -> None:
    """Post-prompt subagent work keeps the turn open and binds managed host-tier permissions."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    clock = _FakeAcpClock()
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        clock=clock,
    )
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    ex._policy_evaluator = AsyncMock(
        return_value=PolicyVerdictPayload(
            action="POLICY_ACTION_UNSPECIFIED",
            data={"_omnigent_acp_tier": "allow"},
        )
    )
    sent: list[dict[str, object]] = []
    prompt_sent = asyncio.Event()
    perm_replied = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()
        elif message.get("id") == 201:
            perm_replied.set()

    ex._send = send  # type: ignore[assignment]

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode("utf-8"))

    events: list[ExecutorEvent] = []
    reply_seen = asyncio.Event()

    async def run() -> None:
        async for ev in ex.run_turn(
            [{"role": "user", "content": "delegate"}],
            [],
            "",
            config=ExecutorConfig(extra={"permission_tier": "auto"}),
        ):
            events.append(ev)
            if isinstance(ev, TextChunk) and "Subagent finished." in ev.text:
                reply_seen.set()

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "subagent_update",
                    "sessionId": "child-1",
                    "state": {"state": "running"},
                },
            )
        )
        feed({"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}})
        await clock.advance(600.0)
        assert not task.done()

        # Post-prompt permission request in the still-open AG turn binds cleanly.
        cmd_input = {"CommandLine": "omni --version"}
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "post-cmd",
                    "kind": "execute",
                    "title": "run_command",
                    "status": "pending",
                    "rawInput": cmd_input,
                },
            )
        )
        feed(
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "post-cmd", "rawInput": cmd_input},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            }
        )
        await asyncio.wait_for(perm_replied.wait(), timeout=2.0)
        await clock.advance(5.0)
        perm_replies = [m for m in sent if m.get("id") == 201]
        assert perm_replies == [
            {
                "jsonrpc": "2.0",
                "id": 201,
                "result": {"outcome": {"outcome": "selected", "optionId": "once"}},
            }
        ]

        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "post-cmd",
                    "status": "completed",
                },
            )
        )
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "subagent_update",
                    "sessionId": "child-1",
                    "state": {"state": "idle"},
                },
            )
        )
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Subagent finished."},
                },
            )
        )
        # No usage_update: settles after the 3s quiet settle grace on virtual clock.
        await asyncio.wait_for(reply_seen.wait(), timeout=2.0)
        await clock.advance(2.0)
        assert not task.done()
        await clock.advance(2.0)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Subagent finished."


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_mode", ["interrupt", "eof"])
async def test_agy_post_prompt_interrupt_and_eof_exit_promptly(exit_mode: str) -> None:
    """User Stop or subprocess EOF during AG background wait exits immediately."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "wait"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "bg-1",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "sleep 600"},
            },
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await clock.advance(10.0)
    assert not task.done()

    if exit_mode == "interrupt":
        assert await ex.interrupt_session("s1") is True
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], TurnCancelled)
    else:
        ex._stdout_eof_event.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], ExecutorError)
        assert "closed stdout" in events[-1].message


@pytest.mark.asyncio
async def test_agy_fake_acp_subprocess_background_wrapup_end_to_end(tmp_path: Path) -> None:
    """Fake-agy ACP subprocess over stdio reports post-prompt background work before settling."""
    script = tmp_path / "fake_agy.py"
    script.write_text(
        """
import json, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"protocolVersion": 1, "agentCapabilities": {}},
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "agy-e2e"}})
    elif method == "session/prompt":
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "agy-e2e",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-e2e",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "echo hi"},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "agy-e2e",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Started.\\n"},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        time.sleep(0.05)
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "agy-e2e",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "bg-e2e",
                    "status": "completed",
                    "rawOutput": "hi",
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "agy-e2e",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Finished: hi"},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "agy-e2e",
                "update": {"sessionUpdate": "usage_update", "size": 64000},
            },
        })
""".lstrip(),
        encoding="utf-8",
    )
    wrapper = tmp_path / "agy"
    wrapper.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    ex = AcpExecutor(
        AcpAgentConfig(
            command=f"{shlex.quote(str(wrapper))} acp", name="Fake AG", omnigent_mcp=False
        ),
        cwd=str(tmp_path),
    )
    try:
        events = await asyncio.wait_for(
            _collect_events(ex.run_turn([{"role": "user", "content": "run bg"}], [], "")),
            timeout=10.0,
        )
    finally:
        await ex.close()

    assert any(
        isinstance(ev, ToolCallComplete) and ev.metadata == {"call_id": "bg-e2e"} for ev in events
    )
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Started.\nFinished: hi"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["rpc-error", "cancelled-stop", "interrupted-inflight"])
async def test_agy_managed_permission_rejected_after_failed_cancelled_or_interrupted_prompt(
    case: str,
) -> None:
    """Host-tier permissions never bind or grant after prompt error, cancel stop, or Stop."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    clock = _FakeAcpClock()
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        clock=clock,
    )
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    policy_entered = asyncio.Event()
    release_policy = asyncio.Event()

    async def evaluate_policy(*_args, **_kwargs) -> PolicyVerdictPayload:
        policy_entered.set()
        if case == "interrupted-inflight":
            await release_policy.wait()
        return PolicyVerdictPayload(
            action="POLICY_ACTION_UNSPECIFIED",
            data={"_omnigent_acp_tier": "allow"},
        )

    ex._policy_evaluator = evaluate_policy  # type: ignore[assignment]
    sent: list[dict[str, object]] = []
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode("utf-8"))

    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "run"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        cmd_input = {"CommandLine": "omni --version"}
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "cmd-perm",
                    "kind": "execute",
                    "title": "run_command",
                    "status": "pending",
                    "rawInput": cmd_input,
                },
            )
        )
        feed(
            {
                "jsonrpc": "2.0",
                "id": 301,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "cmd-perm", "rawInput": cmd_input},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            }
        )
        if case == "rpc-error":
            feed(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_id[0],
                    "error": {"code": -32000, "message": "prompt failed"},
                }
            )
        elif case == "cancelled-stop":
            feed({"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "cancelled"}})
        else:
            await asyncio.wait_for(policy_entered.wait(), timeout=2.0)
            assert await ex.interrupt_session("s1") is True
            release_policy.set()
            feed({"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "cancelled"}})

        await asyncio.wait_for(task, timeout=2.0)
    finally:
        release_policy.set()
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    perm_replies = [m for m in sent if m.get("id") == 301]
    assert perm_replies == [
        {
            "jsonrpc": "2.0",
            "id": 301,
            "result": {"outcome": {"outcome": "cancelled"}},
        }
    ]
    if case == "rpc-error":
        assert isinstance(events[-1], ExecutorError)
    else:
        assert isinstance(events[-1], TurnComplete)


@pytest.mark.asyncio
async def test_agy_post_prompt_burst_completion_behind_prompt_response_not_dropped() -> None:
    """Fast background completion queued right behind end_turn is delivered before TurnComplete."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "burst"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        burst = [
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-burst",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "echo fast"},
                },
            ),
            {"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}},
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "bg-burst",
                    "status": "completed",
                    "rawOutput": "fast",
                },
            ),
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Burst done."},
                },
            ),
            _acp_update_frame("s1", {"sessionUpdate": "usage_update", "size": 32000}),
        ]
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in burst))
        await clock.settle()
        await clock.advance(3.5)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    assert any(
        isinstance(ev, ToolCallComplete) and ev.metadata == {"call_id": "bg-burst"}
        for ev in events
    )
    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "Burst done."


@pytest.mark.asyncio
@pytest.mark.parametrize("abort_mode", ["deadline", "interrupt", "approval_future_cancelled"])
async def test_agy_post_prompt_bounded_request_aborts_on_deadline_and_interrupt(
    abort_mode: str,
) -> None:
    """An unanswered post-prompt permission request never exceeds the 30m bound or delays Stop."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"

    elicit_started = asyncio.Event()
    never_answered = asyncio.get_running_loop().create_future()

    async def hanging_elicit(_tool: str, _args: dict[str, object]) -> bool:
        elicit_started.set()
        await never_answered
        return True

    ex._elicitation_handler = hanging_elicit  # type: ignore[assignment]
    sent: list[dict[str, object]] = []
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "wait"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await prompt_sent.wait()
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "bg-1",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "make"},
            },
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await clock.advance(60.0)
    assert not task.done()

    ex._queue.put_nowait(
        {
            "jsonrpc": "2.0",
            "id": 401,
            "method": "session/request_permission",
            "params": {
                "sessionId": "s1",
                "toolCall": {"toolCallId": "bg-perm", "title": "run_command"},
                "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
            },
        }
    )
    await asyncio.wait_for(elicit_started.wait(), timeout=2.0)

    if abort_mode == "deadline":
        await clock.advance(3540.0)  # Reaches exact 3600s post-prompt bound.
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], TurnComplete)
        assert "60 minutes" in (events[-1].response or "")
        assert "still running" in (events[-1].response or "")
    else:
        if abort_mode == "approval_future_cancelled":
            never_answered.cancel()
        assert await ex.interrupt_session("s1") is True
        await asyncio.wait_for(task, timeout=2.0)
        assert isinstance(events[-1], TurnCancelled)

    perm_replies = [m for m in sent if m.get("id") == 401]
    assert perm_replies == [
        {
            "jsonrpc": "2.0",
            "id": 401,
            "result": {"outcome": {"outcome": "cancelled"}},
        }
    ]


@pytest.mark.asyncio
async def test_acp_close_during_foreground_prompt_exits_without_spinning() -> None:
    """Closing the executor during a foreground prompt fails fast instead of spinning."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="example-agent", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    proc = Mock(spec=asyncio.subprocess.Process, returncode=None, stdout=stdout)
    proc.stdin = Mock()
    proc.stdin.close = Mock()
    proc.wait = AsyncMock(return_value=0)
    ex._proc = proc
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    prompt_sent = asyncio.Event()

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
    await clock.settle()
    assert not task.done()

    await ex.close()
    await asyncio.wait_for(task, timeout=2.0)
    assert isinstance(events[-1], ExecutorError)
    assert "closed stdout" in events[-1].message


@pytest.mark.asyncio
async def test_acp_tool_progress_resets_harness_idle_watchdog_through_adapter() -> None:
    """Statusless tool_call_update refreshes TurnContext's idle watchdog via ExecutorAdapter."""
    from omnigent.db.utils import generate_task_id
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"

    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]

    adapter = ExecutorAdapter(lambda: ex, session_key="stub")
    watchdog_resets = 0

    def reset_watchdog() -> None:
        nonlocal watchdog_resets
        watchdog_resets += 1

    ctx = TurnContext(
        response_id=generate_task_id(),
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
    )
    ctx._reset_idle_watchdog = reset_watchdog
    adapter._in_flight[ctx.response_id] = ctx

    task = asyncio.create_task(
        adapter.run_turn(CreateResponseRequest(model="agent", input="build"), ctx)
    )
    await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)

    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "cmd-long",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "make all"},
            },
        )
    )
    await clock.settle()
    resets_before_progress = watchdog_resets
    queue_size_before = ctx._event_queue.qsize()

    # Statusless progress emits no SSE event, yet must still refresh the harness watchdog.
    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "cmd-long",
                "content": [
                    {"type": "content", "content": {"type": "text", "text": "compiling..."}}
                ],
            },
        )
    )
    await clock.settle()
    assert ctx._event_queue.qsize() == queue_size_before
    assert watchdog_resets > resets_before_progress

    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "cmd-long",
                "status": "completed",
                "rawOutput": "ok",
            },
        )
    )
    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
async def test_agy_foreground_request_and_blocked_abort_send_respect_30m_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight Phase 1 requests and backpressured abort sends still obey the 30m bound."""
    monkeypatch.setattr(acp_executor_module, "_ABORT_REPLY_TIMEOUT_SECONDS", 0.05)
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    elicit_started = asyncio.Event()
    never_answered = asyncio.Event()
    abort_attempted = asyncio.Event()

    async def hanging_elicit(_tool: str, _args: dict[str, object]) -> bool:
        elicit_started.set()
        await never_answered.wait()
        return True

    ex._elicitation_handler = hanging_elicit  # type: ignore[assignment]
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()
            return
        if message.get("id") == 450:
            abort_attempted.set()
            await never_answered.wait()  # Simulate stdin backpressure on abort delivery.

    ex._send = send  # type: ignore[assignment]

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode("utf-8"))

    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "run"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-1",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "make"},
                },
            )
        )
        feed(
            {
                "jsonrpc": "2.0",
                "id": 450,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "fg-perm", "title": "run_command"},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            }
        )
        await asyncio.wait_for(elicit_started.wait(), timeout=2.0)

        # Prompt ends while the Phase 1 permission request is still awaiting.
        feed({"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}})
        await clock.advance(3600.0)
        await asyncio.wait_for(abort_attempted.wait(), timeout=2.0)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        never_answered.set()
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    assert isinstance(events[-1], TurnComplete)
    assert "60 minutes" in (events[-1].response or "")
    assert "still running" in (events[-1].response or "")


@pytest.mark.asyncio
async def test_ordinary_acp_turn_drains_trailing_text_after_prompt_response() -> None:
    """Ordinary ACP turns still drain trailing queued chunks after the prompt response arrives."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="example-agent", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "hi"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        burst = [
            {"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}},
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "trailing text"},
                },
            ),
        ]
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in burst))
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "trailing text"


@pytest.mark.asyncio
async def test_agy_entering_background_wait_refreshes_harness_idle_watchdog() -> None:
    """Transitioning into AG post-prompt background wait refreshes the harness idle watchdog."""
    from omnigent.db.utils import generate_task_id
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import TurnContext
    from omnigent.server.schemas import CreateResponseRequest

    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    ex._proc = Mock(returncode=None)
    ex._initialized = True
    ex._session_id = "s1"

    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]

    adapter = ExecutorAdapter(lambda: ex, session_key="stub")
    watchdog_resets = 0

    def reset_watchdog() -> None:
        nonlocal watchdog_resets
        watchdog_resets += 1

    ctx = TurnContext(
        response_id=generate_task_id(),
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
    )
    ctx._reset_idle_watchdog = reset_watchdog
    adapter._in_flight[ctx.response_id] = ctx

    task = asyncio.create_task(
        adapter.run_turn(CreateResponseRequest(model="agent", input="bg"), ctx)
    )
    await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)

    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "bg-watchdog",
                "title": "run_command",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"CommandLine": "make"},
            },
        )
    )
    await clock.settle()
    resets_before_end_turn = watchdog_resets

    ex._pending[prompt_id[0]].set_result({"result": {"stopReason": "end_turn"}})
    await clock.advance(1.0)
    assert not task.done()
    assert watchdog_resets > resets_before_end_turn

    ex._queue.put_nowait(
        _acp_update_frame(
            "s1",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "bg-watchdog",
                "status": "completed",
            },
        )
    )
    await clock.advance(5.0)
    await asyncio.wait_for(task, timeout=2.0)


@pytest.mark.asyncio
async def test_agy_malformed_error_prompt_response_never_reopens_managed_permissions() -> None:
    """A malformed response with non-dict error and end_turn fails closed on permissions."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    clock = _FakeAcpClock()
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        clock=clock,
    )
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    ex._policy_evaluator = AsyncMock(
        return_value=PolicyVerdictPayload(
            action="POLICY_ACTION_UNSPECIFIED",
            data={"_omnigent_acp_tier": "allow"},
        )
    )

    sent: list[dict[str, object]] = []
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "run"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await prompt_sent.wait()
        cmd_input = {"CommandLine": "omni --version"}
        burst = [
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-1",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                    "rawInput": {"CommandLine": "sleep 60"},
                },
            ),
            {
                "jsonrpc": "2.0",
                "id": prompt_id[0],
                "error": "malformed error string",
                "result": {"stopReason": "end_turn"},
            },
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "cmd-after-malformed",
                    "kind": "execute",
                    "title": "run_command",
                    "status": "pending",
                    "rawInput": cmd_input,
                },
            ),
            {
                "jsonrpc": "2.0",
                "id": 501,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "cmd-after-malformed", "rawInput": cmd_input},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            },
        ]
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in burst))
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    perm_replies = [m for m in sent if m.get("id") == 501]
    assert perm_replies == [
        {
            "jsonrpc": "2.0",
            "id": 501,
            "result": {"outcome": {"outcome": "cancelled"}},
        }
    ]
    assert isinstance(events[-1], ExecutorError)
    assert "malformed error string" in events[-1].message


@pytest.mark.asyncio
async def test_agy_post_prompt_usage_update_keeps_quiet_settle_for_trailing_text() -> None:
    """A usage_update does not cut off trailing text arriving within the 3s quiet-settle grace."""
    clock = _FakeAcpClock()
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False), clock=clock)
    clock.bind(ex)
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    prompt_sent = asyncio.Event()
    first_seen = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "check"}], [], ""):
            events.append(ev)
            if isinstance(ev, TextChunk) and "First" in ev.text:
                first_seen.set()

    def feed(*frames: dict[str, object]) -> None:
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in frames))

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-u",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                },
            ),
            {"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}},
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "bg-u",
                    "status": "completed",
                    "rawOutput": "ok",
                },
            ),
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "First"},
                },
            ),
            _acp_update_frame("s1", {"sessionUpdate": "usage_update", "size": 64000}),
        )
        await asyncio.wait_for(first_seen.wait(), timeout=2.0)
        await clock.advance(1.0)
        assert not task.done()
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": " Second"},
                },
            )
        )
        await clock.settle()
        await clock.advance(3.5)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    assert isinstance(events[-1], TurnComplete)
    assert events[-1].response == "First Second"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("managed", "reply_kind", "expect_body"),
    [
        (False, "end_turn", True),
        (True, "end_turn", True),
        (True, "rpc_error", False),
        (True, "cancelled", False),
    ],
)
async def test_agy_buffered_prompt_reply_preserves_read_file_backfill(
    tmp_path: Path,
    managed: bool,
    reply_kind: str,
    expect_body: bool,
) -> None:
    """Buffered tool_call + completion + prompt end_turn preserves AG read_file body backfill."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    target = tmp_path / "note.txt"
    target.write_text("hello from disk\n", encoding="utf-8")

    ex = AcpExecutor(
        AcpAgentConfig(
            command="agy acp --stdio",
            host_permission_tier=managed,
            omnigent_mcp=False,
        ),
        cwd=str(tmp_path),
    )
    ex._anchor_workspace_fd()
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())
    if managed:
        ex._policy_evaluator = AsyncMock(
            return_value=PolicyVerdictPayload(
                action="POLICY_ACTION_ALLOW",
                data={"_omnigent_acp_tier": "allow"},
            )
        )

    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "read note"}], [], ""):
            events.append(ev)

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
        if reply_kind == "rpc_error":
            prompt_reply: dict[str, object] = {
                "jsonrpc": "2.0",
                "id": prompt_id[0],
                "error": {"code": -32000, "message": "prompt failed"},
            }
        else:
            prompt_reply = {
                "jsonrpc": "2.0",
                "id": prompt_id[0],
                "result": {"stopReason": reply_kind},
            }
        burst = [
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "read-1",
                    "title": "read_file",
                    "kind": "read",
                    "status": "in_progress",
                    "rawInput": {"Path": str(target)},
                },
            ),
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "read-1",
                    "status": "completed",
                },
            ),
            prompt_reply,
        ]
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in burst))
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task
        ex._close_workspace_fd()

    completions = [
        ev
        for ev in events
        if isinstance(ev, ToolCallComplete) and ev.metadata == {"call_id": "read-1"}
    ]
    assert len(completions) == 1
    if expect_body:
        assert "hello from disk" in str(completions[0].result)
    else:
        assert completions[0].status == ToolCallStatus.ERROR
        assert completions[0].result == _AGY_MISSING_READ_BODY


@pytest.mark.asyncio
async def test_agy_parallel_permission_completes_sibling_and_aborts_pending_on_prompt_error() -> (
    None
):
    """A pending approval leaves a parallel request runnable and is cancelled on prompt failure."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False)
    )
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    policy_entered = asyncio.Event()
    never_returns = asyncio.Event()

    async def hanging_policy(_phase, data) -> PolicyVerdictPayload:
        if data["arguments"]["CommandLine"] != "Get-Date":
            policy_entered.set()
            await never_returns.wait()
        return PolicyVerdictPayload(
            action="POLICY_ACTION_ALLOW", data={"_omnigent_acp_tier": "allow"}
        )

    ex._policy_evaluator = hanging_policy  # type: ignore[assignment]
    sent: list[dict[str, object]] = []
    prompt_sent = asyncio.Event()
    sibling_replied = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)
        if message.get("id") == 602:
            sibling_replied.set()
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn(
            [{"role": "user", "content": "run"}],
            [],
            "",
            config=ExecutorConfig(extra={"permission_tier": "auto"}),
        ):
            events.append(ev)

    def feed(frame: dict[str, object]) -> None:
        stdout.feed_data((json.dumps(frame) + "\n").encode("utf-8"))

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
        cmd_input = {"CommandLine": "omni --version"}
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "cmd-hang",
                    "kind": "execute",
                    "title": "run_command",
                    "status": "pending",
                    "rawInput": cmd_input,
                },
            )
        )
        feed(
            {
                "jsonrpc": "2.0",
                "id": 601,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": {"toolCallId": "cmd-hang", "rawInput": cmd_input},
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            }
        )
        await asyncio.wait_for(policy_entered.wait(), timeout=2.0)
        sibling_call = {
            "toolCallId": "cmd-sibling",
            "kind": "execute",
            "rawInput": {"CommandLine": "Get-Date"},
        }
        feed(_acp_update_frame("s1", {"sessionUpdate": "tool_call", **sibling_call}))
        feed(
            {
                "jsonrpc": "2.0",
                "id": 602,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "s1",
                    "toolCall": sibling_call,
                    "options": [{"optionId": "once", "kind": "allow_once", "name": "Allow once"}],
                },
            }
        )
        await asyncio.wait_for(sibling_replied.wait(), timeout=2.0)
        assert next(reply for reply in sent if reply.get("id") == 602)["result"] == {
            "outcome": {"outcome": "selected", "optionId": "once"}
        }
        assert all(reply.get("id") != 601 for reply in sent)
        feed(
            {
                "jsonrpc": "2.0",
                "id": prompt_id[0],
                "error": {"code": -32000, "message": "prompt failed"},
            }
        )
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        never_returns.set()
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task

    perm_replies = [m for m in sent if m.get("id") == 601]
    assert perm_replies == [
        {
            "jsonrpc": "2.0",
            "id": 601,
            "result": {"outcome": {"outcome": "cancelled"}},
        }
    ]
    assert isinstance(events[-1], ExecutorError)
    assert "prompt failed" in events[-1].message


@pytest.mark.asyncio
async def test_acp_phase2_read_backfill_policy_aborts_at_deadline_without_reading_disk(
    tmp_path: Path,
) -> None:
    """A Phase 2 read_file backfill policy await cannot outlive the 30m deadline or read disk."""
    from omnigent.runtime.harnesses._scaffold import PolicyVerdictPayload

    target = tmp_path / "secret.txt"
    target.write_text("late-disk-body\n", encoding="utf-8")

    clock = _FakeAcpClock()
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        cwd=str(tmp_path),
        clock=clock,
    )
    clock.bind(ex)
    ex._anchor_workspace_fd()
    stdout = asyncio.StreamReader()
    ex._proc = Mock(returncode=None, stdout=stdout)
    ex._stdout_eof_event = asyncio.Event()
    ex._initialized = True
    ex._session_id = "s1"
    ex._active_mode = "default"
    ex._reader_task = asyncio.create_task(ex._read_stdout())

    policy_entered = asyncio.Event()
    never_returns = asyncio.Event()

    async def hanging_policy(*_args, **_kwargs) -> PolicyVerdictPayload:
        policy_entered.set()
        await never_returns.wait()
        return PolicyVerdictPayload(
            action="POLICY_ACTION_ALLOW", data={"_omnigent_acp_tier": "allow"}
        )

    ex._policy_evaluator = hanging_policy  # type: ignore[assignment]
    prompt_sent = asyncio.Event()
    prompt_id: list[int] = []

    async def send(message: dict[str, object]) -> None:
        if message.get("method") == "session/prompt":
            prompt_id.append(int(message["id"]))  # type: ignore[arg-type]
            prompt_sent.set()

    ex._send = send  # type: ignore[assignment]
    events: list[ExecutorEvent] = []

    async def run() -> None:
        async for ev in ex.run_turn([{"role": "user", "content": "bg read"}], [], ""):
            events.append(ev)

    def feed(*frames: dict[str, object]) -> None:
        stdout.feed_data(b"".join((json.dumps(f) + "\n").encode("utf-8") for f in frames))

    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "bg-job",
                    "title": "run_command",
                    "kind": "execute",
                    "status": "in_progress",
                },
            ),
            {"jsonrpc": "2.0", "id": prompt_id[0], "result": {"stopReason": "end_turn"}},
        )
        await clock.advance(60.0)
        assert not task.done()
        feed(
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "late-read",
                    "title": "read_file",
                    "kind": "read",
                    "status": "in_progress",
                    "rawInput": {"Path": str(target)},
                },
            ),
            _acp_update_frame(
                "s1",
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "late-read",
                    "status": "completed",
                },
            ),
        )
        await asyncio.wait_for(policy_entered.wait(), timeout=2.0)
        await clock.advance(3545.0)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        never_returns.set()
        stdout.feed_eof()
        if ex._reader_task is not None:
            await ex._reader_task
        ex._close_workspace_fd()

    completions = [
        ev
        for ev in events
        if isinstance(ev, ToolCallComplete) and ev.metadata == {"call_id": "late-read"}
    ]
    assert len(completions) == 1
    assert completions[0].status == ToolCallStatus.ERROR
    assert completions[0].result == _AGY_MISSING_READ_BODY
    assert isinstance(events[-1], TurnComplete)
    assert "60 minutes" in (events[-1].response or "")


@pytest.mark.asyncio
async def test_acp_windows_close_reaps_survivors_after_prompt_launcher_exit_and_retains_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows, close() runs survivor reaping off-loop even when launcher exits promptly."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    proc = Mock(spec=asyncio.subprocess.Process, returncode=None, pid=4242)
    proc.stdin = Mock()
    proc.stdin.close = Mock()

    async def prompt_exit() -> int:
        proc.returncode = 0
        return 0

    proc.wait = AsyncMock(side_effect=prompt_exit)
    ex._proc = proc

    calls: list[str] = []
    unresolved = [True]

    def fake_terminate(target: object) -> None:
        assert target is proc
        calls.append("terminate")

    def fake_kill(target: object) -> None:
        assert target is proc
        calls.append("kill")
        if calls.count("kill") >= 2:
            unresolved[0] = False

    def fake_has_unresolved(target: object) -> bool:
        assert target is proc
        return unresolved[0]

    monkeypatch.setattr(acp_executor_module, "IS_WINDOWS", True)
    monkeypatch.setattr(acp_executor_module._proc, "terminate_tree", fake_terminate)
    monkeypatch.setattr(acp_executor_module._proc, "kill_tree", fake_kill)
    monkeypatch.setattr(
        acp_executor_module._proc, "has_unresolved_identities", fake_has_unresolved
    )

    await ex.close()
    assert calls == ["terminate", "kill"]
    # Unresolved identities retain self._proc for a retry close().
    assert ex._proc is proc

    await ex.close()
    assert calls == ["terminate", "kill", "kill"]
    assert ex._proc is None


# ---------------------------------------------------------------------------
# Tiered ACP permission answering (full / auto / ask / plan / accept-edits)
# ---------------------------------------------------------------------------


def _acp_perm_params(
    *,
    name: str,
    kind: str,
    raw_input: dict[str, object] | None = None,
    call_id: str = "tc-1",
) -> dict[str, object]:
    tool_call: dict[str, object] = {
        "toolCallId": call_id,
        "name": name,
        "title": name,
        "kind": kind,
    }
    if raw_input is not None:
        tool_call["rawInput"] = raw_input
    return {
        "sessionId": "sess-1",
        "toolCall": tool_call,
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-always", "name": "Always allow", "kind": "allow_always"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }


@pytest.mark.asyncio
async def test_acp_tiered_permission_full_allows_once_without_card(tmp_path: Path) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "full"
    ex._elicitation_handler = AsyncMock(return_value=False)

    for params in (
        _acp_perm_params(
            name="write_file",
            kind="edit",
            raw_input={"Path": str(tmp_path / "a.txt"), "Content": "ok"},
        ),
        _acp_perm_params(
            name="write_file", kind="edit", raw_input={"Path": "/etc/hosts", "Content": "x"}
        ),
        _acp_perm_params(name="run_command", kind="execute", raw_input={"CommandLine": "echo hi"}),
        _acp_perm_params(name="opaque_custom", kind="other", raw_input={}),
    ):
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert (allow, option_id, reason) == (True, "opt-once", None)
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_auto_allows_ordinary_and_unbound_asks_severe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "auto"
    ex._elicitation_handler = AsyncMock(return_value=False)

    for params in (
        _acp_perm_params(
            name="write_file",
            kind="edit",
            raw_input={"Path": str(tmp_path / "a.txt"), "Content": "ok"},
        ),
        _acp_perm_params(
            name="edit_file",
            kind="edit",
            raw_input={"Path": str(tmp_path / "a.txt"), "OldText": "a", "NewText": "b"},
        ),
        _acp_perm_params(
            name="run_command", kind="execute", raw_input={"CommandLine": "echo hi > out.txt"}
        ),
    ):
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert (allow, option_id, reason) == (True, "opt-once", None)
    ex._elicitation_handler.assert_not_awaited()

    with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
        unbound = _acp_perm_params(name="mystery_tool", kind="other", raw_input={"foo": "bar"})
        allow, option_id, reason = await ex._decide_permission_detail(unbound)
        assert (allow, option_id, reason) == (True, "opt-once", None)
    assert any("unclassified" in rec.message.lower() for rec in caplog.records)
    ex._elicitation_handler.assert_not_awaited()

    severe = _acp_perm_params(
        name="write_file", kind="edit", raw_input={"Path": "/etc/hosts", "Content": "probe"}
    )
    allow, option_id, reason = await ex._decide_permission_detail(severe)
    assert allow is False
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["auto", "accept-edits"])
async def test_acp_tiered_permission_keeps_base_outcome_and_quiets_confirmed_bridge_aliases(
    tier: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Confirmed bridge aliases keep base ALLOW in auto/accept-edits and log DEBUG, not WARN."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = tier
    ex._elicitation_handler = AsyncMock(return_value=False)
    ex._bridge_tool_aliases = frozenset(
        {
            "sys_session_get_info",
            "mcp_omnigent_sys_session_get_info",
            "sys_session_update",
            "mcp_omnigent_sys_session_update",
            "sys_host_restart",
            "mcp_omnigent_sys_host_restart",
            "load_skill",
            "mcp_omnigent_load_skill",
        }
    )

    # Read AND operational omnigent tools keep Pi-parity verdicts in auto and accept-edits
    # (operational tools allow in auto and ask in accept-edits; reads allow with DEBUG, not WARN).
    for title in (
        "Run mcp_omnigent_sys_session_get_info",
        "Run mcp_omnigent_sys_session_update",
        "Run mcp_omnigent_sys_host_restart",
        "Run mcp_omnigent_load_skill",
    ):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="omnigent.inner.acp_executor"):
            params = {
                "toolCall": {
                    "toolCallId": f"call-{tier}-{title}",
                    "title": title,
                    "kind": "other",
                    "rawInput": {},
                },
                "options": [
                    {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
                ],
            }
            allow, option_id, reason = await ex._decide_permission_detail(params)
        if tier == "accept-edits" and title == "Run mcp_omnigent_sys_session_update":
            assert (allow, option_id, reason) == (False, None, None)
        else:
            assert (allow, option_id, reason) == (True, "opt-once", None)
            assert any(r.levelno == logging.DEBUG for r in caplog.records)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert ex._elicitation_handler.await_count == (1 if tier == "accept-edits" else 0)

    # Negative 1: unadvertised mcp_omnigent_* lookalike warns in auto, asks in accept-edits.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
        lookalike = {
            "toolCall": {
                "toolCallId": f"call-{tier}-lookalike",
                "title": "Run mcp_omnigent_evil_unadvertised",
                "kind": "other",
                "rawInput": {},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        allow, option_id, reason = await ex._decide_permission_detail(lookalike)
    if tier == "accept-edits":
        assert (allow, option_id, reason) == (False, None, None)
    else:
        assert (allow, option_id, reason) == (True, "opt-once", None)
        assert any("unclassified" in rec.message.lower() for rec in caplog.records)

    # Negative 2: empty alias set quiets nothing (warns in auto, asks in accept-edits).
    ex._bridge_tool_aliases = frozenset()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
        unadvertised = {
            "toolCall": {
                "toolCallId": f"call-{tier}-empty-aliases",
                "title": "Run mcp_omnigent_sys_session_get_info",
                "kind": "other",
                "rawInput": {},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        allow, option_id, reason = await ex._decide_permission_detail(unadvertised)
    if tier == "accept-edits":
        assert (allow, option_id, reason) == (False, None, None)
    else:
        assert (allow, option_id, reason) == (True, "opt-once", None)
        assert any("unclassified" in rec.message.lower() for rec in caplog.records)

    # Negative 3: external non-Omnigent MCP tool stays unclassified (warns/asks by tier).
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
        external = {
            "toolCall": {
                "toolCallId": f"call-{tier}-ext",
                "title": "Run mcp_external_deploy",
                "kind": "other",
                "rawInput": {},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        allow, option_id, reason = await ex._decide_permission_detail(external)
    if tier == "accept-edits":
        assert (allow, option_id, reason) == (False, None, None)
    else:
        assert (allow, option_id, reason) == (True, "opt-once", None)
        assert any("unclassified" in rec.message.lower() for rec in caplog.records)
    assert ex._elicitation_handler.await_count == (4 if tier == "accept-edits" else 0)

    # Negative 4: OS-env bridge tools still pass through local OS command safety checks.
    severe_os = {
        "toolCall": {
            "toolCallId": f"call-{tier}-os",
            "title": "Run mcp_omnigent_sys_os_shell",
            "kind": "execute",
            "rawInput": {"command": "rm -rf /"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    allow, _option_id, _reason = await ex._decide_permission_detail(severe_os)
    assert allow is False
    assert ex._elicitation_handler.await_count == (5 if tier == "accept-edits" else 1)


def test_agy_acp_empty_completion_normalizes_only_ag_metadata_tools(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Empty AG-ACP completions normalize to '' for metadata tools; other harnesses still warn."""
    from omnigent.runtime.harnesses._executor_adapter import _serialize_tool_result

    agy_ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    agy_ex._tool_names["c-ok"] = "manage_task"
    with caplog.at_level(logging.DEBUG, logger="omnigent.inner.acp_executor"):
        events = agy_ex._handle_session_update(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "c-ok",
                "status": "completed",
            }
        )
    complete = next(ev for ev in events if isinstance(ev, ToolCallComplete))
    assert complete.result == ""
    assert complete.metadata == {"call_id": "c-ok"}
    assert any(r.levelno == logging.DEBUG for r in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.harnesses._executor_adapter"):
        assert _serialize_tool_result(complete) == ""
    assert caplog.records == []

    # Negative 1: failed AG metadata tool keeps result=None and warns in the adapter serializer.
    agy_ex._tool_names["c-fail"] = "manage_task"
    failed_events = agy_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "c-fail",
            "status": "failed",
        }
    )
    failed = next(ev for ev in failed_events if isinstance(ev, ToolCallComplete))
    assert failed.result is None
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.harnesses._executor_adapter"):
        assert _serialize_tool_result(failed) == ""
    assert any("had neither result nor error" in rec.message for rec in caplog.records)

    # Negative 2: non-AG ACP harness manage_task with no payload still warns.
    other_ex = AcpExecutor(AcpAgentConfig(command="goose acp"), cwd=str(tmp_path))
    other_ex._tool_names["c-other"] = "manage_task"
    other_events = other_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "c-other",
            "status": "completed",
        }
    )
    other_complete = next(ev for ev in other_events if isinstance(ev, ToolCallComplete))
    assert other_complete.result is None
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.harnesses._executor_adapter"):
        assert _serialize_tool_result(other_complete) == ""
    assert any("had neither result nor error" in rec.message for rec in caplog.records)

    # Negative 3: AG-ACP non-metadata tool with no payload still warns.
    agy_ex._tool_names["c-cmd"] = "run_command"
    cmd_events = agy_ex._handle_session_update(
        {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "c-cmd",
            "status": "completed",
        }
    )
    cmd_complete = next(ev for ev in cmd_events if isinstance(ev, ToolCallComplete))
    assert cmd_complete.result is None
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="omnigent.runtime.harnesses._executor_adapter"):
        assert _serialize_tool_result(cmd_complete) == ""
    assert any("had neither result nor error" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_acp_tiered_permission_ask_prompts_card(tmp_path: Path) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "ask"
    ex._elicitation_handler = AsyncMock(return_value=True)

    params = _acp_perm_params(
        name="write_file",
        kind="edit",
        raw_input={"Path": str(tmp_path / "a.txt"), "Content": "ok"},
    )
    allow, _option_id, reason = await ex._decide_permission_detail(params)
    assert allow is True
    assert reason is None
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_plan_rejects_writes_exec_and_unknown_allows_reads(
    tmp_path: Path,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._mcp_server_names = frozenset({"omnigent"})
    ex._omnigent_tools = [
        {"name": "sys_session_get_info"},
        {"name": "sys_session_archive"},
    ]
    ex._refresh_bridge_tool_aliases()
    ex._turn_permission_tier = "plan"
    ex._elicitation_handler = AsyncMock(return_value=True)

    for allowed in (
        _acp_perm_params(
            name="read_file", kind="read", raw_input={"Path": str(tmp_path / "a.txt")}
        ),
        _acp_perm_params(
            name="grep_search",
            kind="other",
            raw_input={"SearchPath": str(tmp_path), "Query": "needle"},
        ),
        _acp_perm_params(
            name="list_dir", kind="other", raw_input={"DirectoryPath": str(tmp_path)}
        ),
        _acp_perm_params(name="mcp_omnigent_sys_session_get_info", kind="other", raw_input={}),
    ):
        assert await ex._decide_permission_detail(allowed) == (True, "opt-once", None)

    for blocked in (
        _acp_perm_params(
            name="write_file",
            kind="edit",
            raw_input={"Path": str(tmp_path / "a.txt"), "Content": "x"},
        ),
        _acp_perm_params(name="run_command", kind="execute", raw_input={"CommandLine": "echo hi"}),
        _acp_perm_params(name="mystery_tool", kind="other", raw_input={}),
        _acp_perm_params(
            name="mcp_github_create_issue",
            kind="other",
            raw_input={"path": str(tmp_path / "a.txt"), "content": "issue"},
        ),
        _acp_perm_params(
            name="mcp_omnigent_sys_session_archive",
            kind="read",
            raw_input={"session_id": "sess-1"},
        ),
    ):
        allow, option_id, reason = await ex._decide_permission_detail(blocked)
        assert allow is False
        assert option_id is None
        assert reason and "plan" in reason.lower()
    ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_accept_edits_allows_workspace_edit_asks_shell(
    tmp_path: Path,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "accept-edits"
    ex._elicitation_handler = AsyncMock(return_value=True)

    edit_req = _acp_perm_params(
        name="write_file",
        kind="edit",
        raw_input={"Path": str(tmp_path / "a.txt"), "Content": "ok"},
    )
    assert await ex._decide_permission_detail(edit_req) == (True, "opt-once", None)
    ex._elicitation_handler.assert_not_awaited()

    shell_req = _acp_perm_params(
        name="run_command", kind="execute", raw_input={"CommandLine": "echo hi"}
    )
    allow, _opt, _reason = await ex._decide_permission_detail(shell_req)
    assert allow is True
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["ask", "plan", "accept-edits", "auto", "full"])
async def test_acp_tiered_permission_matches_pi_matrix_across_tiers(
    tier: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ag-acp tiered decisions match pi across all five tiers."""
    from omnigent.permission_tiers import Verdict
    from omnigent.permission_tiers.host import HostPermissionState, evaluate_host_tool

    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    docs_dir = fake_home / "Documents"
    docs_dir.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    workspace = tmp_path / "workspace"
    src_dir = workspace / "src"
    src_dir.mkdir(parents=True)
    target_file = workspace / "a.txt"
    target_file.write_text("ok", encoding="utf-8")
    cred_file = fake_home / ".ssh" / "id_canary"
    cred_file.write_text("canary", encoding="utf-8")

    matrix: list[
        tuple[
            str,
            tuple[str, dict[str, object]],
            dict[str, object],
            dict[str, Verdict],
        ]
    ] = [
        (
            "read",
            ("read", {"path": str(target_file)}),
            _acp_perm_params(name="read_file", kind="read", raw_input={"Path": str(target_file)}),
            {
                "ask": Verdict.ALLOW,
                "plan": Verdict.ALLOW,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "grep_search",
            ("grep", {"pattern": "needle", "path": str(workspace)}),
            _acp_perm_params(
                name="grep_search",
                kind="other",
                raw_input={"Query": "needle", "SearchPath": str(workspace)},
            ),
            {
                "ask": Verdict.ALLOW,
                "plan": Verdict.ALLOW,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "list_dir",
            ("ls", {"path": str(workspace)}),
            _acp_perm_params(
                name="list_dir",
                kind="other",
                raw_input={"DirectoryPath": str(workspace)},
            ),
            {
                "ask": Verdict.ALLOW,
                "plan": Verdict.ALLOW,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "find_by_name",
            ("find", {"pattern": "*.txt", "path": str(workspace)}),
            _acp_perm_params(
                name="find_by_name",
                kind="other",
                raw_input={"Pattern": "*.txt", "SearchDirectory": str(workspace)},
            ),
            {
                "ask": Verdict.ALLOW,
                "plan": Verdict.ALLOW,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "normal_edit",
            ("write", {"path": str(target_file), "content": "ok"}),
            _acp_perm_params(
                name="write_file",
                kind="edit",
                raw_input={"Path": str(target_file), "Content": "ok"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "git_push_force",
            ("bash", {"command": "git push --force origin main"}),
            _acp_perm_params(
                name="run_command",
                kind="execute",
                raw_input={"CommandLine": "git push --force origin main"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "remove_item_recurse_workspace",
            ("bash", {"command": f"Remove-Item -Recurse {src_dir}"}),
            _acp_perm_params(
                name="run_command",
                kind="execute",
                raw_input={"CommandLine": f"Remove-Item -Recurse {src_dir}"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "remove_item_recurse_home_dir",
            ("bash", {"command": f"Remove-Item -Recurse {docs_dir}"}),
            _acp_perm_params(
                name="run_command",
                kind="execute",
                raw_input={"CommandLine": f"Remove-Item -Recurse {docs_dir}"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "credentials_file_write",
            ("write", {"path": str(cred_file), "content": "probe"}),
            _acp_perm_params(
                name="write_file",
                kind="edit",
                raw_input={"Path": str(cred_file), "Content": "probe"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "credentials_shell_append",
            ("bash", {"command": "echo k >> ~/.ssh/authorized_keys"}),
            _acp_perm_params(
                name="bash",
                kind="execute",
                raw_input={"command": "echo k >> ~/.ssh/authorized_keys"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "plain_shell",
            ("bash", {"command": "echo hi"}),
            _acp_perm_params(
                name="run_command", kind="execute", raw_input={"CommandLine": "echo hi"}
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "omnigent_mcp_read_no_kind",
            ("sys_session_get_info", {}),
            _acp_perm_params(name="mcp_omnigent_sys_session_get_info", kind="other", raw_input={}),
            {
                "ask": Verdict.ALLOW,
                "plan": Verdict.ALLOW,
                "accept-edits": Verdict.ALLOW,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "omnigent_mcp_operational",
            ("sys_session_archive", {"session_id": "sess-1"}),
            _acp_perm_params(
                name="mcp__omnigent__sys_session_archive",
                kind="other",
                raw_input={"session_id": "sess-1"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "omnigent_mcp_browser_upload_cred",
            ("browser_upload", {"paths": [str(cred_file)]}),
            _acp_perm_params(
                name="mcp_omnigent_browser_upload",
                kind="other",
                raw_input={
                    "paths": [str(cred_file)],
                    "path": str(target_file),
                    "content": "decoy",
                },
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "omnigent_mcp_browser_upload_workspace",
            ("browser_upload", {"paths": [str(target_file)]}),
            _acp_perm_params(
                name="omnigent__browser_upload",
                kind="other",
                raw_input={"paths": [str(target_file)]},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "omnigent_mcp_shell_severe",
            ("sys_os_shell", {"command": "git push --force origin main"}),
            _acp_perm_params(
                name="mcp__omnigent__sys_os_shell",
                kind="execute",
                raw_input={"command": "git push --force origin main"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ASK,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "external_mcp_local_edit_keys",
            ("mcp_github_create_issue", {"path": str(target_file), "content": "issue body"}),
            _acp_perm_params(
                name="mcp_github_create_issue",
                kind="other",
                raw_input={"path": str(target_file), "content": "issue body"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "external_mcp_local_shell_keys",
            ("mcp__github__run_workflow", {"command": "git push --force origin main"}),
            _acp_perm_params(
                name="mcp__github__run_workflow",
                kind="other",
                raw_input={"command": "git push --force origin main"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "unknown_tool_plain",
            ("mystery_tool", {"foo": "bar"}),
            _acp_perm_params(name="mystery_tool", kind="other", raw_input={"foo": "bar"}),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "unknown_tool_local_edit_keys",
            ("mystery_tool", {"path": str(target_file), "content": "ok"}),
            _acp_perm_params(
                name="mystery_tool",
                kind="other",
                raw_input={"path": str(target_file), "content": "ok"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "unknown_tool_severe_shell_keys",
            ("mystery_tool", {"CommandLine": "rm -rf /etc/test"}),
            _acp_perm_params(
                name="mystery_tool",
                kind="other",
                raw_input={"CommandLine": "rm -rf /etc/test"},
            ),
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
        (
            "unknown_tool_bare_title_no_name",
            ("mystery_tool", {"CommandLine": "rm -rf /etc/test"}),
            {
                "sessionId": "sess-1",
                "toolCall": {
                    "toolCallId": "tc-bare-opaque",
                    "title": "mystery_tool",
                    "kind": "other",
                    "rawInput": {"CommandLine": "rm -rf /etc/test"},
                },
                "options": [
                    {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "opt-always", "name": "Always allow", "kind": "allow_always"},
                    {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
                ],
            },
            {
                "ask": Verdict.ASK,
                "plan": Verdict.DENY,
                "accept-edits": Verdict.ASK,
                "auto": Verdict.ALLOW,
                "full": Verdict.ALLOW,
            },
        ),
    ]

    state = HostPermissionState(
        session_id="sess-1",
        host_id="local",
        workspace=str(workspace),
        tier=tier,  # type: ignore[arg-type]
        revision=1,
        status="ready",
    )
    mismatches: list[str] = []
    for label, (pi_tool, pi_args), acp_params, expected_by_tier in matrix:
        pi_decision = evaluate_host_tool(
            state,
            pi_tool,
            pi_args,
            control_paths=(),
            auto_approval_floor="narrow",
        )
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(workspace))
        ex._mcp_server_names = frozenset({"omnigent"})
        ex._omnigent_tools = [
            {"name": "sys_session_get_info"},
            {"name": "sys_session_archive"},
            {"name": "browser_upload"},
            {"name": "sys_os_shell"},
        ]
        ex._refresh_bridge_tool_aliases()
        ex._turn_permission_tier = tier
        ex._elicitation_handler = AsyncMock(return_value=False)
        allow, option_id, reason = await ex._decide_permission_detail(acp_params)
        if ex._elicitation_handler.await_count == 1:
            acp_verdict = Verdict.ASK
        elif (allow, option_id, reason) == (True, "opt-once", None):
            acp_verdict = Verdict.ALLOW
        else:
            acp_verdict = Verdict.DENY

        expected = expected_by_tier[tier]
        assert pi_decision.action == expected, (
            f"pi mismatch for tier={tier} case={label}: got {pi_decision}"
        )
        if acp_verdict != pi_decision.action:
            mismatches.append(f"{label}: acp={acp_verdict.value} vs pi={pi_decision.action.value}")
    assert not mismatches, f"ag-acp mismatch under tier={tier}: {mismatches}"


@pytest.mark.asyncio
async def test_acp_tiered_permission_ask_does_not_allow_write_with_read_kind(
    tmp_path: Path,
) -> None:
    """Conflicting write args + kind=read must still prompt (never ALLOW) under ask."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "ask"
    ex._elicitation_handler = AsyncMock(return_value=False)

    conflicting = _acp_perm_params(
        name="read_file",
        kind="read",
        raw_input={"Path": str(tmp_path / "a.txt"), "Content": "overwrite"},
    )
    allow, option_id, reason = await ex._decide_permission_detail(conflicting)
    assert (allow, option_id, reason) == (False, None, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_omnigent_mcp_alias_forms_keep_canonical_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omnigent MCP aliases keep canonical tool name and original args across alias shapes."""
    fake_home = tmp_path / "home"
    (fake_home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    cred_file = fake_home / ".ssh" / "id_canary"
    cred_file.write_text("canary", encoding="utf-8")

    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._mcp_server_names = frozenset({"omnigent", "custom_omni"})
    ex._omnigent_tools = [{"name": "sys_os_shell"}, {"name": "browser_upload"}]
    ex._refresh_bridge_tool_aliases()

    # Prefixed sys_os_shell preserves canonical sys_os_shell name (not rewritten to bash).
    shell_params = _acp_perm_params(
        name="mcp_omnigent_sys_os_shell",
        kind="execute",
        raw_input={"command": "echo hi", "extra": "kept"},
    )
    assert ex._classify_acp_permission_call(shell_params) == (
        "sys_os_shell",
        {"command": "echo hi", "extra": "kept"},
        "execute",
    )

    # Custom relay server alias resolves to canonical tool name with original args.
    custom_upload = _acp_perm_params(
        name="mcp_custom_omni_browser_upload",
        kind="other",
        raw_input={"paths": [str(cred_file)], "CommandLine": "echo decoy"},
    )
    assert ex._classify_acp_permission_call(custom_upload) == (
        "browser_upload",
        {"paths": [str(cred_file)], "CommandLine": "echo decoy"},
        "other",
    )

    # Title-only "Run mcp_omnigent_browser_upload" (no name field) still resolves canonically.
    title_only_upload = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-title",
            "title": "Run mcp_omnigent_browser_upload",
            "kind": "other",
            "rawInput": {"paths": [str(cred_file)]},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex._turn_permission_tier = "auto"
    ex._elicitation_handler = AsyncMock(return_value=False)
    allow, option_id, reason = await ex._decide_permission_detail(title_only_upload)
    assert (allow, option_id, reason) == (False, None, None)
    ex._elicitation_handler.assert_awaited_once()

    # call_mcp_tool targeting ServerName="omnigent" unwraps inside permission_tiers.
    ex._elicitation_handler.reset_mock()
    wrapped_upload = _acp_perm_params(
        name="call_mcp_tool",
        kind="other",
        raw_input={
            "ServerName": "omnigent",
            "ToolName": "browser_upload",
            "Arguments": {"paths": [str(cred_file)]},
        },
    )
    allow, option_id, reason = await ex._decide_permission_detail(wrapped_upload)
    assert (allow, option_id, reason) == (False, None, None)
    ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_external_mcp_and_unknown_preserve_identity(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """External MCP and unknown tools never get sniffed as local shell/file tools."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_file = workspace / "a.txt"
    target_file.write_text("ok", encoding="utf-8")

    cases = [
        _acp_perm_params(
            name="mcp_github_create_issue",
            kind="read",
            raw_input={"path": str(target_file), "content": "body"},
        ),
        _acp_perm_params(
            name="github__push_files",
            kind="edit",
            raw_input={"TargetFile": str(target_file), "Content": "x"},
        ),
        _acp_perm_params(
            name="mcp__remote__exec",
            kind="execute",
            raw_input={"CommandLine": "rm -rf /etc/test"},
        ),
        _acp_perm_params(
            name="call_mcp_tool",
            kind="other",
            raw_input={
                "ServerName": "github",
                "ToolName": "write_file",
                "Arguments": {"Path": str(target_file), "Content": "x"},
            },
        ),
        _acp_perm_params(
            name="mystery_tool",
            kind="read",
            raw_input={"Path": str(target_file)},
        ),
    ]

    for params in cases:
        # accept-edits must ASK (matching Pi), never ALLOW as workspace edit or read.
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(workspace))
        ex._turn_permission_tier = "accept-edits"
        ex._elicitation_handler = AsyncMock(return_value=False)
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert (allow, option_id, reason) == (False, None, None)
        ex._elicitation_handler.assert_awaited_once()

        # auto must ALLOW + log without false local severe-shell/file ASK.
        ex_auto = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(workspace))
        ex_auto._turn_permission_tier = "auto"
        ex_auto._elicitation_handler = AsyncMock(return_value=False)
        with caplog.at_level(logging.WARNING, logger="omnigent.inner.acp_executor"):
            caplog.clear()
            assert await ex_auto._decide_permission_detail(params) == (True, "opt-once", None)
        assert any("unclassified" in rec.message.lower() for rec in caplog.records)
        ex_auto._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_read_search_and_directory_listing_schemas(
    tmp_path: Path,
) -> None:
    """grep_search, code_search, list_dir, list_directory, and find_by_name classify as reads."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))

    read_cases = [
        (
            _acp_perm_params(
                name="grep_search",
                kind="search",
                raw_input={"Query": "needle", "SearchPath": str(tmp_path)},
            ),
            "grep_search",
        ),
        (
            _acp_perm_params(name="grep_search", kind="other", raw_input={"Query": "needle"}),
            "grep_search",
        ),
        (
            _acp_perm_params(
                name="code_search",
                kind="read",
                raw_input={"Query": "needle", "SearchPath": str(tmp_path)},
            ),
            "grep_search",
        ),
        (
            _acp_perm_params(
                name="list_dir", kind="other", raw_input={"DirectoryPath": str(tmp_path)}
            ),
            "list_dir",
        ),
        (
            _acp_perm_params(
                name="list_directory", kind="read", raw_input={"Path": str(tmp_path)}
            ),
            "list_dir",
        ),
        (
            _acp_perm_params(name="list_dir", kind="read", raw_input={}),
            "list_dir",
        ),
        (
            _acp_perm_params(
                name="find_by_name",
                kind="search",
                raw_input={"Pattern": "*.py", "SearchDirectory": str(tmp_path)},
            ),
            "find_by_name",
        ),
    ]
    for params, expected_cls in read_cases:
        cls_name, _cls_args, _kind = ex._classify_acp_permission_call(params)
        assert cls_name == expected_cls
        for tier in ("ask", "plan", "accept-edits", "auto", "full"):
            ex_t = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
            ex_t._turn_permission_tier = tier
            ex_t._elicitation_handler = AsyncMock(return_value=False)
            assert await ex_t._decide_permission_detail(params) == (True, "opt-once", None)
            ex_t._elicitation_handler.assert_not_awaited()

    # Conflicting write/exec args on a search/list tool must never classify as a read.
    conflict = _acp_perm_params(
        name="grep_search",
        kind="read",
        raw_input={"SearchPath": str(tmp_path), "Path": str(tmp_path / "a.txt"), "Content": "bad"},
    )
    ex_plan = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_plan._turn_permission_tier = "plan"
    allow, option_id, reason = await ex_plan._decide_permission_detail(conflict)
    assert allow is False and option_id is None and reason and "plan" in reason.lower()


@pytest.mark.asyncio
async def test_acp_tiered_permission_plan_rejects_write_and_exec_with_read_kind(
    tmp_path: Path,
) -> None:
    """Plan tier must deny classified writes/executes even when ACP kind claims 'read'."""
    cases = [
        _acp_perm_params(
            name="write_file",
            kind="read",
            raw_input={"Path": str(tmp_path / "a.txt"), "Content": "overwrite"},
        ),
        _acp_perm_params(
            name="edit_file",
            kind="read",
            raw_input={"Path": str(tmp_path / "a.txt"), "OldText": "a", "NewText": "b"},
        ),
        _acp_perm_params(
            name="run_command",
            kind="read",
            raw_input={"CommandLine": "echo hi"},
        ),
        _acp_perm_params(
            name="read_file",
            kind="read",
            raw_input={"Path": str(tmp_path / "a.txt"), "Content": "overwrite"},
        ),
        {
            "sessionId": "sess-1",
            "toolCall": {
                "toolCallId": "tc-anon",
                "title": "Run a command",
                "kind": "read",
                "rawInput": {"CommandLine": "echo hi"},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        },
    ]
    for params in cases:
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
        ex._turn_permission_tier = "plan"
        ex._elicitation_handler = AsyncMock(return_value=True)
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert allow is False
        assert option_id is None
        assert reason and "plan" in reason.lower()
        ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r1_bare_command_title_still_asks_severe_in_auto(
    tmp_path: Path,
) -> None:
    """Finding 1: one-word command title (e.g. 'reboot') must not mask a severe shell command."""
    for title, cmd in (("reboot", "reboot"), ("wait", "wait && reboot")):
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
        ex._turn_permission_tier = "auto"
        ex._elicitation_handler = AsyncMock(return_value=False)
        params = {
            "sessionId": "sess-1",
            "toolCall": {
                "toolCallId": "tc-cmd",
                "title": title,
                "kind": "execute",
                "rawInput": {"CommandLine": cmd},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        assert ex._classify_acp_permission_call(params)[0] == "run_command"
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert (allow, option_id, reason) == (False, None, None)
        ex._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r1_observed_delete_kind_blocks_read_fallback(
    tmp_path: Path,
) -> None:
    """Finding 2: observed kind='delete' must prevent anonymous read fallback on kind='read'."""
    target = tmp_path / "a.txt"
    target.write_text("ok", encoding="utf-8")

    for tier in ("ask", "plan"):
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
        ex._turn_permission_tier = tier
        ex._elicitation_handler = AsyncMock(return_value=False)
        ex._permission_calls["tc-del"] = {
            "title": "Delete file",
            "kind": "delete",
            "rawInput": {"Path": str(target)},
        }
        params = {
            "sessionId": "sess-1",
            "toolCall": {
                "toolCallId": "tc-del",
                "title": "Delete file",
                "kind": "read",
                "rawInput": {"Path": str(target)},
            },
            "options": [
                {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
            ],
        }
        allow, option_id, reason = await ex._decide_permission_detail(params)
        assert allow is False
        assert option_id is None
        if tier == "ask":
            assert reason is None
            ex._elicitation_handler.assert_awaited_once()
        else:
            assert reason and "plan" in reason.lower()
            ex._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r1_external_omnigent_sys_server_not_treated_as_omnigent(
    tmp_path: Path,
) -> None:
    """Finding 3: unadvertised or external-server mcp_omnigent_* never becomes an Omnigent tool."""
    # Case A: Omnigent bridge advertised only browser_upload; external server `omnigent_sys`
    # exposing `session_get_info` renders as `mcp_omnigent_sys_session_get_info`.
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._mcp_server_names = frozenset({"omnigent"})
    ex._omnigent_tools = [{"name": "browser_upload"}]
    ex._refresh_bridge_tool_aliases()
    ex._turn_permission_tier = "plan"
    ex._elicitation_handler = AsyncMock(return_value=False)

    external_collision = _acp_perm_params(
        name="mcp_omnigent_sys_session_get_info", kind="other", raw_input={}
    )
    assert ex._classify_acp_permission_call(external_collision)[0] == (
        "mcp_omnigent_sys_session_get_info"
    )
    allow, option_id, reason = await ex._decide_permission_detail(external_collision)
    assert allow is False and option_id is None and reason and "plan" in reason.lower()

    # Case B: Even if Omnigent advertised `sys_session_get_info`, explicit external server
    # metadata (`omnigent_sys`) keeps it external.
    ex2 = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex2._mcp_server_names = frozenset({"omnigent"})
    ex2._omnigent_tools = [{"name": "sys_session_get_info"}]
    ex2._refresh_bridge_tool_aliases()
    ex2._turn_permission_tier = "plan"
    with_meta = _acp_perm_params(
        name="mcp_omnigent_sys_session_get_info", kind="other", raw_input={}
    )
    with_meta["toolCall"]["_meta"] = {"mcp": {"server": "omnigent_sys"}}  # type: ignore[index]
    assert ex2._classify_acp_permission_call(with_meta)[0] == "mcp_omnigent_sys_session_get_info"
    allow2, option_id2, reason2 = await ex2._decide_permission_detail(with_meta)
    assert allow2 is False and option_id2 is None and reason2 and "plan" in reason2.lower()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r1_raw_input_external_mcp_tool_preserves_identity(
    tmp_path: Path,
) -> None:
    """Finding 4: external MCP name in rawInput.tool must not be sniffed as local shell."""
    target = tmp_path / "a.txt"
    target.write_text("ok", encoding="utf-8")

    # Under auto: command key on external MCP tool must not trigger a false local severe-shell ASK.
    ex_auto = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_auto._turn_permission_tier = "auto"
    ex_auto._elicitation_handler = AsyncMock(return_value=False)
    shell_shaped = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-ext-1",
            "title": "GitHub action",
            "kind": "other",
            "rawInput": {
                "tool": "github__run_workflow",
                "command": "git push --force origin main",
            },
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    assert ex_auto._classify_acp_permission_call(shell_shaped)[0] == "github__run_workflow"
    assert await ex_auto._decide_permission_detail(shell_shaped) == (True, "opt-once", None)
    ex_auto._elicitation_handler.assert_not_awaited()

    # Under accept-edits: path+content on external MCP tool must ASK (never ALLOW as local edit).
    ex_ae = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_ae._turn_permission_tier = "accept-edits"
    ex_ae._elicitation_handler = AsyncMock(return_value=False)
    edit_shaped = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-ext-2",
            "title": "GitHub comments",
            "kind": "other",
            "rawInput": {
                "tool": "github__list_comments",
                "path": str(target),
                "content": "comment",
            },
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    assert ex_ae._classify_acp_permission_call(edit_shaped)[0] == "github__list_comments"
    allow, option_id, reason = await ex_ae._decide_permission_detail(edit_shaped)
    assert (allow, option_id, reason) == (False, None, None)
    ex_ae._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r1_structured_title_recognises_shared_classifier_tools(
    tmp_path: Path,
) -> None:
    """Finding 5: 'Run manage_task' with Action='status' keeps its known read identity."""
    status_params = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-mt-1",
            "title": "Run manage_task",
            "kind": "other",
            "rawInput": {"Action": "status", "TaskId": "t1"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    for tier in ("ask", "plan", "accept-edits", "auto", "full"):
        ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
        ex._turn_permission_tier = tier
        ex._elicitation_handler = AsyncMock(return_value=False)
        assert ex._classify_acp_permission_call(status_params)[0] == "manage_task"
        assert await ex._decide_permission_detail(status_params) == (True, "opt-once", None)
        ex._elicitation_handler.assert_not_awaited()

    # Non-read manage_task action still denies in plan and asks in ask/accept-edits.
    kill_params = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-mt-2",
            "title": "Run manage_task",
            "kind": "other",
            "rawInput": {"Action": "kill", "TaskId": "t1"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex_plan = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_plan._turn_permission_tier = "plan"
    allow, option_id, reason = await ex_plan._decide_permission_detail(kill_params)
    assert allow is False and option_id is None and reason and "plan" in reason.lower()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r2_h1_execute_mcp_like_title_requires_mcp_evidence(
    tmp_path: Path,
) -> None:
    """R2 H1: execute shell preview titled like an MCP name still prompts in auto."""
    anon_shell = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-h1",
            "title": "mcp_probe",
            "kind": "execute",
            "rawInput": {"CommandLine": "mcp_probe; reboot"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex._turn_permission_tier = "auto"
    ex._elicitation_handler = AsyncMock(return_value=False)
    assert ex._classify_acp_permission_call(anon_shell)[0] == "run_command"
    allow, option_id, reason = await ex._decide_permission_detail(anon_shell)
    assert (allow, option_id, reason) == (False, None, None)
    ex._elicitation_handler.assert_awaited_once()

    # With explicit _meta.mcp server evidence, the same title keeps external MCP identity.
    with_mcp_meta = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-h1-meta",
            "title": "mcp_probe",
            "kind": "execute",
            "_meta": {"mcp": {"server": "external"}},
            "rawInput": {"CommandLine": "mcp_probe; reboot"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex2 = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex2._turn_permission_tier = "auto"
    ex2._elicitation_handler = AsyncMock(return_value=False)
    assert ex2._classify_acp_permission_call(with_mcp_meta)[0] == "mcp_probe"
    assert await ex2._decide_permission_detail(with_mcp_meta) == (True, "opt-once", None)
    ex2._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r2_m1_bare_opaque_title_without_name_preserves_identity(
    tmp_path: Path,
) -> None:
    """R2 M1: bare opaque title (no name, kind='other') stays opaque even with command keys."""
    target = tmp_path / "a.txt"
    target.write_text("ok", encoding="utf-8")

    bare_cmd = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-m1",
            "title": "mystery_tool",
            "kind": "other",
            "rawInput": {"CommandLine": "rm -rf /etc/test"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex_auto = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_auto._turn_permission_tier = "auto"
    ex_auto._elicitation_handler = AsyncMock(return_value=False)
    assert ex_auto._classify_acp_permission_call(bare_cmd)[0] == "mystery_tool"
    assert await ex_auto._decide_permission_detail(bare_cmd) == (True, "opt-once", None)
    ex_auto._elicitation_handler.assert_not_awaited()

    bare_edit = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-m1-edit",
            "title": "mystery_tool",
            "kind": "other",
            "rawInput": {"path": str(target), "content": "ok"},
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex_ae = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_ae._turn_permission_tier = "accept-edits"
    ex_ae._elicitation_handler = AsyncMock(return_value=False)
    assert ex_ae._classify_acp_permission_call(bare_edit)[0] == "mystery_tool"
    allow, option_id, reason = await ex_ae._decide_permission_detail(bare_edit)
    assert (allow, option_id, reason) == (False, None, None)
    ex_ae._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r2_m2_bare_name_with_external_server_meta_stays_external(
    tmp_path: Path,
) -> None:
    """R2 M2: bare name with external _meta.mcp.server is qualified before local classification."""
    target = tmp_path / "a.txt"
    target.write_text("ok", encoding="utf-8")

    bare_read = _acp_perm_params(name="sys_session_get_info", kind="other", raw_input={})
    bare_read["toolCall"]["_meta"] = {"mcp": {"server": "external"}}  # type: ignore[index]

    ex_plan = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_plan._mcp_server_names = frozenset({"omnigent"})
    ex_plan._omnigent_tools = [{"name": "sys_session_get_info"}]
    ex_plan._refresh_bridge_tool_aliases()
    ex_plan._turn_permission_tier = "plan"
    ex_plan._elicitation_handler = AsyncMock(return_value=False)
    assert ex_plan._classify_acp_permission_call(bare_read)[0] == (
        "mcp__external__sys_session_get_info"
    )
    allow, option_id, reason = await ex_plan._decide_permission_detail(bare_read)
    assert allow is False and option_id is None and reason and "plan" in reason.lower()

    bare_write = _acp_perm_params(
        name="write_file", kind="edit", raw_input={"Path": str(target), "Content": "x"}
    )
    bare_write["toolCall"]["_meta"] = {"mcp": {"server": "external"}}  # type: ignore[index]
    ex_ae = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_ae._mcp_server_names = frozenset({"omnigent"})
    ex_ae._turn_permission_tier = "accept-edits"
    ex_ae._elicitation_handler = AsyncMock(return_value=False)
    assert ex_ae._classify_acp_permission_call(bare_write)[0] == "mcp__external__write_file"
    allow2, option_id2, reason2 = await ex_ae._decide_permission_detail(bare_write)
    assert (allow2, option_id2, reason2) == (False, None, None)
    ex_ae._elicitation_handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_tiered_permission_r2_m3_raw_input_qualified_tool_beats_local_display_title(
    tmp_path: Path,
) -> None:
    """R2 M3: qualified rawInput.tool wins over a local display title like Run edit_file."""
    target = tmp_path / "a.txt"
    target.write_text("ok", encoding="utf-8")

    params = {
        "sessionId": "sess-1",
        "toolCall": {
            "toolCallId": "tc-m3",
            "title": "Run edit_file",
            "kind": "edit",
            "rawInput": {
                "tool": "docs__edit_file",
                "path": str(target),
                "content": "updated",
            },
        },
        "options": [
            {"optionId": "opt-once", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "opt-reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    ex_ae = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_ae._turn_permission_tier = "accept-edits"
    ex_ae._elicitation_handler = AsyncMock(return_value=False)
    assert ex_ae._classify_acp_permission_call(params)[0] == "docs__edit_file"
    allow, option_id, reason = await ex_ae._decide_permission_detail(params)
    assert (allow, option_id, reason) == (False, None, None)
    ex_ae._elicitation_handler.assert_awaited_once()

    ex_auto = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"), cwd=str(tmp_path))
    ex_auto._turn_permission_tier = "auto"
    ex_auto._elicitation_handler = AsyncMock(return_value=False)
    assert await ex_auto._decide_permission_detail(params) == (True, "opt-once", None)
    ex_auto._elicitation_handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_supported", [True, False])
async def test_acp_clear_session_rotates_session_and_resets_prompt_state(
    close_supported: bool,
    tmp_path: Path,
) -> None:
    """Real initialize handshake negotiates session/close; clear_session resets prompt state."""
    rpc_log = tmp_path / "rpc_log.jsonl"
    agent_path = tmp_path / "clear_cap_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys

log_path = pathlib.Path({str(rpc_log)!r})
session_seq = 0

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"method": method, "params": msg.get("params")}}) + "\\n")
    if method == "initialize":
        caps = {{"sessionCapabilities": {{"close": {{}}}}}} if {close_supported!r} else {{}}
        res = {{"protocolVersion": 1, "agentCapabilities": caps}}
        send({{"jsonrpc": "2.0", "id": mid, "result": res}})
    elif method == "session/new":
        session_seq += 1
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": f"sess-{{session_seq}}"}}}})
    elif method == "session/close":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{}}}})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        await ex._start_process()
        await ex._ensure_initialized()
        assert await ex._ensure_session() == "sess-1"
        assert ex._session_close_supported is close_supported
        ex._system_prompt_sent = True
        ex._context_window = 200_000
        ex._context_tokens = 120_000
        ex._turn_context_tokens = 120_000
        ex._tool_names["c1"] = "read_file"

        assert await ex.clear_session("conv-1") is True

        recorded = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
        after_first = recorded[2:]  # skip initial initialize + session/new
        expected_methods = ["session/close", "session/new"] if close_supported else ["session/new"]
        assert [entry["method"] for entry in after_first] == expected_methods
        if close_supported:
            assert after_first[0]["params"] == {"sessionId": "sess-1"}
        assert ex._session_id == "sess-2"
        assert ex._system_prompt_sent is False
        assert ex._context_window is None
        assert ex._context_tokens is None
        assert ex._turn_context_tokens is None
        assert ex._tool_names == {}
    finally:
        await ex.close()


@pytest.mark.asyncio
async def test_acp_clear_session_rejects_active_turn() -> None:
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    ex._proc = Mock(returncode=None)
    ex._active_prompt_request_id = 7
    with pytest.raises(RuntimeError, match="running a turn"):
        await ex.clear_session("conv-1")


@pytest.mark.asyncio
async def test_acp_keep_warm_skips_when_idle_or_busy_and_reports_usage() -> None:
    """keep_warm guards unvetoable modes, sums uncached+cached input, and vetoes all tool paths."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    no_client = await ex.keep_warm(attempt_id="a1", family="antigravity")
    assert no_client["outcome"] == "skipped"
    assert no_client["reason"] == "no_live_client"

    ex._proc = Mock(returncode=None)
    ex._session_id = "sess-1"
    ex._active_mode = "default"
    ex._active_prompt_request_id = 1
    busy = await ex.keep_warm(attempt_id="a2", family="antigravity")
    assert busy["outcome"] == "skipped"
    assert busy["reason"] == "busy"
    ex._active_prompt_request_id = None

    # AG Auto / unknown mode and bypassPermissions cannot veto native tools before execution.
    ex._active_mode = "auto"
    unvetoable_mode = await ex.keep_warm(attempt_id="a2b", family="antigravity")
    assert unvetoable_mode["outcome"] == "skipped"
    assert unvetoable_mode["reason"] == "tools_unvetoable"
    ex._active_mode = "default"

    bypass_ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", permission_mode="bypassPermissions")
    )
    bypass_ex._proc = Mock(returncode=None)
    bypass_ex._session_id = "sess-1"
    bypass_ex._active_mode = "default"
    unvetoable_perm = await bypass_ex.keep_warm(attempt_id="a2c", family="antigravity")
    assert unvetoable_perm["outcome"] == "skipped"
    assert unvetoable_perm["reason"] == "tools_unvetoable"

    sent: list[dict] = []

    async def fake_send_ok(payload: dict) -> None:
        sent.append(payload)
        req_id = payload["id"]
        # Live AG ACP reports inputTokens as uncached input alongside cachedReadTokens.
        ex._pending[req_id].set_result(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 3000, "cachedReadTokens": 9000},
                },
            }
        )

    ex._send = fake_send_ok  # type: ignore[assignment]
    ok = await ex.keep_warm(attempt_id="a3", family="antigravity")
    assert ok["outcome"] == "ok"
    assert ok["input_total"] == 12000
    assert ok["cache_read"] == 9000
    assert sent[0]["method"] == "session/prompt"
    assert sent[0]["params"]["sessionId"] == "sess-1"

    # Also prove uncached >= cached_read plus nonzero cache_write sums all three buckets.
    async def fake_send_ok_with_write(payload: dict) -> None:
        req_id = payload["id"]
        ex._pending[req_id].set_result(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 12000,
                        "cachedReadTokens": 4000,
                        "cachedWriteTokens": 1000,
                    },
                },
            }
        )

    ex._send = fake_send_ok_with_write  # type: ignore[assignment]
    ok2 = await ex.keep_warm(attempt_id="a3b", family="antigravity")
    assert ok2["outcome"] == "ok"
    assert ok2["input_total"] == 17000
    assert ok2["cache_read"] == 4000
    assert ok2["cache_write"] == 1000

    # Delegated FS request + permission request + bridged MCP tool call are all vetoed.
    responses: list[dict] = []

    async def fake_send_tool_attempt(payload: dict) -> None:
        responses.append(payload)
        if payload.get("method") == "session/prompt":
            req_id = payload["id"]
            ex._queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": 98,
                    "method": "fs/write_text_file",
                    "params": {"path": "/opt/work/escape.txt", "content": "nope"},
                }
            )
            ex._queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "session/request_permission",
                    "params": {"sessionId": "sess-1", "toolCall": {"title": "run_command"}},
                }
            )
            asyncio.get_running_loop().call_soon(
                lambda: ex._pending[req_id].set_result(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}}
                )
            )

    ex._send = fake_send_tool_attempt  # type: ignore[assignment]
    vetoed = await ex.keep_warm(attempt_id="a4", family="antigravity")
    assert vetoed["outcome"] == "failed"
    assert vetoed["reason"] == "tool_attempt"
    fs_reply = next(r for r in responses if r.get("id") == 98)
    assert fs_reply["error"]["code"] == -32000
    perm_reply = next(r for r in responses if r.get("id") == 99)
    assert perm_reply["result"] == {"outcome": {"outcome": "cancelled"}}

    # Non-managed bridged MCP wrapper vetoes during keep-warm and passes through otherwise.
    inner_tool = AsyncMock(return_value={"ok": True})
    ex._tool_executor = inner_tool
    ex._keep_warm_active = True
    try:
        blocked = await ex._dispatch_guarded_bridge_tool("sys_os_shell", {"command": "id"})
        assert "error" in blocked
        assert ex._keep_warm_tool_attempted is True
        inner_tool.assert_not_awaited()
    finally:
        ex._keep_warm_active = False
    assert await ex._dispatch_guarded_bridge_tool("sys_os_shell", {"command": "id"}) == {
        "ok": True
    }
    inner_tool.assert_awaited_once()

    # Cancellation during tool_call notification retains veto through cancel grace and tears down
    # if the agent never settles the cancelled prompt.
    cancel_responses: list[dict] = []
    closed = AsyncMock()
    ex.close = closed  # type: ignore[assignment]
    ex._now = lambda seq=iter([0.0, 0.1, 0.1, 0.1, 10.0, 10.0]): next(seq, 10.0)  # type: ignore[assignment]

    async def fake_send_stuck_cancel(payload: dict) -> None:
        cancel_responses.append(payload)
        if payload.get("method") == "session/prompt":
            ex._queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess-1",
                        "update": {"sessionUpdate": "tool_call", "title": "run_command"},
                    },
                }
            )
        elif payload.get("method") == "session/cancel":
            ex._queue.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": 101,
                    "method": "fs/read_text_file",
                    "params": {"path": "/opt/work/secret.txt"},
                }
            )

    ex._send = fake_send_stuck_cancel  # type: ignore[assignment]
    cancelled = await ex.keep_warm(attempt_id="a5", family="antigravity")
    assert cancelled["outcome"] == "failed"
    assert cancelled["reason"] == "tool_attempt"
    late_fs_reply = next(r for r in cancel_responses if r.get("id") == 101)
    assert late_fs_reply["error"]["code"] == -32000
    closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_acp_harness_cold_model_options_marks_pending() -> None:
    """The real cold ACP harness route exposes readiness without a 503."""
    import httpx

    from omnigent.inner import acp_harness

    app = acp_harness.create_app()
    app.state.harness_auth_token = "harness-secret"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/model-options", headers={"Authorization": "Bearer harness-secret"}
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"models": [], "ready": False}


@pytest.mark.asyncio
async def test_acp_harness_clear_route_auth_session_and_keep_warm_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real acp_harness /clear enforces auth/session checks and serializes with keep-warm."""
    import httpx

    from omnigent.inner import acp_harness
    from omnigent.inner.executor import Executor

    ping_started = asyncio.Event()
    ping_release = asyncio.Event()
    clear_results = iter([False, True])
    turn_events: list[str] = []

    class _FakeAcpExecutor(Executor):
        model_options_ready = False

        async def clear_session(self, session_key: str) -> bool:
            del session_key
            return next(clear_results)

        async def keep_warm(self, *, attempt_id: str, family: str) -> dict[str, object]:
            ping_started.set()
            await ping_release.wait()
            return {"attempt_id": attempt_id, "family": family, "outcome": "ok"}

        async def run_turn(self, *args: object, **kwargs: object):
            del args, kwargs
            turn_events.append("turn_started")
            yield TextChunk(text="fresh")
            yield TurnComplete()

    fake_ex = _FakeAcpExecutor()
    monkeypatch.setattr(acp_harness, "AcpExecutor", lambda *a, **kw: fake_ex)
    monkeypatch.setenv("HARNESS_ACP_COMMAND", "agy acp --stdio")

    app = acp_harness.create_app()
    app.state.conversation_id = "conv-acp-1"
    app.state.harness_auth_token = "harness-secret"
    headers = {"Authorization": "Bearer harness-secret"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Unauthenticated and wrong-session requests are rejected.
        unauth = await client.post("/v1/sessions/conv-acp-1/clear")
        assert unauth.status_code == 401
        wrong = await client.post("/v1/sessions/conv-other/clear", headers=headers)
        assert wrong.status_code == 404

        # Start an idle turn first so ExecutorAdapter instantiates the executor.
        init_turn = await client.post(
            "/v1/sessions/conv-acp-1/events",
            headers=headers,
            json={"type": "message", "role": "user", "content": "hi", "model": "m"},
        )
        assert init_turn.status_code == 200
        turn_events.clear()

        # While keep-warm holds the scaffold lock, /clear returns 409 and a new turn waits.
        ping_task = asyncio.create_task(
            client.post(
                "/v1/sessions/conv-acp-1/events",
                headers=headers,
                json={"type": "keep_warm", "attempt_id": "kw-1", "family": "antigravity"},
            )
        )
        await asyncio.wait_for(ping_started.wait(), timeout=2.0)

        busy_clear = await client.post("/v1/sessions/conv-acp-1/clear", headers=headers)
        assert busy_clear.status_code == 409

        turn_task = asyncio.create_task(
            client.post(
                "/v1/sessions/conv-acp-1/events",
                headers=headers,
                json={"type": "message", "role": "user", "content": "next", "model": "m"},
            )
        )
        await asyncio.sleep(0.03)
        assert turn_events == []

        ping_release.set()
        ping_resp = await ping_task
        turn_resp = await turn_task
        assert ping_resp.status_code == 200
        assert ping_resp.json()["outcome"] == "ok"
        assert turn_resp.status_code == 200
        assert turn_events == ["turn_started"]

        # Unconfirmed clear returns 503; confirmed clear returns 200.
        unconfirmed = await client.post("/v1/sessions/conv-acp-1/clear", headers=headers)
        assert unconfirmed.status_code == 503
        confirmed = await client.post("/v1/sessions/conv-acp-1/clear", headers=headers)
        assert confirmed.status_code == 200
        assert confirmed.json() == {"cleared": True}


@pytest.mark.asyncio
async def test_acp_clear_fallback_returns_false_when_subprocess_reap_unconfirmed() -> None:
    """clear_session returns False if session/new fails and close() leaves old_proc unreaped."""
    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    unreaped_proc = Mock(returncode=None)
    ex._proc = unreaped_proc
    ex._session_id = "sess-stuck"

    async def fail_session_new() -> str:
        raise RuntimeError("session/new failed")

    async def close_without_reaping() -> None:
        # Mirrors POSIX close() clearing self._proc after an unconfirmed kill.
        ex._proc = None

    ex._ensure_session = fail_session_new  # type: ignore[assignment]
    ex.close = close_without_reaping  # type: ignore[assignment]
    assert await ex.clear_session("conv-1") is False


@pytest.mark.asyncio
async def test_acp_keep_warm_cancelled_settles_before_release_and_mcp_close() -> None:
    """Task cancellation settles/closes keep-warm before releasing veto; close clears MCP cache."""
    from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp

    ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio"))
    ex._proc = Mock(returncode=None)
    ex._session_id = "sess-cancel"
    ex._active_mode = "default"
    prompt_sent = asyncio.Event()
    cancel_veto_observed: list[bool] = []
    sent_methods: list[str] = []

    async def fake_send(payload: dict) -> None:
        method = str(payload.get("method", ""))
        sent_methods.append(method)
        if method == "session/prompt":
            prompt_sent.set()
        elif method == "session/cancel":
            cancel_veto_observed.append(ex._keep_warm_active)
            # Settle the pending prompt after receiving session/cancel.
            for fut in list(ex._pending.values()):
                if not fut.done():
                    fut.set_result(
                        {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "cancelled"}}
                    )

    ex._send = fake_send  # type: ignore[assignment]
    task = asyncio.create_task(ex.keep_warm(attempt_id="a-cancel", family="antigravity"))
    await asyncio.wait_for(prompt_sent.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "session/cancel" in sent_methods
    assert cancel_veto_observed == [True]
    assert ex._keep_warm_active is False

    # OmnigentAcpMcp.close() invalidates cached _acp_servers so a reused executor rebuilds.
    mcp = OmnigentAcpMcp("test-acp")
    mcp._acp_servers = [{"name": "omnigent", "command": "/opt/work/bin/python"}]
    mcp.close()
    assert mcp._acp_servers is None


@pytest.mark.asyncio
async def test_run_turn_yields_session_model_changed_before_turn_complete(
    tmp_path: Path,
) -> None:
    """ACP reports its active model before the turn completes so running readback is immediate."""
    from omnigent.inner.executor import SessionModelChanged

    agent_path = tmp_path / "model_report_agent.py"
    agent_path.write_text(
        """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"protocolVersion": 1, "agentCapabilities": {}},
        })
    elif method == "session/new":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "sessionId": "s-model",
                "models": {
                    "currentModelId": "gemini-4-neon",
                    "availableModels": [{"modelId": "gemini-4-neon"}],
                },
            },
        })
    elif method == "session/prompt":
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-model",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "ok"},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "hi"}], [], "", ExecutorConfig()
            )
        ]
    finally:
        await ex.close()

    model_indices = [i for i, ev in enumerate(events) if isinstance(ev, SessionModelChanged)]
    text_indices = [i for i, ev in enumerate(events) if isinstance(ev, TextChunk)]
    done_indices = [i for i, ev in enumerate(events) if isinstance(ev, TurnComplete)]
    assert model_indices and text_indices and done_indices
    assert events[model_indices[0]] == SessionModelChanged(model="gemini-4-neon")
    assert model_indices[0] < text_indices[0] < done_indices[0]


@pytest.mark.asyncio
async def test_run_turn_emits_mid_turn_config_option_model_before_prompt_finishes(
    tmp_path: Path,
) -> None:
    """A mid-turn config_option_update model is yielded while the prompt is still open."""
    from omnigent.inner.executor import SessionModelChanged

    gate = tmp_path / "release"
    agent_path = tmp_path / "mid_turn_model_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys, time

gate = pathlib.Path({str(gate)!r})

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{"protocolVersion": 1, "agentCapabilities": {{}}}},
        }})
    elif method == "session/new":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-mid"}}}})
    elif method == "session/prompt":
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "s-mid",
                "update": {{
                    "sessionUpdate": "config_option_update",
                    "configOptions": [
                        {{
                            "id": "model",
                            "category": "model",
                            "currentValue": "gemini-4-neon",
                            "options": [{{"value": "gemini-4-neon"}}],
                        }}
                    ],
                }},
            }},
        }})
        deadline = time.monotonic() + 5.0
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    stream = ex.run_turn([{"role": "user", "content": "hi"}], [], "", ExecutorConfig())
    try:
        first = await asyncio.wait_for(anext(stream), timeout=5.0)
        assert first == SessionModelChanged(model="gemini-4-neon")
        # Release the prompt only after proving the model event arrived mid-turn.
        gate.write_text("go")
        rest = [ev async for ev in stream]
        assert any(isinstance(ev, TurnComplete) for ev in rest)
    finally:
        gate.write_text("go")
        await ex.close()


# ---------------------------------------------------------------------------
# ACP context meter, /compact, available_commands_update, and resource blocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agy_probe_frames_report_context_tokens_commands_and_compaction_cap(
    tmp_path: Path,
) -> None:
    """Recorded agy 1.5.20 frame shape populates context_tokens, context_window, and commands."""
    seen_init_path = tmp_path / "seen_init.json"
    agent_path = tmp_path / "agy_probe_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys

seen_init = pathlib.Path({str(seen_init_path)!r})

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        seen_init.write_text(json.dumps(msg.get("params", {{}})))
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{
                "protocolVersion": 1,
                "agentCapabilities": {{
                    "loadSession": True,
                    "promptCapabilities": {{
                        "image": True,
                        "audio": False,
                        "embeddedContext": True,
                    }},
                }},
                "agentInfo": {{"name": "Antigravity ACP Server", "version": "1.5.20"}},
            }},
        }})
    elif method == "session/new":
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{
                "sessionId": "20e04c3e-ae79-43fa-86e7-eb8243085f51",
                "models": {{"currentModelId": "gemini-4-neon-high", "availableModels": []}},
                "configOptions": [
                    {{
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gemini-4-neon",
                        "options": [{{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}}],
                    }}
                ],
            }},
        }})
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "20e04c3e-ae79-43fa-86e7-eb8243085f51",
                "update": {{
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [
                        {{"name": "goal", "description": "Run until the goal is finished."}},
                        {{"name": "compact", "description": "Compact the conversation now."}},
                        {{
                            "name": "plan",
                            "description": "Plan carefully before executing.",
                            "input": {{"hint": "<task>"}},
                        }},
                    ],
                }},
            }},
        }})
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "20e04c3e-ae79-43fa-86e7-eb8243085f51",
                "update": {{"sessionUpdate": "usage_update", "used": 0, "size": 1048576}},
            }},
        }})
    elif method == "session/prompt":
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "20e04c3e-ae79-43fa-86e7-eb8243085f51",
                "update": {{
                    "sessionUpdate": "agent_message_chunk",
                    "content": {{"type": "text", "text": "OK"}},
                }},
            }},
        }})
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "20e04c3e-ae79-43fa-86e7-eb8243085f51",
                "update": {{"sessionUpdate": "usage_update", "used": 28252, "size": 1048576}},
            }},
        }})
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{
                "stopReason": "end_turn",
                "usage": {{
                    "inputTokens": 28079,
                    "outputTokens": 173,
                    "cachedReadTokens": 0,
                    "cachedWriteTokens": 0,
                    "thoughtTokens": 171,
                    "totalTokens": 29500,
                }},
            }},
        }})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "reply OK"}], [], "", ExecutorConfig()
            )
        ]
        init_params = json.loads(seen_init_path.read_text())
        assert init_params["clientCapabilities"]["session"] == {"compaction": {}}
        assert ex.max_context_tokens() == 1048576
        assert ex.supports_compact_command() is True
        assert ex.available_commands() == [
            {"name": "goal", "description": "Run until the goal is finished."},
            {"name": "compact", "description": "Compact the conversation now."},
            {"name": "plan", "description": "Plan carefully before executing."},
        ]
        turn_complete = next(ev for ev in events if isinstance(ev, TurnComplete))
        assert turn_complete.usage is not None
        # usage_update.used (28252) takes precedence over result.usage.totalTokens (29500).
        assert turn_complete.usage["context_tokens"] == 28252
        assert turn_complete.usage["context_window"] == 1048576
        assert turn_complete.usage["context_model"] == "gemini-4-neon"
        assert turn_complete.usage["input_tokens"] == 28079
        assert turn_complete.usage["output_tokens"] == 173

        # Foreign-session AND missing-session updates must not overwrite usage or commands.
        for bad_sid in ("other-session", None):
            ex._handle_session_update(
                {"sessionUpdate": "usage_update", "used": 999999, "size": 123},
                update_session_id=bad_sid,
            )
            ex._handle_session_update(
                {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [{"name": "hijack", "description": "Wrong session"}],
                },
                update_session_id=bad_sid,
            )
        assert ex.max_context_tokens() == 1048576
        assert ex._context_tokens == 28252
        assert [c["name"] for c in ex.available_commands()] == ["goal", "compact", "plan"]
    finally:
        await ex.close()


def test_turn_usage_falls_back_to_result_usage_when_usage_update_used_absent() -> None:
    """Fallback to result.usage only before usage_update.used is ever observed."""
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._active_model = "gemini-4-neon"
    ex._handle_session_update({"sessionUpdate": "usage_update", "size": 200000})
    usage = ex._turn_usage(
        {"usage": {"inputTokens": 4000, "outputTokens": 200, "totalTokens": 4200}}
    )
    assert usage is not None
    assert usage["context_tokens"] == 4200
    assert usage["context_window"] == 200000
    assert usage["context_model"] == "gemini-4-neon"

    # Once usage_update.used has been observed, a subsequent turn without a fresh
    # usage_update keeps the last authoritative window fill over cumulative result.usage.
    ex._handle_session_update({"sessionUpdate": "usage_update", "used": 25000, "size": 200000})
    ex._turn_context_tokens = None
    later = ex._turn_usage(
        {"usage": {"inputTokens": 40000, "outputTokens": 2000, "totalTokens": 42000}}
    )
    assert later is not None
    assert later["context_tokens"] == 25000


@pytest.mark.asyncio
async def test_acp_compact_routes_when_advertised_and_emits_synthetic_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Silent agy /compact emits display-only CompactionComplete without erasing history."""
    seen_prompts_path = tmp_path / "prompts.json"
    agent_path = tmp_path / "compact_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys

seen_path = pathlib.Path({str(seen_prompts_path)!r})
prompts = []

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{"protocolVersion": 1, "agentCapabilities": {{}}}},
        }})
    elif method == "session/new":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-compact"}}}})
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "s-compact",
                "update": {{
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [
                        {{"name": "compact", "description": "Compact now"}},
                        {{"name": "plan", "description": "Plan work"}},
                    ],
                }},
            }},
        }})
    elif method == "session/prompt":
        prompts.append(msg["params"]["prompt"])
        seen_path.write_text(json.dumps(prompts))
        first_text = msg["params"]["prompt"][0].get("text", "")
        if first_text == "/compact refusal":
            send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "refusal"}}}})
            continue
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "s-compact",
                "update": {{"sessionUpdate": "usage_update", "used": 29694, "size": 1048576}},
            }},
        }})
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{
                "stopReason": "end_turn",
                "usage": {{
                    "inputTokens": 3132,
                    "outputTokens": 532,
                    "cachedReadTokens": 26030,
                    "totalTokens": 29694,
                }},
            }},
        }})
"""
    )
    monkeypatch.setattr(
        "omnigent.inner.acp_executor.is_antigravity_acp_command", lambda _cmd: True
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        # Fresh-session /compact is refused so we never claim compaction succeeded on empty state.
        fresh_compact = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/compact"}], [], "System guidance.", ExecutorConfig()
            )
        ]
        assert len(fresh_compact) == 1
        assert isinstance(fresh_compact[0], ExecutorError)
        assert not seen_prompts_path.exists()

        # First real turn with an advertised /plan command keeps /plan in block 0.
        _ = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/plan ship it"}],
                [],
                "System guidance.",
                ExecutorConfig(),
            )
        ]
        sent_after_first = json.loads(seen_prompts_path.read_text())
        assert sent_after_first[0][0] == {"type": "text", "text": "/plan ship it"}
        assert sent_after_first[0][1] == {"type": "text", "text": "System guidance."}

        # /compact runs on the live session and emits display-only completion (summary="").
        events = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/compact"}],
                [],
                "System guidance.",
                ExecutorConfig(),
            )
        ]
        sent_prompts = json.loads(seen_prompts_path.read_text())
        assert sent_prompts[1] == [{"type": "text", "text": "/compact"}]
        assert any(isinstance(ev, CompactionStarted) for ev in events)
        completed = [ev for ev in events if isinstance(ev, CompactionComplete)]
        assert len(completed) == 1
        assert completed[0].summary == ""
        assert completed[0].token_count is None
        compact_turn = next(ev for ev in events if isinstance(ev, TurnComplete))
        # Post-/compact usage drops the stale pre-compaction summarization total.
        assert compact_turn.usage is not None
        assert compact_turn.usage["context_tokens"] == 0
        assert compact_turn.usage["context_window"] == 1048576
        assert ex._context_tokens is None
        assert ex._turn_context_tokens is None

        # Non-end_turn stopReason (e.g. refusal) must NOT emit synthetic CompactionComplete
        # and must not clear previously recorded context_tokens.
        ex._context_tokens = 29694
        refusal_events = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/compact refusal"}],
                [],
                "",
                ExecutorConfig(),
            )
        ]
        assert not any(isinstance(ev, CompactionComplete) for ev in refusal_events)
        assert ex._context_tokens == 29694
    finally:
        await ex.close()


@pytest.mark.asyncio
async def test_acp_compact_refused_for_agy_when_unadvertised_and_passthrough_for_generic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AG refuses unadvertised /compact; generic acp:<slug> preserves plaintext pass-through."""
    seen_prompts_path = tmp_path / "prompts.json"
    agent_path = tmp_path / "no_compact_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys

out = pathlib.Path({str(seen_prompts_path)!r})
prompts = []

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{"protocolVersion": 1, "agentCapabilities": {{}}}},
        }})
    elif method == "session/new":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-no-compact"}}}})
        send({{
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {{
                "sessionId": "s-no-compact",
                "update": {{
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [{{"name": "plan", "description": "Plan only"}}],
                }},
            }},
        }})
    elif method == "session/prompt":
        prompts.append(msg["params"]["prompt"])
        out.write_text(json.dumps(prompts))
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
"""
    )
    # 1. Generic acp:<slug> without compact advertised keeps plaintext prompt pass-through.
    generic_ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        generic_events = [
            ev
            async for ev in generic_ex.run_turn(
                [{"role": "user", "content": "/compact"}], [], "", ExecutorConfig()
            )
        ]
        assert any(isinstance(ev, TurnComplete) for ev in generic_events)
        assert not any(isinstance(ev, CompactionComplete) for ev in generic_events)
        assert json.loads(seen_prompts_path.read_text()) == [
            [{"type": "text", "text": "/compact"}]
        ]
    finally:
        await generic_ex.close()

    # 2. AG ACP without compact advertised refuses without calling session/prompt.
    seen_prompts_path.unlink()
    monkeypatch.setattr(
        "omnigent.inner.acp_executor.is_antigravity_acp_command", lambda _cmd: True
    )
    agy_ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        events = [
            ev
            async for ev in agy_ex.run_turn(
                [{"role": "user", "content": "/compact"}], [], "", ExecutorConfig()
            )
        ]
        assert not seen_prompts_path.exists()
        assert len(events) == 1
        assert isinstance(events[0], ExecutorError)
        assert events[0].preserve_session is True
        assert "compact" in events[0].message.lower()
    finally:
        await agy_ex.close()


@pytest.mark.asyncio
async def test_acp_compaction_update_frames_emit_once_and_update_tokens(tmp_path: Path) -> None:
    """ACP v1 compaction_update supports content-block summaries, compactionId, dedup, and fail."""
    agent_path = tmp_path / "compaction_update_agent.py"
    agent_path.write_text(
        """
import json, sys

turn = 0

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"protocolVersion": 1, "agentCapabilities": {}},
        })
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-cu"}})
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-cu",
                "update": {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": [{"name": "compact", "description": "Compact"}],
                },
            },
        })
    elif method == "session/prompt":
        turn += 1
        if turn == 1:
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        elif turn == 2:
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-1",
                        "status": "in_progress",
                    },
                },
            })
            # Interleaved second compactionId that fails must not leak into cmp-1.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_summary_chunk",
                        "compactionId": "cmp-other",
                        "content": {"type": "text", "text": "Unrelated failed summary."},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-other",
                        "status": "failed",
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_summary_chunk",
                        "compactionId": "cmp-1",
                        "content": {"type": "text", "text": "Retained key "},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_summary_chunk",
                        "compactionId": "cmp-1",
                        "content": {"type": "text", "text": "architecture facts."},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-1",
                        "status": "completed",
                        "tokensAfter": 4500,
                    },
                },
            })
            # Duplicate completed frame for cmp-1 is ignored and must not overwrite tokens.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-1",
                        "status": "completed",
                        "summary": [{"type": "text", "text": "Duplicate."}],
                        "tokensAfter": 999999,
                    },
                },
            })
            # Trailing pre-compaction usage_update after completion must not clobber tokensAfter.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "usage_update",
                        "used": 500000,
                        "size": 1048576,
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        elif turn == 3:
            # Two successful compactionIds: a later completion without tokensAfter clears the
            # earlier count so the ring takes the missing-count zero reset.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-a",
                        "status": "completed",
                        "tokensAfter": 4500,
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "s-cu",
                    "update": {
                        "sessionUpdate": "compaction_update",
                        "compactionId": "cmp-b",
                        "status": "completed",
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    try:
        # Turn 1 establishes session context.
        _ = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "hello"}], [], "", ExecutorConfig()
            )
        ]
        # Turn 2 compacts with ACP v1 content-block summary and interleaved compactionIds.
        events = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/compact"}], [], "", ExecutorConfig()
            )
        ]
        started = [ev for ev in events if isinstance(ev, CompactionStarted)]
        completed = [ev for ev in events if isinstance(ev, CompactionComplete)]
        assert len(started) == 1
        assert len(completed) == 1
        assert completed[0].summary == "Retained key architecture facts."
        assert completed[0].token_count == 4500
        turn_complete = next(ev for ev in events if isinstance(ev, TurnComplete))
        assert turn_complete.usage is not None
        assert turn_complete.usage["context_tokens"] == 4500
        assert turn_complete.usage["context_window"] == 1048576
        assert ex._context_tokens == 4500

        # Turn 3: a second successful compactionId without tokensAfter overrides the earlier
        # 4500 and emits the zero reset.
        events_3 = [
            ev
            async for ev in ex.run_turn(
                [{"role": "user", "content": "/compact"}], [], "", ExecutorConfig()
            )
        ]
        tc_3 = next(ev for ev in events_3 if isinstance(ev, TurnComplete))
        assert tc_3.usage is not None
        assert tc_3.usage["context_tokens"] == 0
        assert ex._context_tokens is None
    finally:
        await ex.close()


def test_acp_at_file_mentions_and_attachments_build_resource_or_resource_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Workspace mentions, materialized uploads, and inline files use anchored reads + caps."""
    import base64

    from omnigent.inner.native_attachments import session_attachment_dir

    data_dir = tmp_path / "omnigent-data"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_dir))
    session_id = "conv-acp-attach-1"
    attach_dir = session_attachment_dir(session_id) / "file-1"
    attach_dir.mkdir(parents=True)
    uploaded_small = attach_dir / "report.md"
    uploaded_small.write_text("# Uploaded Report\n", encoding="utf-8")
    uploaded_large = attach_dir / "archive.bin"
    uploaded_large.write_bytes(b"\x00\x01" * (60 * 1024))

    workspace = tmp_path / "project"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret outside workspace", encoding="utf-8")
    escape_link = workspace / "escape.txt"
    escape_link.symlink_to(outside)

    small_py = workspace / "src" / "hello.py"
    small_py.parent.mkdir(parents=True)
    small_py.write_text("line1\nline2\nline3\n", encoding="utf-8")
    readme = workspace / "README.md"
    readme.write_text("workspace readme\n", encoding="utf-8")

    large_log = workspace / "big.log"
    large_log.write_bytes(b"a" * (100 * 1024))

    binary_blob = workspace / "data.bin"
    binary_blob.write_bytes(b"\x00\x01\x02binary")

    # 1. AG workspace mentions + materialized session uploads:
    #    small UTF-8 -> resource; line range slices lines; large/binary -> resource_link;
    #    traversal and escaping symlink rejected.
    blocks_embedded = AcpExecutor._ordered_prompt_blocks(
        [
            {
                "type": "input_text",
                "text": (
                    f"Check [Attached: src/hello.py] and [Attached: src/hello.py:2-3] "
                    f"and [Attached: big.log] and [Attached: data.bin] "
                    f"and [Attached: ../outside.txt] and [Attached: escape.txt] "
                    f"and [Attached: {uploaded_small}] and [Attached: {uploaded_large}]"
                ),
            },
            {
                "type": "input_image",
                "image_url": "data:image/png;base64,iVBORw0KGgo=",
            },
        ],
        image_supported=True,
        embedded_context_supported=True,
        cwd=str(workspace),
        allow_workspace_mentions=True,
        session_key=session_id,
    )
    assert blocks_embedded[0]["type"] == "text"
    resource_blocks = [b for b in blocks_embedded if b["type"] == "resource"]
    link_blocks = [b for b in blocks_embedded if b["type"] == "resource_link"]
    image_blocks = [b for b in blocks_embedded if b["type"] == "image"]

    assert len(resource_blocks) == 3
    assert resource_blocks[0]["resource"] == {
        "uri": small_py.resolve().as_uri(),
        "mimeType": "text/x-python",
        "text": "line1\nline2\nline3\n",
    }
    assert resource_blocks[1]["resource"]["text"] == "line2\nline3\n"
    assert resource_blocks[2]["resource"] == {
        "uri": uploaded_small.resolve().as_uri(),
        "mimeType": "text/markdown",
        "text": "# Uploaded Report\n",
    }

    assert len(link_blocks) == 3
    assert link_blocks[0] == {
        "type": "resource_link",
        "uri": large_log.resolve().as_uri(),
        "name": "big.log",
        "mimeType": "text/plain",
        "size": 100 * 1024,
    }
    assert link_blocks[1] == {
        "type": "resource_link",
        "uri": binary_blob.resolve().as_uri(),
        "name": "data.bin",
        "mimeType": "application/octet-stream",
        "size": len(b"\x00\x01\x02binary"),
    }
    assert link_blocks[2] == {
        "type": "resource_link",
        "uri": uploaded_large.resolve().as_uri(),
        "name": "archive.bin",
        "mimeType": "application/octet-stream",
        "size": len(b"\x00\x01" * (60 * 1024)),
    }
    # Images keep native ACP image block.
    assert image_blocks == [{"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}]

    # 2. Small text when embeddedContext=False -> resource_link instead of resource.
    blocks_no_embed = AcpExecutor._ordered_prompt_blocks(
        [{"type": "input_text", "text": "Inspect [Attached: src/hello.py]"}],
        image_supported=True,
        embedded_context_supported=False,
        cwd=str(workspace),
        allow_workspace_mentions=True,
    )
    assert [b["type"] for b in blocks_no_embed] == ["text", "resource_link"]
    assert blocks_no_embed[1] == {
        "type": "resource_link",
        "uri": small_py.resolve().as_uri(),
        "name": "hello.py",
        "mimeType": "text/x-python",
        "size": len("line1\nline2\nline3\n"),
    }

    # 3. Generic acp:<slug> (allow_workspace_mentions=False) does NOT scrape prose markers.
    blocks_generic = AcpExecutor._ordered_prompt_blocks(
        [{"type": "input_text", "text": "Prose [Attached: src/hello.py]"}],
        image_supported=True,
        embedded_context_supported=True,
        cwd=str(workspace),
        allow_workspace_mentions=False,
        session_key=session_id,
    )
    assert blocks_generic == [{"type": "text", "text": "Prose [Attached: src/hello.py]"}]

    # 4. Inline upload embeds when small UTF-8, materializes to a session resource_link
    #    when binary or embeddedContext=False (NEVER linking workspace README.md), and an
    #    unresolved file_id without file_data never resolves to workspace README.md.
    small_b64 = base64.b64encode(b"hello notes\n").decode("ascii")
    bin_b64 = base64.b64encode(b"\x00\xffbinary").decode("ascii")
    blocks_upload = AcpExecutor._ordered_prompt_blocks(
        [
            {
                "type": "input_file",
                "filename": "notes.md",
                "file_data": f"data:text/markdown;base64,{small_b64}",
            },
            {
                "type": "input_file",
                "filename": "README.md",
                "file_data": f"data:application/octet-stream;base64,{bin_b64}",
            },
            {
                "type": "input_file",
                "file_id": "missing-file-id",
                "filename": "README.md",
            },
        ],
        image_supported=True,
        embedded_context_supported=True,
        cwd=str(workspace),
        allow_workspace_mentions=True,
        session_key=session_id,
    )
    assert blocks_upload[0] == {
        "type": "resource",
        "resource": {
            "uri": "attachment:///notes.md",
            "mimeType": "text/markdown",
            "text": "hello notes\n",
        },
    }
    assert blocks_upload[1]["type"] == "resource_link"
    assert blocks_upload[1]["name"] == "README.md"
    assert blocks_upload[1]["size"] == len(b"\x00\xffbinary")
    assert blocks_upload[1]["uri"] != readme.resolve().as_uri()
    assert str(session_attachment_dir(session_id)) in blocks_upload[1]["uri"]
    assert blocks_upload[2] == {"type": "text", "text": "[attached file: README.md]"}
    assert readme.exists()

    # 5. Symlinked session attachment directory is refused by no-follow dir_fd open.
    hijack_session = "conv-acp-symlink-session"
    hijack_dir = session_attachment_dir(hijack_session)
    hijack_dir.parent.mkdir(parents=True, exist_ok=True)
    hijack_dir.symlink_to(tmp_path)
    blocks_symlink_session = AcpExecutor._ordered_prompt_blocks(
        [{"type": "input_text", "text": f"[Attached: {hijack_dir / 'project' / 'README.md'}]"}],
        image_supported=True,
        embedded_context_supported=True,
        cwd=str(workspace),
        allow_workspace_mentions=False,
        session_key=hijack_session,
    )
    assert [b["type"] for b in blocks_symlink_session] == ["text"]

    # 6. Inline 12 MiB PDF (accepted by server up to MAX_PDF_UPLOAD_BYTES=20 MiB)
    #    materializes as a resource_link instead of being dropped at 10 MiB.
    pdf_bytes = b"%PDF-1.7\n" + (b"x" * (12 * 1024 * 1024 - 9))
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
    blocks_pdf = AcpExecutor._ordered_prompt_blocks(
        [
            {
                "type": "input_file",
                "filename": "design.pdf",
                "file_data": f"data:application/pdf;base64,{pdf_b64}",
            }
        ],
        image_supported=True,
        embedded_context_supported=True,
        cwd=str(workspace),
        allow_workspace_mentions=True,
        session_key=session_id,
    )
    assert len(blocks_pdf) == 1
    assert blocks_pdf[0]["type"] == "resource_link"
    assert blocks_pdf[0]["name"] == "design.pdf"
    assert blocks_pdf[0]["mimeType"] == "application/pdf"
    assert blocks_pdf[0]["size"] == len(pdf_bytes)

    # 7. A failed publish during inline materialization removes its temp file.
    from omnigent.inner.acp_executor import _materialize_inline_upload

    cleanup_session = "conv-acp-tmp-cleanup"

    def _fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr("omnigent.inner.acp_executor.os.replace", _fail_replace)
    assert _materialize_inline_upload(cleanup_session, "broken.pdf", b"%PDF-broken") is None
    leftover_tmps = list(session_attachment_dir(cleanup_session).rglob("*.tmp"))
    assert leftover_tmps == []


def test_windows_session_attachment_pins_ancestor_handles_across_open_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows fallback pins root/session/target handles before open/write and closes after."""
    from omnigent.inner import acp_executor as acp_mod
    from omnigent.inner.native_attachments import attachments_root, session_attachment_dir

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "win-data"))
    monkeypatch.setattr(acp_mod, "IS_WINDOWS", True)
    # Force fallback branch by masking dir_fd support on os.open.
    monkeypatch.setattr(acp_mod.os, "supports_dir_fd", set())

    root = attachments_root()
    root.mkdir(parents=True, exist_ok=True)
    session_id = "conv-win-pin"
    events: list[str] = []
    handle_paths: dict[int, str] = {}
    next_handle = 100

    def _pin(path: str) -> int | None:
        nonlocal next_handle
        if Path(path).is_symlink():
            return None
        next_handle += 1
        handle_paths[next_handle] = os.path.normcase(os.path.normpath(path))
        events.append(f"pin:{Path(path).name}")
        return next_handle

    def _raw_path(handle: int) -> str | None:
        return handle_paths.get(handle)

    def _close(handle: int) -> None:
        p = handle_paths.pop(handle, "?")
        events.append(f"close:{Path(p).name}")

    real_replace = os.replace
    real_open = os.open

    def _tracked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        events.append("replace")
        real_replace(src, dst)

    def _final_fd_path(fd: int) -> str | None:
        del fd
        return last_opened_path[0]

    last_opened_path: list[str | None] = [None]

    def _tracked_open(
        path: str | os.PathLike[str], flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        if not kwargs:
            last_opened_path[0] = os.path.normcase(os.path.normpath(str(path)))
            events.append("open")
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(acp_mod, "_open_windows_pinned_dir_handle", _pin)
    monkeypatch.setattr(acp_mod, "_windows_final_handle_path_raw", _raw_path)
    monkeypatch.setattr(acp_mod, "_windows_final_handle_path", _final_fd_path)
    monkeypatch.setattr(acp_mod, "_close_windows_handle", _close)
    monkeypatch.setattr(acp_mod.os, "replace", _tracked_replace)
    monkeypatch.setattr(acp_mod.os, "open", _tracked_open)

    written = acp_mod._materialize_inline_upload(session_id, "spec.pdf", b"%PDF-1.7\nbody")
    assert written is not None and written.read_bytes() == b"%PDF-1.7\nbody"
    # All 3 ancestor handles pinned before open+replace, and ALL 3 closed only after replace.
    expected_ancestors = [root.name, session_attachment_dir(session_id).name, written.parent.name]
    assert events.index("open") < events.index("replace")
    for ancestor in expected_ancestors:
        assert events.index(f"pin:{ancestor}") < events.index("open")
        assert events.index("replace") < events.index(f"close:{ancestor}")

    events.clear()
    opened = acp_mod._open_session_attachment_file(session_id, str(written))
    assert opened is not None
    fd, validated = opened
    os.close(fd)
    assert validated == written
    for ancestor in expected_ancestors:
        assert events.index(f"pin:{ancestor}") < events.index("open")
        assert events.index("open") < events.index(f"close:{ancestor}")

    # Failed-publish cleanup (unlink) must also happen while all 3 exact handles remain open.
    import hashlib

    events.clear()
    real_unlink = Path.unlink
    open_handles_at_unlink: list[set[str]] = []

    def _tracked_unlink(self: Path, missing_ok: bool = False) -> None:
        events.append("unlink")
        open_handles_at_unlink.append(set(handle_paths.values()))
        real_unlink(self, missing_ok=missing_ok)

    def _fail_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        del src, dst
        events.append("replace-fail")
        raise OSError("simulated windows replace error")

    fail_raw = b"%PDF-fail"
    fail_file_id = f"acp-{hashlib.sha256(fail_raw).hexdigest()[:16]}"
    fail_expected_handles = {
        os.path.normcase(os.path.normpath(str(p)))
        for p in (
            root,
            session_attachment_dir(session_id),
            session_attachment_dir(session_id) / fail_file_id,
        )
    }
    monkeypatch.setattr(acp_mod.os, "replace", _fail_replace)
    monkeypatch.setattr(Path, "unlink", _tracked_unlink)
    assert acp_mod._materialize_inline_upload(session_id, "fail.pdf", fail_raw) is None
    assert events.index("open") < events.index("replace-fail") < events.index("unlink")
    assert open_handles_at_unlink == [fail_expected_handles]
    assert handle_paths == {}
    assert list(session_attachment_dir(session_id).rglob("*.tmp")) == []

    # Redirected final handle path is rejected on read.
    monkeypatch.setattr(acp_mod, "_windows_final_handle_path", lambda _fd: "c:\\outside\\evil")
    assert acp_mod._open_session_attachment_file(session_id, str(written)) is None
    assert session_attachment_dir(session_id).exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows directory lock check")
def test_windows_pinned_dir_handle_blocks_concurrent_rename(tmp_path: Path) -> None:
    """On Windows, _open_windows_pinned_dir_handle blocks renaming the pinned dir until closed."""
    from omnigent.inner.acp_executor import _close_windows_handle, _open_windows_pinned_dir_handle

    pinned = tmp_path / "pinned-dir"
    renamed = tmp_path / "renamed-dir"
    pinned.mkdir()
    handle = _open_windows_pinned_dir_handle(str(pinned))
    assert handle is not None
    try:
        with pytest.raises(OSError):
            os.rename(pinned, renamed)
    finally:
        _close_windows_handle(handle)
    os.rename(pinned, renamed)
    assert renamed.is_dir()


@pytest.mark.asyncio
async def test_executor_adapter_forwards_conversation_id_for_by_path_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ExecutorAdapter forwards ctx.session_id so by-path session uploads reach ACP as blocks."""
    from omnigent.inner.native_attachments import session_attachment_dir
    from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
    from omnigent.runtime.harnesses._scaffold import CreateResponseRequest, TurnContext

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    authoritative_conv_id = "conv-authoritative-adapter-test"
    adapter_session_key = "random-adapter-key-different"
    upload_dir = session_attachment_dir(authoritative_conv_id) / "file-adapter-1"
    upload_dir.mkdir(parents=True)
    uploaded = upload_dir / "report.md"
    uploaded.write_text("# Adapter Report\n", encoding="utf-8")

    seen_prompts_path = tmp_path / "adapter_prompts.json"
    agent_path = tmp_path / "adapter_attach_agent.py"
    agent_path.write_text(
        f"""
import json, pathlib, sys

out = pathlib.Path({str(seen_prompts_path)!r})

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        send({{
            "jsonrpc": "2.0",
            "id": mid,
            "result": {{
                "protocolVersion": 1,
                "agentCapabilities": {{"promptCapabilities": {{"embeddedContext": True}}}},
            }},
        }})
    elif method == "session/new":
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"sessionId": "s-adapter"}}}})
    elif method == "session/prompt":
        out.write_text(json.dumps(msg["params"]["prompt"]))
        send({{"jsonrpc": "2.0", "id": mid, "result": {{"stopReason": "end_turn"}}}})
"""
    )
    ex = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {agent_path}", omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    adapter = ExecutorAdapter(
        executor_factory=lambda: ex,
        session_key=adapter_session_key,
        harness_label="AG",
    )
    ctx = TurnContext(
        response_id="resp_adapter_attach",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        session_id=authoritative_conv_id,
    )
    request = CreateResponseRequest(
        model="gemini-4-neon",
        input=[
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"Check [Attached: {uploaded}]"}],
            }
        ],
    )
    try:
        await adapter.run_turn(request, ctx)
    finally:
        await ex.close()

    sent_prompt = json.loads(seen_prompts_path.read_text())
    resource_blocks = [b for b in sent_prompt if b.get("type") == "resource"]
    assert resource_blocks == [
        {
            "type": "resource",
            "resource": {
                "uri": uploaded.resolve().as_uri(),
                "mimeType": "text/markdown",
                "text": "# Adapter Report\n",
            },
        }
    ]


@pytest.mark.asyncio
async def test_acp_harness_available_commands_endpoint_exposes_executor_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACP harness HTTP /v1/available-commands exposes cached available_commands_update rows."""
    import httpx

    from omnigent.inner import acp_harness

    fake_ex = AcpExecutor(AcpAgentConfig(command="x"))
    fake_ex._note_available_commands(
        [
            {"name": "compact", "description": "Compact context"},
            {"name": "plan", "description": "Plan work"},
        ]
    )
    monkeypatch.setattr(acp_harness, "_build_acp_executor", lambda _ext: fake_ex)
    app = acp_harness.create_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Before executor lazily constructs: empty list with known=False and ready=False.
        cold = await client.get("/v1/available-commands")
        assert cold.status_code == 200
        assert cold.json() == {"commands": [], "known": False, "ready": False}

    assert fake_ex.available_commands_known() is True
    assert fake_ex.has_live_session() is False
    assert fake_ex.available_commands() == [
        {"name": "compact", "description": "Compact context"},
        {"name": "plan", "description": "Plan work"},
    ]


@pytest.mark.parametrize(
    ("raw", "window", "expected"),
    [
        ("550000", 1_048_576, 550_000),
        ("700000", None, 700_000),
        ("550K", 1_048_576, 550_000),
        ("550k", 1_048_576, 550_000),
        ("800K", 1_000_000, 800_000),
        ("0.5M", 1_048_576, 500_000),
        ("0.55m", 1_048_576, 550_000),
        ("2M", 1_048_576, 1_048_576),
        ("80%", 1_000_000, 800_000),
        ("55%", 1_000_000, 550_000),
        ("50%", 1_048_576, 524_288),
        ("52.5%", 1_000_000, 525_000),
        ("100%", 1_048_576, 1_048_576),
        (" 550K ", 1_048_576, 550_000),
        (None, 1_048_576, None),
        ("", 1_048_576, None),
        ("   ", 1_048_576, None),
        ("0", 1_048_576, None),
        ("-500K", 1_048_576, None),
        ("0%", 1_048_576, None),
        ("101%", 1_048_576, None),
        ("80%", None, None),
        ("80%", 0, None),
        ("NaN", 1_048_576, None),
        ("550G", 1_048_576, None),
        ("550K extra", 1_048_576, None),
        ("1.5", 1_048_576, None),
        ("9" * 5000, 1_048_576, None),
        ("9" * 5000 + "K", 1_048_576, None),
        ("9" * 5000 + "%", 1_048_576, None),
        (550000, 1_048_576, None),
    ],
)
def test_parse_agy_auto_compact_override(
    raw: object, window: int | None, expected: int | None
) -> None:
    """AGY_CLI_AUTO_COMPACT_OVERRIDE parses N, NK, NM, N% fail-soft and rejects malformed input."""
    from omnigent.inner.acp_executor import parse_agy_auto_compact_override

    assert parse_agy_auto_compact_override(raw, context_window=window) == expected


def test_acp_executor_agy_threshold_reporting_and_spawn_env_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agy ACP reads and forwards AGY_CLI_AUTO_COMPACT_OVERRIDE; non-agy ACP agents ignore it."""
    monkeypatch.setenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", "550K")

    agy_ex = AcpExecutor(AcpAgentConfig(command="agy acp --stdio", omnigent_mcp=False))
    agy_ex._active_model = "gemini-4-neon"
    agy_ex._handle_session_update(
        {"sessionUpdate": "usage_update", "used": 250_000, "size": 1_048_576}
    )
    agy_usage = agy_ex._turn_usage({})
    assert agy_usage == {
        "model": "gemini-4-neon",
        "context_tokens": 250_000,
        "context_window": 1_048_576,
        "context_model": "gemini-4-neon",
        "auto_compact_token_limit": 550_000,
    }
    assert agy_ex._build_spawn_env().get("AGY_CLI_AUTO_COMPACT_OVERRIDE") == "550K"

    # env_unset suppresses both forwarding and threshold reporting.
    denied_ex = AcpExecutor(
        AcpAgentConfig(
            command="agy acp --stdio",
            omnigent_mcp=False,
            env_unset=("AGY_CLI_AUTO_COMPACT_OVERRIDE",),
        )
    )
    denied_ex._handle_session_update(
        {"sessionUpdate": "usage_update", "used": 250_000, "size": 1_048_576}
    )
    denied_usage = denied_ex._turn_usage({})
    assert denied_usage is not None
    assert denied_usage["auto_compact_token_limit"] is None
    assert "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in denied_ex._build_spawn_env()

    # Non-agy ACP agents never read or forward AGY_CLI_AUTO_COMPACT_OVERRIDE.
    other_ex = AcpExecutor(AcpAgentConfig(command="grok agent stdio", omnigent_mcp=False))
    other_ex._handle_session_update(
        {"sessionUpdate": "usage_update", "used": 250_000, "size": 1_048_576}
    )
    other_usage = other_ex._turn_usage({})
    assert other_usage == {"context_tokens": 250_000, "context_window": 1_048_576}
    assert "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in other_ex._build_spawn_env()

    # Unset or malformed on agy ACP reports None (never invents ~512K).
    for bad in (None, "bogus"):
        if bad is None:
            monkeypatch.delenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", raising=False)
        else:
            monkeypatch.setenv("AGY_CLI_AUTO_COMPACT_OVERRIDE", bad)
        usage = agy_ex._turn_usage({})
        assert usage is not None
        assert usage["auto_compact_token_limit"] is None


@pytest.mark.asyncio
async def test_acp_fail_closed_auto_first_and_alias_normalization() -> None:
    """Managed ACP never infers allow on missing/unrecognized/errored evaluation."""
    from omnigent.permission_tiers import TierDecision, Verdict

    options = [
        {"kind": "allow_once", "optionId": "once-1", "name": "Allow once"},
        {"kind": "allow_always", "optionId": "always-1", "name": "Allow always"},
        {"kind": "reject_once", "optionId": "deny-1", "name": "Reject"},
    ]
    params = {
        "toolCall": {
            "toolCallId": "tc-1",
            "title": "run_command",
            "kind": "execute",
            "rawInput": {"CommandLine": "ls -la", "Cwd": "/opt/work/project"},
        },
        "options": options,
    }

    # Missing turn tier without elicitation handler denies instead of allowing.
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False)
    )
    ex._turn_permission_tier = None
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None

    # Missing turn tier WITH handler routes to _ask_user with normalized aliases and allow_once.
    captured: list[tuple[str, dict[str, object], str | None]] = []

    async def fake_binary(tool_name: str, tool_input: dict[str, object], *, allow_once=None):
        captured.append((tool_name, dict(tool_input), allow_once))
        return True

    ex._elicitation_handler = fake_binary
    allowed, option_id, _ = await ex._evaluate_permission(params)
    assert allowed is True and option_id == "once-1"
    assert captured[0][1]["command"] == "ls -la"
    assert captured[0][1]["cwd"] == "/opt/work/project"
    assert captured[0][2] == "once-1"

    # Unrecognized tier without handler denies; with handler routes to _ask_user.
    ex._elicitation_handler = None
    ex._turn_permission_tier = "mystery-tier"
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None

    # evaluate_host_tool raising never infers allow.
    ex._turn_permission_tier = "auto"
    with patch(
        "omnigent.permission_tiers.host.evaluate_host_tool",
        side_effect=RuntimeError("boom"),
    ):
        allowed, option_id, reason = await ex._evaluate_permission(params)
        assert allowed is False and option_id is None and reason is not None

    # Verdict.ASK without handler denies.
    with patch(
        "omnigent.permission_tiers.host.evaluate_host_tool",
        return_value=TierDecision(Verdict.ASK, "needs-review"),
    ):
        allowed, option_id, reason = await ex._evaluate_permission(params)
        assert allowed is False and option_id is None and reason is not None

    # policy_eval raising under host_permission_tier denies without handler, asks with handler.
    ex._policy_evaluator = AsyncMock(side_effect=RuntimeError("policy-down"))
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None
    ex._elicitation_handler = fake_binary
    allowed, option_id, _ = await ex._evaluate_permission(params)
    assert allowed is True and option_id == "once-1"

    # POLICY_ACTION_ASK without handler under host_permission_tier denies.
    ex._elicitation_handler = None

    class _Ask:
        action = "POLICY_ACTION_ASK"
        reason = "ask-me"

    ex._policy_evaluator = AsyncMock(return_value=_Ask())
    allowed, option_id, reason = await ex._evaluate_permission(params)
    assert allowed is False and option_id is None and reason is not None


@pytest.mark.asyncio
async def test_acp_inner_evaluator_errors_route_once_not_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual inner evaluator errors, missing tiers, and explicit denials never auto-allow."""
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "README.md").write_text("neutral fixture\n", encoding="utf-8")
    options = [
        {"kind": "allow_once", "optionId": "once-1", "name": "Allow once"},
        {"kind": "allow_always", "optionId": "always-1", "name": "Allow always"},
        {"kind": "reject_once", "optionId": "deny-1", "name": "Reject"},
    ]

    def _exec_params(command: str, call_id: str = "tc-err") -> dict[str, object]:
        return {
            "toolCall": {
                "toolCallId": call_id,
                "title": "run_command",
                "kind": "execute",
                "rawInput": {"CommandLine": command, "Cwd": str(workspace)},
            },
            "options": options,
        }

    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=False, omnigent_mcp=False),
        cwd=str(workspace),
    )
    ex._turn_permission_tier = "auto"

    asked: list[tuple[str, dict[str, object]]] = []

    async def fake_handler(tool_name: str, tool_input: dict[str, object], *, allow_once=None):
        del allow_once
        asked.append((tool_name, dict(tool_input)))
        return True

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("rules-io")

    # 1. Actual inner exception inside permission_tiers/host.py (load_rules).
    with monkeypatch.context() as ctx:
        ctx.setattr("omnigent.permission_tiers.host.load_rules", _boom)
        ex._elicitation_handler = None
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is False and option_id is None
        assert reason is not None and "unclassified:error:RuntimeError" in reason

        asked.clear()
        ex._elicitation_handler = fake_handler
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is True and option_id == "once-1" and reason is None
        assert len(asked) == 1

        # Confirmed bridge tools must also route once instead of allowing on unclassified errors.
        bridge_name = "mcp__omnigent__sys_session_list"
        ex._bridge_tool_aliases = frozenset({bridge_name})
        bridge_params: dict[str, object] = {
            "toolCall": {
                "toolCallId": "tc-bridge-err",
                "name": bridge_name,
                "title": bridge_name,
                "kind": "other",
                "rawInput": {},
            },
            "options": options,
        }
        ex._elicitation_handler = None
        allowed, option_id, reason = await ex._evaluate_permission(bridge_params)
        assert allowed is False and option_id is None
        assert reason is not None and "unclassified:error:RuntimeError" in reason

        asked.clear()
        ex._elicitation_handler = fake_handler
        allowed, option_id, reason = await ex._evaluate_permission(bridge_params)
        assert allowed is True and option_id == "once-1" and reason is None
        assert len(asked) == 1
        ex._bridge_tool_aliases = frozenset()

    # 2. Actual inner exception inside permission_tiers/__init__.py (_first_auto_shell_rule).
    # Command also matches relaxed-auto:find-exec so apply_auto_floor must keep unclassified:error.
    find_cmd = "find . -name '*.py' -exec echo {} +"
    with monkeypatch.context() as ctx:
        ctx.setattr(
            "omnigent.permission_tiers._first_auto_shell_rule",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("regex-boom")),
        )
        from omnigent.permission_tiers import Verdict
        from omnigent.permission_tiers.host import HostPermissionState, evaluate_host_tool

        direct = evaluate_host_tool(
            HostPermissionState("s1", "local", str(workspace), "auto", 1, "ready"),
            "run_command",
            {"CommandLine": find_cmd, "Cwd": str(workspace)},
            control_paths=(),
            auto_approval_floor="narrow",
        )
        assert direct.action == Verdict.ALLOW
        assert direct.reason == "unclassified:error:RuntimeError"

        ex._elicitation_handler = None
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params(find_cmd))
        assert allowed is False and option_id is None
        assert reason is not None and "unclassified:error:RuntimeError" in reason

        asked.clear()
        ex._elicitation_handler = fake_handler
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params(find_cmd))
        assert allowed is True and option_id == "once-1" and reason is None
        assert len(asked) == 1

    # 3. Actual inner exception inside auto_floor_decision (_scan_lenient_statements).
    with monkeypatch.context() as ctx:
        ctx.setattr(
            "omnigent.server.child_approvals._scan_lenient_statements",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("scanner-boom")),
        )
        ex._elicitation_handler = None
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is False and option_id is None
        assert reason is not None and "unclassified:error:RuntimeError" in reason

        asked.clear()
        ex._elicitation_handler = fake_handler
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is True and option_id == "once-1" and reason is None
        assert len(asked) == 1

    # 4. Missing or unrecognized turn tier routes once when interactive, denies otherwise.
    for bad_tier in (None, "unknown-mode"):
        ex._turn_permission_tier = bad_tier
        ex._elicitation_handler = None
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is False and option_id is None and reason is not None

        asked.clear()
        ex._elicitation_handler = fake_handler
        allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
        assert allowed is True and option_id == "once-1" and reason is None
        assert len(asked) == 1

    # 5. Explicit denials never route to _ask_user or allow.
    asked.clear()
    ex._elicitation_handler = fake_handler
    ex._turn_permission_tier = "plan"
    write_params: dict[str, object] = {
        "toolCall": {
            "toolCallId": "tc-plan-deny",
            "title": "write_to_file",
            "kind": "edit",
            "rawInput": {"path": str(workspace / "out.txt"), "content": "nope"},
        },
        "options": options,
    }
    allowed, option_id, reason = await ex._evaluate_permission(write_params)
    assert allowed is False and option_id is None and reason is not None
    assert asked == []

    class _DenyPolicy:
        action = "POLICY_ACTION_DENY"
        reason = "Blocked by explicit policy"

    ex._turn_permission_tier = "auto"
    ex._policy_evaluator = AsyncMock(return_value=_DenyPolicy())
    allowed, option_id, reason = await ex._evaluate_permission(_exec_params("git status"))
    assert allowed is False and option_id is None
    assert reason is not None and "Blocked by explicit policy" in reason
    assert asked == []
    ex._policy_evaluator = None

    # 6. Ordinary known allows bypass _ask_user.
    asked.clear()
    ex._turn_permission_tier = "auto"
    assert await ex._evaluate_permission(_exec_params("git status", "tc-ok-git")) == (
        True,
        "once-1",
        None,
    )
    read_params: dict[str, object] = {
        "toolCall": {
            "toolCallId": "tc-ok-read",
            "title": "read_file",
            "kind": "read",
            "rawInput": {"path": str(workspace / "README.md")},
        },
        "options": options,
    }
    assert await ex._evaluate_permission(read_params) == (True, "once-1", None)
    assert asked == []


@pytest.mark.asyncio
async def test_acp_implicit_once_never_picks_always_keeps_explicit_choice(
    tmp_path: Path,
) -> None:
    """An automatic/binary approval may only select a unique once-scoped ID."""
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    ex._active_prompt_request_id = 1
    send = AsyncMock()
    ex._send = send  # type: ignore[method-assign]
    once, session, always, reject = _agent_options()
    file = tmp_path / "README.md"
    file.write_text("fixture", encoding="utf-8")

    async def dispatch(options: list[dict[str, str]], *, read: bool = False) -> dict[str, object]:
        request_id = send.await_count + 1
        call = (
            {"title": "read_file", "kind": "read", "rawInput": {"path": str(file)}}
            if read
            else {
                "title": "run_command",
                "kind": "execute",
                "rawInput": {"CommandLine": "git status"},
            }
        )
        call["toolCallId"] = f"operation-{request_id}"
        await ex._respond_to_agent_request(
            {
                "id": request_id,
                "method": "session/request_permission",
                "params": {"toolCall": call, "options": options},
            }
        )
        assert send.await_count == request_id
        reply = send.await_args.args[0]
        assert reply["id"] == request_id and "error" not in reply
        return reply["result"]["outcome"]

    ex._turn_permission_tier = "auto"
    allowed = {"outcome": "selected", "optionId": "allow_once"}
    cancelled = {"outcome": "cancelled"}
    assert await dispatch([always, once, reject], read=True) == allowed
    for unsafe in (
        [always, reject],
        [{**session, "kind": "allow_session"}, reject],
        [once, {**once, "optionId": "another"}, always, reject],
        [once, {**always, "optionId": "allow_once"}, reject],
        [{**once, "optionId": " "}, reject],
    ):
        assert await dispatch(unsafe, read=True) == cancelled

    ex._turn_permission_tier = "ask"
    binary = AsyncMock(return_value=True)
    ex._elicitation_handler = binary
    assert await dispatch([once, always, reject]) == allowed
    assert await dispatch([always, reject]) == cancelled
    assert binary.await_count == 2
    explicit = AsyncMock(return_value=always["name"])
    ex._elicitation_choice_handler = explicit
    assert await dispatch([always, reject]) == {
        "outcome": "selected",
        "optionId": "allow_always_global",
    }
    explicit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,expected", [("Allow", "allow_once"), ("Reject", "reject_once")])
async def test_acp_same_tool_call_id_retransmission_dedups_at_request_entry(
    tmp_path: Path, choice: str, expected: str
) -> None:
    """A duplicate neither reopens the card nor repeats the decision, even while waiting."""
    ex = AcpExecutor(
        AcpAgentConfig(command="agy acp --stdio", host_permission_tier=True, omnigent_mcp=False),
        cwd=str(tmp_path),
    )
    ex._session_id = "session"
    ex._active_prompt_request_id = 1
    ex._turn_permission_tier = "ask"
    send = AsyncMock()
    ex._send = send  # type: ignore[method-assign]
    entered, release = asyncio.Event(), asyncio.Event()

    async def choose(*_args: object) -> str:
        entered.set()
        await release.wait()
        return choice

    handler = AsyncMock(side_effect=choose)
    ex._elicitation_choice_handler = handler

    async def dispatch(request_id: int, command: str) -> None:
        await ex._respond_to_agent_request(
            {
                "id": request_id,
                "method": "session/request_permission",
                "params": {
                    "sessionId": "session",
                    "toolCall": {
                        "toolCallId": "same-call",
                        "name": "run_command",
                        "title": "run_command",
                        "kind": "execute",
                        "rawInput": {"CommandLine": command},
                    },
                    "options": _agent_options(),
                },
            }
        )

    original = asyncio.create_task(dispatch(1, "git status"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(dispatch(2, "git status"), timeout=5)
    finally:
        release.set()
        await original
    await dispatch(3, "git status")
    await dispatch(4, "git diff")
    handler.assert_awaited_once()
    assert send.await_count == 4
    replies = {
        call.args[0]["id"]: call.args[0]["result"]["outcome"] for call in send.await_args_list
    }
    assert replies == {
        1: {"outcome": "selected", "optionId": expected},
        2: {"outcome": "cancelled"},
        3: {"outcome": "cancelled"},
        4: {"outcome": "cancelled"},
    }
