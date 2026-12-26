"""Unit tests for :class:`ProxyMcpManager`.

Covers:
- ``schemas_for`` short-circuit on empty ``mcp_servers``
- ``schemas_for`` happy path: JSON-RPC response → ``McpSchemasResult``
- ``inputSchema`` normalization (None, missing-properties)
- ``schemas_for`` soft errors: HTTP 500 and RPC error body → ``failures`` dict
- ``call_tool`` happy path: text content extracted from result
- ``call_tool`` isError=True → JSON error string (not raised)
- ``call_tool`` -32000 RPC error → JSON error string (soft error, not raised)
- ``call_tool`` non-32000 RPC error → raises RuntimeError
- ``call_tool`` network failure → raises RuntimeError
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from omnigent.runner import mcp_execution_registry as mcp_execution_registry_mod
from omnigent.runner import pending_approvals
from omnigent.runner.mcp_execution_registry import (
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    McpExecutionConflict,
    McpExecutionRegistry,
    McpExecutionResult,
)
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.proxy_mcp_manager import McpDiscoveryCache, ProxyMcpManager
from omnigent.spec.types import DEFAULT_ASK_TIMEOUT, AgentSpec, MCPServerConfig
from tests._helpers.polling import poll_until_async


@pytest.mark.asyncio
async def test_cancelling_blind_credential_proxy_waits_for_card_cleanup() -> None:
    registry = McpExecutionRegistry()
    started = asyncio.Event()
    closed = asyncio.Event()
    operation_id = ""
    params = {"name": "request_secret"}

    async def wait_for_card() -> McpExecutionResult:
        started.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()
        raise AssertionError("Card wait must be cancelled")

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal operation_id
        operation_id = json.loads(request.content)["params"][MCP_OPERATION_ID_PARAM]
        await registry.execute(
            session_id="conv_test",
            operation_id=operation_id,
            step="initial",
            params=params,
            run=wait_for_card,
            require_lease=True,
        )
        raise AssertionError("Proxy must be cancelled")

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(handle)
    ) as client:
        proxy = ProxyMcpManager("conv_test", client, execution_registry=registry)
        task = asyncio.create_task(proxy.call_tool(None, "request_secret", {}))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert closed.is_set()
        with pytest.raises(McpExecutionConflict):
            await registry.execute(
                session_id="conv_test",
                operation_id=operation_id,
                step="initial",
                params=params,
                run=wait_for_card,
                require_lease=True,
            )


# ── Helpers ────────────────────────────────────────────────────────────────


@dataclass
class _Call:
    """A single captured HTTP call made through the stub transport.

    :param url: The request URL path, e.g. ``"/v1/sessions/conv_1/mcp"``.
    :param body: The parsed JSON body of the request.
    """

    url: str
    body: dict[str, Any]


class _StubTransport(httpx.AsyncBaseTransport):
    """httpx async transport backed by a list of scripted responses.

    Each call to ``handle_async_request`` pops and returns the next
    response from the queue and records the request in ``calls``.

    :param responses: Pre-scripted :class:`httpx.Response` objects, in
        the order they will be returned.
    """

    def __init__(self, responses: list[httpx.Response]) -> None:
        """Create the stub transport with a list of canned responses.

        :param responses: The responses to return in order.
        """
        self._responses = list(responses)
        self.calls: list[_Call] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Return the next scripted response and record the request.

        :param request: The outgoing request.
        :returns: The next response in the queue.
        :raises IndexError: If the queue is exhausted (test setup error).
        """
        body = json.loads(request.content)
        self.calls.append(_Call(url=str(request.url), body=body))
        return self._responses.pop(0)


def _json_resp(data: dict[str, Any], status: int = 200) -> httpx.Response:
    """Build an httpx.Response with a JSON body.

    :param data: The JSON body dict.
    :param status: The HTTP status code; defaults to 200.
    :returns: A :class:`httpx.Response` with the encoded body.
    """
    return httpx.Response(
        status_code=status,
        headers={"Content-Type": "application/json"},
        content=json.dumps(data).encode(),
    )


def _make_spec(*names: str) -> AgentSpec:
    """Build an AgentSpec with one HTTP MCPServerConfig per name.

    :param names: Server names, e.g. ``"github"``, ``"jira"``.
    :returns: :class:`AgentSpec` with ``mcp_servers`` populated.
    """
    return AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name=n, transport="http", url=f"http://mcp/{n}") for n in names
        ],
    )


def _empty_spec() -> AgentSpec:
    """Build an AgentSpec with no MCP servers.

    :returns: :class:`AgentSpec` with an empty ``mcp_servers`` list.
    """
    return AgentSpec(spec_version=1, name="test-agent")


def _make_manager(transport: _StubTransport) -> ProxyMcpManager:
    """Build a ProxyMcpManager backed by the stub transport.

    :param transport: The stub transport to use for the httpx client.
    :returns: A :class:`ProxyMcpManager` bound to session ``"conv_test"``.
    """
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    return ProxyMcpManager(session_id="conv_test", ap_client=client)


# ── schemas_for ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("message_status", [202, 503, "timeout"])
@pytest.mark.parametrize("label_failures", [0, 2, 3])
async def test_create_pending_handle_returns_before_proxy_cap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    message_status: int | str,
    label_failures: int,
) -> None:
    from omnigent.runner import subagent_work, tool_dispatch

    monkeypatch.setattr(tool_dispatch, "_SESSION_CREATE_FINALIZE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(tool_dispatch, "_INITIAL_MESSAGE_LABEL_RETRY_DELAY_S", 0.0)
    creates = 0
    label_attempts = 0
    labels: dict[str, str] = {}
    posted_input_ids: list[str] = []
    outcome_attempts_done = asyncio.Event()

    async def api(request: httpx.Request) -> httpx.Response:
        nonlocal creates, label_attempts
        if request.method == "GET":
            return httpx.Response(200, json={"id": "proxy_parent", "labels": labels})
        if request.method == "PATCH":
            patch = json.loads(request.content).get("labels", {})
            initial_message = patch.get("omnigent.initial_message")
            is_outcome = initial_message is not None and json.loads(initial_message) != {
                "status": "pending"
            }
            if is_outcome:
                label_attempts += 1
                if label_attempts <= label_failures:
                    if label_attempts == 3:
                        outcome_attempts_done.set()
                    return httpx.Response(503, text="label store unavailable")
            labels.update(patch)
            if is_outcome:
                outcome_attempts_done.set()
            return httpx.Response(200, json={})
        if request.url.path == "/v1/sessions":
            creates += 1
            return httpx.Response(201, json={"id": "proxy_child"})
        read_budget = request.extensions["timeout"]["read"]
        assert read_budget is not None and read_budget >= DEFAULT_ASK_TIMEOUT
        posted_input_ids.append(json.loads(request.content)["data"]["stable_id"])
        await asyncio.sleep(2.5)
        if message_status == "timeout":
            raise httpx.ReadTimeout("", request=request)
        assert isinstance(message_status, int)
        return httpx.Response(message_status, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(api), base_url="http://server"
    ) as api_client:

        async def gateway(request: httpx.Request) -> httpx.Response:
            try:
                result = await asyncio.wait_for(
                    tool_dispatch.execute_tool(
                        tool_name="sys_session_create",
                        arguments=json.dumps({"agent_id": "ag_x", "message": "go"}),
                        server_client=api_client,
                        conversation_id="proxy_parent",
                    ),
                    timeout=2.0,
                )
            except TimeoutError:
                return httpx.Response(
                    200,
                    json={
                        "error": {
                            "code": -32000,
                            "message": "Runner MCP execute failed.",
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "result": {
                        "content": [{"type": "text", "text": result}],
                    }
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(gateway), base_url="http://gateway"
        ) as client:
            manager = ProxyMcpManager(session_id="proxy_parent", ap_client=client)
            try:
                result = await manager.call_tool(_make_spec("omnigent"), "sys_session_create", {})
                info = json.loads(result)
                assert info["conversation_id"] == "proxy_child"
                assert info["initial_message"]["status"] == "pending"
                assert creates == 1
                await asyncio.wait_for(outcome_attempts_done.wait(), 5)
                status = json.loads(
                    await tool_dispatch.execute_tool(
                        tool_name="sys_session_get_info",
                        arguments=json.dumps({"session_id": "proxy_child"}),
                        conversation_id="proxy_parent",
                        server_client=api_client,
                    )
                )
                expected = (
                    "pending"
                    if message_status == "timeout" or label_failures == 3
                    else ("sent" if message_status == 202 else "failed")
                )
                assert status["initial_message"]["status"] == expected
                assert len(posted_input_ids) == 1
                assert posted_input_ids[0]
                assert label_attempts == min(label_failures + 1, 3)
                if label_failures == 3:
                    assert "Failed to record first-message outcome" in caplog.text
                elif message_status == "timeout":
                    assert status["initial_message"]["error"] == "delivery_unknown"
                    assert status["initial_message"]["input_id"] == posted_input_ids[0]
            finally:
                subagent_work.unregister_subagent_work_for_session("proxy_child")
                subagent_work.unregister_child_session("proxy_child")
                subagent_work._session_inboxes_ref.pop("proxy_parent", None)


@pytest.mark.asyncio
async def test_schemas_for_empty_spec_returns_empty_without_network() -> None:
    """``schemas_for`` must return empty result without HTTP call when spec has no MCP servers.

    Failure means the proxy hits the network (or crashes) on specs that
    declare no MCP servers — agents without MCP tools should never trigger
    MCP proxy requests.
    """
    transport = _StubTransport([])  # no responses queued — would raise if called
    manager = _make_manager(transport)

    result = await manager.schemas_for(_empty_spec())

    assert result == McpSchemasResult(schemas=[], tool_names=set(), failures={}), (
        "Empty spec must return empty McpSchemasResult without calling the proxy"
    )
    assert transport.calls == [], "No HTTP request should be sent when mcp_servers is empty"


@pytest.mark.asyncio
async def test_schemas_for_happy_path_parses_tools() -> None:
    """``schemas_for`` must parse a JSON-RPC tools/list response into McpSchemasResult.

    Failure means ProxyMcpManager's response parsing is broken — the harness
    would see no tools and never dispatch any MCP tool calls.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [
                    {
                        "name": "github__search",
                        "description": "Search GitHub",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    },
                    {
                        "name": "github__create_issue",
                        "description": "Create an issue",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}},
                        },
                    },
                ]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.tool_names == {"github__search", "github__create_issue"}, (
        "Both tool names must appear in tool_names set"
    )
    assert result.failures == {}, "No failures expected on a clean response"
    assert len(result.schemas) == 2, "One schema per tool must be returned"

    search_schema = next(s for s in result.schemas if s["name"] == "github__search")
    assert search_schema["type"] == "function"
    assert search_schema["description"] == "Search GitHub"
    assert search_schema["parameters"]["properties"]["query"] == {"type": "string"}, (
        "inputSchema.properties must be forwarded as parameters.properties"
    )

    # Verify the request body was well-formed JSON-RPC 2.0
    assert len(transport.calls) == 1, "Exactly one HTTP call should be made"
    call = transport.calls[0]
    assert call.body["method"] == "tools/list"
    assert call.body["jsonrpc"] == "2.0"
    assert "/v1/sessions/conv_test/mcp" in call.url


@pytest.mark.asyncio
async def test_schemas_for_normalizes_null_input_schema() -> None:
    """A tool with ``inputSchema: null`` must normalize to ``{type: object, properties: {}}``.

    Failure means tools without an inputSchema crash the LLM provider
    call with a missing-properties validation error.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [{"name": "gh__ping", "description": "Ping", "inputSchema": None}]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("gh"))

    assert result.schemas[0]["parameters"] == {"type": "object", "properties": {}}, (
        "null inputSchema must normalize to object with empty properties"
    )


@pytest.mark.asyncio
async def test_schemas_for_injects_empty_properties_when_missing() -> None:
    """An object inputSchema without ``properties`` must get ``properties: {}`` injected.

    Failure means some LLM providers reject the schema (required key missing)
    for tools that accept no parameters.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [
                    {
                        "name": "gh__noop",
                        "description": "No-op",
                        "inputSchema": {"type": "object"},
                    }
                ]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("gh"))

    params = result.schemas[0]["parameters"]
    assert params["type"] == "object"
    assert params["properties"] == {}, "Missing properties key must be injected as empty dict"


@pytest.mark.asyncio
async def test_schemas_for_http_error_returns_failure() -> None:
    """An HTTP 500 from the proxy must surface as a failure, not raise.

    Failure means an Omnigent server error crashes the harness instead of surfacing
    as a graceful tool-unavailable message to the LLM.
    """
    transport = _StubTransport([httpx.Response(status_code=500)])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == [], "No schemas on proxy error"
    assert result.tool_names == set(), "No tool names on proxy error"
    assert "proxy" in result.failures, "Error must surface in failures['proxy']"


@pytest.mark.asyncio
async def test_schemas_for_rpc_error_body_returns_failure() -> None:
    """A JSON-RPC error body from the proxy must surface as failures, not raise.

    Failure means RPC protocol errors (e.g. from an MCP pool miss) crash
    the harness instead of returning a graceful empty-tools result.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "Method not found"},
        }
    )
    transport = _StubTransport([rpc_error])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == []
    assert "proxy" in result.failures
    assert "-32601" in result.failures["proxy"], (
        "Error code must appear in the failure message for diagnostics"
    )
    assert "Method not found" in result.failures["proxy"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rpc_body", "expected_message"),
    [
        ({"jsonrpc": "2.0", "id": 1, "error": []}, "non-object RPC error"),
        ({"jsonrpc": "2.0", "id": 1, "result": []}, "non-object tools/list result"),
    ],
)
async def test_schemas_for_malformed_rpc_objects_return_failure(
    rpc_body: dict[str, Any],
    expected_message: str,
) -> None:
    """Malformed JSON-RPC objects surface as schema failures rather than empty success."""
    transport = _StubTransport([_json_resp(rpc_body)])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == []
    assert result.tool_names == set()
    assert expected_message in result.failures["proxy"]


def _registry_spec(*services: str) -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[MCPServerConfig(name=name, transport="registry") for name in services],
    )


def _gateway_spec() -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com")
        ],
    )


async def _yield_until(predicate: Callable[[], bool], *, steps: int = 200) -> None:
    """Yield to the event loop until *predicate* holds, without a wall-clock wait."""
    for _ in range(steps):
        if predicate():
            return
        await asyncio.sleep(0)
    assert predicate(), "event loop condition was not reached"


def _assert_discovery_clean(cache: McpDiscoveryCache) -> None:
    assert cache._pending == {}
    assert cache._waiters == {}
    assert cache._session_registry_slots == {}
    assert cache._session_registry_users == {}
    assert not cache._slots._waiters
    assert not cache._registry_slots._waiters


_PING_LISTING = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ping"}]}}


@pytest.mark.asyncio
async def test_schemas_for_lists_registry_services_concurrently() -> None:
    """A discovery pass costs its slowest service, not the sum of every listing."""
    in_flight = 0
    peak = 0
    both_listing = asyncio.Event()

    class _HeldListing(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == 2:
                both_listing.set()
            try:
                await asyncio.wait_for(both_listing.wait(), timeout=1.0)
            except TimeoutError:
                pass
            finally:
                in_flight -= 1
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]},
                }
            )

    async with httpx.AsyncClient(transport=_HeldListing(), base_url="http://ap-server") as client:
        result = await ProxyMcpManager(session_id="conv_test", ap_client=client).schemas_for(
            _registry_spec("jira", "tracker")
        )

    assert result.tool_names == {"jira__ping", "tracker__ping"}
    assert peak == 2


@pytest.mark.asyncio
async def test_discovery_cache_shares_successful_listings_and_retries_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapping and recent passes list a service once; a failed service is listed again."""
    clock = {"now": 0.0}
    monkeypatch.setattr("omnigent.runner.proxy_mcp_manager.monotonic", lambda: clock["now"])
    sends: list[str] = []
    tracker_up = False

    class _Registry(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            await asyncio.sleep(0)
            if request.url.path.endswith("/tracker") and not tracker_up:
                return _json_resp({}, status=503)
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache(reuse_s=60.0)
    async with httpx.AsyncClient(transport=_Registry(), base_url="http://ap-server") as client:

        async def discover() -> McpSchemasResult:
            manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
            return await manager.schemas_for(_registry_spec("jira", "tracker"))

        first, overlapping = await asyncio.gather(discover(), discover())
        assert sorted(sends) == ["/v1/mcp/jira", "/v1/mcp/tracker"]
        assert first == overlapping
        assert set(first.failures) == {"tracker"}

        tracker_up = True
        recent = await discover()
        assert sends[2:] == ["/v1/mcp/tracker"]
        assert recent.tool_names == {"jira__ping", "tracker__ping"}

        clock["now"] += 60
        await discover()
        assert sorted(sends[3:]) == ["/v1/mcp/jira", "/v1/mcp/tracker"]


@pytest.mark.asyncio
async def test_relay_registry_freshness_tracks_advertised_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A different discovery pass cannot hide a changed catalog from the relay."""
    clock = {"now": 0.0}
    monkeypatch.setattr("omnigent.runner.proxy_mcp_manager.monotonic", lambda: clock["now"])
    cache = McpDiscoveryCache(reuse_s=60.0)
    spec = _registry_spec("jira")
    calls = 0
    failing = False

    async def list_service() -> McpSchemasResult:
        nonlocal calls
        calls += 1
        return McpSchemasResult(
            schemas=[], tool_names=set(), failures={"jira": "down"} if failing else {}
        )

    from omnigent.runner.mcp_manager import compute_spec_hash

    key = ("conv_test", compute_spec_hash(list(spec.mcp_servers)), "jira")
    assert cache.relay_registry_stale("conv_test", spec)
    await cache.listing(key, list_service)
    cache.mark_relay_registry("conv_test", spec)
    assert not cache.relay_registry_stale("conv_test", spec)
    clock["now"] = 60.0
    assert cache.relay_registry_stale("conv_test", spec)
    await cache.listing(key, list_service)  # Another consumer refreshes first.
    assert cache.relay_registry_stale("conv_test", spec)
    cache.mark_relay_registry("conv_test", spec)
    assert not cache.relay_registry_stale("conv_test", spec)
    clock["now"] = 120.0
    failing = True
    await cache.listing(key, list_service)
    cache.mark_relay_registry("conv_test", spec, successful=False)
    assert cache.relay_registry_stale("conv_test", spec)
    assert calls == 3
    cache.forget("conv_test")
    assert cache.relay_registry_stale("conv_test", spec)
    assert not cache.relay_registry_stale("conv_test", AgentSpec(spec_version=1))


@pytest.mark.asyncio
async def test_relay_unversioned_success_expires_and_failure_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful unversioned discovery is reused only for the normal window."""
    clock = {"now": 0.0}
    monkeypatch.setattr("omnigent.runner.proxy_mcp_manager.monotonic", lambda: clock["now"])
    cache = McpDiscoveryCache(reuse_s=60.0)
    spec = _registry_spec("jira")
    cache.mark_relay_registry("conv_test", spec)
    assert not cache.relay_registry_stale("conv_test", spec)
    clock["now"] = 60.0
    assert cache.relay_registry_stale("conv_test", spec)
    cache.mark_relay_registry("conv_test", spec, successful=False)
    assert cache.relay_registry_stale("conv_test", spec)


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway", [False, True])
async def test_discovery_failure_is_shared_only_within_one_turn(gateway: bool) -> None:
    """A relay and per-turn discovery share a failure but the next input retries."""
    cache = McpDiscoveryCache()
    key = ("conv_test", "spec", None if gateway else "jira")
    calls = 0

    async def list_service() -> McpSchemasResult:
        nonlocal calls
        calls += 1
        return McpSchemasResult(schemas=[], tool_names=set(), failures={"jira": "down"})

    async def discover() -> McpSchemasResult:
        if gateway:
            return await cache.session_listing(key, list_service)
        return await cache.listing(key, list_service)

    with cache.turn_scope():
        assert (await discover()).failures
        assert (await discover()).failures
        assert calls == 1
    with cache.turn_scope():
        assert (await discover()).failures
        assert calls == 2
    assert (await discover()).failures
    assert calls == 3


@pytest.mark.asyncio
async def test_discovery_cache_isolates_sessions_and_specs() -> None:
    """A cache entry is shared only by the same session, MCP spec and service."""
    sends: list[str] = []

    class _Registry(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Registry(), base_url="http://ap-server") as client:

        async def discover(session_id: str, spec: AgentSpec) -> McpSchemasResult:
            return await ProxyMcpManager(session_id, client, discovery_cache=cache).schemas_for(
                spec
            )

        assert (await discover("conv_a", _registry_spec("jira"))).tool_names == {"jira__ping"}
        assert (await discover("conv_b", _registry_spec("jira"))).tool_names == {"jira__ping"}
        assert (await discover("conv_a", _registry_spec("jira"))).tool_names == {"jira__ping"}
        assert sends == ["/v1/mcp/jira", "/v1/mcp/jira"]

        changed_spec = AgentSpec(
            spec_version=1,
            name="test-agent",
            mcp_servers=[
                MCPServerConfig(
                    name="jira", transport="registry", headers={"Authorization": "Bearer other"}
                )
            ],
        )
        await discover("conv_a", changed_spec)
        assert sends == ["/v1/mcp/jira"] * 3


@pytest.mark.asyncio
async def test_discovery_cache_reuse_isolates_concurrent_sessions_and_results() -> None:
    """Concurrent, overlapping and reused requests keep sessions and result containers separate."""
    sends: list[str] = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    class _Registry(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            if len(sends) == 1:
                first_started.set()
            await release.wait()
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Registry(), base_url="http://ap-server") as client:

        async def discover(session_id: str) -> McpSchemasResult:
            return await ProxyMcpManager(session_id, client, discovery_cache=cache).schemas_for(
                _registry_spec("jira")
            )

        first = asyncio.ensure_future(discover("conv_a"))
        await asyncio.wait_for(first_started.wait(), timeout=2)
        overlapping = asyncio.ensure_future(discover("conv_a"))
        other_session = asyncio.ensure_future(discover("conv_b"))
        await poll_until_async(lambda: len(sends) == 2, timeout_s=2)
        release.set()
        first_result, overlap_result, other_result = await asyncio.gather(
            first, overlapping, other_session
        )

        assert sorted(sends) == ["/v1/mcp/jira", "/v1/mcp/jira"]
        assert first_result.tool_names == {"jira__ping"}
        assert overlap_result.tool_names == {"jira__ping"}
        assert other_result.tool_names == {"jira__ping"}
        assert first_result is not overlap_result
        assert first_result.schemas is not overlap_result.schemas
        assert first_result.tool_names is not overlap_result.tool_names
        assert first_result.failures is not overlap_result.failures
        assert first_result is not other_result

        first_reuse = await discover("conv_a")
        other_reuse = await discover("conv_b")
        assert sorted(sends) == ["/v1/mcp/jira", "/v1/mcp/jira"]
        assert first_reuse.tool_names == {"jira__ping"}
        assert other_reuse.tool_names == {"jira__ping"}
        assert first_reuse is not first_result
        assert other_reuse is not other_result

        cache.forget("conv_a")
        await discover("conv_a")
        await discover("conv_b")
        assert len(sends) == 3


@pytest.mark.asyncio
async def test_discovery_cache_cancels_gateway_waiting_for_cap_slot() -> None:
    """Cancelling a gateway discovery queued for the shared cap frees the slot cleanly."""
    sends: list[str] = []
    in_flight = 0
    started = asyncio.Event()
    release = asyncio.Event()

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight
            sends.append(request.url.path)
            in_flight += 1
            started.set()
            try:
                await release.wait()
                return _json_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "tools": [
                                {
                                    "name": "github__get_me",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    }
                )
            finally:
                in_flight -= 1

    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com")
        ],
    )
    cache = McpDiscoveryCache(max_concurrent=1)
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:

        def discover(session_id: str) -> asyncio.Task[McpSchemasResult]:
            manager = ProxyMcpManager(session_id, client, discovery_cache=cache)
            return asyncio.ensure_future(manager.schemas_for(spec))

        holder = discover("conv_a")
        await asyncio.wait_for(started.wait(), timeout=2)
        waiter = discover("conv_b")
        await poll_until_async(lambda: bool(cache._slots._waiters), timeout_s=2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        assert sends == ["/v1/sessions/conv_a/mcp"]
        assert in_flight == 1
        assert not cache._slots._waiters
        assert not holder.done()
        release.set()
        assert (await holder).tool_names == {"github__get_me"}
        next_result = await discover("conv_b")
        assert next_result.tool_names == {"github__get_me"}
        assert sends == ["/v1/sessions/conv_a/mcp", "/v1/sessions/conv_b/mcp"]
        assert in_flight == 0
        assert not cache._slots._waiters


@pytest.mark.asyncio
async def test_discovery_cache_cancels_an_abandoned_listing() -> None:
    """Cancelling the only caller stops its in-flight listing rather than leaving it running."""
    sends: list[str] = []
    started = asyncio.Event()
    second_started = asyncio.Event()
    release = asyncio.Event()
    cancelled_requests = 0

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled_requests
            sends.append(request.url.path)
            if len(sends) == 1:
                started.set()
            else:
                second_started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled_requests += 1
                raise
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:

        def discover() -> asyncio.Task[McpSchemasResult]:
            manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
            return asyncio.ensure_future(manager.schemas_for(_registry_spec("jira")))

        first = discover()
        await asyncio.wait_for(started.wait(), timeout=2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert cancelled_requests == 1

        second = discover()
        await asyncio.wait_for(second_started.wait(), timeout=2)
        release.set()
        assert (await second).tool_names == {"jira__ping"}
        assert sends == ["/v1/mcp/jira", "/v1/mcp/jira"]


@pytest.mark.asyncio
async def test_discovery_cache_cancels_a_forgotten_listing_after_last_cancel() -> None:
    """Forgetting a session then cancelling its last caller stops the old request."""
    sends: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled_requests = 0

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled_requests
            sends.append(request.url.path)
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled_requests += 1
                raise
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:
        manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
        task = asyncio.ensure_future(manager.schemas_for(_registry_spec("jira")))
        await asyncio.wait_for(started.wait(), timeout=2)
        cache.forget("conv_test")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cancelled_requests == 1
    assert sends == ["/v1/mcp/jira"]
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_cache_survives_a_cancelled_caller_and_forgets_a_session() -> None:
    """A cancelled caller leaves a shared listing running; a forgotten session lists again."""
    sends: list[str] = []
    release = asyncio.Event()

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            await release.wait()
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:

        def discover() -> asyncio.Task[McpSchemasResult]:
            manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
            return asyncio.ensure_future(manager.schemas_for(_registry_spec("jira")))

        cancelled, waiting = discover(), discover()
        while not sends:
            await asyncio.sleep(0)
        cancelled.cancel()
        release.set()
        assert (await waiting).tool_names == {"jira__ping"}
        assert cancelled.cancelled()
        await discover()
        assert sends == ["/v1/mcp/jira"]

        cache.forget("conv_test")
        release.clear()
        forgotten = discover()
        while len(sends) < 2:
            await asyncio.sleep(0)
        cache.forget("conv_test")
        release.set()
        await forgotten
        await discover()
        assert sends == ["/v1/mcp/jira"] * 3
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_cache_relists_session_gateway_but_reuses_registry() -> None:
    """The session gateway is listed on every pass; registry services share a listing."""
    github_up = False
    sends: list[str] = []

    class _Server(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            if request.url.path == "/v1/sessions/conv_test/mcp":
                tools = (
                    [{"name": "github__get_me", "inputSchema": {"type": "object"}}]
                    if github_up
                    else []
                )
                return _json_resp({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}})
            return _json_resp(_PING_LISTING)

    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            MCPServerConfig(name="jira", transport="registry"),
        ],
    )
    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Server(), base_url="http://ap-server") as client:

        async def discover() -> McpSchemasResult:
            manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
            return await manager.schemas_for(spec)

        assert (await discover()).tool_names == {"jira__ping"}
        github_up = True
        assert (await discover()).tool_names == {"github__get_me", "jira__ping"}
    assert sorted(sends) == [
        "/v1/mcp/jira",
        "/v1/sessions/conv_test/mcp",
        "/v1/sessions/conv_test/mcp",
    ]


@pytest.mark.asyncio
async def test_discovery_cache_caps_shared_active_requests_including_gateway() -> None:
    """The shared cap bounds active discovery across sessions and counts the gateway route."""
    in_flight = 0
    peak = 0

    class _Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.02)
                if request.url.path.endswith("/mcp"):
                    tool = "github__get_me"
                else:
                    tool = "ping"
                return _json_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {"tools": [{"name": tool}]},
                    }
                )
            finally:
                in_flight -= 1

    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            MCPServerConfig(name="jira", transport="registry"),
            MCPServerConfig(name="tracker", transport="registry"),
        ],
    )
    cache = McpDiscoveryCache(max_concurrent=2)
    async with httpx.AsyncClient(transport=_Slow(), base_url="http://ap-server") as client:

        async def discover(session_id: str) -> McpSchemasResult:
            manager = ProxyMcpManager(session_id, client, discovery_cache=cache)
            return await manager.schemas_for(spec)

        results = await asyncio.gather(discover("conv_a"), discover("conv_b"))

    assert peak == 2
    assert all(
        result.tool_names == {"github__get_me", "jira__ping", "tracker__ping"}
        for result in results
    )


@pytest.mark.asyncio
async def test_default_discovery_cap_bounds_high_service_multi_session_burst() -> None:
    """Default cap holds active discovery to four requests across a multi-session burst."""
    names = [f"svc{i:02d}" for i in range(12)]
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            *[MCPServerConfig(name=name, transport="registry") for name in names],
        ],
    )
    in_flight = 0
    peak = 0
    started = 0
    four_active = asyncio.Event()
    release = asyncio.Event()

    class _Burst(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak, started
            in_flight += 1
            peak = max(peak, in_flight)
            started += 1
            if started >= 4:
                four_active.set()
            try:
                await release.wait()
                tool = "github__get_me" if request.url.path.endswith("/mcp") else "ping"
                return _json_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {"tools": [{"name": tool}]},
                    }
                )
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Burst(), base_url="http://ap-server") as client:
        tasks = [
            asyncio.create_task(
                ProxyMcpManager(f"conv_{i}", client, discovery_cache=cache).schemas_for(spec)
            )
            for i in range(3)
        ]
        await asyncio.wait_for(four_active.wait(), timeout=2)
        await asyncio.sleep(0)
        assert in_flight == 4
        release.set()
        results = await asyncio.gather(*tasks)

    expected = {"github__get_me"} | {f"{name}__ping" for name in names}
    assert peak == 4
    assert all(result.tool_names == expected for result in results)
    assert [schema["name"] for schema in results[0].schemas] == ["github__get_me"] + [
        f"{name}__ping" for name in names
    ]


@pytest.mark.asyncio
async def test_discovery_cache_cancels_caller_waiting_for_cap_slot() -> None:
    """Cancelling a pass while one route waits for the cap stops the running request cleanly."""
    sends: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()
    cancelled_requests = 0

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled_requests
            sends.append(request.url.path)
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled_requests += 1
                raise
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache(max_concurrent=1)
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:
        manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
        task = asyncio.ensure_future(manager.schemas_for(_registry_spec("jira", "tracker")))
        await asyncio.wait_for(started.wait(), timeout=2)
        await poll_until_async(lambda: len(cache._pending) == 2, timeout_s=2)
        assert len(sends) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cancelled_requests == 1
    assert len(sends) == 1

    release.set()
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:
        result = await ProxyMcpManager("conv_test", client, discovery_cache=cache).schemas_for(
            _registry_spec("jira", "tracker")
        )
    assert result.tool_names == {"jira__ping", "tracker__ping"}
    assert len(sends) == 3


@pytest.mark.asyncio
async def test_discovery_cache_prunes_expired_entries_incrementally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expiry maintenance removes only expired entries and keeps the heap bounded."""
    clock = {"now": 0.0}
    monkeypatch.setattr("omnigent.runner.proxy_mcp_manager.monotonic", lambda: clock["now"])
    sends: list[str] = []

    class _Registry(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            return _json_resp(_PING_LISTING)

    cache = McpDiscoveryCache(reuse_s=10.0)
    async with httpx.AsyncClient(transport=_Registry(), base_url="http://ap-server") as client:

        async def discover(session_id: str) -> McpSchemasResult:
            manager = ProxyMcpManager(session_id, client, discovery_cache=cache)
            return await manager.schemas_for(_registry_spec("jira"))

        await discover("conv_a")
        await discover("conv_b")
        assert len(cache._listed) == 2
        clock["now"] = 10.0
        await discover("conv_a")

    assert len(sends) == 3
    assert len(cache._listed) == 1
    assert next(iter(cache._listed))[0] == "conv_a"
    assert len(cache._expiry) == 1


@pytest.mark.asyncio
async def test_discovery_cap_does_not_block_tool_calls() -> None:
    """Holding every discovery slot leaves an ordinary MCP tool call unaffected."""
    started = asyncio.Event()
    release = asyncio.Event()

    class _Held(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            if payload.get("method") == "tools/list":
                started.set()
                await release.wait()
                return _json_resp(_PING_LISTING)
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                }
            )

    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            MCPServerConfig(name="jira", transport="registry"),
        ],
    )
    cache = McpDiscoveryCache(max_concurrent=1)
    async with httpx.AsyncClient(transport=_Held(), base_url="http://ap-server") as client:
        manager = ProxyMcpManager("conv_test", client, discovery_cache=cache)
        discovery = asyncio.ensure_future(manager.schemas_for(_registry_spec("jira")))
        await asyncio.wait_for(started.wait(), timeout=2)
        output = await asyncio.wait_for(manager.call_tool(spec, "github__get_me", {}), timeout=2)
        assert output == "ok"
        assert not discovery.done()
        release.set()
        assert (await discovery).tool_names == {"jira__ping"}


@pytest.mark.asyncio
@pytest.mark.parametrize("registry_count", [4, 5, 12])
async def test_discovery_registry_burst_cannot_fill_cap_or_block_other_gateway(
    registry_count: int,
) -> None:
    """A session's registry burst stays below the shareable cap so another gateway runs."""
    registry_names = [f"svc{i:02d}" for i in range(registry_count)]
    a_started = asyncio.Event()
    b_gateway_started = asyncio.Event()
    release_a = asyncio.Event()
    in_flight = 0
    peak = 0
    a_registry_active = 0
    a_registry_peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak, a_registry_active, a_registry_peak
            in_flight += 1
            peak = max(peak, in_flight)
            path = request.url.path
            session_id = request.headers.get("X-Omnigent-Session-Id")
            try:
                if path == "/v1/sessions/conv_b/mcp":
                    b_gateway_started.set()
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                    )
                if session_id == "conv_a" and path.startswith("/v1/mcp/"):
                    a_registry_active += 1
                    a_registry_peak = max(a_registry_peak, a_registry_active)
                    a_started.set()
                    try:
                        await release_a.wait()
                    finally:
                        a_registry_active -= 1
                    return _json_resp(_PING_LISTING)
                raise AssertionError(f"unexpected discovery request {request.url}")
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*registry_names)
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(a_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == registry_count)
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            await _yield_until(b_gateway_started.is_set, steps=50)
            await _yield_until(b_task.done)
        finally:
            release_a.set()
            if b_task is None:
                a_result = await a_task
                b_result = None
            else:
                a_result, b_result = await asyncio.gather(a_task, b_task)

    assert b_result is not None
    assert a_registry_peak < 4
    assert peak <= 4
    assert b_result.tool_names == {"ready"}
    assert a_result.tool_names == {f"{name}__ping" for name in registry_names}
    assert [schema["name"] for schema in a_result.schemas] == [
        f"{name}__ping" for name in registry_names
    ]
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_other_session_tools_ready_while_slow_registries_blocked() -> None:
    """Another session can finish its gateway and registry tools while one session is blocked."""
    registry_names = [f"svc{i:02d}" for i in range(12)]
    a_started = asyncio.Event()
    release_a = asyncio.Event()
    in_flight = 0
    peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            path = request.url.path
            session_id = request.headers.get("X-Omnigent-Session-Id")
            try:
                if session_id == "conv_a" and path.startswith("/v1/mcp/"):
                    a_started.set()
                    await release_a.wait()
                    return _json_resp(_PING_LISTING)
                if path == "/v1/sessions/conv_b/mcp":
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                    )
                if session_id == "conv_b" and path.startswith("/v1/mcp/"):
                    return _json_resp(_PING_LISTING)
                raise AssertionError(f"unexpected discovery request {request.url}")
            finally:
                in_flight -= 1

    b_spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            MCPServerConfig(name="jira", transport="registry"),
            MCPServerConfig(name="tracker", transport="registry"),
        ],
    )
    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*registry_names)
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(a_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == len(registry_names))
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(b_spec)
            )
            await _yield_until(b_task.done, steps=300)
            b_result = await b_task
            assert not a_task.done()
            assert b_result.tool_names == {"ready", "jira__ping", "tracker__ping"}
            assert [schema["name"] for schema in b_result.schemas] == [
                "ready",
                "jira__ping",
                "tracker__ping",
            ]
        finally:
            release_a.set()
            tasks = [a_task] + ([b_task] if b_task is not None else [])
            results = await asyncio.gather(*tasks)
            a_result = results[0]

    assert peak <= 4
    assert a_result.tool_names == {f"{name}__ping" for name in registry_names}
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_mixed_sessions_and_independent_gateways_make_progress() -> None:
    """Slow registries leave room for two independent gateways without serializing them."""
    registry_names = [f"svc{i:02d}" for i in range(12)]
    a_started = asyncio.Event()
    b_started = asyncio.Event()
    c_started = asyncio.Event()
    release_a = asyncio.Event()
    release_gateways = asyncio.Event()
    a_active = 0
    a_peak = 0
    in_flight = 0
    peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal a_active, a_peak, in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            path = request.url.path
            session_id = request.headers.get("X-Omnigent-Session-Id")
            try:
                if session_id == "conv_a" and path.startswith("/v1/mcp/"):
                    a_active += 1
                    a_peak = max(a_peak, a_active)
                    a_started.set()
                    try:
                        await release_a.wait()
                    finally:
                        a_active -= 1
                    return _json_resp(_PING_LISTING)
                if path == "/v1/sessions/conv_b/mcp":
                    b_started.set()
                    await release_gateways.wait()
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "b_ready"}]}}
                    )
                if path == "/v1/sessions/conv_c/mcp":
                    c_started.set()
                    await release_gateways.wait()
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "c_ready"}]}}
                    )
                raise AssertionError(f"unexpected discovery request {request.url}")
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*registry_names)
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        c_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(a_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == len(registry_names))
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            c_task = asyncio.create_task(
                ProxyMcpManager("conv_c", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            await _yield_until(lambda: b_started.is_set() and c_started.is_set())
            assert not a_task.done()
            assert a_peak < 4
            assert peak <= 4
        finally:
            release_gateways.set()
            release_a.set()
            tasks = [a_task] + [task for task in (b_task, c_task) if task is not None]
            results = await asyncio.gather(*tasks)
            a_result = results[0]
            b_result = results[1] if b_task is not None else None
            c_result = results[2] if c_task is not None else None

    assert b_result is not None and b_result.tool_names == {"b_ready"}
    assert c_result is not None and c_result.tool_names == {"c_ready"}
    assert a_result.tool_names == {f"{name}__ping" for name in registry_names}
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_cross_session_registry_saturation_leaves_gateway_slot() -> None:
    """Two sessions filling the registry budget still leave a global slot for a gateway."""
    a_names = [f"a{i:02d}" for i in range(4)]
    b_names = [f"b{i:02d}" for i in range(4)]
    release = asyncio.Event()
    gateway_started = asyncio.Event()
    in_flight = 0
    peak = 0
    a_active = 0
    b_active = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak, a_active, b_active
            in_flight += 1
            peak = max(peak, in_flight)
            path = request.url.path
            session_id = request.headers.get("X-Omnigent-Session-Id")
            try:
                if session_id == "conv_a" and path.startswith("/v1/mcp/"):
                    a_active += 1
                    try:
                        await release.wait()
                    finally:
                        a_active -= 1
                    return _json_resp(_PING_LISTING)
                if session_id == "conv_b" and path.startswith("/v1/mcp/"):
                    b_active += 1
                    try:
                        await release.wait()
                    finally:
                        b_active -= 1
                    return _json_resp(_PING_LISTING)
                if path == "/v1/sessions/conv_c/mcp":
                    gateway_started.set()
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                    )
                raise AssertionError(f"unexpected discovery request {request.url}")
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*a_names)
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        c_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await _yield_until(lambda: a_active == 2)
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _registry_spec(*b_names)
                )
            )
            await _yield_until(lambda: b_active == 1 and bool(cache._registry_slots._waiters))
            c_task = asyncio.create_task(
                ProxyMcpManager("conv_c", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            await asyncio.wait_for(gateway_started.wait(), timeout=2)
            await _yield_until(c_task.done, steps=100)
            c_result = await c_task
            assert c_result.tool_names == {"ready"}
            assert not a_task.done()
            assert not b_task.done()
            assert peak <= 4
        finally:
            release.set()
            tasks = [a_task] + [task for task in (b_task, c_task) if task is not None]
            results = await asyncio.gather(*tasks)
            a_result = results[0]
            b_result = results[1] if b_task is not None else None
            c_result = results[2] if c_task is not None else None

    assert b_result is not None and b_result.tool_names == {f"{name}__ping" for name in b_names}
    assert c_result is not None and c_result.tool_names == {"ready"}
    assert a_result.tool_names == {f"{name}__ping" for name in a_names}
    assert [schema["name"] for schema in a_result.schemas] == [f"{name}__ping" for name in a_names]
    assert [schema["name"] for schema in b_result.schemas] == [f"{name}__ping" for name in b_names]
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_admission_cancel_holding_and_queued_registry_releases_capacity() -> None:
    """Cancelling a holding registry and its queued siblings leaves capacity and no metadata."""
    registry_names = ["jira", "svc", "tracker"]
    first_started = asyncio.Event()
    release = asyncio.Event()
    sends: list[str] = []
    cancelled_requests = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal cancelled_requests
            path = request.url.path
            if path == "/v1/sessions/conv_b/mcp":
                return _json_resp(
                    {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                )
            if path.startswith("/v1/mcp/"):
                sends.append(path)
                if len(sends) == 1:
                    first_started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled_requests += 1
                    raise
                return _json_resp(_PING_LISTING)
            raise AssertionError(f"unexpected discovery request {request.url}")

    cache = McpDiscoveryCache(max_concurrent=2)
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*registry_names)
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(first_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == len(registry_names))
            assert len(sends) == 1
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            await _yield_until(b_task.done)
            assert not a_task.done()
            assert (await b_task).tool_names == {"ready"}
            a_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await a_task
            assert cancelled_requests == 1
            assert len(sends) == 1
        finally:
            release.set()
            tasks = [a_task] + ([b_task] if b_task is not None else [])
            await asyncio.gather(*tasks, return_exceptions=True)

        fresh = await ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
            _registry_spec("fresh")
        )
    assert fresh.tool_names == {"fresh__ping"}
    assert len(sends) == 2
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_cap_one_prefers_gateway_over_queued_registry() -> None:
    """At cap one a queued gateway runs before a registry still waiting on admission."""
    first_started = asyncio.Event()
    release = asyncio.Event()
    sends: list[str] = []
    in_flight = 0
    peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            path = request.url.path
            try:
                if path == "/v1/sessions/conv_b/mcp":
                    sends.append("gateway")
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                    )
                if path.startswith("/v1/mcp/"):
                    sends.append(path)
                    if len([item for item in sends if item.startswith("/v1/mcp/")]) == 1:
                        first_started.set()
                        await release.wait()
                    return _json_resp(_PING_LISTING)
                raise AssertionError(f"unexpected discovery request {request.url}")
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache(max_concurrent=1)
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec("jira", "tracker")
            )
        )
        b_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(first_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == 2)
            b_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _gateway_spec()
                )
            )
            await _yield_until(lambda: bool(cache._slots._waiters))
            assert sends == ["/v1/mcp/jira"]
            release.set()
            a_result, b_result = await asyncio.gather(a_task, b_task)
        finally:
            release.set()
            tasks = [a_task] + ([b_task] if b_task is not None else [])
            await asyncio.gather(*tasks, return_exceptions=True)

    assert sends == ["/v1/mcp/jira", "gateway", "/v1/mcp/tracker"]
    assert peak == 1
    assert a_result.tool_names == {"jira__ping", "tracker__ping"}
    assert b_result.tool_names == {"ready"}
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
@pytest.mark.parametrize("max_concurrent", [1, 2, 3, 4])
async def test_discovery_small_caps_complete_without_deadlock(max_concurrent: int) -> None:
    """Every small cap completes mixed discovery, including cap one, and cleans metadata."""
    names = [f"svc{i:02d}" for i in range(3)]
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="https://mcp.example.com"),
            *[MCPServerConfig(name=name, transport="registry") for name in names],
        ],
    )
    in_flight = 0
    peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0)
            try:
                if request.url.path.endswith("/mcp"):
                    return _json_resp(
                        {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "ready"}]}}
                    )
                return _json_resp(_PING_LISTING)
            finally:
                in_flight -= 1

    cache = McpDiscoveryCache(max_concurrent=max_concurrent)
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        results = await asyncio.gather(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(spec),
            ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(spec),
        )
    expected = {"ready", *(f"{name}__ping" for name in names)}
    assert all(result.tool_names == expected for result in results)
    assert [schema["name"] for schema in results[0].schemas] == [
        "ready",
        *[f"{name}__ping" for name in names],
    ]
    assert peak <= max_concurrent
    _assert_discovery_clean(cache)


@pytest.mark.asyncio
async def test_discovery_default_single_session_registry_waves_tradeoff() -> None:
    """Default admission runs one session two listings per wave (six waves for 12 services)."""
    names = [f"svc{i:02d}" for i in range(12)]
    handlers: list[asyncio.Event] = []
    active = 0
    peak = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal active, peak
            event = asyncio.Event()
            handlers.append(event)
            active += 1
            peak = max(peak, active)
            try:
                await event.wait()
                return _json_resp(_PING_LISTING)
            finally:
                active -= 1

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*names)
            )
        )
        waves: list[int] = []
        released = 0
        while released < len(names):
            await _yield_until(lambda released=released: len(handlers) == released + 2)
            wave = handlers[released : released + 2]
            waves.append(len(wave))
            for event in wave:
                event.set()
            released += len(wave)
        result = await task

    assert waves == [2, 2, 2, 2, 2, 2]
    assert peak == 2
    assert result.tool_names == {f"{name}__ping" for name in names}
    assert [schema["name"] for schema in result.schemas] == [f"{name}__ping" for name in names]
    _assert_discovery_clean(cache)


def test_discovery_cache_rejects_nonpositive_cap() -> None:
    with pytest.raises(ValueError, match="max_concurrent"):
        McpDiscoveryCache(max_concurrent=0)


@pytest.mark.asyncio
async def test_discovery_admission_failed_registry_retries_without_blocking_other_session() -> (
    None
):
    """A failed registry releases admission and retries while another session is blocked."""
    registry_names = [f"svc{i:02d}" for i in range(4)]
    a_started = asyncio.Event()
    release_a = asyncio.Event()
    tracker_calls = 0

    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal tracker_calls
            path = request.url.path
            session_id = request.headers.get("X-Omnigent-Session-Id")
            if session_id == "conv_a" and path.startswith("/v1/mcp/"):
                a_started.set()
                await release_a.wait()
                return _json_resp(_PING_LISTING)
            if session_id == "conv_b" and path == "/v1/mcp/tracker":
                tracker_calls += 1
                if tracker_calls == 1:
                    return _json_resp({}, status=503)
                return _json_resp(_PING_LISTING)
            raise AssertionError(f"unexpected discovery request {request.url}")

    cache = McpDiscoveryCache()
    async with httpx.AsyncClient(transport=_Transport(), base_url="http://ap-server") as client:
        a_task = asyncio.create_task(
            ProxyMcpManager("conv_a", client, discovery_cache=cache).schemas_for(
                _registry_spec(*registry_names)
            )
        )
        first_task: asyncio.Task[McpSchemasResult] | None = None
        second_task: asyncio.Task[McpSchemasResult] | None = None
        try:
            await asyncio.wait_for(a_started.wait(), timeout=2)
            await _yield_until(lambda: len(cache._pending) == len(registry_names))
            first_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _registry_spec("tracker")
                )
            )
            await _yield_until(first_task.done)
            first_result = await first_task
            assert set(first_result.failures) == {"tracker"}
            assert not a_task.done()
            second_task = asyncio.create_task(
                ProxyMcpManager("conv_b", client, discovery_cache=cache).schemas_for(
                    _registry_spec("tracker")
                )
            )
            await _yield_until(second_task.done)
            second_result = await second_task
            assert second_result.tool_names == {"tracker__ping"}
            assert tracker_calls == 2
            assert not a_task.done()
        finally:
            release_a.set()
            tasks = [a_task] + [task for task in (first_task, second_task) if task is not None]
            results = await asyncio.gather(*tasks)
            a_result = results[0]

    assert a_result.tool_names == {f"{name}__ping" for name in registry_names}
    _assert_discovery_clean(cache)


# ── call_tool ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_call_tool_happy_path_returns_text() -> None:
    """``call_tool`` must extract and return text content from a successful result.

    Failure means MCP tool results are dropped and the LLM sees empty responses,
    breaking the agent's ability to act on tool output.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {"type": "text", "text": "Found 3 results"},
                    {"type": "text", "text": "Page 1 of 1"},
                ],
                "isError": False,
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)
    spec = _make_spec("github")

    output = await manager.call_tool(spec, "github__search", {"query": "asyncio"})

    assert output == "Found 3 results\nPage 1 of 1", (
        "Multiple text blocks must be joined with newline"
    )
    # Verify the request was well-formed
    call = transport.calls[0]
    assert call.body["method"] == "tools/call"
    assert call.body["params"]["name"] == "github__search"
    assert call.body["params"]["arguments"] == {"query": "asyncio"}


@pytest.mark.asyncio
async def test_call_tool_recreates_approval_after_server_reconnect() -> None:
    """A reconnect discards stale requestState and repeats the original call."""
    old_elicitation = "elicit_old_server"
    new_elicitation = "elicit_new_server"

    def _input_required(elicitation_id: str, request_state: str, rpc_id: int) -> httpx.Response:
        return _json_resp(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "resultType": "input_required",
                    "inputRequests": {
                        elicitation_id: {
                            "method": "elicitation/create",
                            "params": {
                                "message": "Approve shell command?",
                                "requestedSchema": {
                                    "type": "object",
                                    "properties": {"approved": {"type": "boolean"}},
                                    "required": ["approved"],
                                },
                            },
                        }
                    },
                    "requestState": request_state,
                },
            }
        )

    transport = _StubTransport(
        [
            _input_required(old_elicitation, "old-state", 1),
            _input_required(new_elicitation, "new-state", 2),
            _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "content": [{"type": "text", "text": "approval-resumed"}],
                        "isError": False,
                    },
                }
            ),
        ]
    )
    manager = _make_manager(transport)
    pending_approvals.reset_for_tests()
    task = asyncio.create_task(
        manager.call_tool(_make_spec("github"), "sys_os_shell", {"command": "printf ok"})
    )

    async def _wait_until_registered(elicitation_id: str) -> None:
        for _ in range(1000):
            if elicitation_id in pending_approvals._pending:
                return
            await asyncio.sleep(0.001)
        raise AssertionError(f"approval {elicitation_id} was never registered")

    try:
        await _wait_until_registered(old_elicitation)
        assert pending_approvals.notify_server_reconnect() == 1
        await _wait_until_registered(new_elicitation)
        assert pending_approvals.resolve(new_elicitation, approved=True)

        assert await task == "approval-resumed"
    finally:
        if not task.done():
            task.cancel()
        pending_approvals.reset_for_tests()

    assert [call.body["id"] for call in transport.calls] == [1, 2, 3]
    first_params, replay_params, retry_params = [call.body["params"] for call in transport.calls]
    assert replay_params == first_params
    assert "requestState" not in replay_params
    assert retry_params["requestState"] == "new-state"
    assert new_elicitation in retry_params["inputResponses"]
    assert old_elicitation not in retry_params["inputResponses"]


@pytest.mark.asyncio
async def test_call_tool_reattaches_expired_execution_after_server_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconnect wait pins completed work past its normal retention window."""
    clock = 0.0
    monkeypatch.setattr(mcp_execution_registry_mod, "_COMPLETED_TTL_S", 1.0)
    monkeypatch.setattr(mcp_execution_registry_mod, "monotonic", lambda: clock)
    registry = McpExecutionRegistry()

    class _DetachThenSucceedTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls: list[_Call] = []
            self.external_invocations = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.calls.append(_Call(url=str(request.url), body=body))
            operation_id = body["params"][MCP_OPERATION_ID_PARAM]

            async def _retained_work() -> McpExecutionResult:
                self.external_invocations += 1
                return McpExecutionResult(
                    status_code=200,
                    content={"result": {"output": "retained"}},
                )

            await registry.execute(
                session_id="conv_test",
                operation_id=operation_id,
                step="initial",
                params={"name": "github__deploy", "arguments": {}},
                run=_retained_work,
            )
            if len(self.calls) == 1:
                return _json_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {
                            "code": RUNNER_MCP_EXECUTION_DETACHED_CODE,
                            "message": "Runner MCP execution detached.",
                        },
                    }
                )
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [{"type": "text", "text": "reattached"}],
                        "isError": False,
                    },
                }
            )

    transport = _DetachThenSucceedTransport()
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    manager = ProxyMcpManager(
        session_id="conv_test",
        ap_client=client,
        execution_registry=registry,
    )
    pending_approvals.reset_for_tests()
    task = asyncio.create_task(manager.call_tool(None, "github__deploy", {}))
    try:
        for _ in range(1000):
            if pending_approvals._server_reconnect_waiters:
                break
            await asyncio.sleep(0.001)
        assert pending_approvals._server_reconnect_waiters
        clock = 2.0
        pending_approvals.notify_server_reconnect()

        assert await task == "reattached"
    finally:
        if not task.done():
            task.cancel()
        await client.aclose()
        pending_approvals.reset_for_tests()

    assert transport.external_invocations == 1
    assert [call.body["id"] for call in transport.calls] == [1, 2]
    first_params, retry_params = [call.body["params"] for call in transport.calls]
    assert retry_params == first_params
    assert first_params[MCP_OPERATION_ID_PARAM].startswith("mcpop_")


@pytest.mark.asyncio
async def test_call_tool_is_error_returns_json_error_string() -> None:
    """``isError=True`` in result must be returned as a JSON error string, not raised.

    Failure means tool-reported errors raise RuntimeError and crash the harness
    instead of surfacing cleanly to the LLM as a tool result.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "Repository not found"}],
                "isError": True,
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    output = await manager.call_tool(_make_spec("github"), "github__get_repo", {})

    parsed = json.loads(output)
    assert parsed == {"error": "Repository not found"}, (
        "isError=True must yield a JSON error object for the LLM to interpret"
    )


@pytest.mark.asyncio
async def test_call_tool_minus_32000_returns_json_error_not_raises() -> None:
    """RPC code -32000 (tool denial / server error) must return JSON string, not raise.

    Failure means policy denials (which use -32000) crash the harness instead
    of letting the LLM see the denial message.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32000, "message": "Policy DENIED: push to main blocked"},
        }
    )
    transport = _StubTransport([rpc_error])

    def unexpected_reattach() -> httpx.AsyncClient:
        raise AssertionError("Application errors must not open a reattachment connection")

    async with httpx.AsyncClient(transport=transport, base_url="http://ap-server") as client:
        manager = ProxyMcpManager(
            "conv_test",
            client,
            execution_registry=McpExecutionRegistry(),
            reattach_client_factory=unexpected_reattach,
        )
        output = await manager.call_tool(_make_spec("github"), "github__push", {})
    assert len(transport.calls) == 1

    parsed = json.loads(output)
    assert parsed == {"error": "Policy DENIED: push to main blocked"}, (
        "-32000 must be returned as a soft JSON error, not raised"
    )


@pytest.mark.asyncio
async def test_call_tool_non_32000_rpc_error_raises() -> None:
    """An unexpected RPC error code (not -32000) must raise RuntimeError.

    Failure means protocol errors (invalid request, parse error) are silently
    swallowed and the LLM never learns the tool call failed.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    )
    transport = _StubTransport([rpc_error])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="-32600"):
        await manager.call_tool(_make_spec("github"), "github__search", {})


@pytest.mark.asyncio
async def test_call_tool_non_object_rpc_error_raises_precise_error() -> None:
    """A malformed JSON-RPC error remains fail-closed with a precise diagnostic."""
    transport = _StubTransport([_json_resp({"jsonrpc": "2.0", "id": 1, "error": []})])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="non-object RPC error"):
        await manager.call_tool(_make_spec("github"), "github__search", {})


@pytest.mark.asyncio
async def test_call_tool_network_error_raises() -> None:
    """A network failure must raise RuntimeError containing the tool name and session.

    Failure means network errors are swallowed, leaving the harness
    in an undefined state with no feedback about the failed call.
    """

    class _FailingTransport(httpx.AsyncBaseTransport):
        """Transport that always raises a connection error."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            """Simulate a network failure.

            :param request: Ignored.
            :raises httpx.ConnectError: Always.
            """
            raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=_FailingTransport(), base_url="http://ap")
    manager = ProxyMcpManager(session_id="conv_test", ap_client=client)

    with pytest.raises(RuntimeError) as exc_info:
        await manager.call_tool(_make_spec("github"), "github__search", {})

    error_msg = str(exc_info.value)
    assert "github__search" in error_msg, "Tool name must appear in the error message"
    assert "conv_test" in error_msg, "Session id must appear in the error message"


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", ["00000000-0000-4000-8000-000000000001", "private-header"])
async def test_call_tool_http_failure_keeps_operation_evidence_without_replaying(
    caplog: pytest.LogCaptureFixture, request_id: str
) -> None:
    response = httpx.Response(
        504,
        text="private-response-body",
        headers={"x-request-id": request_id, "authorization": "private-credential"},
    )
    transport = _StubTransport([response])
    manager = _make_manager(transport)

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="504"):
        await manager.call_tool(None, "sys_os_shell", {"command": "private-shell-command"})

    assert len(transport.calls) == 1
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "mcp_proxy_call_failed"
    ]
    attrs = record.attributes
    assert attrs["operation_id"] == transport.calls[0].body["params"][MCP_OPERATION_ID_PARAM]
    assert attrs["jsonrpc_request_id"] == 1
    assert attrs["failure_phase"] == "http_status"
    assert attrs["http_status"] == 504
    assert attrs["exception_type"] == "HTTPStatusError"
    assert attrs["proxy_route"] == "session"
    assert attrs["phase_elapsed_ms"] >= 0
    assert attrs.get("upstream_request_id") == (
        request_id if request_id != "private-header" else None
    )
    assert "private-" not in record.getMessage() + json.dumps(attrs)


@pytest.mark.asyncio
async def test_call_tool_failed_diagnostics_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import proxy_mcp_manager

    def broken_sink(*args: Any, **kwargs: Any) -> None:
        raise ValueError("logging unavailable")

    monkeypatch.setattr(proxy_mcp_manager._logger, "warning", broken_sink)
    transport = _StubTransport([httpx.Response(504)])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="504") as failure:
        await manager.call_tool(None, "sys_os_shell", {})

    assert isinstance(failure.value.__cause__, httpx.HTTPStatusError)
    assert len(transport.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [True, False])
async def test_call_tool_server_reattach_failure_keeps_operation_evidence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, retained: bool
) -> None:
    from omnigent.runner import proxy_mcp_manager

    monkeypatch.setattr(proxy_mcp_manager, "_SERVER_RECONNECT_WAIT_S", 0.0)
    request_id = "00000000-0000-4000-8000-000000000001"
    response = _json_resp({"error": {"code": RUNNER_MCP_EXECUTION_DETACHED_CODE}})
    response.headers["x-request-id"] = request_id
    transport = _StubTransport([response])
    registry = McpExecutionRegistry() if retained else None
    pending_approvals.reset_for_tests()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://ap-server") as client:
            manager = ProxyMcpManager(
                session_id="conv_test", ap_client=client, execution_registry=registry
            )
            expected = "no replacement" if retained else "without a reserved"
            with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match=expected):
                await manager.call_tool(None, "sys_os_write", {"content": "private-file-content"})
    finally:
        pending_approvals.reset_for_tests()

    assert len(transport.calls) == 1
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "mcp_proxy_call_failed"
    ]
    attrs = record.attributes
    assert attrs["operation_id"] == transport.calls[0].body["params"][MCP_OPERATION_ID_PARAM]
    assert attrs["failure_phase"] == "server_reattach"
    assert attrs["exception_type"] == ("TimeoutError" if retained else "none")
    assert attrs["reattach_trigger"] == "detached_response"
    assert attrs["http_status"] == 200
    assert attrs["upstream_request_id"] == request_id
    assert attrs["operation_retained"] is retained
    assert attrs["server_generation"] == attrs["observed_server_generation"] == 0
    assert attrs["phase_elapsed_ms"] >= 0
    assert "private-" not in record.getMessage() + json.dumps(attrs)
    if registry is not None:
        assert not registry.has_operation("conv_test", attrs["operation_id"])


# ── dispatch timeout nesting ────────────────────────────────────────────────


def test_proxy_call_timeout_exceeds_forward_timeout() -> None:
    """The outer MCP proxy timeout must exceed the AP→runner timeout."""
    from omnigent.harnesses.claude_native.bridge import _TOOL_CALL_TIMEOUT_S
    from omnigent.runner.tool_dispatch import (
        _RUNNER_EXECUTION_TIMEOUT_S,
        _SESSION_CREATE_TIMEOUT,
        _SESSION_CREATE_TOOL_TIMEOUT_S,
        MCP_PROXY_CALL_TIMEOUT_S,
        MCP_PROXY_FORWARD_TIMEOUT_S,
    )
    from omnigent.shell_timeouts import DEFAULT_SHELL_TIMEOUT_S

    assert 0 < _SESSION_CREATE_TIMEOUT.read < _SESSION_CREATE_TOOL_TIMEOUT_S
    assert _SESSION_CREATE_TOOL_TIMEOUT_S < _TOOL_CALL_TIMEOUT_S < MCP_PROXY_FORWARD_TIMEOUT_S

    assert MCP_PROXY_FORWARD_TIMEOUT_S > DEFAULT_SHELL_TIMEOUT_S, (
        "AP→runner read timeout must exceed the default sys_os_shell timeout; "
        "otherwise a valid synchronous shell tool can be cut off by transport."
    )
    assert MCP_PROXY_FORWARD_TIMEOUT_S > _RUNNER_EXECUTION_TIMEOUT_S, (
        "AP→runner read timeout must exceed the runner execution timeout, not "
        "just the default shell timeout, because sys_os_shell accepts longer "
        "caller-provided timeouts."
    )
    assert MCP_PROXY_FORWARD_TIMEOUT_S < MCP_PROXY_CALL_TIMEOUT_S, (
        "Runner→AP outer timeout must exceed AP→runner forwarding timeout so "
        "the inner hop fails first with the useful runner-side error."
    )


@pytest.mark.asyncio
async def test_call_tool_uses_configured_read_timeout() -> None:
    """``call_tool`` must POST with the configured proxy read timeout."""
    from omnigent.runner.tool_dispatch import MCP_PROXY_CALL_TIMEOUT_S

    captured: dict[str, object] = {}

    class _TimeoutCapturingTransport(httpx.AsyncBaseTransport):
        """Transport that records the request's timeout extension."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            """Record the timeout extension and return an empty-result response.

            :param request: The outgoing request whose timeout is captured.
            :returns: A minimal successful JSON-RPC result.
            """
            captured["timeout"] = request.extensions.get("timeout")
            return _json_resp({"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    client = httpx.AsyncClient(transport=_TimeoutCapturingTransport(), base_url="http://ap")
    manager = ProxyMcpManager(session_id="conv_test", ap_client=client)

    await manager.call_tool(_make_spec("github"), "github__search", {})

    timeout = captured["timeout"]
    assert isinstance(timeout, dict), "httpx records the timeout as a per-op dict"
    assert timeout["read"] == MCP_PROXY_CALL_TIMEOUT_S, (
        "ProxyMcpManager must pass MCP_PROXY_CALL_TIMEOUT_S as the read timeout; "
        "otherwise call_tool may regress to httpx's shorter default."
    )
    assert timeout["connect"] == 10.0, "Connect timeout stays short to fail fast on a dead server"


@pytest.mark.asyncio
async def test_reattach_uses_new_connection_without_disrupting_shared_requests() -> None:
    """A retained tool survives a replica change while an old HTTP socket stays live."""
    from contextlib import suppress

    from omnigent.cli_auth import open_server_client

    registry = McpExecutionRegistry()
    pending_approvals.reset_for_tests()
    moved = False
    started = asyncio.Event()
    detached = asyncio.Event()
    reattached = asyncio.Event()
    release_tool = asyncio.Event()
    unrelated_started = asyncio.Event()
    release_unrelated = asyncio.Event()
    calls: list[tuple[str, dict[str, Any]]] = []
    executions = 0
    work: list[asyncio.Task[McpExecutionResult]] = []
    handlers: set[asyncio.Task[None]] = set()

    async def retained_tool() -> McpExecutionResult:
        nonlocal executions
        executions += 1
        started.set()
        await release_tool.wait()
        return McpExecutionResult(status_code=200, content={"result": {"output": "done"}})

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        replica = "B" if moved else "A"
        task = asyncio.current_task()
        assert task is not None
        handlers.add(task)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                request_line, *lines = head.decode().split("\r\n")
                headers = dict(line.lower().split(": ", 1) for line in lines if line)
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                assert headers["x-routing-fixture"] == "preserved"
                assert headers["authorization"] == "bearer local-fixture"
                if request_line.startswith("GET /unrelated "):
                    unrelated_started.set()
                    await release_unrelated.wait()
                    response: dict[str, Any] = {"unrelated": "done"}
                else:
                    payload = json.loads(body)
                    calls.append((replica, payload))
                    operation_id = payload["params"][MCP_OPERATION_ID_PARAM]
                    if replica == "A" and len(calls) > 1:
                        response = {"error": {"code": -32000, "message": "No runner bound"}}
                    else:
                        execution = asyncio.create_task(
                            registry.execute(
                                session_id="conv_test",
                                operation_id=operation_id,
                                step="initial",
                                params={"name": "fixture__gated", "arguments": {}},
                                run=retained_tool,
                            )
                        )
                        work.append(execution)
                        await started.wait()
                        if replica == "A":
                            response = {
                                "error": {
                                    "code": RUNNER_MCP_EXECUTION_DETACHED_CODE,
                                    "message": "Runner MCP execution detached.",
                                }
                            }
                            detached.set()
                        else:
                            reattached.set()
                            await execution
                            response = {"result": {"content": [{"type": "text", "text": "done"}]}}
                encoded = json.dumps(response).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(encoded)).encode()
                    + b"\r\n\r\n"
                    + encoded
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    def client_factory() -> httpx.AsyncClient:
        return open_server_client(
            f"http://127.0.0.1:{port}",
            bearer_token="local-fixture",
            headers={"X-Routing-Fixture": "preserved"},
        )

    tool_task: asyncio.Task[str] | None = None
    unrelated: asyncio.Task[httpx.Response] | None = None
    try:
        async with client_factory() as client:
            manager = ProxyMcpManager(
                "conv_test",
                client,
                execution_registry=registry,
                reattach_client_factory=client_factory,
            )
            unrelated = asyncio.create_task(client.get("/unrelated"))
            await asyncio.wait_for(unrelated_started.wait(), 2)
            tool_task = asyncio.create_task(manager.call_tool(None, "fixture__gated", {}))
            await asyncio.wait_for(detached.wait(), 2)
            moved = True
            pending_approvals.notify_server_reconnect()
            await asyncio.wait_for(reattached.wait(), 2)
            assert not tool_task.done()
            assert not unrelated.done()
            assert executions == 1
            release_unrelated.set()
            assert (await asyncio.wait_for(unrelated, 2)).json() == {"unrelated": "done"}
            release_tool.set()
            assert await asyncio.wait_for(tool_task, 2) == "done"
            assert [replica for replica, _ in calls] == ["A", "B"]
            assert calls[0][1]["params"] == calls[1][1]["params"]
            assert [payload["id"] for _, payload in calls] == [1, 2]
            assert executions == 1
    finally:
        release_tool.set()
        release_unrelated.set()
        for pending in [tool_task, unrelated, *work]:
            if pending is not None:
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
        server.close()
        await server.wait_closed()
        for handler in list(handlers):
            handler.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        pending_approvals.reset_for_tests()
