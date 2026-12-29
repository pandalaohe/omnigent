"""Exercise the settings and runtime paths without a database or an upstream service."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from mcp.types import Tool, ToolListChangedNotification

from omnigent.runner.proxy_mcp_manager import McpDiscoveryCache, ProxyMcpManager
from omnigent.runner.tool_dispatch import _execute_mcp_service_tool
from omnigent.server import mcp_registry
from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from omnigent.server.registry_gateway import (
    execute_registry_tool,
    registry_tools,
    resolve_selected_registry_tool,
)
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.server.routes.mcp_registry_admin import create_mcp_registry_admin_router
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.mcp_service_store import (
    McpServiceStore,
    StoredMcpService,
    mcp_service_revision,
)
from tests.server.test_mcp_registry_settings import (
    _HeaderAuth,
    _patch_mcp_transport,
    _StubPermissions,
)

pytestmark = pytest.mark.asyncio
BODY = {"title": "Docs", "url": "https://docs.example.test/mcp", "auth": "none"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr("omnigent.server.mcp_registry.read_mcp_env_values", dict)
    rows: dict[str, StoredMcpService] = {}
    store = Mock(spec=McpServiceStore)
    store.connection_exists.return_value = False
    store.get.side_effect = rows.get
    store.execution_binding.side_effect = lambda name, owner, provider: (
        mcp_service_revision(rows.get(name)),
        None,
    )
    store.list.side_effect = lambda: list(rows.values())
    store.revision_fingerprint.side_effect = lambda: tuple(
        (name, row.model_dump_json().encode()) for name, row in rows.items()
    )
    store.upsert_with_credentials.side_effect = lambda row, **kwargs: rows.update({row.id: row})
    registry = McpRegistry(
        McpRegistryConfig(services=[McpService(id="file", tools=["read"], **BODY)]),
        None,
        service_store=store,
        state_secret="",
    )
    app = FastAPI()
    app.state.mcp_registry = registry
    app.include_router(create_mcp_registry_admin_router(registry), prefix="/v1")
    return app


async def save(app, **values):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:
        response = await client.put(
            "/v1/mcp-registry/admin/services/docs", json={**BODY, **values}
        )
        assert response.status_code == 200, response.json()
        return response.json()["service"]


async def test_legacy_limit_reports_the_problem_without_partial_save(app):
    names = [f"read_{i}" for i in range(65)]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:
        response = await client.put(
            "/v1/mcp-registry/admin/services/docs", json={**BODY, "tools": names}
        )
        assert response.status_code == 422
        assert "64" in response.json()["detail"]["field_errors"]["tools"]
    assert "docs" not in app.state.mcp_registry.services


@pytest.mark.parametrize("source", ["file", "legacy", "new"])
async def test_discovery_and_calls_respect_service_and_agent_limits(app, monkeypatch, source):
    registry = app.state.mcp_registry
    if source == "legacy":
        await save(app, tools=["read"])
    elif source == "new":
        await save(app, if_absent=True, tool_mode="automatic")
    session = _patch_mcp_transport(monkeypatch, tools=[])
    session.list_tools.side_effect = lambda cursor: SimpleNamespace(
        tools=[
            Tool(name=name, inputSchema={})
            for name in (["read", "delete"] if not cursor else ["search"])
        ],
        nextCursor=None if cursor else "next",
    )
    name = "file" if source == "file" else "docs"
    config = MCPServerConfig(name=name, transport="registry", tools=["read", "search", "unknown"])
    spec = AgentSpec(spec_version=1, mcp_servers=[config])
    request = Request({"type": "http", "app": app})
    conversation = SimpleNamespace(id="session", archived=False)
    tools = await registry_tools(registry, request, spec, "alice")
    expected = ["read", "search"] if source == "new" else ["read"]
    assert [t["name"] for t in tools] == [f"{name}__{tool}" for tool in expected]
    for tool in ("read", "search", "delete", "unknown"):
        flat = f"{name}__{tool}"
        match = resolve_selected_registry_tool(request, spec, flat)
        if tool in expected:
            assert match == (config, tool)
        result = await execute_registry_tool(request, conversation, config, flat, {}, "alice")
        assert ("result" in result) == (tool in expected)
    assert [call.args[0] for call in session.call_tool.await_args_list] == expected


async def test_fixed_manual_call_survives_discovery_omission(app, monkeypatch):
    await save(app, tools=["read", "removed"])
    session = _patch_mcp_transport(monkeypatch, tools=["read"])
    registry = app.state.mcp_registry
    config = MCPServerConfig(name="docs", transport="registry")
    spec = AgentSpec(spec_version=1, mcp_servers=[config])
    request = Request({"type": "http", "app": app})
    assert [t["name"] for t in await registry_tools(registry, request, spec, "alice")] == [
        "docs__read"
    ]
    result = await execute_registry_tool(
        request,
        SimpleNamespace(id="session", archived=False),
        config,
        "docs__removed",
        {},
        "alice",
    )
    assert "result" in result
    session.call_tool.assert_awaited_once_with("removed", {})


async def test_refresh_drops_removed_names_and_accepts_additions_without_replaying_calls():
    names = ["read", "write"]
    requests = []

    def list_only(request):
        requests.append(json.loads(request.content)["method"])
        return httpx.Response(
            200,
            json={
                "result": {
                    "tools": [{"name": name, "inputSchema": {"type": "object"}} for name in names]
                }
            },
        )

    cache = McpDiscoveryCache()
    spec = AgentSpec(
        spec_version=1, mcp_servers=[MCPServerConfig(name="docs", transport="registry")]
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(list_only), base_url="https://app.example.test"
    ) as client:
        manager = ProxyMcpManager("session", client, discovery_cache=cache)
        assert (await manager.schemas_for(spec)).tool_names == {"docs__read", "docs__write"}
        cache.mark_relay_registry("session", spec)
        names[:] = ["read", "search"]
        cache.forget("session")
        assert cache.relay_registry_stale("session", spec)
        assert (await manager.schemas_for(spec)).tool_names == {"docs__read", "docs__search"}
    assert requests == ["tools/list", "tools/list"]


def page(*names, cursor=None):
    return SimpleNamespace(
        tools=[Tool(name=name, inputSchema={}) for name in names], nextCursor=cursor
    )


async def test_agent_and_ui_preserve_dormant_exclusions_and_refuse_stale_edits(app, monkeypatch):
    registry = app.state.mcp_registry
    session = _patch_mcp_transport(monkeypatch, tools=[])
    path = "/v1/mcp-registry/admin/services/docs"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:

        async def agent(action, **args):
            return json.loads(
                await _execute_mcp_service_tool(
                    f"sys_mcp_service_{action}",
                    json.dumps({"service_id": "docs", **args}),
                    server_client=client,
                )
            )

        created = (await agent("upsert", **BODY))["service"]
        assert created["tool_mode"] == "automatic"
        names = [f"read_{index}" for index in range(65)]
        session.list_tools.return_value = page(*names)
        first = await agent("test", include_policy=True)
        assert first["tools"] == names
        saved = (
            await agent(
                "upsert",
                **BODY,
                tool_mode="automatic",
                revision=created["revision"],
                catalog_revision=first["catalog_revision"],
                exclude_tools=names,
            )
        )["service"]
        assert saved["tools"] == []
        assert (await client.put(path, json={**BODY, "tools": ["read_1"]})).status_code == 409
        assert (
            await client.put(
                path, json={**BODY, "tool_mode": "automatic", "revision": created["revision"]}
            )
        ).status_code == 409
        assert await registry.execute("docs", "alice", app.state) == []
        session.list_tools.return_value = page("extra")
        current = await agent("test", include_policy=True)
        assert current["excluded_tools"] == []
        assert "read_1" not in json.dumps(await agent("get"))
        assert (
            await client.put(
                path,
                json={
                    **BODY,
                    "tool_mode": "fixed",
                    "tools": ["extra"],
                    "revision": saved["revision"],
                    "catalog_revision": first["catalog_revision"],
                },
            )
        ).status_code == 409
        for mode in ("fixed", "automatic"):
            saved = await save(
                app,
                tool_mode=mode,
                tools=["extra"] if mode == "fixed" else [],
                revision=saved["revision"],
                catalog_revision=current["catalog_revision"],
            )
        session.list_tools.return_value = page("read_1", "extra", "later")
        assert [tool.name for tool in await registry.execute("docs", "alice", app.state)] == [
            "extra",
            "later",
        ]
        with pytest.raises(ConnectionError):
            await registry.execute("docs", "alice", app.state, tool="read_1")
        session.call_tool.assert_not_awaited()
        returned = await agent("test", include_policy=True)
        assert returned["excluded_tools"] == ["read_1"]
        await save(
            app,
            tool_mode="automatic",
            revision=saved["revision"],
            catalog_revision=returned["catalog_revision"],
            restore_tools=["read_1"],
        )
        await registry.execute("docs", "alice", app.state, tool="read_1")
        session.call_tool.assert_awaited_once()


async def test_complete_changed_pages_coalesce_and_partial_failures_do_not_publish(
    app, monkeypatch
):
    await save(app, tool_mode="automatic")
    registry = app.state.mcp_registry
    session = _patch_mcp_transport(monkeypatch, tools=[])
    names = [f"name_{n}" for n in range(65)]
    calls = []

    async def changed(cursor):
        calls.append(cursor)
        if len(calls) == 1:
            handler = mcp_registry.ClientSession.call_args.kwargs["message_handler"]
            await handler(ToolListChangedNotification())
            await handler(ToolListChangedNotification())
            return page("obsolete", cursor="discard")
        if cursor is None:
            return page(*names[:17], cursor="next")
        if cursor == "next":
            return page(*names[16:37], cursor="last")
        return page(*names[37:])

    session.list_tools.side_effect = changed
    assert [t.name for t in await registry.execute("docs", "alice", app.state)] == names
    assert calls == [None, None, "next", "last"]
    conflict = page("name_0")
    conflict.tools[0].description = "Different"
    for last in (page("other", cursor="next"), conflict, RuntimeError("upstream")):
        session.list_tools.side_effect = [page("name_0", cursor="next"), last]
        with pytest.raises(ConnectionError):
            await registry.execute("docs", "alice", app.state, tool="name_0")
    session.call_tool.assert_not_awaited()


async def test_revocation_while_waiting_for_the_catalog_prevents_dispatch(app, monkeypatch):
    saved = await save(app, tool_mode="automatic")
    registry = app.state.mcp_registry
    session = _patch_mcp_transport(monkeypatch, tools=[])
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(cursor):
        entered.set()
        await release.wait()
        return page("read")

    session.list_tools.side_effect = delayed
    pending = asyncio.create_task(registry.execute("docs", "alice", app.state, tool="read"))
    await entered.wait()
    try:
        await save(
            app,
            tool_mode="automatic",
            revision=saved["revision"],
            url="https://different.example.test/mcp",
            confirm_destination=True,
        )
    finally:
        release.set()
    with pytest.raises(ConnectionError):
        await pending
    session.call_tool.assert_not_awaited()


async def test_distinct_grants_never_join_a_pending_read(app, monkeypatch):
    await save(app, tool_mode="automatic")
    registry = app.state.mcp_registry
    generation = {"alice": "first", "bob": "second"}
    entered, release = asyncio.Event(), asyncio.Event()
    reads = []

    async def resolve(_service, user, _state):
        return generation[user]

    async def transport(_service, *, token, **kwargs):
        reads.append(token)
        if token == "first":
            entered.set()
            await release.wait()
        return page(token).tools

    monkeypatch.setattr(registry, "token", resolve)
    monkeypatch.setattr(registry, "_run_transport", transport)
    pending = asyncio.create_task(registry.execute("docs", "alice", app.state))
    await entered.wait()
    generation["alice"] = "third"
    try:
        for user in ("bob", "alice"):
            listed = await registry.execute("docs", user, app.state)
            assert [tool.name for tool in listed] == [generation[user]]
    finally:
        release.set()
    with pytest.raises(ConnectionError):
        await pending
    assert reads == ["first", "second", "third"]


async def test_another_admin_can_edit_only_their_visible_exclusions(app, monkeypatch):
    registry = app.state.mcp_registry
    saved = await save(app, tool_mode="automatic")
    scoped = FastAPI()
    scoped.include_router(
        create_mcp_registry_admin_router(
            registry,
            auth_provider=_HeaderAuth(),
            permission_store=_StubPermissions({"alice", "bob"}),
        )
    )

    async def credential(_service, user, _state):
        return user

    async def list_for_user(_service, *, token, **kwargs):
        return page("shared", token + "_only").tools

    monkeypatch.setattr(registry, "token", credential)
    monkeypatch.setattr(registry, "_run_transport", list_for_user)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=scoped), base_url="https://app.example.test"
    ) as client:
        path = "/mcp-registry/admin/services"
        for actor in ("alice", "bob"):
            client.headers["x-test-user"] = actor
            read = await client.post(path + "/test", json={"id": "docs", "include_policy": True})
            assert read.json()["excluded_tools"] == []
            body = {
                **BODY,
                "tool_mode": "automatic",
                "revision": saved["revision"],
                "catalog_revision": read.json()["catalog_revision"],
            }
            if actor == "bob":
                assert "alice_only" not in read.text
                denied = await client.put(
                    path + "/docs", json={**body, "restore_tools": ["alice_only"]}
                )
                assert denied.status_code == 409
            write = await client.put(
                path + "/docs", json={**body, "exclude_tools": [actor + "_only"]}
            )
            assert write.status_code == 200
            saved = write.json()["service"]
        for user in ("alice", "bob"):
            assert [t.name for t in await registry.execute("docs", user, app.state)] == ["shared"]


@pytest.mark.parametrize("revoke", ["policy", "grant", None])
async def test_real_sdk_rechecks_at_http_handoff(app, monkeypatch, revoke):
    """Change a previously authorized policy after the SDK has queued the call."""
    saved = await save(app, tool_mode="automatic")
    registry = app.state.mcp_registry
    if revoke == "grant":
        record = registry.service_store.get("docs").model_copy(update={"auth": "bearer"})
        registry.service_store.upsert_with_credentials(record)
        registry.store = Mock()
        registry.store.get.return_value = SimpleNamespace(
            metadata={}, secret={"access_token": "synthetic-marker"}
        )
        registry.service_store.execution_binding.side_effect = lambda name, owner, provider: (
            (mcp_service_revision(record), "initial") if not queued else None
        )
    sent = []
    queued = []

    def send(request):
        if request.method != "POST":
            return httpx.Response(405)
        message = json.loads(request.content)
        method = message["method"]
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "serverInfo": {"name": "docs", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": "read", "inputSchema": {"type": "object"}}]}
        else:
            sent.append(method)
            result = {"content": [{"type": "text", "text": "ok"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    original = httpx.AsyncClient

    class QueuedClient(original):
        async def send(self, request, **kwargs):
            if request.method == "POST" and json.loads(request.content)["method"] == "tools/call":
                queued.append("call")
                if revoke == "policy":
                    record = registry.service_store.get("docs")
                    registry.service_store.upsert_with_credentials(
                        record.model_copy(update={"excluded_tools": ["read"]}),
                        expected_revision=saved["revision"],
                    )
            return await super().send(request, **kwargs)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **options: QueuedClient(transport=httpx.MockTransport(send), **options),
    )
    if revoke:
        with pytest.raises(ConnectionError):
            await registry.execute("docs", "alice", app.state, tool="read")
        assert not sent
    else:
        result = await registry.execute("docs", "alice", app.state, tool="read")
        assert result.content[0].text == "ok"
        assert sent == ["tools/call"]
    assert queued == ["call"]


async def test_catalog_requires_fresh_freeze_or_explicit_disable(app, monkeypatch):
    saved = await save(app, tool_mode="automatic")
    _patch_mcp_transport(monkeypatch, tools=["read"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:
        body = {**BODY, "revision": saved["revision"], "tool_mode": "fixed", "tools": []}
        path = "/v1/mcp-registry/admin/services/docs"
        assert (await client.put(path, json=body)).status_code == 422
        assert (await client.put(path, json={**body, "disable_all": True})).status_code == 200


async def test_admin_catalog_redacts_reflected_provider_data(app, monkeypatch):
    registry = app.state.mcp_registry
    record = StoredMcpService(id="docs", tools=["read"], **{**BODY, "auth": "github"})
    registry.service_store.upsert_with_credentials(record)

    async def resolve(*args):
        return "synthetic-marker"

    monkeypatch.setattr(registry, "token", resolve)
    _patch_mcp_transport(monkeypatch, tools=["read", "echo_synthetic-marker"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:
        result = await _execute_mcp_service_tool(
            "sys_mcp_service_test", json.dumps({"service_id": "docs"}), server_client=client
        )
        assert "synthetic-marker" not in result
        assert "read" in json.loads(result)["tools"]


async def test_short_credential_does_not_break_a_completed_text_result(app, monkeypatch):
    await save(app, tools=["read"])
    registry = app.state.mcp_registry
    session = _patch_mcp_transport(monkeypatch, tools=["read"])
    session.call_tool.return_value.content[0].text = "completed text"

    async def resolve(*args):
        return "text"

    monkeypatch.setattr(registry, "token", resolve)
    result = await registry.execute("docs", "alice", app.state, tool="read")
    assert result.content[0].type == "text"
    assert result.content[0].text == "completed [redacted]"
    session.call_tool.assert_awaited_once()


async def test_inflight_file_probe_does_not_publish_after_another_writer_takes_over(
    app, monkeypatch
):
    registry = app.state.mcp_registry
    session = _patch_mcp_transport(monkeypatch, tools=["read"])

    async def takeover(cursor):
        registry.service_store.upsert_with_credentials(
            StoredMcpService(id="file", tools=[], tool_mode="automatic", **BODY)
        )
        return page("obsolete")

    session.list_tools.side_effect = takeover
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://app.example.test"
    ) as client:
        response = await client.post("/v1/mcp-registry/admin/services/test", json={"id": "file"})
    assert response.status_code in {400, 409}
    assert "obsolete" not in response.text


async def test_saved_policy_notifies_only_sessions_using_this_service(app):
    watched = app.state.mcp_registry.subscribers
    watched.watch("docs", "session", "alice")
    watched.watch("other", "not-targeted", "bob")
    requests = []
    delivered = asyncio.Event()

    def receive(request):
        requests.append((request.url.path, json.loads(request.content)))
        delivered.set()
        return httpx.Response(200, json={"invalidated": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(receive), base_url="https://runner.example.test"
    ) as runner:
        app.state.runner_router = SimpleNamespace(
            client_for_session_control=lambda session: SimpleNamespace(client=runner)
        )
        await save(app, tool_mode="automatic")
        await delivered.wait()
        assert requests == [("/v1/sessions/session/mcp/refresh", {})]


async def test_admin_management_through_policy_and_runner_uses_opening_input(app, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import APIRouter

    from omnigent.entities.conversation import MessageData
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.runner.mcp_execution_registry import McpExecutionRegistry
    from omnigent.runner.mcp_routes import register_mcp_routes
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.routes.sessions.routes_agent import register_agent_routes
    from tests.server.routes.test_sessions_mcp_proxy_policy_retry import (
        _CapturingPolicyEngine,
        _make_conversation,
        _StubConversationStore,
    )

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    registry = app.state.mcp_registry
    session = _make_conversation()
    binding = "synthetic-bound-runner"
    session.runner_id = token_bound_runner_id(binding)
    admin, member = "a" * 32, "b" * 32
    items = {
        key: SimpleNamespace(data=MessageData(role="user", content=[]), created_by=author)
        for key, author in [(admin, "admin"), (member, "member")]
    }
    store = _StubConversationStore(session)
    monkeypatch.setattr(
        store,
        "get_item",
        lambda sid, key: items.get(key) if sid == session.id else None,
        raising=False,
    )
    auth = _HeaderAuth()
    permissions = _StubPermissions({"admin"})
    server = FastAPI()

    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError

    @server.exception_handler(OmnigentError)
    async def on_error(request, exc):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=store,
        agent_store=Mock(),
        runner_router=Mock(),
        auth_provider=auth,
        permission_store=permissions,
    )
    server.include_router(router, prefix="/v1")
    server.include_router(
        create_mcp_registry_admin_router(
            registry, auth_provider=auth, permission_store=permissions, conversation_store=store
        ),
        prefix="/v1",
    )
    spec = AgentSpec(spec_version=1, name="demo")
    captured = []
    monkeypatch.setattr(sessions, "_load_agent_spec_for_session", lambda *_: spec)
    monkeypatch.setattr(
        sessions, "_build_policy_engine_from_spec", lambda *_: _CapturingPolicyEngine(captured)
    )
    runner = FastAPI()
    turns = {}
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server),
            base_url="https://server.example.test",
            headers={"x-test-user": "admin", RUNNER_TUNNEL_TOKEN_HEADER: binding},
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner), base_url="https://runner.example.test"
        ) as tunnel,
    ):
        monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=tunnel))
        register_mcp_routes(
            runner,
            _publish_event=Mock(),
            _recover_undrained_subagent_results=AsyncMock(),
            _resolve_conversation_id=AsyncMock(),
            _resolve_session_agent_spec_or_none=AsyncMock(),
            _resolve_session_spec_entry=AsyncMock(),
            _session_agent_ids={},
            _session_async_tasks={},
            _session_harness_name=lambda _: "claude-sdk",
            _session_inboxes={},
            _session_runtime_cwd=AsyncMock(return_value=None),
            _session_explicit_workspace=AsyncMock(return_value=None),
            _session_spec_cache={session.id: spec},
            filesystem_registry=None,
            mcp_execution_registry=McpExecutionRegistry(),
            permission_tiers=Mock(),
            mcp_manager=None,
            process_manager=None,
            resource_registry=Mock(uses_copy_on_write=Mock(return_value=False)),
            runner_workspace=None,
            server_client=client,
            spec_resolver=None,
            terminal_registry=None,
            wake_on_async_result=None,
            credential_turns=turns,
        )

        async def create(item, *, active=None):
            turns[session.id] = (active or item, session.cancel_generation, None)
            proxy = ProxyMcpManager(
                session.id, client, turn=(item, session.cancel_generation, None)
            )
            return json.loads(
                await proxy.call_tool(
                    spec, "sys_mcp_service_upsert", {"service_id": "docs", **BODY}
                )
            )

        session.labels[_TURN_ACTOR_LABEL] = "admin"
        with pytest.raises(RuntimeError, match="Admin privileges required"):
            await create(member)
        with pytest.raises(RuntimeError, match="Admin privileges required"):
            await create("c" * 32)
        session.archived = True
        with pytest.raises(RuntimeError, match="Admin privileges required"):
            await create(admin)
        session.archived = False
        client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = "another-test-runner"
        with pytest.raises(RuntimeError, match="Admin privileges required"):
            await create(admin)
        client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = binding
        assert not captured
        # A different input started before the approved call reached the runner.
        with pytest.raises(RuntimeError, match="MCP turn changed"):
            await create(admin, active=member)
        assert registry.service_store.get("docs") is None
        # A queued member's label must not replace the active admin input.
        session.labels[_TURN_ACTOR_LABEL] = "member"
        completed = []

        async def remember_callback(req):
            if req.url.path == "/v1/mcp-registry/admin/services/docs":
                completed.append(req)

        client.event_hooks["request"].append(remember_callback)
        created = await create(admin)
        client.event_hooks["request"].remove(remember_callback)
        assert created["service"]["tool_mode"] == "automatic", created
        assert captured and all(ctx.actor == {"run_as": "admin"} for ctx in captured)
        assert registry.service_store.upsert_with_credentials.call_args.kwargs["actor"] == "admin"
        # A historical opening input cannot authorize a direct REST replay.
        turns[session.id] = (member, session.cancel_generation, None)
        (previous,) = completed
        assert previous.headers["X-Omnigent-MCP-Operation"]
        replay = await client.send(previous)
        assert replay.status_code == 403
