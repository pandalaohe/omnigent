"""Session route resolution and layered text at the init composition seam."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import text as sa_text

from omnigent.entities import Conversation
from omnigent.server.instruction_layers import session_instructions_text
from omnigent.server.runner_session_init import RunnerSessionInitializer
from omnigent.spec import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.global_instructions_store.sqlalchemy_store import (
    SqlAlchemyGlobalInstructionsStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_harness_override import _stub_runner_client
from tests.server.routes.test_project_collaboration_routes import _build_app


@pytest.fixture
def instructions(db_uri, monkeypatch):
    store = SqlAlchemyGlobalInstructionsStore(db_uri)
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_global_instructions_store", lambda: store
    )
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_agent_store",
        lambda: SimpleNamespace(
            get=lambda agent_id: SimpleNamespace(
                id=agent_id, bundle_location="bundle", operator_authored=False, name="Custom agent"
            )
        ),
    )
    spec = AgentSpec(spec_version=1, name="Custom agent", spawn=True)
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_agent_cache",
        lambda: SimpleNamespace(load=lambda *args, **kwargs: SimpleNamespace(spec=spec)),
    )
    store.save("S", created_by=None)
    store.save("A", created_by=None, scope="agent", agent_key="codex")
    store.save("H", created_by=None, scope="host", host_id="host-a")
    store.save("Parent", created_by=None, scope="parent")
    store.save("Child", created_by=None, scope="child")
    return store


def conversation(**overrides):
    return Conversation(
        id="session-a",
        agent_id="agent-a",
        created_at=1,
        updated_at=1,
        root_conversation_id="session-a",
        harness_override="native-codex",
        host_id="host-a",
        runner_id="runner-a",
        workspace="/opt/work/project",
        **overrides,
    )


@pytest.mark.asyncio
async def test_standing_approval_is_last_with_and_without_shared_layers(instructions, monkeypatch):
    conv = conversation()
    text = await session_instructions_text(conv, standing_approval_resolver=lambda _: "Pass")
    assert text == "S\n\nA\n\nH\n\nParent\n\nPass"
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_global_instructions_store", lambda: None
    )
    assert (
        await session_instructions_text(conv, standing_approval_resolver=lambda _: "Pass")
        == "Pass"
    )
    assert await session_instructions_text(conv) is None


@pytest.mark.asyncio
async def test_session_choice_line_is_injected_with_blank_parent_layer(instructions):
    from omnigent.server.instruction_layers import InstructionRoute, route_session_text
    from omnigent.server.session_choice import generated_line, parse_session_choice

    instructions.save("", created_by=None, scope="parent")
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [
                {"id": "design", "label": "Design", "definition": "Visual work."},
                {"id": "implementation", "label": "Implementation"},
            ],
        }
    )
    line = generated_line(settings)
    route = InstructionRoute(
        "host-a", "codex", "codex-native", AgentSpec(spec_version=1, spawn=True)
    )
    text = route_session_text(instructions, route, has_parent=False, choice_line=line)
    assert text.count("Session choice:") == 1
    assert "work_type=<design|implementation>" in text
    assert "Design: design=new direction." in text
    assert "Build: implementation=approved work." in text
    assert "Visual work." not in text
    assert "Scoped limits:" not in text
    assert "Quota:" not in text


def test_generated_choice_hint_covers_nine_live_ids_within_budget():
    from omnigent.server.session_choice import generated_line, parse_session_choice

    ids = [
        "design",
        "small-design",
        "implementation",
        "debug",
        "review",
        "research",
        "mechanical",
        "security",
        "writing",
    ]
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [
                {"id": work_id, "label": work_id, "definition": "verbose routing prose"}
                for work_id in ids
            ],
        }
    )
    line = generated_line(settings)
    assert len(line) == 592
    assert "|".join(ids) in line
    assert "verbose routing prose" not in line
    for fragment in (
        "Design: design=new direction, small-design=one slice.",
        "Build: implementation=approved work, mechanical=specified fix.",
        "Investigate: debug=unknown defect, research=open investigation/audit.",
        "Review: review=code.",
        "Create: writing=prose.",
        "Security: security=audits/testing.",
    ):
        assert fragment in line


def test_generated_choice_hint_glosses_multimodal_within_budget():
    from omnigent.server.session_choice import generated_line, parse_session_choice

    live_ids = [
        "design",
        "frontend",
        "modeling",
        "multimodal",
        "explore",
        "implementation",
        "mechanical",
        "debug",
        "research",
        "review",
        "security",
        "small-design",
        "writing",
    ]
    live_settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": work_id, "label": work_id} for work_id in live_ids],
        }
    )
    live_line = generated_line(live_settings)
    assert len(live_line) <= 600
    for expected in (
        "Design: design=new direction, small-design=one slice.",
        "Build: implementation=approved work, mechanical=specified fix.",
        "Investigate: debug=unknown defect, research=open investigation/audit.",
        "Media: multimodal=video/audio/image analysis.",
    ):
        assert expected in live_line

    ten_ids = [
        "design",
        "small-design",
        "implementation",
        "debug",
        "review",
        "research",
        "mechanical",
        "security",
        "writing",
        "multimodal",
    ]
    ten_line = generated_line(
        parse_session_choice(
            {"enabled": True, "workTypes": [{"id": w, "label": w} for w in ten_ids]}
        )
    )
    assert len(ten_line) <= 600
    for expected in (
        "Media: multimodal=video/audio/image analysis.",
        "Review: review=code.",
        "Read sys_session_choice_read for remaining types/diagnostics.",
    ):
        assert expected in ten_line

    focused_settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [
                {"id": "research", "label": "Research"},
                {"id": "multimodal", "label": "Multimodal"},
            ],
        }
    )
    focused_line = generated_line(focused_settings)
    assert len(focused_line) <= 600
    assert "Investigate: research=open investigation/audit." in focused_line
    assert "Media: multimodal=video/audio/image analysis." in focused_line


def test_generated_choice_hint_bounds_24_long_ids_at_600_chars():
    import random

    from omnigent.server.session_choice import generated_line, parse_session_choice

    long_ids = [f"work-type-long-identifier-{i:02d}-xyz" for i in range(24)]
    assert all(len(work_id) == 32 for work_id in long_ids)
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": work_id, "label": work_id} for work_id in long_ids],
        }
    )
    line = generated_line(settings)
    assert len(line) <= 600
    assert "sys_session_choice_read" in line
    marker_start = line.index("work_type=<") + len("work_type=<")
    marker_end = line.index(">", marker_start)
    rendered_tokens = line[marker_start:marker_end].split("|")
    assert rendered_tokens[-1] == "..."
    assert len(rendered_tokens) > 1
    assert all(token in long_ids for token in rendered_tokens[:-1])

    # Boundary case where full_header + FULL_TAIL == 600 but group hint overflows
    # into MORE_TAIL (1 char longer): must reserve MORE_TAIL before taking group branch.
    boundary_ids = [
        "design",
        *[f"boundary-work-type-id-num-{i:02d}-xyz" for i in range(10)],
        "boundary-tail-21chars",
    ]
    assert all(len(work_id) == 32 for work_id in boundary_ids[1:-1])
    assert len(boundary_ids[-1]) == 21
    boundary_line = generated_line(
        parse_session_choice(
            {
                "enabled": True,
                "workTypes": [{"id": work_id, "label": work_id} for work_id in boundary_ids],
            }
        )
    )
    assert len(boundary_line) <= 600
    assert "sys_session_choice_read" in boundary_line

    mixed_ids = [
        "design",
        "small-design",
        "implementation",
        "debug",
        "review",
        "research",
        "mechanical",
        "security",
        "writing",
        *[f"custom-work-type-long-id-{i:02d}-abcd" for i in range(15)],
    ]
    mixed_settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": work_id, "label": work_id} for work_id in mixed_ids],
        }
    )
    mixed_line = generated_line(mixed_settings)
    assert len(mixed_line) <= 600
    assert "sys_session_choice_read" in mixed_line

    # Randomized configurations across 1..24 work types and lengths 1..32 stay <= 600 chars.
    known_ids = [
        "design",
        "small-design",
        "implementation",
        "debug",
        "review",
        "research",
        "mechanical",
        "security",
        "writing",
    ]
    rng = random.Random(26019)
    for case_idx in range(200):
        count = rng.randint(1, 24)
        ids: list[str] = []
        seen: set[str] = set()
        for slot in range(count):
            if rng.random() < 0.3:
                candidate = rng.choice(known_ids)
                if candidate not in seen:
                    ids.append(candidate)
                    seen.add(candidate)
                    continue
            length = rng.randint(1, 32)
            prefix = f"t{case_idx % 10}{slot:02d}"
            if length <= len(prefix):
                candidate = (
                    f"{chr(ord('a') + (slot % 26))}{''.join(rng.choices('abc012', k=length - 1))}"
                )
            else:
                candidate = prefix + "-" + "x" * (length - len(prefix) - 1)
            candidate = candidate[:length].rstrip("-") or "a"
            if candidate not in seen:
                ids.append(candidate)
                seen.add(candidate)
        if not ids:
            ids = ["work"]
        rand_line = generated_line(
            parse_session_choice(
                {
                    "enabled": True,
                    "workTypes": [{"id": work_id, "label": work_id} for work_id in ids],
                }
            )
        )
        assert len(rand_line) <= 600, f"case {case_idx} exceeded 600 ({len(rand_line)}): {ids}"
        assert "sys_session_choice_read" in rand_line


@pytest.mark.asyncio
async def test_child_create_refusal_suppresses_choice_even_with_spawn_spec(instructions):
    from omnigent.server.instruction_layers import InstructionRoute, route_session_text

    resolver = Mock(return_value="Session choice: should not be sent")
    child = conversation(parent_conversation_id="parent")
    text = await session_instructions_text(child, session_choice_resolver=resolver)
    assert text == "S\n\nA\n\nH\n\nChild"
    resolver.assert_not_called()
    route = InstructionRoute(
        "host-a", "codex", "codex-native", AgentSpec(spec_version=1, spawn=True)
    )
    assert (
        route_session_text(
            instructions, route, has_parent=True, choice_line="Session choice: should not be sent"
        )
        == "S\n\nA\n\nH\n\nChild"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_layers", [False, True, None])
@pytest.mark.parametrize("authenticated_local", [False, True])
async def test_retired_project_setup_is_ignored_in_parent_init_and_rebind(
    instructions, db_uri, tmp_path, empty_layers, authenticated_local, monkeypatch
):
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create("a" * 32, "Legacy project", "local" if authenticated_local else None)
    # Seed a row written by an older server, bypassing current write normalization.
    legacy_config = {
        "orchestration": {
            "setup": "Retired project setup marker",
            "child_cap": 4,
            "standing_approval": {"remove": ["install"], "exceptions": ["production"]},
        }
    }
    with projects._engine.begin() as connection:
        connection.execute(
            sa_text("UPDATE projects SET config = :config"),
            {"config": json.dumps(legacy_config)},
        )
    if empty_layers:
        for scope, agent, host in (
            ("shared", "", ""),
            ("agent", "codex", ""),
            ("host", "", "host-a"),
            ("parent", "", ""),
            ("child", "", ""),
        ):
            instructions.save("", created_by=None, scope=scope, agent_key=agent, host_id=host)
    app = _build_app(
        db_uri,
        tmp_path,
        preferences=True,
        auth=authenticated_local,
        permissions=authenticated_local,
    )
    app.state.user_preferences_store.patch_namespace(
        "local", "session_collab", {"standingApprovalDefault": ["install", "merge"]}
    )
    if empty_layers is None:
        monkeypatch.setattr(
            "omnigent.server.instruction_layers.get_global_instructions_store", lambda: None
        )
    # Use the callback wired by create_app, rather than reconstructing its dependencies.
    initializer = app.state.runner_session_initializer
    payloads = []

    def receive(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(201, json={"status": "initialized"})

    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.ASGITransport(app=app)
    ) as server_client:
        agent = await create_test_agent(server_client)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(agent_id=agent["id"], project_id=project.id)
    if authenticated_local:
        from omnigent.server.auth import LEVEL_OWNER
        from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

        SqlAlchemyPermissionStore(db_uri).grant("local", conv.id, LEVEL_OWNER)
    conv.harness_override = "codex-native"
    conv.host_id = "host-a"
    conv.runner_id = "runner-a"
    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(receive)
    ) as client:
        await initializer.initialize(conv, client, timeout=1)
    text = payloads[0]["session_init"]["snapshot"]["global_instructions"]
    assert "Retired project setup marker" not in text
    assert "Saved setup for this project" not in text
    assert text.count("Standing approval (this parent session") == 1
    assert '): "merge". Exceptions: "production".' in text
    captured = _stub_runner_client(monkeypatch)
    from omnigent.server.routes import sessions as sessions_mod

    async def skip_relay(*args, **kwargs):
        return None

    monkeypatch.setattr(sessions_mod, "_ensure_runner_relay_ready", skip_relay)
    monkeypatch.setattr(
        sessions_mod, "_registered_runner_id", lambda _router, raw, **kwargs: raw.strip()
    )
    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.ASGITransport(app=app)
    ) as server_client:
        response = await server_client.patch(
            f"/v1/sessions/{conv.id}", json={"runner_id": "rebound-runner"}
        )
    assert response.status_code == 200, response.text
    rebound_text = captured["body"]["session_init"]["snapshot"]["global_instructions"]
    assert "Retired project setup marker" not in rebound_text
    assert "Saved setup for this project" not in rebound_text
    assert rebound_text.count("Standing approval (this parent session") == 1
    assert '): "merge". Exceptions: "production".' in rebound_text
    child = conversations.create_conversation(
        agent_id=agent["id"],
        project_id=project.id,
        parent_conversation_id=conv.id,
        kind="sub_agent",
    )
    child_text = await session_instructions_text(
        child,
        standing_approval_resolver=app.state.standing_approval_service.line,
    )
    assert "Saved setup for this project" not in (child_text or "")
    assert '): "merge". Exceptions: "production".' in child_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parent,role_text,expected",
    [
        (None, "Parent", "Parent\n\nQuota evidence"),
        (None, "", "S\n\nA\n\nH"),
        ("parent", "Parent", "Child"),
    ],
)
async def test_quota_resolver_runs_only_for_nonblank_parent(
    instructions, parent, role_text, expected
):
    instructions.save(role_text, created_by=None, scope="parent")
    resolver = Mock(return_value="Quota evidence")
    result = await session_instructions_text(
        conversation(parent_conversation_id=parent), quota_resolver=resolver
    )
    assert result.endswith(expected)
    assert resolver.call_count == (1 if parent is None and role_text else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["parent", "child"])
@pytest.mark.parametrize("independent", ["", " Role cell "])
@pytest.mark.parametrize("route_independent", [False, True])
async def test_scoped_roles_compose_after_route_and_gate_quota(
    instructions, role, independent, route_independent
):
    instructions.save(" \n", created_by=None, scope=role)
    instructions.save(" Column ", created_by=None, scope=role, agent_key="codex")
    instructions.save(" Host ", created_by=None, scope=role, host_id="host-a")
    instructions.save("Other agent", created_by=None, scope=role, agent_key="claude")
    instructions.save(
        independent, created_by=None, scope=role, agent_key="codex", host_id="host-a"
    )
    if route_independent:
        instructions.save(
            "Route cell", created_by=None, scope="independent", agent_key="codex", host_id="host-a"
        )
    resolver = Mock(return_value="Quota")
    result = await session_instructions_text(
        conversation(parent_conversation_id="parent" if role == "child" else None),
        quota_resolver=resolver,
    )
    route_text = "Route cell" if route_independent else "S\n\nA\n\nH"
    role_text = independent if independent else " Column \n\n Host "
    assert result == route_text + "\n\n" + role_text + ("\n\nQuota" if role == "parent" else "")
    assert resolver.call_count == (1 if role == "parent" else 0)


@pytest.mark.asyncio
async def test_unmatched_parent_column_does_not_trigger_quota(instructions):
    instructions.save(" \n", created_by=None, scope="parent")
    instructions.save("Other parent", created_by=None, scope="parent", agent_key="claude")
    resolver = Mock(return_value="Quota")
    assert (
        await session_instructions_text(conversation(), quota_resolver=resolver) == "S\n\nA\n\nH"
    )
    resolver.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [None, "parent"])
async def test_legacy_role_startup_preserves_exact_padding(instructions, parent):
    instructions.save("  Route\n", created_by=None)
    instructions.save("", created_by=None, scope="agent", agent_key="codex")
    instructions.save("", created_by=None, scope="host", host_id="host-a")
    instructions.save("  Parent \n", created_by=None, scope="parent")
    instructions.save("\tChild  ", created_by=None, scope="child")
    result = await session_instructions_text(
        conversation(parent_conversation_id=parent), quota_resolver=lambda _: " Quota \n"
    )
    assert result == (
        "  Route\n\n\n\tChild  " if parent else "  Route\n\n\n  Parent \n\n\n Quota \n"
    )


@pytest.mark.asyncio
async def test_initializer_transports_quota_after_parent_block(instructions):
    payloads = []

    def receive(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(201, json={"status": "initialized"})

    initializer = RunnerSessionInitializer(
        SimpleNamespace(get=lambda _: SimpleNamespace(generation=1)),
        server_version="test",
        quota_resolver=lambda _: "Quota evidence",
    )
    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(receive)
    ) as client:
        await initializer.initialize(conversation(), client, timeout=1)
    assert payloads[0]["session_init"]["snapshot"]["global_instructions"].endswith(
        "Parent\n\nQuota evidence"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope,agent,host,text,expected",
    [
        ("shared", "", "", "new S", "new S\n\nA\n\nH\n\nParent"),
        ("agent", "codex", "", "new A", "S\n\nnew A\n\nH\n\nParent"),
        ("host", "", "host-a", "new H", "S\n\nA\n\nnew H\n\nParent"),
        ("independent", "codex", "host-a", "I", "I\n\nParent"),
        ("parent", "", "", "new Parent", "S\n\nA\n\nH\n\nnew Parent"),
        ("child", "", "", "new Child", "S\n\nA\n\nH\n\nParent"),
    ],
)
async def test_each_layer_is_composed_for_its_session(
    instructions, scope, agent, host, text, expected
):
    instructions.save(text, created_by=None, scope=scope, agent_key=agent, host_id=host)
    assert await session_instructions_text(conversation()) == expected
    payloads = []

    def receive(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(201, json={"status": "initialized"})

    initializer = RunnerSessionInitializer(
        SimpleNamespace(get=lambda _: SimpleNamespace(generation=1)), server_version="test"
    )
    async with httpx.AsyncClient(
        base_url="http://runner", transport=httpx.MockTransport(receive)
    ) as client:
        await initializer.initialize(conversation(), client, timeout=1)
    assert payloads[0]["session_init"]["snapshot"]["global_instructions"] == expected


@pytest.mark.asyncio
async def test_children_take_their_own_route_and_only_the_child_role(instructions):
    instructions.save(
        "I", created_by=None, scope="independent", agent_key="codex", host_id="host-a"
    )
    assert (
        await session_instructions_text(conversation(parent_conversation_id="parent"))
        == "I\n\nChild"
    )


@pytest.mark.asyncio
async def test_unknown_spec_still_receives_shared_and_host_without_parent(
    instructions, monkeypatch
):
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_agent_cache",
        lambda: SimpleNamespace(load=Mock(side_effect=ValueError("corrupt bundle"))),
    )
    conv = conversation()
    conv.harness_override = None
    # The existing resolver uses the same runtime cache seam.
    monkeypatch.setattr(
        "omnigent.runtime.get_agent_cache",
        lambda: SimpleNamespace(load=Mock(side_effect=ValueError("corrupt bundle"))),
    )
    assert await session_instructions_text(conv) == "S\n\nH"


@pytest.mark.asyncio
async def test_bundle_subagent_harness_selects_its_product(instructions, monkeypatch):
    from omnigent.runtime import _globals

    head = AgentSpec(
        spec_version=1,
        name="Worker",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex"}),
    )
    spec = AgentSpec(
        name="Brain",
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=[head],
    )
    # The harness resolver reads metadata through ``load_spec``.
    cache = SimpleNamespace(
        load=lambda *args, **kwargs: SimpleNamespace(spec=spec),
        load_spec=lambda *args, **kwargs: spec,
    )
    agents = SimpleNamespace(
        get=lambda agent_id: SimpleNamespace(
            id=agent_id, bundle_location="bundle", operator_authored=False
        )
    )
    monkeypatch.setattr(_globals, "_agent_store", agents)
    monkeypatch.setattr("omnigent.runtime.get_agent_cache", lambda: cache)
    monkeypatch.setattr("omnigent.server.instruction_layers.get_agent_store", lambda: agents)
    monkeypatch.setattr("omnigent.server.instruction_layers.get_agent_cache", lambda: cache)
    conv = conversation(parent_conversation_id="parent", sub_agent_name="Worker")
    conv.harness_override = None
    assert await session_instructions_text(conv) == "S\n\nA\n\nH\n\nChild"


@pytest.mark.asyncio
async def test_missing_store_is_no_injection(monkeypatch):
    monkeypatch.setattr(
        "omnigent.server.instruction_layers.get_global_instructions_store", lambda: None
    )
    assert await session_instructions_text(conversation()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [True, False])
async def test_acp_layer_reaches_session_composition(instructions, monkeypatch, override):
    monkeypatch.setattr(
        "omnigent.onboarding.acp_auth.acp_agents",
        lambda: [SimpleNamespace(slug="neutral_agent", name="Neutral agent")],
    )
    spec = AgentSpec(
        spec_version=1,
        name="ACP worker",
        executor=ExecutorSpec(type="omnigent", config={"harness": "acp:neutral_agent"}),
    )
    monkeypatch.setattr("omnigent.server.instruction_layers._session_spec", lambda _conv: spec)

    async def resolve(_conv):
        return "acp"

    monkeypatch.setattr("omnigent.server.routes._sessions.helpers._resolve_harness_async", resolve)
    instructions.save("ACP layer", created_by=None, scope="agent", agent_key="acp:neutral_agent")
    conv = conversation()
    conv.harness_override = "acp:neutral_agent" if override else None
    assert await session_instructions_text(conv) == "S\n\nACP layer\n\nH"
