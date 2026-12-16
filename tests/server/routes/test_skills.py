"""Unified discovery authorizes either a session editor or the host owner."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_MEMORY_IMPORT_SKILL,
    CAP_SKILL_INVENTORY,
    CAP_WORKFLOWS,
    HostHelloFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    decode_host_frame,
)
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.skills import HostSkillDiscovery
from omnigent.memory_availability import without_memory_tools
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import FeatureFlags, resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.server.routes.skills import create_skills_router
from omnigent.spec.skill_sources import resolve_session_skills
from omnigent.spec.types import SkillSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.budgets import budget
from tests.server.helpers import build_agent_bundle


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        if request.headers.get("x-test-purpose") == "runner":
            request.state.auth_purpose = "runner"
        return request.headers.get("x-test-user")


@pytest.fixture
def skills_app(db_uri: str, tmp_path: Path):
    registry = HostRegistry()
    hosts = HostStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put("bundle", build_agent_bundle("menu-test"))
    agent = agents.create(
        "735f0aa173274531aaf7eb203ca4aa31", name="menu-test", bundle_location="bundle"
    )
    conv = conversations.create_conversation(
        agent_id=agent.id,
        host_id="a828988dc0b441fb8d04dad3761773b9",
        workspace="/actual/workspace",
        sub_agent_name="child",
    )
    permissions.ensure_user("owner")
    permissions.ensure_user("reader")
    permissions.ensure_user("editor")
    permissions.grant("owner", conv.id, LEVEL_OWNER)
    permissions.grant("reader", conv.id, LEVEL_READ)
    permissions.grant("editor", conv.id, LEVEL_EDIT)
    conn = registry.register(
        "a828988dc0b441fb8d04dad3761773b9",
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="host"),
        owner="owner",
    )
    app = FastAPI()
    app.state.host_store = hosts
    app.state.agent_cache = AgentCache(artifacts, tmp_path / "cache")
    app.state.agent_store = agents
    app.state.conversation_store = conversations
    app.state.permission_store = permissions
    app.state.feature_flags = FeatureFlags()
    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        host_registry=registry,
        auth_provider=_Auth(),
        permission_store=permissions,
    )
    app.include_router(router, prefix="/v1")
    app.include_router(
        create_skills_router(
            registry,
            hosts,
            conversations,
            agent_store=agents,
            agent_cache=app.state.agent_cache,
            auth_provider=_Auth(),
            permission_store=permissions,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    return app, registry, conn, conv, agent, hosts


@pytest.fixture
def presession_app(skills_app):
    _, _, conn, _, _, hosts = skills_app
    hosts.upsert_on_connect(conn.host_id, "host", "owner")
    return skills_app


async def test_skill_inventory_authorizes_the_owned_host_and_session(presession_app):
    app, _, conn, shared_session, agent, _ = presession_app
    conn.hello.capabilities = [CAP_SKILL_INVENTORY]
    app.state.runner_tunnel_tokens = None
    runner_credential = "fixture-runner-credential"
    conversations = app.state.conversation_store
    session = conversations.create_conversation(
        agent_id=agent.id, host_id=conn.host_id, workspace="/opt/work/inventory"
    )
    app.state.permission_store.grant("owner", session.id, LEVEL_OWNER)
    for item in (session, shared_session):
        assert conversations.set_runner_id(item.id, token_bound_runner_id(runner_credential))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("192.0.2.10", 1234)),
        base_url="http://test",
    ) as client:
        endpoint = f"/v1/sessions/{session.id}/skill-inventory"
        params = {"harness": "codex-native"}
        headers = {
            "x-test-user": "owner",
            ORCHESTRATION_SOURCE_HEADER: session.id,
            RUNNER_TUNNEL_TOKEN_HEADER: runner_credential,
        }
        shared = await client.get(
            f"/v1/sessions/{shared_session.id}/skill-inventory",
            params=params,
            headers={**headers, ORCHESTRATION_SOURCE_HEADER: shared_session.id},
        )
        assert shared.status_code == 403
        forbidden = await client.get(
            "/v1/skill-inventory", params={"host_id": conn.host_id}, headers=headers
        )
        assert forbidden.status_code == 403
        runner = await client.get(
            "/v1/skill-inventory",
            params={"host_id": conn.host_id},
            headers={"x-test-user": "owner", "x-test-purpose": "runner"},
        )
        assert runner.status_code == 403
        switched = await client.get("/v1/sessions/other/skill-inventory", headers=headers)
        assert switched.status_code == 403
        assert conn.outbound_queue.empty()
        task = asyncio.create_task(client.get(endpoint, params=params, headers=headers))
        outbound = asyncio.create_task(conn.outbound_queue.get())
        try:
            done, _ = await asyncio.wait(
                (task, outbound), timeout=budget(2), return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                response = task.result()
                pytest.fail(
                    f"Inventory returned {response.status_code} before the host replied: "
                    f"{response.text}"
                )
            assert outbound in done, "Inventory did not send a frame to the host"
            frame = decode_host_frame(outbound.result().data)
            assert isinstance(frame, HostSkillsFrame)
            assert frame.inventory_projects == {"session-workspace": [session.workspace]}
            conn.pending_skills[frame.request_id].set_result(
                HostSkillsResultFrame(
                    frame.request_id,
                    "ok",
                    inventory=[
                        {
                            "name": name,
                            "path": f"/opt/work/fixture/{name}",
                            "readers": readers,
                            "scope": "project",
                            "project_ids": ["session-workspace"],
                            "status": "ready",
                        }
                        for name, readers in (("shared", ["codex", "pi"]), ("other", ["pi"]))
                    ],
                )
            )
            assert [item["name"] for item in (await task).json()["items"]] == ["shared"]
        finally:
            outbound.cancel()
            task.cancel()
            await asyncio.gather(outbound, task, return_exceptions=True)
    assert not conn.pending_skills


@pytest.mark.parametrize("user", ["owner", "editor"])
@pytest.mark.parametrize("acknowledged", [True, False])
@pytest.mark.parametrize(
    "workflows_enabled,host_supports_workflows", [(False, True), (True, True), (True, False)]
)
async def test_session_catalog_needs_no_runner_and_allows_shared_editors(
    skills_app,
    user: str,
    acknowledged: bool,
    workflows_enabled: bool,
    host_supports_workflows: bool,
) -> None:
    app, _, conn, conv, agent, _ = skills_app
    conn.hello.capabilities = [CAP_WORKFLOWS] if host_supports_workflows else []
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "workflows" if workflows_enabled else "-workflows"}
    )
    assert conv.runner_id is None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get("/v1/skills", params={"session_id": conv.id}, headers={"x-test-user": user})
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.workflows_enabled is (workflows_enabled and host_supports_workflows)
        assert (
            frame.session_id,
            frame.path,
            frame.agent_id,
            frame.agent_version,
            frame.sub_agent_name,
        ) == (conv.id, conv.workspace, agent.id, str(agent.version), "child")
        warning = "Codex plugin skills unavailable: `codex plugin list` exited 1"
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(
                frame.request_id,
                "ok",
                skills=[{"name": "child-review", "description": "Review"}],
                session_id=conv.id if acknowledged else None,
                warnings=[warning],
            )
        )
        response = await task
    assert response.status_code == (200 if acknowledged else 502)
    if acknowledged:
        assert response.json() == {
            "skills": [{"name": "child-review", "description": "Review", "display_name": None}],
            "warnings": [warning],
        }
    else:
        assert "update the host" in response.json()["detail"]
    assert not conn.pending_skills


@pytest.mark.parametrize("user,status", [("reader", 403), ("stranger", 404), (None, 401)])
async def test_unauthorized_session_does_not_send_discovery(
    skills_app, user: str | None, status: int
) -> None:
    app, _, conn, conv, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={"session_id": conv.id},
            headers={"x-test-user": user} if user else {},
        )
    assert response.status_code == status
    assert conn.outbound_queue.empty()
    assert not conn.pending_skills


@pytest.mark.parametrize("allow_pending", [None, "true"])
async def test_only_opted_in_picker_requests_bound_the_host_wait(presession_app, allow_pending):
    app, _, conn, _, _, _ = presession_app
    params = {"host_id": conn.host_id, "harness": "claude-native", "path": "~"}
    if allow_pending is not None:
        params["allow_pending"] = allow_pending
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        request = asyncio.create_task(
            client.get("/v1/skills", params=params, headers={"x-test-user": "owner"})
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.allow_pending is (allow_pending == "true")
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(frame.request_id, "ok")
        )
        assert (await request).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"host_id": "other-host"},
        {"path": "/other"},
        {"harness": "codex-native"},
        {"agent_id": "other-agent"},
    ],
)
async def test_session_target_cannot_be_overridden(skills_app, overrides: dict[str, str]) -> None:
    app, _, conn, conv, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={"session_id": conv.id, **overrides},
            headers={"x-test-user": "editor"},
        )
    assert response.status_code == 422
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize("skill_filter", ["all", "none", ["allowed"]])
@pytest.mark.parametrize(
    "workflows_enabled,host_supports_workflows", [(False, True), (True, True), (True, False)]
)
@pytest.mark.parametrize("memory_on", [False, True])
@pytest.mark.parametrize("host_ships_memory_skill", [True, False], ids=["host", "older-host"])
async def test_presession_catalog_matches_filtered_invocations(
    presession_app,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skill_filter: str | list[str],
    workflows_enabled: bool,
    host_supports_workflows: bool,
    memory_on: bool,
    host_ships_memory_skill: bool,
) -> None:
    app, _, conn, _, agent, _ = presession_app
    conn.hello.capabilities = [
        *([CAP_WORKFLOWS] if host_supports_workflows else []),
        # An older host's runner has no import-memory skill to load.
        *([CAP_MEMORY_IMPORT_SKILL] if host_ships_memory_skill else []),
    ]
    memory_listed = memory_on and host_ships_memory_skill
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "workflows" if workflows_enabled else "-workflows"}
    )
    app.state.memory_available = lambda: memory_on
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    for name in ("bundled", "hidden", "allowed", "denied", "save-workflow"):
        directory = tmp_path / ".claude" / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Host {name}\n---\nInstructions\n"
        )
    loaded = app.state.agent_cache.load(agent.id, agent.bundle_location)
    spec = replace(
        loaded.spec,
        skills_filter=skill_filter,
        skills=[
            SkillSpec(name="bundled", description="Bundled precedence", content="Instructions"),
            SkillSpec(name="workflow", description="Custom workflow", content="Instructions"),
            SkillSpec(
                name="hidden", description="Hidden", content="Instructions", user_invocable=False
            ),
        ],
    )
    monkeypatch.setattr(app.state.agent_cache, "load", lambda *a, **kw: SimpleNamespace(spec=spec))
    from omnigent.server.routes.builtin_agents import _to_agent_object as builtin_agent_object
    from omnigent.server.routes.sessions.routes_permissions import (
        _to_agent_object as session_agent_object,
    )

    builtin = builtin_agent_object(agent, app.state.agent_cache)
    session = session_agent_object(agent, app.state.agent_cache, mcp_servers_editable=True)
    assert [s.name for s in builtin.skills] == ["bundled", "workflow"]
    assert [s.name for s in session.skills] == ["bundled", "workflow"]
    # `skills: none` runs claude-sdk with no setting sources, so /mcp hides user servers.
    assert builtin.loads_user_settings is session.loads_user_settings is (skill_filter != "none")
    discovery = HostSkillDiscovery(
        lambda _: pytest.fail("Pre-session discovery needs no bundle fetch")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills",
                params={
                    "host_id": conn.host_id,
                    "path": str(tmp_path),
                    "harness": "omnigent",
                    "agent_id": agent.id,
                },
                headers={"x-test-user": "owner"},
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.skills_filter == skill_filter
        assert frame.agent_version == str(agent.version)
        catalog = discovery.discover(frame, tmp_path)
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(
                frame.request_id,
                "ok",
                skills=catalog,
                agent_id=frame.agent_id,
            )
        )
        response = await task
    assert response.status_code == 200
    # Without memory on the server, the runner's copy of the spec has the memory group off.
    expected = resolve_session_skills(
        spec if memory_listed else without_memory_tools(spec),
        (tmp_path,),
        None,
        workflows_enabled=workflows_enabled and host_supports_workflows,
    )
    assert response.json()["skills"] == [
        {"name": s.name, "description": s.description, "display_name": s.display_name}
        for s in expected
    ]
    names = [s["name"] for s in response.json()["skills"]]
    assert ("import-memory" in names) is memory_listed
    assert "hidden" not in set(names)
    assert response.json()["warnings"] == []


async def test_agent_object_without_loadable_bundle_keeps_user_settings(
    presession_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _, _, agent, _ = presession_app

    def fail_load(*args: object, **kwargs: object) -> object:
        raise RuntimeError("bundle unavailable")

    monkeypatch.setattr(app.state.agent_cache, "load", fail_load)
    from omnigent.server.routes.builtin_agents import _to_agent_object as builtin_agent_object
    from omnigent.server.routes.sessions.routes_permissions import (
        _to_agent_object as session_agent_object,
    )

    for agent_object in (
        builtin_agent_object(agent, app.state.agent_cache),
        session_agent_object(agent, app.state.agent_cache, mcp_servers_editable=True),
    ):
        # Without the spec, `skills: none` can't be told apart, so /mcp keeps user servers.
        assert agent_object.loads_user_settings is True
        assert agent_object.harness is None
        assert agent_object.mcp_servers == []
        assert agent_object.skills == []


async def test_presession_discovery_rejects_private_agent(
    presession_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, conn, conv, agent, hosts = presession_app
    private = replace(agent, session_id=conv.id)
    monkeypatch.setattr(app.state.agent_store, "get", lambda _: private)
    other_host = "cafc32c79cdf4b55b786c1692e9e6c30"
    hosts.upsert_on_connect(other_host, "other", "stranger")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={
                "host_id": other_host,
                "path": "/repo",
                "harness": "claude-sdk",
                "agent_id": private.id,
            },
            headers={"x-test-user": "stranger"},
        )
    assert response.status_code == 404
    assert conn.outbound_queue.empty()


async def test_presession_discovery_requires_host_to_apply_agent_filter(presession_app) -> None:
    app, _, conn, _, agent, _ = presession_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills",
                params={
                    "host_id": conn.host_id,
                    "path": "/repo",
                    "harness": "claude-sdk",
                    "agent_id": agent.id,
                },
                headers={"x-test-user": "owner"},
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(frame.request_id, "ok")
        )
        response = await task
    assert response.status_code == 502
    assert "update the host" in response.json()["detail"]


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"session_id": ""},
        {"host_id": "host"},
        {"host_id": "host", "path": "/repo"},
        {"harness": "claude-native", "path": "/repo"},
    ],
)
async def test_discovery_requires_one_complete_target(skills_app, params: dict[str, str]) -> None:
    app, _, conn, _, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/skills", params=params, headers={"x-test-user": "owner"})
    assert response.status_code == 422
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize(
    "token_host,expired,token,status",
    [
        ("a828988dc0b441fb8d04dad3761773b9", False, "valid", 200),
        ("661d72bbf63a42869a578d9de596577f", False, "valid", 401),
        ("a828988dc0b441fb8d04dad3761773b9", True, "valid", 401),
        ("a828988dc0b441fb8d04dad3761773b9", False, "invalid", 401),
    ],
)
async def test_managed_host_bundle_token_is_bound_to_session_host(
    skills_app, token_host: str, expired: bool, token: str, status: int
) -> None:
    app, _, _, conv, agent, hosts = skills_app
    hosts.register_managed_host(
        host_id=token_host,
        name="sandbox",
        user_id="owner",
        token="valid",
        provider="modal",
        sandbox_id="sandbox",
        token_expires_at=int(time.time()) + (-60 if expired else 3600),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/v1/sessions/{conv.id}/agent/contents", headers={MANAGED_HOST_TOKEN_HEADER: token}
        )
    assert response.status_code == status
    if status == 200:
        assert response.headers["X-Agent-Id"] == agent.id
        assert response.headers["X-Agent-Version"] == str(agent.version)
        assert response.headers["Cache-Control"] == "no-store"


async def test_session_skills_returns_live_acp_agent_commands(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /v1/skills?session_id=... attaches live ACP agent_commands from the bound runner."""
    registry = HostRegistry()
    hosts = HostStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put(
        "bundle-ag",
        build_agent_bundle(
            "ag-acp-menu",
            executor={"type": "omnigent", "config": {"harness": "ag-acp"}},
            include_llm=False,
        ),
    )
    agent = agents.create(
        "735f0aa173274531aaf7eb203ca4aa32", name="ag-acp-menu", bundle_location="bundle-ag"
    )
    conv = conversations.create_conversation(
        agent_id=agent.id,
        host_id="a828988dc0b441fb8d04dad3761773b8",
        workspace="/opt/work/project",
    )
    permissions.ensure_user("owner")
    permissions.grant("owner", conv.id, LEVEL_OWNER)
    conn = registry.register(
        "a828988dc0b441fb8d04dad3761773b8",
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="host"),
        owner="owner",
    )

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/sessions/{conv.id}/available-commands":
            return httpx.Response(
                200,
                json={
                    "commands": [
                        {"name": "compact", "description": "Compact now"},
                        {"name": "plan", "description": "Plan work"},
                    ]
                },
            )
        return httpx.Response(404)

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )
    fake_runner_router = SimpleNamespace()
    from omnigent.server.routes import sessions as sessions_facade

    monkeypatch.setattr(
        sessions_facade,
        "_get_runner_client",
        AsyncMock(return_value=runner_client),
    )

    app = FastAPI()
    app.include_router(
        create_skills_router(
            registry,
            hosts,
            conversations,
            agent_store=agents,
            agent_cache=AgentCache(artifacts, tmp_path / "cache"),
            auth_provider=_Auth(),
            permission_store=permissions,
            runner_router=fake_runner_router,
        ),
        prefix="/v1",
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            task = asyncio.create_task(
                client.get(
                    "/v1/skills",
                    params={"session_id": conv.id},
                    headers={"x-test-user": "owner"},
                )
            )
            frame = decode_host_frame(
                (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
            )
            assert isinstance(frame, HostSkillsFrame)
            conn.pending_skills[frame.request_id].set_result(
                HostSkillsResultFrame(
                    frame.request_id,
                    "ok",
                    skills=[{"name": "audit", "description": "Audit a doc"}],
                    session_id=conv.id,
                    agent_id=agent.id,
                )
            )
            response = await task
    finally:
        await runner_client.aclose()

    assert response.status_code == 200
    assert response.json() == {
        "skills": [{"name": "audit", "description": "Audit a doc", "display_name": None}],
        "warnings": [],
        "agent_commands": [
            {"name": "compact", "description": "Compact now"},
            {"name": "plan", "description": "Plan work"},
        ],
    }

    from omnigent.server.routes.skills import SkillsResponse

    schema_props = SkillsResponse.model_json_schema(mode="serialization")["properties"]
    assert {"skills", "warnings", "agent_commands"}.issubset(schema_props)
