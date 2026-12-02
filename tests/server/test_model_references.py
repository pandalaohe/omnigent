"""Saved models resolve at create, resume and library launch boundaries."""

from types import SimpleNamespace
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


async def test_legacy_and_explicit_create_values_resolve_and_missing_is_unknown(references_env):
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
    warnings = []
    missing = await resolve_create_calling_stores(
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
        warnings=warnings,
    )
    assert missing.model == "old/x" and missing.notes[0]["outcome"] == "missing"
    assert any("passing it to the host unchanged" in warning for warning in warnings)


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

    # Hostless existing session resume keeps base behavior (does not apply model.map).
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


async def test_live_patch_and_fork_keep_base_behavior_when_model_map_is_set(
    references_env, db_uri, monkeypatch
):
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
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"alias-request": "old/x"}}}},
        },
    )
    env.prefs.patch_namespace("local", ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    env.prefs.patch_namespace(
        "local",
        "agent_controls",
        {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"alias-request": "old/x"}}}},
        },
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

    patched = await env.client.patch(
        f"/v1/sessions/{conv.id}", json={"model_override": "alias-request"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["model_override"] == "alias-request"
    assert patched.json()["requested"] == "alias-request"
    saved = env.app.state.conversation_store.get_conversation(conv.id)
    assert saved is not None and saved.model_override == "alias-request"
    assert notes_from_labels(saved.labels) == []

    forked = await env.client.post(
        f"/v1/sessions/{conv.id}/fork", json={"model_override": "default"}
    )
    assert forked.status_code == 201, forked.text
    assert forked.json()["model_override"] is None
    assert forked.json()["requested"] is None


async def test_bundle_create_carries_calling_default_mapping_provenance(
    references_env, monkeypatch
):
    from unittest.mock import AsyncMock

    from omnigent.server.startup_admission import StartupQueued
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
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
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
        )
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    from omnigent.server.startup_admission import StartupQueued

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
        )
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    from omnigent.server.startup_admission import StartupQueued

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
        )
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
    )
    from omnigent.server.startup_admission import StartupQueued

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

    from omnigent.server.startup_admission import StartupQueued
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
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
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


async def test_managed_session_choice_uses_managed_provider_catalog(
    references_env, db_uri, monkeypatch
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
        )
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
        ) -> dict[str, Any]:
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
            return dict(snapshot["catalog"])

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
        [{"id": "managed/only", "isDefault": True}, {"id": "managed/b"}], "managed/only"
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


async def test_release_choice_ignores_later_model_map_edits(references_env, db_uri, monkeypatch):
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

    # Add a later model.map rule and drop claude-opus if it wasn't mapped: release must NOT remap.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
    )
    released = await release_choice(env.app, conv, HOST)
    assert released is True
    updated = env.app.state.conversation_store.get_conversation(conv.id)
    assert updated is not None
    record = choice_record(updated)
    assert record is not None
    assert record["model"] == "claude-opus"
    assert record["pool"] == "pool-orig"


async def test_empty_model_map_acp_bundle_with_aliases_matches_base(references_env, monkeypatch):
    """H6: empty model.map leaves ACP bundle creates with provider aliases identical to base."""
    from unittest.mock import AsyncMock

    from omnigent.models.model_reference import ALIASES_NAMESPACE
    from omnigent.server.model_resolution import notes_from_labels
    from omnigent.server.startup_admission import StartupQueued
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
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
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

    from omnigent.server.startup_admission import StartupQueued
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
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"claude-opus": "new/x"}}}}},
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
    from omnigent.server.startup_admission import StartupQueued
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.app.state.permission_store = permissions

    conn = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={"codex": True},
            capabilities=[CAP_CACHED_MODEL_OPTIONS],
        )
    )
    monkeypatch.setattr(
        env.app.state.host_registry, "get", lambda host: conn if host == HOST else None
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
    from omnigent.server.startup_admission import StartupQueued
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
    monkeypatch.setattr(
        env.app.state.host_registry,
        "admit_launch",
        AsyncMock(side_effect=StartupQueued(None)),
        raising=False,
    )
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
