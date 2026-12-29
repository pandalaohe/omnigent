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
    route_pools: dict[str, str] | None = None,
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
    if route_pools is not None:
        raw["codexRoutePools"] = route_pools
    elif mode == "mapped":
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
    models: list[str] | None = None,
    group_id: str = "grp-cx",
    member_id: str = "m-ok",
    percent_used: float = 10.0,
    pool: str = "pool-a",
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
                "source": pool,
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
                    "bucket": pool,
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
    if models is not None:
        claim["models"] = models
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


def test_low_level_batch_resolve_and_admit_routes_keep_caller_distinct_routes_scoped(db_uri):
    """Low-level test of resolve_quotas_batch + admit_routes with caller-supplied endpoints.

    Uses provider_route (with empty host_routes) only to derive distinct pool-scoped route keys
    and passes explicit endpoint parameters directly into resolve_quotas_batch. Asserts public
    QuotaResolution fields, internal _clear_evidence_at (no public pre-commit equivalent), and
    stored RouteHold state; HostHello and real admit_create admission are tested below.
    """
    from omnigent.server.session_choice import Link, pool_of
    from omnigent.usage.route_holds import RouteHolds
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now = t0 + 30
    pools = {"route-a": "pool-a", "route-b": "pool-b", "krill": "pool-c", "cxrouter": "pool-d"}
    endpoint = endpoint_id("http://127.0.0.1:7312/codex/omnigent")
    user_endpoint = endpoint_id("http://127.0.0.1:7312/codex")
    assert endpoint and user_endpoint and endpoint != user_endpoint
    app, service, store, _, _, settings, host_routes = _make_recovery_env(
        db_uri, mode="mapped", route_pools=pools
    )
    holds = state_for(app).route_holds
    routes = {}
    queries = []
    for prefix, pool in pools.items():
        model = f"{prefix}/example-model"
        link = Link(agent=agent, model=model)
        assert pool_of(settings, link, "codex", {}) == pool
        route = provider_route(
            host,
            agent,
            model,
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=host_routes,
        )
        routes[prefix] = route
        assert holds.record(
            owner,
            RouteHold(route=route, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
        # Caller-supplied endpoint qualifies the low-level batch query directly.
        queries.append(
            {
                "pool": pool,
                "route": route,
                "product": "codex",
                "model": model,
                "endpoint": endpoint,
                "link": link,
            }
        )
    assert len(set(routes.values())) == len(pools)

    # A claim on the same transport is useful only for its declared prefix. A
    # claim for the right prefix on a different host or zone also cannot clear it.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        endpoint=user_endpoint,
        model_prefixes=["cxrouter"],
        group_id="wrong-zone",
        member_id="zone-member",
    )
    _report_recovery_claim(
        service,
        owner,
        "b" * 32,
        observed_at=t0 + 10,
        endpoint=endpoint,
        model_prefixes=["cxrouter"],
        group_id="wrong-host",
        member_id="host-member",
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
        group_id="prefix-only",
        member_id="prefix-member",
    )

    def resolve():
        return service.resolve_quotas_batch(
            owner, queries, now, host_id=host, route_holds=holds, mutate_route_holds=False
        )

    initial = dict(zip(pools, resolve(), strict=True))
    assert all(
        result.hold_state == "active" and result._clear_evidence_at is None
        for result in initial.values()
    )
    assert all(not initial[other].matched_claim for other in ("route-a", "route-b", "krill"))
    assert initial["cxrouter"].matched_claim and initial["cxrouter"].view is not None
    assert initial["cxrouter"].view.id == "prefix-only"
    assert all(holds.get(owner, route).blocks(now) for route in routes.values())
    cleared_prefixes: set[str] = set()
    for prefix, pool in pools.items():
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            endpoint=endpoint,
            model_prefixes=[prefix],
            group_id=f"group-{pool}",
            member_id=f"member-{pool}",
            pool=pool,
        )
        results = dict(zip(pools, resolve(), strict=True))
        result = results[prefix]
        assert result.matched_claim and result.claim_source == "router"
        assert result.view is not None and result.view.id == f"group-{pool}"
        assert result.hold_state == "active"
        assert result._clear_evidence_at == t0 + 20
        assert all(
            peer._clear_evidence_at is None
            and peer.hold_state == ("none" if other in cleared_prefixes else "active")
            and holds.get(owner, routes[other]).blocks(now) == (other not in cleared_prefixes)
            for other, peer in results.items()
            if other != prefix
        )
        assert holds.get(owner, routes[prefix]).blocks(now)
        assert (
            holds.admit_routes(
                owner,
                (routes[prefix],),
                store,
                now,
                recoverable={routes[prefix]: result._clear_evidence_at},
            )
            == "committed"
        )
        cleared_prefixes.add(prefix)
        post = dict(zip(pools, resolve(), strict=True))[prefix]
        # Read-only resolve reports "none" when admit_routes sets observed_at == last_success_at.
        assert post.hold_state == "none"
        cleared_hold = holds.get(owner, routes[prefix])
        assert cleared_hold is not None and not cleared_hold.blocks(now)
        assert cleared_hold.status(now) == "usable"

    reloaded = RouteHolds()
    reloaded.hydrate(owner, store, now)
    for (prefix, pool), result in zip(pools.items(), resolve(), strict=True):
        hold = reloaded.get(owner, routes[prefix])
        assert hold is not None and hold.status(now) == "usable"
        assert hold.last_success_at == t0 + 20
        assert result.hold_state == "none"
        assert result.view is not None and result.view.id == f"group-{pool}"


_DEFAULT_ROUTE_POOLS = {
    "route-a": "pool-a",
    "route-b": "pool-b",
    "krill": "pool-c",
    "cxrouter": "pool-d",
}
_USER_ZONE = "http://127.0.0.1:7312/codex"
_LAUNCH_ZONE = "http://127.0.0.1:7312/codex/omnigent"


def _dispatch_create_body(**overrides):
    from pydantic import BaseModel

    class _DispatchCreateBody(BaseModel):
        parent_session_id: str | None = None
        work_type: str | None = "work"
        agent_id: str | None = None
        user_named: bool = False
        choice_reason: str | None = None
        model_override: str | None = None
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

    return _DispatchCreateBody(**overrides)


def _decode_codex_host_hello(config: dict[str, object]):
    from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
    from omnigent.usage.routes import codex_routes_from_config

    routes = {"codex": codex_routes_from_config(config)} if config else {}
    hello = decode_host_frame(
        encode_host_frame(HostHelloFrame("0.1.0", 1, "Example host", routes=routes))
    )
    assert isinstance(hello, HostHelloFrame)
    return hello.routes


def _make_four_prefix_dispatch_env(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    host_routes: dict[str, object],
    tiers: list[list[dict[str, object]]],
    now_ref: list[float],
    route_pools: dict[str, str] | None = None,
):
    from omnigent.server.session_choice import ChoiceRequest, SessionChoice

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    app, service, store, convs, prefs, base_settings, routes_map = _make_recovery_env(
        db_uri,
        mode="mapped",
        host_routes=host_routes,
        route_pools=_DEFAULT_ROUTE_POOLS if route_pools is None else route_pools,
    )
    raw = base_settings.model_dump(mode="json", by_alias=True, exclude_none=True)
    raw["hosts"][host]["work"] = tiers
    settings = SessionChoice.model_validate(raw)
    prefs.replace_session_choice(
        owner,
        settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        prefs.session_choice(owner)["revision"],
    )
    captured_batches: list[list[dict[str, object]]] = []
    orig_batch = service.resolve_quotas_batch

    def spy_batch(batch_owner, queries, batch_now, **kwargs):
        captured_batches.append([dict(q) for q in queries])
        return orig_batch(batch_owner, queries, batch_now, **kwargs)

    monkeypatch.setattr(service, "resolve_quotas_batch", spy_batch)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now_ref[0])
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *_a, **_kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(
            s.id, s.agent_id or agent, s.host_id or host, s.model_override, product="codex"
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )

    async def clean_ctx(*_a, **_kw):
        # Clean ChoiceRequest: never inject quota_resolutions or recoverable_route_holds.
        return ChoiceRequest(
            owner,
            host,
            preview=bool(_kw.get("preview", False)),
            products={agent: "codex"},
            harnesses={agent: "codex-native"},
            host_routes=routes_map,
        )

    async def identity_auth(_a, req):
        return req

    monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", clean_ctx)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", identity_auth)
    return app, service, store, convs, prefs, settings, routes_map, captured_batches


def _fresh_holds(owner: str, store: UsageSnapshotStore, now: float):
    from omnigent.usage.route_holds import RouteHolds

    reloaded = RouteHolds()
    reloaded.hydrate(owner, store, now)
    return reloaded


@pytest.mark.asyncio
async def test_single_dispatch_openai_only_four_prefixes_and_hold_isolation(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import ChoiceRequest, Link
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, other_host, agent = "owner@example.test", "a" * 32, "b" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 25]
    user_ep, launch_ep = endpoint_id(_USER_ZONE), endpoint_id(_LAUNCH_ZONE)
    assert user_ep and launch_ep and user_ep != launch_ep

    # Empty HostHello keeps default model on official "default" route.
    empty_hello = _decode_codex_host_hello({})
    assert empty_hello == {}

    hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in ("krill", "route-a", "route-b", "cxrouter")
    ]
    app, service, store, convs, _prefs, settings, routes_map, batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    holds = state_for(app).route_holds
    routes = {
        prefix: provider_route(
            host,
            agent,
            f"{prefix}/example-model",
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=routes_map,
        )
        for prefix in _DEFAULT_ROUTE_POOLS
    }
    assert len(set(routes.values())) == 4
    bare_link = Link(agent=agent, model="example-model")
    bare_route = provider_route(
        host, agent, "example-model", product="codex", host_routes=routes_map
    )
    assert json.loads(bare_route) == [host, agent, user_ep]
    other_host_route = json.dumps([other_host, agent, "pool-a"])

    # Verify empty HostHello default query shape via with_resolved_quotas.
    empty_req = ChoiceRequest(
        owner, host, products={agent: "codex"}, harnesses={agent: "codex-native"}, host_routes={}
    )
    batches.clear()
    with_resolved_quotas(
        app,
        settings,
        empty_req,
        {},
        now_ref[0],
        links_override=(bare_link,),
        check_recoverable_holds=True,
    )
    assert len(batches) == 1 and len(batches[0]) == 1
    assert batches[0][0]["route"] == json.dumps([host, agent, "default"])
    assert batches[0][0]["endpoint"] is None
    assert batches[0][0]["is_official"] is True

    # Seed simultaneous active + unrelated holds.
    for prefix in ("route-a", "route-b", "cxrouter"):
        assert holds.record(
            owner,
            RouteHold(route=routes[prefix], state="limited", code="relay_limit", observed_at=t0),
            store,
        )
    assert holds.record(
        owner,
        RouteHold(route=routes["krill"], state="stopped", code="billing_disabled", observed_at=t0),
        store,
    )
    assert holds.record(
        owner,
        RouteHold(route=bare_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    assert holds.record(
        owner,
        RouteHold(route=other_host_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )

    # Under openai-only HostHello, exact launch-endpoint claim cannot match route-a pre-dispatch.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=["route-a"],
        group_id="grp-exact-only",
        member_id="m-exact-only",
        pool="pool-a",
    )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    batches.clear()
    probe_exact = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        extra_links=(bare_link,),
        check_recoverable_holds=True,
    )
    by_model = {q["model"]: q for q in batches[-1]}
    for prefix, pool in _DEFAULT_ROUTE_POOLS.items():
        q = by_model[f"{prefix}/example-model"]
        assert q["route"] == json.dumps([host, agent, pool])
        assert q["endpoint"] is None
        assert q["require_exact_endpoint_for_clear"] is False
        assert q["is_official"] is False
    bare_q = by_model["example-model"]
    assert bare_q["route"] == bare_route
    assert bare_q["endpoint"] == user_ep
    assert bare_q["require_exact_endpoint_for_clear"] is True
    assert bare_q["is_official"] is False
    res_a = probe_exact.quota_resolutions[(agent, "route-a/example-model")]
    assert not res_a.matched_claim and res_a.hold_state == "active"
    assert probe_exact.recoverable_route_holds == {}

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    with pytest.raises(HTTPException) as blocked_exact:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-a/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("exact-only claim must not admit under openai-only HostHello")
    assert blocked_exact.value.status_code == 409
    assert _fresh_holds(owner, store, now_ref[0]).get(owner, routes["route-a"]).blocks(now_ref[0])

    # Report fresh prefix-only claims for route-a, route-b, and stopped krill.
    for prefix, pool in (("route-a", "pool-a"), ("route-b", "pool-b"), ("krill", "pool-c")):
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            model_prefixes=[prefix],
            group_id=f"grp-{pool}",
            member_id=f"m-{pool}",
            pool=pool,
        )
    ro_resolved = with_resolved_quotas(
        app, settings, clean_req, {}, now_ref[0], work_type="work", check_recoverable_holds=True
    )
    for prefix, pool in (("route-a", "pool-a"), ("route-b", "pool-b"), ("krill", "pool-c")):
        r = ro_resolved.quota_resolutions[(agent, f"{prefix}/example-model")]
        expected_hold_state = "none" if prefix == "krill" else "active"
        assert (
            r.matched_claim and r.claim_source == "router" and r.hold_state == expected_hold_state
        )
        assert r.view is not None and r.view.id == f"grp-{pool}"
    assert set(ro_resolved.recoverable_route_holds) == {
        (agent, "route-a/example-model", "pool-a", routes["route-a"]),
        (agent, "route-b/example-model", "pool-b", routes["route-b"]),
    }
    ro_db = _fresh_holds(owner, store, now_ref[0])
    assert all(
        ro_db.get(owner, r).blocks(now_ref[0])
        for r in (*routes.values(), bare_route, other_host_route)
    )

    # Single auto/default dispatch skips stopped krill, picks route-a, keeps others blocked.
    async with admit_create(
        app, _dispatch_create_body(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None and chosen.body.model_override == "route-a/example-model"
    after_auto = _fresh_holds(owner, store, now_ref[0])
    assert after_auto.get(owner, routes["route-a"]).status(now_ref[0]) == "usable"
    assert after_auto.get(owner, routes["route-a"]).last_success_at == t0 + 20
    for still_blocked in (
        routes["route-b"],
        routes["krill"],
        routes["cxrouter"],
        bare_route,
        other_host_route,
    ):
        assert after_auto.get(owner, still_blocked).blocks(now_ref[0])

    # Explicit named dispatch keeps unrecovered cxrouter and stopped krill blocked.
    for blocked_model in ("cxrouter/example-model", "krill/example-model", "example-model"):
        with pytest.raises(HTTPException) as exc:
            async with admit_create(
                app,
                _dispatch_create_body(
                    parent_session_id=caller.id,
                    agent_id=agent,
                    model_override=blocked_model,
                    choice_reason="probe",
                ),
                caller,
                owner,
            ):
                raise AssertionError(f"{blocked_model} must remain blocked")
        assert exc.value.status_code == 409

    # Explicit named dispatch admits route-b and clears only route-b.
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-b/example-model",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_b:
        assert chosen_b is not None and chosen_b.body.model_override == "route-b/example-model"
    after_b = _fresh_holds(owner, store, now_ref[0])
    assert after_b.get(owner, routes["route-b"]).status(now_ref[0]) == "usable"
    for still_blocked in (routes["krill"], routes["cxrouter"], bare_route, other_host_route):
        assert after_b.get(owner, still_blocked).blocks(now_ref[0])

    # Exact user_ep claim clears bare/default model only.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 21,
        endpoint=user_ep,
        group_id="grp-default",
        member_id="m-default",
        pool="pool-default",
    )
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="example-model",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_default:
        assert chosen_default is not None and chosen_default.body.model_override == "example-model"
    after_default = _fresh_holds(owner, store, now_ref[0])
    assert after_default.get(owner, bare_route).status(now_ref[0]) == "usable"
    for still_blocked in (routes["krill"], routes["cxrouter"], other_host_route):
        assert after_default.get(owner, still_blocked).blocks(now_ref[0])


@pytest.mark.asyncio
async def test_single_dispatch_shared_endpoint_queries_and_readonly_scoping(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import ChoiceRequest, Link
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, other_host, agent = "owner@example.test", "a" * 32, "b" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    user_ep, launch_ep = endpoint_id(_USER_ZONE), endpoint_id(_LAUNCH_ZONE)
    assert user_ep and launch_ep and user_ep != launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    shared_route = json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )

    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    bare_link = Link(agent=agent, model="example-model")
    # Wrong-zone, wrong-host, and prefix-only claims must not produce recovery evidence.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        endpoint=user_ep,
        model_prefixes=["route-a"],
        group_id="wrong-zone",
        member_id="m-zone",
    )
    _report_recovery_claim(
        service,
        owner,
        other_host,
        observed_at=t0 + 10,
        endpoint=launch_ep,
        model_prefixes=["route-a"],
        group_id="wrong-host",
        member_id="m-host",
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["route-a"],
        group_id="prefix-only",
        member_id="m-prefix",
    )
    batches.clear()
    neg = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        extra_links=(bare_link,),
        check_recoverable_holds=True,
    )
    by_model = {q["model"]: q for q in batches[-1]}
    for prefix in _DEFAULT_ROUTE_POOLS:
        q = by_model[f"{prefix}/example-model"]
        assert q["route"] == shared_route
        assert q["endpoint"] == launch_ep
        assert q["require_exact_endpoint_for_clear"] is True
        assert q["is_official"] is False
    assert by_model["example-model"]["endpoint"] == user_ep
    assert by_model["example-model"]["require_exact_endpoint_for_clear"] is True
    assert neg.recoverable_route_holds == {}

    # Exact endpoint + single-prefix claim marks only route-a recoverable while staying read-only.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=["route-a"],
        group_id="group-pool-a",
        member_id="member-pool-a",
        pool="pool-a",
    )
    scoped = with_resolved_quotas(
        app, settings, clean_req, {}, now_ref[0], work_type="work", check_recoverable_holds=True
    )
    res_a = scoped.quota_resolutions[(agent, "route-a/example-model")]
    assert res_a.matched_claim and res_a.claim_source == "router"
    assert res_a.view is not None and res_a.view.id == "group-pool-a"
    assert res_a.hold_state == "active"
    assert set(scoped.recoverable_route_holds) == {
        (agent, "route-a/example-model", "pool-a", shared_route)
    }
    for peer in ("route-b", "krill", "cxrouter"):
        peer_res = scoped.quota_resolutions[(agent, f"{peer}/example-model")]
        assert not peer_res.matched_claim and peer_res.hold_state == "active"
    assert _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route).blocks(now_ref[0])

    # Before route-a clears the shared hold, real explicit admission for route-b is rejected.
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    with pytest.raises(HTTPException) as exc_b:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-b/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("unrecovered route-b must be blocked before route-a clears hold")
    assert exc_b.value.status_code == 409
    assert _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route).blocks(now_ref[0])


@pytest.mark.asyncio
async def test_repro_shared_endpoint_single_prefix_keeps_peers_blocked(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserved failing repro for Defect A: shared-endpoint provider_route collapses prefixes.

    When HostHello reports the same endpoint for all four prefixes, admitting one recovered
    prefix (route-a) clears the collapsed [host, agent, ep] hold key and unblocks unrecovered
    route-b/krill/cxrouter despite zero recovery claims for them.
    """
    from omnigent.server.session_choice_runtime import admit_create

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    from omnigent.usage.routes import endpoint_id

    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    holds = state_for(app).route_holds
    for prefix in _DEFAULT_ROUTE_POOLS:
        route = provider_route(
            host,
            agent,
            f"{prefix}/example-model",
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=routes_map,
        )
        assert holds.record(
            owner,
            RouteHold(route=route, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=["route-a"],
        group_id="group-pool-a",
        member_id="member-pool-a",
        pool="pool-a",
    )
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    with pytest.raises(HTTPException) as pre_b:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-b/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("unrecovered route-b must start blocked")
    assert pre_b.value.status_code == 409

    # Real single dispatch admits recovered route-a.
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-a/example-model",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_a:
        assert chosen_a is not None and chosen_a.body.model_override == "route-a/example-model"

    # Required invariant: unrecovered route-b must STILL be blocked after route-a admission.
    with pytest.raises(HTTPException) as post_b:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-b/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("unrecovered route-b must remain blocked after route-a clears")
    assert post_b.value.status_code == 409


@pytest.mark.asyncio
async def test_shared_endpoint_model_scoped_claim_does_not_clear_peers(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact endpoint plus models must remain model-scoped even with empty model_prefixes."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    model_names = {
        "route-a": "alpha",
        "route-b": "beta",
        "krill": "gamma",
        "cxrouter": "delta",
    }
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/{model_names[prefix]}"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/alpha",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=[],
        models=["alpha"],
        group_id="grp-pool-a",
        member_id="m-pool-a",
        pool="pool-a",
    )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    res_a = resolved.quota_resolutions[(agent, "route-a/alpha")]
    assert res_a.matched_claim and res_a.hold_state == "active"
    assert set(resolved.recoverable_route_holds) == {
        (agent, "route-a/alpha", "pool-a", shared_route)
    }
    assert resolved.recoverable_endpoint_wide == frozenset()
    matrix = {
        (agent, f"{prefix}/{model_names[prefix]}", pool, shared_route)
        for prefix, pool in _DEFAULT_ROUTE_POOLS.items()
    }
    assert not (resolved.recoverable_endpoint_wide & matrix)

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-a/alpha",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_a:
        assert chosen_a is not None and chosen_a.body.model_override == "route-a/alpha"
    after_a = _fresh_holds(owner, store, now_ref[0])
    assert after_a.get(owner, shared_route).blocks(now_ref[0])
    with pytest.raises(HTTPException) as exc_b:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-b/beta",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("route-b must stay blocked after model-scoped route-a admission")
    assert exc_b.value.status_code == 409


@pytest.mark.asyncio
async def test_shared_endpoint_same_prefix_different_models_stay_isolated(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model-scoped claim must not clear another model sharing the same route prefix."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {"route-a": {"base_url": _LAUNCH_ZONE}},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": "route-a/model-one"}]}],
        [{"links": [{"agent": agent, "model": "route-a/model-two"}]}],
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri,
            monkeypatch,
            host_routes=hello_routes,
            tiers=tiers,
            now_ref=now_ref,
            route_pools={"route-a": "pool-a"},
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/model-one",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=[],
        models=["model-one"],
        group_id="grp-pool-a",
        member_id="m-pool-a",
        pool="pool-a",
    )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    assert (agent, "route-a/model-one") in resolved.quota_resolutions
    assert (agent, "route-a/model-two") in resolved.quota_resolutions
    res_one = resolved.quota_resolutions[(agent, "route-a/model-one")]
    res_two = resolved.quota_resolutions[(agent, "route-a/model-two")]
    assert res_one.matched_claim and res_one.hold_state == "active"
    assert not res_two.matched_claim and res_two.hold_state == "active"
    assert set(resolved.recoverable_route_holds) == {
        (agent, "route-a/model-one", "pool-a", shared_route)
    }
    assert resolved.recoverable_endpoint_wide == frozenset()

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-a/model-one",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_one:
        assert chosen_one is not None and chosen_one.body.model_override == "route-a/model-one"
    after_one = _fresh_holds(owner, store, now_ref[0])
    assert after_one.get(owner, shared_route).blocks(now_ref[0])
    with pytest.raises(HTTPException) as exc_two:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-a/model-two",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("route-a/model-two must stay blocked after model-one admission")
    assert exc_two.value.status_code == 409


@pytest.mark.asyncio
async def test_shared_endpoint_full_prefix_coverage_clears_with_oldest_evidence(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full prefix coverage newer than the hold clears the route at oldest evidence."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    observed = {
        "route-a": t0 + 22,
        "route-b": t0 + 20,
        "krill": t0 + 23,
        "cxrouter": t0 + 24,
    }
    for prefix, pool in _DEFAULT_ROUTE_POOLS.items():
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=observed[prefix],
            endpoint=launch_ep,
            model_prefixes=[prefix],
            group_id=f"grp-{pool}",
            member_id=f"m-{pool}",
            pool=pool,
        )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    expected_keys = {
        (agent, f"{prefix}/example-model", pool, shared_route)
        for prefix, pool in _DEFAULT_ROUTE_POOLS.items()
    }
    assert set(resolved.recoverable_route_holds) == expected_keys
    assert resolved.recoverable_endpoint_wide == frozenset()

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app, _dispatch_create_body(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None and chosen.body.model_override == "route-a/example-model"
    cleared = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert not cleared.blocks(now_ref[0])
    assert cleared.status(now_ref[0]) == "usable"
    assert cleared.last_success_at == observed["route-b"]


@pytest.mark.asyncio
async def test_shared_endpoint_stale_peer_evidence_does_not_clear_newer_replica_denial(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer claim older than a replica denial keeps the hold after fresh route-a admission."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.route_holds import RouteHolds
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    observed = {
        "route-a": t0 + 20,
        "route-b": t0 + 10,
        "krill": t0 + 20,
        "cxrouter": t0 + 20,
    }
    for prefix, pool in _DEFAULT_ROUTE_POOLS.items():
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=observed[prefix],
            endpoint=launch_ep,
            model_prefixes=[prefix],
            group_id=f"grp-{pool}",
            member_id=f"m-{pool}",
            pool=pool,
        )
    denial_at = t0 + 15
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    stale = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    assert set(stale.recoverable_route_holds) == {
        (agent, f"{prefix}/example-model", pool, shared_route)
        for prefix, pool in _DEFAULT_ROUTE_POOLS.items()
    }
    orig_admit = holds.admit_routes
    inserted = False

    def insert_newer_replica_denial(*args, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            assert RouteHolds().record(
                owner,
                RouteHold(
                    route=shared_route,
                    state="limited",
                    code="relay_limit",
                    observed_at=denial_at,
                ),
                store,
            )
        return orig_admit(*args, **kwargs)

    monkeypatch.setattr(holds, "admit_routes", insert_newer_replica_denial)
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app, _dispatch_create_body(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None and chosen.body.model_override == "route-a/example-model"
    durable = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert durable.blocks(now_ref[0])
    assert durable.state == "limited" and durable.code == "relay_limit"
    assert durable.observed_at == denial_at
    with pytest.raises(HTTPException) as exc_b:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-b/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError(
                "stale route-b evidence must not admit after newer replica denial"
            )
    assert exc_b.value.status_code == 409
    durable_after = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert durable_after.blocks(now_ref[0]) and durable_after.observed_at == denial_at


@pytest.mark.asyncio
async def test_shared_endpoint_genuine_endpoint_wide_clears_and_stops_remain(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrestricted exact-endpoint claim may clear all prefixes; a manual stop may not."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    same_pool = dict.fromkeys(_DEFAULT_ROUTE_POOLS, "pool-a")
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri,
            monkeypatch,
            host_routes=hello_routes,
            tiers=tiers,
            now_ref=now_ref,
            route_pools=same_pool,
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=[],
        models=[],
        group_id="grp-pool-a",
        member_id="m-pool-a",
        pool="pool-a",
    )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    expected_keys = {
        (agent, f"{prefix}/example-model", "pool-a", shared_route)
        for prefix in _DEFAULT_ROUTE_POOLS
    }
    assert resolved.recoverable_endpoint_wide == frozenset(expected_keys)
    assert set(resolved.recoverable_route_holds) == expected_keys

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-a/example-model",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_a:
        assert chosen_a is not None and chosen_a.body.model_override == "route-a/example-model"
    cleared = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert not cleared.blocks(now_ref[0])
    assert cleared.status(now_ref[0]) == "usable"
    assert cleared.last_success_at == t0 + 20
    async with admit_create(
        app,
        _dispatch_create_body(
            parent_session_id=caller.id,
            agent_id=agent,
            model_override="route-b/example-model",
            choice_reason="probe",
        ),
        caller,
        owner,
    ) as chosen_b:
        assert chosen_b is not None and chosen_b.body.model_override == "route-b/example-model"

    assert holds.record(
        owner,
        RouteHold(
            route=shared_route,
            state="stopped",
            code="billing_disabled",
            observed_at=t0 + 30,
        ),
        store,
    )
    with pytest.raises(HTTPException) as stopped_exc:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-a/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError("endpoint-wide recovery must not clear a manual route stop")
    assert stopped_exc.value.status_code == 409
    stopped = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert stopped.blocks(now_ref[0]) and stopped.state == "stopped"


@pytest.mark.asyncio
async def test_shared_endpoint_model_scoped_prefix_blocks_full_coverage_clear(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model-scoped evidence on one prefix must not complete shared-endpoint coverage."""
    import json

    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.routes import endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    launch_ep = endpoint_id(_LAUNCH_ZONE)
    assert launch_ep
    hello_routes = _decode_codex_host_hello(
        {
            "openai_base_url": _USER_ZONE,
            "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
        }
    )
    model_names = {
        "route-a": "alpha",
        "route-b": "beta",
        "krill": "gamma",
        "cxrouter": "delta",
    }
    tiers = [
        [{"links": [{"agent": agent, "model": f"{prefix}/{model_names[prefix]}"}]}]
        for prefix in _DEFAULT_ROUTE_POOLS
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    shared_route = provider_route(
        host,
        agent,
        "route-a/alpha",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    assert shared_route == json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(route=shared_route, state="limited", code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=launch_ep,
        model_prefixes=[],
        models=["alpha"],
        group_id="grp-pool-a",
        member_id="m-pool-a",
        pool="pool-a",
    )
    for prefix, pool in _DEFAULT_ROUTE_POOLS.items():
        if prefix == "route-a":
            continue
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            endpoint=launch_ep,
            model_prefixes=[prefix],
            group_id=f"grp-{pool}",
            member_id=f"m-{pool}",
            pool=pool,
        )
    clean_req = ChoiceRequest(
        owner,
        host,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        clean_req,
        {},
        now_ref[0],
        work_type="work",
        check_recoverable_holds=True,
    )
    expected_keys = {
        (agent, f"{prefix}/{model_names[prefix]}", pool, shared_route)
        for prefix, pool in _DEFAULT_ROUTE_POOLS.items()
    }
    assert set(resolved.recoverable_route_holds) == expected_keys
    assert resolved.recoverable_endpoint_wide == frozenset()

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    async with admit_create(
        app, _dispatch_create_body(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None and chosen.body.model_override == "route-a/alpha"
    durable = _fresh_holds(owner, store, now_ref[0]).get(owner, shared_route)
    assert durable.blocks(now_ref[0])
    with pytest.raises(HTTPException) as exc_unlisted:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-a/model-two",
                choice_reason="probe",
            ),
            caller,
            owner,
        ):
            raise AssertionError(
                "unlisted route-a model must stay blocked after model-scoped clear"
            )
    assert exc_unlisted.value.status_code == 409


@pytest.mark.asyncio
async def test_ordinary_model_scoped_recovery_does_not_clear_route_hold(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ordinary reconcile must not durably clear a pool route on model-scoped evidence."""
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import admit_ordinary_route

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    model = "cxrouter/model"
    app, service, store, _convs, _prefs, settings, routes_map = _make_recovery_env(
        db_uri, mode="meter"
    )
    route = provider_route(
        host,
        agent,
        model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    state = state_for(app)
    assert state.route_holds.record(
        owner,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
        models=["model"],
        group_id="grp-pool-a",
        member_id="m-pool-a",
        pool="pool-a",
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
    sess = Conversation(
        id="conv_model_scoped_resume",
        root_conversation_id="conv_model_scoped_resume",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
    )
    await admit_ordinary_route(app, sess, host)
    assert state.route_holds.get(owner, route).blocks(t0 + 15)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["ordinary", "launched"])
@pytest.mark.parametrize("denial", ["limited", "stopped"])
async def test_ordinary_and_launched_race_replica_newer_denial(
    tmp_path, monkeypatch: pytest.MonkeyPatch, path: str, denial: str
) -> None:
    """Newer durable replica denials block prefix-scoped ordinary/launched bypass transactions."""
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import (
        admit_launched_endpoint,
        admit_ordinary_route,
    )
    from omnigent.usage.route_holds import RouteHolds

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now = t0 + 30
    denial_state = "stopped" if denial == "stopped" else "limited"
    denial_code = "billing_disabled" if denial == "stopped" else "relay_limit"
    db_uri = f"sqlite:///{tmp_path / f'race-{path}-{denial}.db'}"

    if path == "ordinary":
        from omnigent.usage.routes import endpoint_id

        now_ref = [now]
        launch_ep = endpoint_id(_LAUNCH_ZONE)
        assert launch_ep
        hello_routes = _decode_codex_host_hello(
            {
                "openai_base_url": _USER_ZONE,
                "model_providers": {p: {"base_url": _LAUNCH_ZONE} for p in _DEFAULT_ROUTE_POOLS},
            }
        )
        tiers = [
            [{"links": [{"agent": agent, "model": f"{prefix}/example-model"}]}]
            for prefix in _DEFAULT_ROUTE_POOLS
        ]
        app, service, store, _convs, _prefs, settings, routes_map, _batches = (
            _make_four_prefix_dispatch_env(
                db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
            )
        )
        target_route = provider_route(
            host,
            agent,
            "route-a/example-model",
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=routes_map,
        )
        assert target_route == json.dumps([host, agent, launch_ep])
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            endpoint=launch_ep,
            model_prefixes=["route-a"],
            group_id="grp-pool-a",
            member_id="m-pool-a",
            pool="pool-a",
        )
        holds = state_for(app).route_holds
        assert holds.record(
            owner,
            RouteHold(route=target_route, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
        session = Conversation(
            id=f"conv-ordinary-{denial}",
            root_conversation_id=f"conv-ordinary-{denial}",
            created_at=0,
            updated_at=0,
            agent_id=agent,
            host_id=host,
            model_override="route-a/example-model",
            labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
        )

        async def admit():
            await admit_ordinary_route(app, session, host)
    else:
        app, service, store, _convs, _prefs, settings, _routes = _make_recovery_env(
            db_uri, mode="meter"
        )
        ep = "ep-222222222222"
        target_route = json.dumps([host, agent, ep])
        model = "cxrouter/model"
        monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now)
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
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            endpoint=ep,
            model_prefixes=["cxrouter"],
            group_id="grp-pool-a",
            member_id="m-pool-a",
            pool="pool-a",
        )
        holds = state_for(app).route_holds
        assert holds.record(
            owner,
            RouteHold(route=target_route, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
        session = Conversation(
            id=f"conv-launched-{denial}",
            root_conversation_id=f"conv-launched-{denial}",
            created_at=0,
            updated_at=0,
            agent_id=agent,
            host_id=host,
            model_override=model,
            runner_id="runner-example",
            labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
        )

        async def admit():
            await admit_launched_endpoint(app, session, ep)

    orig_admit = holds.admit_routes

    def race_newer_denial(*args, **kwargs):
        assert RouteHolds().record(
            owner,
            RouteHold(
                route=target_route,
                state=denial_state,
                code=denial_code,
                observed_at=t0 + 25,
            ),
            store,
        )
        return orig_admit(*args, **kwargs)

    monkeypatch.setattr(holds, "admit_routes", race_newer_denial)
    with pytest.raises(HTTPException) as exc:
        await admit()
    assert exc.value.status_code == 409
    durable = _fresh_holds(owner, store, now).get(owner, target_route)
    assert durable.blocks(now)
    assert durable.state == denial_state and durable.code == denial_code
    assert durable.observed_at == t0 + 25


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "stale_observed_at_equal_to_hold",
        "clock_skew_prehold_receipt",
        "fresh_until_boundary",
        "older_section_ignored_and_unavailable_retires_claim",
    ],
)
async def test_single_dispatch_claim_version_and_freshness_boundaries(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from omnigent.server.session_choice import ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, with_resolved_quotas
    from omnigent.usage.contract import UsageReportV2

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 25]
    hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
    tiers = [
        [{"links": [{"agent": agent, "model": "route-a/example-model"}]}],
        [{"links": [{"agent": agent, "model": "route-b/example-model"}]}],
    ]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            f"sqlite:///{tmp_path / f'{case}.db'}",
            monkeypatch,
            host_routes=hello_routes,
            tiers=tiers,
            now_ref=now_ref,
        )
    )
    route_a = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    route_b = provider_route(
        host,
        agent,
        "route-b/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    holds = state_for(app).route_holds
    assert holds.record(
        owner, RouteHold(route=route_a, state="limited", code="relay_limit", observed_at=t0), store
    )
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")

    async def explicit(model: str):
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override=model,
                choice_reason="probe",
            ),
            caller,
            owner,
        ) as chosen:
            return chosen

    if case == "stale_observed_at_equal_to_hold":
        _report_recovery_claim(
            service, owner, host, observed_at=t0, model_prefixes=["route-a"], group_id="grp-a"
        )
        with pytest.raises(HTTPException) as exc:
            await explicit("route-a/example-model")
        assert exc.value.status_code == 409
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).blocks(now_ref[0])
    elif case == "clock_skew_prehold_receipt":
        # Report claims observed_at=t0+10, received at t0 (first_received_at <= hold).
        service.report_account(
            owner,
            "m-skew",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 3600,
                    "source": "pool-a",
                    "product": "codex",
                    "host_id": host,
                    "windows": [
                        {
                            "id": "7d",
                            "kind": "weekly",
                            "percent_used": 10.0,
                            "window_minutes": 10080,
                            "resets_at": t0 + 86400,
                        }
                    ],
                }
            ),
            now=t0,
        )
        service.report_account(
            owner,
            "grp-skew",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "account_group": {
                        "members": [{"account_id": "m-skew"}],
                        "pick": "m-skew",
                        "bucket": "pool-a",
                    },
                }
            ),
            now=t0,
        )
        service.report_account(
            owner,
            "grp-skew",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "route": {"product": "codex", "host_id": host, "model_prefixes": ["route-a"]},
                }
            ),
            now=t0,
        )
        with pytest.raises(HTTPException) as exc:
            await explicit("route-a/example-model")
        assert exc.value.status_code == 409
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).blocks(now_ref[0])
    elif case == "fresh_until_boundary":
        service.report_account(
            owner,
            "m-bnd",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 20,
                    "fresh_until": t0 + 3600,
                    "source": "pool-a",
                    "product": "codex",
                    "host_id": host,
                    "windows": [
                        {
                            "id": "7d",
                            "kind": "weekly",
                            "percent_used": 10.0,
                            "window_minutes": 10080,
                            "resets_at": t0 + 86400,
                        }
                    ],
                }
            ),
            now=t0 + 20,
        )
        for section in (
            {
                "account_group": {
                    "members": [{"account_id": "m-bnd"}],
                    "pick": "m-bnd",
                    "bucket": "pool-a",
                }
            },
            {"route": {"product": "codex", "host_id": host, "model_prefixes": ["route-a"]}},
        ):
            service.report_account(
                owner,
                "grp-bnd",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 20,
                        "fresh_until": t0 + 100,
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": host,
                        **section,
                    }
                ),
                now=t0 + 20,
            )
        clean_req = ChoiceRequest(
            owner,
            host,
            products={agent: "codex"},
            harnesses={agent: "codex-native"},
            host_routes=routes_map,
        )
        now_ref[0] = t0 + 101
        expired = with_resolved_quotas(
            app,
            settings,
            clean_req,
            {},
            now_ref[0],
            work_type="work",
            check_recoverable_holds=True,
        ).quota_resolutions[(agent, "route-a/example-model")]
        assert not expired.matched_claim
        with pytest.raises(HTTPException) as exc:
            await explicit("route-a/example-model")
        assert exc.value.status_code == 409
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).blocks(now_ref[0])

        now_ref[0] = t0 + 100
        assert await explicit("route-a/example-model") is not None
        assert (
            _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).status(now_ref[0])
            == "usable"
        )
    else:
        assert holds.record(
            owner,
            RouteHold(route=route_b, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            model_prefixes=["route-a"],
            group_id="grp-a",
            member_id="m-a",
            pool="pool-a",
        )
        older_group = service.report_account(
            owner,
            "grp-a",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "account_group": {
                        "members": [{"account_id": "m-a"}],
                        "pick": "m-a",
                        "bucket": "pool-a",
                    },
                }
            ),
            now=t0 + 21,
        )
        older_route = service.report_account(
            owner,
            "grp-a",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "route": {"product": "codex", "host_id": host, "model_prefixes": ["route-a"]},
                }
            ),
            now=t0 + 21,
        )
        assert older_group is not None and "account_group" in older_group.older_sections
        assert older_route is not None and "route" in older_route.older_sections
        assert await explicit("route-a/example-model") is not None
        assert (
            _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).status(now_ref[0])
            == "usable"
        )

        # Unavailable report retires route-b recovery until a strictly newer full fresh report.
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            model_prefixes=["route-b"],
            group_id="grp-b",
            member_id="m-b",
            pool="pool-b",
        )
        service.report_account(
            owner,
            "grp-b",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 22,
                    "status": "unavailable",
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                }
            ),
            now=t0 + 22,
        )
        with pytest.raises(HTTPException) as exc_unavail:
            await explicit("route-b/example-model")
        assert exc_unavail.value.status_code == 409
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_b).blocks(now_ref[0])

        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 25,
            model_prefixes=["route-b"],
            group_id="grp-b",
            member_id="m-b",
            pool="pool-b",
        )
        now_ref[0] = t0 + 26
        assert await explicit("route-b/example-model") is not None
        assert (
            _fresh_holds(owner, store, now_ref[0]).get(owner, route_b).status(now_ref[0])
            == "usable"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "newer_relay_limit_denial",
        "newer_stopped_denial",
        "two_replica_concurrent_dispatch",
        "cancel_before_commit",
        "cancel_after_commit",
    ],
)
async def test_single_dispatch_newer_denial_concurrency_and_cancel_boundaries(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import threading

    from omnigent.server.session_choice_runtime import admit_create
    from omnigent.usage.route_holds import RouteHolds

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
    tiers = [
        [{"links": [{"agent": agent, "model": "route-a/example-model"}]}],
        [{"links": [{"agent": agent, "model": "route-b/example-model"}]}],
    ]
    db_uri = f"sqlite:///{tmp_path / f'{case}.db'}"
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    route_a = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    route_b = provider_route(
        host,
        agent,
        "route-b/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    holds = state_for(app).route_holds
    for r in (route_a, route_b):
        assert holds.record(
            owner, RouteHold(route=r, state="limited", code="relay_limit", observed_at=t0), store
        )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        model_prefixes=["route-a"],
        group_id="grp-a",
        member_id="m-a",
        pool="pool-a",
    )
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")

    async def explicit(target_app, model: str):
        async with admit_create(
            target_app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override=model,
                choice_reason="probe",
            ),
            caller,
            owner,
        ) as chosen:
            return chosen

    if case in {"newer_relay_limit_denial", "newer_stopped_denial"}:
        denial_state = "stopped" if case == "newer_stopped_denial" else "limited"
        denial_code = "billing_disabled" if case == "newer_stopped_denial" else "relay_limit"
        orig_admit = holds.admit_routes

        def inject_newer_denial(*args, **kwargs):
            RouteHolds().record(
                owner,
                RouteHold(
                    route=route_a,
                    state=denial_state,
                    code=denial_code,
                    observed_at=t0 + 25,
                ),
                store,
            )
            return orig_admit(*args, **kwargs)

        monkeypatch.setattr(holds, "admit_routes", inject_newer_denial)
        with pytest.raises(HTTPException) as exc:
            await explicit(app, "route-a/example-model")
        assert exc.value.status_code == 409
        reloaded = _fresh_holds(owner, store, now_ref[0])
        hold_a = reloaded.get(owner, route_a)
        assert hold_a is not None and hold_a.state == denial_state and hold_a.code == denial_code
        assert hold_a.observed_at == t0 + 25 and hold_a.blocks(now_ref[0])
        assert reloaded.get(owner, route_b).blocks(now_ref[0])
    elif case == "two_replica_concurrent_dispatch":
        replica_b = SimpleNamespace(
            state=SimpleNamespace(
                **{
                    **{k: v for k, v in vars(app.state).items() if k != "session_choice_states"},
                    "agent_quota_service": app.state.agent_quota_service,
                    "child_cap_locks": ChildCapLocks(),
                }
            )
        )
        assert state_for(replica_b) is not state_for(app)
        assert state_for(replica_b).route_holds is not state_for(app).route_holds
        state_for(replica_b).route_holds.hydrate(owner, UsageSnapshotStore(db_uri), now_ref[0])
        res_a, res_b = await asyncio.gather(
            explicit(app, "route-a/example-model"),
            explicit(replica_b, "route-b/example-model"),
            return_exceptions=True,
        )
        assert not isinstance(res_a, BaseException) and res_a is not None
        assert isinstance(res_b, HTTPException) and res_b.status_code == 409
        reloaded = _fresh_holds(owner, store, now_ref[0])
        assert reloaded.get(owner, route_a).status(now_ref[0]) == "usable"
        assert reloaded.get(owner, route_b).blocks(now_ref[0])
    else:
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            model_prefixes=["route-b"],
            group_id="grp-b",
            member_id="m-b",
            pool="pool-b",
        )
        entered = threading.Event()
        allow_finish = threading.Event()
        settled = threading.Event()
        orig_admit = holds.admit_routes

        def blocking_admit(*args, **kwargs):
            try:
                if case == "cancel_after_commit":
                    result = orig_admit(*args, **kwargs)
                    entered.set()
                    assert allow_finish.wait(5.0)
                    return result
                entered.set()
                assert allow_finish.wait(5.0)
                return orig_admit(*args, **kwargs)
            finally:
                settled.set()

        monkeypatch.setattr(holds, "admit_routes", blocking_admit)
        task = asyncio.create_task(explicit(app, "route-a/example-model"))
        assert await asyncio.to_thread(entered.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        allow_finish.set()
        if case == "cancel_before_commit":
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(settled.wait, 5.0)
            reloaded = _fresh_holds(owner, store, now_ref[0])
            assert reloaded.get(owner, route_a).blocks(now_ref[0])
            assert reloaded.get(owner, route_b).blocks(now_ref[0])
        else:
            assert await task is not None
            assert await asyncio.to_thread(settled.wait, 5.0)
            reloaded = _fresh_holds(owner, store, now_ref[0])
            assert reloaded.get(owner, route_a).status(now_ref[0]) == "usable"
            assert reloaded.get(owner, route_b).blocks(now_ref[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["probe_after", "until_expiry", "pool_cooldown"])
async def test_single_dispatch_cooldown_and_hold_expiry_boundaries(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from omnigent.server.session_choice_runtime import admit_create
    from omnigent.usage.route_holds import ROUTE_PROBE_INTERVAL

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 59]
    hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
    tiers = [
        [{"links": [{"agent": agent, "model": "route-a/example-model"}]}],
        [{"links": [{"agent": agent, "model": "route-b/example-model"}]}],
    ]
    db_uri = f"sqlite:///{tmp_path / f'{case}.db'}"
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            db_uri, monkeypatch, host_routes=hello_routes, tiers=tiers, now_ref=now_ref
        )
    )
    route_a = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    route_b = provider_route(
        host,
        agent,
        "route-b/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    state = state_for(app)
    assert state.route_holds.record(
        owner, RouteHold(route=route_b, state="limited", code="relay_limit", observed_at=t0), store
    )
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")

    async def explicit(target_app, model: str):
        async with admit_create(
            target_app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override=model,
                choice_reason="probe",
            ),
            caller,
            owner,
        ) as chosen:
            return chosen

    if case == "probe_after":
        assert state.route_holds.record(
            owner,
            RouteHold(
                route=route_a,
                state="limited",
                code="relay_limit",
                observed_at=t0,
                probe_after=t0 + 60,
            ),
            store,
        )
        with pytest.raises(HTTPException) as early:
            await explicit(app, "route-a/example-model")
        assert early.value.status_code == 409

        replica_b = SimpleNamespace(
            state=SimpleNamespace(
                **{
                    **{k: v for k, v in vars(app.state).items() if k != "session_choice_states"},
                    "child_cap_locks": ChildCapLocks(),
                }
            )
        )
        assert state_for(replica_b) is not state_for(app)
        assert state_for(replica_b).route_holds is not state_for(app).route_holds
        state_for(replica_b).route_holds.hydrate(owner, UsageSnapshotStore(db_uri), t0 + 60)
        now_ref[0] = t0 + 60
        outcomes = await asyncio.gather(
            explicit(app, "route-a/example-model"),
            explicit(replica_b, "route-a/example-model"),
            return_exceptions=True,
        )
        assert sum(not isinstance(o, BaseException) and o is not None for o in outcomes) == 1
        [denied] = [o for o in outcomes if isinstance(o, HTTPException)]
        assert denied.status_code == 409
        reloaded = _fresh_holds(owner, store, now_ref[0])
        assert reloaded.get(owner, route_a).probe_after == t0 + 60 + ROUTE_PROBE_INTERVAL
        assert reloaded.get(owner, route_b).blocks(now_ref[0])
    elif case == "until_expiry":
        now_ref[0] = t0 + 119
        assert state.route_holds.record(
            owner,
            RouteHold(
                route=route_a,
                state="limited",
                code="relay_limit",
                observed_at=t0,
                until=t0 + 120,
            ),
            store,
        )
        with pytest.raises(HTTPException) as early:
            await explicit(app, "route-a/example-model")
        assert early.value.status_code == 409
        now_ref[0] = t0 + 120
        assert await explicit(app, "route-a/example-model") is not None
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_b).blocks(now_ref[0])
    else:
        assert state.route_holds.record(
            owner,
            RouteHold(route=route_a, state="limited", code="relay_limit", observed_at=t0),
            store,
        )
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 20,
            model_prefixes=["route-a"],
            group_id="grp-a",
            member_id="m-a",
            pool="pool-a",
        )
        state.cooldowns[(owner, "pool-a")] = t0 + 60
        with pytest.raises(HTTPException) as cooled:
            await explicit(app, "route-a/example-model")
        assert cooled.value.status_code == 409
        assert cooled.value.detail["code"] == "cooldown"
        assert _fresh_holds(owner, store, now_ref[0]).get(owner, route_a).blocks(now_ref[0])
        now_ref[0] = t0 + 60
        assert await explicit(app, "route-a/example-model") is not None
        reloaded = _fresh_holds(owner, store, now_ref[0])
        assert reloaded.get(owner, route_a).status(now_ref[0]) == "usable"
        assert reloaded.get(owner, route_b).blocks(now_ref[0])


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

    # Enumeration via with_resolved_quotas stays read-only until actual admission.
    req_live = ChoiceRequest(
        owner,
        host,
        preview=False,
        products={agent: "codex"},
        harnesses={agent: "codex-native"},
        host_routes=routes_map,
    )
    resolved = with_resolved_quotas(
        app,
        settings,
        req_live,
        {},
        t0 + 15,
        work_type="work",
        extra_links=(link,),
        check_recoverable_holds=True,
    )
    assert resolved.quota_resolutions[(agent, model)].hold_state == "active"
    assert (agent, model, "pool-a", r_outer) in resolved.recoverable_route_holds
    assert state.route_holds.get(owner, r_outer).blocks(t0 + 15)

    # Named admit_create clears eligible relay_limit hold on actual admission.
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
    # Named admit_create clears eligible relay_limit hold on actual admission.
    assert not state.route_holds.get(owner, r_outer).blocks(t0 + 15)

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

    # Known runner endpoint requires exact endpoint evidence even without hello or pin.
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
        if claim_kind == "endpoint":
            await admit_launched_endpoint(app, sess, ep)
            assert not state.route_holds.get(owner, r_ep).blocks(t0 + 15)
        else:
            with pytest.raises(HTTPException) as pref_exc:
                await admit_launched_endpoint(app, sess, ep)
            assert pref_exc.value.status_code == 409
            assert state.route_holds.get(owner, r_ep).blocks(t0 + 15)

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

    # Unknown-endpoint host with saved explicit endpoint pin keeps with_resolved_quotas
    # read-only, populates recovery evidence only for exact endpoint claims, and clears
    # only during actual release_choice admission.
    from omnigent.server.session_choice import SLOT_LABEL, ChoiceRequest, Link
    from omnigent.server.session_choice_runtime import release_choice, with_resolved_quotas

    ep_saved = "ep-444444444444"
    agent_up = "c" * 32
    r_saved_pin = json.dumps([host, agent_up, ep_saved])
    app_up, service_up, store_up, convs_up, _prefs_up, settings_up, routes_up = _make_recovery_env(
        f"sqlite:///{tmp_path / 'unknown_saved_pin.db'}", mode="meter", agent=agent_up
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
    link_saved = Link(agent=agent_up, model=model, meter="pool-a")
    object.__setattr__(link_saved, "_bound_routes", (r_saved_pin,))
    req_up = ChoiceRequest(
        owner,
        host,
        preview=False,
        products={agent_up: "codex"},
        harnesses={agent_up: "codex-native"},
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
        check_recoverable_holds=True,
    )
    assert res_pref.quota_resolutions[(agent_up, model)].hold_state == "active"
    assert not any(k[3] == r_saved_pin for k in res_pref.recoverable_route_holds)
    assert state_up.route_holds.get(owner, r_saved_pin).blocks(t0 + 15)

    queued_up = convs_up.create_conversation(
        host_id=host,
        agent_id=agent_up,
        model_override=model,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{host}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent_up,
                    "model": model,
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "poolRoute": r_saved_pin,
                    "work_type": "work",
                }
            ),
        },
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings_snapshot",
        lambda _a, _o: (settings_up, SimpleNamespace(revision="rev-1", locks={})),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings_up
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(s.id, agent_up, host, model, product="codex"),
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *_a, **_kw: "codex-native",
    )

    async def _ctx_up(*_a, **_kw):
        return ChoiceRequest(
            owner,
            host,
            preview=bool(_kw.get("preview", False)),
            products={agent_up: "codex"},
            harnesses={agent_up: "codex-native"},
            host_routes=routes_up,
        )

    async def _auth_up(_a, r):
        return r

    monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx_up)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", _auth_up)
    assert await release_choice(app_up, queued_up, host) is False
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
        check_recoverable_holds=True,
    )
    assert res_exact.quota_resolutions[(agent_up, model)].hold_state == "active"
    assert (agent_up, model, "pool-a", r_saved_pin) in res_exact.recoverable_route_holds
    assert state_up.route_holds.get(owner, r_saved_pin).blocks(t0 + 25)

    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 25)
    assert await release_choice(app_up, queued_up, host) is True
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


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unrelated_release", "unrelated_create", "bound_and_live"])
async def test_release_and_create_keep_enumeration_readonly_and_check_live_blocker(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import json

    from pydantic import BaseModel

    from omnigent.server.session_choice import (
        CHOICE_LABEL,
        SLOT_LABEL,
        ChoiceRequest,
        SessionChoice,
    )
    from omnigent.server.session_choice_runtime import admit_create, release_choice
    from omnigent.usage.routes import HarnessRoutes

    class _FakeCreateBody(BaseModel):
        parent_session_id: str | None = None
        work_type: str | None = "work"
        agent_id: str | None = None
        user_named: bool = False
        choice_reason: str | None = None
        model_override: str | None = None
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
    agent_a = "c" * 32
    agent_b = "d" * 32
    model_a = "cxrouter/model"
    model_b = "otherrouter/model"

    if case in {"unrelated_release", "unrelated_create"}:
        app, service, store, convs, prefs, _settings, routes_map = _make_recovery_env(
            f"sqlite:///{tmp_path / f'{case}.db'}", mode="meter", agent=agent_a, model=model_a
        )
        multi = SessionChoice.model_validate(
            {
                "schemaVersion": 1,
                "enabled": True,
                "workTypes": [{"id": "work", "label": "Work"}],
                "hosts": {
                    host: {
                        "work": [
                            [{"links": [{"agent": agent_a, "model": model_a, "meter": "pool-a"}]}],
                            [{"links": [{"agent": agent_b, "model": model_b, "meter": "pool-b"}]}],
                        ]
                    }
                },
            }
        )
        prefs.replace_session_choice(
            owner,
            multi.model_dump(mode="json", by_alias=True, exclude_none=True),
            prefs.session_choice(owner)["revision"],
        )
        r_a = provider_route(host, agent_a, model_a, product="codex", host_routes=routes_map)
        r_b = provider_route(host, agent_b, model_b, product="codex", host_routes=routes_map)
        state = state_for(app)
        state.route_holds.record(
            owner,
            RouteHold(
                route=r_a,
                state="limited",
                until=t0 + 600,
                code="provider_quota_reached",
                observed_at=t0,
            ),
            store,
        )
        state.route_holds.record(
            owner,
            RouteHold(
                route=r_b, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0
            ),
            store,
        )
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 10,
            model_prefixes=["otherrouter"],
            group_id="grp-other",
            member_id="m-other",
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
            lambda _a, s, *_args, **_kw: RunningIdentity(
                s.id, s.agent_id, host, s.model_override, product="codex"
            ),
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings_snapshot",
            lambda _a, _o: (multi, SimpleNamespace(revision="rev-1", locks={})),
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: multi
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
        )

        async def _ctx(*_a, **_kw):
            return ChoiceRequest(
                owner,
                host,
                preview=bool(_kw.get("preview", False)),
                products={agent_a: "codex", agent_b: "codex"},
                harnesses={agent_a: "codex-native", agent_b: "codex-native"},
                host_routes=routes_map,
            )

        async def _auth(_a, r):
            return r

        monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx)
        monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", _auth)

        if case == "unrelated_release":
            queued = convs.create_conversation(
                host_id=host,
                agent_id=agent_a,
                model_override=model_a,
                workspace="/opt/work/project",
                labels={
                    SLOT_LABEL: f"queued@{host}@pool-a",
                    CHOICE_LABEL: json.dumps(
                        {
                            "agent": agent_a,
                            "model": model_a,
                            "meter": "pool-a",
                            "pool": "pool-a",
                            "poolRoute": r_a,
                            "work_type": "work",
                        }
                    ),
                },
            )
            assert await release_choice(app, queued, host) is False
            assert state.route_holds.get(owner, r_a).blocks(t0 + 15)
            assert state.route_holds.get(owner, r_b).blocks(t0 + 15)
        else:
            # Tier 1 candidate A is healthy; unrelated Tier 2 candidate B stays blocked.
            state.route_holds.record(
                owner,
                RouteHold(route=r_a, observed_at=t0 + 11, last_success_at=t0 + 11),
                store,
            )
            caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
            async with admit_create(
                app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
            ) as chosen:
                assert chosen.body.agent_id == agent_a
            assert state.route_holds.get(owner, r_b).blocks(t0 + 15)
        return

    # case == "bound_and_live": both saved bound_route and live ep- route are blocked.
    ep_live = "ep-222222222222"
    live_routes = {
        "codex": HarnessRoutes(
            default_provider="openai",
            providers={"openai": "ep-111111111111", "cxrouter": ep_live},
            launcher=False,
            official=False,
        )
    }
    app, service, store, convs, _prefs, settings, routes_map = _make_recovery_env(
        f"sqlite:///{tmp_path / 'both.db'}",
        mode="meter",
        host_routes=live_routes,
        agent=agent_a,
        model=model_a,
    )
    bound_route = json.dumps([host, agent_a, "cxrouter"])
    live_route = json.dumps([host, agent_a, ep_live])
    state = state_for(app)
    for route_key in (bound_route, live_route):
        state.route_holds.record(
            owner,
            RouteHold(
                route=route_key,
                state="limited",
                until=t0 + 600,
                code="relay_limit",
                observed_at=t0,
            ),
            store,
        )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])
    queued = convs.create_conversation(
        host_id=host,
        agent_id=agent_a,
        model_override=model_a,
        workspace="/opt/work/project",
        labels={
            SLOT_LABEL: f"queued@{host}@pool-a",
            CHOICE_LABEL: json.dumps(
                {
                    "agent": agent_a,
                    "model": model_a,
                    "meter": "pool-a",
                    "pool": "pool-a",
                    "poolRoute": bound_route,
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
        lambda _a, s, *_args, **_kw: RunningIdentity(
            s.id, agent_a, host, model_a, product="codex"
        ),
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

    async def _ctx_both(*_a, **_kw):
        return ChoiceRequest(
            owner,
            host,
            preview=bool(_kw.get("preview", False)),
            products={agent_a: "codex"},
            harnesses={agent_a: "codex-native"},
            host_routes=routes_map,
        )

    async def _auth_both(_a, r):
        return r

    monkeypatch.setattr("omnigent.server.session_choice_runtime.context_request", _ctx_both)
    monkeypatch.setattr("omnigent.server.session_choice_runtime.authorize_agents", _auth_both)

    # Prefix-only claim must leave BOTH bound_route and live_route blocked.
    assert await release_choice(app, queued, host) is False
    assert state.route_holds.get(owner, bound_route).blocks(t0 + 15)
    assert state.route_holds.get(owner, live_route).blocks(t0 + 15)

    # Adding independent exact-endpoint evidence for live_route admits and clears both.
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 12,
        endpoint=ep_live,
        group_id="grp-ep-live",
        member_id="m-ep-live",
    )
    assert await release_choice(app, queued, host) is True
    assert not state.route_holds.get(owner, bound_route).blocks(t0 + 15)
    assert not state.route_holds.get(owner, live_route).blocks(t0 + 15)


@pytest.mark.asyncio
async def test_known_runner_endpoint_without_hello_or_pin_rejects_prefix_only(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import admit_launched_endpoint

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "codex-native"
    model = "cxrouter/model"
    ep = "ep-222222222222"
    r_ep = json.dumps([host, agent, ep])

    app, service, store, _convs, _prefs, settings, _routes = _make_recovery_env(
        f"sqlite:///{tmp_path / 'no_hello_no_pin.db'}", mode="meter"
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(route=r_ep, state="limited", until=t0 + 600, code="relay_limit", observed_at=t0),
        store,
    )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])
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
    sess = Conversation(
        id="conv_ep_only",
        root_conversation_id="conv_ep_only",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
    )
    with pytest.raises(HTTPException) as exc:
        await admit_launched_endpoint(app, sess, ep)
    assert exc.value.status_code == 409
    assert state.route_holds.get(owner, r_ep).blocks(t0 + 15)

    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        endpoint=ep,
        group_id="grp-ep-exact",
        member_id="m-ep-exact",
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 25)
    await admit_launched_endpoint(app, sess, ep)
    assert not state.route_holds.get(owner, r_ep).blocks(t0 + 25)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "period_only_ordinary",
        "period_only_postlaunch",
        "unreadable_settings_ordinary",
        "unreadable_settings_postlaunch",
    ],
)
async def test_ordinary_and_postlaunch_honor_period_and_unreadable_settings(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import admit_launched_endpoint
    from omnigent.usage.contract import UsageReportV2

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "codex-native"
    model = "cxrouter/gpt-5"
    ep = "ep-222222222222"
    is_postlaunch = case.endswith("postlaunch")
    is_period = case.startswith("period_only")
    target_route = (
        json.dumps([host, agent, ep]) if is_postlaunch else json.dumps([host, agent, "cxrouter"])
    )

    limit_rules = (
        [
            {
                "id": "stop-period",
                "agent": agent,
                "host": host,
                "model": model,
                "reserve": {"mode": "total", "window": "7d-spark", "stopPct": 20},
            }
        ]
        if is_period
        else None
    )
    app, service, store, _convs, prefs, settings, _routes = _make_recovery_env(
        f"sqlite:///{tmp_path / f'{case}.db'}",
        mode="meter",
        schema_version=2 if is_period else 1,
        limit_rules=limit_rules,
        model=model,
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(
            route=target_route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    if is_period:
        prefs.patch_namespace(
            owner,
            "session_collab",
            {"quotaPeriodRules": [{"agent": agent, "period": "7d-spark"}]},
        )
        service.report_account(
            owner,
            "m-period",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 3600,
                    "source": "pool-a",
                    "product": "codex",
                    "host_id": host,
                    "windows": [
                        {
                            "id": "5h",
                            "kind": "session",
                            "percent_used": 10.0,
                            "window_minutes": 300,
                            "resets_at": t0 + 3600,
                        },
                        {
                            "id": "7d-spark",
                            "kind": "weekly_model",
                            "models": ["spark"],
                            "percent_used": 90.0,
                            "window_minutes": 10080,
                            "resets_at": t0 + 86400,
                        },
                    ],
                }
            ),
            now=t0 + 10,
        )
        service.report_account(
            owner,
            "grp-period",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 610,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "account_group": {
                        "members": [{"account_id": "m-period"}],
                        "pick": "m-period",
                        "bucket": "pool-a",
                    },
                }
            ),
            now=t0 + 10,
        )
        claim: dict[str, object] = {"product": "codex", "host_id": host}
        if is_postlaunch:
            claim["endpoint"] = ep
        else:
            claim["model_prefixes"] = ["cxrouter"]
        service.report_account(
            owner,
            "grp-period",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": t0 + 10,
                    "fresh_until": t0 + 610,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": host,
                    "route": claim,
                }
            ),
            now=t0 + 10,
        )
        monkeypatch.setattr(
            "omnigent.server.session_choice_runtime.choice_settings", lambda _a, _o: settings
        )
    else:
        _report_recovery_claim(
            service,
            owner,
            host,
            observed_at=t0 + 10,
            endpoint=ep if is_postlaunch else None,
            model_prefixes=None if is_postlaunch else ["cxrouter"],
        )

        def _unreadable(_a, _o):
            raise HTTPException(409, {"code": "session_choice_configuration"})

        monkeypatch.setattr("omnigent.server.session_choice_runtime.choice_settings", _unreadable)

    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *_a, **_kw: {}
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _a, s, *_args, **_kw: RunningIdentity(s.id, agent, host, model, product="codex"),
    )
    sess = Conversation(
        id=f"conv_{case}",
        root_conversation_id=f"conv_{case}",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
    )
    with pytest.raises(HTTPException) as exc:
        if is_postlaunch:
            await admit_launched_endpoint(app, sess, ep)
        else:
            await admit_ordinary_route(app, sess, host)
    assert exc.value.status_code == 409
    assert state.route_holds.get(owner, target_route).blocks(t0 + 15)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "cas_false",
        "cas_raises",
        "late_hold_on_second_route",
        "admit_create_raises",
        "admit_create_cancelled",
        "admit_create_succeeds",
    ],
)
async def test_r2_f1_atomic_dual_route_cas_and_admit_create_rollback(
    tmp_path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import json

    from pydantic import BaseModel

    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL, ChoiceRequest
    from omnigent.server.session_choice_runtime import admit_create, release_choice
    from omnigent.usage.route_holds import RouteHolds
    from omnigent.usage.routes import HarnessRoutes

    class _FakeCreateBody(BaseModel):
        parent_session_id: str | None = None
        work_type: str | None = "work"
        agent_id: str | None = "c" * 32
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
    agent = "c" * 32
    model = "cxrouter/model"
    ep_live = "ep-222222222222"
    live_routes = {
        "codex": HarnessRoutes(
            default_provider="openai",
            providers={"openai": "ep-111111111111", "cxrouter": ep_live},
            launcher=False,
            official=False,
        )
    }
    app, service, store, convs, _prefs, settings, routes_map = _make_recovery_env(
        f"sqlite:///{tmp_path / f'{case}.db'}",
        mode="meter",
        host_routes=live_routes,
        agent=agent,
        model=model,
    )
    bound_route = json.dumps([host, agent, "cxrouter"])
    live_route = json.dumps([host, agent, ep_live])
    state = state_for(app)
    for route_key in (bound_route, live_route):
        state.route_holds.record(
            owner,
            RouteHold(
                route=route_key,
                state="limited",
                until=t0 + 600,
                code="relay_limit",
                observed_at=t0,
            ),
            store,
        )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 12,
        endpoint=ep_live,
        group_id="grp-ep-live",
        member_id="m-ep-live",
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

    def _fresh_holds() -> RouteHolds:
        hydrated = RouteHolds()
        hydrated.hydrate(owner, store, t0 + 15)
        return hydrated

    if case.startswith("admit_create_"):
        caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
        if case == "admit_create_raises":
            with pytest.raises(RuntimeError, match="create failed"):
                async with admit_create(
                    app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
                ) as chosen:
                    assert chosen is not None
                    raise RuntimeError("create failed")
            assert state.route_holds.get(owner, live_route).blocks(t0 + 15)
            assert _fresh_holds().get(owner, live_route).blocks(t0 + 15)
        elif case == "admit_create_cancelled":
            with pytest.raises(asyncio.CancelledError):
                async with admit_create(
                    app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
                ) as chosen:
                    assert chosen is not None
                    raise asyncio.CancelledError()
            assert state.route_holds.get(owner, live_route).blocks(t0 + 15)
            assert _fresh_holds().get(owner, live_route).blocks(t0 + 15)
        else:
            async with admit_create(
                app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
            ) as chosen:
                assert chosen is not None
            assert not state.route_holds.get(owner, live_route).blocks(t0 + 15)
            assert not _fresh_holds().get(owner, live_route).blocks(t0 + 15)
        return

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
                    "poolRoute": bound_route,
                    "work_type": "work",
                }
            ),
        },
    )
    orig_cas = convs.mutate_label_group
    if case == "cas_false":

        def _lost_reservation(session_id, prefix, mutate):
            return orig_cas(
                session_id, prefix, lambda labels: mutate({**labels, SLOT_LABEL: "other"})
            )

        monkeypatch.setattr(convs, "mutate_label_group", _lost_reservation)
        assert await release_choice(app, queued, host) is False
    elif case == "cas_raises":

        def _boom(*_a, **_kw):
            raise RuntimeError("cas boom")

        monkeypatch.setattr(convs, "mutate_label_group", _boom)
        with pytest.raises(RuntimeError, match="cas boom"):
            await release_choice(app, queued, host)
    else:

        def _late_hold(*args, **kwargs):
            ok = orig_cas(*args, **kwargs)
            other = RouteHolds()
            other.record(
                owner,
                RouteHold(
                    route=live_route,
                    state="limited",
                    until=t0 + 900,
                    code="relay_limit",
                    observed_at=t0 + 14,
                ),
                store,
            )
            return ok

        monkeypatch.setattr(convs, "mutate_label_group", _late_hold)
        assert await release_choice(app, queued, host) is False
        reloaded = convs.get_conversation(queued.id)
        assert reloaded is not None
        assert reloaded.labels.get(SLOT_LABEL) == f"queued@{host}@pool-a"

    fresh = _fresh_holds()
    assert state.route_holds.get(owner, bound_route).blocks(t0 + 15)
    assert state.route_holds.get(owner, live_route).blocks(t0 + 15)
    assert fresh.get(owner, bound_route).blocks(t0 + 15)
    assert fresh.get(owner, live_route).blocks(t0 + 15)


@pytest.mark.asyncio
async def test_r2_f2_candidate_b_evidence_cannot_admit_candidate_a(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from pydantic import BaseModel

    from omnigent.server.session_choice import ChoiceRequest, SessionChoice
    from omnigent.server.session_choice_runtime import admit_create
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.routes import HarnessRoutes

    class _FakeCreateBody(BaseModel):
        parent_session_id: str | None = None
        work_type: str | None = "work"
        agent_id: str | None = None
        user_named: bool = False
        choice_reason: str | None = None
        model_override: str | None = None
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
    model_a = "cxrouter/alpha-1"
    model_b = "cxrouter/beta-1"
    ep_shared = "ep-222222222222"
    routes_map = {
        "codex": HarnessRoutes(
            default_provider="openai",
            providers={"openai": "ep-111111111111", "cxrouter": ep_shared},
            launcher=False,
            official=False,
        )
    }
    app, service, store, convs, prefs, _settings, _ = _make_recovery_env(
        f"sqlite:///{tmp_path / 'f2.db'}",
        mode="meter",
        host_routes=routes_map,
        agent=agent,
        model=model_a,
    )
    settings = SessionChoice.model_validate(
        {
            "schemaVersion": 1,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                host: {
                    "work": [
                        [{"links": [{"agent": agent, "model": model_a, "meter": "pool-a"}]}],
                        [{"links": [{"agent": agent, "model": model_b, "meter": "pool-b"}]}],
                    ]
                }
            },
        }
    )
    prefs.replace_session_choice(
        owner,
        settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        prefs.session_choice(owner)["revision"],
    )
    shared_route = json.dumps([host, agent, ep_shared])
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(
            route=shared_route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    # Candidate B matches the model-scoped claim; Candidate A does not.
    service.report_account(
        owner,
        "m-beta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 3600,
                "source": "pool-b",
                "product": "codex",
                "host_id": host,
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "window_minutes": 10080,
                        "resets_at": t0 + 86400,
                    }
                ],
            }
        ),
        now=t0 + 10,
    )
    service.report_account(
        owner,
        "grp-beta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 610,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "account_group": {
                    "members": [{"account_id": "m-beta"}],
                    "pick": "m-beta",
                    "bucket": "pool-b",
                },
            }
        ),
        now=t0 + 10,
    )
    service.report_account(
        owner,
        "grp-beta",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 610,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "route": {
                    "product": "codex",
                    "host_id": host,
                    "endpoint": ep_shared,
                    "models": ["beta-"],
                },
            }
        ),
        now=t0 + 10,
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: t0 + 15)
    monkeypatch.setattr(
        "omnigent.server.session_collab.collab_owner_for", lambda *_a, **_kw: owner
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

    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    # Named candidate A must be refused 409 without clearing the shared route hold.
    with pytest.raises(HTTPException) as exc_a:
        async with admit_create(
            app,
            _FakeCreateBody(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override=model_a,
                user_named=True,
                choice_reason="named-a",
            ),
            caller,
            owner,
        ):
            pass
    assert exc_a.value.status_code == 409
    assert state.route_holds.get(owner, shared_route).blocks(t0 + 15)
    # Tier 1 candidate A lacks matching evidence; selector must skip A and pick B.
    async with admit_create(
        app, _FakeCreateBody(parent_session_id=caller.id), caller, owner
    ) as chosen:
        assert chosen is not None
        assert chosen.choice.link is not None
        assert chosen.choice.link.model == model_b


@pytest.mark.asyncio
async def test_r2_f4_prefs_read_failure_fails_closed_while_missing_allows_clear(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from sqlalchemy.exc import SQLAlchemyError

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.route_holds import RouteHolds

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    missing_owner = "missing@example.test"
    host = "a" * 32
    agent = "codex-native"
    model = "cxrouter/gpt-5"
    target_route = json.dumps([host, agent, "cxrouter"])

    limit_rules = [
        {
            "id": "stop-period",
            "agent": agent,
            "host": host,
            "model": model,
            "reserve": {"mode": "total", "window": "7d-spark", "stopPct": 20},
        }
    ]
    app, service, store, _convs, prefs, settings, _routes = _make_recovery_env(
        f"sqlite:///{tmp_path / 'f4.db'}",
        mode="meter",
        schema_version=2,
        limit_rules=limit_rules,
        model=model,
    )
    prefs.patch_namespace(
        owner,
        "session_collab",
        {"quotaPeriodRules": [{"agent": agent, "period": "7d-spark"}]},
    )
    state = state_for(app)
    state.route_holds.record(
        owner,
        RouteHold(
            route=target_route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    service.report_account(
        owner,
        "m-period",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 3600,
                "source": "pool-a",
                "product": "codex",
                "host_id": host,
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 10.0,
                        "window_minutes": 300,
                        "resets_at": t0 + 3600,
                    },
                    {
                        "id": "7d-spark",
                        "kind": "weekly_model",
                        "models": ["spark"],
                        "percent_used": 90.0,
                        "window_minutes": 10080,
                        "resets_at": t0 + 86400,
                    },
                ],
            }
        ),
        now=t0 + 10,
    )
    service.report_account(
        owner,
        "grp-period",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 610,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "account_group": {
                    "members": [{"account_id": "m-period"}],
                    "pick": "m-period",
                    "bucket": "pool-a",
                },
            }
        ),
        now=t0 + 10,
    )
    service.report_account(
        owner,
        "grp-period",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 610,
                "source": "cx-router",
                "product": "codex",
                "host_id": host,
                "route": {"product": "codex", "host_id": host, "model_prefixes": ["cxrouter"]},
            }
        ),
        now=t0 + 10,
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

    def _fail_get(_user_id):
        raise SQLAlchemyError("db unavailable")

    monkeypatch.setattr(prefs, "get", _fail_get)

    # (a) admit_ordinary_route: choice_settings succeeds, prefs.get fails -> must fail closed.
    sess = Conversation(
        id="conv_f4",
        root_conversation_id="conv_f4",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        runner_id="runner-example",
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})},
    )
    with pytest.raises(HTTPException) as exc:
        await admit_ordinary_route(app, sess, host)
    assert exc.value.status_code == 409
    assert state.route_holds.get(owner, target_route).blocks(t0 + 15)

    # (b) Direct resolve_quota with unreadable prefs -> must fail closed.
    res_fail = service.resolve_quota(
        owner,
        "pool-a",
        target_route,
        t0 + 15,
        host_id=host,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model=model,
        route_holds=state.route_holds,
    )
    assert res_fail.hold_state == "active"
    assert state.route_holds.get(owner, target_route).blocks(t0 + 15)

    # (c) Genuinely missing preferences row (no error) still clears eligible relay_limit hold.
    monkeypatch.undo()
    assert prefs.get(missing_owner) is None
    missing_holds = RouteHolds()
    missing_holds.record(
        missing_owner,
        RouteHold(
            route=target_route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    _report_recovery_claim(
        service, missing_owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )
    res_missing = service.resolve_quota(
        missing_owner,
        "pool-a",
        target_route,
        t0 + 15,
        host_id=host,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model=model,
        route_holds=missing_holds,
    )
    assert res_missing.hold_state == "cleared"
    assert not missing_holds.get(missing_owner, target_route).blocks(t0 + 15)


def _setup_dual_route_release_env(
    tmp_path, monkeypatch: pytest.MonkeyPatch, name: str, *, hold_seconds: int = 600
):
    import json

    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL, ChoiceRequest
    from omnigent.usage.route_holds import RouteHolds
    from omnigent.usage.routes import HarnessRoutes

    t0 = 1_800_000_000.0
    owner = "owner@example.test"
    host = "a" * 32
    agent = "c" * 32
    model = "cxrouter/model"
    ep_live = "ep-222222222222"
    live_routes = {
        "codex": HarnessRoutes(
            default_provider="openai",
            providers={"openai": "ep-111111111111", "cxrouter": ep_live},
            launcher=False,
            official=False,
        )
    }
    app, service, store, convs, _prefs, settings, routes_map = _make_recovery_env(
        f"sqlite:///{tmp_path / f'{name}.db'}",
        mode="meter",
        host_routes=live_routes,
        agent=agent,
        model=model,
    )
    bound_route = json.dumps([host, agent, "cxrouter"])
    live_route = json.dumps([host, agent, ep_live])
    state = state_for(app)
    for route_key in (bound_route, live_route):
        state.route_holds.record(
            owner,
            RouteHold(
                route=route_key,
                state="limited",
                until=t0 + hold_seconds,
                code="relay_limit",
                observed_at=t0,
            ),
            store,
        )
    _report_recovery_claim(service, owner, host, observed_at=t0 + 10, model_prefixes=["cxrouter"])
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 12,
        endpoint=ep_live,
        group_id="grp-ep-live",
        member_id="m-ep-live",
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
                    "poolRoute": bound_route,
                    "work_type": "work",
                }
            ),
        },
    )

    def _fresh_holds() -> RouteHolds:
        hydrated = RouteHolds()
        hydrated.hydrate(owner, store, t0 + 15)
        return hydrated

    return (
        app,
        store,
        convs,
        queued,
        owner,
        host,
        t0,
        bound_route,
        live_route,
        state,
        _fresh_holds,
    )


@pytest.mark.asyncio
async def test_r2_f1_cancel_during_release_cas_settles_and_reverts_label(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.server.session_choice_runtime import release_choice

    (
        app,
        _store,
        convs,
        queued,
        owner,
        host,
        t0,
        bound_route,
        live_route,
        _state,
        fresh_holds,
    ) = _setup_dual_route_release_env(tmp_path, monkeypatch, "cancel_cas")
    entered_cas = threading.Event()
    allow_cas_finish = threading.Event()
    cas_settled = threading.Event()
    orig_cas = convs.mutate_label_group
    first_call = True

    def _blocking_cas(*args, **kwargs):
        nonlocal first_call
        if first_call:
            first_call = False
            entered_cas.set()
            assert allow_cas_finish.wait(5.0)
            try:
                return orig_cas(*args, **kwargs)
            finally:
                cas_settled.set()
        return orig_cas(*args, **kwargs)

    monkeypatch.setattr(convs, "mutate_label_group", _blocking_cas)
    task = asyncio.create_task(release_choice(app, queued, host))
    assert await asyncio.to_thread(entered_cas.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)
    allow_cas_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(cas_settled.wait, 5.0)

    reloaded = convs.get_conversation(queued.id)
    assert reloaded is not None
    assert reloaded.labels.get(SLOT_LABEL) == f"queued@{host}@pool-a"
    fresh = fresh_holds()
    assert fresh.get(owner, bound_route).blocks(t0 + 15)
    assert fresh.get(owner, live_route).blocks(t0 + 15)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["before_commit", "after_commit", "after_commit_newer_failure", "after_noop"]
)
async def test_r2_f1_cancel_during_admit_routes_waits_and_stays_consistent(
    tmp_path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    import threading

    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.server.session_choice_runtime import release_choice
    from omnigent.usage.route_holds import RouteHolds

    (
        app,
        store,
        convs,
        queued,
        owner,
        host,
        t0,
        bound_route,
        live_route,
        state,
        fresh_holds,
    ) = _setup_dual_route_release_env(tmp_path, monkeypatch, f"cancel_admit_{phase}")
    if phase == "after_noop":
        for route in (bound_route, live_route):
            state.route_holds.record(
                owner, RouteHold(route=route, observed_at=t0 + 14, last_success_at=t0 + 14), store
            )
    entered = threading.Event()
    allow_finish = threading.Event()
    settled = threading.Event()
    admit_calls = 0
    orig_admit = state.route_holds.admit_routes

    def _blocking_admit(*args, **kwargs):
        nonlocal admit_calls
        admit_calls += 1
        try:
            if phase != "before_commit":
                result = orig_admit(*args, **kwargs)
                entered.set()
                assert allow_finish.wait(5.0)
                return result
            entered.set()
            assert allow_finish.wait(5.0)
            return orig_admit(*args, **kwargs)
        finally:
            settled.set()

    monkeypatch.setattr(state.route_holds, "admit_routes", _blocking_admit)
    task = asyncio.create_task(release_choice(app, queued, host))
    assert await asyncio.to_thread(entered.wait, 5.0)
    task.cancel()
    await asyncio.sleep(0)
    # Must NOT roll back the label before the admit_routes worker has actually settled.
    mid = convs.get_conversation(queued.id)
    assert mid is not None
    assert (mid.labels.get(SLOT_LABEL) or "").startswith("releasing@")
    if phase == "after_commit_newer_failure":
        RouteHolds().record(
            owner,
            RouteHold(
                route=live_route,
                state="stopped",
                code="newer_stop",
                observed_at=t0 + 20,
            ),
            store,
        )

    allow_finish.set()
    if phase in ("before_commit", "after_noop"):
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task is True
    assert await asyncio.to_thread(settled.wait, 5.0)
    assert admit_calls == 1

    reloaded = convs.get_conversation(queued.id)
    assert reloaded is not None
    fresh = fresh_holds()
    if phase == "before_commit":
        assert reloaded.labels.get(SLOT_LABEL) == f"queued@{host}@pool-a"
        assert fresh.get(owner, bound_route).blocks(t0 + 15)
        assert fresh.get(owner, live_route).blocks(t0 + 15)
    elif phase == "after_noop":
        assert reloaded.labels.get(SLOT_LABEL) == f"queued@{host}@pool-a"
        for route in (bound_route, live_route):
            assert fresh.get(owner, route).last_success_at == t0 + 14
    elif phase == "after_commit":
        assert (reloaded.labels.get(SLOT_LABEL) or "").startswith("releasing@")
        assert not fresh.get(owner, bound_route).blocks(t0 + 15)
        assert not fresh.get(owner, live_route).blocks(t0 + 15)
    else:
        assert (reloaded.labels.get(SLOT_LABEL) or "").startswith("releasing@")
        assert not fresh.get(owner, bound_route).blocks(t0 + 15)
        newer = fresh.get(owner, live_route)
        assert newer is not None
        assert newer.state == "stopped"
        assert newer.code == "newer_stop"
        assert newer.blocks(t0 + 25)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["shared_endpoint", "unknown_outer", "unknown_endpoint"])
async def test_runner_recovery_does_not_clear_peer_shared_route_holds(
    tmp_path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """A model turn on a shared endpoint or outer route leaves peer relay limits intact."""
    import json

    from omnigent.server.session_choice import CHOICE_LABEL
    from omnigent.server.session_choice_runtime import record_provider_recovery
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL, endpoint_id

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    if scope == "shared_endpoint":
        launch_ep = endpoint_id(_LAUNCH_ZONE)
        assert launch_ep
        hello_routes = _decode_codex_host_hello(
            {
                "openai_base_url": _USER_ZONE,
                "model_providers": {"route-a": {"base_url": _LAUNCH_ZONE}},
            }
        )
        tiers = [
            [{"links": [{"agent": agent, "model": "route-a/model-one"}]}],
            [{"links": [{"agent": agent, "model": "route-a/model-two"}]}],
        ]
        route_pools = {"route-a": "pool-a"}
        session_model, session_pool = "route-a/model-one", "pool-a"
        hold_model = "route-a/model-one"
    else:
        launch_ep = "ep-222222222222"
        hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
        tiers = [
            [{"links": [{"agent": agent, "model": "cxrouter/model-one"}]}],
            [{"links": [{"agent": agent, "model": "cxrouter/model-two"}]}],
        ]
        route_pools = {"cxrouter": "pool-d"}
        session_model, session_pool = "cxrouter/model-one", "pool-d"
        hold_model = "cxrouter/model-one"
    app, _service, store, _convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            f"sqlite:///{tmp_path / f'recovery-peer-{scope}.db'}",
            monkeypatch,
            host_routes=hello_routes,
            tiers=tiers,
            now_ref=now_ref,
            route_pools=route_pools,
        )
    )
    hold_route = provider_route(
        host,
        agent,
        hold_model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    if scope == "unknown_endpoint":
        hold_route = json.dumps([host, agent, launch_ep])
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(
            route=hold_route,
            state="limited",
            until=t0 + 3600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    session = Conversation(
        id=f"conv-runner-{scope}",
        root_conversation_id=f"conv-runner-{scope}",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=session_model,
        runner_id="runner-example",
        labels={
            LAUNCHED_ENDPOINT_LABEL: json.dumps(["runner-example", launch_ep]),
            CHOICE_LABEL: json.dumps({"pool": session_pool, "model": session_model}),
        },
    )
    receipt = {"from_runner": True, "response_id": f"turn-{scope}", "input_generation": 1}
    await record_provider_recovery(app, session, started=True, **receipt)
    now_ref[0] = t0 + 40
    await record_provider_recovery(app, session, **receipt)
    if scope == "unknown_endpoint":
        from omnigent.server.session_choice_runtime import admit_launched_endpoint

        peer = Conversation(
            id="peer",
            root_conversation_id="peer",
            created_at=0,
            updated_at=0,
            agent_id=agent,
            host_id=host,
            model_override="cxrouter/model-two",
            labels={},
        )
        with pytest.raises(HTTPException) as blocked:
            await admit_launched_endpoint(app, peer, launch_ep)
        assert blocked.value.status_code == 409
    reloaded = _fresh_holds(owner, store, now_ref[0]).get(owner, hold_route)
    assert reloaded is not None
    assert reloaded.blocks(now_ref[0])
    assert reloaded.state == "limited" and reloaded.code == "relay_limit"
    assert reloaded.observed_at == t0


@pytest.mark.asyncio
@pytest.mark.parametrize("expire_at", ["persist", "lock"])
async def test_create_rechecks_expired_recovery_before_commit(tmp_path, monkeypatch, expire_at):
    from omnigent.server.session_choice_runtime import admit_create

    owner, host, agent = "owner@example.test", "a" * 32, "codex-native"
    t0 = 1_800_000_000.0
    now_ref = [t0 + 30]
    hello_routes = _decode_codex_host_hello({"openai_base_url": _USER_ZONE})
    tiers = [[{"links": [{"agent": agent, "model": "route-a/example-model"}]}]]
    app, service, store, convs, _prefs, settings, routes_map, _batches = (
        _make_four_prefix_dispatch_env(
            f"sqlite:///{tmp_path / 'commit-expiry.db'}",
            monkeypatch,
            host_routes=hello_routes,
            tiers=tiers,
            now_ref=now_ref,
        )
    )
    route_a = provider_route(
        host,
        agent,
        "route-a/example-model",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes_map,
    )
    holds = state_for(app).route_holds
    assert holds.record(
        owner,
        RouteHold(
            route=route_a,
            state="limited",
            until=t0 + 3600,
            code="relay_limit",
            observed_at=t0,
        ),
        store,
    )
    _report_recovery_claim(
        service,
        owner,
        host,
        observed_at=t0 + 20,
        model_prefixes=["route-a"],
        group_id="grp-a",
        member_id="m-a",
        pool="pool-a",
    )
    if expire_at == "lock":
        original = holds.admit_routes

        def delayed_admission(*args, **kwargs):
            now_ref[0] = t0 + 621
            return original(*args, **kwargs)

        monkeypatch.setattr(holds, "admit_routes", delayed_admission)
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    with pytest.raises(HTTPException) as exc:
        async with admit_create(
            app,
            _dispatch_create_body(
                parent_session_id=caller.id,
                agent_id=agent,
                model_override="route-a/example-model",
                choice_reason="probe",
            ),
            caller,
            owner,
        ) as chosen:
            assert chosen is not None
            if expire_at == "persist":
                now_ref[0] = t0 + 621
    assert now_ref[0] == t0 + 621
    assert exc.value.status_code == 409
    reloaded = _fresh_holds(owner, store, now_ref[0]).get(owner, route_a)
    assert reloaded is not None
    assert reloaded.blocks(now_ref[0])
    assert reloaded.state == "limited" and reloaded.code == "relay_limit"
    assert reloaded.observed_at == t0


@pytest.mark.asyncio
async def test_release_rechecks_expired_recovery_after_reservation(tmp_path, monkeypatch):
    from omnigent.server.session_choice import SLOT_LABEL
    from omnigent.server.session_choice_runtime import release_choice

    app, store, convs, queued, owner, host, t0, bound, live, *_ = _setup_dual_route_release_env(
        tmp_path, monkeypatch, "expired", hold_seconds=3600
    )
    original = convs.mutate_label_group
    now = [t0 + 15]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now[0])

    def expire_after_reservation(*args, **kwargs):
        result = original(*args, **kwargs)
        now[0] = t0 + 621
        return result

    monkeypatch.setattr(convs, "mutate_label_group", expire_after_reservation)
    assert not await release_choice(app, queued, host)
    assert now[0] == t0 + 621
    assert convs.get_conversation(queued.id).labels[SLOT_LABEL] == queued.labels[SLOT_LABEL]
    holds = _fresh_holds(owner, store, now[0])
    for route in (bound, live):
        assert holds.get(owner, route).blocks(now[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new", "resume"])
@pytest.mark.parametrize("available", [False, True])
async def test_nested_relay_pick_after_restart(tmp_path, monkeypatch, entry, available) -> None:
    from datetime import UTC, datetime

    from omnigent.server.session_choice_runtime import admit_create, record_quota_exhaustion
    from omnigent.usage.contract import UsageReportV2

    host, owner, agent, model = "a" * 32, "owner@example.test", "codex-native", "cxrouter/model"
    t = 1800000000
    now = [t]
    app, service, store, convs, _, settings, routes, _ = _make_four_prefix_dispatch_env(
        f"sqlite:///{tmp_path / 'nested.db'}",
        monkeypatch,
        host_routes=_decode_codex_host_hello({"openai_base_url": _USER_ZONE}),
        tiers=[[{"links": [{"agent": agent, "model": model}]}]],
        now_ref=now,
        route_pools={"cxrouter": "pool-a"},
    )
    session = Conversation(
        id="old",
        root_conversation_id="old",
        created_at=0,
        updated_at=0,
        agent_id=agent,
        host_id=host,
        model_override=model,
        labels={},
    )
    route = provider_route(
        host,
        agent,
        model,
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes=routes,
    )
    until = t + 4 * 86400
    await record_quota_exhaustion(
        app,
        session,
        "[router-refused:all_closed clears_at="
        + datetime.fromtimestamp(until, UTC).isoformat()
        + "]",
        actor=None,
        from_runner=True,
        response_id="r1",
    )
    existing = _fresh_holds(owner, store, t + 1).get(owner, route)
    assert existing and existing.code == "relay_limit" and existing.until == until
    app.state.session_choice_states = {}
    now[0] = t + 25

    def report(name, **data):
        service.report_account(
            owner,
            name,
            UsageReportV2.model_validate(
                dict(
                    schema_version=2,
                    observed_at=t + 20,
                    fresh_until=t + 620,
                    source="cx-router",
                    product="codex",
                    host_id=host,
                    **data,
                )
            ),
            now=t + 20,
        )

    for name in ["first", "leaf", "other"]:
        report(
            name,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 25,
                    "window_minutes": 10080,
                    "resets_at": until,
                }
            ],
        )
    report(
        "second",
        account_group={
            "members": [
                {"account_id": "leaf", "available": available},
                {"account_id": "other", "available": False},
            ],
            "pick": "leaf",
            "bucket": "inner",
        },
    )
    report(
        "outer",
        account_group={
            "members": [
                {"account_id": "first", "available": False, "available_at": until},
                {"account_id": "second", "available": available},
            ],
            "pick": "second",
            "bucket": "pool-a",
            "host_picks": {host: "second"},
            "hosts": [host],
        },
    )
    report("outer", route={"product": "codex", "host_id": host, "model_prefixes": ["cxrouter"]})
    caller = convs.create_conversation(host_id=host, workspace="/opt/work/project")
    try:
        if entry == "resume":
            await admit_ordinary_route(app, session, host)
        else:
            async with admit_create(
                app,
                _dispatch_create_body(
                    parent_session_id=caller.id,
                    agent_id=agent,
                    model_override=model,
                    choice_reason="test",
                ),
                caller,
                owner,
            ) as chosen:
                assert chosen is not None
        admitted = True
    except HTTPException as err:
        assert err.status_code == 409
        admitted = False
    assert admitted == available
    hold = _fresh_holds(owner, store, now[0]).get(owner, route)
    assert bool(hold and hold.blocks(now[0])) != available
