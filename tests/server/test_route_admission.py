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
        lambda app, session: RunningIdentity(session.id, agent, host, None),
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
    await registry.admit_launch(connection, winner, retry_same_launch=True)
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
        lambda app, session: RunningIdentity(session.id, agent, host, None),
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
