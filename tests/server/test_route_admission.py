"""Verify ordinary host-launch admission consults the same persisted route holds."""

from __future__ import annotations

import asyncio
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
