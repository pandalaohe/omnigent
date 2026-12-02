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

    # Hostless create/resolve also applies model.map once cleanly.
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
    assert updated_hostless is not None and updated_hostless.model_override == "new/x"

    # A missing mapped target keeps the original selection instead of breaking launch.
    missing_warnings: list[str] = []
    missing_res = await resolve_create_calling_stores(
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
        warnings=missing_warnings,
    )
    assert missing_res.model == "missing-target-key"
    assert missing_res.model_resolution.outcome == "fallback"
    assert missing_res.model_resolution.attempted == "not/on-host"
    assert missing_warnings == [
        "Mapping missing-target-key to not/on-host failed "
        "(not/on-host is not in this host's model catalog.); keeping missing-target-key."
    ]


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


async def test_member_mapping_that_exceeds_snapshot_cap_keeps_original(references_env, db_uri):
    from omnigent.member_snapshot import member_label_key, parse_member_entry
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import notes_from_labels, resolve_session_model
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    oversized = "x" * 256
    env.catalogs.upsert(HOST, "codex", [{"id": "old/x"}, {"id": oversized}], 3)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/y": oversized}}}}},
    )
    key = member_label_key("worker")
    from omnigent.member_snapshot import encode_member_entry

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
                    "model": "old/y",
                    "effort": "high",
                    "lead": False,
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
    assert saved is not None
    assert parse_member_entry(saved.labels[key])["model"] == "old/y"
    assert any(
        note["setting"] == "member:worker"
        and note["saved"] == note["model"] == "old/y"
        and note["outcome"] == "fallback"
        for note in notes_from_labels(saved.labels)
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


async def test_live_patch_uses_shared_mapping_before_provider_rename(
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
    # Session routes in this single-user app resolve their control owner as local.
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
    session_id = conv.id
    from omnigent.server.model_resolution import resolution_context

    context = await resolution_context(
        host=HOST, owner=OWNER, preferences=env.prefs, catalogs=env.catalogs
    )
    assert context.resolve("codex", "alias-request", "patch").model == "new/x"
    from omnigent.server import model_resolution as model_resolution_module

    seen: dict[str, object] = {}
    real_resolution_context = model_resolution_module.resolution_context

    async def capture_resolution_context(**kwargs):
        captured = await real_resolution_context(**kwargs)
        seen["owner"] = kwargs["owner"]
        seen["controls"] = captured.controls
        original_resolve = captured.resolve

        def resolve(harness, saved, setting):
            seen["harness"] = harness
            seen["saved"] = saved
            result = original_resolve(harness, saved, setting)
            seen["resolved"] = result.model
            return result

        captured.resolve = resolve
        return captured

    monkeypatch.setattr(model_resolution_module, "resolution_context", capture_resolution_context)

    patched = await env.client.patch(
        f"/v1/sessions/{session_id}", json={"model_override": "alias-request"}
    )
    assert patched.status_code == 200, patched.text
    assert seen == {
        "owner": "local",
        "controls": {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"alias-request": "old/x"}}}},
        },
        "harness": "codex",
        "saved": "alias-request",
        "resolved": "new/x",
    }
    saved = env.app.state.conversation_store.get_conversation(session_id)
    assert saved is not None and saved.model_override == "new/x"
    assert patched.json()["model_override"] == "new/x"
    assert patched.json()["requested"] == "alias-request"
    saved = env.app.state.conversation_store.get_conversation(session_id)
    assert saved is not None
    assert any(
        note["saved"] == "alias-request"
        and note["model"] == "new/x"
        and note["outcome"] == "mapped"
        for note in notes_from_labels(saved.labels)
    )


async def test_fork_clear_maps_the_effective_agent_default(references_env, db_uri):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"old/x": "new/x"}}}}},
    )
    source = env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    permissions.grant(OWNER, source.id, LEVEL_OWNER)
    forked = await env.client.post(
        f"/v1/sessions/{source.id}/fork", json={"model_override": "default"}
    )
    assert forked.status_code == 201, forked.text
    assert forked.json()["model_override"] == "new/x"
    assert forked.json()["requested"] == "old/x"


async def test_bundle_create_carries_calling_default_mapping_provenance(references_env):
    from tests._helpers.session import post_session_bundle

    env = references_env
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
        metadata={},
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


async def test_child_session_with_host_id_none_resolves_prior_labels_against_effective_host(
    references_env, db_uri
):
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        ResolutionNote,
        notes_from_labels,
        resolution_labels,
        resolve_session_model,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    conversations = env.app.state.conversation_store
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {
                "codex": {
                    "model": {
                        "map": {
                            "requested/a": "resolved/b",
                        }
                    }
                }
            },
        },
    )
    env.catalogs.upsert(HOST, "codex", [{"id": "requested/a"}, {"id": "resolved/b"}], 5)

    parent = conversations.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
    )
    permissions.grant(OWNER, parent.id, LEVEL_OWNER)

    mapped_child = conversations.create_conversation(
        agent_id=env.agent,
        host_id=None,
        parent_conversation_id=parent.id,
        model_override="resolved/b",
        labels=resolution_labels(
            [ResolutionNote("session", "requested/a", "resolved/b", "mapped", HOST).payload()]
        ),
    )
    await resolve_session_model(
        mapped_child,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved_mapped = conversations.get_conversation(mapped_child.id)
    assert saved_mapped is not None
    assert saved_mapped.host_id is None
    assert saved_mapped.model_override == "resolved/b"
    assert notes_from_labels(saved_mapped.labels) == [
        {
            "setting": "session",
            "saved": "requested/a",
            "model": "resolved/b",
            "outcome": "mapped",
            "host": HOST,
        }
    ]

    fallback_child = conversations.create_conversation(
        agent_id=env.agent,
        host_id=None,
        parent_conversation_id=parent.id,
        model_override="requested/a",
        labels=resolution_labels(
            [ResolutionNote("session", "requested/a", "requested/a", "fallback", HOST).payload()]
        ),
    )
    await resolve_session_model(
        fallback_child,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    saved_fallback = conversations.get_conversation(fallback_child.id)
    assert saved_fallback is not None
    assert saved_fallback.model_override == "requested/a"
    assert notes_from_labels(saved_fallback.labels) == [
        {
            "setting": "session",
            "saved": "requested/a",
            "model": "requested/a",
            "outcome": "fallback",
            "host": HOST,
            "attempted": "resolved/b",
            "reason": "resolved/b is not in this host's model catalog.",
        }
    ]


async def test_resolved_model_stays_idempotent_across_fork_joint_and_calling_dispatch(
    references_env, db_uri
):
    from omnigent.member_snapshot import (
        MEMBER_LABEL_PREFIX,
        encode_member_entry,
        parse_member_entry,
    )
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        ResolutionNote,
        notes_from_labels,
        resolution_labels,
        resolve_session_model,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    conversations = env.app.state.conversation_store
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.catalogs.upsert(HOST, "codex", [{"id": "requested/a"}, {"id": "resolved/b"}], 6)
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {
            "version": 1,
            "agents": {"codex": {"model": {"map": {"requested/a": "resolved/b"}}}},
        },
    )
    env.prefs.patch_namespace(
        OWNER,
        "calling_defaults",
        {HOST: None, "*": {"codex": {"model": "requested/a"}}},
    )

    # 1. Calling-defaults resolve maps requested/a -> resolved/b; creating with resolved/b holds.
    preview = await env.client.get(
        "/v1/calling-defaults/resolve",
        params={"host_id": HOST, "agent_id": env.agent},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["model"] == "resolved/b"
    assert preview.json()["notes"][0]["saved"] == "requested/a"

    source = conversations.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="resolved/b",
        labels={
            **resolution_labels(
                [ResolutionNote("session", "requested/a", "resolved/b", "mapped", HOST).payload()]
            ),
            f"{MEMBER_LABEL_PREFIX}worker": encode_member_entry(
                {"harness": "codex", "host": HOST, "model": "resolved/b", "lead": False}
            ),
        },
    )
    permissions.grant(OWNER, source.id, LEVEL_OWNER)

    # 2. Joint member resolution keeps resolved/b as resolved/b.
    await resolve_session_model(
        source,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    refreshed = conversations.get_conversation(source.id)
    assert refreshed is not None
    assert (
        parse_member_entry(refreshed.labels[f"{MEMBER_LABEL_PREFIX}worker"])["model"]
        == "resolved/b"
    )

    # 3. Fork inheriting resolved/b keeps resolved/b and original provenance note.
    forked = await env.client.post(f"/v1/sessions/{source.id}/fork", json={})
    assert forked.status_code == 201, forked.text
    assert forked.json()["model_override"] == "resolved/b"
    assert forked.json()["requested"] == "requested/a"
    assert any(
        n["saved"] == "requested/a" and n["model"] == "resolved/b" and n["outcome"] == "mapped"
        for n in notes_from_labels(forked.json()["labels"])
    )


async def test_provider_alias_provenance_prevents_second_map_across_resume_and_fork(
    references_env, db_uri
):
    from omnigent.member_snapshot import (
        MEMBER_LABEL_PREFIX,
        encode_member_entry,
        parse_member_entry,
    )
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.model_resolution import (
        notes_from_labels,
        resolution_context,
        resolution_labels,
        resolve_session_model,
    )
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = references_env
    conversations = env.app.state.conversation_store
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(OWNER)
    env.catalogs.upsert(
        HOST, "codex", [{"id": "requested/a"}, {"id": "new/b"}, {"id": "final/c"}], 7
    )
    env.prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"requested/a": "old/b"}}}}},
    )

    context = await resolution_context(
        host=HOST,
        owner=OWNER,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    resolved = context.resolve("codex", "requested/a", "session")
    assert resolved.saved == "requested/a"
    assert resolved.target == "old/b"
    assert resolved.model == "new/b"
    assert resolved.outcome == "mapped"
    payload = context.notes[0].payload()
    assert payload["target"] == "old/b"
    assert payload["model"] == "new/b"

    # Later replacing A->old/b with new/b->final/c must not double-map an existing session.
    env.prefs.patch_namespace(
        OWNER,
        "agent_controls",
        {"version": 1, "agents": {"codex": {"model": {"map": {"new/b": "final/c"}}}}},
    )
    member_ctx = await resolution_context(
        host=HOST,
        owner=OWNER,
        preferences=env.prefs,
        catalogs=env.catalogs,
        prior_labels={
            **resolution_labels(
                [
                    {
                        "setting": "member:worker",
                        "saved": "requested/a",
                        "model": "new/b",
                        "target": "old/b",
                        "outcome": "mapped",
                        "host": HOST,
                    }
                ]
            )
        },
    )
    assert member_ctx.resolve("codex", "old/b", "member:worker").model == "new/b"
    assert member_ctx.resolve("codex", "new/b", "member:worker").model == "new/b"

    source = conversations.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/example",
        model_override="new/b",
        labels={
            **resolution_labels(
                [
                    payload,
                    {
                        "setting": "member:worker",
                        "saved": "requested/a",
                        "model": "new/b",
                        "target": "old/b",
                        "outcome": "mapped",
                        "host": HOST,
                    },
                ]
            ),
            f"{MEMBER_LABEL_PREFIX}worker": encode_member_entry(
                {"harness": "codex", "host": HOST, "model": "new/b", "lead": False}
            ),
        },
    )
    permissions.grant(OWNER, source.id, LEVEL_OWNER)

    await resolve_session_model(
        source,
        conversations=conversations,
        permissions=permissions,
        agents=env.app.state.agent_store,
        agent_cache=env.app.state.agent_cache,
        preferences=env.prefs,
        catalogs=env.catalogs,
    )
    refreshed = conversations.get_conversation(source.id)
    assert refreshed is not None and refreshed.model_override == "new/b"
    assert parse_member_entry(refreshed.labels[f"{MEMBER_LABEL_PREFIX}worker"])["model"] == "new/b"

    forked = await env.client.post(f"/v1/sessions/{source.id}/fork", json={})
    assert forked.status_code == 201, forked.text
    assert forked.json()["model_override"] == "new/b"
    assert forked.json()["requested"] == "requested/a"
    assert any(
        n["saved"] == "requested/a"
        and n["model"] == "new/b"
        and n.get("target") == "old/b"
        and n["outcome"] == "mapped"
        for n in notes_from_labels(forked.json()["labels"])
    )
