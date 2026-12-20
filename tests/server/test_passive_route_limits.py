"""Route hold behavior through the provider failure boundary."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    "wrapper", ["", "unexpected status 503 Service Unavailable: ", "API Error: 503 "]
)
def test_relay_reset_requires_an_anchored_marker(wrapper: str) -> None:
    from omnigent.server.session_choice_external import relay_reset_at

    observed = datetime(2026, 1, 1, tzinfo=UTC)
    until = observed + timedelta(minutes=10)
    marker = f"[x-refused:nothing_admits clears_at={until.isoformat()}]"
    quoted = f"Quoted provider response: {marker}"
    too_far = observed.replace(year=2028).isoformat()

    def failure(message: str) -> str:
        if not wrapper:
            return message
        return wrapper + json.dumps({"error": {"message": message}})

    assert relay_reset_at(failure(marker), observed.timestamp()) == until.timestamp()
    assert relay_reset_at(failure(quoted), observed.timestamp()) is None
    for invalid in ("-", too_far):
        invalid_marker = f"[x-refused:nothing_admits clears_at={invalid}]"
        assert relay_reset_at(failure(invalid_marker), observed.timestamp()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [None, 1])
@pytest.mark.parametrize("reports_routes", [False, True])
async def test_ordinary_session_failure_and_recovery_are_scoped_to_its_route(
    db_uri, monkeypatch: pytest.MonkeyPatch, generation: int | None, reports_routes: bool
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.session_choice import RunningIdentity, provider_route
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
        state_for,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL, HarnessRoutes

    runner_id = "example-runner"
    endpoint = "ep-0123456789ab"
    reports = {"codex": HarnessRoutes(providers={"default": endpoint})} if reports_routes else {}
    session = Conversation(
        id="conv_example",
        root_conversation_id="conv_example",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        runner_id=runner_id,
        labels={LAUNCHED_ENDPOINT_LABEL: json.dumps([runner_id, endpoint])},
    )
    owner = RESERVED_USER_LOCAL
    store = UsageSnapshotStore(db_uri)
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(),
            child_cap_locks=ChildCapLocks(),
            host_registry=SimpleNamespace(
                get=lambda host: SimpleNamespace(
                    owner=owner, hello=SimpleNamespace(routes=reports)
                )
            ),
        )
    )
    identity = RunningIdentity(session.id, "codex", "example-host", None, product="codex")
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda app, session, **_kwargs: identity,
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    route = provider_route("example-host", "codex", None, product="codex", host_routes=reports)
    other = provider_route("other-host", "codex", None)
    first = {"from_runner": True, "response_id": "first", "input_generation": generation}
    native = {"allow_unversioned": generation is None}
    await record_provider_recovery(app, session, started=True, **first, **native)
    await record_quota_exhaustion(
        app, session, "Error: quota reached, resets in 2h", actor=None, **first
    )
    state = state_for(app)
    hold = state.route_holds.get(owner, route)
    assert hold is not None
    assert hold.until == hold.observed_at + 7200

    app.state.session_choice_states.clear()
    restarted = state_for(app)
    restarted.route_holds.hydrate(owner, store, hold.observed_at + 1)
    assert restarted.route_holds.get(owner, route) == hold
    readings = restarted.quota_readings(owner, {}, hold.observed_at + 1)
    assert readings.for_routes((route,), "shared")["shared"].state == "stopped"
    assert "shared" not in readings.for_routes((other,), "shared")

    later = {
        "from_runner": True,
        "response_id": "later",
        "input_generation": None if generation is None else generation + 1,
    }
    await record_provider_recovery(app, session, started=True, **later, **native)
    await record_provider_recovery(app, session, **later, **native)
    recovered = restarted.route_holds.get(owner, route)
    assert recovered is not None and recovered.last_success_at is not None
    assert recovered.status(recovered.last_success_at) == "usable"


def test_retention_keeps_hold_while_bound_session_is_present_without_host_report(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities import Conversation
    from omnigent.entities.pagination import PagedList
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.session_choice import state_for
    from omnigent.server.session_choice_runtime import _hydrate_route_holds
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.route_holds import RouteHold
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

    owner = RESERVED_USER_LOCAL
    host = "example-host"
    agent = "codex"
    endpoint = "ep-absent123456"
    route = json.dumps([host, agent, endpoint])
    now = datetime(2026, 1, 20, tzinfo=UTC).timestamp()
    store = UsageSnapshotStore(db_uri)
    archived = [False]
    multi_page = [False]

    def list_conversations(**kwargs):
        if archived[0] or kwargs.get("include_archived"):
            return PagedList(data=[], last_id=None, has_more=False)
        conv = Conversation(
            id="conv_bound",
            root_conversation_id="conv_bound",
            created_at=0,
            updated_at=0,
            agent_id=agent,
            host_id=host,
            runner_id="runner-1",
            labels={LAUNCHED_ENDPOINT_LABEL: json.dumps(["runner-1", endpoint])},
        )
        if multi_page[0]:
            if kwargs.get("after") is None:
                filler = Conversation(
                    id="conv_page1",
                    root_conversation_id="conv_page1",
                    created_at=0,
                    updated_at=0,
                    agent_id=agent,
                    host_id=host,
                )
                return PagedList(data=[filler], last_id=filler.id, has_more=True)
            assert kwargs.get("after") == "conv_page1"
        return PagedList(data=[conv], last_id=conv.id, has_more=False)

    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(list_conversations=list_conversations),
            permission_store=None,
            host_registry=SimpleNamespace(get=lambda _host: None),
        )
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    old_hold = RouteHold(
        route=route,
        state="stopped",
        code="billing_disabled",
        observed_at=now - 31 * 86400,
    )
    assert state_for(app).route_holds.record(owner, old_hold, store)

    _hydrate_route_holds(app, state_for(app), owner, now, prune=True)
    assert state_for(app).route_holds.get(owner, route) == old_hold
    assert old_hold.storage_key() in store.read(owner)

    multi_page[0] = True
    state_for(app).route_holds._next_sweep.clear()
    _hydrate_route_holds(app, state_for(app), owner, now + 0.5, prune=True)
    assert state_for(app).route_holds.get(owner, route) == old_hold
    assert old_hold.storage_key() in store.read(owner)
    multi_page[0] = False

    archived[0] = True
    state_for(app).route_holds._next_sweep.clear()
    _hydrate_route_holds(app, state_for(app), owner, now + 1, prune=True)
    assert state_for(app).route_holds.get(owner, route) is None
    assert old_hold.storage_key() not in store.read(owner)

    # A fresh replacement written after expiry preview must survive the next prune.
    fresh_hold = RouteHold(
        route=route,
        state="limited",
        observed_at=now + 10,
        until=now + 3600,
    )
    store.write(owner, old_hold.storage_key(), old_hold.model_dump())
    holds_a = state_for(app).route_holds
    holds_a.hydrate(owner, store, now + 10, prune=False)
    store.write(owner, fresh_hold.storage_key(), fresh_hold.model_dump())
    holds_a.hydrate(owner, store, now + 10, prune=True, visible=lambda _r: False)
    assert store.read(owner)[fresh_hold.storage_key()] == fresh_hold.model_dump()


@pytest.mark.asyncio
async def test_old_host_routed_model_with_new_runner_shares_legacy_route(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.session_choice import (
        RunningIdentity,
        SessionChoice,
        provider_route,
        state_for,
    )
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

    owner = RESERVED_USER_LOCAL
    runner_id = "runner-new"
    session = Conversation(
        id="conv_routed",
        root_conversation_id="conv_routed",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        runner_id=runner_id,
        labels={LAUNCHED_ENDPOINT_LABEL: json.dumps([runner_id, "ep-0123456789ab"])},
    )
    store = UsageSnapshotStore(db_uri)
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(),
            child_cap_locks=ChildCapLocks(),
            host_registry=SimpleNamespace(
                get=lambda host: SimpleNamespace(owner=owner, hello=SimpleNamespace(routes={}))
            ),
        )
    )
    settings = SessionChoice.model_validate({"codexRoutePools": {"cxrouter": "krill"}})
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings", lambda _app, _owner: settings
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *a: {}
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, _sess, **_kwargs: RunningIdentity(
            session.id, "codex", "example-host", "cxrouter/gpt-5", product="codex"
        ),
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)

    legacy_route = provider_route(
        "example-host",
        "codex",
        "cxrouter/gpt-5",
        route_pools=settings.codex_route_pools,
        product="codex",
        host_routes={},
    )
    assert json.loads(legacy_route) == ["example-host", "codex", "krill"]
    receipt = {"from_runner": True, "response_id": "turn-1", "input_generation": 1}
    await record_provider_recovery(app, session, started=True, **receipt)
    await record_quota_exhaustion(
        app, session, "Error: quota reached, resets in 1h", actor=None, **receipt
    )
    hold = state_for(app).route_holds.get(owner, legacy_route)
    assert hold is not None
    readings = state_for(app).quota_readings(owner, {}, hold.observed_at + 1)
    assert readings.for_routes((legacy_route,), "krill")["krill"].state == "stopped"


def test_route_hold_retention_and_owner_scope(db_uri) -> None:
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    store = UsageSnapshotStore(db_uri)
    now = datetime(2026, 1, 20, tzinfo=UTC).timestamp()
    route = '["example-host","ag","launcher"]'
    old_route = '["previous-host","ag","launcher"]'
    recent = RouteHold(route=route, state="limited", until=now + 60, observed_at=now)
    expired = RouteHold(
        route=old_route, state="limited", until=now - 8 * 86400, observed_at=now - 9 * 86400
    )
    first = RouteHolds()
    assert first.record("owner", recent, store)
    assert first.record("owner", expired, store)

    restarted = RouteHolds()
    restarted.hydrate("other-owner", store, now)
    assert restarted.get("other-owner", route) is None
    restarted.hydrate("owner", store, now)
    assert restarted.get("owner", route) == recent
    assert restarted.get("owner", old_route) is None
    assert expired.storage_key() not in store.read("owner")
    assert recent.status(now + 61) == "unknown"
    restarted.hydrate("owner", store, now + 8 * 86400)
    assert restarted.get("owner", route) is None
    assert recent.storage_key() not in store.read("owner")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_text",
    [
        "Individual quota reached. Resets in 2h",
        "⚠ Third-party quota reached. Resets in 2h",
    ],
)
async def test_overlapping_success_keeps_late_older_failure_from_restoring_hold(
    db_uri, monkeypatch: pytest.MonkeyPatch, failure_text: str
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.session_choice import RunningIdentity, provider_route, state_for
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

    now = [1_800_000_000.0]
    owner = RESERVED_USER_LOCAL
    host, agent = "example-host", "example-agent"
    store = UsageSnapshotStore(db_uri)
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(),
            child_cap_locks=ChildCapLocks(),
        )
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.time", SimpleNamespace(time=lambda: now[0])
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda app, session, **_kwargs: RunningIdentity(session.id, agent, host, None),
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    sessions = [
        Conversation(id=sid, root_conversation_id=sid, created_at=0, updated_at=0, agent_id=agent)
        for sid in ("conv_first", "conv_stale", "conv_latest")
    ]
    receipts = [
        {"from_runner": True, "response_id": session.id, "input_generation": 1}
        for session in sessions
    ]
    for session, receipt in zip(sessions, receipts, strict=True):
        await record_provider_recovery(app, session, started=True, **receipt)
        now[0] += 1
    for index in (0, 2):
        await record_provider_recovery(app, sessions[index], **receipts[index])
        now[0] += 1
    await record_quota_exhaustion(app, sessions[1], failure_text, actor=None, **receipts[1])
    healthy = state_for(app).route_holds.get(owner, provider_route(host, agent, None))
    assert healthy is not None and healthy.status(now[0]) == "usable"
    assert healthy.last_success_at == now[0] - 3


@pytest.mark.asyncio
async def test_owner_events_quota_isolates_routes_and_persists_across_restart(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.json_labels import encode_json_labels
    from omnigent.server.session_choice import CHOICE_LABEL, RunningIdentity, SessionChoice
    from omnigent.server.session_choice_runtime import (
        _hydrate_route_holds,
        record_quota_exhaustion,
        state_for,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

    owner = RESERVED_USER_LOCAL
    now = 2_000_000.0
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings",
        lambda _app, _owner: SessionChoice(),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *a: {}
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)

    route_a = json.dumps(["host-a", "codex", "pool-0"])
    route_b = json.dumps(["host-b", "codex", "pool-0"])
    routes = {
        "codex": SimpleNamespace(
            providers={"primary": "pool-0"},
            default_provider="primary",
            launcher=False,
            official=False,
        )
    }

    def make_app(store: UsageSnapshotStore) -> SimpleNamespace:
        return SimpleNamespace(
            state=SimpleNamespace(
                agent_quota_service=SimpleNamespace(snapshot_store=store),
                conversation_store=SimpleNamespace(),
                child_cap_locks=ChildCapLocks(),
                host_registry=SimpleNamespace(
                    get=lambda host: (
                        SimpleNamespace(owner=owner, hello=SimpleNamespace(routes=routes))
                        if host in {"host-a", "host-b"}
                        else None
                    )
                ),
            )
        )

    store = UsageSnapshotStore(db_uri)
    app = make_app(store)
    session_a = Conversation(
        id="conv_route_a",
        root_conversation_id="conv_route_a",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        host_id="host-a",
        labels=encode_json_labels(
            CHOICE_LABEL,
            {"pool": "pool-0", "poolRoute": route_a},
            metadata={"pool": "pool-0"},
        ),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, sess, **_kwargs: RunningIdentity(
            sess.id, "codex", sess.host_id, None, product="codex"
        ),
    )

    await record_quota_exhaustion(
        app,
        session_a,
        "Individual quota reached. Resets in 2h",
        actor=owner,
        from_runner=False,
        response_id=None,
    )

    state = state_for(app)
    assert state.exhausted == {}
    hold_a = state.route_holds.get(owner, route_a)
    assert hold_a is not None
    assert hold_a.state == "limited"
    assert hold_a.until == now + 7200
    assert state.route_holds.get(owner, route_b) is None

    restarted_app = make_app(UsageSnapshotStore(db_uri))
    restarted_state = state_for(restarted_app)
    _hydrate_route_holds(restarted_app, restarted_state, owner, now)
    persisted_a = restarted_state.route_holds.get(owner, route_a)
    assert persisted_a is not None
    assert persisted_a.blocks(now)
    assert persisted_a.until == now + 7200
    assert restarted_state.route_holds.get(owner, route_b) is None


@pytest.mark.asyncio
async def test_owner_event_applies_with_active_attempt_and_keeps_bound_endpoint(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.session_choice import (
        CHOICE_LABEL,
        RunningIdentity,
        SessionChoice,
        state_for,
    )
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

    owner = RESERVED_USER_LOCAL
    now = 2_100_000.0
    host = "host-a"
    route_a = json.dumps([host, "codex", "ep-aaaaaaaaaaaa"])
    route_b = json.dumps([host, "codex", "ep-bbbbbbbbbbbb"])
    routes_b = {
        "codex": SimpleNamespace(
            providers={"primary": "ep-bbbbbbbbbbbb"},
            default_provider="primary",
            launcher=False,
            official=False,
        )
    }
    store = UsageSnapshotStore(db_uri)
    app = SimpleNamespace(
        state=SimpleNamespace(
            agent_quota_service=SimpleNamespace(snapshot_store=store),
            conversation_store=SimpleNamespace(),
            child_cap_locks=ChildCapLocks(),
            host_registry=SimpleNamespace(
                get=lambda h: (
                    SimpleNamespace(owner=owner, hello=SimpleNamespace(routes=routes_b))
                    if h == host
                    else None
                )
            ),
        )
    )
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings",
        lambda _app, _owner: SessionChoice(),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *a: {}
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, sess, **_kwargs: RunningIdentity(
            sess.id, "codex", sess.host_id, None, product="codex"
        ),
    )
    session = Conversation(
        id="conv_bound_ep_a",
        root_conversation_id="conv_bound_ep_a",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        host_id=host,
        labels={CHOICE_LABEL: json.dumps({"pool": "pool-0", "poolRoute": route_a})},
    )

    await record_provider_recovery(
        app, session, from_runner=True, response_id="turn-1", input_generation=1, started=True
    )
    await record_quota_exhaustion(
        app,
        session,
        "Individual quota reached. Resets in 2h",
        actor=owner,
        from_runner=False,
        response_id=None,
    )

    state = state_for(app)
    assert state.route_holds.get(owner, route_a) is not None
    assert state.route_holds.get(owner, route_b) is None


@pytest.mark.asyncio
async def test_generation_matched_router_refusal_and_replica_billing_recovery(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.session_choice import (
        CHOICE_LABEL,
        RunningIdentity,
        SessionChoice,
        state_for,
    )
    from omnigent.server.session_choice_runtime import (
        _hydrate_route_holds,
        record_provider_recovery,
        record_quota_exhaustion,
    )
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.contract import PoolAdmissionObservation

    owner = RESERVED_USER_LOCAL
    now = [2_200_000.0]
    host = "host-a"
    pool_name = "claude-gpt"
    route = json.dumps([host, "codex", pool_name])
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now[0])
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.choice_settings",
        lambda _app, _owner: SessionChoice(),
    )
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.read_provider_groups", lambda *a: {}
    )
    monkeypatch.setattr("omnigent.server.session_collab.collab_owner_for", lambda *args: owner)
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.session_identity",
        lambda _app, sess, **_kwargs: RunningIdentity(
            sess.id, "codex", sess.host_id, None, product="codex"
        ),
    )

    def make_app(store: UsageSnapshotStore) -> SimpleNamespace:
        return SimpleNamespace(
            state=SimpleNamespace(
                agent_quota_service=SimpleNamespace(snapshot_store=store),
                conversation_store=SimpleNamespace(),
                child_cap_locks=ChildCapLocks(),
                host_registry=SimpleNamespace(get=lambda _h: None),
            )
        )

    store_a = UsageSnapshotStore(db_uri)
    store_b = UsageSnapshotStore(db_uri)
    app_a = make_app(store_a)
    app_b = make_app(store_b)
    sess_a = Conversation(
        id="conv_a",
        root_conversation_id="conv_a",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        host_id=host,
        labels={CHOICE_LABEL: json.dumps({"pool": pool_name, "poolRoute": route})},
    )
    sess_b = Conversation(
        id="conv_b",
        root_conversation_id="conv_b",
        created_at=0,
        updated_at=0,
        agent_id="codex",
        host_id=host,
        labels={CHOICE_LABEL: json.dumps({"pool": pool_name, "poolRoute": route})},
    )

    await record_provider_recovery(
        app_a, sess_a, from_runner=True, response_id="turn-ref", input_generation=1, started=True
    )
    clears_iso = datetime.fromtimestamp(now[0] + 600, UTC).isoformat()
    await record_quota_exhaustion(
        app_a,
        sess_a,
        json.dumps(
            {
                "error": {
                    "refusal": {
                        "pool": pool_name,
                        "reason": "quota_exhausted",
                        "clears_at": clears_iso,
                    }
                }
            }
        ),
        actor=owner,
        from_runner=True,
        response_id="turn-ref",
        input_generation=1,
    )
    state_a = state_for(app_a)
    assert state_a.route_holds.get(owner, route) is None
    assert (owner, host, pool_name, "exhausted") in state_a.router_refusals
    state_a.observe_pool_admission(
        owner,
        (
            PoolAdmissionObservation(
                pool=pool_name,
                host=host,
                admission="ready",
                observedAt=datetime.fromtimestamp(now[0] + 1, UTC).isoformat(),
                validUntil=datetime.fromtimestamp(now[0] + 120, UTC).isoformat(),
                retryAt=None,
            ),
        ),
        now[0] + 1,
    )
    assert (owner, host, pool_name, "exhausted") not in state_a.router_refusals

    await record_provider_recovery(
        app_a, sess_a, from_runner=True, response_id="turn-bill", input_generation=2, started=True
    )
    await record_quota_exhaustion(
        app_a,
        sess_a,
        "402 balance billing is disabled",
        actor=owner,
        from_runner=True,
        response_id="turn-bill",
        input_generation=2,
    )
    assert state_a.route_holds.get(owner, route).status(now[0]) == "stopped"
    stopped_view = state_a.quota_readings(owner, {}, now[0], {}, routes=(route,))[pool_name]
    assert stopped_view.state == "stopped"

    now[0] += 10
    await record_provider_recovery(
        app_b, sess_b, from_runner=True, response_id="turn-ok", input_generation=1, started=True
    )
    now[0] += 1
    await record_provider_recovery(
        app_b, sess_b, from_runner=True, response_id="turn-ok", input_generation=1
    )

    _hydrate_route_holds(app_a, state_a, owner, now[0], prune=False)
    assert state_a.refusals == {}
    assert pool_name not in state_a.quota_readings(owner, {}, now[0], {}, routes=(route,))

    # Retention pruning a durable hold must also drop any local refusal projection.
    await record_provider_recovery(
        app_a,
        sess_a,
        from_runner=True,
        response_id="turn-bill-2",
        input_generation=3,
        started=True,
    )
    await record_quota_exhaustion(
        app_a,
        sess_a,
        "402 balance billing is disabled",
        actor=owner,
        from_runner=True,
        response_id="turn-bill-2",
        input_generation=3,
    )
    assert (owner, pool_name, route) in state_a.refusals
    store_a.delete(owner, state_a.route_holds.get(owner, route).storage_key())
    _hydrate_route_holds(app_a, state_a, owner, now[0], prune=False)
    assert state_a.refusals == {}
    assert pool_name not in state_a.quota_readings(owner, {}, now[0], {}, routes=(route,))

    # A route-only anchored relay reset without a router pool stays a durable RouteHold.
    clears_relay = datetime.fromtimestamp(now[0] + 900, UTC).isoformat()
    await record_provider_recovery(
        app_a, sess_a, from_runner=True, response_id="turn-relay", input_generation=4, started=True
    )
    await record_quota_exhaustion(
        app_a,
        sess_a,
        json.dumps(
            {
                "error": {
                    "code": "quota_exhausted",
                    "message": f"[x-refused:nothing_admits clears_at={clears_relay}]",
                }
            }
        ),
        actor=owner,
        from_runner=True,
        response_id="turn-relay",
        input_generation=4,
    )
    assert (owner, host, pool_name, "exhausted") not in state_a.router_refusals
    relay_hold = state_a.route_holds.get(owner, route)
    assert relay_hold is not None
    assert relay_hold.until == now[0] + 900


def test_retention_preserves_hold_when_probe_after_was_reserved(db_uri) -> None:
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    now = 2_300_000.0
    owner = "owner@example.test"
    route = '["host-a","codex","ep-probe"]'
    store = UsageSnapshotStore(db_uri)
    expired = RouteHold(
        route=route,
        state="limited",
        observed_at=now - 40 * 86400,
        probe_after=now - 10,
    )
    assert store.write(owner, expired.storage_key(), expired.model_dump()) is None
    holds = RouteHolds()
    holds.hydrate(owner, store, now, prune=False)
    # Another replica claims a probe between expiry observation and prune deletion.
    claimed = expired.model_copy(update={"probe_after": now + 600})
    store.write(owner, claimed.storage_key(), claimed.model_dump())
    holds.hydrate(owner, store, now, prune=True, visible=lambda _r: False)
    assert store.read(owner)[claimed.storage_key()]["probe_after"] == now + 600


def test_hydrate_route_holds_without_snapshot_store_keeps_local_refusals() -> None:
    from types import SimpleNamespace

    from omnigent.server.session_choice import ProviderRefusal, state_for
    from omnigent.server.session_choice_runtime import _hydrate_route_holds

    app = SimpleNamespace(state=SimpleNamespace())
    state = state_for(app)
    key = ("owner", "other-pool", '["host","agent","route"]')
    state.refusals[key] = ProviderRefusal("billing_disabled", 100.0, None, "sess", "resp")

    _hydrate_route_holds(app, state, "owner", 101.0)

    assert key in state.refusals
