"""Saved models resolve at create, resume and library launch boundaries."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from omnigent.models.model_reference import ALIASES_NAMESPACE
from omnigent.server.bundles import bundle_location, validate_agent_bundle
from omnigent.server.custom_agent_bundles import project_members
from omnigent.server.custom_agents_store import CustomAgentsStore
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.helpers import build_agent_bundle
from tests.server.test_user_preferences import _preferences_app

OWNER = "owner@example.test"
HOST = "1" * 32


@pytest.fixture
async def references_env(db_uri, tmp_path):
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(HOST, "example-host", OWNER)
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 1)
    projects = SqlAlchemyProjectStore(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    custom = CustomAgentsStore(db_uri)
    app = _preferences_app(
        db_uri,
        tmp_path,
        host_store=hosts,
        host_model_catalog_cache_store=catalogs,
        project_store=projects,
        scheduled_task_store=tasks,
        custom_agents_store=custom,
    )
    app.state.host_registry = SimpleNamespace(get=lambda host: object() if host == HOST else None)
    prefs = app.state.user_preferences_store
    prefs.patch_namespace(
        OWNER, "calling_defaults", {HOST: {"codex": {"model": "old/x", "effort": "high"}}}
    )
    agent_id = uuid4().hex
    bundle = build_agent_bundle(
        name="example-agent",
        include_llm=False,
        executor={"type": "omnigent", "model": "old/x", "config": {"harness": "codex"}},
    )
    location = bundle_location(agent_id, bundle)
    app.state.artifact_store.put(location, bundle)
    app.state.agent_store.create_user_agent(agent_id, "example-agent", location, OWNER)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            prefs=prefs,
            hosts=hosts,
            catalogs=catalogs,
            projects=projects,
            tasks=tasks,
            custom=custom,
            agent=agent_id,
        )


def stub_host_launch(monkeypatch, env):
    """Accept the create route's runner launch without a live host connection."""
    registry = env.app.state.host_registry
    conn = SimpleNamespace(host_id=HOST, pending_launches={})

    def launch_target(*, conversation_store, session_id, **_kwargs):
        return SimpleNamespace(conn=conn, conv=conversation_store.get_conversation(session_id))

    def acknowledge(_conn, _frame):
        for pending in list(conn.pending_launches.values()):
            pending.set_result({"status": "launched"})

    monkeypatch.setattr("omnigent.server.routes._host_launch.resolve_host_launch", launch_target)
    monkeypatch.setattr(registry, "admit_launch", AsyncMock(), raising=False)
    monkeypatch.setattr(registry, "send_text", acknowledge, raising=False)
    monkeypatch.setattr(
        registry, "mcp_disabled_servers_active_harnesses", lambda: None, raising=False
    )


async def test_create_resolves_model_aliases_and_refuses_missing_default(references_env):
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._session_create_validation import resolve_create_calling_stores

    env = references_env
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    project = env.projects.create(
        uuid4().hex, "Legacy", OWNER, {"agent_id": env.agent, "model": "old/x"}
    )
    for explicit, fields, source in [
        ({}, set(), "project_legacy"),
        (
            {"agent_id": env.agent, "model_override": "old/x"},
            {"agent_id", "model_override"},
            "explicit",
        ),
    ]:
        result = await resolve_create_calling_stores(
            user_id=OWNER,
            project=project,
            host_id=HOST,
            explicit=explicit,
            explicit_fields=fields,
            path_label="test",
            host_store=env.hosts,
            agent_store=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            preferences_store=env.prefs,
            catalog_store=env.catalogs,
        )
        assert result.model == "new/x" and result.sources["model"] == source
        assert result.model_resolution.row_id == "new/x"
        assert result.notes[0]["saved"] == "old/x"
    env.catalogs.upsert(HOST, "codex", [{"id": "unrelated"}], 2)
    with pytest.raises(OmnigentError) as exc_info:
        await resolve_create_calling_stores(
            user_id=OWNER,
            project=project,
            host_id=HOST,
            explicit={},
            explicit_fields=set(),
            path_label="test",
            host_store=env.hosts,
            agent_store=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            preferences_store=env.prefs,
            catalog_store=env.catalogs,
        )
    assert exc_info.value.code == ErrorCode.INVALID_INPUT
    assert "Default model 'old/x'" in str(exc_info.value)
    assert "Available models: unrelated." in str(exc_info.value)


async def test_resume_resolves_persists_and_labels_the_override(references_env, db_uri):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels, resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    conversations = env.app.state.conversation_store
    conv = conversations.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example", model_override="old/x"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)
    await resolve_session_model(
        conv,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    current = conversations.get_conversation(conv.id)
    assert current.model_override == "new/x"
    assert notes_from_labels(current.labels)[0]["saved"] == "old/x"


async def test_resume_members_use_their_own_host_and_keep_unknown_models(references_env, db_uri):
    from omnigent.member_snapshot import encode_member_entry, member_label_key, parse_member_entry
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels, resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    other_host = "2" * 32
    env.catalogs.upsert(other_host, "codex", [{"id": "a/x"}, {"id": "b/x"}], 1)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    key = member_label_key("worker")
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="old/x",
        labels={
            key: encode_member_entry(
                {
                    "host": other_host,
                    "harness": "codex",
                    "model": "old/x",
                    "effort": "high",
                    "lead": False,
                    "unavailable": "model_missing",
                }
            )
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)
    await resolve_session_model(
        conv,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    member = parse_member_entry(saved.labels[key])
    assert saved.model_override == "new/x"
    assert member == {
        "host": other_host,
        "harness": "codex",
        "model": "old/x",
        "effort": "high",
        "lead": False,
    }
    notes = notes_from_labels(saved.labels)
    assert {(note["host"], note["outcome"]) for note in notes} == {
        (HOST, "renamed"),
        (other_host, "missing"),
    }


async def test_resume_maps_a_stored_pick_once_and_records_provenance(references_env, db_uri):
    """S2-mid D3: an agent restart resolves a stored pick through the map once."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels, resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 8)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}},
    )
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}},
    )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="old/pick",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)
    await resolve_session_model(
        conv,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "new/x"
    assert any(
        note["saved"] == "old/pick" and note["model"] == "new/x" and note["outcome"] == "mapped"
        for note in notes_from_labels(saved.labels)
    )

    # Resume again: the stored target is this rule's output, so it stays put and
    # the same single note is kept (no new note per resume).
    await resolve_session_model(
        saved,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    again = env.app.state.conversation_store.get_conversation(conv.id)
    assert again is not None and again.model_override == "new/x"
    assert notes_from_labels(again.labels) == notes_from_labels(saved.labels)


async def test_resume_keeps_a_mapped_target_and_never_chains_to_a_newer_rule(
    references_env, db_uri
):
    """S2-mid D3: a stored mapped target stays itself; a later rule cannot re-map it."""
    import json

    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        RESOLUTION_LABEL,
        notes_from_labels,
        resolve_session_model,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 6)
    # A later rule that names the already-mapped target would chain
    # old/pick -> new/x -> new/y on the next resume without the prior index.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"new/x": "new/y"}}}}},
    )
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"new/x": "new/y"}}}}},
    )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
        labels={
            RESOLUTION_LABEL: json.dumps(
                [
                    {
                        "setting": "patch",
                        "saved": "old/pick",
                        "model": "new/x",
                        "outcome": "mapped",
                        "host": HOST,
                    }
                ]
            )
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)
    await resolve_session_model(
        conv,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "new/x"
    assert notes_from_labels(saved.labels) == [
        {
            "setting": "patch",
            "saved": "old/pick",
            "model": "new/x",
            "outcome": "mapped",
            "host": HOST,
        }
    ]

    # A second resume is still stable (the rule layer cannot accumulate).
    await resolve_session_model(
        saved,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    again = env.app.state.conversation_store.get_conversation(conv.id)
    assert again is not None and again.model_override == "new/x"


async def test_resume_resolves_a_hostless_child_against_its_parents_host(references_env, db_uri):
    """S2-mid D3: a child with no host column resolves on its parent's host."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels, resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 7)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}},
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    conversations = env.app.state.conversation_store
    parent = conversations.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example"
    )
    permissions.grant(OWNER, parent.id, LEVEL_OWNER)
    child = conversations.create_conversation(
        agent_id=env.agent,
        parent_conversation_id=parent.id,
        kind="sub_agent",
        workspace="/opt/work/example",
        model_override="old/pick",
    )
    permissions.grant(OWNER, child.id, LEVEL_OWNER)
    await resolve_session_model(
        child,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved = conversations.get_conversation(child.id)
    assert saved is not None and saved.model_override == "new/x"
    assert any(
        note["saved"] == "old/pick" and note["model"] == "new/x" and note["outcome"] == "mapped"
        for note in notes_from_labels(saved.labels)
    )


@pytest.mark.parametrize("provider_rename", [True, False], ids=["explicit-alias", "no-alias"])
async def test_library_launch_retains_lead_and_member_resolution_notes(
    references_env, monkeypatch, provider_rename
):
    from omnigent.member_snapshot import member_label_key, parse_member_entry
    from omnigent.server.library_agent_launch import LibraryAgentLaunch, launch_library_agent
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.routes._sessions import helpers

    env = references_env
    if provider_rename:
        env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    bundle = build_agent_bundle(
        name="joint",
        include_llm=False,
        executor={"type": "omnigent", "model": "old/x", "config": {"harness": "codex"}},
        sub_agents=[
            {
                "name": "worker",
                "executor": {"type": "omnigent", "model": "old/y", "config": {"harness": "codex"}},
            }
        ],
    )
    agent_id = "ca_" + uuid4().hex
    location = bundle_location(agent_id, bundle)
    env.app.state.artifact_store.put(location, bundle)
    spec = validate_agent_bundle(bundle)
    env.custom.create(
        OWNER,
        {
            "id": agent_id,
            "name": "joint",
            "harness": "codex",
            "model": "old/x",
            "members": project_members(spec),
            "bundle_location": location,
        },
    )

    async def catalog(host, harness):
        return [{"id": "new/x"}, {"id": "new/y"}]

    monkeypatch.setattr(helpers, "_host_model_options_via_registry", catalog)
    result = await launch_library_agent(
        custom_agents_store=env.custom,
        artifact_store=env.app.state.artifact_store,
        conversation_store=env.app.state.conversation_store,
        host_store=env.hosts,
        owner=OWNER,
        agent_id=agent_id,
        launch=LibraryAgentLaunch(
            title="Saved agent", host_id=HOST, workspace="/opt/work/example"
        ),
        preferences_store=env.prefs,
        catalog_store=env.catalogs,
    )
    saved = env.app.state.conversation_store.get_conversation(result.session_id)
    member = parse_member_entry(saved.labels[member_label_key("worker")])
    assert member is not None
    if provider_rename:
        assert saved.model_override == "new/x"
        assert member["model"] == "new/y"
    else:
        assert saved.model_override is None
        agent = env.app.state.agent_store.get(result.agent_id)
        saved_spec = validate_agent_bundle(env.app.state.artifact_store.get(agent.bundle_location))
        assert saved_spec.executor.model == "old/x"
        assert member["model"] == "old/y"
        assert "unavailable" not in member
        assert any("passing it to the host unchanged" in warning for warning in result.warnings)
    notes = notes_from_labels(saved.labels)
    assert {note["setting"] for note in notes} >= {"member:worker", "library_agent"}
    assert {note["outcome"] for note in notes} == {"renamed" if provider_rename else "missing"}
    assert result.notes == notes


async def test_switching_away_from_alias_does_not_revive_historical_requested_model(
    references_env, db_uri
):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        LAUNCHED_MODEL_LABEL,
        resolve_session_model,
        session_model_display,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "other/y"}], 1)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    conversations = env.app.state.conversation_store
    conv = conversations.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example", model_override="old/x"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    # First resolution renames old/x -> new/x.
    await resolve_session_model(
        conv,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    renamed = conversations.get_conversation(conv.id)
    assert renamed is not None
    assert renamed.model_override == "new/x"
    # Resuming on the same resolved model keeps requested=old/x.
    await resolve_session_model(
        renamed,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    resumed = conversations.get_conversation(conv.id)
    assert resumed is not None
    resumed_display = session_model_display(
        {**resumed.labels, LAUNCHED_MODEL_LABEL: "new/x"},
        resumed.model_override,
        "new/x",
        harness="codex-native",
    )
    assert resumed_display.requested == "old/x"

    # User switches to other/y, then later explicitly chooses new/x (exact match).
    conversations.update_conversation(conv.id, model_override="other/y")
    switched = conversations.get_conversation(conv.id)
    assert switched is not None
    await resolve_session_model(
        switched,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    conversations.update_conversation(conv.id, model_override="new/x")
    explicit = conversations.get_conversation(conv.id)
    assert explicit is not None
    await resolve_session_model(
        explicit,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    current = conversations.get_conversation(conv.id)
    assert current is not None
    explicit_display = session_model_display(
        {**current.labels, LAUNCHED_MODEL_LABEL: "new/x"},
        current.model_override,
        "new/x",
        harness="codex-native",
    )
    assert explicit_display.requested == "new/x"


async def test_resume_catalog_miss_for_same_selection_keeps_active_alias_provenance(
    references_env, db_uri
):
    """P2: a same-selection catalog miss (B->B) on resume keeps active A->B provenance."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        LAUNCHED_MODEL_LABEL,
        notes_from_labels,
        resolve_session_model,
        session_model_display,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}], 1)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    conversations = env.app.state.conversation_store
    conv = conversations.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example", model_override="old/x"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    # First resolution renames old/x -> new/x.
    await resolve_session_model(
        conv,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    # Later, the host's usable catalog loses new/x before resume.
    env.catalogs.upsert(HOST, "codex", [{"id": "other/y"}], 2)
    resuming = conversations.get_conversation(conv.id)
    assert resuming is not None
    await resolve_session_model(
        resuming,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    after = conversations.get_conversation(conv.id)
    assert after is not None
    display = session_model_display(
        {**after.labels, LAUNCHED_MODEL_LABEL: "new/x"},
        after.model_override,
        "new/x",
        harness="codex-native",
    )
    assert display.requested == "old/x"
    outcomes = {(n["saved"], n["model"], n["outcome"]) for n in notes_from_labels(after.labels)}
    assert ("old/x", "new/x", "renamed") in outcomes
    assert ("new/x", "new/x", "missing") in outcomes


async def test_agent_model_map_resolves_single_pass_at_create_and_resume(references_env, db_uri):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        LAUNCHED_MODEL_LABEL,
        notes_from_labels,
        resolve_session_model,
        session_model_display,
    )
    from omnigent.server.routes._session_create_validation import resolve_create_calling_stores
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "other/y"}], 2)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "codex": {
                    "model": {
                        "map": {
                            "claude-opus": "new/x",
                            "claude-haiku": "other/y",
                            "missing-target-key": "not/on-host",
                        }
                    }
                }
            },
        },
    )

    create_res = await resolve_create_calling_stores(
        user_id=OWNER,
        project=None,
        host_id=HOST,
        explicit={"agent_id": env.agent, "model_override": "claude-opus"},
        explicit_fields={"agent_id", "model_override"},
        path_label="test",
        host_store=env.hosts,
        agent_store=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences_store=env.prefs,
        catalog_store=env.catalogs,
    )
    assert create_res.model == "new/x"
    assert create_res.model_resolution.outcome == "mapped"
    assert create_res.notes == (
        {
            "setting": "explicit",
            "saved": "claude-opus",
            "model": "new/x",
            "outcome": "mapped",
            "host": HOST,
        },
    )

    # Resuming / post-create resolve_session_model keeps new/x (single-pass, no chain to other/y).
    conversations = env.app.state.conversation_store
    conv = conversations.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
        labels={
            "omnigent.model_resolution": __import__("json").dumps(list(create_res.notes)),
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    await resolve_session_model(
        conv,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    current = conversations.get_conversation(conv.id)
    assert current is not None
    assert current.model_override == "new/x"
    assert notes_from_labels(current.labels) == [
        {
            "setting": "explicit",
            "saved": "claude-opus",
            "model": "new/x",
            "outcome": "mapped",
            "host": HOST,
        }
    ]
    display = session_model_display(
        {**current.labels, LAUNCHED_MODEL_LABEL: "new/x"},
        current.model_override,
        "new/x",
        harness="codex",
    )
    assert (display.requested, display.launched, display.running) == (
        "claude-opus",
        "new/x",
        "new/x",
    )

    # A hostless session with no host-bound ancestor has no catalog to resolve
    # against, so it keeps its saved id (the base behavior for that case).
    hostless = conversations.create_conversation(
        agent_id=env.agent,
        host_id=None,
        workspace="/opt/work/example",
        model_override="claude-opus",
    )
    permissions.grant(OWNER, hostless.id, LEVEL_OWNER)
    await resolve_session_model(
        hostless,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    updated_hostless = conversations.get_conversation(hostless.id)
    assert updated_hostless is not None and updated_hostless.model_override == "claude-opus"

    # A missing mapped target B refuses create and names the rule (A -> B).
    from omnigent.errors import ErrorCode, OmnigentError

    with pytest.raises(OmnigentError) as exc_info:
        await resolve_create_calling_stores(
            user_id=OWNER,
            project=None,
            host_id=HOST,
            explicit={"agent_id": env.agent, "model_override": "missing-target-key"},
            explicit_fields={"agent_id", "model_override"},
            path_label="test",
            host_store=env.hosts,
            agent_store=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            preferences_store=env.prefs,
            catalog_store=env.catalogs,
            warnings=[],
        )
    assert exc_info.value.code == ErrorCode.INVALID_INPUT
    assert "missing-target-key → not/on-host" in str(exc_info.value)


def test_user_preferences_preserves_model_failure_until_rule_changes(references_env):
    env = references_env
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "antigravity-native": {
                    "model": {
                        "map": {
                            "claude-opus": "custom-unlisted",
                            "keep-me": "other-target",
                        }
                    }
                }
            },
        },
    )
    env.prefs.record_agent_control_failure(
        OWNER,
        harness="antigravity-native",
        entry_id="model:claude-opus",
        host="host-a",
        message="Invalid model selection",
        date_str="2026-12-02",
        expected_model_target="custom-unlisted",
    )

    # Unrelated change keeps model:claude-opus failure intact.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "antigravity-native": {
                    "model": {
                        "map": {
                            "claude-opus": "custom-unlisted",
                            "keep-me": "changed-target",
                        }
                    }
                }
            },
        },
    )
    doc, unreadable = env.prefs.read_agent_controls(OWNER)
    assert not unreadable
    assert doc["failures"]["antigravity-native"]["model:claude-opus"]["host"] == "host-a"

    # Changing target of claude-opus clears its failure mark automatically.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "antigravity-native": {
                    "model": {
                        "map": {
                            "claude-opus": "gemini-4-neon-high",
                            "keep-me": "changed-target",
                        }
                    }
                }
            },
        },
    )
    after_doc, _ = env.prefs.read_agent_controls(OWNER)
    assert "failures" not in after_doc or "model:claude-opus" not in after_doc["failures"].get(
        "antigravity-native", {}
    )


async def test_member_alias_rename_that_exceeds_snapshot_cap_raises_invalid_input(
    references_env, db_uri
):
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.member_snapshot import encode_member_entry, member_label_key
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    tail = "x" * 145
    old_id = f"old/{tail}"
    new_id = f"longernewprovider/{tail}"
    env.catalogs.upsert(HOST, "codex", [{"id": "old/x"}, {"id": new_id}], 3)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "longernewprovider"]]})
    key = member_label_key("worker")
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="old/x",
        labels={
            key: encode_member_entry(
                {
                    "host": HOST,
                    "harness": "codex",
                    "model": old_id,
                    "effort": "high",
                    "lead": False,
                }
            )
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    with pytest.raises(OmnigentError) as exc_info:
        await resolve_session_model(
            conv,
            conversations=env.app.state.conversation_store,
            permissions=permissions,
            agents=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            preferences=env.prefs,
            catalogs=env.catalogs,
        )
    assert exc_info.value.code == ErrorCode.INVALID_INPUT


async def test_live_patch_maps_once_records_provenance_and_keeps_b_last(
    references_env, db_uri, monkeypatch
):
    """S2-mid D2: a live model PATCH applies one rule, keeps B, and never chains."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness",
        lambda *_args, **_kwargs: "codex",
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 3)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}},
        },
    )
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}},
        },
    )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/y",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    patched = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "old/pick"}
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    # One rule only: old/pick -> new/x, the target is stored and forwarded as-is.
    assert body["model_override"] == "new/x"
    assert body["requested"] == "old/pick"
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "new/x"
    notes = notes_from_labels(saved.labels)
    assert [(n["setting"], n["saved"], n["model"], n["outcome"]) for n in notes] == [
        ("patch", "old/pick", "new/x", "mapped")
    ]

    # Picking the target directly makes it the request, so the rule's provenance goes.
    again = await env.client.patch(f"/v1/sessions/{conv.id}", json={"model_override": "new/x"})
    assert again.status_code == 200, again.text
    assert again.json()["model_override"] == "new/x"
    assert again.json()["requested"] == "new/x"
    after = env.app.state.conversation_store.get_conversation(conv.id)
    assert after is not None and after.model_override == "new/x"
    assert notes_from_labels(after.labels) == []


async def test_live_patch_failure_marks_the_mapped_rule_and_names_it(
    references_env, db_uri, monkeypatch
):
    """S2-mid D4: a refused mapped pick writes ``model:<A>`` and says ``A \u2192 B``."""
    import json

    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
    from omnigent.server.routes.sessions import routes_core as _rc
    from omnigent.server.routes.sessions import routes_core as sessions_facade
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness",
        lambda *_args, **_kwargs: "codex",
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}], 9)
    for owner in (OWNER, "local"):
        env.prefs.patch_namespace(
            owner,
            "agent_controls",
            {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}},
        )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)
    store = env.app.state.conversation_store
    store.set_runner_id(conv.id, "runner_map_failure")
    store.set_labels(conv.id, {"omnigent.wrapper": "codex-native-ui"})

    async def _fake_runner_client(session_id: str, _router: Any, **_kwargs: Any) -> Any:
        return object() if session_id == conv.id else None

    monkeypatch.setattr(_rc, "_get_runner_client", _fake_runner_client)

    async def _refuse(
        session_id: str, runner_router: Any, payload: dict[str, Any], **kwargs: Any
    ) -> Any:
        del session_id, runner_router, kwargs
        return _RunnerForwardResult(
            status_code=400,
            body=json.dumps({"detail": "model not available", "error": "unsupported_model"}),
        )

    monkeypatch.setattr(sessions_facade, "_forward_session_change_to_runner", _refuse)
    refused = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "old/pick"}
    )
    assert refused.status_code in {400, 503}, refused.text
    controls = None
    for owner in (OWNER, "local"):
        candidate, unreadable = env.prefs.read_agent_controls(owner)
        assert not unreadable
        if candidate and candidate.get("failures"):
            controls = candidate
            break
    assert controls is not None, "a mapped failure must be marked"
    assert "model:old/pick" in controls["failures"]["codex"]

    # The annotation names the rule and never double-appends it.
    from omnigent.server.model_resolution import annotate_mapped_model_error

    saved = store.get_conversation(conv.id)
    assert saved is not None
    labels = dict(saved.labels)
    labels.setdefault("omnigent.model_resolution", "[]")
    note = {
        "setting": "patch",
        "saved": "old/pick",
        "model": "new/x",
        "outcome": "mapped",
        "host": HOST,
    }
    labels["omnigent.model_resolution"] = json.dumps([note])
    first = annotate_mapped_model_error("terminal refused", labels, "new/x")
    assert first == "terminal refused (model mapping: old/pick \u2192 new/x)"
    assert annotate_mapped_model_error(first, labels, "new/x") == first
    # An unrelated failure code is left alone.
    assert (
        annotate_mapped_model_error(
            "host offline", labels, "new/x", code="transient_upstream_error"
        )
        == "host offline"
    )

    # An unmapped pick writes no mark.
    before = dict(controls["failures"]["codex"])
    unmapped = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "some/other"}
    )
    assert unmapped.status_code in {200, 400, 503}, unmapped.text
    for owner in (OWNER, "local"):
        candidate, _unreadable = env.prefs.read_agent_controls(owner)
        if candidate and candidate.get("failures"):
            assert candidate["failures"]["codex"] == before
    assert notes_from_labels(store.get_conversation(conv.id).labels) is not None


async def test_live_patch_refuses_mapped_target_the_session_cannot_verify(
    references_env, db_uri, monkeypatch
):
    """S2-mid D2: a mapped target missing or unverified on this session is refused."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness",
        lambda *_args, **_kwargs: "codex",
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}], 4)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "gone/target"}}}}},
    )
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "gone/target"}}}}},
    )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    refused = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "old/pick"}
    )
    assert refused.status_code == 400, refused.text
    assert "old/pick \u2192 gone/target" in refused.text
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "new/x"
    assert notes_from_labels(saved.labels) == []

    # No catalog for the harness at all: unverified, refused the same way.
    env.catalogs.upsert(HOST, "codex", [], 5)
    unverified = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "old/pick"}
    )
    assert unverified.status_code == 400, unverified.text
    assert "old/pick \u2192 gone/target" in unverified.text
    assert "could not be verified" in unverified.text


async def test_live_patch_of_an_unmapped_pick_stays_byte_identical_and_writes_no_note(
    references_env, db_uri, monkeypatch
):
    """S2-mid D2 parity: with no matching rule the PATCH behaves exactly as before."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness",
        lambda *_args, **_kwargs: "codex",
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"some/other": "new/y"}}}}},
    )
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"some/other": "new/y"}}}}},
    )
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    patched = await env.client.patch(f"/v1/sessions/{conv.id}", json={"model_override": "new/y"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["model_override"] == "new/y"
    assert patched.json()["requested"] == "new/y"
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "new/y"
    assert notes_from_labels(saved.labels) == []


async def test_fork_maps_through_the_target_harness_and_records_its_own_provenance(
    references_env, db_uri, monkeypatch
):
    """S2-mid D5: a fork applies one rule for its own agent and owns the label."""
    import json

    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness",
        lambda *_args, **_kwargs: "codex",
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], 11)
    rule = {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}}
    for owner in (OWNER, "local"):
        env.prefs.patch_namespace(owner, "agent_controls", rule)
    source = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="old/pick",
        labels={
            "omnigent.model_resolution": json.dumps(
                [
                    {
                        "setting": "explicit",
                        "saved": "someone/else",
                        "model": "old/pick",
                        "outcome": "mapped",
                        "host": HOST,
                    }
                ]
            )
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, source.id, LEVEL_OWNER)
    # Deleting the first rule lets the inherited pick stay unmapped at source
    # level, so only the fork's own resolution can produce the mapped target.
    forked = await env.client.post(f"/v1/sessions/{source.id}/fork", json={})
    assert forked.status_code == 201, forked.text
    clone = env.app.state.conversation_store.get_conversation(forked.json()["id"])
    assert clone is not None
    assert clone.model_override == "new/x"
    assert forked.json()["requested"] == "old/pick"
    assert [
        (n["setting"], n["saved"], n["model"], n["outcome"])
        for n in notes_from_labels(clone.labels)
    ] == [("fork", "old/pick", "new/x", "mapped")]

    # An explicit fork pick wins over the inherited model, and maps once.
    explicit = await env.client.post(
        f"/v1/sessions/{source.id}/fork", json={"model_override": "old/pick"}
    )
    assert explicit.status_code == 201, explicit.text
    picked = env.app.state.conversation_store.get_conversation(explicit.json()["id"])
    assert picked is not None and picked.model_override == "new/x"

    # A mapped target the fork's destination cannot verify is refused, naming the rule.
    env.catalogs.upsert(HOST, "codex", [{"id": "new/y"}], 12)
    refused = await env.client.post(
        f"/v1/sessions/{source.id}/fork", json={"model_override": "old/pick"}
    )
    assert refused.status_code == 400, refused.text
    assert "old/pick \u2192 new/x" in refused.text


async def test_cross_family_fork_maps_target_agent_default(references_env, monkeypatch):
    from omnigent.server.model_resolution import notes_from_labels

    env = references_env
    monkeypatch.setattr("omnigent.server.routes.sessions._same_provider_family", lambda *_: False)
    target = uuid4().hex
    bundle = build_agent_bundle(
        name="fork-target",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "target/default",
            "config": {"harness": "claude"},
        },
    )
    location = bundle_location(target, bundle)
    env.app.state.artifact_store.put(location, bundle)
    env.app.state.agent_store.create_user_agent(target, "fork-target", location, OWNER)
    env.catalogs.upsert(HOST, "claude-sdk", [{"id": "target/mapped"}], 2)
    rule = {
        "version": 1,
        "agents": {"claude-sdk": {"model": {"map": {"target/default": "target/mapped"}}}},
    }
    for owner in (OWNER, "local"):
        env.prefs.patch_namespace(owner, "agent_controls", rule)
    source = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="source/pick",
    )

    response = await env.client.post(f"/v1/sessions/{source.id}/fork", json={"agent_id": target})

    assert response.status_code == 201, response.text
    clone = env.app.state.conversation_store.get_conversation(response.json()["id"])
    assert clone is not None and clone.agent_id == target
    assert clone.model_override == "target/mapped"
    assert [
        (note["setting"], note["saved"], note["model"]) for note in notes_from_labels(clone.labels)
    ] == [("fork", "target/default", "target/mapped")]


async def test_fork_unmapped_repick_drops_source_model_provenance(references_env):
    from omnigent.server.model_resolution import (
        ResolutionNote,
        notes_from_labels,
        resolution_labels,
    )

    env = references_env
    source = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
        labels=resolution_labels(
            [ResolutionNote("patch", "old/pick", "new/x", "mapped", HOST).payload()]
        ),
    )

    response = await env.client.post(
        f"/v1/sessions/{source.id}/fork", json={"model_override": "new/y"}
    )

    assert response.status_code == 201, response.text
    clone = env.app.state.conversation_store.get_conversation(response.json()["id"])
    assert clone is not None and clone.model_override == "new/y"
    assert notes_from_labels(clone.labels) == []
    unchanged = env.app.state.conversation_store.get_conversation(source.id)
    assert unchanged is not None
    assert notes_from_labels(unchanged.labels) == notes_from_labels(source.labels)


async def test_cross_account_fork_uses_destination_owner_rules(db_uri, tmp_path):
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    guest = "guest@example.test"
    permissions = SqlAlchemyPermissionStore(db_uri)
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex", [{"id": "owner/target"}, {"id": "guest/target"}], 3)
    app = _preferences_app(
        db_uri, tmp_path, permission_store=permissions, host_model_catalog_cache_store=catalogs
    )
    agent_id = uuid4().hex
    bundle = build_agent_bundle(
        name="shared-example",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex"}},
    )
    location = bundle_location(agent_id, bundle)
    app.state.artifact_store.put(location, bundle)
    app.state.agent_store.create_user_agent(agent_id, "shared-example", location, OWNER)
    source = app.state.conversation_store.create_conversation(
        agent_id=agent_id, host_id=HOST, workspace="/opt/work/example"
    )
    for user_id, level, mapped_model in (
        (OWNER, LEVEL_OWNER, "owner/target"),
        (guest, LEVEL_READ, "guest/target"),
    ):
        permissions.ensure_user(user_id)
        permissions.grant(user_id, source.id, level)
        app.state.user_preferences_store.patch_namespace(
            user_id,
            "agent_controls",
            {"version": 1, "agents": {"codex": {"model": {"map": {"saved/pick": mapped_model}}}}},
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": guest},
    ) as client:
        response = await client.post(
            f"/v1/sessions/{source.id}/fork",
            json={"model_override": "saved/pick"},
        )

    assert response.status_code == 201, response.text
    assert response.json()["model_override"] == "guest/target"
    assert "owner/target" not in response.text


async def test_bundle_create_carries_calling_default_mapping_provenance(
    references_env, monkeypatch
):
    from unittest.mock import AsyncMock

    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"acp:ag-acp": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.prefs.patch_namespace(
        OWNER,
        "calling_defaults",
        {"*": {"acp:ag-acp": {"model": "requested/a"}}},
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {"acp:ag-acp": {"model": {"map": {"requested/a": "resolved/b"}}}},
        },
    )
    env.catalogs.upsert(HOST, "acp:ag-acp", [{"id": "resolved/b"}, {"id": "final/c"}], 4)
    bundle = build_agent_bundle(
        name="acp-map-once",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "acp:ag-acp"}},
    )
    response = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    saved = env.app.state.conversation_store.get_conversation(body["session_id"])
    assert saved is not None and saved.model_override == "resolved/b"
    assert any(
        note["saved"] == "requested/a"
        and note["model"] == "resolved/b"
        and note["outcome"] == "mapped"
        for note in body["notes"]
    )
    assert all(note["model"] != "final/c" for note in body["notes"])


async def test_session_choice_maps_before_provider_alias_and_refuses_missing_target(
    references_env, db_uri, monkeypatch
):
    import time
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.session_choice import (
        ChoiceRequest,
        choose,
        model_notes,
        parse_session_choice,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.app.state.permission_store = permissions
    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    parent = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
    )
    permissions.grant(OWNER, parent.id, LEVEL_OWNER)

    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["legacy", "curr"]]})
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"legacy/a": "legacy/b"}}}}},
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "curr/b"}, {"id": "curr/a"}], int(time.time()))
    choice_doc = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": "p0",
                "name": "Choice 0",
                "links": [{"agent": env.agent, "model": "legacy/a", "meter": "pool-0"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {"agent": env.agent, "model": "legacy/a", "meter": "pool-0"}
                            ],
                            "weight": 1,
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        OWNER, choice_doc, env.prefs.session_choice(OWNER)["revision"]
    )

    controls_doc, _ = env.prefs.read_agent_controls(OWNER)
    provider_groups = {
        "legacy": frozenset({"curr", "legacy"}),
        "curr": frozenset({"curr", "legacy"}),
    }
    request = ChoiceRequest(
        owner=OWNER,
        host=HOST,
        harnesses={env.agent: "codex"},
        provider_groups=provider_groups,
        models={env.agent: frozenset({"curr/b", "curr/a"})},
        controls=controls_doc,
    )
    pure = choose(parse_session_choice(choice_doc), "work", request, {}, {}, {}, {}, {}, now=100)
    assert pure.link is not None
    assert pure.link.model == "curr/b"
    assert model_notes(pure.link, request) == (
        {
            "setting": "session_choice",
            "saved": "legacy/a",
            "target": "legacy/b",
            "model": "curr/b",
            "outcome": "mapped",
            "host": HOST,
        },
    )

    headers = {"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"}
    created = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": parent.id, "work_type": "work"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["model_override"] == "curr/b"
    assert body["requested"] == "legacy/a"
    assert any(
        n.get("saved") == "legacy/a"
        and n.get("target") == "legacy/b"
        and n.get("model") == "curr/b"
        and n.get("outcome") == "mapped"
        for n in notes_from_labels(body["labels"])
    )

    # Missing target in model.map: auto skips link without default substitution; named refuses.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"legacy/a": "missing/b"}}}}},
    )
    missing_controls, _ = env.prefs.read_agent_controls(OWNER)
    missing_req = ChoiceRequest(
        owner=OWNER,
        host=HOST,
        harnesses={env.agent: "codex"},
        provider_groups=provider_groups,
        models={env.agent: frozenset({"curr/b", "curr/a"})},
        controls=missing_controls,
    )
    skipped = choose(
        parse_session_choice(choice_doc), "work", missing_req, {}, {}, {}, {}, {}, now=100
    )
    assert skipped.link is None

    auto_refused = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": parent.id, "work_type": "work"},
    )
    assert auto_refused.status_code == 409, auto_refused.text

    named_refused = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": parent.id,
            "work_type": "work",
            "agent_id": env.agent,
            "user_named": True,
        },
    )
    assert named_refused.status_code == 400, named_refused.text
    assert "legacy/a → missing/b" in named_refused.text


async def test_non_acp_single_bundle_create_maps_and_refuses_missing_while_joint_keeps_base(
    references_env, monkeypatch
):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.model_resolution import notes_from_labels
    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True, "acp:ag-acp": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.catalogs.upsert(HOST, "codex", [{"id": "resolved/b"}], 4)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "codex": {"model": {"map": {"requested/a": "resolved/b", "old/x": "resolved/b"}}}
            },
        },
    )
    single_bundle = build_agent_bundle(
        name="non-acp-single",
        include_llm=False,
        executor={"type": "omnigent", "model": "requested/a", "config": {"harness": "codex"}},
    )
    ok_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        single_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert ok_resp.status_code == 201, ok_resp.text
    ok_body = ok_resp.json()
    saved = env.app.state.conversation_store.get_conversation(ok_body["session_id"])
    assert saved is not None and saved.model_override == "resolved/b"
    assert any(
        n["saved"] == "requested/a" and n["model"] == "resolved/b" and n["outcome"] == "mapped"
        for n in ok_body["notes"]
    )

    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"requested/a": "missing/b"}}}}},
    )
    missing_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        single_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert missing_resp.status_code == 400, missing_resp.text
    assert "requested/a → missing/b" in missing_resp.text

    # Multi-member joint bundles keep base behavior (do not run single-agent non-ACP map branch).
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/x": "resolved/b"}}}}},
    )
    joint_bundle = build_agent_bundle(
        name="non-acp-joint",
        include_llm=False,
        executor={"type": "omnigent", "model": "old/x", "config": {"harness": "codex"}},
        sub_agents=[
            {
                "name": "worker",
                "executor": {"type": "omnigent", "model": "old/y", "config": {"harness": "codex"}},
            }
        ],
    )
    joint_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        joint_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example", "model_override": "old/x"},
    )
    assert joint_resp.status_code == 201, joint_resp.text
    joint_body = joint_resp.json()
    joint_saved = env.app.state.conversation_store.get_conversation(joint_body["session_id"])
    assert joint_saved is not None and joint_saved.model_override == "old/x"
    joint_notes = notes_from_labels(joint_saved.labels)
    assert joint_notes and all(
        n["outcome"] != "mapped" and n["model"] != "resolved/b" for n in joint_notes
    )


async def test_joint_member_snapshot_applies_the_owner_rules_and_keeps_the_cap(
    references_env, monkeypatch
):
    """S2-mid D6: a joint member's frozen model is the target dispatch will launch."""
    from omnigent.member_snapshot import (
        MEMBER_LABEL_VALUE_MAX_CHARS,
        encode_member_entry,
        member_label_key,
        parse_member_entry,
    )
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.routes._sessions import helpers as session_helpers
    from tests.server.helpers import build_agent_bundle

    env = references_env
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}], 13)
    for owner in (OWNER, "local"):
        env.prefs.patch_namespace(
            owner,
            "agent_controls",
            {"version": 1, "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}}},
        )
    bundle = build_agent_bundle(
        name="joint-controls",
        include_llm=False,
        executor={"type": "omnigent", "model": "old/pick", "config": {"harness": "codex"}},
        sub_agents=[
            {
                "name": "worker",
                "executor": {
                    "type": "omnigent",
                    "model": "old/pick",
                    "config": {"harness": "codex"},
                },
            }
        ],
    )
    spec_obj = validate_agent_bundle(bundle)

    # 240 chars: a VALID model id (the override cap is 256) that still cannot
    # fit the 256-char member label, which is the only case this branch handles.
    fat_target = "very-long-target-name-" * 10 + "abcdefghijklmnopqrst"

    async def _catalog(host: str, harness: str):
        assert host == HOST and harness == "codex"
        # The fat target is offered, so it resolves ``mapped`` and only the
        # member-label cap decides the outcome.
        return [{"id": "new/x"}, {"id": fat_target}]

    monkeypatch.setattr(
        session_helpers, "_host_model_options_via_registry", _catalog, raising=False
    )

    labels = await session_helpers._member_snapshot_labels(
        spec_obj,
        host_id=HOST,
        host_store=env.hosts,
        model_groups={},
        model_controls={
            "version": 1,
            "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}},
        },
    )
    worker = parse_member_entry(labels[member_label_key("worker")])
    assert worker is not None and worker["model"] == "new/x"
    assert any(
        note["setting"] == "member:worker"
        and note["saved"] == "old/pick"
        and note["model"] == "new/x"
        and note["outcome"] == "mapped"
        for note in notes_from_labels(labels)
    )

    # A mapped target that cannot fit the shared member label keeps the saved
    # model, records the rule that did not fit, and never fails the create.
    fat = {
        "version": 1,
        "agents": {"codex": {"model": {"map": {"old/pick": fat_target}}}},
    }
    # The mapped target alone must be too big for the label the snapshot would
    # have to write, so the degradation path is the one under test.
    assert (
        len(encode_member_entry({"harness": "codex", "model": fat_target}))
        > MEMBER_LABEL_VALUE_MAX_CHARS
    )
    capped = await session_helpers._member_snapshot_labels(
        spec_obj,
        host_id=HOST,
        host_store=env.hosts,
        model_groups={},
        model_controls=fat,
    )
    capped_worker = parse_member_entry(capped[member_label_key("worker")])
    assert capped_worker is not None and capped_worker["model"] == "old/pick"
    assert any(
        note["setting"] == "member:worker"
        and note["outcome"] == "unverified"
        and note["target"].startswith("very-long-target-name")
        for note in notes_from_labels(capped)
    )


async def test_inherited_snapshot_is_the_destination_admission_judges(
    monkeypatch,
):
    """S2-mid D1: a child inheriting a saved provider is judged by THAT catalog."""
    from types import SimpleNamespace

    from omnigent.server import session_choice_runtime as runtime
    from omnigent.server.session_choice import ChoiceRequest

    snapshot = {
        "owner_id": OWNER,
        "harness": "codex",
        "configuration_revision": "synthetic-config-revision",
        "target_id": "sandbox:agent_sandbox",
        "runtime_config": {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "openai": {"base_url": "https://gw.example.test/v1"},
                }
            },
            "inference": {
                "harnesses": {
                    "codex": {
                        "provider": "gw",
                        "default_model": "new/x",
                        "model_allowlist": ["new/x"],
                    }
                }
            },
        },
    }

    def _stub_request(*_args, **kwargs):
        return ChoiceRequest(
            owner=OWNER,
            host=HOST,
            harnesses={"ag_one": "codex"},
            controls={
                "version": 1,
                "agents": {"codex": {"model": {"map": {"old/pick": "new/x"}}}},
            },
            managed_models=kwargs.get("managed_models"),
        )

    monkeypatch.setattr(runtime, "_context_request", _stub_request)

    seen: list[dict] = []

    class _Service:
        async def catalog(self, snap):
            seen.append(snap)
            return {"models": [{"id": "new/x"}], "status": "ready", "default_model": "new/x"}

        async def prepare(self, *_args, **_kwargs):
            raise AssertionError("an inherited snapshot replaces the live provider lookup")

    app = SimpleNamespace(state=SimpleNamespace(inference_catalog=_Service()))
    # No secrets and no stores: this test isolates the admission branch choice.
    request = await runtime.context_request(
        app,
        OWNER,
        HOST,
        SimpleNamespace(schema_version=1),
        None,
        load_controls=True,
        managed=True,
        inherited_snapshot=snapshot,
    )
    assert seen == [snapshot], "admission must judge against the INHERITED snapshot"
    assert request.managed_models == {"ag_one": frozenset({"new/x"})}

    # The inherited configuration can bind the child even when the parent
    # used a different harness. Probe the child's binding in that case.
    seen.clear()
    other = await runtime.context_request(
        app,
        OWNER,
        HOST,
        SimpleNamespace(schema_version=1),
        None,
        load_controls=True,
        managed=True,
        inherited_snapshot={**snapshot, "harness": "acp:other"},
    )
    assert seen == [snapshot]
    assert other.managed_models == {"ag_one": frozenset({"new/x"})}


async def test_resolve_reports_the_sandbox_default_a_managed_create_would_launch(
    references_env, monkeypatch
):
    """S2-mid M4: a hostless resolve names the sandbox default it would launch."""
    from omnigent.server.routes import sandbox_inference as sandbox_module

    env = references_env
    env.prefs.patch_namespace(
        OWNER, "calling_defaults", {"": {"codex": {"model": "old/pick", "effort": "high"}}}
    )
    calls: list[tuple[str | None, str]] = []

    async def _catalog(_state, *, provider, harness, user_id, **kwargs):
        calls.append((provider, harness))
        return {
            "status": "ready",
            "models": [{"id": "sandbox/default"}],
            "default_model": "sandbox/default",
        }

    monkeypatch.setattr(sandbox_module, "resolve_sandbox_catalog", _catalog, raising=False)

    response = await env.client.get(
        "/v1/calling-defaults/resolve",
        params={"agent_id": env.agent, "sandbox_provider": "modal"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert calls == [("modal", "codex")]
    assert body["default_model"] == "sandbox/default"
    assert body["default_source"] == "sandbox"

    # A host-bound resolve still reports the host's default, never the sandbox's:
    # this agent's authored old/x maps to the catalog's new/x, so Default has a
    # concrete host-side answer and must be labelled as one.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/x": "new/x"}}}}},
    )
    calls.clear()
    host_response = await env.client.get(
        "/v1/calling-defaults/resolve",
        params={
            "agent_id": env.agent,
            "host_id": HOST,
            "sandbox_provider": "modal",
        },
    )
    assert host_response.status_code == 200, host_response.text
    host_body = host_response.json()
    assert calls == [], "a host-bound resolve must not touch the sandbox catalog"
    assert host_body["default_model"] == "new/x"
    assert host_body["default_source"] == "host"


async def test_resolve_maps_the_catalog_default_without_authored_model(
    references_env, monkeypatch
):
    from omnigent.server.routes import sandbox_inference as sandbox_module

    env = references_env
    agent_id = uuid4().hex
    bundle = build_agent_bundle(
        name="implicit-default",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex"}},
    )
    location = bundle_location(agent_id, bundle)
    env.app.state.artifact_store.put(location, bundle)
    env.app.state.agent_store.create_user_agent(agent_id, "implicit-default", location, OWNER)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"gateway/main": "gateway/fast"}}}}},
    )

    async def catalog(_state, **_kwargs):
        return {
            "status": "ready",
            "default_model": "gateway/main",
            "models": [{"id": "gateway/main"}, {"id": "gateway/fast"}],
        }

    monkeypatch.setattr(sandbox_module, "resolve_sandbox_catalog", catalog)
    response = await env.client.get(
        "/v1/calling-defaults/resolve", params={"agent_id": agent_id, "sandbox_provider": "modal"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["default_model"] == "gateway/fast"
    assert response.json()["default_source"] == "sandbox"


async def test_empty_model_map_create_paths_match_base_byte_for_byte(references_env, monkeypatch):
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.model_resolution import notes_from_labels, resolution_context
    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True, "acp:ag-acp": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )

    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.prefs.patch_namespace(OWNER, "agent_controls", {"version": 1, "agents": {}})
    env.prefs.patch_namespace(
        OWNER, "calling_defaults", {HOST: {"codex": {"model": "new/x", "effort": "high"}}}
    )

    context = await resolution_context(
        host=HOST, owner=OWNER, preferences=env.prefs, catalogs=env.catalogs
    )
    res = context.resolve("codex", "new/x", "session")
    assert (res.model, res.outcome) == ("new/x", "exact")
    assert context.notes == []

    preview = await env.client.get(
        "/v1/calling-defaults/resolve",
        params={"host_id": HOST, "agent_id": env.agent},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["model"] == "new/x"
    assert preview.json()["notes"] == []

    json_resp = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": env.agent,
            "host_id": HOST,
            "workspace": "/opt/work/example",
            "model_override": "new/x",
            "initial_items": [],
        },
    )
    assert json_resp.status_code == 201, json_resp.text
    json_body = json_resp.json()
    assert json_body["model_override"] == "new/x"
    assert json_body["requested"] == "new/x"
    assert notes_from_labels(json_body["labels"]) == []

    non_acp_bundle = build_agent_bundle(
        name="empty-non-acp",
        include_llm=False,
        executor={"type": "omnigent", "model": "new/x", "config": {"harness": "codex"}},
    )
    non_acp_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        non_acp_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert non_acp_resp.status_code == 201, non_acp_resp.text
    assert non_acp_resp.json()["notes"] == []

    env.catalogs.upsert(HOST, "acp:ag-acp", [{"id": "new/x"}], 1)
    acp_bundle = build_agent_bundle(
        name="empty-acp",
        include_llm=False,
        executor={"type": "omnigent", "model": "new/x", "config": {"harness": "acp:ag-acp"}},
    )
    acp_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        acp_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert acp_resp.status_code == 201, acp_resp.text
    assert acp_resp.json()["notes"] == []


async def test_single_non_acp_bundle_persists_final_mapped_override(references_env, monkeypatch):
    """H1: explicit model on a single non-ACP bundle persists the mapped selection B."""
    from unittest.mock import AsyncMock

    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )
    single_bundle = build_agent_bundle(
        name="non-acp-explicit-override",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex"}},
    )
    resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        single_bundle,
        metadata={
            "host_id": HOST,
            "workspace": "/opt/work/example",
            "model_override": "claude-opus",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    saved = env.app.state.conversation_store.get_conversation(body["session_id"])
    assert saved is not None and saved.model_override == "new/x"


async def test_unverified_host_catalog_refuses_mapped_create_without_promotion(
    references_env, monkeypatch
):
    """H2: missing, empty, or errored host catalogs refuse mapped picks naming A -> B."""
    import uuid
    from unittest.mock import AsyncMock

    env = references_env
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )

    missing_host = uuid.uuid4().hex
    env.hosts.upsert_on_connect(missing_host, "missing-host", OWNER)
    missing_conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    empty_host = uuid.uuid4().hex
    env.hosts.upsert_on_connect(empty_host, "empty-host", OWNER)
    env.catalogs.upsert(empty_host, "codex", [], 1)
    failed_host = uuid.uuid4().hex
    env.hosts.upsert_on_connect(failed_host, "failed-host", OWNER)
    env.catalogs.mark_error(failed_host, "codex", "probe failed")
    monkeypatch.setattr(
        env.app.state.host_registry,
        "get",
        lambda host: missing_conn if host in {missing_host, empty_host, failed_host} else None,
    )

    for target_host in (missing_host, empty_host, failed_host):
        resp = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": env.agent,
                "host_id": target_host,
                "workspace": "/opt/work/example",
                "model_override": "claude-opus",
                "initial_items": [],
            },
        )
        assert resp.status_code == 400, (target_host, resp.text)
        assert "claude-opus \u2192 new/x" in resp.text, (target_host, resp.text)


@pytest.mark.parametrize("destination", ["configured", "ambient", "inherited"])
async def test_managed_session_choice_uses_managed_provider_catalog(
    references_env, db_uri, monkeypatch, destination
):
    """H2: managed Session Choice checks the managed provider list, not the routing host."""
    import time
    from typing import Any
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.session_choice_runtime import CHOICE_PROTOCOL_HEADER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    # Keep HOST's catalog fresh so Session Choice reads real host models instead of
    # falling back to an errored/unverified host cache during managed admission.
    env.catalogs.upsert(HOST, "codex", [{"id": "new/x"}, {"id": "new/y"}], int(time.time()))
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.app.state.permission_store = permissions

    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    parent = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
    )
    permissions.grant(OWNER, parent.id, LEVEL_OWNER)

    choice_doc = {
        "enabled": True,
        "strategy": "drain",
        "workTypes": [{"id": "work", "label": "Work", "aliases": []}],
        "defaultWorkType": "work",
        "presets": [
            {
                "id": "p0",
                "name": "Default",
                "links": [{"agent": env.agent, "model": "claude-opus", "meter": "pool-0"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {"agent": env.agent, "model": "claude-opus", "meter": "pool-0"}
                            ],
                            "weight": 1,
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        OWNER, choice_doc, env.prefs.session_choice(OWNER)["revision"]
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )

    class _FakeManagedCatalog:
        def __init__(self, models: list[dict[str, Any]], default_model: str) -> None:
            self.models = models
            self.default_model = default_model

        async def prepare(
            self,
            provider: str | None,
            harness: str,
            user_id: str | None,
            agent_auth: object = None,
        ) -> dict[str, Any] | None:
            if destination == "ambient":
                return None
            return {
                "version": 1,
                "target_id": "sandbox:agent_sandbox",
                "configuration_revision": "rev-1",
                "harness": harness,
                "owner_id": OWNER,
                "runtime_config": {
                    "providers": {
                        "bifrost": {
                            "kind": "gateway",
                            "openai": {
                                "base_url": "https://gateway.example/v1",
                                "api_key_ref": "env:KEY",
                                "wire_api": "responses",
                            },
                        }
                    },
                    "inference": {
                        "harnesses": {
                            harness: {
                                "provider": "bifrost",
                                "default_model": self.default_model,
                                "model_allowlist": [row["id"] for row in self.models],
                            }
                        }
                    },
                },
                "model_discovery": {},
                "connections": {},
                "catalog": {
                    "configured": True,
                    "configuration_revision": "rev-1",
                    "provider_label": "Bifrost",
                    "default_model": self.default_model,
                    "status": "ready",
                    "models": list(self.models),
                },
            }

        async def catalog(self, snapshot: dict[str, Any]) -> dict[str, Any]:
            if destination == "inherited" and snapshot["harness"] == "codex":
                return {**snapshot["catalog"], "models": list(self.models)}
            return dict(snapshot["catalog"])

        async def ambient_catalog(self, provider, harness, user_id):
            return {
                "status": "ready",
                "default_model": self.default_model,
                "models": list(self.models),
            }

    env.app.state.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            provider="agent_sandbox",
            server_url="http://test",
            launcher_factory=lambda: None,
            token_ttl_s=100,
        )
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._run_managed_launch",
        AsyncMock(),
    )

    # Routing HOST offers new/x, but managed sandbox only offers managed/only -> must refuse.
    env.app.state.inference_catalog = _FakeManagedCatalog(
        [{"id": "managed/only", "isDefault": True}], "managed/only"
    )
    headers = {CHOICE_PROTOCOL_HEADER: "1"}
    if destination == "inherited":
        snapshot = await env.app.state.inference_catalog.prepare("agent_sandbox", "codex", OWNER)
        snapshot["harness"] = "claude"
        bindings = snapshot["runtime_config"]["inference"]["harnesses"]
        bindings["claude"] = dict(bindings["codex"])
        parent = env.app.state.conversation_store.create_conversation(
            agent_id=env.agent,
            host_id=HOST,
            workspace="/opt/work/example",
            inference_snapshot=snapshot,
        )
        permissions.grant(OWNER, parent.id, LEVEL_OWNER)
    else:
        refused = await env.client.post(
            "/v1/sessions",
            headers=headers,
            json={
                "parent_session_id": parent.id,
                "host_type": "managed",
                "sandbox_provider": "agent_sandbox",
                "work_type": "work",
            },
        )
        assert refused.status_code in {400, 409}, refused.text
        assert "claude-opus \u2192 new/x" in refused.text, refused.text

    # Managed sandbox offers managed/b (while routing HOST does not) -> must admit with managed/b.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "managed/b"}}}}},
    )
    env.app.state.inference_catalog = _FakeManagedCatalog(
        [{"id": "managed/only", "isDefault": True}, {"id": "managed/b"}, {"id": "managed/c"}],
        "managed/only",
    )
    if destination == "ambient":
        from omnigent.server.routes import sandbox_inference

        prepare_create = sandbox_inference.prepare_create_inference

        async def retarget_after_admission(*args, **kwargs):
            env.prefs.patch_namespace(
                OWNER,
                "agent_controls",
                {
                    "version": 1,
                    "agents": {
                        "codex": {
                            "model": {
                                "map": {"claude-opus": "managed/c", "managed/b": "managed/c"}
                            }
                        }
                    },
                },
            )
            return await prepare_create(*args, **kwargs)

        monkeypatch.setattr(
            sandbox_inference, "prepare_create_inference", retarget_after_admission
        )
    admitted = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": parent.id,
            "host_type": "managed",
            "sandbox_provider": "agent_sandbox",
            "work_type": "work",
        },
    )
    assert admitted.status_code == 201, admitted.text
    assert admitted.json()["model_override"] == "managed/b"


@pytest.mark.parametrize("paused", [False, True], ids=["available", "paused"])
async def test_release_choice_ignores_later_model_map_edits(
    references_env, db_uri, monkeypatch, paused
):
    """H4: releasing an already-queued session keeps its saved model and pool."""
    import time

    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.session_choice import (
        SLOT_LABEL,
        Choice,
        Link,
    )
    from omnigent.server.session_choice_runtime import choice_labels, choice_record, release_choice
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.app.state.permission_store = permissions

    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "claude-opus"}], int(time.time()))
    choice_doc = {
        "enabled": True,
        "strategy": "drain",
        "workTypes": [{"id": "work", "label": "Work", "aliases": []}],
        "defaultWorkType": "work",
        "presets": [
            {
                "id": "p0",
                "name": "Default",
                "links": [{"agent": env.agent, "model": "claude-opus", "meter": "pool-orig"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {"agent": env.agent, "model": "claude-opus", "meter": "pool-orig"}
                            ],
                            "weight": 1,
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        OWNER, choice_doc, env.prefs.session_choice(OWNER)["revision"]
    )

    queued_link = Link(agent=env.agent, model="claude-opus", meter="pool-orig")
    queued_choice = Choice(
        "hold", "work", queued_link, 1, "pool-orig", "busy", saved_revision="rev-0"
    )
    labels = {
        **choice_labels(queued_choice, f"{HOST}:codex:claude-opus"),
        SLOT_LABEL: f"queued@{HOST}@pool-orig@100",
    }
    conv = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="claude-opus",
        labels=labels,
    )
    permissions.grant(OWNER, conv.id, LEVEL_OWNER)

    # An edit affects new choices while the queued choice retains its saved model.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )
    if paused:
        choice_doc["limits"]["pool-orig"] = {"maxRunning": 0}
        env.prefs.replace_session_choice(
            OWNER, choice_doc, env.prefs.session_choice(OWNER)["revision"]
        )
    released = await release_choice(env.app, conv, HOST)
    assert released is not paused
    updated = env.app.state.conversation_store.get_conversation(conv.id)
    assert updated is not None
    if paused:
        assert updated.labels[SLOT_LABEL] == labels[SLOT_LABEL]
    record = choice_record(updated)
    assert record is not None
    assert record["model"] == "claude-opus"
    assert record["pool"] == "pool-orig"


async def test_empty_model_map_acp_bundle_with_aliases_matches_base(references_env, monkeypatch):
    """H6: empty model.map leaves ACP bundle creates with provider aliases identical to base."""
    from unittest.mock import AsyncMock

    from omnigent.models.model_reference import ALIASES_NAMESPACE
    from omnigent.server.model_resolution import notes_from_labels
    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"acp:ag-acp": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.catalogs.upsert(HOST, "acp:ag-acp", [{"id": "new/x"}], 1)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["legacy", "new"]]})
    env.prefs.patch_namespace(OWNER, "agent_controls", {"version": 1, "agents": {}})

    acp_bundle = build_agent_bundle(
        name="acp-alias-empty-map",
        include_llm=False,
        executor={"type": "omnigent", "model": "legacy/x", "config": {"harness": "acp:ag-acp"}},
    )
    resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        acp_bundle,
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    saved = env.app.state.conversation_store.get_conversation(body["session_id"])
    assert saved is not None and saved.model_override is None
    assert notes_from_labels(body["labels"]) == [
        {
            "host": HOST,
            "model": "legacy/x",
            "outcome": "missing",
            "saved": "legacy/x",
            "setting": "session",
        }
    ]

    # When resolved by resolve_app_session_model ("local" has the alias pair too), base writes
    # "setting": "session" and never leaves a create-time "explicit" note on an empty map.
    env.prefs.patch_namespace("local", ALIASES_NAMESPACE, {"pairs": [["legacy", "new"]]})

    explicit_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        acp_bundle,
        metadata={
            "host_id": HOST,
            "workspace": "/opt/work/example",
            "model_override": "legacy/x",
        },
    )
    assert explicit_resp.status_code == 201, explicit_resp.text
    explicit_body = explicit_resp.json()
    explicit_saved = env.app.state.conversation_store.get_conversation(explicit_body["session_id"])
    assert explicit_saved is not None and explicit_saved.model_override == "new/x"
    assert notes_from_labels(explicit_body["labels"]) == [
        {
            "host": HOST,
            "model": "new/x",
            "outcome": "renamed",
            "saved": "legacy/x",
            "setting": "session",
        }
    ]


async def test_create_and_patch_reject_client_model_resolution_labels(references_env, monkeypatch):
    """H7: clients cannot seed or patch server-internal omnigent.model_resolution labels."""
    from unittest.mock import AsyncMock

    from tests._helpers.session import post_session_bundle

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )
    env.prefs.patch_namespace(
        OWNER, "calling_defaults", {HOST: {"codex": {"model": "new/x", "effort": "high"}}}
    )

    for bad_key in ("omnigent.model_resolution", "omnigent.model_resolution.0"):
        json_bad = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": env.agent,
                "host_id": HOST,
                "workspace": "/opt/work/example",
                "model_override": "claude-opus",
                "labels": {bad_key: '[{"saved":"fake","model":"fake","outcome":"mapped"}]'},
                "initial_items": [],
            },
        )
        assert json_bad.status_code == 400, (bad_key, json_bad.text)

        bundle = build_agent_bundle(
            name="forged-label-bundle",
            include_llm=False,
            executor={"type": "omnigent", "config": {"harness": "codex"}},
        )
        bundle_bad = await post_session_bundle(
            env.client.post,
            "/v1/sessions",
            bundle,
            metadata={
                "host_id": HOST,
                "workspace": "/opt/work/example",
                "labels": {bad_key: "[]"},
            },
        )
        assert bundle_bad.status_code == 400, (bad_key, bundle_bad.text)

    created = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": env.agent,
            "host_id": HOST,
            "workspace": "/opt/work/example",
            "initial_items": [],
        },
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    for bad_key in ("omnigent.model_resolution", "omnigent.model_resolution.0"):
        patched = await env.client.patch(
            f"/v1/sessions/{sid}",
            json={"labels": {bad_key: "[]"}},
        )
        assert patched.status_code == 400, (bad_key, patched.text)


async def test_session_choice_required_model_maps_and_carries_provenance_onto_target_link(
    references_env, db_uri, monkeypatch
):
    """M1: required_model A with A -> B rejects missing B and records A -> B onto link B."""
    from unittest.mock import AsyncMock

    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.session_choice_runtime import CHOICE_PROTOCOL_HEADER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.app.state.permission_store = permissions

    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    parent = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example"
    )
    permissions.grant(OWNER, parent.id, LEVEL_OWNER)

    choice_doc = {
        "enabled": True,
        "strategy": "drain",
        "workTypes": [{"id": "work", "label": "Work", "aliases": []}],
        "defaultWorkType": "work",
        "presets": [
            {
                "id": "p0",
                "name": "Default",
                "links": [{"agent": env.agent, "model": "new/x", "meter": "pool-0"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [{"agent": env.agent, "model": "new/x", "meter": "pool-0"}],
                            "weight": 1,
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        OWNER, choice_doc, env.prefs.session_choice(OWNER)["revision"]
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"requested/a": "new/x"}}}}},
    )

    headers = {CHOICE_PROTOCOL_HEADER: "1"}
    ok = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": parent.id,
            "work_type": "work",
            "model_override": "requested/a",
        },
    )
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["model_override"] == "new/x"
    assert body["requested"] == "requested/a"
    assert any(
        n["setting"] == "session_choice"
        and n["saved"] == "requested/a"
        and n["model"] == "new/x"
        and n["outcome"] == "mapped"
        for n in notes_from_labels(body["labels"])
    )

    # Missing target must refuse naming requested/a -> missing/b even when link=missing/b.
    choice_doc_missing = {
        **choice_doc,
        "presets": [
            {
                "id": "p0",
                "name": "Default",
                "links": [{"agent": env.agent, "model": "missing/b", "meter": "pool-0"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {"agent": env.agent, "model": "missing/b", "meter": "pool-0"}
                            ],
                            "weight": 1,
                        }
                    ]
                ]
            }
        },
    }
    env.prefs.replace_session_choice(
        OWNER, choice_doc_missing, env.prefs.session_choice(OWNER)["revision"]
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"requested/a": "missing/b"}}}}},
    )
    missing = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": parent.id,
            "work_type": "work",
            "model_override": "requested/a",
        },
    )
    assert missing.status_code == 409, missing.text
    assert "requested/a \u2192 missing/b" in missing.text, missing.text


async def test_executor_model_default_and_hostless_multipart_reach_model_map(
    references_env, monkeypatch
):
    """M2: authored executor.model defaults and hostless/parent-host multipart hit model.map."""
    from unittest.mock import AsyncMock

    from omnigent.server.model_resolution import notes_from_labels
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import create_test_agent

    env = references_env
    conn = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    stub_host_launch(monkeypatch, env)
    registered = await create_test_agent(
        env.client,
        include_llm=False,
        executor={"type": "omnigent", "model": "claude-opus", "config": {"harness": "codex"}},
    )
    env.prefs.patch_namespace(OWNER, "calling_defaults", None)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )
    created_default = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": registered["id"],
            "host_id": HOST,
            "workspace": "/opt/work/example",
            "initial_items": [],
        },
    )
    assert created_default.status_code == 201, created_default.text
    assert created_default.json()["model_override"] == "new/x"
    assert any(
        n["setting"] == "agent_default" and n["saved"] == "claude-opus" and n["model"] == "new/x"
        for n in notes_from_labels(created_default.json()["labels"])
    )

    # Hostless non-ACP single bundle with a matching rule must refuse (no positive evidence).
    single_bundle = build_agent_bundle(
        name="hostless-non-acp",
        include_llm=False,
        executor={"type": "omnigent", "model": "claude-opus", "config": {"harness": "codex"}},
    )
    hostless = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        single_bundle,
        metadata={"workspace": "/opt/work/example"},
    )
    assert hostless.status_code == 400, hostless.text
    assert "claude-opus \u2192 new/x" in hostless.text, hostless.text

    # Child upload inheriting parent host resolves against parent host catalog.
    parent = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example"
    )
    child_resp = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        single_bundle,
        metadata={"parent_session_id": parent.id, "workspace": "/opt/work/example"},
    )
    assert child_resp.status_code == 201, child_resp.text
    child_saved = env.app.state.conversation_store.get_conversation(
        child_resp.json()["session_id"]
    )
    assert child_saved is not None and child_saved.model_override == "new/x"


async def test_managed_session_choice_empty_map_keeps_base_host_candidate_and_alias_selection(
    references_env, monkeypatch
):
    import time
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from omnigent.server.session_choice import choose, parse_session_choice
    from omnigent.server.session_choice_runtime import context_request
    from tests.server.helpers import create_test_agent

    env = references_env
    env.prefs.patch_namespace(OWNER, "calling_defaults", None)
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    env.catalogs.upsert(
        HOST,
        "codex",
        [{"id": "host/default", "isDefault": True}, {"id": "new/x"}],
        int(time.time()),
    )
    host = SimpleNamespace(
        hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
    )
    monkeypatch.setattr(env.app.state.host_registry, "get", lambda _: host)
    catalog = AsyncMock(
        return_value={
            "status": "ready",
            "default_model": "sandbox/default",
            "models": [
                {"id": "sandbox/default", "isDefault": True},
                {"id": "sandbox/only"},
            ],
        }
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sandbox_inference.resolve_sandbox_catalog", catalog
    )
    agent = await create_test_agent(
        env.client,
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex"}},
    )
    agent_id = agent["id"]
    presets = [
        {"id": name, "name": name, "links": [{"agent": agent_id, **model}]}
        for name, model in (
            ("sandbox_only", {"model": "sandbox/only"}),
            ("default", {}),
            ("alias", {"model": "old/x"}),
            ("mapped", {"model": "saved/model"}),
        )
    ]
    settings = parse_session_choice(
        {
            "schemaVersion": 2,
            "enabled": True,
            "strategy": "drain",
            "workTypes": [{"id": "work", "label": "Work", "aliases": []}],
            "defaultWorkType": "work",
            "presets": presets,
            "hosts": {
                HOST: {
                    "work": [
                        [{"preset": preset["id"], "links": preset["links"], "weight": 1}]
                        for preset in presets
                    ]
                }
            },
            "limits": {},
            "limitRules": [],
        }
    )
    for model_map in ({}, {"saved/model": "sandbox/only"}):
        env.prefs.patch_namespace(
            OWNER,
            "agent_controls",
            {"version": 1, "agents": {"codex": {"model": {"map": model_map}}}},
        )
        request = await context_request(
            env.app, OWNER, HOST, settings, None, load_controls=True, managed=True
        )
        default = choose(
            settings, "work", replace(request, pin="default"), {}, {}, {}, {}, {}, now=100.0
        )
        assert default.link is not None and default.link.model == "host/default"
        alias = choose(
            settings, "work", replace(request, pin="alias"), {}, {}, {}, {}, {}, now=100.0
        )
        assert alias.link is not None and alias.link.model == "new/x"
        sandbox_only = choose(
            settings, "work", replace(request, pin="sandbox_only"), {}, {}, {}, {}, {}, now=100.0
        )
        assert sandbox_only.link is not None and sandbox_only.link.model == "sandbox/only"
        assert sandbox_only.notes[0]["outcome"] == "missing"
        if model_map:
            mapped = choose(
                settings, "work", replace(request, pin="mapped"), {}, {}, {}, {}, {}, now=100.0
            )
            assert mapped.link is not None and mapped.link.model == "sandbox/only"
            assert mapped.notes[0]["saved"] == "saved/model"
            assert mapped.notes[0]["outcome"] == "mapped"
        else:
            catalog.assert_not_awaited()

    host.hello.configured_harnesses["codex"] = False
    request = await context_request(
        env.app, OWNER, HOST, settings, None, load_controls=True, managed=True
    )
    verified = choose(
        settings, "work", replace(request, pin="mapped"), {}, {}, {}, {}, {}, now=100.0
    )
    assert verified.link is not None and verified.link.model == "sandbox/only"
    unmapped = choose(
        settings, "work", replace(request, pin="sandbox_only"), {}, {}, {}, {}, {}, now=100.0
    )
    assert unmapped.link is None
    assert any(candidate.why == "unavailable" for candidate in unmapped.skipped)
