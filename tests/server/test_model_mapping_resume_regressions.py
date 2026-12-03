"""Regressions at session creation, resume and library launch boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from omnigent.member_snapshot import member_label_key, parse_member_entry
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.bundles import bundle_location, validate_agent_bundle
from omnigent.server.custom_agent_bundles import project_members
from omnigent.server.library_agent_launch import LibraryAgentLaunch, launch_library_agent
from omnigent.server.model_resolution import (
    notes_from_labels,
    resolution_labels,
    resolve_session_model,
)
from omnigent.server.startup_admission import StartupQueued
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle
from tests.server.test_model_references import HOST, OWNER
from tests.server.test_model_references import references_env as references_env


def controls(mapping):
    return {"version": 1, "agents": {"codex": {"model": {"map": mapping}}}}


def permissions_for(env, db_uri, conversation):
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, conversation.id, LEVEL_OWNER)
    return permissions


async def resume(env, conversation, permissions):
    return await resolve_session_model(
        conversation,
        conversations=env.app.state.conversation_store,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )


async def test_resume_after_binding_keeps_hostless_mapping(references_env, db_uri):
    env = references_env
    env.prefs.patch_namespace(OWNER, "agent_controls", controls({"new/x": "new/y"}))
    note = {
        "setting": "session",
        "saved": "old/pick",
        "model": "new/x",
        "outcome": "mapped",
        "host": "",
    }
    store = env.app.state.conversation_store
    conversation = store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/x",
        labels=resolution_labels([note]),
    )
    result = await resume(env, conversation, permissions_for(env, db_uri, conversation))
    saved = store.get_conversation(conversation.id)
    assert result.model_override == saved.model_override == "new/x"
    assert note in notes_from_labels(saved.labels)


async def test_resume_does_not_overwrite_a_newer_patch(references_env, db_uri, monkeypatch):
    from omnigent.server import model_resolution

    env = references_env
    env.prefs.patch_namespace(OWNER, "agent_controls", controls({"old/pick": "new/x"}))
    store = env.app.state.conversation_store
    conversation = store.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/example", model_override="old/pick"
    )
    permissions = permissions_for(env, db_uri, conversation)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._validate_session_model_selection",
        lambda *_: None,
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._resolve_harness", lambda *_, **__: "codex"
    )
    original = model_resolution.resolution_context
    patched = False

    async def interleave(**kwargs):
        nonlocal patched
        context = await original(**kwargs)
        if not patched:
            patched = True
            response = await env.client.patch(
                f"/v1/sessions/{conversation.id}", json={"model_override": "new/y"}
            )
            assert response.status_code == 200, response.text
        return context

    monkeypatch.setattr(model_resolution, "resolution_context", interleave)
    result = await resume(env, conversation, permissions)
    saved = store.get_conversation(conversation.id)
    assert result.model_override == saved.model_override == "new/y"
    assert not any(note.get("saved") == "old/pick" for note in notes_from_labels(saved.labels))


def joint_bundle():
    return build_agent_bundle(
        name="joint",
        include_llm=False,
        executor={"type": "omnigent", "model": "lead/model", "config": {"harness": "codex"}},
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


async def test_create_and_resume_keep_overlong_member_with_warning(
    references_env, db_uri, monkeypatch
):
    from omnigent.server.routes._sessions import helpers

    env = references_env
    target = "very-long-target-name-" * 10 + "abcdefghijklmnopqrst"
    for owner in (OWNER, "local"):
        env.prefs.patch_namespace(owner, "agent_controls", controls({"old/pick": target}))
    env.catalogs.upsert(HOST, "codex", [{"id": target}, {"id": "lead/model"}], 10)
    monkeypatch.setattr(
        helpers,
        "_host_model_options_via_registry",
        AsyncMock(return_value=[{"id": target}, {"id": "lead/model"}]),
    )
    monkeypatch.setattr(
        env.app.state.host_registry,
        "get",
        lambda _: SimpleNamespace(
            hello=SimpleNamespace(configured_harnesses={"codex": True}, capabilities=[])
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.routes._workspace_validation.validate_workspace",
        AsyncMock(return_value="/opt/work/example"),
    )
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
    response = await post_session_bundle(
        env.client.post,
        "/v1/sessions",
        joint_bundle(),
        metadata={"host_id": HOST, "workspace": "/opt/work/example"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body.get("warnings"), body
    store = env.app.state.conversation_store
    conversation = store.get_conversation(body["session_id"])
    assert (
        parse_member_entry(conversation.labels[member_label_key("worker")])["model"] == "old/pick"
    )
    result = await resume(env, conversation, permissions_for(env, db_uri, conversation))
    saved = store.get_conversation(conversation.id)
    assert parse_member_entry(result.labels[member_label_key("worker")])["model"] == "old/pick"
    assert parse_member_entry(saved.labels[member_label_key("worker")])["model"] == "old/pick"
    assert any(note.get("target") == target for note in notes_from_labels(saved.labels))


async def test_library_members_use_owner_rules_but_lead_keeps_saved_model(
    references_env, monkeypatch
):
    from omnigent.server.routes._sessions import helpers

    env = references_env
    env.prefs.patch_namespace(
        OWNER, "agent_controls", controls({"old/pick": "new/y", "lead/model": "new/x"})
    )
    bundle = joint_bundle()
    agent_id = "ca_" + uuid4().hex
    location = bundle_location(agent_id, bundle)
    env.app.state.artifact_store.put(location, bundle)
    env.custom.create(
        OWNER,
        {
            "id": agent_id,
            "name": "joint",
            "harness": "codex",
            "model": "lead/model",
            "members": project_members(validate_agent_bundle(bundle)),
            "bundle_location": location,
        },
    )
    monkeypatch.setattr(
        helpers,
        "_host_model_options_via_registry",
        AsyncMock(return_value=[{"id": "lead/model"}, {"id": "new/x"}, {"id": "new/y"}]),
    )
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
    assert saved.model_override is None
    assert parse_member_entry(saved.labels[member_label_key("worker")])["model"] == "new/y"
    assert any(
        note.get("saved") == "old/pick" and note.get("model") == "new/y" for note in result.notes
    )
