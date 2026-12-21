"""Verify ordinary host-launch admission consults the same persisted route holds."""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from omnigent.entities import Conversation
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.child_cap import ChildCapLocks
from omnigent.server.host_registry import HostRegistry
from omnigent.server.session_choice import RunningIdentity, provider_route, state_for
from omnigent.server.session_choice_runtime import admit_ordinary_route
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.route_holds import RouteHold

# Preload lazy choice modules so test monkeypatches on session_choice_runtime
# do not bind stubs into another module's globals during in-process runs.
importlib.import_module("omnigent.server.session_choice_conversion")
importlib.import_module("omnigent.server.session_choice_preview")


@pytest.mark.asyncio
@pytest.mark.parametrize("replicas", [1, 2])
async def test_ordinary_host_launch_reserves_only_one_probe(db_uri, monkeypatch, replicas) -> None:
    now = [1_800_000_000.0]
    owner = RESERVED_USER_LOCAL
    host = "example-host"
    agent = "example-agent"
    store = UsageSnapshotStore(db_uri)
    sessions = {
        sid: Conversation(
            id=sid, root_conversation_id=sid, created_at=0, updated_at=0, agent_id=agent
        )
        for sid in ("conv_a", "conv_b")
    }
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.time", SimpleNamespace(time=lambda: now[0])
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda app, session, **_kwargs: RunningIdentity(session.id, agent, host, None),
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)

    def replica():
        app = SimpleNamespace(
            state=SimpleNamespace(
                agent_quota_service=SimpleNamespace(snapshot_store=UsageSnapshotStore(db_uri)),
                conversation_store=SimpleNamespace(),
                permission_store=None,
                child_cap_locks=ChildCapLocks(),
            )
        )
        registry = HostRegistry()

        async def authorize(target_host: str, session_id: str) -> None:
            await admit_ordinary_route(app, sessions[session_id], target_host)

        registry.route_launch_authorizer = authorize
        return app, registry

    app, first = replica()
    other_app, second = replica() if replicas == 2 else (app, first)
    if replicas == 2:
        # The second replica has already hydrated this owner before the new failure.
        state_for(other_app).route_holds.hydrate(owner, store, now[0])

    connection = SimpleNamespace(host_id=host)
    hold = RouteHold(
        route=provider_route(host, agent, None),
        state="limited",
        observed_at=now[0],
        probe_after=now[0] + 600,
    )
    assert state_for(app).route_holds.record(owner, hold, store)
    with pytest.raises(HTTPException) as early:
        await first.admit_launch(connection, "conv_a")
    assert early.value.status_code == 409

    now[0] += 600
    outcomes = await asyncio.gather(
        first.admit_launch(connection, "conv_a"),
        second.admit_launch(connection, "conv_b"),
        return_exceptions=True,
    )
    assert outcomes.count(None) == 1
    [denied] = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
    assert denied.status_code == 409
    winner = next(sid for sid, result in zip(sessions, outcomes, strict=True) if result is None)
    registry = first if winner == "conv_a" else second
    with registry.same_launch_retry():
        await registry.admit_launch(connection, winner)
    with pytest.raises(HTTPException):
        await registry.admit_launch(connection, winner)


@pytest.mark.asyncio
async def test_multi_replica_hold_and_recovery_prevent_stale_overwrite(
    db_uri, monkeypatch
) -> None:
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
    )

    now = [1_800_000_000.0]
    owner = RESERVED_USER_LOCAL
    host = "example-host"
    agent = "example-agent"
    route = provider_route(host, agent, None)
    store_a = UsageSnapshotStore(db_uri)
    store_b = UsageSnapshotStore(db_uri)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.time", SimpleNamespace(time=lambda: now[0])
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda app, session, **_kwargs: RunningIdentity(session.id, agent, host, None),
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)

    def make_app(store: UsageSnapshotStore):
        return SimpleNamespace(
            state=SimpleNamespace(
                agent_quota_service=SimpleNamespace(snapshot_store=store),
                conversation_store=SimpleNamespace(),
                permission_store=None,
                child_cap_locks=ChildCapLocks(),
            )
        )

    app_a = make_app(store_a)
    app_b = make_app(store_b)
    sess_old = Conversation(
        id="conv_old", root_conversation_id="conv_old", created_at=0, updated_at=0, agent_id=agent
    )
    sess_new = Conversation(
        id="conv_new", root_conversation_id="conv_new", created_at=0, updated_at=0, agent_id=agent
    )
    old_receipt = {"from_runner": True, "response_id": "turn-old", "input_generation": 1}
    new_receipt = {"from_runner": True, "response_id": "turn-new", "input_generation": 1}

    await record_provider_recovery(app_b, sess_old, started=True, **old_receipt)
    now[0] += 10
    await record_provider_recovery(app_a, sess_new, started=True, **new_receipt)
    # Hydrate replica B before replica A recovers so B holds a stale cache entry.
    state_for(app_b).route_holds.hydrate(owner, store_b, now[0])
    now[0] += 10
    await record_provider_recovery(app_a, sess_new, **new_receipt)

    # Replica B's delayed failure from an older attempt must not overwrite A's recovery.
    await record_quota_exhaustion(
        app_b, sess_old, "Error: quota reached, resets in 2h", actor=None, **old_receipt
    )
    state_for(app_b).route_holds.hydrate(owner, store_b, now[0])
    reloaded = state_for(app_b).route_holds.get(owner, route)
    assert reloaded is not None
    assert reloaded.status(now[0]) == "usable"
    readings_b = state_for(app_b).quota_readings(owner, {}, now[0])
    assert "shared" not in readings_b.for_routes((route,), "shared")


@pytest.mark.asyncio
async def test_cold_relaunch_and_launched_endpoint_override_enforce_holds(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL, SessionChoice
    from omnigent.server.session_choice_runtime import admit_launched_endpoint

    now = 1_900_000_000.0
    owner = RESERVED_USER_LOCAL
    host = "example-host"
    agent = "codex"
    default_route = json.dumps([host, agent, "ep-default1234"])
    special_route = json.dumps([host, agent, "ep-special5678"])
    store = UsageSnapshotStore(db_uri)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now)
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings",
        lambda _app, _owner: SessionChoice(),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *a: {}
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, sess, **_kwargs: RunningIdentity(sess.id, agent, host, None, product="codex"),
    )

    conv_choice = Conversation(
        id="conv_choice",
        root_conversation_id="conv_choice",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-0", "poolRoute": default_route})},
    )
    conv_queued = Conversation(
        id="conv_queued",
        root_conversation_id="conv_queued",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        labels={**conv_choice.labels, SLOT_LABEL: "queued@pool-0"},
    )
    routes = {
        "codex": SimpleNamespace(
            providers={"primary": "ep-default1234"},
            default_provider="primary",
            launcher=False,
            official=False,
        )
    }
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(),
            permission_store=None,
            child_cap_locks=ChildCapLocks(),
            host_registry=SimpleNamespace(
                get=lambda h: (
                    SimpleNamespace(owner=owner, hello=SimpleNamespace(routes=routes))
                    if h == host
                    else None
                )
            ),
        )
    )
    state = state_for(app)
    assert state.route_holds.record(
        owner,
        RouteHold(route=default_route, state="limited", observed_at=now, until=now + 300),
        store,
    )
    assert state.route_holds.record(
        owner,
        RouteHold(route=special_route, state="limited", observed_at=now, until=now + 300),
        store,
    )

    await admit_ordinary_route(app, conv_queued, host)
    with pytest.raises(HTTPException) as blocked:
        await admit_ordinary_route(app, conv_choice, host)
    assert blocked.value.status_code == 409

    # Clearing the default hold still blocks a launch-specific Codex endpoint hold.
    assert state.route_holds.record(
        owner, RouteHold(route=default_route, observed_at=now + 1, last_success_at=now + 1), store
    )
    await admit_launched_endpoint(app, conv_choice, "ep-default1234")
    with pytest.raises(HTTPException) as endpoint_blocked:
        await admit_launched_endpoint(app, conv_choice, "ep-special5678")
    assert endpoint_blocked.value.status_code == 409

    # Switching the host to ep-b ignores a hold on stale poolRoute ep-a and enforces ep-b.
    routes["codex"].providers["primary"] = "ep-next9999"
    assert state.route_holds.record(
        owner,
        RouteHold(route=default_route, state="limited", observed_at=now + 2, until=now + 300),
        store,
    )
    await admit_ordinary_route(app, conv_choice, host)
    await admit_launched_endpoint(app, conv_choice, "ep-next9999")
    assert state.route_holds.record(
        owner,
        RouteHold(
            route=json.dumps([host, agent, "ep-next9999"]),
            state="limited",
            observed_at=now + 2,
            until=now + 300,
        ),
        store,
    )
    with pytest.raises(HTTPException) as next_blocked:
        await admit_ordinary_route(app, conv_choice, host)
    assert next_blocked.value.status_code == 409


def _make_recovery_env(
    db_uri: str,
    *,
    mode: str,
    host_routes: dict[str, object] | None = None,
    limits: dict[str, object] | None = None,
    limit_rules: list[dict[str, object]] | None = None,
    schema_version: int = 1,
    host: str = "a" * 32,
    other_host: str = "b" * 32,
    agent: str = "codex-native",
    model: str = "cxrouter/model",
):
    from omnigent.server.agent_quota import AgentQuotaService
    from omnigent.server.session_choice import SessionChoice
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.host_store import HostStore
    from omnigent.usage.routes import HarnessRoutes

    owner = "owner@example.test"
    routes_map = (
        {
            "codex": HarnessRoutes(
                default_provider="openai",
                providers={"openai": "ep-111111111111"},
                launcher=False,
                official=False,
            )
        }
        if host_routes is None
        else host_routes
    )
    raw: dict[str, object] = {
        "schemaVersion": schema_version,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "hosts": {
            host: {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": agent, "model": model, "meter": "pool-a"}
                                if mode == "meter"
                                else {"agent": agent, "model": model}
                            ]
                        }
                    ]
                ]
            }
        },
    }
    if mode == "mapped":
        raw["codexRoutePools"] = {"cxrouter": "pool-a"}
    if limits is not None:
        raw["limits"] = limits
    if limit_rules is not None:
        raw["limitRules"] = limit_rules
    settings = SessionChoice.model_validate(raw)
    conversations = SqlAlchemyConversationStore(db_uri)
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    prefs.replace_session_choice(
        owner,
        settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        prefs.session_choice(owner)["revision"],
    )
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host, "Example Host", owner)
    hosts.upsert_on_connect(other_host, "Other Host", owner)
    snapshots = UsageSnapshotStore(db_uri)
    service = AgentQuotaService(conversations, None, prefs, None, hosts, snapshots)
    service.usage_enabled = True
    host_conn = SimpleNamespace(
        owner=owner,
        hello=SimpleNamespace(routes=routes_map, capabilities=()),
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=service,
            conversation_store=conversations,
            user_preferences_store=prefs,
            permission_store=None,
            host_store=hosts,
            agent_store=None,
            agent_cache=None,
            child_cap_locks=ChildCapLocks(),
            host_registry=SimpleNamespace(
                get=lambda h: host_conn if h in {host, other_host} else None
            ),
        )
    )
    return app, service, snapshots, conversations, prefs, settings, routes_map


def _report_recovery_claim(
    service,
    owner: str,
    host: str,
    *,
    observed_at: float,
    endpoint: str | None = None,
    model_prefixes: list[str] | None = None,
    group_id: str = "grp-cx",
    member_id: str = "m-ok",
    percent_used: float = 10.0,
) -> None:
    from omnigent.usage.contract import UsageReportV2

    service.report_account(
        owner,
        member_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": observed_at,
                "fresh_until": observed_at + 3600,
                "source": "pool-a",
                "product": "codex",
                "host_id": host,
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": percent_used,
                        "window_minutes": 10080,
                        "resets_at": observed_at + 86400,
                    }
                ],
            }
        ),
        now=observed_at,
    )
    service.report_account(
        owner,
        group_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": observed_at,
                "fresh_until": observed_at + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "account_group": {
                    "members": [{"account_id": member_id}],
                    "pick": member_id,
                    "bucket": "pool-a",
                },
            }
        ),
        now=observed_at,
    )
    claim: dict[str, object] = {"product": "codex", "host_id": host}
    if endpoint is not None:
        claim["endpoint"] = endpoint
    if model_prefixes is not None:
        claim["model_prefixes"] = model_prefixes
    service.report_account(
        owner,
        group_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": observed_at,
                "fresh_until": observed_at + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "route": claim,
            }
        ),
        now=observed_at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["meter", "mapped"])
async def test_prelaunch_cxrouter_admission_and_ordinary_resume_clear_only_relay_limit(
    db_uri, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import json

    from pydantic import BaseModel

    from omnigent.server.session_choice import CHOICE_LABEL, ChoiceRequest, Link
    from omnigent.server.session_choice_runtime import (
        admit_create,
        with_resolved_quotas,
    )

    class _FakeCreateBody(BaseModel):
        parent_session_id: str | None = None
        work_type: str | None = "work"
        agent_id: str | None = "codex-native"
        user_named: bool = False
        choice_reason: str | None = "probe"
        model_override: str | None = "cxrouter/model"
        reasoning_effort: str | None = None
        permission_tier: str | None = None
        permission_mode: str | None = None
        host_id: str | None = "a" * 32
        host_type: str = "host"
        project_id: str | None = None
        sandbox_provider: str | None = None
        sub_agent_name: str | None = None
        harness_override: str | None = None
        exclude: list[str] = []
        differ_from: str | None = None
        require_work_type: bool = False

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "codex-native"
    model = "cxrouter/model"
    app, service, store, convs, _prefs, settings, routes_map = _make_recovery_env(
        db_uri, mode=mode
    )
    r_outer = provider_route(
        host,
        agent,
        model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
        ),
        store,
    )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])

    link = (
        Link(agent=agent, model=model, meter="pool-a")
        if mode == "meter"
        else Link(agent=agent, model=model)
    )
    req_preview = ChoiceRequest(
        owner,
        host,
        preview=True,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    # Readonly preview must never clear the hold.
    with_resolved_quotas(
        app, settings, req_preview, {}, t0 + 15, work_type="work", extra_links=(link,)
    )
    assert state.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # Routed admission clears the hold.
    req_live = ChoiceRequest(
        owner,
        host,
        preview=False,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app, settings, req_live, {}, t0 + 15, work_type="work", extra_links=(link,)
    )
    assert resolved.quota_resolutions[(agent, model)].hold_state == "cleared"
    assert not state.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # Named admit_create clears eligible relay_limit hold.
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0 + 16
        ),
        store,
    )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 20, model_prefixes=["cxrouter"])
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 25)
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *_a, **_kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, sess, *_a, **_kw: RunningIdentity(
            sess.id, agent, sess.host_id or host, model, product="codex"
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _app, _owner: (settings, SimpleNamespace(revision="rev-1", locks={})),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _app, _owner: settings
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )

    async def _ctx(*_a, **_kw):
        return ChoiceRequest(
            owner,
            host,
            products={agent: "codex"},
            harnesses={agent: "codex-native"},
            host_routes=routes_map,
        )

    async def _auth(_app, r):
        return r

    monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", _auth)
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None
    assert not state.route_holds.get(owner, r_outer).blocks(t0 + 25)

    # Ordinary resume admission clears eligible relay_limit hold on R_outer.
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0 + 26
        ),
        store,
    )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 30, model_prefixes=["cxrouter"])
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 35)
    sess = Conversation(
        id="conv_resume",
        root_conversation_id="conv_resume",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
    )
    await admit_ordinary_route(app, sess, host)
    assert not state.route_holds.get(owner, r_outer).blocks(t0 + 35)


@pytest.mark.asyncio
async def test_postlaunch_endpoint_clear_and_pinned_prefix_rejection(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import admit_launched_endpoint
    from omnigent.usage.routes import HarnessRoutes

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "codex-native"
    model = "cxrouter/model"
    ep = "ep-222222222222"
    r_ep = json.dumps([host, agent, ep])

    # Unpinned cxrouter postlaunch endpoint clears on exact endpoint or unpinned prefix claim.
    for claim_kind in ("endpoint", "prefix"):
        app, service, store, _convs, _prefs, settings, _routes = _make_recovery_env(
            f"sqlite:///{tmp_path / f'{claim_kind}.db'}", mode="meter"
        )
        state = state_for(app)
        state.route_holds.record(
            owner,
            RouteHold(
                route=r_ep, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
            ),
            store,
        )
        if claim_kind == "endpoint":
            _report_recovery_claim(
                service,
                owner,
                host,
                observed_at=t0 + 10,
                endpoint=ep,
                group_id=f"grp-{claim_kind}",
            )
        else:
            _report_recovery_claim(
                service,
                owner,
                host,
                observed_at=t0 + 10,
                model_prefixes=["cxrouter"],
                group_id=f"grp-{claim_kind}",
            )
        monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
        monkeypatch.setattr(
            "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings",
            lambda _a, _o, s=settings: s,
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.session_identity",
            lambda _a, s, *_args, **_kw: RunningIdentity(
                s.id, agent, host, model, product="codex"
            ),
        )
        sess = Conversation(
            id=f"conv_{claim_kind}",
            root_conversation_id=f"conv_{claim_kind}",
            created_at=0,
            updated_at=0,
            agent_id=agent,
            host_id=host,
            model_override=model,
            runner_id="runner-example",
            labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
        )
        await admit_launched_endpoint(app, sess, ep)
        assert not state.route_holds.get(owner, r_ep).blocks(t0 + 15)

    # Host-pinned cxrouter endpoint rejects prefix-only recovery on admit_ordinary_route.
    pinned_routes = {
        "codex": HarnessRoutes(
            default_provider="openai",
            providers={"openai": "ep-111111111111", "cxrouter": ep},
            launcher=False,
            official=False,
        )
    }
    app, service, store, _convs, _prefs, settings, _routes = _make_recovery_env(
        f"sqlite:///{tmp_path / 'host_pinned.db'}", mode="meter", host_routes=pinned_routes
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(route=r_ep, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
        group_id="grp-pref-only",
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(s.id, agent, host, model, product="codex"),
    )
    sess_pin = Conversation(
        id="conv_pinned",
        root_conversation_id="conv_pinned",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a", "poolRoute": r_ep})},
    )
    with pytest.raises(HTTPException) as exc:
        await admit_ordinary_route(app, sess_pin, host)
    assert exc.value.status_code == 409
    assert state.route_holds.get(owner, r_ep).blocks(t0 + 15)
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=ep,
        group_id="grp-exact-host-pin",
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 25)
    await admit_ordinary_route(app, sess_pin, host)
    assert not state.route_holds.get(owner, r_ep).blocks(t0 + 25)

    # Saved explicit endpoint pin rejects prefix-only recovery on admit_launched_endpoint
    # and clears only on a fresh exact-endpoint claim.
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    app_sp, service_sp, store_sp, _convs_sp, _prefs_sp, settings_sp, _routes_sp = (
        _make_recovery_env(f"sqlite:///{tmp_path / 'saved_pinned.db'}", mode="meter")
    )
    state_sp = state_for(app_sp)
    state_sp.route_holds.record(
        owner,
        RouteHold(route=r_ep, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0),
        store_sp,
    )
    _report_recovery_claim(
        service_sp,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
        group_id="grp-pref-only",
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings_sp
    )
    ep_other = "ep-333333333333"
    sess_saved_pin = Conversation(
        id="conv_saved_pin",
        root_conversation_id="conv_saved_pin",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={
            CHOICE_LABEL: json.dumps(
                {"pool": "pool-a", "poolRoute": json.dumps([host, agent, ep_other])}
            )
        },
    )
    with pytest.raises(HTTPException) as exc_sp:
        await admit_launched_endpoint(app_sp, sess_saved_pin, ep)
    assert exc_sp.value.status_code == 409
    assert state_sp.route_holds.get(owner, r_ep).blocks(t0 + 15)
    _report_recovery_claim(
        service_sp,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=ep,
        group_id="grp-exact-saved-pin",
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 25)
    await admit_launched_endpoint(app_sp, sess_saved_pin, ep)
    assert not state_sp.route_holds.get(owner, r_ep).blocks(t0 + 25)

    # Unknown-endpoint host with saved explicit endpoint pin on with_resolved_quotas
    # rejects prefix-only recovery and clears only on a fresh exact-endpoint claim.
    from omnigent.server.session_choice import ChoiceRequest, Link
    from omnigent.server.session_choice_runtime import with_resolved_quotas

    ep_saved = "ep-444444444444"
    r_saved_pin = json.dumps([host, agent, ep_saved])
    app_up, service_up, store_up, _convs_up, _prefs_up, settings_up, routes_up = (
        _make_recovery_env(f"sqlite:///{tmp_path / 'unknown_saved_pin.db'}", mode="meter")
    )
    state_up = state_for(app_up)
    state_up.route_holds.record(
        owner,
        RouteHold(
            route=r_saved_pin, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
        ),
        store_up,
    )
    _report_recovery_claim(
        service_up,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
        group_id="grp-pref-only",
    )
    link_saved = Link(agent=agent, model=model, meter="pool-a")
    object.__setattr__(link_saved, "_bound_routes", (r_saved_pin,))
    req_up = ChoiceRequest(
        owner,
        host,
        preview=False,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_up,
    )
    res_pref = with_resolved_quotas(
        app_up,
        settings_up,
        req_up,
        {},
        t0 + 15,
        work_type="work",
        extra_links=(link_saved,),
        saved_route=r_saved_pin,
        allow_hold_clear=True,
    )
    assert res_pref.quota_resolutions[(agent, model)].hold_state == "active"
    assert state_up.route_holds.get(owner, r_saved_pin).blocks(t0 + 15)

    _report_recovery_claim(
        service_up,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=ep_saved,
        group_id="grp-exact-saved",
    )
    res_exact = with_resolved_quotas(
        app_up,
        settings_up,
        req_up,
        {},
        t0 + 25,
        work_type="work",
        extra_links=(link_saved,),
        saved_route=r_saved_pin,
        allow_hold_clear=True,
    )
    assert res_exact.quota_resolutions[(agent, model)].hold_state == "cleared"
    assert not state_up.route_holds.get(owner, r_saved_pin).blocks(t0 + 25)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["meter", "mapped"])
async def test_runner_success_recovers_only_eligible_unknown_outer_route(
    db_uri, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import record_provider_recovery
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    other_host = "b" * 32
    agent = "codex-native"
    model = "cxrouter/model"
    ep = "ep-222222222222"
    ep_default = "ep-111111111111"
    ep_other = "ep-333333333333"
    runner_id = "runner-example"

    app, _service, store, _convs, _prefs, settings, routes_map = _make_recovery_env(
        db_uri, mode=mode
    )
    r_outer = provider_route(
        host,
        agent,
        model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    r_ep = json.dumps([host, agent, ep])
    r_default = json.dumps([host, agent, ep_default])
    r_review = json.dumps([host, agent, "review"])
    r_other_host = json.dumps([other_host, agent, "cxrouter"])
    state = state_for(app)
    for r in (r_outer, r_ep, r_default, r_review, r_other_host):
        state.route_holds.record(
            owner,
            RouteHold(
                route=r, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
            ),
            store,
        )

    now_ref = [t0 + 10]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now_ref[0])
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *_a, **_kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(
            s.id, agent, host, s.model_override, product="codex"
        ),
    )
    sess = Conversation(
        id="conv_runner",
        root_conversation_id="conv_runner",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id=runner_id,
        labels={
            CHOICE_LABEL: json.dumps({"pool": "pool-a"}),
            LAUNCHED_ENDPOINT_LABEL: json.dumps([runner_id, ep]),
        },
    )
    receipt = {"from_runner": True, "response_id": "resp-1", "input_generation": 1}
    await record_provider_recovery(app, sess, started=True, **receipt)
    now_ref[0] = t0 + 20
    await record_provider_recovery(app, sess, started=False, **receipt)
    assert not state.route_holds.get(owner, r_ep).blocks(now_ref[0])
    assert not state.route_holds.get(owner, r_outer).blocks(now_ref[0])
    for untouched in (r_default, r_review, r_other_host):
        assert state.route_holds.get(owner, untouched).blocks(now_ref[0])

    # Stale turn started before hold clears neither R_ep nor R_outer.
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0 + 30
        ),
        store,
    )
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_ep, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0 + 30
        ),
        store,
    )
    now_ref[0] = t0 + 25
    stale = {"from_runner": True, "response_id": "resp-2", "input_generation": 2}
    await record_provider_recovery(app, sess, started=True, **stale)
    now_ref[0] = t0 + 40
    await record_provider_recovery(app, sess, started=False, **stale)
    assert state.route_holds.get(owner, r_outer).blocks(now_ref[0])
    assert state.route_holds.get(owner, r_ep).blocks(now_ref[0])

    # Bare Codex, provider_quota_reached, billing stop, and saved pin keep R_outer blocked.
    for case in ("bare", "quota_reached", "billing_stop", "saved_pin", "competing_failure"):
        if case == "bare":
            state.route_holds.record(
                owner,
                RouteHold(
                    route=r_default,
                    state="limited",
                    until=t0 + 700,
                    code="relay_limit",
                    observed_at=t0 + 50,
                ),
                store,
            )
            test_sess = Conversation(
                id=f"conv_{case}",
                root_conversation_id=f"conv_{case}",
                created_at=0,
                updated_at=0,
                agent_id=agent,
                host_id=host,
                model_override=None,
                runner_id=runner_id,
                labels={
                    CHOICE_LABEL: json.dumps({"pool": "codex"}),
                    LAUNCHED_ENDPOINT_LABEL: json.dumps([runner_id, ep]),
                },
            )
        else:
            code = (
                "provider_quota_reached"
                if case == "quota_reached"
                else "billing_disabled"
                if case == "billing_stop"
                else "relay_limit"
            )
            h_state = "stopped" if case == "billing_stop" else "limited"
            store.write(
                owner,
                RouteHold(route=r_outer, observed_at=t0 + 50).storage_key(),
                RouteHold(
                    route=r_outer,
                    state=h_state,
                    until=t0 + 700 if h_state == "limited" else None,
                    code=code,
                    observed_at=t0 + 50,
                ).model_dump(),
            )
            state.route_holds.hydrate(owner, store, t0 + 51)
            choice_data = {"pool": "pool-a"}
            if case == "saved_pin":
                choice_data["poolRoute"] = json.dumps([host, agent, ep_other])
            test_sess = Conversation(
                id=f"conv_{case}",
                root_conversation_id=f"conv_{case}",
                created_at=0,
                updated_at=0,
                agent_id=agent,
                host_id=host,
                model_override=model,
                runner_id=runner_id,
                labels={
                    CHOICE_LABEL: json.dumps(choice_data),
                    LAUNCHED_ENDPOINT_LABEL: json.dumps([runner_id, ep]),
                },
            )
        now_ref[0] = t0 + 55
        turn = {"from_runner": True, "response_id": f"resp-{case}", "input_generation": 1}
        await record_provider_recovery(app, test_sess, started=True, **turn)
        if case == "competing_failure":
            state.route_holds.record(
                owner,
                RouteHold(
                    route=r_outer, state="stopped", code="billing_disabled", observed_at=t0 + 58
                ),
                store,
            )
        now_ref[0] = t0 + 60
        await record_provider_recovery(app, test_sess, started=False, **turn)
        check_route = r_default if case == "bare" else r_outer
        assert state.route_holds.get(owner, check_route).blocks(now_ref[0]), case


@pytest.mark.asyncio
async def test_release_choice_queue_and_readonly_surfaces_honor_hold_recovery_rules(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL
    from omnigent.server.session_choice_runtime import (
        release_choice,
        resolved_pool_state_for_session,
    )

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "c" * 32
    model = "cxrouter/model"

    # 1. release_choice clears eligible relay_limit and admits queued session.
    app, service, store, convs, _prefs, settings, routes_map = _make_recovery_env(
        f"sqlite:///{tmp_path / 'eligible.db'}", mode="meter", agent=agent
    )
    r_outer = provider_route(
        host,
        agent,
        model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
        ),
        store,
    )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])
    queued = convs.create_conversation(
        host_id=host,
        agent_id=agent,
        model_override=model,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{host}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent,
                    "model": model,
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "poolRoute": r_outer,
                    "work_type": "work",
                }
            ),
        },
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *_a, **_kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(s.id, agent, host, model, product="codex"),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _a, _o: (settings, SimpleNamespace(revision="rev-1", locks={})),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )

    async def _ctx(*_a, **_kw):
        from omnigent.server.session_choice import ChoiceRequest

        return ChoiceRequest(
            owner,
            host,
            preview=bool(_kw.get("preview", False)),
            products={agent: "codex"},
            harnesses={agent: "codex-native"},
            host_routes=routes_map,
        )

    async def _auth(_a, r):
        return r

    monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", _auth)

    # Readonly resolved_pool_state_for_session must NOT clear the hold.
    await resolved_pool_state_for_session(app, queued, owner=owner, now=t0 + 15)
    assert state.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # Live release_choice clears eligible hold and transitions queued session.
    assert await release_choice(app, queued, host) is True
    assert not state.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # 2. Paused queued link (maxRunning=0) keeps hold intact without clearing.
    app_p, service_p, store_p, convs_p, _prefs_p, settings_p, _routes_p = _make_recovery_env(
        f"sqlite:///{tmp_path / 'paused.db'}",
        mode="meter",
        limits={"pool-a": {"maxRunning": 0}},
        agent=agent,
    )
    state_p = state_for(app_p)
    state_p.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
        ),
        store_p,
    )
    _report_recovery_claim(
        service_p, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )
    queued_p = convs_p.create_conversation(
        host_id=host,
        agent_id=agent,
        model_override=model,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{host}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent,
                    "model": model,
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "poolRoute": r_outer,
                    "work_type": "work",
                }
            ),
        },
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _a, _o: (settings_p, SimpleNamespace(revision="rev-1", locks={})),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings_p
    )
    assert await release_choice(app_p, queued_p, host) is False
    assert state_p.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # 3. Scoped v2 reserve protects hold during release_choice.
    app_r, service_r, store_r, convs_r, _prefs_r, settings_r, _routes_r = _make_recovery_env(
        f"sqlite:///{tmp_path / 'reserve.db'}",
        mode="meter",
        schema_version=2,
        agent=agent,
        limit_rules=[
            {
                "id": "rule-stop",
                "agent": agent,
                "host": host,
                "model": model,
                "reserve": {"mode": "total", "window": "7d", "stopPct": 20},
            }
        ],
    )
    state_r = state_for(app_r)
    state_r.route_holds.record(
        owner,
        RouteHold(
            route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
        ),
        store_r,
    )
    _report_recovery_claim(
        service_r, owner, host, observed_at=t0 + 10, percent_used=90.0, model_prefixes=["cxrouter"]
    )
    queued_r = convs_r.create_conversation(
        host_id=host,
        agent_id=agent,
        model_override=model,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{host}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent,
                    "model": model,
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "poolRoute": r_outer,
                    "work_type": "work",
                }
            ),
        },
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _a, _o: (settings_r, SimpleNamespace(revision="rev-1", locks={})),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings_r
    )
    assert await release_choice(app_r, queued_r, host) is False
    assert state_r.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # 4. Pinned saved poolRoute and stopped/provider_quota_reached holds stay blocked.
    ep_pin = "ep-333333333333"
    r_pin = json.dumps([host, agent, ep_pin])
    for idx, (hold_state, hold_code, target_route) in enumerate(
        (
            ("limited", "relay_limit", r_pin),
            ("stopped", "billing_disabled", r_outer),
            ("limited", "provider_quota_reached", r_outer),
        )
    ):
        app_b, service_b, store_b, convs_b, _prefs_b, settings_b, _routes_b = _make_recovery_env(
            f"sqlite:///{tmp_path / f'blocked_{idx}.db'}", mode="meter", agent=agent
        )
        state_b = state_for(app_b)
        state_b.route_holds.record(
            owner,
            RouteHold(
                route=target_route,
                state=hold_state,
                until=t0 + 600 if hold_state == "limited" else None,
                code=hold_code,
                observed_at=t0,
            ),
            store_b,
        )
        _report_recovery_claim(
            service_b, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"]
        )
        queued_b = convs_b.create_conversation(
            host_id=host,
            agent_id=agent,
            model_override=model,
            workspace="/opt/work/project",
            labels={
                SLOT_LABEL: f"queued@{host}@pool-a",
                CHOICE_LABEL: json.dumps(
                    {
                        "agent": agent,
                        "model": model,
                        "meter": "pool-a",
                        "pool": "pool-a",
                        "poolRoute": target_route,
                        "work_type": "work",
                    }
                ),
            },
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings_snapshot",
            lambda _a, _o, s=settings_b: (s, SimpleNamespace(revision="rev-1", locks={})),
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings",
            lambda _a, _o, s=settings_b: s,
        )
        assert await release_choice(app_b, queued_b, host) is False
        assert state_b.route_holds.get(owner, target_route).blocks(t0 + 15), (
            hold_state,
            hold_code,
            target_route,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_agent_store", [False, True])
async def test_child_idle_checkin_readonly_never_clears_route_hold(
    db_uri, monkeypatch: pytest.MonkeyPatch, has_agent_store: bool
) -> None:
    from omnigent.runtime import pending_elicitations, turn_activity
    from omnigent.server.child_idle import ChildIdleSweeper
    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_live_state import RUNNING_SINCE_LABEL_KEY

    pending_elicitations.reset_for_tests()
    turn_activity.reset_for_tests()
    try:
        t0 = 1_800_000_000.0
        owner = "owner@example.test"
        host = "a" * 32
        agent = "codex-native"
        model = "cxrouter/model"
        app, service, store, convs, prefs, settings, routes_map = _make_recovery_env(
            db_uri, mode="meter"
        )
        app.state.agent_store = SimpleNamespace() if has_agent_store else None
        r_outer = provider_route(
            host,
            agent,
            model,
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=routes_map,
        )
        state = state_for(app)
        state.route_holds.record(
            owner,
            RouteHold(
                route=r_outer, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
            ),
            store,
        )
        _report_recovery_claim(
            service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"]
        )
        prefs.patch_namespace(
            owner,
            "child_idle",
            {
                "enabled": True,
                "idleThresholdSeconds": 60,
                "minGapSeconds": 0,
                "mergeWindowSeconds": 0,
                "repeatSeconds": 0,
            },
        )
        parent = convs.create_conversation(
            title="mother-readonly", host_id=host, workspace="/opt/work/project"
        )
        child = convs.create_conversation(
            title="worker-1",
            kind="sub_agent",
            parent_conversation_id=parent.id,
            host_id=host,
            workspace="/opt/work/project",
            labels={RUNNING_SINCE_LABEL_KEY: str(int(t0))},
        )
        convs.set_session_live_status(child.id, "idle")
        monkeypatch.setattr(
            "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings_snapshot",
            lambda _a, _o: (settings, SimpleNamespace(revision="rev-1", locks={})),
        )

        async def _ctx(*_a, **_kw):
            return ChoiceRequest(
                owner,
                host,
                preview=bool(_kw.get("preview", False)),
                products={agent: "codex"},
                harnesses={agent: "codex-native"},
                host_routes=routes_map,
            )

        monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx)
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
        )
        monkeypatch.setattr(
            "omnigent.server.child_idle.collab_owners_for",
            lambda rows, *_a, **_kw: {row.id: owner for row in rows},
        )
        monkeypatch.setattr(
            "omnigent.server.child_idle.collab_owner_for", lambda *_a, **_kw: owner
        )
        posted: list[str] = []

        async def _post_notice(sid: str, text: str, _kind: str):
            posted.append(text)
            return "accepted"

        clock_val = [int(t0 + 15)]
        sweeper = ChildIdleSweeper(
            conversation_store=convs,
            permission_store=None,
            owns_parent=lambda row: row.id == parent.id,
            post_notice=_post_notice,
            clock=lambda: clock_val[0],
            host_store=app.state.host_store,
        )
        sweeper._app = app
        assert child.id
        await sweeper._tick()
        clock_val[0] = int(t0 + 135)
        await sweeper._tick()
        assert any("Pools (" in text for text in posted)
        assert state.route_holds.get(owner, r_outer).blocks(t0 + 135)
    finally:
        pending_elicitations.reset_for_tests()
        turn_activity.reset_for_tests()
