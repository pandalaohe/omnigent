"""Selection at the real create boundary and the durable startup hold."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.host_load_queue import HostLoadQueue, held_host, start_allowed
from omnigent.server.routes.session_choice import create_session_choice_router
from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL, ChoiceState, holds_slot
from omnigent.server.session_choice_runtime import choice_record
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent

HOST = "1" * 32
HEADERS = {"X-Omnigent-Create-Origin": "agent", "X-Omnigent-Session-Choice": "1"}
CHOICE_URL = "/v1/me/session-choice"


@pytest.fixture
async def choice_env(client, app, db_uri, monkeypatch):
    agents = [await create_test_agent(client, name=f"choice-{index}") for index in range(2)]
    store = app.state.conversation_store
    parent = store.create_conversation(
        agent_id=agents[0]["id"], host_id=HOST, workspace="/opt/work/project"
    )
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = prefs
    app.state.host_store = HostStore(db_uri)
    app.state.host_store.upsert_on_connect(HOST, "sample-host", RESERVED_USER_LOCAL)
    app.state.agent_quota_service.preferences = prefs
    from omnigent.server.routes import sessions

    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=None))
    links = [
        {"agent": agent["id"], "model": "test-model", "effort": "high", "meter": f"pool-{index}"}
        for index, agent in enumerate(agents)
    ]
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {"id": f"p{index}", "name": f"Choice {index}", "links": [link]}
            for index, link in enumerate(links)
        ],
        "hosts": {
            HOST: {
                "work": [
                    [{"preset": "p0", "links": [links[0]], "weight": 1}],
                    [{"preset": "p1", "links": [links[1]], "weight": 1}],
                ]
            }
        },
        "limits": {"pool-0": {"maxRunning": 1}},
    }
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL, settings, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    )
    return SimpleNamespace(
        app=app,
        client=client,
        store=store,
        prefs=prefs,
        parent=parent,
        agents=agents,
        settings=settings,
    )


async def create(env, **changes):
    return await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={"parent_session_id": env.parent.id, "work_type": "work", **changes},
    )


@pytest.fixture
async def choice_settings_client(choice_env):
    app = FastAPI()
    app.state = choice_env.app.state
    app.include_router(create_session_choice_router(choice_env.prefs, None), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def save_choice(client, settings, revision):
    return await client.put(CHOICE_URL, json={"settings": settings, "expected_revision": revision})


def pool_observation(host, pool, admission, observed_at, valid_for=900):
    return {
        "host": host,
        "pool": pool,
        "admission": admission,
        "reason": "agrouter-exhausted",
        "observedAt": datetime.fromtimestamp(observed_at, UTC).isoformat(),
        "validUntil": datetime.fromtimestamp(observed_at + valid_for, UTC).isoformat(),
        "retryAt": None,
    }


def pool_admission_report(now, *observations):
    return {
        "schema_version": 2,
        "observed_at": now,
        "pool_admission": {"schemaVersion": 1, "observations": list(observations)},
    }


def _pool_admission_report_app(env):
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.agent_quota import create_agent_quota_router

    app = FastAPI()
    app.state = env.app.state
    app.include_router(
        create_agent_quota_router(
            env.app.state.agent_quota_service,
            auth_provider=UnifiedAuthProvider(source="header"),
            host_store=env.app.state.host_store,
        ),
        prefix="/v1",
    )
    return app


def _pool_admission_context(admission, now, groups=None):
    from unittest.mock import patch

    from omnigent.server.session_choice import SessionChoice
    from omnigent.server.session_choice_runtime import _context_request

    app = SimpleNamespace(state=SimpleNamespace(agent_store={}))
    with patch(
        "omnigent.server.session_choice_runtime.read_provider_groups", return_value=groups or {}
    ):
        return _context_request(
            app,
            RESERVED_USER_LOCAL,
            HOST,
            SessionChoice(),
            None,
            pool_admission=admission.active(RESERVED_USER_LOCAL, now, host=HOST),
            check_launcher_admission=False,
        )


@pytest.mark.parametrize(
    ("local_reasons", "direct_reason", "expected"),
    [
        (("capability",), None, "CLI capability check failed"),
        (("quota_exhausted",), None, "quota is used up"),
        (("quota_stop",), None, "quota is used up"),
        (("quota_recheck",), None, "quota is used up"),
        (("quota_cooldown",), None, "quota is used up"),
        ((None,), None, "no eligible candidate"),
        (("unknown-reason",), None, "no eligible candidate"),
        (("agrouter-exhausted",), None, "no eligible candidate"),
        (("mixed",), None, "no eligible candidate"),
        (("unavailable",), None, "no eligible candidate"),
        (("capability", "quota_exhausted"), None, "no eligible candidate"),
        (("quota_exhausted", "capability"), None, "no eligible candidate"),
        (("capability", None), None, "no eligible candidate"),
        (("capability", "capability"), None, "CLI capability check failed"),
        ((None,), "quota_exhausted", "quota is used up"),
        (("quota_exhausted",), "capability", "CLI capability check failed"),
    ],
)
def test_pool_admission_skip_preserves_only_supported_reasons(
    local_reasons, direct_reason, expected
):
    from dataclasses import replace

    from omnigent.router_refusal import RouterRefusalInfo
    from omnigent.server.session_choice import Link, pool_block_skip
    from omnigent.server.session_choice_external import PoolAdmissionState
    from omnigent.usage.contract import PoolAdmissionObservation

    now = 1_800_000_000.0
    retry_at = datetime.fromtimestamp(now + 600, UTC).isoformat()
    raw_pools = ("ag:provider-a/model-a", "ag:provider-b/model-a")
    provider_group = frozenset({"provider-a", "provider-b"})
    groups = dict.fromkeys(provider_group, provider_group)

    observations = [
        PoolAdmissionObservation.model_validate(
            {
                **pool_observation(HOST, pool, "unavailable", now),
                "retryAt": retry_at,
                "reason": reason,
            }
        )
        for pool, reason in zip(raw_pools, local_reasons, strict=False)
    ]
    observations.append(
        PoolAdmissionObservation.model_validate(
            {
                **pool_observation("host-b", raw_pools[0], "unavailable", now),
                "reason": "mixed",
            }
        )
    )
    admission = PoolAdmissionState()
    admission.record(RESERVED_USER_LOCAL, tuple(observations), now)
    request = _pool_admission_context(admission, now, groups)

    pool = raw_pools[0]
    if direct_reason:
        request = replace(
            request,
            pool_refusals={pool: RouterRefusalInfo(reason=direct_reason, pool=pool)},
        )
    skipped = pool_block_skip(Link(agent="agent-a"), pool, request, {}, now)
    assert skipped is not None
    payload = skipped.payload()
    assert payload["why"] == "pool_unavailable"
    assert payload["until"] == now + 900
    assert payload["clears_at"] == now + 600
    assert payload["pool"] == pool
    assert expected in payload["message"]
    assert "unknown-reason" not in payload["message"]
    assert ("quota is used up" in payload["message"]) == (expected == "quota is used up")


def test_pool_admission_reason_expires_at_decision_time() -> None:
    from omnigent.server.session_choice import Link, pool_block_skip
    from omnigent.server.session_choice_external import PoolAdmissionState
    from omnigent.usage.contract import PoolAdmissionObservation

    now = 1_800_000_000.0
    pool = "ag:provider-a/model-a"
    group = frozenset({"provider-a", "provider-b"})
    quota = PoolAdmissionObservation.model_validate(
        {
            **pool_observation(HOST, pool, "unavailable", now, valid_for=10),
            "reason": "quota_exhausted",
        }
    )
    capability = PoolAdmissionObservation.model_validate(
        {
            **pool_observation(HOST, "ag:provider-b/model-a", "unavailable", now, valid_for=60),
            "reason": "capability",
        }
    )
    admission = PoolAdmissionState()
    admission.record(RESERVED_USER_LOCAL, (quota, capability), now)
    request = _pool_admission_context(admission, now, dict.fromkeys(group, group))
    link = Link(agent="agent-a")
    before = pool_block_skip(link, pool, request, {}, now + 9)
    after = pool_block_skip(link, pool, request, {}, now + 10)
    assert before is not None and after is not None
    assert before.until == after.until == now + 60
    assert before.message == f"Pool {pool}: no eligible candidate."
    assert after.message == f"Pool {pool}: CLI capability check failed."
    assert pool_block_skip(link, pool, request, {}, now + 60) is None


@pytest.mark.parametrize("first_reason", ["capability", "quota_exhausted"])
@pytest.mark.parametrize("separate_reports", [False, True])
def test_pool_admission_neutralizes_tied_reasons(first_reason, separate_reports) -> None:
    from unittest.mock import Mock

    from omnigent.server.session_choice import Link, pool_block_skip
    from omnigent.server.session_choice_external import PoolAdmissionState
    from omnigent.usage.contract import PoolAdmissionObservation

    now = 1_800_000_000.0
    pool = "pool-a"
    second_reason = "quota_exhausted" if first_reason == "capability" else "capability"
    first = PoolAdmissionObservation.model_validate(
        {
            **pool_observation(HOST, pool, "unavailable", now, valid_for=60),
            "reason": first_reason,
            "retryAt": datetime.fromtimestamp(now + 120, UTC).isoformat(),
        }
    )
    second = PoolAdmissionObservation.model_validate(
        {
            **pool_observation(HOST, pool, "unavailable", now, valid_for=90),
            "reason": second_reason,
            "retryAt": datetime.fromtimestamp(now + 90, UTC).isoformat(),
        }
    )
    on_record = Mock()
    admission = PoolAdmissionState(on_record=on_record)
    if separate_reports:
        admission.record(RESERVED_USER_LOCAL, (first,), now)
        admission.record(RESERVED_USER_LOCAL, (second,), now + 1)
    else:
        admission.record(RESERVED_USER_LOCAL, (first, second), now)
    admission.record(RESERVED_USER_LOCAL, (first,), now + 2)
    admission.record(RESERVED_USER_LOCAL, (second,), now + 3)
    on_record.assert_called_once_with(RESERVED_USER_LOCAL, (first,), now)
    assert admission.active(RESERVED_USER_LOCAL, now + 60, host=HOST) == []

    request = _pool_admission_context(admission, now + 3)
    link = Link(agent="agent-a")
    skipped = pool_block_skip(link, pool, request, {}, now + 3)
    assert skipped is not None
    assert skipped.until == now + 60
    assert skipped.clears_at == now + 120
    assert skipped.message is not None and f"Pool {pool}: no eligible candidate" in skipped.message

    fresh = PoolAdmissionObservation.model_validate(
        {**pool_observation(HOST, pool, "unavailable", now + 4), "reason": "capability"}
    )
    admission.record(RESERVED_USER_LOCAL, (fresh,), now + 4)
    assert admission.active(RESERVED_USER_LOCAL, now + 4, host=HOST) == [fresh]
    assert on_record.call_count == 2


@pytest.mark.parametrize("reason", [None, "capability", "quota_exhausted"])
def test_pool_admission_skip_preserves_slash_pool_key(reason) -> None:
    from omnigent.server.session_choice import Link, pool_block_skip
    from omnigent.server.session_choice_external import PoolAdmissionState
    from omnigent.usage.contract import PoolAdmissionObservation

    now = 1_800_000_000.0
    pool = "vendor/pool-a"
    observation = PoolAdmissionObservation.model_validate(
        {**pool_observation(HOST, pool, "unavailable", now), "reason": reason}
    )
    admission = PoolAdmissionState()
    admission.record(RESERVED_USER_LOCAL, (observation,), now)
    request = _pool_admission_context(admission, now)
    skipped = pool_block_skip(Link(agent="agent-a"), "pool-b", request, {}, now, raw_pool=pool)
    assert skipped is not None
    payload = skipped.payload()
    assert payload["pool"] == pool
    assert payload["message"].startswith(f"Pool {pool}")


@pytest.mark.asyncio
async def test_usage_pool_admission_controls_create_until_recovery_or_expiry(
    choice_env, monkeypatch
):
    from omnigent.server.routes.agent_quota import create_agent_quota_router

    env = choice_env
    owner = RESERVED_USER_LOCAL
    hosts = env.app.state.host_store
    other_host = "2" * 32
    hosts.upsert_on_connect(other_host, "another-host", owner)
    report_app = FastAPI()
    report_app.state = env.app.state
    report_app.include_router(create_session_choice_router(env.prefs, None), prefix="/v1")
    report_app.include_router(
        create_agent_quota_router(
            env.app.state.agent_quota_service, auth_provider=None, host_store=hosts
        ),
        prefix="/v1",
    )
    env.settings["hosts"][HOST]["work"][0][0]["links"][0]["meter"] = "gemini"
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    clock = [float(int(time.time()))]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    async def pick(pool):
        response = await create(env)
        assert response.status_code == 201, response.text
        result = response.json()
        env.store.set_session_live_status(result["id"], "idle")
        assert result["session_choice"]["pool"] == pool
        return result["session_choice"]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=report_app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/relay-admission"
        unavailable = pool_observation(HOST, "gemini", "unavailable", clock[0])
        other_pool = pool_observation(HOST, "claude-gpt", "ready", clock[0])
        other_host_health = pool_observation(other_host, "gemini", "unavailable", clock[0])
        payload = pool_admission_report(clock[0], unavailable, other_pool, other_host_health)
        response = await client.put(path, json=payload)
        assert response.status_code == 204, response.text
        assert "relay-admission" not in {
            account.id for account in env.app.state.agent_quota_service.overview(owner).accounts
        }
        choice = await pick("pool-1")
        assert choice["skipped"][0]["why"] == "pool_unavailable"
        assert choice["skipped"][0]["until"] == clock[0] + 900
        scoped = await client.get(CHOICE_URL, params={"target_host": HOST, "profile": "work"})
        assert scoped.status_code == 200, scoped.text
        assert [(item["host"], item["pool"]) for item in scoped.json()["poolAdmission"]] == [
            (HOST, "claude-gpt"),
            (HOST, "gemini"),
        ]

        clock[0] += 60
        ready = pool_observation(HOST, "gemini", "ready", clock[0], valid_for=30)
        recovered = await client.put(path, json=pool_admission_report(clock[0], ready))
        assert recovered.status_code == 204, recovered.text
        # An older retry leaves the newer ready observation and both other keys intact.
        replay = await client.put(path, json=payload)
        assert replay.status_code == 204, replay.text
        read = await client.get(CHOICE_URL)
        assert [
            (item["host"], item["pool"], item["admission"])
            for item in read.json()["poolAdmission"]
        ] == [
            (HOST, "claude-gpt", "ready"),
            (HOST, "gemini", "ready"),
            (other_host, "gemini", "unavailable"),
        ]
        await pick("gemini")
        clock[0] += 30
        replay = await client.put(path, json=payload)
        assert replay.status_code == 204, replay.text
        await pick("gemini")

        unavailable = pool_observation(HOST, "gemini", "unavailable", clock[0], valid_for=60)
        response = await client.put(path, json=pool_admission_report(clock[0], unavailable))
        assert response.status_code == 204, response.text
        await pick("pool-1")
        clock[0] += 60
        await pick("gemini")
        assert all(
            (item["host"], item["pool"]) != (HOST, "gemini")
            for item in (await client.get(CHOICE_URL)).json()["poolAdmission"]
        )


@pytest.mark.asyncio
async def test_usage_pool_admission_rejects_foreign_host_without_partial_apply(choice_env):
    from omnigent.server.auth import UnifiedAuthProvider, resolve_auth_header
    from omnigent.server.routes.agent_quota import create_agent_quota_router

    env = choice_env
    owner = "owner@example.test"
    other_owner = "other@example.test"
    other_host = "2" * 32
    hosts = env.app.state.host_store
    owned_host = "3" * 32
    hosts.upsert_on_connect(owned_host, "owned-host", owner)
    hosts.upsert_on_connect(other_host, "another-host", other_owner)
    provider = UnifiedAuthProvider(source="header")
    report_app = FastAPI()
    report_app.state = env.app.state
    report_app.include_router(create_session_choice_router(env.prefs, provider), prefix="/v1")
    report_app.include_router(
        create_agent_quota_router(
            env.app.state.agent_quota_service, auth_provider=provider, host_store=hosts
        ),
        prefix="/v1",
    )
    now = time.time()
    owned = pool_observation(owned_host, "gemini", "unavailable", now)
    foreign = pool_observation(other_host, "gemini", "unavailable", now)
    path = "/v1/me/usage/accounts/relay-admission"
    owner_headers = {resolve_auth_header(): owner}
    foreign_headers = {resolve_auth_header(): other_owner}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=report_app), base_url="http://test"
    ) as client:
        invalid = pool_admission_report(now)
        invalid["windows"] = []
        malformed = await client.put(path, json=invalid, headers=owner_headers)
        assert malformed.status_code == 422, malformed.text
        for version in (None, 1):
            legacy = {**invalid, "schema_version": version}
            if version is None:
                del legacy["schema_version"]
            refused = await client.put(path, json=legacy, headers=owner_headers)
            assert refused.status_code == 422, refused.text
        rejected = await client.put(
            path, json=pool_admission_report(now, owned, foreign), headers=owner_headers
        )
        assert rejected.status_code == 404, rejected.text
        assert (await client.get(CHOICE_URL, headers=owner_headers)).json()["poolAdmission"] == []
        assert "relay-admission" not in {
            account.id for account in env.app.state.agent_quota_service.overview(owner).accounts
        }
        accepted = await client.put(
            path, json=pool_admission_report(now, foreign), headers=foreign_headers
        )
        assert accepted.status_code == 204, accepted.text
        assert (await client.get(CHOICE_URL, headers=owner_headers)).json()["poolAdmission"] == []
        read = await client.get(CHOICE_URL, headers=foreign_headers)
        assert [item["host"] for item in read.json()["poolAdmission"]] == [other_host]


@pytest.fixture
def drain_choice_env(choice_env):
    env = choice_env
    head, alternate = (preset["links"][0] for preset in env.settings["presets"])
    env.settings["hosts"][HOST]["work"] = [
        [{"links": [head, {**alternate, "fallbackMode": "drain"}]}]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    return env


@pytest.mark.asyncio
async def test_admitted_drain_survives_state_restart_and_preview_is_read_only(
    drain_choice_env, choice_settings_client
):
    from omnigent.server.session_choice import FloorOff, state_for

    env = drain_choice_env
    now = time.time()
    state_for(env.app).exhausted[(RESERVED_USER_LOCAL, "pool-0")] = now + 60
    before = env.prefs.session_choice_snapshot(RESERVED_USER_LOCAL)
    child = await create(env)
    assert child.status_code == 201, child.text
    assert child.json()["session_choice"]["pool"] == "pool-1"
    assert "Started draining test-model" in child.json()["session_choice"]["reason"]
    env.app.state.session_choice_states.clear()
    env.prefs.set_choice_floor_off(RESERVED_USER_LOCAL, "pool-1", FloorOff("manual", {}))

    client = choice_settings_client
    settings = await client.get(CHOICE_URL)
    assert settings.status_code == 200, settings.text
    envelope = settings.json()
    runtime = envelope["runtime"]
    assert runtime["settingsRevision"] == envelope["revision"] == before.revision
    [lock] = runtime["drainLocks"]
    assert set(lock) == {
        "hostId",
        "workType",
        "tierIndex",
        "rowPosition",
        "savedLink",
        "rowIdentity",
        "settingsRevision",
        "since",
    }
    assert lock["savedLink"]["fallbackMode"] == "drain"
    body = {"host_id": HOST, "work_type": "work"}
    preview = await client.post(f"{CHOICE_URL}/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["pool"] == "pool-1"
    one_off = await client.post(f"{CHOICE_URL}/preview", json={**body, "exclude": ["pool-1"]})
    assert one_off.status_code == 200, one_off.text
    assert one_off.json()["pool"] == "pool-0"
    assert (await client.get(CHOICE_URL)).json()["runtime"] == runtime
    assert state_for(env.app).cooldowns == {}
    line = env.app.state.agent_quota_service.session_choice_line(env.parent)
    assert "Session choice:" in line
    assert "Draining:" not in line
    assert "Use up:" not in line
    assert "Scoped limits:" not in line
    assert "Quota:" not in line
    next_child = await create(env)
    assert next_child.status_code == 201, next_child.text
    assert next_child.json()["session_choice"]["pool"] == "pool-1"
    assert "Continuing to drain test-model" in next_child.json()["session_choice"]["reason"]


@pytest.mark.asyncio
async def test_drain_writes_only_after_admission_and_db_failure_preserves_create(
    drain_choice_env, choice_settings_client, monkeypatch
):
    from omnigent.server.session_choice import state_for
    from omnigent.stores.conversation_store import NameAlreadyExistsError

    env = drain_choice_env
    state = state_for(env.app)
    now = time.time()
    state.exhausted[(RESERVED_USER_LOCAL, "pool-0")] = now + 60
    state.exhausted[(RESERVED_USER_LOCAL, "pool-1")] = now + 60
    refused = await create(env)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["outcome"] == "ask"
    assert {item["why"] for item in refused.json()["detail"]["skipped"]} == {"exhausted"}
    assert env.prefs.session_choice_snapshot(RESERVED_USER_LOCAL).locks == {}
    del state.exhausted[(RESERVED_USER_LOCAL, "pool-1")]
    named = await create(
        env,
        agent_id=env.agents[1]["id"],
        model_override="test-model",
        reasoning_effort="high",
        user_named=True,
    )
    assert named.status_code == 201, named.text
    assert env.prefs.session_choice_snapshot(RESERVED_USER_LOCAL).locks == {}

    def conflict(*args, **kwargs):
        raise NameAlreadyExistsError("session title already exists")

    with monkeypatch.context() as patch:
        patch.setattr(env.store, "create_conversation", conflict)
        failed = await create(env)
    assert failed.status_code == 409, failed.text
    assert env.prefs.session_choice_snapshot(RESERVED_USER_LOCAL).locks == {}

    def write_failure(*args, **kwargs):
        raise OSError("test lock write failed")

    preview = await choice_settings_client.post(
        f"{CHOICE_URL}/preview", json={"host_id": HOST, "work_type": "work"}
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["pool"] == "pool-1"
    with monkeypatch.context() as patch:
        patch.setattr(env.prefs, "apply_drain_lock_delta", write_failure)
        created = await create(env)
    assert created.status_code == 201, created.text
    assert env.store.get_conversation(created.json()["id"]) is not None
    assert env.prefs.session_choice_snapshot(RESERVED_USER_LOCAL).locks == {}
    assert preview.json()["reason"] == "First eligible tier, weighted choice"
    assert created.json()["session_choice"]["reason"] == preview.json()["reason"]


@pytest.mark.asyncio
async def test_stale_create_cannot_restore_drain_after_settings_saved(
    drain_choice_env, monkeypatch
):
    from omnigent.server.session_choice import state_for

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    state_for(env.app).exhausted[(owner, "pool-0")] = time.time() + 60
    original = env.prefs.session_choice_snapshot
    before = original(owner)
    changed = json.loads(json.dumps(before.document))
    changed["hosts"][HOST]["work"][0][0]["links"][1].pop("fallbackMode")
    saved = []
    writes = []
    apply_delta = env.prefs.apply_drain_lock_delta

    def read_then_save(user):
        snapshot = original(user)
        if not saved:
            saved.append(env.prefs.replace_session_choice(user, changed, snapshot.revision))
            saved.append(
                env.prefs.replace_session_choice(user, snapshot.document, saved[0]["revision"])
            )
        return snapshot

    def observe_delta(user, snapshot, **delta):
        result = apply_delta(user, snapshot, **delta)
        writes.append((snapshot.generation, delta["admitted"], result))
        return result

    monkeypatch.setattr(env.prefs, "session_choice_snapshot", read_then_save)
    monkeypatch.setattr(env.prefs, "apply_drain_lock_delta", observe_delta)
    child = await create(env)
    assert child.status_code == 201, child.text
    assert child.json()["session_choice"]["pool"] == "pool-1"
    assert len(saved) == 2
    after = original(owner)
    assert after.revision == before.revision
    assert after.locks == {}
    [(generation, proposal, applied)] = writes
    assert generation == before.generation < after.generation
    assert proposal.pool == "pool-1" and applied is False
    assert child.json()["session_choice"]["reason"] == "First eligible tier, weighted choice"


@pytest.mark.asyncio
async def test_settings_put_waits_for_the_admitted_create(
    drain_choice_env, choice_settings_client, monkeypatch
):
    from omnigent.server import session_choice_runtime as runtime

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    state = runtime.state_for(env.app)
    state.exhausted[(owner, "pool-0")] = time.time() + 60
    before = (await choice_settings_client.get(CHOICE_URL)).json()
    changed = deepcopy(before["settings"])
    changed["hosts"][HOST]["work"][0][0]["links"][1]["fallbackMode"] = "return"
    choosing = asyncio.Event()
    resume_create = asyncio.Event()
    put_waiting = asyncio.Event()
    authorize = runtime.authorize_agents
    owner_locks = env.app.state.child_cap_locks
    hold = owner_locks.hold
    put_task = None

    async def pause_create(app, request):
        choosing.set()
        await resume_create.wait()
        return await authorize(app, request)

    @asynccontextmanager
    async def observe_hold(key):
        is_put = asyncio.current_task() is put_task
        if is_put and key == f"owner:{owner}":
            put_waiting.set()
        async with hold(key):
            if is_put:
                [created_lock] = env.prefs.session_choice_snapshot(owner).locks.values()
                assert created_lock.pool == "pool-1"
            yield

    monkeypatch.setattr(runtime, "authorize_agents", pause_create)
    monkeypatch.setattr(owner_locks, "hold", observe_hold)
    create_task = asyncio.create_task(create(env))
    try:
        await asyncio.wait_for(choosing.wait(), timeout=5)
        put_task = asyncio.create_task(
            save_choice(choice_settings_client, changed, before["revision"])
        )
        await asyncio.wait_for(put_waiting.wait(), timeout=5)
        assert not put_task.done()
        assert (await choice_settings_client.get(CHOICE_URL)).json() == before
    finally:
        resume_create.set()
        await asyncio.gather(create_task, *([put_task] if put_task is not None else []))

    saved = put_task.result()
    assert saved.status_code == 200, saved.text
    current = (await choice_settings_client.get(CHOICE_URL)).json()
    assert current["revision"] == saved.json()["revision"] != before["revision"]
    assert current["runtime"]["drainLocks"] == []
    state.exhausted.clear()
    following = await create(env)
    assert following.status_code == 201, following.text
    assert following.json()["session_choice"]["pool"] == "pool-0"
    child = create_task.result()
    assert child.status_code == 201, child.text
    assert "Started draining test-model" in child.json()["session_choice"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", ["restart", "redelivery", "next-pick"])
async def test_failed_drain_close_is_retried_after_billing_recovery(
    drain_choice_env, choice_settings_client, monkeypatch, retry
):
    from omnigent.server import session_choice_runtime as runtime

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    runtime.state_for(env.app).exhausted[(owner, "pool-0")] = now + 60
    child = await create(env)
    assert child.status_code == 201, child.text
    session = env.store.get_conversation(child.json()["id"])
    refusal = {"from_runner": True, "response_id": "refused", "input_generation": 1}
    await runtime.record_provider_recovery(env.app, session, started=True, **refusal)
    message = "HTTP 403 balance billing is disabled for this key"
    close = env.prefs.close_choice_drain_locks
    failures = 0

    def fail_close(*args):
        nonlocal failures
        if retry == "restart" and failures:
            return close(*args)
        failures += 1
        raise OSError("test closure write failed")

    with monkeypatch.context() as patch:
        patch.setattr(env.prefs, "close_choice_drain_locks", fail_close)
        await runtime.record_quota_exhaustion(env.app, session, message, actor=None, **refusal)
        locks = (await choice_settings_client.get(CHOICE_URL)).json()["runtime"]["drainLocks"]
        assert bool(locks) == (retry != "restart")
        monkeypatch.setattr(runtime.time, "time", lambda: now + 180)
        recovery = {"from_runner": True, "response_id": "recovered", "input_generation": 2}
        await runtime.record_provider_recovery(env.app, session, started=True, **recovery)
        await runtime.record_provider_recovery(env.app, session, **recovery)
        assert not runtime.state_for(env.app).refusals
        if retry != "restart":
            unavailable = await create(env)
            assert unavailable.status_code == 503, unavailable.text

    if retry == "redelivery":
        await runtime.record_quota_exhaustion(env.app, session, message, actor=None, **refusal)
    if retry != "next-pick":
        env.app.state.session_choice_states.clear()
    recovered = await create(env)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"
    assert (await choice_settings_client.get(CHOICE_URL)).json()["runtime"]["drainLocks"] == []


@pytest.mark.asyncio
async def test_absolute_reset_receipts_start_and_end_a_drain(
    drain_choice_env, choice_settings_client, monkeypatch
):
    from omnigent.server import session_choice_runtime as runtime

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    head = await create(env)
    assert head.status_code == 201, head.text
    head_session = env.store.get_conversation(head.json()["id"])
    resets = {"head quota reported": now + 300, "fallback quota reported": now + 900}
    # Supply the absolute timestamps at the parser boundary used by runner feedback.
    monkeypatch.setattr(runtime, "quota_reset_at", lambda message, now: resets[message])

    async def record(session, message, receipt):
        await runtime.record_quota_exhaustion(
            env.app, session, message, actor=None, from_runner=True, response_id=receipt
        )

    await record(head_session, "head quota reported", "head-reset")
    state = runtime.state_for(env.app)
    saved_head = runtime.choice_record(head_session)
    assert saved_head is not None
    head_hold = state.route_holds.get(owner, saved_head["poolRoute"])
    assert head_hold is not None and head_hold.until == now + 300
    fallback = await create(env)
    assert fallback.status_code == 201, fallback.text
    assert fallback.json()["session_choice"]["pool"] == "pool-1"
    saved = await choice_settings_client.get(CHOICE_URL)
    [lock] = saved.json()["runtime"]["drainLocks"]
    assert lock["savedLink"]["meter"] == "pool-1"
    fallback_session = env.store.get_conversation(fallback.json()["id"])
    monkeypatch.setattr(runtime.time, "time", lambda: now + 400)
    await record(fallback_session, "fallback quota reported", "fallback-reset")
    saved_fallback = runtime.choice_record(fallback_session)
    assert saved_fallback is not None
    fallback_hold = state.route_holds.get(owner, saved_fallback["poolRoute"])
    assert fallback_hold is not None and fallback_hold.until == now + 900
    assert (await choice_settings_client.get(CHOICE_URL)).json()["runtime"]["drainLocks"] == []

    monkeypatch.setattr(runtime.time, "time", lambda: now + 1000)
    await record(fallback_session, "fallback quota reported", "fallback-reset")
    recovered = await create(env)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"
    assert (await choice_settings_client.get(CHOICE_URL)).json()["runtime"]["drainLocks"] == []
    assert state.exhausted == {}
    assert "Started draining test-model" in fallback.json()["session_choice"]["reason"]


@pytest.mark.asyncio
async def test_quota_receipt_clears_drain_saved_while_waiting_for_owner_lock(
    drain_choice_env, choice_settings_client, monkeypatch
):
    from omnigent.server import session_choice_runtime as runtime

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    reset_at = now + 300
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(runtime, "quota_reset_at", lambda message, now: reset_at)
    runtime.state_for(env.app).exhausted[(owner, "pool-0")] = now + 60

    fallback = await create(env)
    assert fallback.status_code == 201, fallback.text
    assert fallback.json()["session_choice"]["pool"] == "pool-1"
    session = env.store.get_conversation(fallback.json()["id"])
    env.prefs.close_choice_drain_locks(owner, lambda lock: lock.pool == "pool-1")

    receipt_waiting = asyncio.Event()
    resume_receipt = asyncio.Event()
    owner_locks = env.app.state.child_cap_locks
    hold = owner_locks.hold

    @asynccontextmanager
    async def pause_receipt(key):
        if key == f"owner:{owner}" and asyncio.current_task() is receipt_task:
            receipt_waiting.set()
            await resume_receipt.wait()
        async with hold(key):
            yield

    monkeypatch.setattr(owner_locks, "hold", pause_receipt)
    receipt_task = asyncio.create_task(
        runtime.record_quota_exhaustion(
            env.app,
            session,
            "fallback quota reported",
            actor=None,
            from_runner=True,
            response_id="fallback-reset",
        )
    )
    try:
        await asyncio.wait_for(receipt_waiting.wait(), timeout=5)
        now += 1
        fallback = await create(env)
        assert fallback.status_code == 201, fallback.text
        [lock] = (await choice_settings_client.get(CHOICE_URL)).json()["runtime"]["drainLocks"]
        assert lock["savedLink"]["meter"] == "pool-1"
        assert lock["since"] == now
    finally:
        resume_receipt.set()
        await asyncio.wait_for(receipt_task, timeout=5)

    locks_after_receipt = (await choice_settings_client.get(CHOICE_URL)).json()["runtime"][
        "drainLocks"
    ]
    now = reset_at + 1
    recovered = await create(env)
    assert locks_after_receipt == [], "quota receipt left a drain lock"
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"


@pytest.mark.asyncio
async def test_exclude_with_no_matching_drain_survives_preference_write_failure(
    choice_env, monkeypatch
):
    env = choice_env

    def fail_preference_write(*args, **kwargs):
        raise OSError("test preference write failed")

    monkeypatch.setattr(env.prefs, "_upsert_row", fail_preference_write)
    excluded = await create(env, exclude=["pool-0"])
    following = await create(env)

    assert excluded.status_code == 201, f"exclude create failed: {excluded.text}"
    assert excluded.json()["session_choice"]["pool"] == "pool-1"
    assert following.status_code == 201, following.text


@pytest.mark.asyncio
async def test_changing_head_mode_keeps_weighted_create_order(choice_env, choice_settings_client):
    env = choice_env
    client = choice_settings_client
    before = (await client.get(CHOICE_URL)).json()
    settings = before["settings"]
    tiers = settings["hosts"][HOST]["work"]
    first_row, second_row = (tier[0] for tier in tiers)
    first_row["weight"] = 2
    settings["hosts"][HOST]["work"] = [[first_row, second_row]]
    settings["limits"] = {}
    saved = await save_choice(client, settings, before["revision"])
    assert saved.status_code == 200, saved.text
    first = await create(env)
    assert first.status_code == 201, first.text
    assert first.json()["session_choice"]["pool"] == "pool-0"

    first_row["links"][0]["fallbackMode"] = "drain"
    changed = await save_choice(client, settings, saved.json()["revision"])
    assert changed.status_code == 200, changed.text
    following = await create(env)
    assert following.status_code == 201, following.text
    assert following.json()["session_choice"]["pool"] == "pool-1"
    assert (await client.get(CHOICE_URL)).json()["runtime"]["drainLocks"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edit", "expected_pool"),
    [
        ("return", "pool-0"),
        ("move", "pool-1"),
        ("replace-preset", "pool-2"),
        ("flip-back", "pool-0"),
    ],
)
async def test_weighted_winner_and_saved_row_edits_reach_next_create(
    drain_choice_env, choice_settings_client, edit, expected_pool
):
    from omnigent.server.session_choice import state_for

    env = drain_choice_env
    client = choice_settings_client
    before = (await client.get(CHOICE_URL)).json()
    settings = before["settings"]
    tier = settings["hosts"][HOST]["work"][0]
    row = tier[0]
    head, fallback = row["links"]
    other = {**fallback, "meter": "pool-2"}
    row["links"].append(other)
    row.update(preset="p0", weight=2, adjusted=False)
    settings["presets"][0]["links"] = deepcopy(row["links"])
    tier.append({"links": [head, {**fallback, "meter": "pool-3"}], "weight": 1})
    saved = await save_choice(client, settings, before["revision"])
    assert saved.status_code == 200, saved.text
    state = state_for(env.app)
    state.exhausted[(RESERVED_USER_LOCAL, "pool-0")] = time.time() + 60
    chosen = await create(env)
    assert chosen.status_code == 201, chosen.text
    assert chosen.json()["session_choice"]["pool"] == "pool-1"
    current = (await client.get(CHOICE_URL)).json()
    [winner] = current["runtime"]["drainLocks"]
    assert winner["rowPosition"] == 0 and winner["savedLink"]["meter"] == "pool-1"
    assert current["settings"]["hosts"][HOST]["work"][0][0]["adjusted"] is False

    if edit == "move":
        row["links"] = [head, other, fallback]
    elif edit == "replace-preset":
        preset = settings["presets"][0]
        preset["links"] = [other]
        row["links"] = deepcopy(preset["links"])
    else:
        row["links"][1] = {**fallback, "fallbackMode": "return"}
    changed = await save_choice(client, settings, current["revision"])
    assert changed.status_code == 200, changed.text
    current = (await client.get(CHOICE_URL)).json()
    after_edit = current["runtime"]["drainLocks"]
    if edit == "move":
        assert after_edit == [{**winner, "settingsRevision": current["revision"]}]
    else:
        assert after_edit == []
    if edit in {"return", "flip-back"}:
        assert "fallbackMode" not in current["settings"]["hosts"][HOST]["work"][0][0]["links"][1]
    if edit == "flip-back":
        row["links"][1] = fallback
        restored = await save_choice(client, settings, current["revision"])
        assert restored.status_code == 200, restored.text
        assert restored.json()["revision"] == saved.json()["revision"]

    state.exhausted.clear()
    following = await create(env)
    assert following.status_code == 201, following.text
    assert following.json()["session_choice"]["pool"] == expected_pool
    assert (await client.get(CHOICE_URL)).json()["runtime"]["drainLocks"] == after_edit
    assert "Started draining test-model" in chosen.json()["session_choice"]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["billing-restart", "billing-recovery", "reset-mark", "router"])
async def test_feedback_ends_drain_before_another_pick(drain_choice_env, monkeypatch, signal):
    from omnigent.server.session_choice import state_for
    from omnigent.server.session_choice_runtime import (
        choice_record,
        observe_external_admission,
        record_provider_recovery,
        record_quota_exhaustion,
    )

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    if signal == "router":
        env.settings["externalAdmission"] = [
            {
                "host": HOST,
                "agent": env.agents[1]["id"],
                "admittedByRouter": True,
                "refusalPrefix": "router-refused",
                "exhaustionCode": "all_closed",
                "routeTiles": ["pool-1"],
            }
        ]
        env.prefs.replace_session_choice(
            owner, env.settings, env.prefs.session_choice(owner)["revision"]
        )
    now = time.time()
    state_for(env.app).exhausted[(owner, "pool-0")] = now + 60
    child = await create(env)
    assert child.status_code == 201, child.text
    session = env.store.get_conversation(child.json()["id"])
    assert env.prefs.session_choice_snapshot(owner).locks

    if signal == "router":
        await observe_external_admission(
            env.app,
            session,
            "[router-refused:all_closed clears_at=-]",
            actor=None,
            from_runner=True,
            response_id="rejected",
            status="failed",
        )
        assert state_for(env.app).external_admission.exclusions
    elif signal == "reset-mark":
        await record_quota_exhaustion(
            env.app,
            session,
            "Individual quota reached. Resets in 20m",
            actor=None,
            from_runner=True,
            response_id="rejected",
        )
        saved_choice = choice_record(session)
        assert saved_choice is not None
        hold = state_for(env.app).route_holds.get(owner, saved_choice["poolRoute"])
        assert hold is not None and hold.until is not None and hold.until > now
    else:
        attempt = {"from_runner": True, "response_id": "rejected", "input_generation": 1}
        await record_provider_recovery(env.app, session, started=True, **attempt)
        await record_quota_exhaustion(
            env.app,
            session,
            "HTTP 403 balance billing is disabled for this key",
            actor=None,
            **attempt,
        )
        assert state_for(env.app).refusals
    assert not env.prefs.session_choice_snapshot(owner).locks
    if signal == "billing-recovery":
        monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now + 61)
        recovery = {"from_runner": True, "response_id": "recovered", "input_generation": 2}
        await record_provider_recovery(env.app, session, started=True, **recovery)
        await record_provider_recovery(env.app, session, **recovery)
        assert not state_for(env.app).refusals
    else:
        env.app.state.session_choice_states.clear()
    recovered = await create(env)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"


async def test_codex_route_pool_aliases_share_billing_refusals_and_running_counts(
    choice_env, monkeypatch
):
    from dataclasses import replace

    from omnigent.models.model_reference import provider_groups
    from omnigent.server.session_choice import (
        ChoiceRequest,
        Link,
        parse_session_choice,
        resolved_link,
        state_for,
    )
    from omnigent.server.session_choice_runtime import (
        record_provider_recovery,
        record_quota_exhaustion,
    )

    env = choice_env
    owner, agent = RESERVED_USER_LOCAL, env.agents[0]["id"]
    pool, old_pool = "codex:new/account", "codex:old/account"
    pairs = [("old", "new"), ("other", "new")]
    env.prefs.patch_namespace(
        owner, "model_provider_aliases", {"pairs": [list(pair) for pair in pairs]}
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    first_model, second_model = "route-a/gpt-example", "route-b/gpt-example"
    links = [
        {"agent": agent, "model": model, "effort": "high"} for model in (first_model, second_model)
    ]
    env.settings["codexRoutePools"] = {"route-a": old_pool, "route-b": pool}
    env.settings["presets"][0]["links"] = links
    env.settings["hosts"][HOST]["work"] = [[{"links": links}]]
    env.settings["limits"] = {pool: {"maxRunning": 1}}
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )

    admitted = await create(env)
    assert admitted.status_code == 201, admitted.text
    child = admitted.json()
    assert child["session_choice"]["pool"] == pool
    busy = await create(env)
    assert busy.status_code == 201, busy.text
    assert {
        item["link"]["model"]: (item["why"], item["running"])
        for item in busy.json()["session_choice"]["skipped"]
    } == dict.fromkeys((first_model, second_model), ("busy", [child["id"]]))

    session = env.store.get_conversation(child["id"])
    assert session is not None
    legacy = {
        "pool": old_pool,
        "model": first_model,
        "poolRoute": json.dumps([HOST, agent, old_pool]),
    }
    session = replace(session, labels={**session.labels, CHOICE_LABEL: json.dumps(legacy)})
    attempt = {"from_runner": True, "response_id": "refused", "input_generation": 1}
    await record_provider_recovery(env.app, session, started=True, **attempt)
    await record_quota_exhaustion(
        env.app,
        session,
        "HTTP 403 balance billing is disabled for this key",
        actor=None,
        **attempt,
    )
    refused = await create(env)
    assert refused.status_code == 409, refused.text
    assert {
        item["link"]["model"]: item["why"] for item in refused.json()["detail"]["skipped"]
    } == dict.fromkeys((first_model, second_model), "stop")
    assert set(state_for(env.app).refusals) == {(owner, pool, json.dumps([HOST, agent, pool]))}

    request = ChoiceRequest(
        owner,
        HOST,
        products={agent: "codex"},
        default_models={agent: second_model},
        provider_groups=provider_groups(pairs),
    )
    metered = Link(agent=agent, meter="codex:other/account")
    assert (
        resolved_link(parse_session_choice(env.settings), metered, request).model == second_model
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["route-secondary", "route-secondary-alt"])
@pytest.mark.parametrize("limit", ["busy", "reserve", "stop", "billing"])
async def test_codex_default_route_is_admitted_against_its_actual_tile(
    choice_env, monkeypatch, prefix, limit
):
    from omnigent.server.session_choice import ProviderRefusal, provider_route, state_for
    from omnigent.usage.route_holds import RouteHold
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    env.settings["codexRoutePools"] = {"route-primary": "pool-primary", prefix: "pool-secondary"}
    model = f"{prefix}/gpt-small"
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model",
        lambda *a, **kw: model,
    )
    link = {"agent": env.agents[0]["id"], "meter": "pool-primary", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.settings["limits"] = {
        "pool-secondary": {
            "maxRunning": 1,
            "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
        }
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    if limit == "billing":
        now = time.time()
        route = provider_route(
            HOST,
            env.agents[0]["id"],
            model,
            route_pools=env.settings["codexRoutePools"],
            product="codex",
        )
        state = state_for(env.app)
        state.refusals[(RESERVED_USER_LOCAL, "pool-secondary", route)] = ProviderRefusal(
            "billing_disabled", now, None, "child", "turn"
        )
        assert state.route_holds.record(
            RESERVED_USER_LOCAL,
            RouteHold(
                route=route,
                state="stopped",
                until=None,
                observed_at=now,
                code="billing_disabled",
            ),
            getattr(
                getattr(env.app.state, "agent_quota_service", None),
                "snapshot_store",
                None,
            ),
        )
    elif limit == "busy":
        first = await create(env)
        assert first.status_code == 201, first.text
    else:
        now = time.time()
        env.app.state.agent_quota_service.report_account(
            RESERVED_USER_LOCAL,
            "pool-secondary",
            usage_report(
                account_product="codex",
                observed_at=now,
                windows=[
                    {
                        "id": "7d",
                        "percent_used": 90 if limit == "reserve" else 96,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            ),
            now=now,
        )
    response = await create(env)
    if limit != "busy":
        assert response.status_code == 409, response.text
        choice = response.json()["detail"]
        assert choice["outcome"] == "ask"
        assert [
            (item["link"]["model"], item["pool"], item["why"]) for item in choice["skipped"]
        ] == [(model, "pool-secondary", "stop" if limit == "billing" else limit)]
        return
    assert response.status_code == 201, response.text
    child = response.json()
    choice = child["session_choice"]
    assert (choice["outcome"], choice["pool"], choice["reason"]) == (
        "hold",
        "pool-secondary",
        "busy",
    )
    assert child["model_override"] == choice["model"] == model
    assert choice_record(env.store.get_conversation(child["id"]))["pool"] == "pool-secondary"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_source", ["explicit", "agent-default", "missing", "master-other-pool"]
)
async def test_codex_meter_sessions_persist_through_create_queue_and_stop_targets(
    choice_env, db_uri, monkeypatch, model_source
):
    from dataclasses import replace

    from omnigent.server.agent_quota import QuotaContext
    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_runtime import stop_targets, stopped_line, tile_of_session
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    env.settings["codexRoutePools"] = {
        "route-primary": "pool-primary",
        "route-secondary": "pool-secondary",
    }
    if model_source == "master-other-pool":
        env.prefs.patch_namespace(
            RESERVED_USER_LOCAL,
            "calling_defaults",
            {HOST: {"codex-native": {"model": "route-secondary/gpt-example"}}},
        )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex-native", [{"id": "gpt-example"}], time.time())
    env.app.state.host_model_catalog_cache_store = catalogs
    env.settings["limits"] = {
        "pool-primary": {
            "maxRunning": 1,
            "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
        },
        "pool-secondary": {"maxRunning": 1},
    }
    for index, pool in enumerate(("pool-primary", "pool-secondary")):
        link = {
            "agent": env.agents[index]["id"],
            "model": "gpt-example",
            "meter": pool,
            "effort": "high",
        }
        if model_source != "explicit":
            link.pop("model")
        env.settings["presets"][index]["links"] = [link]
        env.settings["hosts"][HOST]["work"][index][0]["links"] = [link]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    children = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model",
        lambda *a, **kw: (
            None if model_source in {"missing", "master-other-pool"} else "gpt-example"
        ),
    )
    for _ in range(3):
        response = await create(env)
        if model_source in {"missing", "master-other-pool"}:
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["reason"] == "Choose a model for this Codex route"
            return
        assert response.status_code == 201, response.text
        child = response.json()
        assert child["model_override"] == child["session_choice"]["model"] == "gpt-example"
        assert choice_record(env.store.get_conversation(child["id"]))["model"] == "gpt-example"
        children.append(child)
    primary, secondary, held = children
    assert held["session_choice"]["outcome"] == "hold"
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, held["id"], HOST)
    env.store.set_session_live_status(primary["id"], "idle")
    assert await queue.release(env.app, held["id"], HOST)
    queue._start.assert_awaited_once()
    now = time.time()
    env.app.state.agent_quota_service.report_account(
        RESERVED_USER_LOCAL,
        "pool-primary",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "percent_used": 96,
                    "window_minutes": 10080,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now,
    )
    settings = parse_session_choice(env.settings)
    readings = env.app.state.agent_quota_service.pool_readings(
        QuotaContext(RESERVED_USER_LOCAL, None)
    )
    for child in (held, secondary):
        env.store.set_runner_id(child["id"], "a" * 32)
        env.store.set_session_live_status(child["id"], "running")
    env.store.touch_runner_liveness(["a" * 32], int(now))
    secondary_session = replace(
        env.store.get_conversation(secondary["id"]), reported_model="gpt-example"
    )
    assert tile_of_session(secondary_session, settings, readings, {}) is None
    assert stopped_line(env.app, secondary_session) is None
    assert stopped_line(env.app, env.store.get_conversation(held["id"])).state == "stop"
    assert stop_targets(
        env.app, RESERVED_USER_LOCAL, settings, readings, {}, {"pool-primary"}, now
    ) == {"pool-primary": (held["id"],)}


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex-native", "codex"])
async def test_plain_codex_model_launches_as_written_and_keeps_its_pool(
    choice_env, db_uri, monkeypatch, harness
):
    from omnigent.server.agent_quota import QuotaContext
    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_runtime import stopped_line, tile_of_session
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl", lambda *a, **kw: harness
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model",
        lambda *a, **kw: "gpt-6.1-sol",
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, harness, [{"id": "gpt-6.1-sol"}], time.time())
    env.app.state.host_model_catalog_cache_store = catalogs
    for index, pool in enumerate(("pool-primary", "pool-secondary")):
        link = {
            "agent": env.agents[index]["id"],
            "model": "gpt-6.1-sol",
            "meter": pool,
            "effort": "high",
        }
        env.settings["presets"][index]["links"] = [link]
        env.settings["hosts"][HOST]["work"][index][0]["links"] = [link]
    env.settings["limits"] = {
        "pool-primary": {
            "maxRunning": 1,
            "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
        },
        "pool-secondary": {"maxRunning": 1},
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await create(env)
    assert response.status_code == 201, response.text
    child = response.json()
    assert child["model_override"] == child["session_choice"]["model"] == "gpt-6.1-sol"
    assert (child["session_choice"]["outcome"], child["session_choice"]["pool"]) == (
        "pick",
        "pool-primary",
    )
    record = choice_record(env.store.get_conversation(child["id"]))
    assert (record["pool"], record["model"]) == ("pool-primary", "gpt-6.1-sol")
    named = await create(
        env,
        agent_id=env.agents[1]["id"],
        user_named=True,
        model_override="gpt-6.1-sol",
        reasoning_effort="high",
    )
    assert named.status_code == 201, named.text
    assert named.json()["model_override"] == named.json()["session_choice"]["model"]
    assert named.json()["session_choice"]["pool"] == "pool-secondary"

    settings = parse_session_choice(env.settings)
    conv = env.store.get_conversation(child["id"])
    now = time.time()
    env.app.state.agent_quota_service.report_account(
        RESERVED_USER_LOCAL,
        "pool-primary",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "percent_used": 96,
                    "window_minutes": 10080,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now,
    )
    readings = env.app.state.agent_quota_service.pool_readings(
        QuotaContext(RESERVED_USER_LOCAL, None)
    )
    assert tile_of_session(conv, settings, readings, {}) == "pool-primary"
    assert stopped_line(env.app, conv).state == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex-native", "codex", "pi-native", "pi"])
@pytest.mark.parametrize("offered", [True, False, "failed"])
async def test_catalog_miss_does_not_exclude_configured_model(
    choice_env, db_uri, monkeypatch, harness, offered
):
    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_runtime import context_request
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    primary = "gpt-example"
    custom = "provider-example/missing-model"
    for index, model in enumerate((custom, primary)):
        env.settings["hosts"][HOST]["work"][index][0]["links"][0]["model"] = model
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, harness, [{"id": primary}], 1)
    env.app.state.host_model_catalog_cache_store = catalogs
    connection = SimpleNamespace(
        hello=SimpleNamespace(
            configured_harnesses={harness: True}, capabilities=[CAP_CACHED_MODEL_OPTIONS]
        ),
        model_catalog_refreshes={},
    )
    monkeypatch.setattr(env.app.state.host_registry, "get", lambda host: connection)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl", lambda *a, **kw: harness
    )
    available = offered is True
    rows = [{"id": primary}, *([{"id": custom}] if available else [])]
    lookup = AsyncMock(return_value={"status": "ok", "models": rows})
    if offered == "failed":
        lookup.side_effect = RuntimeError("host disconnected")
    monkeypatch.setattr("omnigent.server.routes.calling_defaults._proxy_model_options", lookup)

    response = await create(env)
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == env.agents[0]["id"]
    assert response.json()["model_override"] == custom
    assert not response.json()["session_choice"]["skipped"]
    assert catalogs.list([HOST])[0]["models"] == rows
    lookup.assert_awaited_once()
    if offered != "failed":
        await context_request(
            env.app, RESERVED_USER_LOCAL, HOST, parse_session_choice(env.settings), env.parent
        )
        lookup.assert_awaited_once()
    if available:
        from fastapi import HTTPException

        catalogs.upsert(HOST, harness, [{"id": primary}], 1)
        lookup.reset_mock()
        with pytest.raises(HTTPException) as denied:
            await context_request(
                env.app,
                RESERVED_USER_LOCAL,
                HOST,
                parse_session_choice(env.settings),
                env.parent,
                user_id="other@example.test",
            )
        assert denied.value.status_code == 403
        lookup.assert_not_awaited()
        connection.hello.capabilities = []
        legacy = await context_request(
            env.app, RESERVED_USER_LOCAL, HOST, parse_session_choice(env.settings), env.parent
        )
        assert legacy.models[env.agents[0]["id"]] == frozenset({primary})
        lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness_override", [None, "acp:alternate"])
async def test_named_acp_model_uses_the_agent_catalog(choice_env, db_uri, harness_override):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    agent = await create_test_agent(
        env.client,
        name="custom-acp",
        executor={"type": "omnigent", "config": {"harness": "acp:example"}},
        include_llm=False,
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "acp", [{"id": "other-agent-model"}], time.time())
    catalogs.upsert(
        HOST, "acp:example", [{"id": "spec-model" if harness_override else "selected-model"}], 1
    )
    catalogs.upsert(HOST, "acp:alternate", [{"id": "selected-model"}], 1)
    env.app.state.host_model_catalog_cache_store = catalogs
    response = await create(
        env,
        agent_id=agent["id"],
        model_override="selected-model",
        user_named=True,
        **({"harness_override": harness_override} if harness_override else {}),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["session_choice"]["model"] == body["model_override"] == "selected-model"
    assert not body.get("notes") and not body["session_choice"]["warnings"]


@pytest.mark.asyncio
@pytest.mark.parametrize("naming", [{}, {"user_named": True}, {"choice_reason": "Requested"}])
async def test_acp_override_uses_target_catalog_and_declared_pool(
    choice_env, db_uri, monkeypatch, naming
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    agent = await create_test_agent(
        env.client,
        name="custom-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    model = "cxrouter/selected-model"
    link = {"agent": agent["id"], "model": model}
    env.settings["codexRoutePools"] = {"cxrouter": "pool-0", "official": "pool-1"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"][0][0]["links"] = [link]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex-native", [{"id": "spec-model"}], 1)
    catalogs.upsert(HOST, "acp:alternate", [{"id": model}], 1)
    env.app.state.host_model_catalog_cache_store = catalogs
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.codex_relay_route",
        lambda *args: LiveRoute("official", ("official", "krill"), time.time()),
    )
    response = await create(env, agent_id=agent["id"], harness_override="acp:alternate", **naming)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["session_choice"]["model"] == body["model_override"] == model
    assert not body.get("notes") and not body["session_choice"]["warnings"]
    assert body["session_choice"]["pool"] == "pool-0"
    assert "poolLabel" not in body["session_choice"]


@pytest.mark.asyncio
async def test_catalog_miss_preserves_configured_provider_model_with_visible_note(
    choice_env, db_uri, monkeypatch
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    env.settings["hosts"][HOST]["work"][0][0]["links"][0]["model"] = "old/example-model"
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex-native", [{"id": "new/example-model"}], time.time())
    env.app.state.host_model_catalog_cache_store = catalogs
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    response = await create(env)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["model_override"] == "old/example-model"
    assert body["notes"][0]["saved"] == "old/example-model"
    assert body["notes"][0]["outcome"] == "missing"
    assert body["session_choice"]["warnings"] and not body["session_choice"]["skipped"]


@pytest.mark.asyncio
async def test_defaults_read_failure_reaches_existing_choice_warnings(choice_env, monkeypatch):
    from omnigent.calling_defaults import load_master
    from omnigent.server.routes import _session_create_validation

    class UnavailablePreferences:
        def get(self, owner):
            raise OSError("preferences unavailable")

    async def failing_master(owner, store, **kwargs):
        return await load_master(owner, UnavailablePreferences(), **kwargs)

    monkeypatch.setattr(_session_create_validation, "load_master", failing_master)
    response = await create(choice_env)
    assert response.status_code == 201, response.text
    warnings = response.json()["session_choice"]["warnings"]
    assert len(warnings) == 1
    assert "calling defaults unavailable (storage_unavailable)" in warnings[0]
    assert "defaults" in warnings[0]


@pytest.fixture
async def quota_runner(choice_env, monkeypatch):
    import httpx

    from omnigent.server.routes import sessions

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        base_url="http://runner",
    ) as runner:
        monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=runner))
        yield choice_env


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type", ["status", "legacy-status", "error", "legacy-error", "batch-error"]
)
@pytest.mark.parametrize(
    "message,absolute_reset",
    [
        ("Individual quota reached. Resets in 132h0m26s", None),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "Provider: OpenAI Official; model: gpt-6.2-sol; cause: Codex 官方额度保护 "
            "(quota protection): 每周 (weekly): 98.00% ≥ 98%（重置 / reset: "
            "2026-11-22T03:19:03+00:00）...",
            "2026-11-22T03:19:03+00:00",
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "Provider: OpenAI Official; model: gpt-6.2-sol; cause: Codex 官方额度保护: "
            "每周 98.00% ≥ 98%（重置 2026-11-22T03:19:03Z）",
            "2026-11-22T03:19:03+00:00",
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly 98.00% ≥ 98% "
            "(reset: 2026-11-22T03:19:03Z)",
            "2026-11-22T03:19:03+00:00",
        ),
    ],
    ids=["relative", "absolute-bilingual", "absolute-chinese", "absolute-english"],
)
async def test_provider_quota_failure_blocks_pool_until_reset(
    quota_runner, monkeypatch, event_type, message, absolute_reset
):
    env = quota_runner
    clock = [time.time()]
    if absolute_reset:
        clock[0] = datetime.fromisoformat(absolute_reset).timestamp() - 3600
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: clock[0])
    first = (await create(env)).json()
    if event_type in {"status", "legacy-status"}:
        from omnigent.harnesses.antigravity_native.steps import error_message_text

        message = error_message_text(
            {
                "type": "CORTEX_STEP_TYPE_ERROR_MESSAGE",
                "status": "CORTEX_STEP_STATUS_DONE",
                "errorMessage": {"shouldShowUser": True, "error": {"userErrorMessage": message}},
            }
        )
        assert isinstance(message, str)
    data = (
        {"status": "failed", "output": message, "response_id": "quota-turn"}
        if event_type in {"status", "legacy-status"}
        else {
            "item_type": "error",
            "item_data": {"message": message, "source": "execution", "code": "native_turn_error"},
            "response_id": "quota-turn",
            "source_id": "quota-error",
        }
    )
    if event_type in {"legacy-status", "legacy-error"}:
        data.pop("response_id")
        data.pop("source_id", None)
    event = {
        "type": "external_session_status"
        if event_type in {"status", "legacy-status"}
        else "external_conversation_item",
        "data": data,
    }
    payload = [event] if event_type == "batch-error" else event
    response = await env.client.post(f"/v1/sessions/{first['id']}/events", json=payload)
    assert response.status_code == 202, response.text
    reset = (
        datetime.fromisoformat(absolute_reset).timestamp()
        if absolute_reset
        else clock[0] + 132 * 3600 + 26
    )
    env.store.set_session_live_status(first["id"], "idle")
    second = await create(env)
    assert second.status_code == 201, second.text
    choice = second.json()["session_choice"]
    assert choice["pool"] == "pool-1"
    assert choice["skipped"][0]["why"] == "stop"
    assert choice["skipped"][0]["until"] == reset

    named = await create(
        env,
        agent_id=env.agents[0]["id"],
        model_override="test-model",
        choice_reason="specific need",
    )
    assert named.status_code == 409, named.text
    assert named.json()["detail"]["code"] == "agent_stopped"
    assert named.json()["detail"]["reset"] == reset

    clock[0] += 30
    if absolute_reset:
        from omnigent.server.session_choice import state_for

        class NoDeadlineRewrite(dict[tuple[str, str], float]):
            def __setitem__(self, key: tuple[str, str], value: float) -> None:
                raise AssertionError("replayed refusal rewrote the absolute deadline")

        state = state_for(env.app)
        route = first["session_choice"]["poolRoute"]
        hold = state.route_holds.get(RESERVED_USER_LOCAL, route)
        assert hold is not None
        assert hold.until == reset
        assert state.exhausted == {}
        state.exhausted = NoDeadlineRewrite(state.exhausted)

        def guard_record(*args, **kwargs):
            raise AssertionError("replayed refusal rewrote the absolute deadline")

        monkeypatch.setattr(state.route_holds, "record", guard_record)
    replay = await env.client.post(f"/v1/sessions/{first['id']}/events", json=payload)
    assert replay.status_code == 202, replay.text
    env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    held = await create(env)
    assert held.status_code == 409, held.text
    assert held.json()["detail"]["code"] == "session_choice_ask"
    assert held.json()["detail"]["clears_at"] == reset
    clock[0] = reset
    replay = await env.client.post(f"/v1/sessions/{first['id']}/events", json=payload)
    assert replay.status_code == 202, replay.text
    recovered = await create(env)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["outcome"] == "pick"
    assert recovered.json()["session_choice"]["pool"] == "pool-0"


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["external_session_status", "external_conversation_item"])
@pytest.mark.parametrize("primary_quota", ["exhausted", "reserve"])
async def test_codex_reviewer_quota_does_not_close_secondary_drain(
    quota_runner, monkeypatch, event_type, primary_quota
):
    from omnigent.server.session_choice import state_for
    from tests.server.test_agent_quota import usage_report

    env = quota_runner
    env.settings["codexRoutePools"] = {
        "route-primary": "pool-primary",
        "route-secondary-alt": "pool-secondary",
    }
    owner = RESERVED_USER_LOCAL
    reset = datetime.fromisoformat("2026-11-22T03:19:03+00:00").timestamp()
    now = reset - 3600
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: now)
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex",
    )
    agent = env.agents[0]["id"]
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "links": [
                    {
                        "agent": agent,
                        "model": "gpt-small",
                        "meter": "pool-primary",
                        "effort": "high",
                    },
                    {
                        "agent": agent,
                        "model": "route-secondary-alt/gpt-small",
                        "effort": "high",
                        "fallbackMode": "drain",
                    },
                ]
            }
        ]
    ]
    env.settings["limits"]["pool-primary"] = {
        "reserve": {"mode": "total", "window": "7d", "pct": 4}
    }
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    state = state_for(env.app)
    if primary_quota == "exhausted":
        state.exhausted[(owner, "pool-primary")] = reset
    else:
        quota = usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {"id": "7d", "percent_used": 98, "window_minutes": 10080, "resets_at": reset}
            ],
        )
        env.app.state.agent_quota_service.report_account(owner, "pool-primary", quota, now=now)

    fallback = await create(env)
    assert fallback.status_code == 201, fallback.text
    child = fallback.json()
    assert child["session_choice"]["pool"] == "pool-secondary"
    assert child["session_choice"]["skipped"][0]["why"] == primary_quota
    drain = env.prefs.session_choice_snapshot(owner).locks
    assert [lock.pool for lock in drain.values()] == ["pool-secondary"]
    exhausted = state.exhausted.copy()

    async def report(message, response_id):
        if event_type == "external_session_status":
            data = {"status": "failed", "output": message}
        else:
            data = {
                "item_type": "error",
                "item_data": {
                    "message": message,
                    "source": "execution",
                    "code": "native_turn_error",
                },
                "source_id": response_id,
            }
        posted = await env.client.post(
            f"/v1/sessions/{child['id']}/events",
            json={"type": event_type, "data": {**data, "response_id": response_id}},
        )
        assert posted.status_code == 202, posted.text

    # Keep the nested CC Switch refusal from the runner error while omitting session metadata.
    await report(
        "Error: sub-agent turn failed: inner executor error: This content was flagged for "
        "possible cybersecurity risk; approval review failed: unexpected status 403 Forbidden: "
        "CC Switch local proxy failed while handling Codex endpoint /responses. "
        "Provider: OpenAI Official; model: codex-auto-review; cause: Codex 官方额度保护 "
        "(quota protection): 每周 (weekly): 98.00% ≥ 98%（重置 / reset: "
        "2026-11-22T03:19:03+00:00）",
        "reviewer-error",
    )
    assert (owner, "pool-secondary") not in state.exhausted
    assert state.exhausted == exhausted
    assert env.prefs.session_choice_snapshot(owner).locks == drain

    following = await create(env)
    assert following.status_code == 201, following.text
    assert following.json()["session_choice"]["pool"] == "pool-secondary"

    await report("Individual quota reached. Resets in 20m", "model-error")
    hold = state.route_holds.get(owner, child["session_choice"]["poolRoute"])
    assert hold is not None
    assert hold.until == now + 1200
    assert state.exhausted == exhausted
    assert not env.prefs.session_choice_snapshot(owner).locks
    held = await create(env)
    assert held.status_code == 409, held.text
    assert held.json()["detail"]["code"] == "session_choice_ask"
    assert held.json()["detail"]["clears_at"] == now + 1200


@pytest.mark.asyncio
async def test_assistant_fallback_is_not_a_provider_quota_rejection(quota_runner):
    from omnigent.entities import MessageData, NewConversationItem

    env = quota_runner
    child = (await create(env)).json()
    env.store.append(
        child["id"],
        [
            NewConversationItem(
                type="message",
                response_id="echo-turn",
                data=MessageData(
                    role="assistant",
                    agent="example",
                    content=[
                        {
                            "type": "output_text",
                            "text": "Individual quota reached. Resets in 1h",
                        }
                    ],
                ),
            )
        ],
    )
    failed = await env.client.post(
        f"/v1/sessions/{child['id']}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "failed", "response_id": "echo-turn"},
        },
    )
    assert failed.status_code == 202, failed.text
    env.store.set_session_live_status(child["id"], "idle")
    response = await create(env)
    assert response.status_code == 201, response.text
    assert response.json()["session_choice"]["pool"] == "pool-0"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "message"),
    [
        (
            "error",
            "Error: sub-agent turn failed: inner executor error: ACP subprocess closed "
            "stdout; AG ACP stderr: agrouter: no AG account ready (account=none)",
        ),
        ("status", '{"error":{"message":"server_busy"}}'),
        ("status", "Selected model is at capacity. Please retry later."),
    ],
    ids=["ag-acp-result", "relay-busy", "codex-capacity"],
)
async def test_capacity_failure_cools_pool_until_next_pick(
    quota_runner, choice_settings_client, monkeypatch, event_type, message
):
    from omnigent.server.session_choice import POOL_COOLDOWN_SECONDS, state_for

    env = quota_runner
    owner = RESERVED_USER_LOCAL
    clock = [time.time()]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: clock[0])
    first = (await create(env)).json()
    assert first["session_choice"]["pool"] == "pool-0"

    data = (
        {"status": "failed", "output": message, "response_id": "busy-turn"}
        if event_type == "status"
        else {
            "item_type": "error",
            "item_data": {
                "message": message,
                "source": "execution",
                "code": "subagent_result",
            },
            "source_id": "busy-error",
        }
    )
    response = await env.client.post(
        f"/v1/sessions/{first['id']}/events",
        json={
            "type": "external_session_status"
            if event_type == "status"
            else "external_conversation_item",
            "data": data,
        },
    )
    assert response.status_code == 202, response.text
    state = state_for(env.app)
    until = clock[0] + POOL_COOLDOWN_SECONDS
    assert state.cooldowns[(owner, "pool-0")] == until
    # The cooldown is readable, and it is not the saved document.
    read = await choice_settings_client.get(CHOICE_URL)
    assert read.status_code == 200, read.text
    assert read.json()["cooldowns"] == {"pool-0": until}

    env.store.set_session_live_status(first["id"], "idle")
    second = await create(env)
    assert second.status_code == 201, second.text
    choice = second.json()["session_choice"]
    assert choice["pool"] == "pool-1"
    assert choice["skipped"][0]["why"] == "cooldown"
    assert choice["skipped"][0]["until"] == until

    clock[0] = until + 1
    assert (await choice_settings_client.get(CHOICE_URL)).json()["cooldowns"] == {}
    env.store.set_session_live_status(second.json()["id"], "idle")
    third = await create(env)
    assert third.status_code == 201, third.text
    assert third.json()["session_choice"]["pool"] == "pool-0"
    if event_type == "error":
        event = {"type": "external_conversation_item", "data": data}
        events_url = f"/v1/sessions/{first['id']}/events"
        replay = await env.client.post(events_url, json=event)
        assert replay.status_code == 202 and replay.json()["replayed"]
        assert (await choice_settings_client.get(CHOICE_URL)).json()["cooldowns"] == {}
        data["source_id"] = "another-dispatch"
        repeated = await env.client.post(events_url, json=event)
        assert repeated.status_code == 202 and not repeated.json()["replayed"]
        assert (await choice_settings_client.get(CHOICE_URL)).json()["cooldowns"] == {
            "pool-0": clock[0] + POOL_COOLDOWN_SECONDS
        }
        del data["source_id"]
        clock[0] += 1
        unkeyed = await env.client.post(events_url, json=event)
        assert unkeyed.status_code == 202, unkeyed.text
        unkeyed_until = clock[0] + POOL_COOLDOWN_SECONDS
        clock[0] += 5
        unkeyed_retry = await env.client.post(events_url, json=event)
        assert unkeyed_retry.status_code == 202, unkeyed_retry.text
        assert (await choice_settings_client.get(CHOICE_URL)).json()["cooldowns"] == {
            "pool-0": unkeyed_until
        }


@pytest.mark.asyncio
async def test_capacity_report_does_not_consume_the_same_turns_quota_receipt(quota_runner):
    from omnigent.server.session_choice import state_for

    env = quota_runner
    child = (await create(env)).json()
    path = f"/v1/sessions/{child['id']}/events"
    item = await env.client.post(
        path,
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "error",
                "item_data": {
                    "source": "execution",
                    "code": "native_turn_error",
                    "message": "server_busy",
                },
                "response_id": "busy-turn",
            },
        },
    )
    assert item.status_code == 202, item.text
    status = await env.client.post(
        path,
        json={
            "type": "external_session_status",
            "data": {
                "status": "failed",
                "output": "Individual quota reached. Resets in 1h",
                "response_id": "busy-turn",
            },
        },
    )
    assert status.status_code == 202, status.text
    state = state_for(env.app)
    key = (RESERVED_USER_LOCAL, "pool-0")
    hold = state.route_holds.get(RESERVED_USER_LOCAL, child["session_choice"]["poolRoute"])
    assert hold is not None and hold.until is not None
    assert hold.until > state.cooldowns[key]
    assert state.exhausted == {}
    after = (await create(env)).json()["session_choice"]
    assert after["pool"] == "pool-1"
    assert after["skipped"][0]["why"] == "stop"
    assert after["skipped"][0]["until"] == hold.until


@pytest.mark.asyncio
async def test_bound_failed_turn_creates_one_visible_cancellable_quota_wait(
    quota_runner, monkeypatch
):
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.quota_resume import LABEL, QuotaCut, QuotaResumes

    env = quota_runner
    resumes = QuotaResumes(env.store)
    monkeypatch.setattr(env.app.state, "quota_resumes", resumes, raising=False)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._resolve_harness",
        lambda *args, **kwargs: "antigravity-native",
    )
    env.prefs.patch_namespace(RESERVED_USER_LOCAL, "child_idle", {"quotaReportToMother": False})
    child = (await create(env)).json()
    sid = child["id"]
    binding = "test-quota-resume-runner"
    env.store.clear_runner_id(sid)
    assert env.store.set_runner_id(sid, token_bound_runner_id(binding))
    event = {
        "type": "external_session_status",
        "data": {
            "status": "failed",
            "response_id": "quota-stop",
            "output": "Individual quota reached. Resets in 1h",
            "quota_observed_at": time.time(),
        },
    }
    try:
        for _ in range(2):
            response = await env.client.post(
                f"/v1/sessions/{sid}/events",
                json=event,
                headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
            )
            assert response.status_code == 202, response.text
        cut = QuotaCut.read(env.store.get_conversation(sid).labels[LABEL])
        assert cut is not None and cut.phase == "waiting"
        assert len(resumes.timers) == 1
        stale = {
            **event,
            "data": {
                **event["data"],
                "response_id": "old-quota-stop",
                "quota_observed_at": time.time() - 600,
            },
        }
        response = await env.client.post(
            f"/v1/sessions/{sid}/events",
            json=stale,
            headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
        )
        assert response.status_code == 202
        assert QuotaCut.read(env.store.get_conversation(sid).labels[LABEL]) == cut
        snapshots = await env.client.get(f"/v1/sessions/{sid}")
        assert snapshots.status_code == 200, snapshots.text
        assert snapshots.json()["last_task_error"]["input_stable_id"] == cut.id
        response = await env.client.post(
            f"/v1/sessions/{sid}/quota-resume/cancel", params={"expected": cut.id}
        )
        assert response.status_code == 200 and response.json() == {"cancelled": True}
        assert QuotaCut.read(env.store.get_conversation(sid).labels[LABEL]).phase == "cancelled"
        assert not env.store.list_pending_inputs(sid)
        snapshot = await env.client.get(f"/v1/sessions/{sid}")
        assert snapshot.json()["last_task_error"]["message"] == "Automatic continuation cancelled."
    finally:
        await resumes.shutdown()


@pytest.mark.asyncio
async def test_quota_unproven_timestamp_on_verified_current_turn_closes_without_scheduling_reset(
    quota_runner, monkeypatch
) -> None:
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.quota_resume import LABEL, QuotaCut, QuotaResumes

    env = quota_runner
    resumes = QuotaResumes(env.store)
    monkeypatch.setattr(env.app.state, "quota_resumes", resumes, raising=False)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._resolve_harness",
        lambda *args, **kwargs: "antigravity-native",
    )
    child = (await create(env)).json()
    sid = child["id"]
    binding = "test-quota-unproven-runner"
    env.store.clear_runner_id(sid)
    assert env.store.set_runner_id(sid, token_bound_runner_id(binding))
    try:
        running = {
            "type": "external_session_status",
            "data": {"status": "running", "response_id": "agy-route:turn-1"},
        }
        r_run = await env.client.post(
            f"/v1/sessions/{sid}/events",
            json=running,
            headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
        )
        assert r_run.status_code == 202, r_run.text
        snap_run = await env.client.get(f"/v1/sessions/{sid}")
        assert snap_run.status_code == 200 and snap_run.json()["status"] == "running"
        failed = {
            "type": "external_session_status",
            "data": {
                "status": "failed",
                "response_id": "agy-route:turn-1",
                "output": "Individual quota reached. Resets in 1h",
                "quota_observed_at": 0.0,
            },
        }
        r_fail = await env.client.post(
            f"/v1/sessions/{sid}/events",
            json=failed,
            headers={RUNNER_TUNNEL_TOKEN_HEADER: binding},
        )
        assert r_fail.status_code == 202, r_fail.text
        snap = await env.client.get(f"/v1/sessions/{sid}")
        assert snap.status_code == 200, snap.text
        assert snap.json()["status"] == "failed"
        assert QuotaCut.read(env.store.get_conversation(sid).labels.get(LABEL)) is None
        assert not resumes.timers
    finally:
        await resumes.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "host_owner", "age", "expected_pool"),
    [
        ("test-model", RESERVED_USER_LOCAL, 0, "pool-0"),
        ("cxrouter/test-model", RESERVED_USER_LOCAL, 0, "pool-1"),
        ("krill/test-model", RESERVED_USER_LOCAL, 0, "pool-0"),
        ("cxrouter/test-model", "another-owner", 0, "pool-0"),
        ("cxrouter/test-model", RESERVED_USER_LOCAL, 151, "pool-0"),
    ],
)
async def test_pool_label_follows_the_relay_live_route(
    choice_env, monkeypatch, model, host_owner, age, expected_pool
):
    from omnigent.host.cxrouter_live_route import LiveRoute

    env = choice_env
    owner = RESERVED_USER_LOCAL
    link = env.settings["hosts"][HOST]["work"][0][0]["links"][0]
    codex = await create_test_agent(
        env.client,
        name="relay-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    link["agent"] = codex["id"]
    link["model"] = model
    env.settings["codexRoutePools"] = {
        "cxrouter": "pool-0",
        "krill": "pool-0",
        "official": "pool-1",
    }
    saved = env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    assert saved is not None
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda host: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=host_owner,
                    codex_relay_route=(
                        time.monotonic() - age,
                        LiveRoute("official", ("official", "krill"), time.time()),
                    ),
                )
                if host == HOST
                else None
            ),
        ),
    )
    created = await create(env)
    assert created.status_code == 201, created.text
    choice = created.json()["session_choice"]
    assert choice["pool"] == expected_pool
    assert "poolLabel" not in choice


@pytest.mark.asyncio
async def test_shared_editor_cannot_exhaust_owners_pool(auth_app, auth_client):
    from omnigent.db.db_models import workspace_scope
    from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, resolve_auth_header
    from omnigent.server.session_choice import state_for

    store = auth_app.state.conversation_store
    permissions = auth_app.state.permission_store
    session = store.create_conversation(labels={CHOICE_LABEL: json.dumps({"pool": "pool-0"})})
    owner, editor = "owner@example.test", "editor@example.test"
    for user, level in ((owner, LEVEL_OWNER), (editor, LEVEL_EDIT)):
        permissions.ensure_user(user)
        permissions.grant(user, session.id, level)
    event = {
        "type": "external_session_status",
        "data": {
            "status": "failed",
            "response_id": "quota-turn",
            "output": "Individual quota reached. Resets in 1h",
        },
    }
    for actor in (editor, owner):
        response = await auth_client.post(
            f"/v1/sessions/{session.id}/events",
            json=event,
            headers={resolve_auth_header(): actor},
        )
        assert response.status_code == 202, response.text
        readings = state_for(auth_app).quota_readings(owner, {}, time.time())
        assert ("pool-0" in readings) is (actor == owner)
    with workspace_scope(42):
        assert not state_for(auth_app).quota_readings(owner, {}, time.time())


@pytest.mark.asyncio
async def test_creates_select_before_project_defaults_and_admit_in_parallel(choice_env):
    env = choice_env
    one, two = await asyncio.gather(create(env), create(env))
    assert one.status_code == two.status_code == 201, (one.text, two.text)
    choices = [one.json(), two.json()]
    assert {item["session_choice"]["pool"] for item in choices} == {"pool-0", "pool-1"}
    first = next(item for item in choices if item["session_choice"]["pool"] == "pool-0")
    conv = env.store.get_conversation(first["id"])
    assert holds_slot(conv, time.time())
    assert choice_record(conv)["pool"] == "pool-0"
    assert all(len(value) <= 256 for value in conv.labels.values())
    snapshot = await env.client.get(f"/v1/sessions/{conv.id}")
    assert snapshot.json()["session_choice"]["pool"] == "pool-0"
    env.store.set_session_live_status(conv.id, "idle")
    assert SLOT_LABEL not in env.store.get_conversation(conv.id).labels


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["named_no_reason", "choice_reason", "user_named", "legacy"])
async def test_named_precedence_and_old_runner(choice_env, mode):
    env = choice_env
    body = {"agent_id": env.agents[1]["id"]}
    if mode == "choice_reason":
        body["choice_reason"] = "The task needs this agent"
    elif mode == "user_named":
        body["user_named"] = True
    if mode == "legacy":
        response = await env.client.post(
            "/v1/sessions", json={"parent_session_id": env.parent.id, **body}
        )
    else:
        response = await create(env, **body)
    assert response.status_code == 201, response.text
    result = response.json()
    expected = env.agents[0 if mode == "named_no_reason" else 1]["id"]
    assert result["agent_id"] == expected
    assert bool(result.get("session_choice")) == (mode != "legacy")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,model,effort",
    [
        ({}, "configured-default", "medium"),
        ({"work_type": "work"}, "first-named-link", "low"),
        ({"work_type": "work", "reasoning_effort": "high"}, "first-named-link", "high"),
        (
            {"model_override": "explicit-model", "reasoning_effort": "high"},
            "explicit-model",
            "high",
        ),
    ],
)
async def test_named_create_uses_first_link_for_requested_or_default_work_type(
    choice_env, overrides, model, effort
):
    env = choice_env
    agent = env.agents[1]["id"]
    env.settings["hosts"][HOST]["work"][0][0]["links"].append(
        {"agent": agent, "model": "first-named-link", "effort": "low", "meter": "pool-first"}
    )
    env.settings["workTypes"].append({"id": "default", "label": "Configured default"})
    env.settings["defaultWorkType"] = "default"
    env.settings["hosts"][HOST]["default"] = [
        [{"links": [{"agent": agent, "model": "configured-default", "effort": "medium"}]}]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "parent_session_id": env.parent.id,
            "agent_id": agent,
            "choice_reason": "The task needs this agent",
            **overrides,
        },
    )
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["agent_id"] == agent
    assert result["model_override"] == result["session_choice"]["model"] == model
    assert result["reasoning_effort"] == result["session_choice"]["effort"] == effort
    if model == "first-named-link":
        assert result["session_choice"]["pool"] == "pool-first"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_model_less_link", [False, True])
async def test_named_create_requires_model_in_host_work_chain(choice_env, has_model_less_link):
    env = choice_env
    agent = env.agents[1]["id"]
    env.settings["hosts"][HOST]["work"].pop()
    if has_model_less_link:
        env.settings["hosts"][HOST]["work"][0][0]["links"].append({"agent": agent})
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await create(env, agent_id=agent, user_named=True)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == {
        "code": "session_choice_ask",
        "agent": agent,
        "host": HOST,
        "work_type": "work",
        "reason": "No model on the named agent's first matching link. Pass model explicitly.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, "second-model", "absent-model"])
async def test_automatic_create_honors_explicit_options_or_refuses_model(choice_env, model):
    env = choice_env
    env.settings["hosts"][HOST]["work"][0][0]["links"][0]["effort"] = "low"
    env.settings["hosts"][HOST]["work"][1][0]["links"][0]["model"] = "second-model"
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await create(env, model_override=model, reasoning_effort="high")
    if model == "absent-model":
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "session_choice_ask"
        assert "absent-model" in detail["reason"]
        return
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["agent_id"] == env.agents[int(model is not None)]["id"]
    assert result["model_override"] == result["session_choice"]["model"] == (model or "test-model")
    assert result["reasoning_effort"] == result["session_choice"]["effort"] == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [False, True])
async def test_automatic_create_maps_effort_to_nearest_supported_harness_level(choice_env, strict):
    response = await create(choice_env, reasoning_effort="none", require_work_type=strict)
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["reasoning_effort"] == result["session_choice"]["effort"] == "low"
    assert choice_env.store.get_conversation(result["id"]).reasoning_effort == "low"
    warnings = result["session_choice"]["warnings"]
    assert any("none" in warning and "mapped to low" in warning for warning in warnings), warnings


async def _acp_effortless_choice_link(env, db_uri, name):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    agent = await create_test_agent(
        env.client,
        name=name,
        executor={"type": "omnigent", "config": {"harness": "acp:example"}},
        include_llm=False,
    )
    model = "effortless-acp-model"
    link = {"agent": agent["id"], "model": model, "meter": "pool-0"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"][0][0]["links"] = [link]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "acp:example", [{"id": model, "efforts": []}], int(time.time()))
    env.app.state.host_model_catalog_cache_store = catalogs
    return agent["id"], model


@pytest.mark.asyncio
async def test_automatic_create_ignores_effort_when_acp_model_advertises_none(choice_env, db_uri):
    env = choice_env
    _, model = await _acp_effortless_choice_link(env, db_uri, "acp-effortless-auto")

    response = await create(env, reasoning_effort="high")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["model_override"] == model
    assert body["reasoning_effort"] is None
    choice = body["session_choice"]
    assert choice.get("effort") is None
    assert env.store.get_conversation(body["id"]).reasoning_effort is None
    warnings = choice["warnings"]
    assert any(
        "ignored" in warning and "high" in warning and model in warning for warning in warnings
    ), warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "persistent"])
async def test_named_create_rejects_effort_when_acp_model_advertises_none(
    choice_env, db_uri, effort
):
    env = choice_env
    agent_id, model = await _acp_effortless_choice_link(env, db_uri, "acp-effortless-named")

    response = await create(
        env,
        agent_id=agent_id,
        model_override=model,
        user_named=True,
        reasoning_effort=effort,
    )

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert model in detail
    lowered = detail.lower()
    assert "no supported" in lowered and "level" in lowered


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_choice_effort_uses_destination_levels(choice_env, db_uri, monkeypatch, managed):
    from omnigent.server.routes import sandbox_inference
    from omnigent.server.schemas import ProjectSessionCreateRequest
    from omnigent.server.session_choice_runtime import admit_create

    env = choice_env
    _, model = await _acp_effortless_choice_link(env, db_uri, "acp-destination")
    if not managed:
        monkeypatch.setattr(
            sandbox_inference,
            "inherited_inference_snapshot",
            AsyncMock(return_value={"id": "saved"}),
        )
    destination = AsyncMock(return_value={"models": [{"id": model, "efforts": ["medium"]}]})
    monkeypatch.setattr(sandbox_inference, "model_destination_catalog", destination)
    body = ProjectSessionCreateRequest(
        parent_session_id=env.parent.id,
        work_type="work",
        reasoning_effort="high",
        **({"host_type": "managed"} if managed else {}),
    )
    async with admit_create(env.app, body, env.parent, None) as selection:
        assert selection.body.model_override == model
        assert selection.body.reasoning_effort == "medium"
        assert any("mapped to medium" in warning for warning in selection.choice.warnings)
    assert destination.await_args.kwargs["managed"] is managed
    assert destination.await_args.kwargs["snapshot"] == (None if managed else {"id": "saved"})

    links = env.settings["hosts"][HOST]["work"][0][0]["links"]
    links.append({**links[0], "model": "other-model"})
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    destination.return_value["models"].append({"id": "other-model", "efforts": ["high"]})
    strict = body.model_copy(update={"agent_id": links[0]["agent"], "require_work_type": True})
    async with admit_create(env.app, strict, env.parent, None) as selection:
        assert selection.body.model_override == "other-model"
        assert selection.body.reasoning_effort == "high"


@pytest.mark.asyncio
async def test_choice_effort_unbound_child_uses_host_catalog(choice_env, db_uri, monkeypatch):
    from omnigent.server.routes import sandbox_inference

    env = choice_env
    _, model = await _acp_effortless_choice_link(env, db_uri, "acp-unbound")
    env.app.state.host_model_catalog_cache_store.upsert(
        HOST, "acp:example", [{"id": model, "efforts": ["medium"]}], time.time()
    )
    monkeypatch.setattr(
        sandbox_inference, "inherited_inference_snapshot", AsyncMock(return_value={})
    )
    response = await create(env, reasoning_effort="high")
    assert response.status_code == 201, response.text
    assert response.json()["reasoning_effort"] == "medium"


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_persistent_effort_follows_destination_not_host(
    choice_env, db_uri, monkeypatch, supported
):
    from omnigent.server.routes import sandbox_inference
    from omnigent.server.schemas import ProjectSessionCreateRequest
    from omnigent.server.session_choice_runtime import admit_create
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    def catalog(available):
        levels = ["medium", "persistent"] if available else ["medium"]
        return [{"id": "test-model", "supportedReasoningEfforts": levels}]

    env = choice_env
    store = HostModelCatalogCacheStore(db_uri)
    store.upsert(HOST, "codex-native", catalog(not supported), time.time())
    env.app.state.host_model_catalog_cache_store = store
    monkeypatch.setattr(
        sandbox_inference,
        "model_destination_catalog",
        AsyncMock(return_value={"models": catalog(supported)}),
    )
    body = ProjectSessionCreateRequest(
        parent_session_id=env.parent.id,
        host_type="managed",
        harness_override="codex-native",
        work_type="work",
        reasoning_effort="persistent",
    )
    async with admit_create(env.app, body, env.parent, None) as selection:
        assert selection.body.reasoning_effort == ("persistent" if supported else None)
        if not supported:
            assert any("persistent ignored" in warning for warning in selection.choice.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "named,old_provider,new_provider,accepted",
    [
        (False, "old", "new", True),
        (True, "old", "new", True),
        (False, "route-primary", "route-secondary", False),
    ],
)
async def test_explicit_create_resolves_a_registered_model_alias(
    choice_env, db_uri, monkeypatch, named, old_provider, new_provider, accepted
):
    from omnigent.models.model_reference import ALIASES_NAMESPACE
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    env.settings["codexRoutePools"] = {
        "route-primary": "pool-primary",
        "route-secondary": "pool-secondary",
    }
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL, ALIASES_NAMESPACE, {"pairs": [[old_provider, new_provider]]}
    )
    requested_model = f"{old_provider}/example"
    launch_model = f"{new_provider}/example"
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex-native", [{"id": launch_model}], int(time.time()))
    env.app.state.host_model_catalog_cache_store = catalogs
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    env.settings["hosts"][HOST]["work"][0][0]["links"][0]["model"] = launch_model
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    args = {"agent_id": env.agents[0]["id"], "choice_reason": "Specific task"} if named else {}
    response = await create(env, **args, model_override=requested_model, reasoning_effort="high")
    if not accepted:
        assert response.status_code == 409, response.text
        assert requested_model in response.json()["detail"]["reason"]
        return
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["model_override"] == result["session_choice"]["model"] == launch_model
    assert result["reasoning_effort"] == "high"


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [False, True])
async def test_explicit_create_persists_effort_alias_for_selected_harness(
    choice_env, monkeypatch, named
):
    env = choice_env
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "openai-agents",
    )
    args = {"agent_id": env.agents[0]["id"], "choice_reason": "Specific task"} if named else {}
    response = await create(env, **args, model_override="test-model", reasoning_effort="ultra")
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["reasoning_effort"] == result["session_choice"]["effort"] == "xhigh"
    assert result["session_choice"]["effortSource"] == "explicit"
    assert env.store.get_conversation(result["id"]).reasoning_effort == "xhigh"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "foreign"])
async def test_create_skips_an_unbindable_agent_before_choosing_next(choice_env, invalid):
    env = choice_env
    bad_id = "f" * 32
    if invalid == "foreign":
        env.app.state.agent_store.create_user_agent(
            bad_id, "foreign", "test:///bundle", "other@example.test"
        )
    env.settings["hosts"][HOST]["work"][0][0]["links"].insert(0, {"agent": bad_id})
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await create(env)
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == env.agents[0]["id"]
    assert response.json()["session_choice"]["skipped"][0]["why"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "spec_model", "refused"),
    [
        ("gemini-example", None, True),
        ("claude-example", None, False),
        (None, None, True),
        # A link without a model launches on the spec's model; a Databricks
        # gateway id launches with none, so the launcher's default decides.
        (None, "claude-example", False),
        (None, "databricks-claude-example", True),
        # The spawn forwards a Unity Catalog id, so its own prefix decides.
        (None, "system.ai.claude-example", False),
    ],
)
async def test_work_type_create_passes_over_a_link_its_launcher_cannot_admit(
    choice_env, model, spec_model, refused
):
    from omnigent.host.frames import HARNESS_ADMISSION_MAX_AGE_S, HarnessAdmission, HostHelloFrame

    env = choice_env
    executor = {"type": "omnigent", "config": {"harness": "ag-acp"}}
    if spec_model is not None:
        executor["model"] = spec_model
    launched = await create_test_agent(
        env.client, name="choice-launched", include_llm=False, executor=executor
    )
    link = {"agent": launched["id"], "model": model, "meter": "launcher-budget"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"][0][0]["links"] = [link]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    conn = env.app.state.host_registry.register(
        HOST, AsyncMock(), HostHelloFrame("test", 1, "sample-host"), RESERVED_USER_LOCAL
    )
    full = HarnessAdmission(
        default=False,
        models={"gemini-": False, "claude-": True, "databricks-": True, "system.ai.": True},
    )
    conn.harness_admission = (time.monotonic(), {"ag-acp": full})

    response = await create(env)
    assert response.status_code == 201, response.text
    body = response.json()
    if refused:
        assert body["agent_id"] == env.agents[1]["id"], body["session_choice"]
        assert body["session_choice"]["skipped"][0]["why"] == "launcher_not_ready"
    else:
        assert body["agent_id"] == launched["id"], body["session_choice"]

    # A launcher with capacity again, a report too old to trust, a report for
    # another harness and one from a host another user owns all admit the link.
    for sample, owner in (
        ((time.monotonic(), {"ag-acp": HarnessAdmission(default=True, models={})}), None),
        ((time.monotonic() - HARNESS_ADMISSION_MAX_AGE_S, {"ag-acp": full}), None),
        ((time.monotonic(), {"codex": full}), None),
        ((time.monotonic(), {"ag-acp": full}), "another-user"),
    ):
        conn.harness_admission = sample
        conn.owner = owner or RESERVED_USER_LOCAL
        response = await create(env)
        assert response.status_code == 201, response.text
        assert response.json()["agent_id"] == launched["id"], response.json()["session_choice"]


@pytest.mark.asyncio
@pytest.mark.parametrize("default_model", [False, True])
@pytest.mark.parametrize("schema_version", [1, 2])
async def test_named_reason_checks_cap_but_user_can_override(
    choice_env, default_model, schema_version
):
    env = choice_env
    if default_model:
        model = env.agents[0]["name"]
        env.settings["presets"][0]["links"][0]["model"] = model
        env.settings["hosts"][HOST]["work"][0][0]["links"][0]["model"] = model
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
    if schema_version == 2:
        model = env.agents[0]["name"] if default_model else "test-model"
        save_rules(
            env, [{"id": "scoped", "agent": env.agents[0]["id"], "model": model, "maxRunning": 1}]
        )
    first = await create(env)
    assert first.status_code == 201, first.text
    named = {
        "agent_id": env.agents[0]["id"],
        "model_override": "test-model",
        "choice_reason": "specific need",
    }
    if default_model:
        named.pop("model_override")
    refused = await create(env, **named)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "agent_busy"
    if schema_version == 2:
        detail = refused.json()["detail"]
        assert detail["savedRevision"] == env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        assert detail["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "scoped"
        assert detail["effectiveLimits"]["maxRunning"]["runningCount"] == 1
    allowed = await create(env, **{**named, "user_named": True, "reasoning_effort": "high"})
    assert allowed.status_code == 201, allowed.text


@pytest.mark.asyncio
@pytest.mark.parametrize("link_cap", [None, 2])
async def test_named_chain_keeps_own_cap_or_inherits_legacy_same_pool_cap(
    choice_env, monkeypatch, link_cap
):
    env = choice_env
    agent = env.agents[0]["id"]
    model = "gpt-example"
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model", lambda *a, **kw: model
    )
    env.settings["presets"][0]["links"] = [
        {"agent": agent, "model": model, "maxRunning": 1, "effort": "high"}
    ]
    link = {"agent": agent, "model": model, "effort": "high"}
    if link_cap is not None:
        link["maxRunning"] = link_cap
    env.settings["hosts"][HOST]["work"][0] = [{"links": [link]}]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    named = {"agent_id": agent, "choice_reason": "Specific task"}
    response = await create(env, **named)
    if link_cap is not None:
        assert response.status_code == 201, response.text
        assert response.json()["session_choice"]["maxRunning"] == link_cap
    else:
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "agent_busy"
        assert response.json()["detail"]["running"] == [first.json()["id"]]
        user_named = await create(env, **named, user_named=True, reasoning_effort="high")
        assert user_named.status_code == 201, user_named.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["primary", "swap", "ambiguous", "pin", "strict_pin"])
async def test_host_hold_defers_exclusions_until_release(
    drain_choice_env, monkeypatch, db_uri, mode
):
    from omnigent.server.session_choice import state_for
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    state = state_for(env.app)
    clock = [time.time()]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: clock[0])
    options = {}
    if mode in {"swap", "ambiguous"}:
        links = env.settings["hosts"][HOST]["work"][0][0]["links"]
        links.append({**links[1], "meter": "pool-2", "model": "second-fallback"})
        env.prefs.replace_session_choice(
            owner, env.settings, env.prefs.session_choice(owner)["revision"]
        )
    if mode in {"pin", "strict_pin"}:
        projects = env.app.state.project_store or SqlAlchemyProjectStore(db_uri)
        env.app.state.project_store = projects
        project = projects.create(
            "e" * 32, "Pinned", None, {"orchestration": {"session_choice": {"pin": "p0"}}}
        )
        options = {"project_id": project.id, "require_work_type": mode == "strict_pin"}
    state.exhausted[owner, "pool-0"] = clock[0] + 1800
    first = await create(env)
    assert first.status_code == 201, first.text
    if mode == "ambiguous":
        # The same admitted fallback can come from either weighted row.
        env.settings["hosts"][HOST]["work"][0].append(
            {"links": [{**links[0], "model": "other-primary"}, links[2]]}
        )
        env.prefs.replace_session_choice(
            owner, env.settings, env.prefs.session_choice(owner)["revision"]
        )
    if mode not in {"swap", "ambiguous"}:
        state.exhausted.clear()
    old = env.prefs.session_choice_snapshot(owner).locks
    assert [lock.pool for lock in old.values()] == ["pool-1"]
    env.app.state.system_status = SimpleNamespace(
        queue_enabled=lambda _workspace: True,
        host_load=lambda *_args: {
            "level": "new_session_hold",
            "load_per_core": 6,
            "lines": {"heavy": 4, "new_session": 5},
        },
    )
    result = await create(env, exclude=["pool-1"], **options)
    assert result.status_code == 201, result.text
    child_id = result.json()["id"]
    held = env.store.get_conversation(child_id)
    assert held.labels[SLOT_LABEL].startswith("queued@")
    assert choice_record(held)["exclude"] == ["pool-1"]
    assert not state.cooldowns
    assert env.prefs.session_choice_snapshot(owner).locks == old

    clock[0] += 701
    env.app.state.system_status = None
    queue = HostLoadQueue(env.store)
    start = AsyncMock()
    monkeypatch.setattr(queue, "_start", start)
    monkeypatch.setattr(
        env.app.state.host_load_inputs, "deliver_session", AsyncMock(return_value=0)
    )
    assert await queue.release(env.app, child_id, HOST)
    deadline = clock[0] + 600
    assert state.cooldowns[owner, "pool-1"] == deadline
    locks = env.prefs.session_choice_snapshot(owner).locks
    if mode == "swap":
        assert locks.keys() == old.keys()
        assert next(iter(locks.values())).pool == "pool-2"
    elif mode in {"pin", "ambiguous"}:
        assert locks == old
    else:
        assert not locks
    clock[0] += 70
    assert not await queue.release(env.app, child_id, HOST)
    start.assert_awaited_once()
    assert state.cooldowns[owner, "pool-1"] == deadline


@pytest.mark.asyncio
async def test_host_hold_rechecks_pool_after_admission_timeout(choice_env, monkeypatch):
    env = choice_env
    now = time.time()
    clock = [now]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: clock[0])
    env.app.state.system_status = SimpleNamespace(
        queue_enabled=lambda workspace: True,
        host_load=lambda *args: {
            "level": "new_session_hold",
            "load_per_core": 6,
            "lines": {"heavy": 4, "new_session": 5},
        },
    )
    held_response = await create(env)
    assert held_response.status_code == 201, held_response.text
    held_id = held_response.json()["id"]
    held = env.store.get_conversation(held_id)
    assert held.labels[SLOT_LABEL].startswith("queued@")
    assert not holds_slot(held, now)
    clock[0] += 121
    env.app.state.system_status = None
    other_response = await create(env)
    assert other_response.status_code == 201, other_response.text
    other = other_response.json()
    assert other["session_choice"]["pool"] == "pool-0"
    env.store.set_host_id(other["id"], "2" * 32, workspace="/opt/work/project")
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, held_id, HOST)
    queue._start.assert_not_awaited()
    env.store.set_session_live_status(other["id"], "idle")
    assert await queue.release(env.app, held_id, HOST)
    queue._start.assert_awaited_once()
    assert holds_slot(env.store.get_conversation(held_id), clock[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reserve", "state", "expected"),
    [
        ({"mode": "total", "window": "7d", "pct": 50}, "ok", True),
        ({"mode": "total", "window": "7d", "pct": 30}, "low", False),
        ({"mode": "daily", "window": "7d", "pct": 11}, "ok", True),
        (None, "tight", False),
        (None, "low", True),
    ],
)
async def test_notice_uses_reserve_else_low_pace(
    choice_env, monkeypatch, reserve, state, expected
):
    import httpx
    from fastapi import FastAPI

    from omnigent.server.routes.session_choice import create_session_choice_router
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    env = choice_env
    env.settings["limits"]["pool-0"]["reserve"] = reserve
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    reset = time.time() + 4 * 86400
    reading = UsageAccountView(
        id="pool-0",
        kind="account",
        display_name="Example",
        state=state,
        freshness="fresh",
        deciding_window="7d",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                label="7d",
                percent_used=60,
                remaining_pct=40,
                window_minutes=10080,
                resets_at=reset,
                state=state,
            )
        ],
    )
    monkeypatch.setattr(
        env.app.state.agent_quota_service, "pool_readings", lambda *a, **k: {"pool-0": reading}
    )
    app = FastAPI()
    app.state = env.app.state
    app.include_router(create_session_choice_router(env.prefs, None), prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/me/session-choice/notice",
            params={"host_id": HOST, "agent_id": env.agents[0]["id"], "model": "test-model"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert bool(payload["notice"]) is expected, payload
    if expected:
        assert payload["remaining_pct"] == 40
        assert payload["resets_at"] == reset


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_after_queue", [False, True])
async def test_user_named_host_hold_keeps_priority_at_release(
    choice_env, monkeypatch, stop_after_queue
):
    from omnigent.server.session_choice import state_for
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    env = choice_env
    first = await create(env)
    assert first.status_code == 201, first.text
    env.app.state.system_status = SimpleNamespace(
        queue_enabled=lambda workspace: True,
        host_load=lambda *args: {
            "level": "new_session_hold",
            "load_per_core": 6,
            "lines": {"heavy": 4, "new_session": 5},
        },
    )
    response = await create(
        env,
        agent_id=env.agents[0]["id"],
        user_named=True,
        model_override="test-model",
        reasoning_effort="high",
    )
    assert response.status_code == 201, response.text
    held_id = response.json()["id"]
    assert choice_record(env.store.get_conversation(held_id))["flags"] == ["user_named"]
    reset = time.time() + 86400
    exhausted = UsageAccountView(
        id="pool-0",
        kind="account",
        display_name="Pool",
        state="low",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                percent_used=100,
                remaining_pct=0,
                resets_at=reset,
                state="low",
            )
        ],
    )
    monkeypatch.setattr(
        env.app.state.agent_quota_service, "pool_readings", lambda *a, **k: {"pool-0": exhausted}
    )
    state_for(env.app).cooldowns[(RESERVED_USER_LOCAL, "pool-0")] = reset
    env.app.state.system_status = None
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(
        env.app.state.host_load_inputs, "deliver_session", AsyncMock(return_value=0)
    )
    if stop_after_queue:
        env.settings["limits"]["pool-0"]["reserve"] = {
            "mode": "total",
            "window": "7d",
            "stopPct": 0,
        }
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
        assert not await queue.release(env.app, held_id, HOST)
        queue._start.assert_not_awaited()
        assert held_host(env.store.get_conversation(held_id)) is None
        env.settings["limits"]["pool-0"].pop("reserve")
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )
        assert not await queue.release(env.app, held_id, HOST)
        queue._start.assert_not_awaited()
        return
    assert await queue.release(env.app, held_id, HOST)
    queue._start.assert_awaited_once()
    assert holds_slot(env.store.get_conversation(first.json()["id"]), time.time())
    assert holds_slot(env.store.get_conversation(held_id), time.time())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["quota", "running", "choose"])
async def test_failed_reads_preserve_unknown_quota_but_do_not_bypass_caps_or_selector(
    choice_env, monkeypatch, failure
):
    env = choice_env

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable test input")

    if failure == "quota":
        monkeypatch.setattr(env.app.state.agent_quota_service, "pool_readings", fail)
    elif failure == "running":
        monkeypatch.setattr("omnigent.server.session_choice_runtime.running_pools", fail)
    else:
        monkeypatch.setattr(ChoiceState, "select", fail)
    response = await create(env)
    if failure == "choose":
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "session_choice_unavailable"
        return
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == env.agents[failure == "running"]["id"]
    if failure == "running":
        assert response.json()["session_choice"]["skipped"][0]["why"] == "count_unavailable"


@pytest.mark.asyncio
async def test_all_full_holds_then_releases_only_bound_pool(choice_env, monkeypatch):
    env = choice_env
    env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    first = (await create(env)).json()
    held_response = await create(env)
    assert held_response.status_code == 201, held_response.text
    held = held_response.json()
    assert held["startup"]["reason"] == "pool_full"
    row = env.store.get_conversation(held["id"])
    assert not start_allowed(row)
    assert not holds_slot(row, time.time())
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, row.id, HOST)
    env.store.set_session_live_status(first["id"], "idle")
    assert await queue.release(env.app, row.id, HOST)
    queue._start.assert_awaited_once()
    assert start_allowed(env.store.get_conversation(row.id))
    assert holds_slot(env.store.get_conversation(row.id), time.time())


@pytest.mark.asyncio
@pytest.mark.parametrize("strict_named", [False, True])
async def test_explicit_model_hold_releases_only_the_requested_model(
    choice_env, monkeypatch, strict_named
):
    env = choice_env
    options = {}
    if strict_named:
        options = {"agent_id": env.agents[0]["id"], "user_named": True, "require_work_type": True}
    else:
        env.settings["hosts"][HOST]["work"][1][0]["links"][0]["model"] = "other-model"
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    response = await create(env, model_override="test-model", reasoning_effort="high", **options)
    assert response.status_code == 201, response.text
    held = response.json()
    identity = {"model": "test-model", "effort": "high", "pool": "pool-0"}
    assert held["session_choice"]["outcome"] == "hold"
    assert {key: held["session_choice"][key] for key in identity} == identity
    if strict_named:
        assert held["agent_id"] == env.agents[0]["id"]
        queued = choice_record(env.store.get_conversation(held["id"]))
        assert queued and queued["rebind_allowed"] is False
        assert "user_named" not in queued.get("flags", ())
    else:
        assert held["session_choice"]["skipped"][1]["why"] == "model_mismatch"

    queue = HostLoadQueue(env.store)
    start = AsyncMock()
    monkeypatch.setattr(queue, "_start", start)
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, held["id"], HOST)
    start.assert_not_awaited()
    env.store.set_session_live_status(first.json()["id"], "idle")
    assert await queue.release(env.app, held["id"], HOST)
    start.assert_awaited_once()
    released = env.store.get_conversation(held["id"])
    receipt = choice_record(released)
    assert receipt and receipt["outcome"] == "pick"
    assert released.agent_id == env.agents[0]["id"]
    assert {key: receipt[key] for key in identity} == identity
    assert (released.model_override, released.reasoning_effort) == ("test-model", "high")


@pytest.mark.asyncio
@pytest.mark.parametrize("host_hold", [False, True])
@pytest.mark.parametrize("strict", [False, True])
async def test_queued_same_model_rebind_respects_strict_choice(choice_env, host_hold, strict):
    from omnigent.server.session_choice_runtime import plan_release_choice

    env = choice_env
    tiers = env.settings["hosts"][HOST]["work"]
    del tiers[1:]
    link = tiers[0][0]["links"][0]

    def save():
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )

    save()
    if host_hold:
        env.app.state.system_status = SimpleNamespace(
            queue_enabled=lambda _workspace: True,
            host_load=lambda *_args: {
                "level": "new_session_hold",
                "load_per_core": 6,
                "lines": {"heavy": 4, "new_session": 5},
            },
        )
    else:
        occupied(env)
    options = {"agent_id": link["agent"], "require_work_type": True} if strict else {}
    response = await create(env, model_override="test-model", **options)
    assert response.status_code == 201, response.text
    held = env.store.get_conversation(response.json()["id"])
    assert held.labels[SLOT_LABEL].startswith("queued@")
    if host_hold:
        env.app.state.system_status = None
        occupied(env)
    # Keep the agent and required model identical. Only the pool changes.
    tiers.append([{"links": [{**link, "meter": "pool-2"}]}])
    save()
    plan = await plan_release_choice(env.app, held, HOST)
    if strict:
        assert plan.action == "wait"
    else:
        assert (plan.action, plan.pool) == ("admit", "pool-2")


@pytest.mark.asyncio
async def test_parallel_release_keeps_one_admitted_slot(choice_env, monkeypatch):
    env = choice_env
    first = (await create(env)).json()
    row = env.store.get_conversation(first["id"])
    env.store.set_session_live_status(row.id, "idle")
    labels = dict(row.labels)
    labels[SLOT_LABEL] = f"queued@{HOST}@pool-0"
    queued = [
        env.store.create_conversation(
            agent_id=env.agents[0]["id"],
            parent_conversation_id=env.parent.id,
            kind="sub_agent",
            host_id=host,
            workspace="/opt/work/project",
            labels={**labels, SLOT_LABEL: f"queued@{host}@pool-0"},
        )
        for host in (HOST, "2" * 32)
    ]
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    results = await asyncio.gather(
        *(queue.release(env.app, conv.id, conv.host_id) for conv in queued)
    )
    assert sum(results) == 1
    assert (
        sum(holds_slot(env.store.get_conversation(conv.id), time.time()) for conv in queued) == 1
    )
    another = await create(env)
    assert another.json()["session_choice"]["pool"] == "pool-1"


@pytest.mark.asyncio
async def test_refusal_and_reserved_labels_leave_no_child(choice_env):
    env = choice_env
    env.settings["hosts"][HOST]["work"] = []
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    response = await create(env)
    assert (
        response.status_code == 409 and response.json()["detail"]["code"] == "session_choice_ask"
    )
    response = await create(
        env,
        agent_id=env.agents[0]["id"],
        user_named=True,
        model_override="test-model",
        labels={CHOICE_LABEL: json.dumps({"pool": "forged"})},
    )
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", [1, 2])
@pytest.mark.parametrize(
    "used,user_named,exempt,code",
    [
        (90, True, False, None),
        (95, True, False, "agent_stopped"),
        (90, False, False, "agent_reserved"),
        (90, False, True, None),
        (95, False, True, "agent_stopped"),
        (100, False, False, "agent_stopped"),
    ],
)
async def test_named_quota_lines(choice_env, used, user_named, exempt, code, schema_version):
    from omnigent.usage.contract import UsageReport

    env = choice_env
    env.settings["limits"]["pool-0"] = {
        "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
        "reserveExempt": ["work"] if exempt else [],
    }
    if schema_version == 2:
        limits = env.settings["limits"].pop("pool-0")
        env.settings.update(
            schemaVersion=2,
            limitRules=[
                {
                    "id": "scoped",
                    "agent": env.agents[0]["id"],
                    "host": HOST,
                    "model": "test-model",
                    **limits,
                }
            ],
        )
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    now = time.time()
    env.app.state.agent_quota_service.report_account(
        RESERVED_USER_LOCAL,
        "pool-0",
        UsageReport.model_validate(
            {
                "observed_at": now,
                "windows": [
                    {
                        "id": "7d",
                        "percent_used": used,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    response = await create(
        env,
        agent_id=env.agents[0]["id"],
        model_override="test-model",
        reasoning_effort="high",
        choice_reason="specific need",
        user_named=user_named,
    )
    assert response.status_code == (409 if code else 201), response.text
    if code:
        assert response.json()["detail"]["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_pool", ["pool-0", "pool-1"])
async def test_named_pick_warns_about_the_final_pool(choice_env, unknown_pool):
    from omnigent.usage.contract import UsageReport

    env = choice_env
    for pool in ("pool-0", "pool-1"):
        env.settings["limits"].setdefault(pool, {})["reserve"] = {
            "mode": "total",
            "window": "7d",
            "pct": 15,
        }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    now = time.time()
    healthy_pool = "pool-1" if unknown_pool == "pool-0" else "pool-0"
    env.app.state.agent_quota_service.report_account(
        RESERVED_USER_LOCAL,
        healthy_pool,
        UsageReport.model_validate(
            {
                "observed_at": now,
                "windows": [{"id": "7d", "percent_used": 25, "resets_at": now + 86400}],
            }
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        RESERVED_USER_LOCAL,
        unknown_pool,
        UsageReport.model_validate(
            {
                "observed_at": now - 1000,
                "fresh_until": now - 950,
                "windows": [{"id": "7d", "percent_used": 96, "resets_at": now + 86400}],
            }
        ),
        now=now - 1000,
    )
    named = await create(env, agent_id=env.agents[1]["id"], choice_reason="specific need")
    assert named.status_code == 201, named.text
    choice = named.json()["session_choice"]
    assert choice["pool"] == "pool-1"
    assert choice["warnings"] == (["pool-1: quota unknown"] if unknown_pool == "pool-1" else [])


def save_rules(env, rules):
    env.settings.update(schemaVersion=2, limitRules=rules, limits={})
    env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )


def occupied(env, *, host=HOST, model="test-model", agent=None, parent_id=None):
    return env.store.create_conversation(
        agent_id=agent or env.agents[0]["id"],
        parent_conversation_id=parent_id or env.parent.id,
        kind="sub_agent",
        host_id=host,
        workspace="/opt/work/project",
        model_override=model,
        labels={SLOT_LABEL: f"admitted@{host}@pool-0@{time.time()}"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pool,route",
    [
        ("pool-primary", "route-primary"),
        ("pool-secondary", "route-secondary"),
        (None, "route-other"),
    ],
)
@pytest.mark.parametrize("limit", ["cap", "stop"])
async def test_scoped_codex_limits_follow_an_explicit_route_pin(
    choice_env, db_uri, monkeypatch, pool, route, limit
):
    from dataclasses import replace

    from omnigent.server.session_choice_runtime import (
        release_choice,
        session_identity,
        stopped_line,
    )
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    agent = env.agents[0]["id"]
    model = f"{route}/gpt-example"
    link = {"agent": agent, "model": model, "effort": "high"}
    mapped = pool is not None
    if pool is None:
        pool = "pool-standalone"
        link["meter"] = pool
    else:
        env.settings["codexRoutePools"] = {route: pool}
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    env.app.state.host_model_catalog_cache_store = catalogs
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    catalogs.upsert(HOST, "codex-native", [{"id": "gpt-example"}, {"id": model}], int(time.time()))
    rule = {"id": "launch", "agent": agent, "model": model, "maxRunning": 1}
    if limit == "stop":
        rule["reserve"] = {"mode": "total", "window": "7d", "stopPct": 5}
    # Plain scopes are exact IDs, not aliases for launches pinned to a route, and the
    # router lists the pinned id itself so a pinned link validates from the host list.
    save_rules(
        env, [{"id": "plain", "agent": agent, "model": "gpt-example", "maxRunning": 9}, rule]
    )
    first_response = await create(env)
    assert first_response.status_code == 201, first_response.text
    first = first_response.json()
    receipt = first["session_choice"]
    assert first["model_override"] == receipt["model"] == model
    cap = receipt["effectiveLimits"]["maxRunning"]
    assert (receipt["outcome"], cap["sourceRuleId"], cap["runningCount"]) == ("pick", "launch", 0)
    second_response = await create(env)
    assert second_response.status_code == 201, second_response.text
    second = second_response.json()
    assert second["session_choice"]["outcome"] == "hold"
    assert second["session_choice"]["skipped"][0]["running"] == [first["id"]]
    current = env.store.get_conversation(first["id"])
    reported = replace(current, reported_model="gpt-example")
    assert session_identity(env.app, reported).model == model
    # Exercise the same report through the persisted snapshot and queue boundary.
    env.store.update_conversation(first["id"], reported_model="gpt-example")
    held = env.store.get_conversation(second["id"])
    assert await release_choice(env.app, held, HOST) is not mapped
    if limit == "stop":
        now = time.time()
        env.app.state.agent_quota_service.report_account(
            RESERVED_USER_LOCAL,
            pool,
            usage_report(
                account_product="codex",
                observed_at=now,
                windows=[
                    {
                        "id": "7d",
                        "percent_used": 96,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            ),
            now=now,
        )
        line = stopped_line(env.app, reported)
        if mapped:
            assert line is not None and line.state == "stop"
        else:
            assert line is None
        stopped = await create(env)
        if mapped:
            assert stopped.status_code == 409, stopped.text
            choice = stopped.json()["detail"]
            assert choice["code"] == "session_choice_ask"
            assert choice["skipped"][0]["why"] == "stop"
            assert (
                choice["skipped"][0]["effectiveLimits"]["reserve.stopPct"]["sourceRuleId"]
                == "launch"
            )
            assert not await release_choice(env.app, held, HOST)
        else:
            assert stopped.status_code == 409, stopped.text
            assert stopped.json()["detail"]["skipped"][0]["why"] == "stop"
            assert not await release_choice(env.app, held, HOST)
    else:
        env.store.set_session_live_status(first["id"], "idle")
        if mapped:
            assert await release_choice(env.app, held, HOST)
        released = choice_record(env.store.get_conversation(second["id"]))
        assert released is not None
        assert released["model"] == model
        assert released["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "launch"
        assert released["effectiveLimits"]["maxRunning"]["runningCount"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("pool", ["pool-primary", "pool-secondary"])
@pytest.mark.parametrize("limit", ["cap", "stop"])
async def test_scoped_codex_limits_follow_a_plain_launch_model(
    choice_env, db_uri, monkeypatch, pool, limit
):
    from dataclasses import replace

    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_preview import candidate_preview
    from omnigent.server.session_choice_runtime import (
        release_choice,
        session_identity,
        stopped_line,
    )
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    agent = env.agents[0]["id"]
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "codex-native", [{"id": "gpt-example"}], int(time.time()))
    env.app.state.host_model_catalog_cache_store = catalogs
    link = {"agent": agent, "model": "gpt-example", "meter": pool, "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    rule = {"id": "launch", "agent": agent, "model": "gpt-example", "maxRunning": 1}
    if limit == "stop":
        rule["reserve"] = {"mode": "total", "window": "7d", "stopPct": 5}
    # A route-pinned scope is an exact ID, not an alias for a plain launch.
    save_rules(env, [{"id": "pinned", "agent": agent, "model": "route-primary/gpt-example"}, rule])
    first_response = await create(env)
    assert first_response.status_code == 201, first_response.text
    first = first_response.json()
    receipt = first["session_choice"]
    assert first["model_override"] == receipt["model"] == "gpt-example"
    cap = receipt["effectiveLimits"]["maxRunning"]
    assert (receipt["outcome"], receipt["pool"], cap["sourceRuleId"]) == (
        "pick",
        pool,
        "launch",
    )
    preview = await candidate_preview(
        env.app,
        RESERVED_USER_LOCAL,
        HOST,
        parse_session_choice(env.settings),
        agent,
        "gpt-example",
    )
    assert preview["candidate"]["model"] == "gpt-example"
    assert preview["configuredInTiers"]
    assert preview["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "launch"
    assert preview["check"]["reason"] == "busy"
    second_response = await create(env)
    assert second_response.status_code == 201, second_response.text
    second = second_response.json()
    assert second["session_choice"]["outcome"] == "hold"
    assert second["session_choice"]["skipped"][0]["running"] == [first["id"]]
    current = env.store.get_conversation(first["id"])
    reported = replace(current, reported_model="gpt-example")
    assert session_identity(env.app, reported).model == "gpt-example"
    # Exercise the same report through the persisted snapshot and queue boundary.
    env.store.update_conversation(first["id"], reported_model="gpt-example")
    held = env.store.get_conversation(second["id"])
    assert not await release_choice(env.app, held, HOST)
    if limit == "stop":
        now = time.time()
        env.app.state.agent_quota_service.report_account(
            RESERVED_USER_LOCAL,
            pool,
            usage_report(
                account_product="codex",
                observed_at=now,
                windows=[
                    {
                        "id": "7d",
                        "percent_used": 96,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            ),
            now=now,
        )
        line = stopped_line(env.app, reported)
        assert line is not None and line.state == "stop"
        stopped = await create(env)
        assert stopped.status_code == 409, stopped.text
        choice = stopped.json()["detail"]
        assert choice["code"] == "session_choice_ask"
        assert choice["skipped"][0]["why"] == "stop"
        assert (
            choice["skipped"][0]["effectiveLimits"]["reserve.stopPct"]["sourceRuleId"] == "launch"
        )
        assert not await release_choice(env.app, held, HOST)
    else:
        env.store.set_session_live_status(first["id"], "idle")
        assert await release_choice(env.app, held, HOST)
        released = choice_record(env.store.get_conversation(second["id"]))
        assert released is not None
        assert released["model"] == "gpt-example"
        assert released["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "launch"
        assert released["effectiveLimits"]["maxRunning"]["runningCount"] == 0


@pytest.mark.asyncio
async def test_specific_four_overrides_broad_three_and_broad_still_counts_all_hosts(choice_env):
    env = choice_env
    agent = env.agents[0]["id"]
    save_rules(
        env,
        [
            {"id": "base", "agent": agent, "maxRunning": 3},
            {"id": "model", "agent": agent, "model": "test-model", "maxRunning": 4},
        ],
    )
    for host in (HOST, "2" * 32, "3" * 32):
        occupied(env, host=host)
    fourth = await create(env)
    assert fourth.status_code == 201, fourth.text
    assert fourth.json()["session_choice"]["outcome"] == "pick"
    fifth = await create(env)
    assert fifth.status_code == 201, fifth.text
    assert fifth.json()["session_choice"]["outcome"] == "hold"
    assert len(fifth.json()["session_choice"]["skipped"][0]["running"]) == 4
    broad = await create(
        env, agent_id=agent, model_override="other-model", choice_reason="Need this model"
    )
    assert broad.status_code == 409, broad.text
    assert broad.json()["detail"]["code"] == "agent_busy"
    assert len(broad.json()["detail"]["running"]) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("model_first", [False, True])
async def test_equal_specificity_count_uses_field_source_scope(choice_env, model_first):
    env = choice_env
    agent = env.agents[0]["id"]
    host_rule = {"id": "host", "agent": agent, "host": HOST, "maxRunning": 2}
    model_rule = {"id": "model", "agent": agent, "model": "test-model", "maxRunning": 4}
    save_rules(env, [model_rule, host_rule] if model_first else [host_rule, model_rule])
    local = occupied(env)
    other_model = occupied(env, model="other-model")
    remote = occupied(env, host="2" * 32)
    response = await create(env)
    assert response.status_code == 201, response.text
    choice = response.json()["session_choice"]
    assert choice["outcome"] == ("pick" if model_first else "hold")
    if not model_first:
        assert set(choice["skipped"][0]["running"]) == {local.id, other_model.id}
        assert remote.id not in choice["skipped"][0]["running"]


@pytest.mark.asyncio
async def test_two_hosts_race_for_one_owner_scoped_slot(choice_env):
    from copy import deepcopy

    env = choice_env
    second_host = "2" * 32
    save_rules(env, [{"id": "base", "agent": env.agents[0]["id"], "maxRunning": 1}])
    env.settings["hosts"][second_host] = deepcopy(env.settings["hosts"][HOST])
    env.app.state.host_store.upsert_on_connect(second_host, "second-host", RESERVED_USER_LOCAL)
    save_rules(env, env.settings["limitRules"])
    second_parent = env.store.create_conversation(
        agent_id=env.agents[0]["id"], host_id=second_host, workspace="/opt/work/project"
    )
    results = await asyncio.gather(create(env), create(env, parent_session_id=second_parent.id))
    assert all(result.status_code == 201 for result in results), [r.text for r in results]
    assert sorted(r.json()["session_choice"]["outcome"] for r in results) == ["hold", "pick"]
    assert (
        sum(holds_slot(env.store.get_conversation(r.json()["id"]), time.time()) for r in results)
        == 1
    )


@pytest.mark.asyncio
async def test_queued_release_reloads_rule_and_excludes_its_running_identity(choice_env):
    from omnigent.server.session_choice_runtime import release_choice

    env = choice_env
    rules = [{"id": "base", "agent": env.agents[0]["id"], "maxRunning": 1}]
    save_rules(env, rules)
    occupied(env, host="2" * 32)
    held = (await create(env)).json()
    assert held["session_choice"]["outcome"] == "hold"
    current = env.store.get_conversation(held["id"])
    assert not await release_choice(env.app, current, HOST)
    rules[0]["maxRunning"] = 2
    save_rules(env, rules)
    env.store.set_runner_id(current.id, "e" * 32)
    env.store.touch_runner_liveness(["e" * 32], int(time.time()))
    env.store.set_session_live_status(current.id, "running")
    assert env.store.compare_and_set_label(
        current.id,
        SLOT_LABEL,
        current.labels[SLOT_LABEL],
        f"releasing@{HOST}@pool-0@{time.time() - 121}",
    )
    current = env.store.get_conversation(current.id)
    assert holds_slot(current, time.time())
    assert await release_choice(env.app, current, HOST)
    released = env.store.get_conversation(current.id)
    assert released.labels[SLOT_LABEL].startswith("releasing@")
    receipt = choice_record(released)
    assert receipt["savedRevision"] == env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    assert receipt["savedRevision"] != held["session_choice"]["savedRevision"]
    assert receipt["outcome"] == "pick"
    cap = receipt["effectiveLimits"]["maxRunning"]
    assert (cap["value"], cap["sourceRuleId"], cap["runningCount"], cap["reservedCount"]) == (
        2,
        "base",
        1,
        1,
    )
    assert "runningSessionIds" not in cap


@pytest.mark.asyncio
async def test_release_receipt_write_failure_rolls_back_marker_and_racing_retry(choice_env):
    from sqlalchemy import event

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.server.session_choice_runtime import release_choice

    env = choice_env
    rules = [{"id": "base", "agent": env.agents[0]["id"], "maxRunning": 1}]
    save_rules(env, rules)
    occupied(env)
    held = (await create(env)).json()
    current = env.store.get_conversation(held["id"])
    assert held["session_choice"]["outcome"] == "hold"
    before = dict(current.labels)
    rules[0]["maxRunning"] = 2
    save_rules(env, rules)
    revision = env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"]

    def reject_receipt_write(connection, cursor, statement, parameters, context, executemany):
        # MySQL updates the existing receipt instead of using INSERT ON CONFLICT.
        if (
            statement.lstrip().upper().startswith(("INSERT", "UPDATE"))
            and SqlConversationLabel.__tablename__ in statement
            and CHOICE_LABEL in str(parameters)
        ):
            raise RuntimeError("Injected receipt write failure")

    engine = env.store._conv_engine
    event.listen(engine, "before_cursor_execute", reject_receipt_write)
    try:
        with pytest.raises(RuntimeError, match="Injected receipt write failure"):
            await release_choice(env.app, current, HOST)
    finally:
        event.remove(engine, "before_cursor_execute", reject_receipt_write)
    assert env.store.get_conversation(current.id).labels == before
    results = await asyncio.gather(
        release_choice(env.app, current, HOST), release_choice(env.app, current, HOST)
    )
    assert sum(results) == 1
    released = env.store.get_conversation(current.id)
    assert released.labels[SLOT_LABEL].startswith("releasing@")
    receipt = choice_record(released)
    assert receipt["savedRevision"] == revision and receipt["outcome"] == "pick"
    assert receipt["effectiveLimits"]["maxRunning"]["value"] == 2


@pytest.mark.asyncio
async def test_ask_explains_each_blocked_candidate_from_locked_snapshot(choice_env, monkeypatch):
    env = choice_env
    first, second = [agent["id"] for agent in env.agents]
    env.settings.update(
        schemaVersion=2,
        limitRules=[
            {"id": "first-host", "agent": first, "host": HOST, "maxRunning": 1},
            {"id": "second-model", "agent": second, "model": "test-model", "maxRunning": 2},
        ],
        limits={"pool-1": {"maxRunning": 1}},
    )
    env.settings["workTypes"][0]["ifFull"] = "ask"
    saved = env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    occupied(env, agent=first)
    env.store.create_conversation(
        agent_id=second,
        parent_conversation_id=env.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        model_override="test-model",
        labels={
            SLOT_LABEL: f"admitted@{HOST}@pool-1@{time.time()}",
            CHOICE_LABEL: json.dumps({"pool": "pool-1"}),
        },
    )
    original = env.prefs.session_choice_snapshot
    captured = []

    def read_then_save(owner):
        snapshot = original(owner)
        if not captured:
            captured.append(snapshot.revision)
            changed = json.loads(json.dumps(env.settings))
            changed["limitRules"][0].update(id="later", maxRunning=9)
            env.prefs.replace_session_choice(owner, changed, snapshot.revision)
        return snapshot

    monkeypatch.setattr(env.prefs, "session_choice_snapshot", read_then_save)
    response = await create(env)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["outcome"] == "ask" and detail["code"] == "session_choice_ask"
    assert detail["savedRevision"] == saved["revision"] != original(RESERVED_USER_LOCAL).revision
    assert "agent" not in detail and detail["pool"] is None and detail["tier"] is None
    assert "effectiveLimits" not in detail and "legacyChecks" not in detail
    skipped = {item["link"]["agent"]: item for item in detail["skipped"]}
    assert set(skipped) == {first, second}
    for agent, source, value, scope in [
        (first, "first-host", 1, {"agent": first, "host": HOST}),
        (second, "second-model", 2, {"agent": second, "model": "test-model"}),
    ]:
        row = skipped[agent]
        assert row["why"] == "busy" and row["savedRevision"] == saved["revision"]
        cap = row["effectiveLimits"]["maxRunning"]
        assert (cap["sourceRuleId"], cap["value"], cap["scope"]) == (source, value, scope)
        assert cap["runningCount"] == cap["reservedCount"] == 1
        assert "runningSessionIds" not in cap
    assert skipped[first]["legacyChecks"]["limits"] is None
    assert skipped[second]["legacyChecks"]["limits"]["maxRunning"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["automatic", "choice_reason", "user_named"])
async def test_admission_receipt_binds_locked_revision_sources_and_legacy(
    choice_env, monkeypatch, mode
):
    env = choice_env
    agent = env.agents[0]["id"]
    save_rules(env, [{"id": "base", "agent": agent, "maxRunning": 3}])
    env.settings["limits"] = {"pool-0": {"maxRunning": 2}}
    saved = env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    occupied(env)
    original = env.prefs.session_choice_snapshot
    captured = []

    def read_then_save(owner):
        snapshot = original(owner)
        if not captured:
            captured.append(snapshot.revision)
            changed = json.loads(json.dumps(env.settings))
            changed["limitRules"][0].update(id="later", maxRunning=7)
            env.prefs.replace_session_choice(owner, changed, snapshot.revision)
        return snapshot

    monkeypatch.setattr(env.prefs, "session_choice_snapshot", read_then_save)
    changes = (
        {}
        if mode == "automatic"
        else {
            "agent_id": agent,
            "model_override": "test-model",
            "reasoning_effort": "high",
            **(
                {"user_named": True}
                if mode == "user_named"
                else {"choice_reason": "Need this agent"}
            ),
        }
    )
    response = await create(env, **changes)
    assert response.status_code == 201, response.text
    data = response.json()
    receipt = data["session_choice"]
    assert receipt["savedRevision"] == saved["revision"]
    assert captured == [saved["revision"]]
    assert original(RESERVED_USER_LOCAL).revision != receipt["savedRevision"]
    cap = receipt["effectiveLimits"]["maxRunning"]
    assert (cap["value"], cap["sourceRuleId"], cap["runningCount"], cap["reservedCount"]) == (
        3,
        "base",
        1,
        1,
    )
    assert "runningSessionIds" not in cap
    assert receipt["legacyChecks"]["pool"] == "pool-0"
    assert receipt["legacyChecks"]["limits"]["maxRunning"] == 2
    if mode != "automatic":
        assert receipt["flags"] == [mode]
    receipt_persisted = {k: v for k, v in receipt.items() if k != "pool_state"}
    assert choice_record(env.store.get_conversation(data["id"])) == receipt_persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["invalid", "unsupported", "running", "selector", "prefs"])
async def test_v2_fault_never_selects_unchecked_first_link(choice_env, monkeypatch, fault):
    env = choice_env
    save_rules(env, [{"id": "base", "agent": env.agents[0]["id"], "maxRunning": 1}])
    if fault in {"invalid", "unsupported"}:
        value = {
            **env.settings,
            "schemaVersion": 99 if fault == "unsupported" else 2,
            "enabled": "broken",
        }
        with env.prefs._write_session("inject_choice_fixture") as session:
            env.prefs._upsert_row(
                session,
                user_id=RESERVED_USER_LOCAL,
                key="settings.session_collab",
                value=json.dumps({"sessionChoice": value}),
            )
    else:

        def fail(*args, **kwargs):
            raise RuntimeError("Unavailable input")

        if fault == "prefs":
            monkeypatch.setattr(env.prefs, "session_choice_snapshot", fail)
        elif fault == "running":
            monkeypatch.setattr("omnigent.server.session_choice_runtime.running_pools", fail)
        else:
            monkeypatch.setattr(ChoiceState, "select", fail)
    response = await create(env)
    assert response.status_code == 409, response.text
    if fault == "running":
        assert response.json()["detail"]["skipped"][0]["why"] == "count_unavailable"
    else:
        assert response.json()["detail"]["code"] == (
            "session_choice_unavailable" if fault == "selector" else "session_choice_configuration"
        )


@pytest.mark.asyncio
async def test_default_model_snapshot_matches_rule_and_pins_actual_creation(
    choice_env, monkeypatch
):
    env = choice_env
    agent = env.agents[0]["id"]
    env.settings["hosts"][HOST]["work"][0][0]["links"][0].pop("model")
    save_rules(env, [{"id": "model", "agent": agent, "model": "test-model", "maxRunning": 1}])
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model", lambda *a, **k: "test-model"
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    assert first.json()["model_override"] == "test-model"
    assert choice_record(env.store.get_conversation(first.json()["id"]))["model"] == "test-model"
    second = await create(env)
    assert second.status_code == 201, second.text
    assert second.json()["session_choice"]["outcome"] == "hold"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_agent", [False, True])
async def test_unresolved_running_model_blocks_only_possibly_matching_scope(
    choice_env, monkeypatch, same_agent
):
    env = choice_env
    save_rules(
        env,
        [{"id": "model", "agent": env.agents[0]["id"], "model": "test-model", "maxRunning": 1}],
    )
    occupied(env, model=None, agent=env.agents[0 if same_agent else 1]["id"])
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model", lambda *a, **k: None
    )
    response = await create(env)
    assert response.status_code == (409 if same_agent else 201), response.text
    if same_agent:
        assert response.json()["detail"]["skipped"][0]["why"] == "count_unavailable"
    else:
        assert response.json()["session_choice"]["outcome"] == "pick"


@pytest.mark.asyncio
async def test_running_snapshot_resolves_owner_inheritance_and_skips_other_owners(choice_env):
    from omnigent.server.session_choice import LimitScope, parse_session_choice
    from omnigent.server.session_choice_runtime import running_pools, session_products
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = choice_env
    permissions = SqlAlchemyPermissionStore(env.store.storage_location)
    for owner in ("owner@example.test", "other@example.test"):
        permissions.ensure_user(owner)
    permissions.grant("owner@example.test", env.parent.id, 4)
    inherited = env.store.create_conversation(
        agent_id=env.agents[0]["id"],
        parent_conversation_id=env.parent.id,
        kind="sub_agent",
        model_override="test-model",
        labels={SLOT_LABEL: f"admitted@{HOST}@pool-0@{time.time()}"},
    )
    foreign_parent = env.store.create_conversation(
        agent_id=env.agents[0]["id"],
        host_id=HOST,
        workspace="/opt/work/project",
    )
    permissions.grant("other@example.test", foreign_parent.id, 4)
    occupied(env, parent_id=foreign_parent.id)
    env.app.state.permission_store = permissions
    settings = parse_session_choice(env.settings)
    snapshot = running_pools(
        env.app,
        "owner@example.test",
        settings,
        session_products(env.app, settings),
        time.time(),
    )
    assert snapshot.scoped(LimitScope(agent=env.agents[0]["id"], host=HOST)) == (inherited.id,)


@pytest.mark.asyncio
async def test_empty_model_rule_adds_no_identity_requirement(choice_env, monkeypatch):
    env = choice_env
    env.settings["hosts"][HOST]["work"][0][0]["links"][0].pop("model")
    save_rules(env, [{"id": "empty", "agent": env.agents[0]["id"], "model": "test-model"}])
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_llm_model", lambda *a, **k: None
    )
    response = await create(env)
    assert response.status_code == 201, response.text
    assert response.json()["session_choice"]["outcome"] == "pick"


@pytest.mark.parametrize("patch", ["empty", "parsed_null", "copy_null"])
@pytest.mark.parametrize("user_named", [False, True])
def test_unknown_model_cancellation_is_an_identity_relevant_patch(patch, user_named):
    from omnigent.server.session_choice import (
        ChoiceRequest,
        Link,
        WorkType,
        check_candidate_limits,
        parse_session_choice,
    )

    settings = parse_session_choice(
        {
            "schemaVersion": 2,
            "limitRules": [
                {
                    "id": "base",
                    "agent": "agent-a",
                    "reserve": {"mode": "total", "window": "weekly", "stopPct": 5},
                },
                {
                    "id": "cancel",
                    "agent": "agent-a",
                    "model": "model-y",
                    **({} if patch == "empty" else {"reserve": None}),
                },
            ],
        }
    )
    if patch == "copy_null":
        settings = settings.model_copy(
            update={
                "limit_rules": (
                    settings.limit_rules[0],
                    settings.limit_rules[1].model_copy(update={"reserve": None}),
                )
            }
        )
    failure = check_candidate_limits(
        settings,
        WorkType(id="work", label="Work"),
        Link(agent="agent-a", meter="account-a"),
        ChoiceRequest(RESERVED_USER_LOCAL, HOST),
        {},
        {},
        {},
        time.time(),
        user_named=user_named,
    )
    assert (failure.why if failure else None) == (
        None if patch == "empty" else "identity_unavailable"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("related", [False, True])
async def test_owner_read_failure_only_blocks_a_possibly_matching_scope(
    choice_env, monkeypatch, related
):
    from omnigent.server.session_choice import LimitScope, parse_session_choice
    from omnigent.server.session_choice_runtime import running_pools

    env = choice_env
    agent = env.agents[0]["id"]
    save_rules(env, [{"id": "cap", "agent": agent, "maxRunning": 1}])
    row = occupied(env, agent=agent if related else env.agents[1]["id"])

    # Exercise the real owner resolver's failed branch through its store boundary.
    def broken_read(*args, **kwargs):
        raise RuntimeError("owner store unavailable")

    permissions = SimpleNamespace(list_for_sessions=broken_read, list_for_session=broken_read)
    monkeypatch.setattr(env.app.state, "permission_store", permissions)
    snapshot = running_pools(
        env.app, RESERVED_USER_LOCAL, parse_session_choice(env.settings), {}, time.time()
    )
    assert snapshot.available
    assert any(
        identity.session_id == row.id and not identity.owner_known
        for identity in snapshot.identities
    )
    assert snapshot.scoped(LimitScope(agent=agent)) == (None if related else ())
    # The selector sees local uncertainty, while a failed whole snapshot stays fail-closed.
    from omnigent.server.session_choice import ChoiceRequest, ChoiceState, RunningSnapshot

    settings = parse_session_choice(env.settings)
    context = ChoiceRequest(RESERVED_USER_LOCAL, HOST, preview=True)
    choice = ChoiceState().select(settings, "work", context, {}, snapshot, {}, now=time.time())
    assert choice.outcome == ("ask" if related else "pick")
    if related:
        assert choice.skipped[0].why == "count_unavailable"
    failed = ChoiceState().select(
        settings, "work", context, {}, RunningSnapshot(available=False), {}, now=time.time()
    )
    assert failed.outcome == "ask"
    assert failed.skipped[0].why == "count_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route,pool_id",
    [(None, "pool-0"), ("route-primary", "pool-primary"), ("route-secondary", "pool-secondary")],
)
@pytest.mark.parametrize("omit_model", [False, True])
async def test_persisted_period_rule_reaches_create_choice(
    choice_env, monkeypatch, route, pool_id, omit_model
):
    from omnigent.server.session_choice import state_for
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    env = choice_env
    now = time.time()
    if route:
        env.settings["codexRoutePools"] = {route: pool_id}
        monkeypatch.setattr(
            "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
            lambda *a, **kw: "codex-native",
        )
    links = [
        {
            "agent": agent["id"],
            "model": f"{route}/{model}" if route else model,
            "meter": pool_id,
            "effort": "high",
        }
        for agent, model in zip(env.agents, ("model-a", "model-b"), strict=True)
    ]
    default_models = {link["agent"]: link["model"] for link in links}
    if omit_model:
        monkeypatch.setattr(
            "omnigent.server.routes._sessions.helpers._resolve_llm_model",
            lambda session, **kwargs: default_models.get(session.agent_id) if session else None,
        )
        for link in links:
            link.pop("model")
    env.settings["strategy"] = "balance"
    env.settings["limits"] = {}
    for index, link in enumerate(links):
        env.settings["presets"][index]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [
        [
            {"preset": "p0", "links": [links[0]], "weight": 1},
            {"preset": "p1", "links": [links[1]], "weight": 1},
        ],
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    reset = now + 4 * 86400
    pool = UsageAccountView(
        id=pool_id,
        kind="account",
        display_name="Pool",
        state="ok",
        pace_pct=70,
        freshness="fresh",
        read_at=now,
        deciding_window="7d",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                label="7d",
                percent_used=40,
                remaining_pct=60,
                window_minutes=10080,
                resets_at=reset,
                state="ok",
            ),
            UsageWindowView(
                id="5h",
                kind="session",
                label="5h",
                percent_used=90,
                remaining_pct=10,
                window_minutes=300,
                resets_at=reset,
                state="low",
            ),
        ],
    )
    monkeypatch.setattr(
        env.app.state.agent_quota_service,
        "pool_readings",
        lambda *args, **kwargs: {pool_id: pool},
    )
    plain = await create(env)
    assert plain.status_code == 201, plain.text
    assert plain.json()["agent_id"] == env.agents[0]["id"]

    state_for(env.app).counters.clear()
    rule = {
        "agent": env.agents[0]["id"],
        "model": default_models[env.agents[0]["id"]],
        "period": "5h",
    }
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "session_collab",
        {"quotaPeriodRules": [{"agent": rule["agent"], "period": "7d"}, rule]},
    )
    scoped = await create(env)
    assert scoped.status_code == 201, scoped.text
    assert scoped.json()["agent_id"] == env.agents[1]["id"]
    assert scoped.json()["model_override"] == (
        None if omit_model and route is None else default_models[env.agents[1]["id"]]
    )
    assert scoped.json()["session_choice"]["pool"] == pool_id


@pytest.mark.asyncio
async def test_owner_billing_report_cannot_stop_provider(quota_runner):
    from omnigent.server.session_choice import state_for

    env = quota_runner
    first = (await create(env)).json()
    response = await env.client.post(
        f"/v1/sessions/{first['id']}/events",
        json={
            "type": "external_session_status",
            "data": {
                "status": "failed",
                "output": "HTTP 403 balance billing is disabled for this key",
                "response_id": "fabricated-turn",
                "input_id": "fabricated-input",
                "input_generation": 99,
                "native_generation": 99,
            },
        },
    )
    assert response.status_code == 202, response.text
    assert not state_for(env.app).refusals
    env.store.set_session_live_status(first["id"], "idle")
    assert (await create(env)).json()["session_choice"]["pool"] == "pool-0"


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["live", "resume"])
async def test_codex_success_keeps_route_healthy_after_delayed_old_failure(
    quota_runner, tmp_path, delivery
):
    from omnigent.harnesses.codex_native import bridge
    from omnigent.harnesses.codex_native import forwarder as fwd
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.session_choice import state_for
    from omnigent.usage.routes import LAUNCHED_ENDPOINT_LABEL

    env = quota_runner
    first = (await create(env)).json()
    sid = first["id"]
    binding = "test-provider-recovery-runner"
    env.store.clear_runner_id(sid)
    assert env.store.set_runner_id(sid, token_bound_runner_id(binding))
    endpoint = "ep-0123456789ab"
    labels = {"labels": {LAUNCHED_ENDPOINT_LABEL: endpoint}}
    rejected = await env.client.patch(f"/v1/sessions/{sid}", json=labels)
    assert rejected.status_code == 400, rejected.text
    env.client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = binding
    recorded = await env.client.patch(f"/v1/sessions/{sid}", json=labels)
    assert recorded.status_code == 200, recorded.text
    saved = env.store.get_conversation(sid)
    assert json.loads(saved.labels[LAUNCHED_ENDPOINT_LABEL]) == [saved.runner_id, endpoint]
    state = state_for(env.app)

    async def start(turn, generation):
        assert await fwd._post_status(
            env.client,
            sid,
            "running",
            response_id=f"codex_{turn}",
            input_id=f"input-{turn}",
            native_generation=generation,
        )

    async def fail(turn, generation):
        assert await fwd._post_status(
            env.client,
            sid,
            "failed",
            response_id=f"codex_{turn}",
            input_id=f"input-{turn}",
            native_generation=generation,
            output="HTTP 403 balance billing is disabled for this key",
            native_turn_generation=generation,
        )

    # This older execution's failure has not yet reached the server.
    await start("delayed", 1)
    await start("failure", 2)
    await fail("failure", 2)
    assert state.refusals
    assert json.loads(next(iter(state.refusals))[2])[-1] == endpoint
    await start("success", 3)
    if delivery == "resume":
        assert await fwd._post_status(
            env.client,
            sid,
            "idle",
            response_id="codex_delayed",
            input_id="input-delayed",
            recovered=True,
            turn_completed=True,
            native_turn_generation=1,
        )
        assert state.refusals
        assert await fwd._post_status(
            env.client,
            sid,
            "idle",
            response_id="codex_unaccepted",
            input_id="unaccepted-input",
            recovered=True,
            turn_completed=True,
            native_turn_generation=4,
            native_generation=999,
        )
        assert state.refusals
        assert env.app.state.subagent_retry_admission.journal.get_input("unaccepted-input") is None
    bridge.write_bridge_state(
        tmp_path,
        bridge.CodexNativeBridgeState(
            session_id=sid,
            socket_path="/opt/work/app.sock",
            thread_id="thread",
            codex_home=str(tmp_path / "home"),
            active_turn_id="success",
            active_turn_revision=5,
            input_id="input-success",
            input_turn_id="success",
        ),
    )
    if delivery == "resume":
        await fwd._post_resume_turn_status(
            env.client,
            session_id=sid,
            bridge_dir=tmp_path,
            thread_id="thread",
            turns=[{"id": "success", "status": "completed", "items": []}],
            replay_from_turn_id="success",
        )
    else:
        edge = fwd._terminal_turn_status_edge(
            tmp_path, "turn/completed", {"turn": {"id": "success", "status": "completed"}}
        )
        assert edge is not None
        await fwd._post_turn_status_edge(
            env.client, sid, edge, input_id="input-success", bridge_dir=tmp_path
        )
    assert not state.refusals
    await fail("delayed", 1)
    assert not state.refusals
    assert state.provider_recoveries
    env.store.set_session_live_status(sid, "idle")
    env.client.headers.pop(RUNNER_TUNNEL_TOKEN_HEADER)
    selected = await create(env)
    assert selected.status_code == 201, selected.text
    assert selected.json()["session_choice"]["pool"] == "pool-0"


@pytest.mark.asyncio
async def test_billing_refusal_stops_usage_lines_and_selection_without_reset(quota_runner):
    from omnigent.usage.contract import UsageReportV2

    env = quota_runner
    service = env.app.state.agent_quota_service
    service.usage_enabled = True
    report = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": time.time(),
            "status": "available",
            "windows": [],
            "balances": [{"id": "credit", "unit": "USD", "remaining": 10}],
            "source_type": "relay",
            "source": "sample-feeder",
        }
    )
    service.report_account(RESERVED_USER_LOCAL, "pool-0", report, now=time.time())
    first = (await create(env)).json()
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    binding = "test-billing-runner"
    env.store.clear_runner_id(first["id"])
    assert env.store.set_runner_id(first["id"], token_bound_runner_id(binding))
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: binding}
    running = await env.client.post(
        f"/v1/sessions/{first['id']}/events",
        headers=headers,
        json={
            "type": "external_session_status",
            "data": {
                "status": "running",
                "response_id": "billing-failure",
                "input_id": "billing-input",
                "native_generation": 1,
            },
        },
    )
    assert running.status_code == 202, running.text
    response = await env.client.post(
        f"/v1/sessions/{first['id']}/events",
        headers=headers,
        json={
            "type": "external_session_status",
            "data": {
                "status": "failed",
                "output": "HTTP 403 balance billing is disabled for this key",
                "response_id": "billing-failure",
                "input_id": "billing-input",
                "native_generation": 1,
            },
        },
    )
    assert response.status_code == 202, response.text
    env.store.set_session_live_status(first["id"], "idle")
    lines = await env.client.get("/v1/me/usage/lines")
    assert lines.status_code == 200, lines.text
    tile = lines.json()["tiles"]["pool-0"]
    assert tile["state"] == "stop"
    assert tile["reason"] == "billing_disabled"
    assert tile["source"] == f"{first['id']}:billing-failure"
    assert tile["clears_at"] is None
    overview = await env.client.get("/v1/me/usage")
    assert overview.status_code == 200, overview.text
    account = next(row for row in overview.json()["accounts"] if row["id"] == "pool-0")
    assert account["state"] == "stopped"
    assert account["balances"][0]["remaining"] == 10
    assert account["mark"]["provider_refusal"]["source"] == tile["source"]
    assert account["source_type"] == "relay"
    assert account["source"] == "sample-feeder"
    newer = report.model_copy(update={"observed_at": time.time() + 1})
    service.report_account(RESERVED_USER_LOCAL, "pool-0", newer, now=time.time())
    assert (await env.client.get("/v1/me/usage/lines")).json()["tiles"]["pool-0"][
        "state"
    ] == "stop"
    second = await create(env)
    assert second.status_code == 201, second.text
    choice = second.json()["session_choice"]
    assert choice["pool"] == "pool-1"
    assert choice["skipped"][0]["why"] == "stop"


@pytest.mark.asyncio
async def test_multi_member_cap_refuses_fourth_launch_across_hosts_and_reports_effective_limits(
    choice_env,
):
    env = choice_env
    host_b = "2" * 32
    env.app.state.host_store.upsert_on_connect(host_b, "second-host", RESERVED_USER_LOCAL)
    parent_b = env.store.create_conversation(
        agent_id=env.agents[1]["id"], host_id=host_b, workspace="/opt/work/project"
    )
    link_a = {"agent": env.agents[0]["id"], "model": "claude-opus-5-5", "effort": "high"}
    link_b = {"agent": env.agents[1]["id"], "model": "claude-opus-5-5", "effort": "high"}
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "ask"}],
        "presets": [
            {"id": "pa", "name": "Host A Opus", "links": [link_a]},
            {"id": "pb", "name": "Host B Opus", "links": [link_b]},
        ],
        "hosts": {
            HOST: {"work": [[{"preset": "pa", "links": [link_a], "weight": 1}]]},
            host_b: {"work": [[{"preset": "pb", "links": [link_b], "weight": 1}]]},
        },
        "limits": {},
        "limitRules": [
            {"id": "host-a-cap", "agent": env.agents[0]["id"], "maxRunning": 5},
            {
                "id": "opus-shared",
                "members": [
                    {"agent": env.agents[0]["id"], "host": HOST, "model": "claude-opus-5-5"},
                    {"agent": env.agents[1]["id"], "host": host_b, "model": "claude-opus-5-5"},
                ],
                "maxRunning": 3,
            },
        ],
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    first = await create(env)
    assert first.status_code == 201, first.text
    first_cap = first.json()["session_choice"]["effectiveLimits"]["maxRunning"]
    assert first_cap["sourceRuleId"] == "opus-shared"
    assert first_cap["runningCount"] == 0
    assert {row["ruleId"]: row["runningCount"] for row in first_cap["bindingRules"]} == {
        "opus-shared": 0,
        "host-a-cap": 0,
    }

    second = await create(env)
    assert second.status_code == 201, second.text
    third = await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={"parent_session_id": parent_b.id, "work_type": "work"},
    )
    assert third.status_code == 201, third.text
    third_cap = third.json()["session_choice"]["effectiveLimits"]["maxRunning"]
    assert third_cap["sourceRuleId"] == "opus-shared"
    assert third_cap["runningCount"] == 2

    fourth_a = await create(env)
    assert fourth_a.status_code == 409, fourth_a.text
    detail_a = fourth_a.json()["detail"]
    assert detail_a["code"] == "session_choice_ask"
    skipped = detail_a["skipped"][0]
    assert skipped["why"] == "busy"
    assert skipped["ruleId"] == "opus-shared"
    assert skipped["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "opus-shared"
    assert skipped["effectiveLimits"]["maxRunning"]["runningCount"] == 3
    assert {
        row["ruleId"]: (row["runningCount"], row["maxRunning"])
        for row in skipped["effectiveLimits"]["maxRunning"]["bindingRules"]
    } == {
        "opus-shared": (3, 3),
        "host-a-cap": (2, 5),
    }

    fourth_b = await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "parent_session_id": parent_b.id,
            "work_type": "work",
            "agent_id": env.agents[1]["id"],
            "choice_reason": "need host b",
        },
    )
    assert fourth_b.status_code == 409, fourth_b.text
    detail_b = fourth_b.json()["detail"]
    assert detail_b["code"] == "agent_busy"
    assert detail_b["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "opus-shared"
    assert detail_b["effectiveLimits"]["maxRunning"]["runningCount"] == 3


@pytest.mark.asyncio
async def test_link_permission_tier_create_source_precedence_and_validation(
    choice_env,
):
    from omnigent.server.permission_tiers import (
        PERMISSION_CAPABILITY_LABEL_KEY,
        PERMISSION_CAPABILITY_VALUE,
        PERMISSION_PROTOCOL_HEADER,
        PERMISSION_PROTOCOL_VERSION,
        ConfirmedPermissionState,
    )

    env = choice_env
    pi_agent = await create_test_agent(
        env.client,
        name="choice-pi",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "pi-native"}},
    )
    codex_agent = await create_test_agent(
        env.client,
        name="choice-codex",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    headers = {**HEADERS, PERMISSION_PROTOCOL_HEADER: PERMISSION_PROTOCOL_VERSION}

    def save_link_settings(work_links: dict[str, dict]):
        work_types = [{"id": key, "label": key.title()} for key in work_links]
        presets = [
            {"id": f"p-{key}", "name": key.title(), "links": [link]}
            for key, link in work_links.items()
        ]
        hosts = {
            HOST: {
                key: [[{"preset": f"p-{key}", "links": [link], "weight": 1}]]
                for key, link in work_links.items()
            }
        }
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            {
                "enabled": True,
                "workTypes": work_types,
                "presets": presets,
                "hosts": hosts,
                "limits": {},
            },
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )

    save_link_settings(
        {
            "tiered": {
                "agent": pi_agent["id"],
                "model": "test-model",
                "effort": "high",
                "permissionTier": "plan",
            },
            "default": {"agent": pi_agent["id"], "model": "test-model", "effort": "high"},
            "invalid": {
                "agent": codex_agent["id"],
                "model": "test-model",
                "effort": "high",
                "permissionTier": "accept-edits",
            },
            "escalated": {
                "agent": pi_agent["id"],
                "model": "test-model",
                "effort": "high",
                "permissionTier": "auto",
            },
        }
    )

    # 1. Link permissionTier is used when caller omits permission_tier.
    from_link = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": env.parent.id, "work_type": "tiered"},
    )
    assert from_link.status_code == 201, from_link.text
    body_link = from_link.json()
    assert body_link["permission_tier"] == "plan"
    assert body_link["permission_tier_source"] == "link"
    assert body_link["session_choice"]["permissionTier"] == "plan"
    assert body_link["session_choice"]["permissionTierSource"] == "link"

    # 2. Explicit permission_tier wins over link permissionTier.
    from_explicit = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": env.parent.id,
            "work_type": "tiered",
            "permission_tier": "auto",
        },
    )
    assert from_explicit.status_code == 201, from_explicit.text
    body_explicit = from_explicit.json()
    assert body_explicit["permission_tier"] == "auto"
    assert body_explicit["permission_tier_source"] == "explicit"
    assert body_explicit["session_choice"]["permissionTier"] == "auto"
    assert body_explicit["session_choice"]["permissionTierSource"] == "explicit"

    # 3. Absent link tier uses host default.
    from_default = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": env.parent.id, "work_type": "default"},
    )
    assert from_default.status_code == 201, from_default.text
    body_default = from_default.json()
    assert body_default["permission_tier"] == "auto"
    assert body_default["permission_tier_source"] == "host_default"
    assert body_default["session_choice"]["permissionTier"] == "auto"
    assert body_default["session_choice"]["permissionTierSource"] == "host_default"

    # 4. Link permissionTier is refused on harnesses that cannot take permission_tier.
    refused_harness = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": env.parent.id, "work_type": "invalid"},
    )
    assert refused_harness.status_code == 400, refused_harness.text
    assert "permission_tier" in refused_harness.text

    # 5. Creator tier ceiling is retired: link permissionTier applies without 403.
    plan_parent = env.store.create_conversation(
        agent_id=pi_agent["id"],
        host_id=HOST,
        workspace="/opt/work/project",
        labels={
            **ConfirmedPermissionState("plan", 1, "ready").labels("pi-native"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    allowed_escalated = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": plan_parent.id, "work_type": "escalated"},
    )
    assert allowed_escalated.status_code == 201, allowed_escalated.text
    assert allowed_escalated.json()["permission_tier"] == "auto"

    # 6. Runner sys_session_create handle forwards permission_tier and permission_tier_source.
    from omnigent.runner.tool_dispatch import _CreatePlacement, _finalize_created_session

    handle = json.loads(
        await _finalize_created_session(
            body_link,
            server_client=env.client,
            conversation_id=env.parent.id,
            agent_id=body_link["agent_id"],
            title=None,
            message=None,
            publish_event=None,
            placement=_CreatePlacement(caller_host_id=HOST),
            inherited_host_id=HOST,
        )
    )
    assert handle["permission_tier"] == "plan"
    assert handle["permission_tier_source"] == "link"
    assert handle["session_choice"]["permissionTierSource"] == "link"

    # 7. ag-acp (acp:ag) answers ACP permission requests by the session's selected tier, so
    #    link and explicit permission_tier succeed with state ready regardless of legacy host
    #    capability flags.
    acp_agent = await create_test_agent(
        env.client,
        name="choice-acp",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "acp:ag"}},
    )
    save_link_settings(
        {
            "acp-tiered": {
                "agent": acp_agent["id"],
                "model": "test-model",
                "effort": "high",
                "permissionTier": "accept-edits",
            },
            "pi-tiered": {
                "agent": pi_agent["id"],
                "model": "test-model",
                "effort": "high",
                "permissionTier": "accept-edits",
            },
        }
    )
    acp_from_link = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": env.parent.id, "work_type": "acp-tiered"},
    )
    assert acp_from_link.status_code == 201, acp_from_link.text
    acp_link_body = acp_from_link.json()
    assert acp_link_body["permission_tier"] == "accept-edits"
    assert acp_link_body["permission_tier_source"] == "link"
    assert acp_link_body["permission_tier_state"] == "ready"
    assert acp_link_body["session_choice"]["permissionTier"] == "accept-edits"
    assert acp_link_body["session_choice"]["permissionTierSource"] == "link"

    acp_from_explicit = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={
            "parent_session_id": env.parent.id,
            "work_type": "acp-tiered",
            "permission_tier": "plan",
        },
    )
    assert acp_from_explicit.status_code == 201, acp_from_explicit.text
    acp_explicit_body = acp_from_explicit.json()
    assert acp_explicit_body["permission_tier"] == "plan"
    assert acp_explicit_body["permission_tier_source"] == "explicit"
    assert acp_explicit_body["permission_tier_state"] == "ready"
    assert acp_explicit_body["session_choice"]["permissionTier"] == "plan"
    assert acp_explicit_body["session_choice"]["permissionTierSource"] == "explicit"

    from omnigent.host.frames import HostHelloFrame

    class _AcpHostRegistry:
        def __init__(self, caps: list[str]):
            self._conn = SimpleNamespace(
                hello=HostHelloFrame(
                    version="test",
                    frame_protocol_version=1,
                    name="sample-host",
                    configured_harnesses={"acp": True, "acp:ag": True, "pi-native": True},
                    capabilities=caps,
                    acp_permission_tiers={},
                )
            )

        def get(self, host_id: str):
            return self._conn if host_id == HOST else None

    env.app.state.host_registry = _AcpHostRegistry(["agy_acp_permissions:acp:ag"])
    acp_with_cap = await env.client.post(
        "/v1/sessions",
        headers=headers,
        json={"parent_session_id": env.parent.id, "work_type": "acp-tiered"},
    )
    assert acp_with_cap.status_code == 201, acp_with_cap.text
    acp_cap_body = acp_with_cap.json()
    assert acp_cap_body["permission_tier"] == "accept-edits"
    assert acp_cap_body["permission_tier_source"] == "link"
    assert acp_cap_body["permission_tier_state"] == "ready"

    # 8. Independent (same_host / sys_session_open / non-child) admission selects the link
    #    without applying link permissionTier, matching explicit permission_tier placement rules.
    from omnigent.server.schemas import ProjectSessionCreateRequest
    from omnigent.server.session_choice_runtime import admit_create

    independent_body = ProjectSessionCreateRequest(
        host_id=HOST, workspace="/opt/work/project", work_type="pi-tiered"
    )
    async with admit_create(
        env.app, independent_body, env.parent, RESERVED_USER_LOCAL
    ) as selection:
        assert selection is not None
        assert selection.body.agent_id == pi_agent["id"]
        assert selection.body.permission_tier is None
        assert selection.permission_tier_source == "host_default"
        assert selection.choice.permission_tier is None
        assert selection.choice.permission_tier_source == "host_default"


@pytest.fixture
async def project_choice_env(runtime_init, db_uri, tmp_path, mock_llm, monkeypatch):
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.routes import sessions
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests.server.conftest import _app_client

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(HOST, "sample-host", RESERVED_USER_LOCAL)
    project_store = SqlAlchemyProjectStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        project_store=project_store,
        user_preferences_store=prefs,
    )
    app.state.host_store = host_store
    app.state.host_registry = None
    from omnigent.server.routes import _session_create_validation, _workspace_validation
    from omnigent.server.routes._sessions import helpers as helpers_mod
    from omnigent.server.routes._sessions import orchestration as orch_mod

    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=None))
    monkeypatch.setattr(
        _session_create_validation,
        "_authorize_host_for_workspace",
        AsyncMock(return_value="sample-host"),
    )
    monkeypatch.setattr(
        orch_mod,
        "_authorize_host_for_workspace",
        AsyncMock(return_value="sample-host"),
    )
    monkeypatch.setattr(
        _workspace_validation,
        "validate_workspace",
        AsyncMock(side_effect=lambda **kw: kw["workspace"]),
    )
    monkeypatch.setattr(
        orch_mod,
        "validate_workspace",
        AsyncMock(side_effect=lambda **kw: kw["workspace"]),
    )
    monkeypatch.setattr(
        _session_create_validation,
        "validate_existing_host_workspace",
        AsyncMock(side_effect=lambda **kw: kw["workspace"]),
    )
    monkeypatch.setattr(
        helpers_mod,
        "validate_existing_host_workspace",
        AsyncMock(side_effect=lambda **kw: kw["workspace"]),
    )
    async with _app_client(app, mock_llm, tmp_path) as client:
        agents = [await create_test_agent(client, name=f"choice-{index}") for index in range(2)]
        store = app.state.conversation_store
        parent = store.create_conversation(
            agent_id=agents[0]["id"], host_id=HOST, workspace="/opt/work/project"
        )
        links = [
            {
                "agent": agent["id"],
                "model": "test-model",
                "effort": "high",
                "meter": f"pool-{index}",
            }
            for index, agent in enumerate(agents)
        ]
        settings = {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "presets": [
                {"id": f"p{index}", "name": f"Choice {index}", "links": [link]}
                for index, link in enumerate(links)
            ],
            "hosts": {
                HOST: {
                    "work": [
                        [{"preset": "p0", "links": [links[0]], "weight": 1}],
                        [{"preset": "p1", "links": [links[1]], "weight": 1}],
                    ]
                }
            },
            "limits": {"pool-0": {"maxRunning": 1}},
        }
        prefs.replace_session_choice(
            RESERVED_USER_LOCAL, settings, prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
        )
        yield SimpleNamespace(
            app=app,
            client=client,
            store=store,
            prefs=prefs,
            projects=project_store,
            parent=parent,
            agents=agents,
            settings=settings,
        )


@pytest.fixture
async def claude_choice_env(project_choice_env, request):
    env = project_choice_env
    executor = {"type": "omnigent", "config": {"harness": "claude-native"}}
    if (model := getattr(request, "param", None)) is not None:
        executor["model"] = model
    agent = await create_test_agent(
        env.client,
        name="choice-claude",
        include_llm=False,
        executor=executor,
    )
    env.claude_agent_id = agent["id"]
    return env


def save_claude_link(env, schema_version, model, effort=None):
    link = {"agent": env.claude_agent_id, "model": model, "effort": effort}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"][0][0]["links"] = [link]
    if schema_version == 2:
        save_rules(env, [])
    else:
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )


def claude_calling_defaults(agent_id, defaults):
    return {
        "calling_defaults": {
            HOST: {"agent_id": agent_id, "harnesses": {"claude-native": defaults}}
        }
    }


@pytest.mark.asyncio
async def test_strict_pinned_work_drops_excluded_drain(drain_choice_env, db_uri):
    from omnigent.server.session_choice import state_for
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    state = state_for(env.app)
    state.exhausted[owner, "pool-0"] = time.time() + 600
    first = await create(env)
    assert first.status_code == 201, first.text
    assert [lock.pool for lock in env.prefs.session_choice_snapshot(owner).locks.values()] == [
        "pool-1"
    ]
    state.exhausted.clear()
    projects = env.app.state.project_store or SqlAlchemyProjectStore(db_uri)
    env.app.state.project_store = projects
    project = projects.create(
        "e" * 32, "Pinned", None, {"orchestration": {"session_choice": {"pin": "p0"}}}
    )
    result = await create(env, project_id=project.id, require_work_type=True, exclude=["pool-1"])
    assert result.status_code == 201, result.text
    assert result.json()["session_choice"]["pool"] == "pool-0"
    assert (owner, "pool-1") in state.cooldowns
    assert not env.prefs.session_choice_snapshot(owner).locks


@pytest.mark.asyncio
async def test_strict_pin_preview_and_create_resolve_project_default(claude_choice_env):
    env = claude_choice_env
    agent = env.claude_agent_id
    config = claude_calling_defaults(agent, {"model": "opus"})
    config["orchestration"] = {"session_choice": {"pin": "p0"}}
    project = env.projects.create("c" * 32, "Example project", None, config=config)
    env.settings["presets"][0]["links"] = [{"agent": agent, "effort": "high"}]
    env.settings["hosts"][HOST]["work"][0][0]["links"] = [
        {"agent": agent, "model": "opus", "effort": "high"}
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    preview = await env.client.get(
        CHOICE_URL, params={"target_host": HOST, "project": project.id, "profile": "work"}
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["available"] is True, preview.text
    assert preview.json()["resolvedRow"]["model"] == "opus"
    for options in ({}, {"model_override": "opus"}):
        created = await create(
            env, project_id=project.id, require_work_type=True, agent_id=agent, **options
        )
        assert created.status_code == 201, created.text
        assert created.json()["model_override"] == "opus"


@pytest.mark.parametrize("entry", ["ui", "child", "independent", "independent-choice-off"])
@pytest.mark.parametrize(
    ("project_defaults", "overrides", "expected_model", "expected_effort", "source"),
    [
        ({"model": "opus", "effort": "xhigh"}, {}, "opus", "xhigh", "project_host"),
        ({}, {}, "sonnet", "medium", "master"),
        ({}, {"model_override": "haiku", "reasoning_effort": "low"}, "haiku", "low", "explicit"),
    ],
)
async def test_create_with_named_agent_resolves_omitted_calling_fields(
    claude_choice_env,
    monkeypatch,
    entry,
    project_defaults,
    overrides,
    expected_model,
    expected_effort,
    source,
):
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server import session_families
    from omnigent.server.routes.sessions import routes_core

    env = claude_choice_env
    save_claude_link(env, 1, None)
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "calling_defaults",
        {HOST: {"claude-native": {"model": "sonnet", "effort": "medium"}}},
    )
    config = claude_calling_defaults(env.claude_agent_id, project_defaults)
    if entry == "independent-choice-off":
        config["orchestration"] = {"session_choice": "off"}
    project = env.projects.create("c" * 32, "Example project", None, config=config)
    env.store.set_conversation_project(env.parent.id, project.id)
    env.parent = env.store.get_conversation(env.parent.id)
    monkeypatch.setattr(routes_core, "require_orchestration_source", lambda *_a, **_kw: env.parent)
    monkeypatch.setattr(
        session_families, "authorize_sibling_source", lambda *_a, **_kw: env.parent
    )
    body = {
        "agent_id": env.claude_agent_id,
        "host_id": HOST,
        "workspace": "/opt/work/project",
        **overrides,
    }
    if entry == "child":
        response = await create(env, **body, user_named=True)
    else:
        body["project_id"] = project.id
        if entry == "ui":
            response = await env.client.post("/v1/sessions", json=body)
        else:
            response = await env.client.post(
                "/v1/sessions/orchestrated",
                headers={**HEADERS, ORCHESTRATION_SOURCE_HEADER: env.parent.id},
                json={**body, "user_named": True},
            )
    assert response.status_code == 201, response.text
    session = response.json()
    persisted = env.store.get_conversation(session["id"])
    assert session["model_override"] == persisted.model_override == expected_model
    assert session["reasoning_effort"] == persisted.reasoning_effort == expected_effort
    if entry in ("child", "independent"):
        assert session["session_choice"]["model"] == expected_model
        assert session["session_choice"]["effort"] == expected_effort
        assert session["session_choice"]["effortSource"] == source


@pytest.mark.asyncio
@pytest.mark.parametrize("session_choice", ["on", "off", "automatic"])
async def test_explicit_agent_project_defaults_depend_on_choice_reason(
    claude_choice_env,
    monkeypatch,
    session_choice,
):
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server import session_families
    from omnigent.server.routes.sessions import routes_core

    env = claude_choice_env
    save_claude_link(env, 1, None)
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "calling_defaults",
        {HOST: {"claude-native": {"model": "sonnet", "effort": "medium"}}},
    )
    config = claude_calling_defaults(env.claude_agent_id, {"model": "opus", "effort": "xhigh"})
    if session_choice == "automatic":
        # A project agent would bypass automatic choice via the project default.
        del config["calling_defaults"][HOST]["agent_id"]
        config["calling_defaults"][HOST]["harnesses"]["claude-native"]["harness_wide"] = ["model"]
    if session_choice == "off":
        config["orchestration"] = {"session_choice": "off"}
    project = env.projects.create("c" * 32, "Example project", None, config=config)
    env.store.set_conversation_project(env.parent.id, project.id)
    env.parent = env.store.get_conversation(env.parent.id)
    monkeypatch.setattr(routes_core, "require_orchestration_source", lambda *_a, **_kw: env.parent)
    monkeypatch.setattr(
        session_families, "authorize_sibling_source", lambda *_a, **_kw: env.parent
    )

    response = await env.client.post(
        "/v1/sessions/orchestrated",
        headers={**HEADERS, ORCHESTRATION_SOURCE_HEADER: env.parent.id},
        json={
            "agent_id": env.claude_agent_id,
            "choice_reason": "" if session_choice == "automatic" else "Specific agent needed",
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": project.id,
        },
    )
    assert response.status_code == 201, response.text
    session = response.json()
    persisted = env.store.get_conversation(session["id"])
    if session_choice == "automatic":
        assert session["model_override"] == persisted.model_override == "opus"
        assert session["session_choice"]["model"] == "opus"
        return
    assert session["model_override"] == persisted.model_override == "sonnet"
    assert session["reasoning_effort"] == persisted.reasoning_effort == "medium"
    if session_choice == "on":
        assert session["session_choice"]["model"] == "sonnet"
        assert session["session_choice"]["effort"] == "medium"
        assert session["session_choice"]["effortSource"] == "master"


@pytest.mark.parametrize("link_model", ["opus", None])
async def test_routed_child_without_project_inherits_master_effort(
    claude_choice_env, db_uri, link_model
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = claude_choice_env
    save_claude_link(env, 1, link_model)
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "calling_defaults",
        {HOST: {"claude-native": {"effort": "xhigh", "model": "sonnet"}}},
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        HOST, "claude-native", [{"id": "claude-sonnet-5-5", "isDefault": True}], int(time.time())
    )
    env.app.state.host_model_catalog_cache_store = catalogs

    response = await create(env, agent_id=env.claude_agent_id)

    assert response.status_code == 201, response.text
    session = response.json()
    assert (
        session["model_override"] == session["session_choice"]["model"] == (link_model or "sonnet")
    )
    assert session["reasoning_effort"] == "xhigh"
    assert session["session_choice"]["effort"] == "xhigh"
    assert session["session_choice"]["effortSource"] == "master"


async def test_named_default_model_respects_legacy_pool_pause(claude_choice_env):
    env = claude_choice_env
    save_claude_link(env, 1, None)
    env.settings["presets"][1]["links"] = [
        {"agent": env.claude_agent_id, "model": "opus", "maxRunning": 0}
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL, "calling_defaults", {HOST: {"claude-native": {"model": "opus"}}}
    )

    response = await create(env, agent_id=env.claude_agent_id, user_named=True)

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "agent_paused"


async def test_named_default_model_rejects_a_fresh_catalog_miss(claude_choice_env, db_uri):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = claude_choice_env
    save_claude_link(env, 1, None)
    env.prefs.patch_namespace(
        RESERVED_USER_LOCAL,
        "calling_defaults",
        {HOST: {"claude-native": {"model": "retired-model"}}},
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "claude-native", [{"id": "opus", "isDefault": True}], int(time.time()))
    env.app.state.host_model_catalog_cache_store = catalogs

    response = await create(env, agent_id=env.claude_agent_id, user_named=True)

    assert response.status_code == 400, response.text
    assert "retired-model" in response.text
    assert "not offered" in response.text


async def test_named_create_clears_saved_link_model_and_effort(claude_choice_env):
    env = claude_choice_env
    save_claude_link(env, 1, "opus", "xhigh")

    # An agent-initiated named create clearing effort on an effort-capable model is refused.
    refused = await create(
        env,
        agent_id=env.claude_agent_id,
        user_named=True,
        model_override=None,
        reasoning_effort=None,
    )
    assert refused.status_code == 400, refused.text
    assert "gpt" not in refused.text
    assert "claude" in refused.text.lower()
    assert "high" in refused.text

    # Human UI create (without X-Omnigent-Create-Origin: agent) still clears link model/effort.
    response = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Session-Choice": "1"},
        json={
            "parent_session_id": env.parent.id,
            "work_type": "work",
            "agent_id": env.claude_agent_id,
            "user_named": True,
            "model_override": None,
            "reasoning_effort": None,
        },
    )
    assert response.status_code == 201, response.text
    session = response.json()
    assert session["model_override"] is None
    assert session["reasoning_effort"] is None
    assert session.get("reasoning_effort_source") is None
    assert session["session_choice"].get("model") is None
    assert session["session_choice"].get("effort") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", [1, 2], ids=["v1", "v2"])
@pytest.mark.parametrize(
    ("link_model", "link_effort", "defaults", "offered_efforts", "expected_effort"),
    [
        pytest.param(
            "opus", None, {"model": "opus", "effort": "xhigh"}, None, "xhigh", id="same-model"
        ),
        pytest.param(None, None, {"effort": "xhigh"}, ["xhigh"], "xhigh", id="model-less-link"),
        pytest.param(
            "opus",
            "high",
            {"model": "opus", "effort": "xhigh"},
            None,
            "high",
            id="explicit-link-effort",
        ),
        pytest.param(
            "sonnet", None, {"model": "opus", "effort": "xhigh"}, None, None, id="different-model"
        ),
        pytest.param(
            "opus",
            None,
            {"model": "opus", "effort": "xhigh"},
            ["high"],
            None,
            id="unsupported-by-model",
        ),
        pytest.param(
            None, None, {"effort": "xhigh"}, ["high"], None, id="unsupported-by-implicit-model"
        ),
        pytest.param(
            "opus",
            None,
            {"model": "opus", "effort": "minimal"},
            None,
            None,
            id="unsupported-by-harness",
        ),
        pytest.param("opus", None, None, None, None, id="no-project-default"),
    ],
)
async def test_child_choice_effort_uses_matching_project_default(
    claude_choice_env,
    db_uri,
    schema_version,
    link_model,
    link_effort,
    defaults,
    offered_efforts,
    expected_effort,
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = claude_choice_env
    save_claude_link(env, schema_version, link_model, link_effort)
    config = claude_calling_defaults(env.claude_agent_id, defaults) if defaults else {}
    project = env.projects.create("c" * 32, "Example project", None, config=config)
    env.store.set_conversation_project(env.parent.id, project.id)
    if offered_efforts is not None:
        catalogs = HostModelCatalogCacheStore(db_uri)
        catalogs.upsert(
            HOST,
            "claude-native",
            [{"id": "opus", "isDefault": True, "efforts": offered_efforts}],
            int(time.time()),
        )
        env.app.state.host_model_catalog_cache_store = catalogs

    response = await create(env)

    if expected_effort is None:
        assert response.status_code == 400, response.text
        assert "claude" in response.text.lower()
        assert "supported reasoning_effort values" in response.text
        return

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["agent_id"] == env.claude_agent_id
    assert body["model_override"] == (
        "opus" if schema_version == 2 and link_model is None else link_model
    )
    assert body["reasoning_effort"] == expected_effort
    assert env.store.get_conversation(body["id"]).reasoning_effort == expected_effort
    expected_source = "link" if link_effort is not None else "project_host"
    assert body["reasoning_effort_source"] == expected_source
    choice = body["session_choice"]
    assert choice.get("effort") == expected_effort
    assert choice.get("effortSource") == expected_source


@pytest.mark.asyncio
async def test_child_choice_effort_respects_explicit_null(claude_choice_env):
    env = claude_choice_env
    save_claude_link(env, 2, "opus")
    project = env.projects.create(
        "c" * 32,
        "Example project",
        None,
        config=claude_calling_defaults(env.claude_agent_id, {"model": "opus", "effort": "xhigh"}),
    )
    env.store.set_conversation_project(env.parent.id, project.id)

    refused = await create(env, reasoning_effort=None)
    assert refused.status_code == 400, refused.text

    response = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Session-Choice": "1"},
        json={
            "parent_session_id": env.parent.id,
            "work_type": "work",
            "reasoning_effort": None,
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["reasoning_effort"] is None
    assert "effortSource" not in response.json()["session_choice"]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [False, True])
async def test_child_choice_effort_uses_workspace_project(claude_choice_env, monkeypatch, named):
    from omnigent.server.routes._sessions import orchestration

    env = claude_choice_env
    save_claude_link(env, 1 if named else 2, None if named else "opus")
    source, target = (
        env.projects.create(
            project_id,
            name,
            None,
            config=claude_calling_defaults(
                env.claude_agent_id, {"model": model, "effort": effort}
            ),
        )
        for project_id, name, model, effort in (
            ("c" * 32, "Source project", "opus", "xhigh"),
            ("d" * 32, "Workspace project", "sonnet" if named else "opus", "high"),
        )
    )
    env.store.set_conversation_project(env.parent.id, source.id)
    env.app.state.host_registry = SimpleNamespace(get=lambda _: None)
    monkeypatch.setattr(orchestration, "project_owning_workspace", AsyncMock(return_value=target))

    named_args = {"agent_id": env.claude_agent_id, "user_named": True} if named else {}
    response = await create(env, workspace="/opt/work/target", **named_args)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["project_id"] == target.id
    assert body["model_override"] == ("sonnet" if named else "opus")
    assert body["reasoning_effort"] == "high"
    assert body["session_choice"]["effortSource"] == "project_host"


@pytest.mark.asyncio
@pytest.mark.parametrize("claude_choice_env", ["old/opus"], indirect=True)
async def test_child_choice_effort_checks_renamed_default_model(claude_choice_env, db_uri):
    from omnigent.models.model_reference import ALIASES_NAMESPACE
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = claude_choice_env
    save_claude_link(env, 1, None)
    project = env.projects.create(
        "c" * 32,
        "Example project",
        None,
        config=claude_calling_defaults(
            env.claude_agent_id, {"model": "old/opus", "effort": "xhigh"}
        ),
    )
    env.store.set_conversation_project(env.parent.id, project.id)
    env.prefs.patch_namespace(RESERVED_USER_LOCAL, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        HOST, "claude-native", [{"id": "new/opus", "efforts": ["high"]}], int(time.time())
    )
    env.app.state.host_model_catalog_cache_store = catalogs

    refused = await create(env)
    assert refused.status_code == 400, refused.text
    assert "new/opus" in refused.text or "old/opus" in refused.text
    assert "high" in refused.text

    response = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Session-Choice": "1"},
        json={"parent_session_id": env.parent.id, "work_type": "work"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["reasoning_effort"] is None
    assert "effortSource" not in response.json()["session_choice"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claude_choice_env", "catalog_rows", "expected_effort"),
    [
        pytest.param(
            None,
            [{"id": 123, "isDefault": True}, {"id": "opus", "efforts": ["xhigh"]}],
            "xhigh",
            id="malformed-catalog-default",
        ),
        pytest.param(
            "sonnet",
            [
                {"id": "opus", "isDefault": True, "efforts": ["xhigh"]},
                {"id": "sonnet", "efforts": ["high"]},
            ],
            None,
            id="executor-model-beats-catalog-default",
        ),
    ],
    indirect=["claude_choice_env"],
)
async def test_child_choice_effort_checks_native_launch_model(
    claude_choice_env, db_uri, catalog_rows, expected_effort
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = claude_choice_env
    save_claude_link(env, 1, None)
    project = env.projects.create(
        "c" * 32,
        "Example project",
        None,
        config=claude_calling_defaults(env.claude_agent_id, {"effort": "xhigh"}),
    )
    env.store.set_conversation_project(env.parent.id, project.id)
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(HOST, "claude-native", catalog_rows, int(time.time()))
    env.app.state.host_model_catalog_cache_store = catalogs

    response = await create(env)

    if expected_effort is None:
        assert response.status_code == 400, response.text
        human = await env.client.post(
            "/v1/sessions",
            headers={"X-Omnigent-Session-Choice": "1"},
            json={"parent_session_id": env.parent.id, "work_type": "work"},
        )
        assert human.status_code == 201, human.text
        assert human.json()["reasoning_effort"] is None
        return

    assert response.status_code == 201, response.text
    assert response.json()["reasoning_effort"] == expected_effort


@pytest.mark.asyncio
async def test_project_blocked_agents_enforced_at_funnel_choice_routing_and_subagent(
    project_choice_env, monkeypatch
):
    """Scenarios 1-6, 30: funnel, '*', other host, host None, choice, Smart Routing, sub-agent."""
    env = project_choice_env
    projects = env.projects
    agent_a = env.agents[0]["id"]
    agent_b = env.agents[1]["id"]
    other_host = "2" * 32
    env.app.state.host_store.upsert_on_connect(other_host, "other-host", RESERVED_USER_LOCAL)

    # Create project blocking agent_a on HOST only
    proj = projects.create(
        "a" * 32,
        "Alpha",
        None,
        config={"blocked_agents": {HOST: [agent_a]}},
    )
    proj_id = proj.id

    # Scenario 1: direct POST /v1/sessions with blocked agent on HOST → 409 naming P, A, H
    r1 = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
        },
    )
    assert r1.status_code == 409, r1.text
    err1 = r1.json()["error"]
    assert err1["code"] == "agent_blocked_for_project"
    assert "Alpha" in err1["message"]
    assert "sample-host" in err1["message"]

    # Scenario 3: other host unaffected
    r3 = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": other_host,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
        },
    )
    assert r3.status_code == 201, r3.text

    # Scenario 4: host None allowed when blocked only on HOST; blocked when '*' includes agent_a
    r4_ok = await env.client.post(
        "/v1/sessions",
        json={"agent_id": agent_a, "project_id": proj_id},
    )
    assert r4_ok.status_code == 201, r4_ok.text

    # Scenario 5: session choice auto skips agent_a (blocked_for_project) and picks agent_b
    r5 = await create(env, project_id=proj_id, host_id=HOST, workspace="/opt/work/project")
    assert r5.status_code == 201, r5.text
    assert r5.json()["agent_id"] == agent_b
    rec = choice_record(env.store.get_conversation(r5.json()["id"]))
    assert rec is not None
    assert any(
        s["link"]["agent"] == agent_a and s["why"] == "blocked_for_project"
        for s in rec.get("skipped", [])
    )

    # Scenario 6: session choice named pick with blocked agent → 409
    r6 = await create(
        env,
        project_id=proj_id,
        host_id=HOST,
        workspace="/opt/work/project",
        agent_id=agent_a,
        user_named=True,
    )
    assert r6.status_code == 409, r6.text
    assert r6.json()["error"]["code"] == "agent_blocked_for_project"

    # Scenario 30 (sub-agent): runner sub-agent of a running session is exempt after blocking;
    # blank sub_agent_name is rejected (400) and mismatched parent agent is still blocked (409).
    r30_blank = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
            "sub_agent_name": "   ",
        },
    )
    assert r30_blank.status_code == 400, r30_blank.text

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
    from omnigent.server.routes._sessions import orchestration as orch_mod

    monkeypatch.setattr(orch_mod, "_require_declared_subagent", lambda **_kw: None)

    parent_b = env.store.create_conversation(
        agent_id=agent_b, host_id=HOST, project_id=proj_id, workspace="/opt/work/project"
    )
    r30_spoof = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
            "parent_session_id": parent_b.id,
            "sub_agent_name": "helper-worker",
        },
    )
    assert r30_spoof.status_code == 409, r30_spoof.text
    assert r30_spoof.json()["error"]["code"] == "agent_blocked_for_project"

    parent_a = env.store.create_conversation(
        agent_id=agent_a, host_id=HOST, project_id=proj_id, workspace="/opt/work/project"
    )
    # Without runner authentication, sub_agent_name does NOT bypass the project blocklist.
    r30_unauth_sub = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
            "parent_session_id": parent_a.id,
            "sub_agent_name": "helper-worker",
        },
    )
    assert r30_unauth_sub.status_code == 409, r30_unauth_sub.text

    monkeypatch.setattr(
        env.app.state, "runner_tunnel_tokens", frozenset({"tok-sub"}), raising=False
    )
    r30_sub = await env.client.post(
        "/v1/sessions",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: "tok-sub"},
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
            "parent_session_id": parent_a.id,
            "sub_agent_name": "helper-worker",
            "reasoning_effort": "high",
        },
    )
    assert r30_sub.status_code == 201, r30_sub.text

    # Scenario 30 (Smart Routing): harness_override=auto rebinding to blocked agent → 409
    from omnigent.server.routes._sessions import orchestration as orch_mod

    with monkeypatch.context() as mp:
        mp.setattr(
            orch_mod,
            "native_coding_agent_for_agent_name",
            lambda name: "claude-native" if name == "choice-1" else None,
        )
        mp.setattr(
            orch_mod,
            "_resolve_native_smart_routing",
            AsyncMock(return_value=("choice-0", None, None, None)),
        )
        mp.setattr(
            env.app.state.agent_store,
            "get_by_name",
            lambda name: env.app.state.agent_store.get(agent_a) if name == "choice-0" else None,
        )
        r30_sr = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_b,
                "harness_override": "auto",
                "host_id": HOST,
                "workspace": "/opt/work/project",
                "project_id": proj_id,
            },
        )
    assert r30_sr.status_code == 409, r30_sr.text
    assert r30_sr.json()["error"]["code"] == "agent_blocked_for_project"

    # Scenarios 2 & 4 ('*'): all-hosts block refuses both other_host and host=None
    projects.update(proj_id, user_id=None, config={"blocked_agents": {"*": [agent_a]}})
    r2 = await env.client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_a,
            "host_id": other_host,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
        },
    )
    assert r2.status_code == 409
    r4_star = await env.client.post(
        "/v1/sessions",
        json={"agent_id": agent_a, "project_id": proj_id},
    )
    assert r4_star.status_code == 409


@pytest.mark.asyncio
async def test_j1_independent_opens_use_project_host_default_and_respect_boundaries(
    project_choice_env, monkeypatch
):
    """Scenarios 19, 20, 21, 23: J1 with/without session choice, naming, and boundaries."""
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server import session_families
    from omnigent.server.routes.sessions import routes_core

    env = project_choice_env
    monkeypatch.setattr(
        routes_core, "require_orchestration_source", lambda *_args, **_kwargs: env.parent
    )
    monkeypatch.setattr(
        session_families, "authorize_sibling_source", lambda *_args, **_kwargs: env.parent
    )
    projects = env.projects
    agent_a = env.agents[0]["id"]
    agent_b = env.agents[1]["id"]
    # Project P: default agent on HOST is agent_b with model "opus-default"
    proj = projects.create(
        "b" * 32,
        "J1Project",
        None,
        config={
            "calling_defaults": {
                HOST: {
                    "agent_id": agent_b,
                    "harnesses": {"claude-sdk": {"model": "opus-default"}},
                }
            },
            "orchestration": {"session_choice": {"pin": "p0"}},
        },
    )
    proj_id = proj.id
    # File parent in proj_id so opener's project is proj_id
    env.store.set_conversation_project(env.parent.id, proj_id)
    env.parent = env.store.get_conversation(env.parent.id)

    from omnigent.server.schemas import ProjectSessionCreateRequest
    from omnigent.server.session_choice_runtime import _AdmitBodyOverride, admit_create

    # Scenario 19: independent create with session choice active, no agent → J1 override
    body_19 = ProjectSessionCreateRequest(
        host_id=HOST, workspace="/opt/work/project", work_type="work"
    )
    async with admit_create(env.app, body_19, env.parent, None) as sel_19:
        assert isinstance(sel_19, _AdmitBodyOverride)
        assert "agent_id" not in sel_19.body.model_fields_set

    # Scenario 20a: reasonless agent_id=agent_a with session choice active → J1 strips it → agent_b
    body_20a = ProjectSessionCreateRequest(
        agent_id=agent_a, host_id=HOST, workspace="/opt/work/project", work_type="work"
    )
    async with admit_create(env.app, body_20a, env.parent, None) as sel_20a:
        assert isinstance(sel_20a, _AdmitBodyOverride)
        assert "agent_id" not in sel_20a.body.model_fields_set

    # Scenario 20b: user_named=True agent_id=agent_a → named, NOT overridden by J1
    body_20b = ProjectSessionCreateRequest(
        agent_id=agent_a,
        user_named=True,
        host_id=HOST,
        workspace="/opt/work/project",
        work_type="work",
    )
    async with admit_create(env.app, body_20b, env.parent, None) as sel_20b:
        assert sel_20b is not None
        assert not isinstance(sel_20b, _AdmitBodyOverride)
        assert sel_20b.body.agent_id == agent_a

    # Scenario 23b: independent create with explicit project_id=None → unfiled, J1 does NOT fire
    body_23_null = ProjectSessionCreateRequest(
        project_id=None, host_id=HOST, workspace="/opt/work/project", work_type="work"
    )
    async with admit_create(env.app, body_23_null, env.parent, None) as sel_23_null:
        assert sel_23_null is not None
        assert not isinstance(sel_23_null, _AdmitBodyOverride)
        assert sel_23_null.body.agent_id == agent_a

    # Scenario 23a: child create in P keeps session choice pin ("p0" -> agent_a), NOT J1
    r23_child = await create(env, project_id=proj_id, host_id=HOST, workspace="/opt/work/project")
    assert r23_child.status_code == 201, r23_child.text
    assert r23_child.json()["agent_id"] == agent_a
    assert choice_record(env.store.get_conversation(r23_child.json()["id"])) is not None

    # Scenario 21: project session_choice="off", independent orchestrated create without agent_id
    # gets project default agent_b, while explicit agent_id=agent_a keeps agent_a
    projects.update(
        proj_id,
        user_id=None,
        config={
            "calling_defaults": {
                HOST: {
                    "agent_id": agent_b,
                    "harnesses": {"claude-sdk": {"model": "opus-default", "effort": "high"}},
                }
            },
            "orchestration": {"session_choice": "off"},
        },
    )

    # Scenario 21: omit both project_id and agent_id without choice header → J1 fills default
    r21_no_choice_hdr = await env.client.post(
        "/v1/sessions/orchestrated",
        headers={ORCHESTRATION_SOURCE_HEADER: env.parent.id},
        json={"host_id": HOST, "workspace": "/opt/work/project"},
    )
    assert r21_no_choice_hdr.status_code == 201, r21_no_choice_hdr.text
    assert r21_no_choice_hdr.json()["agent_id"] == agent_b

    r21_default = await env.client.post(
        "/v1/sessions/orchestrated",
        headers={**HEADERS, ORCHESTRATION_SOURCE_HEADER: env.parent.id},
        json={"host_id": HOST, "workspace": "/opt/work/project", "project_id": proj_id},
    )
    assert r21_default.status_code == 201, r21_default.text
    assert r21_default.json()["agent_id"] == agent_b
    assert choice_record(env.store.get_conversation(r21_default.json()["id"])) is None

    r21_named = await env.client.post(
        "/v1/sessions/orchestrated",
        headers={**HEADERS, ORCHESTRATION_SOURCE_HEADER: env.parent.id},
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "project_id": proj_id,
            "reasoning_effort": "high",
        },
    )
    assert r21_named.status_code == 201, r21_named.text
    assert r21_named.json()["agent_id"] == agent_a


@pytest.mark.asyncio
async def test_running_limits_count_only_child_sessions_across_admission_queue_and_preview(
    choice_env, choice_settings_client, monkeypatch
):
    env = choice_env
    agent = env.agents[0]["id"]
    now = int(time.time())
    env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
    # Clear legacy pool caps so v2 scoped and multi-member rules alone decide admission/hold.
    env.settings["limits"] = {}
    env.settings["schemaVersion"] = 2
    env.settings["limitRules"] = [
        {"id": "agent-cap", "agent": agent, "model": "test-model", "maxRunning": 2},
        {
            "id": "group-cap",
            "members": [{"agent": agent, "host": HOST, "model": "test-model"}],
            "maxRunning": 2,
        },
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    def mark_running(conv_id: str, runner_hex: str) -> None:
        env.store.set_runner_id(conv_id, runner_hex)
        bound = env.store.get_conversation(conv_id).runner_id
        assert bound is not None
        env.store.touch_runner_liveness([bound], now)
        env.store.set_session_live_status(conv_id, "running")

    # Mother calling sys_session_create plus three additional running top-level mothers
    # (including one carrying a persisted active admitted@ slot label) must never consume slots.
    mark_running(env.parent.id, "a" * 32)
    mothers = [env.parent.id]
    for index in range(3):
        mother = env.store.create_conversation(
            agent_id=agent,
            host_id=HOST,
            workspace="/opt/work/project",
            model_override="test-model",
            labels=(
                {CHOICE_LABEL: json.dumps({"pool": "pool-0", "model": "test-model"})}
                if index == 0
                else None
            ),
        )
        mark_running(mother.id, f"{index + 1}" * 32)
        if index == 0:
            # Stamp admitted@ after set_session_live_status (which clears prior markers).
            env.store.set_labels(mother.id, {SLOT_LABEL: f"admitted@{HOST}@pool-0@{now}"})
            assert env.store.get_conversation(mother.id).labels[SLOT_LABEL].startswith("admitted@")
        mothers.append(mother.id)

    for mother_id in mothers:
        assert not holds_slot(env.store.get_conversation(mother_id), now)

    first = await create(env)
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["session_choice"]["outcome"] == "pick"
    assert first_body["session_choice"]["effectiveLimits"]["maxRunning"]["runningCount"] == 0
    mark_running(first_body["id"], "b" * 32)

    second = await create(env)
    assert second.status_code == 201, second.text
    second_body = second.json()
    assert second_body["session_choice"]["outcome"] == "pick"
    assert second_body["session_choice"]["effectiveLimits"]["maxRunning"]["runningCount"] == 1
    mark_running(second_body["id"], "c" * 32)

    # Third child hits v2 maxRunning=2 and queues, reporting only the two running children.
    third = await create(env)
    assert third.status_code == 201, third.text
    third_body = third.json()
    assert third_body["session_choice"]["outcome"] == "hold"
    assert third_body["startup"]["reason"] == "pool_full"
    expected_children = {first_body["id"], second_body["id"]}
    skipped_first = third_body["session_choice"]["skipped"][0]
    assert skipped_first["ruleId"] in {"agent-cap", "group-cap"}
    assert set(skipped_first["running"]) == expected_children

    # Preview (candidate and selection) and meters all agree on the exact child-only count.
    candidate = await choice_settings_client.post(
        f"{CHOICE_URL}/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "candidate": {"agent_id": agent, "model": "test-model"},
            "include_running": True,
        },
    )
    assert candidate.status_code == 200, candidate.text
    cap = candidate.json()["effectiveLimits"]["maxRunning"]
    assert cap["runningCount"] == 2
    assert set(cap["runningSessionIds"]) == expected_children
    assert {rule["ruleId"] for rule in cap["bindingRules"]} == {"agent-cap", "group-cap"}
    assert all(
        rule["runningCount"] == 2 and set(rule["runningSessionIds"]) == expected_children
        for rule in cap["bindingRules"]
    )
    assert candidate.json()["check"] == {"state": "blocked", "reason": "busy"}

    selection = await choice_settings_client.post(
        f"{CHOICE_URL}/preview",
        json={"mode": "selection", "host_id": HOST, "work_type": "work", "include_running": True},
    )
    assert selection.status_code == 200, selection.text
    assert selection.json()["outcome"] == "hold"
    assert selection.json()["skipped"][0]["ruleId"] in {"agent-cap", "group-cap"}
    assert set(selection.json()["skipped"][0]["running"]) == expected_children

    meters = await choice_settings_client.get(f"{CHOICE_URL}/meters", params={"host_id": HOST})
    assert meters.status_code == 200, meters.text
    assert set(meters.json()["running"]["pool-0"]) == expected_children

    # Queued child stays held while two children run, and admits once a child frees even with
    # all four top-level mothers still running.
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, third_body["id"], HOST)
    queue._start.assert_not_awaited()

    env.store.set_session_live_status(first_body["id"], "idle")
    assert await queue.release(env.app, third_body["id"], HOST)
    queue._start.assert_awaited_once()
    released = choice_record(env.store.get_conversation(third_body["id"]))
    assert released is not None
    assert released["outcome"] == "pick"
    assert released["effectiveLimits"]["maxRunning"]["runningCount"] == 1

    # After release, preview and meters show the remaining running child plus the admitted child.
    after_children = {second_body["id"], third_body["id"]}
    after_preview = await choice_settings_client.post(
        f"{CHOICE_URL}/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "candidate": {"agent_id": agent, "model": "test-model"},
            "include_running": True,
        },
    )
    assert after_preview.status_code == 200, after_preview.text
    assert set(after_preview.json()["effectiveLimits"]["maxRunning"]["runningSessionIds"]) == (
        after_children
    )
    after_meters = await choice_settings_client.get(
        f"{CHOICE_URL}/meters", params={"host_id": HOST}
    )
    assert after_meters.status_code == 200, after_meters.text
    assert set(after_meters.json()["running"]["pool-0"]) == after_children
    for mother_id in mothers:
        assert env.store.get_conversation(mother_id).live_status == "running"


@pytest.mark.asyncio
async def test_running_pools_uses_loaded_page_ancestors_when_parent_lookup_fails(
    choice_env, monkeypatch
):
    from omnigent.server.session_choice import LimitScope, parse_session_choice
    from omnigent.server.session_choice_runtime import running_pools, session_products
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    env = choice_env
    permissions = SqlAlchemyPermissionStore(env.store.storage_location)
    permissions.ensure_user("owner@example.test")
    permissions.grant("owner@example.test", env.parent.id, 4)
    child = occupied(env)
    # A second child whose parent is absent from this page (as across pagination boundaries)
    # must still fail closed when ancestor store reads fail.
    other_parent = env.store.create_conversation(
        agent_id=env.agents[1]["id"], host_id=HOST, workspace="/opt/work/project"
    )
    permissions.grant("owner@example.test", other_parent.id, 4)
    orphan_child = occupied(env, agent=env.agents[1]["id"], parent_id=other_parent.id)
    env.app.state.permission_store = permissions

    original_list = env.store.list_conversations

    def list_without_other_parent(*args, **kwargs):
        page = original_list(*args, **kwargs)
        page.data = [row for row in page.data if row.id != other_parent.id]
        return page

    def fail_ancestor_read(*args, **kwargs):
        raise RuntimeError("ancestor lookup unavailable")

    monkeypatch.setattr(env.store, "list_conversations", list_without_other_parent)
    monkeypatch.setattr(env.store, "get_conversations", fail_ancestor_read)
    monkeypatch.setattr(env.store, "get_conversation", fail_ancestor_read)

    settings = parse_session_choice(env.settings)
    snapshot = running_pools(
        env.app,
        "owner@example.test",
        settings,
        session_products(env.app, settings),
        time.time(),
    )
    assert snapshot.scoped(LimitScope(agent=env.agents[0]["id"], host=HOST)) == (child.id,)
    assert snapshot.get("pool-0") == (child.id,)
    assert snapshot.scoped(LimitScope(agent=env.agents[1]["id"], host=HOST)) is None
    assert any(
        row.session_id == orphan_child.id and not row.owner_known for row in snapshot.identities
    )


@pytest.mark.asyncio
async def test_legacy_pool_max_running_ignores_running_top_level_sessions(
    choice_env, choice_settings_client
):
    env = choice_env
    agent = env.agents[0]["id"]
    now = int(time.time())
    env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
    env.settings["limits"] = {"pool-0": {"maxRunning": 1}}
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    for index in range(2):
        mother = env.store.create_conversation(
            agent_id=agent,
            host_id=HOST,
            workspace="/opt/work/project",
            model_override="test-model",
            labels={CHOICE_LABEL: json.dumps({"pool": "pool-0"})},
        )
        env.store.set_runner_id(mother.id, f"{index + 4}" * 32)
        env.store.touch_runner_liveness([f"{index + 4}" * 32], now)
        env.store.set_session_live_status(mother.id, "running")

    first = await create(env)
    assert first.status_code == 201, first.text
    assert first.json()["session_choice"]["outcome"] == "pick"

    second = await create(env)
    assert second.status_code == 201, second.text
    assert second.json()["session_choice"]["outcome"] == "hold"
    assert second.json()["session_choice"]["skipped"][0]["running"] == [first.json()["id"]]

    meters = await choice_settings_client.get(f"{CHOICE_URL}/meters", params={"host_id": HOST})
    assert meters.status_code == 200, meters.text
    assert meters.json()["running"]["pool-0"] == [first.json()["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("named_flag", ["user_named", "choice_reason"])
@pytest.mark.parametrize("scope", ["link", "pool", "rule"])
async def test_paused_agent_refuses_named_create_skips_auto_and_keeps_running(
    choice_env, named_flag, scope
):
    from omnigent.server.session_choice import PAUSED_REASON

    env = choice_env
    agent0 = env.agents[0]["id"]
    agent1 = env.agents[1]["id"]
    now = int(time.time())
    running_conv = env.store.create_conversation(
        agent_id=agent0,
        parent_conversation_id=env.parent.id,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        model_override="test-model",
    )
    env.store.set_runner_id(running_conv.id, "9" * 32)
    env.store.touch_runner_liveness(["9" * 32], now)
    env.store.set_session_live_status(running_conv.id, "running")

    if scope == "link":
        env.settings["hosts"][HOST]["work"][0][0]["links"][0] = {
            "agent": agent0,
            "model": "test-model",
            "maxRunning": 0,
        }
    elif scope == "pool":
        env.settings["limits"] = {"pool-0": {"maxRunning": 0}}
    else:
        env.settings.update(
            schemaVersion=2,
            limits={},
            limitRules=[{"id": "pause-0", "agent": agent0, "maxRunning": 0}],
        )
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    auto = await create(env)
    assert auto.status_code == 201, auto.text
    assert auto.json()["agent_id"] == agent1
    assert auto.json()["session_choice"]["skipped"][0]["why"] == "paused"

    named_kwargs = (
        {"agent_id": agent0, "user_named": True}
        if named_flag == "user_named"
        else {"agent_id": agent0, "choice_reason": "Want paused agent"}
    )
    refused = await create(env, **named_kwargs)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "agent_paused"
    assert detail["reason"] == PAUSED_REASON
    assert detail["next"]["outcome"] == "pick"
    assert detail["next"]["agent"] == agent1

    explicit_model = await create(env, **named_kwargs, model_override="test-model")
    assert explicit_model.status_code == 409, explicit_model.text
    assert explicit_model.json()["detail"]["code"] == "agent_paused"

    # Existing running session is never touched by setting maxRunning=0.
    kept = env.store.get_conversation(running_conv.id)
    assert kept is not None and not kept.archived_at
    assert kept.live_status == "running"


@pytest.mark.asyncio
async def test_paused_all_tiers_refuses_without_queuing_even_when_if_full_is_queue(choice_env):
    from omnigent.server.session_choice import PAUSED_REASON

    env = choice_env
    env.settings["hosts"][HOST]["work"] = [
        [{"links": [{"agent": env.agents[0]["id"], "model": "test-model", "maxRunning": 0}]}]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    auto = await create(env)
    assert auto.status_code == 409, auto.text
    detail = auto.json()["detail"]
    assert detail["code"] == "session_choice_ask"
    assert detail["outcome"] == "ask"
    assert detail["reason"] == PAUSED_REASON


@pytest.mark.asyncio
async def test_named_create_without_model_reports_paused_on_unconditional_v2_rule(choice_env):
    from omnigent.server.session_choice import PAUSED_REASON

    env = choice_env
    agent1 = env.agents[1]["id"]
    env.settings["hosts"][HOST]["work"].pop()
    env.settings.update(
        schemaVersion=2,
        limits={},
        limitRules=[{"id": "pause-a1", "agent": agent1, "maxRunning": 0}],
    )
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    refused = await create(env, agent_id=agent1, user_named=True)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "agent_paused"
    assert refused.json()["detail"]["reason"] == PAUSED_REASON


@pytest.mark.asyncio
async def test_named_create_ignores_zero_cap_on_other_host(choice_env):
    env = choice_env
    agent0 = env.agents[0]["id"]
    env.settings["limits"] = {"pool-other": {"maxRunning": 0}}
    env.settings["presets"][0]["links"] = [
        {"agent": agent0, "model": "test-model", "effort": "high"}
    ]
    env.settings["hosts"][HOST]["work"] = [
        [{"links": [{"agent": agent0, "model": "test-model", "effort": "high"}]}]
    ]
    env.settings["hosts"]["2" * 32] = {
        "work": [
            [
                {
                    "links": [
                        {
                            "agent": agent0,
                            "model": "test-model",
                            "effort": "high",
                            "meter": "pool-other",
                        }
                    ]
                }
            ]
        ]
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    allowed = await create(
        env,
        agent_id=agent0,
        model_override="test-model",
        reasoning_effort="high",
        choice_reason="Needs host A",
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["session_choice"]["pool"] == "claude:test-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["rule", "link"])
async def test_queued_session_stays_held_while_paused_and_releases_when_reopened(
    choice_env, monkeypatch, scope
):
    env = choice_env
    agent0 = env.agents[0]["id"]

    def set_cap(cap: int) -> None:
        if scope == "rule":
            save_rules(env, [{"id": "cap", "agent": agent0, "maxRunning": cap}])
            return
        env.settings["limits"] = {}
        env.settings["presets"][0]["links"] = [
            {"agent": agent0, "model": "test-model", "effort": "high"}
        ]
        env.settings["hosts"][HOST]["work"] = env.settings["hosts"][HOST]["work"][:1]
        env.settings["hosts"][HOST]["work"][0][0]["links"] = [
            {"agent": agent0, "model": "test-model", "effort": "high", "maxRunning": cap}
        ]
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )

    set_cap(1)
    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    env.store.set_runner_id(first_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(time.time()))
    env.store.set_session_live_status(first_id, "running")

    second = await create(env)
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]
    assert second.json()["session_choice"]["outcome"] == "hold"

    # Pause while first finishes: held session must remain queued instead of admitting.
    env.store.set_session_live_status(first_id, "idle")
    set_cap(0)
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, second_id, HOST)
    queue._start.assert_not_awaited()

    # Reopen cap to 1: held session admits cleanly.
    set_cap(1)
    assert await queue.release(env.app, second_id, HOST)
    queue._start.assert_awaited_once()


@pytest.mark.asyncio
async def test_named_create_v1_ignores_other_host_pool_without_presets(choice_env):
    env = choice_env
    agent0 = env.agents[0]["id"]
    agent1 = env.agents[1]["id"]
    env.settings["schemaVersion"] = 1
    env.settings["limits"] = {"other-pool": {"maxRunning": 0}}
    env.settings["presets"] = []
    # Host ID sorting before active HOST must not leak its meter/pool into HOST's named create.
    env.settings["hosts"] = {
        "0" * 32: {
            "work": [
                [
                    {
                        "links": [
                            {
                                "agent": agent0,
                                "model": "test-model",
                                "effort": "high",
                                "meter": "other-pool",
                            }
                        ]
                    }
                ]
            ]
        },
        HOST: {
            "work": [[{"links": [{"agent": agent1, "model": "test-model", "effort": "high"}]}]]
        },
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    allowed = await create(
        env,
        agent_id=agent0,
        model_override="test-model",
        reasoning_effort="high",
        choice_reason="Needs host A",
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["session_choice"]["pool"] == "claude:test-model"


@pytest.mark.asyncio
async def test_queued_session_matches_recorded_bound_pool_against_live_links(
    choice_env, monkeypatch
):
    env = choice_env
    agent0 = env.agents[0]["id"]

    def configure(*, pool_a_cap: int, tier1_link_cap: int) -> None:
        env.settings["presets"] = [
            {
                "id": "p0",
                "name": "Pool A",
                "links": [
                    {"agent": agent0, "model": "test-model", "meter": "pool-a", "effort": "high"}
                ],
            },
            {
                "id": "p1",
                "name": "Direct",
                "links": [{"agent": agent0, "model": "test-model", "effort": "high"}],
            },
        ]
        env.settings["limits"] = {"pool-a": {"maxRunning": pool_a_cap}}
        env.settings["hosts"][HOST]["work"] = [
            [
                {
                    "preset": "p0",
                    "links": [
                        {
                            "agent": agent0,
                            "model": "test-model",
                            "meter": "pool-a",
                            "effort": "high",
                        }
                    ],
                }
            ],
            [
                {
                    "preset": "p1",
                    "links": [
                        {
                            "agent": agent0,
                            "model": "test-model",
                            "effort": "high",
                            "maxRunning": tier1_link_cap,
                        }
                    ],
                }
            ],
        ]
        env.prefs.replace_session_choice(
            RESERVED_USER_LOCAL,
            env.settings,
            env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
        )

    # Hold second session on Tier 1 (claude:test-model) while Tier 0 (pool-a) is paused.
    configure(pool_a_cap=0, tier1_link_cap=1)
    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    assert first.json()["session_choice"]["pool"] == "claude:test-model"
    env.store.set_runner_id(first_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(time.time()))
    env.store.set_session_live_status(first_id, "running")

    second = await create(env)
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]
    assert second.json()["session_choice"]["outcome"] == "hold"
    assert second.json()["session_choice"]["pool"] == "claude:test-model"

    env.store.set_session_live_status(first_id, "idle")
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())

    # Tier 0 opens while bound Tier 1 link is paused: must stay held.
    configure(pool_a_cap=1, tier1_link_cap=0)
    assert not await queue.release(env.app, second_id, HOST)
    queue._start.assert_not_awaited()

    # Tier 0 pauses while bound Tier 1 link reopens: must admit cleanly.
    configure(pool_a_cap=0, tier1_link_cap=1)
    assert await queue.release(env.app, second_id, HOST)
    queue._start.assert_awaited_once()


@pytest.mark.asyncio
async def test_queued_codex_routed_session_ignores_unmapped_modelless_meter_pause(
    choice_env, db_uri, monkeypatch
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    agent0 = env.agents[0]["id"]
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    env.app.state.host_model_catalog_cache_store = catalogs
    catalogs.upsert(HOST, "codex-native", [{"id": "route-b/gpt-example"}], int(time.time()))

    env.settings["codexRoutePools"] = {"route-b": "pool-b"}
    env.settings["presets"] = [
        {
            "id": "p0",
            "name": "Routed",
            "links": [{"agent": agent0, "model": "route-b/gpt-example", "effort": "high"}],
        }
    ]
    env.settings["limits"] = {"pool-b": {"maxRunning": 1}}
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "preset": "p0",
                "links": [{"agent": agent0, "model": "route-b/gpt-example", "effort": "high"}],
            }
        ]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    assert first.json()["session_choice"]["pool"] == "pool-b"
    env.store.set_runner_id(first_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(time.time()))
    env.store.set_session_live_status(first_id, "running")

    second = await create(env)
    assert second.status_code == 201, second.text
    second_id = second.json()["id"]
    assert second.json()["session_choice"]["outcome"] == "hold"
    assert second.json()["session_choice"]["pool"] == "pool-b"

    env.store.set_session_live_status(first_id, "idle")
    # Model-less fallback row carries unmapped meter="pool-a"; only bound pool-b's pause applies.
    env.settings["presets"] = [
        {
            "id": "p0",
            "name": "Fallback",
            "links": [{"agent": agent0, "meter": "pool-a", "effort": "high"}],
        }
    ]
    env.settings["hosts"][HOST]["work"] = [
        [{"preset": "p0", "links": [{"agent": agent0, "meter": "pool-a", "effort": "high"}]}]
    ]
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())

    env.settings["limits"] = {"pool-a": {"maxRunning": 1}, "pool-b": {"maxRunning": 0}}
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    assert not await queue.release(env.app, second_id, HOST)
    queue._start.assert_not_awaited()

    env.settings["limits"] = {"pool-a": {"maxRunning": 0}, "pool-b": {"maxRunning": 1}}
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    assert await queue.release(env.app, second_id, HOST)
    queue._start.assert_awaited_once()


@pytest.mark.asyncio
async def test_f2_require_work_type_child_omitted_unknown_and_alias(choice_env):
    """Strict require_work_type refuses omitted/unknown ids cleanly; omitted keeps legacy."""
    env = choice_env
    settings = deepcopy(env.settings)
    settings["workTypes"] = [
        {"id": "work", "label": "Work"},
        {"id": "small-design", "label": "Small", "aliases": ["small-ui"]},
    ]
    settings["hosts"][HOST]["small-design"] = [
        [{"preset": "p1", "links": [settings["presets"][1]["links"][0]]}]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    # Legacy behavior untouched when require_work_type omitted.
    legacy_omitted = await env.client.post(
        "/v1/sessions", headers=HEADERS, json={"parent_session_id": env.parent.id}
    )
    assert legacy_omitted.status_code == 201, legacy_omitted.text
    assert legacy_omitted.json()["session_choice"]["flags"] == ["work_type_omitted"]

    legacy_unknown = await create(env, work_type="orchestration")
    assert legacy_unknown.status_code == 201, legacy_unknown.text
    assert legacy_unknown.json()["session_choice"]["flags"] == ["unknown_work_type"]

    before_count = len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)

    # Strict: omitted and unknown work_types refuse with 409 and create no conversation row.
    strict_omitted = await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={"parent_session_id": env.parent.id, "require_work_type": True},
    )
    assert strict_omitted.status_code == 409, strict_omitted.text
    assert strict_omitted.json()["detail"]["code"] == "work_type_required"
    assert set(strict_omitted.json()["detail"]["eligible_work_types"]) == {"work", "small-design"}

    strict_unknown = await create(env, work_type="orchestration", require_work_type=True)
    assert strict_unknown.status_code == 409, strict_unknown.text
    assert strict_unknown.json()["detail"]["code"] == "unknown_work_type"
    assert "small-design" in strict_unknown.json()["detail"]["eligible_work_types"]

    assert (
        len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
        == before_count
    )

    # Strict: enabled alias resolves to exact profile row and creates child.
    strict_alias = await create(env, work_type="small-ui", require_work_type=True)
    assert strict_alias.status_code == 201, strict_alias.text
    assert strict_alias.json()["session_choice"]["work_type"] == "small-design"
    assert strict_alias.json()["agent_id"] == env.agents[1]["id"]


@pytest.mark.asyncio
async def test_strict_effort_checks_executor_model_and_rejects_another_harness(choice_env, db_uri):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    agent = await create_test_agent(
        env.client,
        name="executor-default",
        executor={"type": "omnigent", "model": "on-agent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["hosts"][HOST]["work"] = [[{"links": [{"agent": agent["id"], "meter": "p"}]}]]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        HOST,
        "codex-native",
        [
            {"id": "other", "isDefault": True, "supportedReasoningEfforts": []},
            {"id": "on-agent", "supportedReasoningEfforts": [{"reasoningEffort": "persistent"}]},
        ],
        time.time(),
    )
    env.app.state.host_model_catalog_cache_store = catalogs
    options = {"agent_id": agent["id"], "require_work_type": True}
    denied = await create(env, harness_override="antigravity-native", **options)
    assert denied.status_code == 409, denied.text
    assert denied.json()["detail"]["code"] == "named_choice_conflict"
    accepted = await create(env, reasoning_effort="persistent", **options)
    assert accepted.status_code == 201, accepted.text
    assert accepted.json()["reasoning_effort"] == "persistent"


@pytest.mark.asyncio
async def test_strict_registered_codex_matches_agent_model_and_effort(
    choice_env, db_uri, monkeypatch
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = choice_env
    agent = await create_test_agent(
        env.client,
        name="delivery-helper",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    work = "advanced-delivery"
    env.settings["workTypes"].append({"id": work, "label": "Delivery"})
    env.settings["limits"]["pool-1"] = {"maxRunning": 2}
    links = [
        {"agent": agent["id"], "model": model, "effort": "low", "meter": "pool-1"}
        for model in ("limited-model", "test-model")
    ]
    env.settings["hosts"][HOST][work] = [
        [{"links": [env.settings["presets"][0]["links"][0], *links]}]
    ]
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        HOST,
        "codex-native",
        [
            {"id": "limited-model", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
            {
                "id": "test-model",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "high"},
                    {"reasoningEffort": "persistent"},
                ],
            },
        ],
        time.time(),
    )
    env.app.state.host_model_catalog_cache_store = catalogs
    options = {
        "agent_id": agent["id"],
        "user_named": True,
        "require_work_type": True,
        "work_type": work,
        "reasoning_effort": "high",
    }
    for model in ("test-model", None):
        response = await create(env, model_override=model, **options)
        assert response.status_code == 201, response.text
        child = response.json()
        assert child["agent_id"] == agent["id"]
        assert child["model_override"] == "test-model"
        assert child["reasoning_effort"] == "high"
        assert child["session_choice"]["work_type"] == work
        assert child["session_choice"]["pool"] == "pool-1"

    for model in ("limited-model", "absent-model"):
        refused = await create(env, model_override=model, **options)
        assert refused.status_code == 409, refused.text
        assert model in refused.json()["detail"]["reason"]

    held = await create(env, **{**options, "reasoning_effort": "persistent"})
    assert held.status_code == 201, held.text
    assert held.json()["session_choice"]["outcome"] == "hold"
    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    env.store.set_session_live_status(child["id"], "idle")
    assert await queue.release(env.app, held.json()["id"], HOST)
    released = env.store.get_conversation(held.json()["id"])
    assert released.agent_id == agent["id"]
    assert released.reasoning_effort == "persistent"
    assert choice_record(released)["effort"] == "persistent"

    from omnigent.runner.subagent_routing import AUTO_HARNESS_LABEL_KEY

    env.store.update_conversation_with_changes(
        env.parent.id, subagent_routing_override="on", set_labels={AUTO_HARNESS_LABEL_KEY: "1"}
    )
    before = len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
    denied = await create(env, model_override="test-model", **options)
    assert denied.status_code == 409, denied.text
    assert "Smart Routing" in denied.json()["detail"]["reason"]
    assert len(env.store.list_conversations(parent_conversation_id=env.parent.id).data) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("naming", [{"user_named": True}, {"choice_reason": "need b"}, {}])
async def test_strict_agent_id_selects_only_the_requested_agent(choice_env, naming):
    env = choice_env
    agent = env.agents[1]["id"]
    response = await create(env, agent_id=agent, require_work_type=True, **naming)
    assert response.status_code == 201, response.text
    assert response.json()["agent_id"] == agent
    assert response.json()["session_choice"]["pool"] == "pool-1"


@pytest.mark.asyncio
async def test_f2_require_work_type_named_off_pin_target_mismatch_and_top_level(
    choice_env, db_uri, monkeypatch
):
    """Strict child selection intersects named and pinned choices with the work type."""
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server import session_families
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    env = choice_env
    host_b = "2" * 32
    env.app.state.host_store.upsert_on_connect(host_b, "host-b", RESERVED_USER_LOCAL)
    projects = env.app.state.project_store or SqlAlchemyProjectStore(db_uri)
    env.app.state.project_store = projects
    agent_a = env.agents[0]["id"]
    agent_b = env.agents[1]["id"]

    settings = deepcopy(env.settings)
    settings["workTypes"] = [
        {"id": "work", "label": "Work"},
        {"id": "review", "label": "Review"},
    ]
    # Note: host_b configures "work" only, NOT "review" (target mismatch).
    settings["hosts"][host_b] = {
        "work": [[{"preset": "p0", "links": [settings["presets"][0]["links"][0]]}]]
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    off_proj = projects.create(
        "f" * 31 + "1",
        "OffProj",
        None,
        {
            "calling_defaults": {HOST: {"agent_id": agent_b}},
            "orchestration": {"session_choice": "off"},
        },
    )
    pin_proj = projects.create(
        "f" * 31 + "2",
        "PinProj",
        None,
        {
            "calling_defaults": {HOST: {"agent_id": agent_b}},
            "orchestration": {"session_choice": {"pin": "p1"}},
        },
    )

    for extra in (
        {"project_id": pin_proj.id},
        {"project_id": pin_proj.id, "agent_id": agent_b, "user_named": True},
    ):
        resp = await create(env, work_type="work", require_work_type=True, **extra)
        assert resp.status_code == 201, resp.text
        assert resp.json()["agent_id"] == agent_b
        assert resp.json()["session_choice"]["pool"] == "pool-1"

    before_children = len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
    conflict = await create(
        env, host_id=host_b, workspace="/opt/work", agent_id=agent_b, require_work_type=True
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "named_choice_conflict"

    # Project off -> 409 (no silent project-default launch!).
    off_resp = await create(env, work_type="work", project_id=off_proj.id, require_work_type=True)
    assert off_resp.status_code == 409, off_resp.text
    assert off_resp.json()["detail"]["code"] == "session_choice_off"

    pin_resp = await create(
        env, agent_id=agent_a, user_named=True, project_id=pin_proj.id, require_work_type=True
    )
    assert pin_resp.status_code == 409, pin_resp.text
    assert pin_resp.json()["detail"]["code"] == "session_choice_pinned"
    disjoint = await create(
        env, host_id=host_b, workspace="/opt/work", project_id=pin_proj.id, require_work_type=True
    )
    assert disjoint.status_code == 409, disjoint.text
    assert disjoint.json()["detail"]["code"] == "session_choice_pinned"

    # Target mismatch ("review" not configured on host_b) -> 409.
    mismatch = await create(
        env, work_type="review", host_id=host_b, workspace="/opt/work", require_work_type=True
    )
    assert mismatch.status_code == 409, mismatch.text
    assert mismatch.json()["detail"]["code"] == "work_type_unavailable"
    assert mismatch.json()["detail"]["eligible_work_types"] == ["work"]

    # Choice globally disabled -> 409 (no silent agent launch!).
    disabled = deepcopy(settings)
    disabled["enabled"] = False
    rev = env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    env.prefs.replace_session_choice(RESERVED_USER_LOCAL, disabled, rev)
    off_global = await create(env, work_type="work", require_work_type=True)
    assert off_global.status_code == 409, off_global.text
    assert off_global.json()["detail"]["code"] == "session_choice_unavailable"

    assert (
        len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
        == before_children
    )

    # Independent/top-level strict entry stays held on both /sessions and /orchestrated.
    direct_top = await env.client.post(
        "/v1/sessions",
        headers=HEADERS,
        json={
            "agent_id": agent_a,
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "work_type": "work",
            "require_work_type": True,
        },
    )
    assert direct_top.status_code == 409, direct_top.text
    assert direct_top.json()["detail"]["code"] == "work_type_unsupported"

    monkeypatch.setattr(
        routes_core, "require_orchestration_source", lambda *_args, **_kwargs: env.parent
    )
    monkeypatch.setattr(
        session_families, "authorize_sibling_source", lambda *_args, **_kwargs: env.parent
    )
    top_resp = await env.client.post(
        "/v1/sessions/orchestrated",
        headers={**HEADERS, ORCHESTRATION_SOURCE_HEADER: env.parent.id},
        json={
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "work_type": "work",
            "require_work_type": True,
        },
    )
    assert top_resp.status_code == 409, top_resp.text
    assert top_resp.json()["detail"]["code"] == "work_type_unsupported"


@pytest.mark.asyncio
async def test_f2_require_work_type_pool_full_host_hold_and_reserve_stop_exclude(choice_env):
    """Strict child respects pool_full queue, host_load_hold, and reserve/stop/exclude refusals."""
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.usage.contract import UsageReport

    env = choice_env
    settings = deepcopy(env.settings)
    settings["workTypes"] = [
        {"id": "work", "label": "Work", "ifFull": "queue"},
        {"id": "strict-ask", "label": "Strict Ask", "ifFull": "ask"},
        {"id": "load-work", "label": "Load Work", "ifFull": "queue"},
        {"id": "quota-ask", "label": "Quota Ask", "ifFull": "ask"},
    ]
    # Single link tier on work types; load-work uses pool-1; quota-ask uses capped pool-quota.
    link0 = settings["presets"][0]["links"][0]
    link1 = settings["presets"][1]["links"][0]
    quota_link = {"agent": link1["agent"], "model": "test-model", "meter": "pool-quota"}
    settings["presets"].append({"id": "p-quota", "name": "P Quota", "links": [quota_link]})
    settings["hosts"][HOST]["work"] = [[{"preset": "p0", "links": [link0]}]]
    settings["hosts"][HOST]["strict-ask"] = [[{"preset": "p0", "links": [link0]}]]
    settings["hosts"][HOST]["load-work"] = [[{"preset": "p1", "links": [link1]}]]
    settings["hosts"][HOST]["quota-ask"] = [[{"preset": "p-quota", "links": [quota_link]}]]
    settings["limits"]["pool-quota"] = {
        "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5}
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )

    first = await create(env, work_type="work", require_work_type=True)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    env.store.set_runner_id(first_id, "c" * 32)
    env.store.touch_runner_liveness(["c" * 32], int(time.time()))
    env.store.set_session_live_status(first_id, "running")

    # pool_full queues cleanly on strict work_type.
    queued = await create(env, work_type="work", require_work_type=True)
    assert queued.status_code == 201, queued.text
    assert queued.json()["session_choice"]["outcome"] == "hold"
    assert queued.json()["startup"]["reason"] == "pool_full"

    # Non-holdable exclusion returns 409 session_choice_ask with no handle.
    excluded = await create(
        env, work_type="strict-ask", exclude=["pool-0"], require_work_type=True
    )
    assert excluded.status_code == 409, excluded.text
    assert excluded.json()["detail"]["code"] == "session_choice_ask"
    assert excluded.json()["detail"]["skipped"][0]["why"] == "excluded"

    # Quota reserve and stop lines refuse strict child selection with 409 and no handle.
    now = time.time()
    for used, expected_why in ((88, "reserve"), (96, "stop")):
        env.app.state.agent_quota_service.report_account(
            RESERVED_USER_LOCAL,
            "pool-quota",
            UsageReport.model_validate(
                {
                    "observed_at": now,
                    "windows": [
                        {
                            "id": "7d",
                            "percent_used": used,
                            "resets_at": now + 86400,
                        }
                    ],
                }
            ),
            now=now,
        )
        for naming in ({}, {"agent_id": link1["agent"], "user_named": True}):
            quota_refusal = await create(
                env, work_type="quota-ask", require_work_type=True, **naming
            )
            assert quota_refusal.status_code == 409, quota_refusal.text
            assert quota_refusal.json()["detail"]["code"] == "session_choice_ask"
            assert quota_refusal.json()["detail"]["skipped"][0]["why"] == expected_why

    # Host load hold keeps host_load_hold on strict child create.
    from omnigent.host.load_level import FACTORY_LINES

    env.app.state.system_status = SimpleNamespace(
        queue_enabled=lambda _ws: True,
        host_load=lambda _ws, _hid: {
            "level": "new_session_hold",
            "load_per_core": 2.4,
            "lines": {"heavy": FACTORY_LINES.heavy, "new_session": FACTORY_LINES.new_session},
        },
    )
    held = await create(env, work_type="load-work", require_work_type=True)
    assert held.status_code == 201, held.text
    assert held.json()["labels"][HOST_LOAD_LABEL] == f"queued@{HOST}"
    assert held.json()["startup"]["status"] == "queued"
    assert held.json()["startup_hold"]["host_id"] == HOST
    assert held.json()["host_load"]["level"] == "new_session_hold"
    assert not start_allowed(env.store.get_conversation(held.json()["id"]))


@pytest.mark.asyncio
async def test_r1_f1_strict_create_refuses_without_choice_header_and_missing_caller(
    choice_env,
):
    """Strict require_work_type must refuse with 409 instead of bypassing admission."""
    from fastapi import HTTPException

    from omnigent.server.schemas import ProjectSessionCreateRequest
    from omnigent.server.session_choice_runtime import admit_create

    env = choice_env
    before_children = len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)

    # Without X-Omnigent-Session-Choice header, passing require_work_type=True must refuse 409
    # and never fall through to legacy creation even when an explicit agent is supplied.
    no_header = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent"},
        json={
            "parent_session_id": env.parent.id,
            "agent_id": env.agents[0]["id"],
            "work_type": "work",
            "require_work_type": True,
        },
    )
    assert no_header.status_code == 409, no_header.text
    assert no_header.json()["detail"]["code"] == "session_choice_unavailable"

    top_no_header = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Create-Origin": "agent"},
        json={
            "agent_id": env.agents[0]["id"],
            "host_id": HOST,
            "workspace": "/opt/work/project",
            "work_type": "work",
            "require_work_type": True,
        },
    )
    assert top_no_header.status_code == 409, top_no_header.text
    assert top_no_header.json()["detail"]["code"] == "work_type_unsupported"

    assert (
        len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
        == before_children
    )

    # Direct admit_create with missing caller must also refuse 409 instead of yielding None.
    body = ProjectSessionCreateRequest(
        parent_session_id=env.parent.id,
        host_id=HOST,
        workspace="/opt/work/project",
        work_type="work",
        require_work_type=True,
    )
    with pytest.raises(HTTPException) as exc_info:
        async with admit_create(env.app, body, None, None):
            pass
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "session_choice_unavailable"


@pytest.mark.asyncio
async def test_r1_f2_strict_admission_uses_effective_project_once_for_admission_and_filing(
    choice_env, db_uri, monkeypatch
):
    """Resolve effective project once before strict admission."""
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    env = choice_env
    projects = env.app.state.project_store or SqlAlchemyProjectStore(db_uri)
    env.app.state.project_store = projects
    agent_a = env.agents[0]["id"]
    agent_b = env.agents[1]["id"]

    active_proj = projects.create(
        "e" * 31 + "1",
        "ActiveProj",
        None,
        {"calling_defaults": {HOST: {"agent_id": agent_a}}},
    )
    off_proj = projects.create(
        "e" * 31 + "2",
        "WorkspaceOffProj",
        None,
        {
            "calling_defaults": {HOST: {"agent_id": agent_b}},
            "orchestration": {"session_choice": "off"},
        },
    )

    # Case 1: Parent is filed in active_proj, but child workspace resolves to off_proj -> 409 off.
    env.store.set_conversation_project(env.parent.id, active_proj.id)
    env.parent = env.store.get_conversation(env.parent.id)
    env.app.state.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(hello=SimpleNamespace(configured_harnesses=None, capabilities=()))
            if hid == HOST
            else None
        )
    )

    async def fake_validate_workspace(**kwargs):
        return kwargs["workspace"]

    monkeypatch.setattr(orchestration, "validate_workspace", fake_validate_workspace)

    off_calls = 0

    async def resolve_off(**_kwargs):
        nonlocal off_calls
        off_calls += 1
        return off_proj

    monkeypatch.setattr(orchestration, "project_owning_workspace", resolve_off)
    before_children = len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)

    refused = await create(
        env,
        workspace="/opt/work/off-proj",
        work_type="work",
        require_work_type=True,
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "session_choice_off"
    assert off_calls == 1
    assert (
        len(env.store.list_conversations(parent_conversation_id=env.parent.id).data)
        == before_children
    )

    # Case 2: Parent is filed in off_proj, but workspace resolves to active_proj -> admitted once
    # under active_proj and filed into active_proj without calling project_owning_workspace twice.
    env.store.set_conversation_project(env.parent.id, off_proj.id)
    env.parent = env.store.get_conversation(env.parent.id)
    active_calls = 0

    async def resolve_active(**_kwargs):
        nonlocal active_calls
        active_calls += 1
        return active_proj

    monkeypatch.setattr(orchestration, "project_owning_workspace", resolve_active)
    admitted = await create(
        env,
        workspace="/opt/work/active-proj",
        work_type="work",
        require_work_type=True,
    )
    assert admitted.status_code == 201, admitted.text
    assert admitted.json()["project_id"] == active_proj.id
    assert admitted.json()["session_choice"]["work_type"] == "work"
    assert active_calls == 1


@pytest.mark.asyncio
async def test_r2_2_non_strict_cross_project_workspace_keeps_f1_admission_and_filing(
    project_choice_env, monkeypatch
):
    """Non-strict create admits under caller's project while filing into workspace project."""
    from omnigent.server.routes._sessions import orchestration

    env = project_choice_env
    projects = env.projects
    agent_a = env.agents[0]["id"]
    agent_b = env.agents[1]["id"]

    parent_proj = projects.create(
        "e" * 31 + "3",
        "ParentActiveProj",
        None,
        {"calling_defaults": {HOST: {"agent_id": agent_a}}},
    )
    ws_off_proj = projects.create(
        "e" * 31 + "4",
        "WorkspaceOffOtherProj",
        None,
        {
            "calling_defaults": {HOST: {"agent_id": agent_b}},
            "orchestration": {"session_choice": "off"},
        },
    )

    env.store.set_conversation_project(env.parent.id, parent_proj.id)
    env.parent = env.store.get_conversation(env.parent.id)
    env.app.state.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(hello=SimpleNamespace(configured_harnesses=None, capabilities=()))
            if hid == HOST
            else None
        )
    )

    async def resolve_ws_proj(**_kwargs):
        return ws_off_proj

    monkeypatch.setattr(orchestration, "project_owning_workspace", resolve_ws_proj)

    # Non-strict (omitted/False): F1 admits via parent's policy and files into ws_off_proj.
    omitted_res = await create(env, workspace="/opt/work/other-proj", work_type="work")
    assert omitted_res.status_code == 201, omitted_res.text
    assert omitted_res.json()["project_id"] == ws_off_proj.id
    assert omitted_res.json()["session_choice"]["outcome"] == "pick"

    explicit_false = await create(
        env, workspace="/opt/work/other-proj", work_type="work", require_work_type=False
    )
    assert explicit_false.status_code == 201, explicit_false.text
    assert explicit_false.json()["project_id"] == ws_off_proj.id
    assert explicit_false.json()["session_choice"]["outcome"] == "pick"

    # Strict create on the exact same cross-project workspace admits under ws_off_proj -> 409 off.
    strict_res = await create(
        env, workspace="/opt/work/other-proj", work_type="work", require_work_type=True
    )
    assert strict_res.status_code == 409, strict_res.text
    assert strict_res.json()["detail"]["code"] == "session_choice_off"


@pytest.mark.asyncio
async def test_r2_5_empty_choice_reason_admitted_automatically_reports_session_choice(choice_env):
    """Empty choice_reason falls back to automatic admission and choice_source='session_choice'."""
    env = choice_env
    res = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Session-Choice": "1", "X-Omnigent-Create-Origin": "agent"},
        json={
            "parent_session_id": env.parent.id,
            "agent_id": env.agents[1]["id"],
            "choice_reason": "",
            "work_type": "work",
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["session_choice"]["outcome"] == "pick"
    assert body["agent_id"] == env.agents[0]["id"]
    assert body["choice_source"] == "session_choice"

    named = await env.client.post(
        "/v1/sessions",
        headers={"X-Omnigent-Session-Choice": "1", "X-Omnigent-Create-Origin": "agent"},
        json={
            "parent_session_id": env.parent.id,
            "agent_id": env.agents[1]["id"],
            "choice_reason": "need specialized model",
            "work_type": "work",
        },
    )
    assert named.status_code == 201, named.text
    assert named.json()["choice_source"] == "explicit_agent"


@pytest.mark.asyncio
async def test_pool_admission_ready_ignores_reason_and_unavailable_surfaces_recovery(
    choice_env, monkeypatch
):
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.agent_quota import create_agent_quota_router
    from omnigent.server.routes.session_choice import create_session_choice_router
    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_preview import candidate_preview

    env = choice_env
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    provider = UnifiedAuthProvider(source="header")
    router = create_agent_quota_router(
        env.app.state.agent_quota_service,
        auth_provider=provider,
        host_store=env.app.state.host_store,
    )
    app = FastAPI()
    app.state = env.app.state
    app.include_router(router, prefix="/v1")
    app.include_router(create_session_choice_router(env.prefs, provider), prefix="/v1")

    retry_claude = clock[0] + 7200
    retry_gemini = clock[0] + 10800
    expected_claude_local = (
        datetime.fromtimestamp(retry_claude, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )
    expected_gemini_local = (
        datetime.fromtimestamp(retry_gemini, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )

    def _obs(pool: str, admission: str, reason: str | None, retry: float | None) -> dict:
        return {
            "host": HOST,
            "pool": pool,
            "admission": admission,
            "reason": reason,
            "observedAt": datetime.fromtimestamp(clock[0], tz=UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(clock[0] + 900, tz=UTC).isoformat(),
            "retryAt": datetime.fromtimestamp(retry, tz=UTC).isoformat()
            if retry is not None
            else None,
        }

    # Enable claude-gpt on pool-0 and gemini on pool-1.
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": env.agents[0]["id"],
                                    "model": "claude-opus-4-6",
                                    "meter": "claude-gpt",
                                    "effort": "high",
                                }
                            ]
                        }
                    ],
                    [
                        {
                            "links": [
                                {
                                    "agent": env.agents[1]["id"],
                                    "model": "gemini-2.5-pro",
                                    "meter": "gemini",
                                    "effort": "high",
                                }
                            ]
                        }
                    ],
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    env.settings = settings

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as report_client:
        # Gemini is ready (with both null reason and legacy stale reason cases),
        # claude-gpt is unavailable with retryAt.
        report = pool_admission_report(
            clock[0],
            _obs("claude-gpt", "unavailable", "agrouter-exhausted", retry_claude),
            _obs("gemini", "ready", "agrouter-exhausted", None),
        )
        put_res = await report_client.put("/v1/me/usage/accounts/relay-admission", json=report)
        assert put_res.status_code == 204, put_res.text

        # Null reason report also accepted by receiver contract.
        null_report = pool_admission_report(
            clock[0],
            _obs("gemini", "ready", None, None),
        )
        null_res = await report_client.put(
            "/v1/me/usage/accounts/relay-admission", json=null_report
        )
        assert null_res.status_code == 204, null_res.text

        choice_resp = await report_client.get(CHOICE_URL)
        assert choice_resp.status_code == 200, choice_resp.text
        choice_state = choice_resp.json()
    by_pool = {item["pool"]: item for item in choice_state["poolAdmission"]}
    assert by_pool["gemini"]["admission"] == "ready"
    assert by_pool["gemini"]["reason"] is None
    assert by_pool["claude-gpt"]["admission"] == "unavailable"
    assert by_pool["claude-gpt"]["reason"] == "agrouter-exhausted"

    # Auto-pick skips claude-gpt -> selects gemini, exposes clears_at + plain recovery text.
    picked = await create(env)
    assert picked.status_code == 201, picked.text
    skipped_row = picked.json()["session_choice"]["skipped"][0]
    assert skipped_row["why"] == "pool_unavailable"
    assert skipped_row["until"] == pytest.approx(clock[0] + 900)
    assert skipped_row["clears_at"] == pytest.approx(retry_claude)
    assert skipped_row["pool"] == "claude-gpt"
    assert "claude-gpt" in skipped_row["message"]
    assert "no eligible candidate" in skipped_row["message"]
    assert "quota is used up" not in skipped_row["message"]
    assert expected_claude_local in skipped_row["message"]

    # Settings candidate check surfaces pool recovery details + clearsAt.
    preview = await candidate_preview(
        env.app,
        RESERVED_USER_LOCAL,
        HOST,
        parse_session_choice(env.settings),
        env.agents[0]["id"],
        "claude-opus-4-6",
    )
    assert preview["check"]["state"] == "blocked"
    assert preview["check"]["reason"] == "pool_unavailable"
    assert preview["check"]["clearsAt"] == pytest.approx(retry_claude)
    assert preview["check"]["pool"] == "claude-gpt"
    assert "claude-gpt" in preview["check"]["message"]
    assert expected_claude_local in preview["check"]["message"]

    # Agent-named exhausted link 409 error also gives plain-words recovery text + clears_at.
    named_409 = await create(
        env,
        agent_id=env.agents[0]["id"],
        model_override="claude-opus-4-6",
        choice_reason="specific check",
    )
    assert named_409.status_code == 409, named_409.text
    named_detail = named_409.json()["detail"]
    assert named_detail["clears_at"] == pytest.approx(retry_claude)
    assert "claude-gpt" in named_detail["reason"]
    assert expected_claude_local in named_detail["reason"]

    # When both pools are unavailable, ask 409 carries earliest recovery (claude-gpt < gemini).
    clock[0] += 1
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as report_client:
        both_report = pool_admission_report(
            clock[0],
            _obs("claude-gpt", "unavailable", "agrouter-exhausted", retry_claude),
            _obs("gemini", "unavailable", "agrouter-exhausted", retry_gemini),
        )
        both_res = await report_client.put(
            "/v1/me/usage/accounts/relay-admission", json=both_report
        )
        assert both_res.status_code == 204, both_res.text

    ask_409 = await create(env)
    assert ask_409.status_code == 409, ask_409.text
    ask_detail = ask_409.json()["detail"]
    assert ask_detail["code"] == "session_choice_ask"
    assert ask_detail["clears_at"] == pytest.approx(retry_claude)
    assert "claude-gpt" in ask_detail["reason"]
    assert expected_claude_local in ask_detail["reason"]
    assert expected_gemini_local not in ask_detail["reason"]


@pytest.mark.asyncio
async def test_pool_admission_reason_classification_http_report_to_create(choice_env, monkeypatch):
    env = choice_env
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    env.prefs.patch_namespace(RESERVED_USER_LOCAL, "session_collab", {"openRateCount": 25})
    pool = "vendor/pool-a"
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": env.agents[0]["id"],
                                    "model": "test-model",
                                    "meter": pool,
                                    "effort": "high",
                                }
                            ]
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    env.settings = settings

    def named_create():
        return create(
            env,
            agent_id=env.agents[0]["id"],
            model_override="test-model",
            reasoning_effort="high",
            choice_reason="Need the pool",
        )

    report_app = _pool_admission_report_app(env)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=report_app), base_url="http://test"
    ) as report_client:

        async def put_report(reasons):
            clock[0] += 1
            observed = clock[0]
            observations = [
                {
                    **pool_observation(HOST, pool, "unavailable", observed),
                    "reason": reason,
                }
                for reason in reasons
            ]
            response = await report_client.put(
                "/v1/me/usage/accounts/relay-admission",
                json=pool_admission_report(observed, *observations),
            )
            assert response.status_code == 204, response.text

        async def expect_blocked(expected, forbidden=()):
            response = await named_create()
            assert response.status_code == 409, response.text
            detail = response.json()["detail"]
            assert detail["code"] == "pool_unavailable"
            assert detail["legacyChecks"]["pool"] == pool
            reason = detail["reason"]
            assert reason.startswith(f"Pool {pool}"), reason
            assert "Pool pool-a" not in reason
            assert expected in reason, reason
            for text in forbidden:
                assert text.lower() not in reason.lower(), reason

        await put_report(("capability",))
        await expect_blocked("CLI capability check failed", ("quota is used up",))

        for reason in ("quota_exhausted", "quota_cooldown", "quota_recheck", "quota_stop"):
            await put_report((reason,))
            await expect_blocked("quota is used up", ("CLI capability check failed",))

        for reason in ("busy", "health", "cooldown", "agrouter-exhausted", "unknown-reason", None):
            await put_report((reason,))
            await expect_blocked(
                "no eligible candidate", ("quota is used up", "CLI capability check failed")
            )

        for reasons in (
            ("capability", "quota_exhausted"),
            ("quota_exhausted", "capability"),
            ("capability", "unknown-reason"),
        ):
            await put_report(reasons)
            await expect_blocked(
                "no eligible candidate", ("quota is used up", "CLI capability check failed")
            )


@pytest.mark.asyncio
async def test_pool_admission_alias_expiry_and_ready_recovery_http_report_to_create(
    choice_env, monkeypatch
):
    env = choice_env
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    owner = RESERVED_USER_LOCAL
    env.prefs.patch_namespace(owner, "session_collab", {"openRateCount": 25})
    pool = "ag:provider-a/model-a"
    other_pool = "ag:provider-b/model-a"
    env.prefs.patch_namespace(
        owner, "model_provider_aliases", {"pairs": [["provider-a", "provider-b"]]}
    )
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": env.agents[0]["id"],
                                    "model": "test-model",
                                    "meter": pool,
                                    "effort": "high",
                                }
                            ]
                        }
                    ]
                ]
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(
        owner,
        settings,
        env.prefs.session_choice(owner)["revision"],
    )
    env.settings = settings

    def named_create():
        return create(
            env,
            agent_id=env.agents[0]["id"],
            model_override="test-model",
            reasoning_effort="high",
            choice_reason="Need the pool",
        )

    report_app = _pool_admission_report_app(env)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=report_app), base_url="http://test"
    ) as report_client:

        async def put_report(observations):
            response = await report_client.put(
                "/v1/me/usage/accounts/relay-admission",
                json=pool_admission_report(clock[0], *observations),
            )
            assert response.status_code == 204, response.text

        clock[0] += 1
        observed = clock[0]
        await put_report(
            (
                {
                    **pool_observation(HOST, pool, "unavailable", observed, valid_for=10),
                    "reason": "quota_exhausted",
                },
                {
                    **pool_observation(HOST, other_pool, "unavailable", observed, valid_for=60),
                    "reason": "capability",
                },
            )
        )
        for now, expected in (
            (observed, "no eligible candidate"),
            (observed + 11, "CLI capability check failed"),
        ):
            clock[0] = now
            blocked = await named_create()
            assert blocked.status_code == 409, blocked.text
            detail = blocked.json()["detail"]
            assert detail["code"] == "pool_unavailable"
            assert detail["legacyChecks"]["pool"] == pool
            assert detail["reason"].startswith(f"Pool {pool}"), detail["reason"]
            assert expected in detail["reason"], detail["reason"]
            if expected == "CLI capability check failed":
                assert "quota is used up" not in detail["reason"].lower()

        clock[0] = observed + 61
        expired = await named_create()
        assert expired.status_code == 201, expired.text
        assert expired.json()["session_choice"]["pool"] == pool

        clock[0] += 1
        await put_report(
            (
                {
                    **pool_observation(HOST, pool, "unavailable", clock[0], valid_for=900),
                    "reason": "quota_exhausted",
                },
            )
        )
        quota_blocked = await named_create()
        assert quota_blocked.status_code == 409, quota_blocked.text
        quota_detail = quota_blocked.json()["detail"]
        assert quota_detail["legacyChecks"]["pool"] == pool
        assert quota_detail["reason"].startswith(f"Pool {pool}"), quota_detail["reason"]
        assert "quota is used up" in quota_detail["reason"]

        clock[0] += 1
        await put_report(
            (
                {
                    **pool_observation(HOST, pool, "ready", clock[0], valid_for=900),
                    "reason": None,
                },
            )
        )
        recovered = await named_create()
        assert recovered.status_code == 201, recovered.text
        assert recovered.json()["session_choice"]["pool"] == pool


@pytest.mark.asyncio
async def test_child_turn_router_refusal_records_recovery_and_hides_forbid_text(
    quota_runner, monkeypatch
):
    from omnigent.server.routes._sessions.helpers import _last_task_error_from_labels
    from omnigent.server.session_choice import parse_session_choice
    from omnigent.server.session_choice_preview import candidate_preview

    env = quota_runner
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    first = await create(env)
    assert first.status_code == 201, first.text
    child = first.json()
    child_id = child["id"]

    clears_epoch = clock[0] + 86400
    clears_iso = datetime.fromtimestamp(clears_epoch, tz=UTC).isoformat().replace("+00:00", "Z")
    expected_local = (
        datetime.fromtimestamp(clears_epoch, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )
    raw_refusal = (
        "agrouter: ag/claude-gpt (model claude-opus-4-6): 7d quota used up for routing "
        f"(acc-early). Earliest expected recovery: acc-early at 2026-12-16 11:46 +08 "
        f"({clears_iso} UTC) (subject to fresh quota observations). "
        "See collab router status --engine ag"
    )
    event = {
        "type": "external_session_status",
        "data": {
            "status": "failed",
            "response_id": "router-refused-1",
            "output": raw_refusal,
            "error_code": "executor_error",
        },
    }
    res = await env.client.post(f"/v1/sessions/{child_id}/events", json=event)
    assert res.status_code == 202, res.text

    failed_child = env.store.get_conversation(child_id)
    last_err = _last_task_error_from_labels(failed_child.labels)
    assert last_err is not None
    assert last_err["code"] == "router_quota_exhausted"
    assert "claude-gpt" in last_err["message"]
    assert expected_local in last_err["message"]
    assert "forbid:" not in last_err["message"]

    # Next create skips pool-0 with clears_at and plain-words message.
    second = await create(env)
    assert second.status_code == 201, second.text
    choice = second.json()["session_choice"]
    assert choice["pool"] == "pool-1"
    assert choice["skipped"][0]["clears_at"] == pytest.approx(clears_epoch)
    assert "claude-gpt" in choice["skipped"][0]["message"]
    assert expected_local in choice["skipped"][0]["message"]

    preview = await candidate_preview(
        env.app,
        RESERVED_USER_LOCAL,
        HOST,
        parse_session_choice(env.settings),
        env.agents[0]["id"],
        "test-model",
    )
    assert preview["check"]["state"] == "blocked"
    assert preview["check"]["clearsAt"] == pytest.approx(clears_epoch)
    assert expected_local in preview["check"]["message"]

    # Later ready poolAdmission (even carrying stale reason="agrouter-exhausted")
    # clears prior router exhaustion for that pool.
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.agent_quota import create_agent_quota_router

    clock[0] += 60
    quota_router = create_agent_quota_router(
        env.app.state.agent_quota_service,
        auth_provider=UnifiedAuthProvider(source="header"),
        host_store=env.app.state.host_store,
    )
    quota_app = FastAPI()
    quota_app.state = env.app.state
    quota_app.include_router(quota_router, prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=quota_app), base_url="http://test"
    ) as report_client:
        ready_obs = {
            "host": HOST,
            "pool": "claude-gpt",
            "admission": "ready",
            "reason": "agrouter-exhausted",
            "observedAt": datetime.fromtimestamp(clock[0], tz=UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(clock[0] + 900, tz=UTC).isoformat(),
            "retryAt": None,
        }
        res_ready = await report_client.put(
            "/v1/me/usage/accounts/relay-admission",
            json=pool_admission_report(clock[0], ready_obs),
        )
        assert res_ready.status_code == 204, res_ready.text

    recovered = await create(env)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"
    env.store.update_conversation(recovered.json()["id"], archived=True)

    # Once ready's valid_until expires, the retired refusal stays retired.
    clock[0] += 1200
    still_recovered = await create(env)
    assert still_recovered.status_code == 201, still_recovered.text
    assert still_recovered.json()["session_choice"]["pool"] == "pool-0"
    env.store.update_conversation(still_recovered.json()["id"], archived=True)
    env.store.update_conversation(second.json()["id"], archived=True)
    env.store.update_conversation(child_id, archived=True)

    # Legacy forbid:7d triggers a router-backed cooldown that also blocks named agent creates
    # and is NOT cleared by a prior unrelated cooldown check.
    forbid_event = {
        "type": "external_session_status",
        "data": {
            "status": "failed",
            "response_id": "router-forbid-1",
            "output": "agrouter: no AG account ready (acc-1:forbid:7d)",
            "error_code": "executor_error",
        },
    }
    res_forbid = await env.client.post(f"/v1/sessions/{child_id}/events", json=forbid_event)
    assert res_forbid.status_code == 202, res_forbid.text

    named_cooldown = await create(
        env,
        agent_id=env.agents[0]["id"],
        model_override="test-model",
        choice_reason="need pool-0 specifically",
    )
    assert named_cooldown.status_code == 409, named_cooldown.text
    assert named_cooldown.json()["detail"]["code"] == "cooldown"
    assert "forbid:7d" not in named_cooldown.json()["detail"]["reason"]

    # Pre-existing unrelated longer cooldown on pool-0 is preserved when ready retires
    # a router cooldown, and an already-expired ready observation never clears router blocks.
    from omnigent.server.session_choice import state_for

    state = state_for(env.app)
    owner = RESERVED_USER_LOCAL
    unrelated_until = clock[0] + 1500
    state.non_router_cooldowns[(owner, "pool-0")] = unrelated_until
    state.cooldowns[(owner, "pool-0")] = unrelated_until

    clock[0] += 10
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=quota_app), base_url="http://test"
    ) as report_client:
        expired_ready = {
            "host": HOST,
            "pool": "claude-gpt",
            "admission": "ready",
            "reason": None,
            "observedAt": datetime.fromtimestamp(clock[0] - 800, tz=UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(clock[0] - 10, tz=UTC).isoformat(),
            "retryAt": None,
        }
        # Directly observing an expired ready row must NOT retire a live refusal.
        from omnigent.usage.contract import PoolAdmissionObservation

        expired_obs = PoolAdmissionObservation.model_validate(expired_ready)
        state.observe_pool_admission(owner, (expired_obs,), clock[0])
        assert state.active_router_refusals(owner, clock[0], host=HOST)
        assert state.cooldowns[(owner, "pool-0")] == pytest.approx(unrelated_until)
        fresh_ready = {
            "host": HOST,
            "pool": "claude-gpt",
            "admission": "ready",
            "reason": None,
            "observedAt": datetime.fromtimestamp(clock[0], tz=UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(clock[0] + 900, tz=UTC).isoformat(),
            "retryAt": None,
        }
        res_fresh = await report_client.put(
            "/v1/me/usage/accounts/relay-admission",
            json=pool_admission_report(clock[0], fresh_ready),
        )
        assert res_fresh.status_code == 204, res_fresh.text
    # Router cooldown retired, while unrelated longer cooldown stayed at unrelated_until.
    assert state.cooldowns[(owner, "pool-0")] == pytest.approx(unrelated_until)


@pytest.mark.asyncio
async def test_cxrouter_create_admits_on_official_and_falls_back_to_krill_when_at_line(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name="cxrouter-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {
        "cxrouter": "krill",
        "krill": "krill",
        "official": "codex-pro",
    }
    env.settings["limits"] = {
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
        "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
    }
    link = {"agent": codex["id"], "model": "cxrouter/gpt-6.2-sol", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    saved = env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    assert saved is not None

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "card",
                    "kind": "other",
                    "percent_used": 98.86,
                    "resets_at": now + 4 * 86400,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )

    admitted = await create(env)
    assert admitted.status_code == 201, admitted.text
    choice = admitted.json()["session_choice"]
    assert choice["outcome"] == "pick"
    assert choice["pool"] == "codex-pro"
    assert choice["legacyChecks"]["pool"] == "codex-pro"
    assert "poolLabel" not in choice
    created_row = env.store.get_conversation(admitted.json()["id"])
    assert created_row is not None
    assert choice_record(created_row)["pool"] == "codex-pro"
    assert created_row.labels[SLOT_LABEL].startswith(f"admitted@{HOST}@codex-pro@")

    # Official hits reserve while krill is also below 4% -> held on krill reserve.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 90.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now + 1,
    )
    held = await create(env)
    assert held.status_code == 409, held.text
    held_choice = held.json()["detail"]
    assert held_choice["code"] == "session_choice_ask"
    assert held_choice["skipped"][0]["why"] == "reserve"
    assert held_choice["skipped"][0]["pool"] == "krill"

    # Official at reserve while krill is healthy -> admitted on krill without poolLabel.
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now + 2,
            windows=[
                {
                    "id": "card",
                    "kind": "other",
                    "percent_used": 20.0,
                    "resets_at": now + 4 * 86400,
                }
            ],
        ),
        now=now + 2,
    )
    krill_admitted = await create(env)
    assert krill_admitted.status_code == 201, krill_admitted.text
    krill_choice = krill_admitted.json()["session_choice"]
    assert krill_choice["outcome"] == "pick"
    assert krill_choice["pool"] == "krill"
    assert krill_choice["legacyChecks"]["pool"] == "krill"
    assert "poolLabel" not in krill_choice

    # Named choice also respects live route first and falls back when official is at reserve.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 3,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now + 3,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now + 3,
            windows=[
                {
                    "id": "card",
                    "kind": "other",
                    "percent_used": 98.86,
                    "resets_at": now + 4 * 86400,
                }
            ],
        ),
        now=now + 3,
    )
    named_ok = await create(
        env,
        agent_id=codex["id"],
        model_override="cxrouter/gpt-6.2-sol",
        reasoning_effort="high",
        choice_reason="need sol",
    )
    assert named_ok.status_code == 201, named_ok.text
    assert named_ok.json()["session_choice"]["pool"] == "codex-pro"
    assert named_ok.json()["session_choice"]["legacyChecks"]["pool"] == "codex-pro"

    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 4,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 90.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now + 4,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now + 4,
            windows=[
                {
                    "id": "card",
                    "kind": "other",
                    "percent_used": 20.0,
                    "resets_at": now + 4 * 86400,
                }
            ],
        ),
        now=now + 4,
    )
    named_fallback = await create(
        env,
        agent_id=codex["id"],
        model_override="cxrouter/gpt-6.2-sol",
        reasoning_effort="high",
        choice_reason="need sol fallback",
    )
    assert named_fallback.status_code == 201, named_fallback.text
    assert named_fallback.json()["session_choice"]["pool"] == "krill"
    assert named_fallback.json()["session_choice"]["legacyChecks"]["pool"] == "krill"


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", [1, 2])
async def test_cxrouter_stop_enforcement_uses_admitted_live_pool(
    choice_env, monkeypatch, schema_version
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.session_choice_runtime import refuse_if_stopped, stopped_line
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name=f"stop-codex-v{schema_version}",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["schemaVersion"] = schema_version
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0, "stopPct": 2.0}},
        "codex-pro": {
            "maxRunning": 1,
            "reserve": {"mode": "daily", "window": "7d", "pct": 14.0, "stopPct": 5.0},
        },
    }
    if schema_version == 2:
        env.settings["limitRules"] = [
            {
                "id": "codex-stop",
                "agent": codex["id"],
                "reserve": {"mode": "total", "window": "7d", "stopPct": 5.0},
            }
        ]
    link = {"agent": codex["id"], "model": "cxrouter/gpt-6.2-sol", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 10.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {"id": "card", "kind": "other", "percent_used": 99.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )
    created = await create(env)
    assert created.status_code == 201, created.text
    assert created.json()["session_choice"]["pool"] == "codex-pro"
    session_id = created.json()["id"]
    env.store.set_runner_id(session_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(now))
    env.store.set_session_live_status(session_id, "running")
    session = env.store.get_conversation(session_id)
    assert session is not None
    assert SLOT_LABEL not in session.labels

    # After live status strips SLOT_LABEL, running counts and stop checks keep codex-pro.
    second = await create(env)
    assert second.status_code == 201, second.text
    assert second.json()["session_choice"]["outcome"] == "hold"
    assert second.json()["session_choice"]["pool"] == "codex-pro"
    assert second.json()["session_choice"]["skipped"][0]["why"] == "busy"
    assert second.json()["session_choice"]["skipped"][0]["running"] == [session_id]

    # Krill below stop (1% <= 2%) must NOT stop a session admitted on healthy codex-pro.
    assert stopped_line(env.app, session) is None
    refuse_if_stopped(env.app, session)

    # Once codex-pro crosses its own stop line, enforcement triggers on codex-pro.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 96.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now + 1,
    )
    line = stopped_line(env.app, session)
    assert line is not None and line.state == "stop"


@pytest.mark.asyncio
async def test_cxrouter_release_uses_bound_pool_when_fallback_paused_and_relay_stale(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name="release-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "codex-pro": {"maxRunning": 1, "reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
        "krill": {"maxRunning": 0, "reserve": {"mode": "total", "window": "card", "pct": 4.0}},
    }
    link = {"agent": codex["id"], "model": "cxrouter/gpt-6.2-sol", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    relay_box: list[LiveRoute | None] = [LiveRoute("official", ("official", "krill"), now)]
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        (time.monotonic(), relay_box[0]) if relay_box[0] is not None else None
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    env.store.set_runner_id(first_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(now))
    env.store.set_session_live_status(first_id, "running")

    queued = await create(env)
    assert queued.status_code == 201, queued.text
    queued_id = queued.json()["id"]
    assert queued.json()["session_choice"]["outcome"] == "hold"
    assert queued.json()["session_choice"]["pool"] == "codex-pro"
    assert queued.json()["session_choice"]["skipped"][0]["pool"] == "codex-pro"

    # Free codex-pro's slot AND expire the live relay sample while krill remains paused.
    env.store.set_session_live_status(first_id, "idle")
    relay_box[0] = None
    queue = HostLoadQueue(env.store)
    start_mock = AsyncMock()
    monkeypatch.setattr(queue, "_start", start_mock)
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert await queue.release(env.app, queued_id, HOST)
    start_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cxrouter_choice_reason_respects_per_pool_caps_cooldown_and_admission_blocks(
    choice_env, monkeypatch
):
    from datetime import UTC, datetime

    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.session_choice import state_for
    from omnigent.usage.contract import PoolAdmissionObservation
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name="reason-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "krill": {"maxRunning": 0, "reserve": {"mode": "total", "window": "card", "pct": 4.0}},
        "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
    }
    link = {"agent": codex["id"], "model": "cxrouter/gpt-6.2-sol", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {"id": "card", "kind": "other", "percent_used": 10.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )

    # 1. Krill maxRunning=0 must NOT block healthy official on choice_reason.
    admitted = await create(
        env, agent_id=codex["id"], reasoning_effort="high", choice_reason="Need codex"
    )
    assert admitted.status_code == 201, admitted.text
    assert admitted.json()["session_choice"]["pool"] == "codex-pro"

    # 2. Cooldown on official blocks choice_reason instead of admitting or bypassing to krill.
    state = state_for(env.app)
    state.cooldowns[(owner, "codex-pro")] = now + 300
    cooled = await create(
        env,
        agent_id=codex["id"],
        model_override="cxrouter/gpt-6.2-sol",
        reasoning_effort="high",
        choice_reason="Need sol",
    )
    assert cooled.status_code == 409
    assert cooled.json()["detail"]["code"] == "cooldown"
    assert cooled.json()["detail"]["legacyChecks"]["pool"] == "codex-pro"
    state.cooldowns.clear()

    # 3. Pool admission block on official blocks choice_reason.
    orig_active = state.pool_admission.active
    observation = PoolAdmissionObservation.model_validate(
        {
            "host": HOST,
            "pool": "codex-pro",
            "admission": "unavailable",
            "observedAt": datetime.fromtimestamp(now, UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(now + 300, UTC).isoformat(),
            "retryAt": None,
        }
    )
    monkeypatch.setattr(
        state.pool_admission,
        "active",
        lambda *_args, **_kwargs: [observation],
    )
    blocked = await create(
        env,
        agent_id=codex["id"],
        model_override="cxrouter/gpt-6.2-sol",
        reasoning_effort="high",
        choice_reason="Need sol",
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "pool_unavailable"
    assert "no eligible candidate" in blocked.json()["detail"]["reason"]
    assert blocked.json()["detail"]["legacyChecks"]["pool"] == "codex-pro"
    monkeypatch.setattr(state.pool_admission, "active", orig_active)

    # 4. Official at reserve + krill on cooldown blocks choice_reason on krill.
    env.settings["limits"]["krill"].pop("maxRunning", None)
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 90.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now + 1,
    )
    state.cooldowns[(owner, "krill")] = now + 300
    krill_cooled = await create(
        env,
        agent_id=codex["id"],
        model_override="cxrouter/gpt-6.2-sol",
        reasoning_effort="high",
        choice_reason="Need sol",
    )
    assert krill_cooled.status_code == 409
    assert krill_cooled.json()["detail"]["code"] == "cooldown"
    assert krill_cooled.json()["detail"]["legacyChecks"]["pool"] == "krill"


@pytest.mark.asyncio
async def test_drain_lock_continuing_on_krill_updates_pool_and_closes_on_krill_refusal(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.session_choice_runtime import _close_drain_locks
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    claude = env.agents[0]["id"]
    codex = await create_test_agent(
        env.client,
        name="drain-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "claude-primary": {"reserve": {"mode": "total", "window": "7d", "pct": 10.0}},
        "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
    }
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "links": [
                    {
                        "agent": claude,
                        "model": "test-model",
                        "meter": "claude-primary",
                        "effort": "high",
                    },
                    {
                        "agent": codex["id"],
                        "model": "cxrouter/gpt-6.2-sol",
                        "effort": "high",
                        "fallbackMode": "drain",
                    },
                ]
            }
        ]
    ]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda conv, *args, **kwargs: (
            "codex-native" if getattr(conv, "agent_id", None) == codex["id"] else "claude-code"
        ),
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "claude-primary",
        usage_report(
            account_product="claude",
            observed_at=now,
            windows=[
                {"id": "7d", "kind": "weekly", "percent_used": 95.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {"id": "card", "kind": "other", "percent_used": 10.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )

    first = await create(env)
    assert first.status_code == 201, first.text
    assert first.json()["session_choice"]["pool"] == "codex-pro"
    locks_after_first = list(env.prefs.session_choice_snapshot(owner).locks.values())
    assert len(locks_after_first) == 1
    assert locks_after_first[0].pool == "codex-pro"

    # Official hits reserve -> continuing drain picks krill and refreshes the lock's pool/route.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 90.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now + 1,
    )
    second = await create(env)
    assert second.status_code == 201, second.text
    assert second.json()["session_choice"]["pool"] == "krill"
    locks_after_second = list(env.prefs.session_choice_snapshot(owner).locks.values())
    assert len(locks_after_second) == 1
    assert locks_after_second[0].pool == "krill"
    assert locks_after_second[0].route == f'["{HOST}", "{codex["id"]}", "krill"]'

    # A krill refusal closes the refreshed lock cleanly.
    await _close_drain_locks(
        env.app,
        owner,
        pools=("krill",),
        route=f'["{HOST}", "{codex["id"]}", "krill"]',
    )
    assert env.prefs.session_choice_snapshot(owner).locks == {}


@pytest.mark.asyncio
async def test_unmetered_claude_release_keeps_inline_max_running_over_derived_pool_cap(
    choice_env, monkeypatch
):
    env = choice_env
    owner = RESERVED_USER_LOCAL
    claude_agent = env.agents[0]["id"]
    env.settings["schemaVersion"] = 1
    env.settings.pop("limitRules", None)
    env.settings["limits"] = {"claude:test-model": {"maxRunning": 3}}
    env.settings["presets"][0]["links"] = [
        {"agent": claude_agent, "model": "test-model", "effort": "high"}
    ]
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "links": [
                    {
                        "agent": claude_agent,
                        "model": "test-model",
                        "effort": "high",
                        "maxRunning": 1,
                    }
                ]
            }
        ]
    ]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )

    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    env.store.set_runner_id(first_id, "8" * 32)
    env.store.touch_runner_liveness(["8" * 32], int(time.time()))
    env.store.set_session_live_status(first_id, "running")

    queued = await create(env)
    assert queued.status_code == 201, queued.text
    queued_id = queued.json()["id"]
    assert queued.json()["session_choice"]["outcome"] == "hold"
    assert queued.json()["session_choice"]["skipped"][0]["why"] == "busy"

    queue = HostLoadQueue(env.store)
    start_mock = AsyncMock()
    monkeypatch.setattr(queue, "_start", start_mock)
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, queued_id, HOST)
    start_mock.assert_not_awaited()

    env.store.set_session_live_status(first_id, "idle")
    assert await queue.release(env.app, queued_id, HOST)
    start_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_cxrouter_release_keeps_inline_pause_after_route_removed_from_map(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name="pause-after-map-edit",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
    }
    link = {"agent": codex["id"], "model": "cxrouter/gpt-6.2-sol", "effort": "high"}
    env.settings["presets"][0]["links"] = [link]
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    # Seed a concurrency hold (maxRunning=1 occupied) so the child queues without cooldown.
    env.settings["limits"]["codex-pro"]["maxRunning"] = 1
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    env.store.set_runner_id(first_id, "9" * 32)
    env.store.touch_runner_liveness(["9" * 32], int(now))
    env.store.set_session_live_status(first_id, "running")
    queued = await create(env)
    assert queued.status_code == 201, queued.text
    queued_id = queued.json()["id"]
    assert queued.json()["session_choice"]["outcome"] == "hold"
    assert queued.json()["session_choice"]["pool"] == "codex-pro"

    # Remove official from codexRoutePools AND pause the cxrouter/* link inline.
    env.store.set_session_live_status(first_id, "idle")
    env.settings["codexRoutePools"] = {"cxrouter": "krill"}
    env.settings["hosts"][HOST]["work"] = [[{"links": [{**link, "maxRunning": 0}]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    queue = HostLoadQueue(env.store)
    start_mock = AsyncMock()
    monkeypatch.setattr(queue, "_start", start_mock)
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert not await queue.release(env.app, queued_id, HOST)
    start_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_aliased_limits_persist_for_stop_release_and_single_pool_reasoned_create(
    choice_env, monkeypatch
):
    from omnigent.server.session_choice import state_for
    from omnigent.server.session_choice_runtime import stopped_line
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    claude = env.agents[0]["id"]
    env.prefs.patch_namespace(owner, "model_provider_aliases", {"pairs": [["prov-a", "prov-b"]]})
    service = env.app.state.agent_quota_service
    orig_readings = service.pool_readings
    monkeypatch.setattr(
        service,
        "pool_readings",
        lambda context, *, now=None, record_evidence=True: {
            ("claude:prov-a/m1" if k == "claude-prov-a" else k): (
                v.model_copy(update={"id": "claude:prov-a/m1"}) if k == "claude-prov-a" else v
            )
            for k, v in orig_readings(context, now=now, record_evidence=False).items()
        },
    )
    env.settings["schemaVersion"] = 1
    env.settings.pop("limitRules", None)
    # prov-b saved key has maxRunning=1, stopPct=30; canonical prov-a has maxRunning=3, stopPct=1.
    env.settings["limits"] = {
        "claude:prov-b/m1": {
            "maxRunning": 1,
            "reserve": {"mode": "total", "window": "7d", "pct": 35.0, "stopPct": 30.0},
        },
        "claude:prov-a/m1": {
            "maxRunning": 3,
            "reserve": {"mode": "total", "window": "7d", "pct": 2.0, "stopPct": 1.0},
        },
    }
    env.settings["presets"][0]["links"] = [
        {"agent": claude, "model": "prov-b/m1", "meter": "claude:prov-b/m1", "effort": "high"}
    ]
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "links": [
                    {
                        "agent": claude,
                        "model": "prov-b/m1",
                        "meter": "claude:prov-b/m1",
                        "effort": "high",
                    }
                ]
            }
        ]
    ]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    service.report_account(
        owner,
        "claude-prov-a",
        usage_report(
            account_product="claude",
            observed_at=now,
            windows=[
                {"id": "7d", "kind": "weekly", "percent_used": 80.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )

    # Single-pool reasoned create honors saved prov-b stopPct=30 (20% left), receipt maxRunning=1.
    stopped = await create(
        env,
        agent_id=claude,
        model_override="prov-b/m1",
        reasoning_effort="high",
        choice_reason="Need prov-b",
    )
    assert stopped.status_code == 409
    assert stopped.json()["detail"]["code"] == "agent_stopped"
    assert stopped.json()["detail"]["legacyChecks"]["limits"]["maxRunning"] == 1

    # At 50% (>35%): one runs, second queues on cap=1, then stop fires when down to 20%.
    service.report_account(
        owner,
        "claude-prov-a",
        usage_report(
            account_product="claude",
            observed_at=now + 1,
            windows=[
                {"id": "7d", "kind": "weekly", "percent_used": 50.0, "resets_at": now + 86400}
            ],
        ),
        now=now + 1,
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    first_id = first.json()["id"]
    first_conv = env.store.get_conversation(first_id)
    assert first_conv is not None
    assert choice_record(first_conv)["rawPool"] == "claude:prov-b/m1"
    env.store.set_runner_id(first_id, "8" * 32)
    bound_runner = env.store.get_conversation(first_id).runner_id
    assert bound_runner is not None
    env.store.touch_runner_liveness([bound_runner], int(now + 1))
    env.store.set_session_live_status(first_id, "running")

    # Cooldown wins over a concurrency hold. Recovery cannot replay the rejected create.
    state_for(env.app).cooldowns[(owner, "claude:prov-a/m1")] = now + 300
    before_refusal = env.store.list_child_conversation_ids_by_parent([env.parent.id])
    refused = await create(env)
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "session_choice_ask"
    assert {skip["why"] for skip in detail["skipped"]} == {"cooldown"}
    assert env.store.list_child_conversation_ids_by_parent([env.parent.id]) == before_refusal

    state_for(env.app).cooldowns.clear()
    # A distinct, explicit create may queue on prov-b's cap while the first child runs.
    queued = await create(env)
    assert queued.status_code == 201, queued.text
    queued_id = queued.json()["id"]
    assert queued.json()["session_choice"]["outcome"] == "hold"
    queue = HostLoadQueue(env.store)
    start = AsyncMock()
    deliver = AsyncMock()
    monkeypatch.setattr(queue, "_start", start)
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", deliver)
    assert not await queue.release(env.app, queued_id, HOST)
    start.assert_not_awaited()
    deliver.assert_not_awaited()
    assert env.store.get_conversation(queued_id).labels[SLOT_LABEL].startswith("queued@")

    service.report_account(
        owner,
        "claude-prov-a",
        usage_report(
            account_product="claude",
            observed_at=now + 2,
            windows=[
                {"id": "7d", "kind": "weekly", "percent_used": 80.0, "resets_at": now + 86400}
            ],
        ),
        now=now + 2,
    )
    first_after = env.store.get_conversation(first_id)
    assert first_after is not None
    line = stopped_line(env.app, first_after)
    assert line is not None and line.state == "stop"


@pytest.mark.asyncio
async def test_drain_lock_continuing_after_host_load_hold_refreshes_lock_on_release(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.host_load_queue import LABEL as HOST_LOAD_LABEL
    from omnigent.server.session_choice_runtime import _close_drain_locks
    from tests.server.test_agent_quota import usage_report

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    claude = env.agents[0]["id"]
    codex = await create_test_agent(
        env.client,
        name="drain-hold-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "claude-primary": {"reserve": {"mode": "total", "window": "7d", "pct": 10.0}},
        "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
    }
    env.settings["hosts"][HOST]["work"] = [
        [
            {
                "links": [
                    {
                        "agent": claude,
                        "model": "test-model",
                        "meter": "claude-primary",
                        "effort": "high",
                    },
                    {
                        "agent": codex["id"],
                        "model": "cxrouter/gpt-6.2-sol",
                        "effort": "high",
                        "fallbackMode": "drain",
                    },
                ]
            }
        ]
    ]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda conv, *args, **kwargs: (
            "codex-native" if getattr(conv, "agent_id", None) == codex["id"] else "claude-code"
        ),
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("official", ("official", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "claude-primary",
        usage_report(
            account_product="claude",
            observed_at=now,
            windows=[
                {"id": "7d", "kind": "weekly", "percent_used": 95.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 0.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 6 * 86400,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {"id": "card", "kind": "other", "percent_used": 10.0, "resets_at": now + 86400}
            ],
        ),
        now=now,
    )
    first = await create(env)
    assert first.status_code == 201, first.text
    assert first.json()["session_choice"]["pool"] == "codex-pro"
    assert env.prefs.session_choice_snapshot(owner).locks[(HOST, "work", 0, 0)].pool == "codex-pro"

    # Official hits reserve while host load holds the continuing pick on krill.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 90.0,
                    "window_minutes": 7 * 1440,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now + 1,
    )
    held = await create(env)
    assert held.status_code == 201, held.text
    held_id = held.json()["id"]
    held_row = env.store.get_conversation(held_id)
    assert held_row is not None
    env.store.compare_and_set_label(held_id, HOST_LOAD_LABEL, None, f"queued@{HOST}")
    env.store.compare_and_set_label(
        held_id, SLOT_LABEL, held_row.labels.get(SLOT_LABEL), f"queued@{HOST}@krill"
    )
    orig_lock = env.prefs.session_choice_snapshot(owner).locks[(HOST, "work", 0, 0)]
    assert orig_lock.pool == "krill"
    old_lock = orig_lock.model_copy(
        update={"pool": "codex-pro", "route": f'["{HOST}", "{codex["id"]}", "codex-pro"]'}
    )
    env.prefs.apply_drain_lock_delta(
        owner,
        env.prefs.session_choice_snapshot(owner),
        admitted=old_lock,
        replace=orig_lock,
    )
    assert env.prefs.session_choice_snapshot(owner).locks[(HOST, "work", 0, 0)].pool == "codex-pro"

    queue = HostLoadQueue(env.store)
    monkeypatch.setattr(queue, "_start", AsyncMock())
    monkeypatch.setattr(env.app.state.host_load_inputs, "deliver_session", AsyncMock())
    assert await queue.release(env.app, held_id, HOST)
    locks_after_release = env.prefs.session_choice_snapshot(owner).locks
    assert locks_after_release[(HOST, "work", 0, 0)].pool == "krill"
    assert (
        locks_after_release[(HOST, "work", 0, 0)].route == f'["{HOST}", "{codex["id"]}", "krill"]'
    )

    await _close_drain_locks(
        env.app,
        owner,
        pools=("krill",),
        route=f'["{HOST}", "{codex["id"]}", "krill"]',
    )
    assert env.prefs.session_choice_snapshot(owner).locks == {}


def test_pool_admission_blocks_match_policy_pool_product_model_and_resolved_reading_id() -> None:
    from omnigent.server.session_choice import (
        ChoiceRequest,
        SessionChoice,
        evaluate_candidate_link,
    )
    from omnigent.usage.contract import UsageAccountView, UsageWindowView

    now = 1_800_000_000.0
    settings = SessionChoice.model_validate(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                HOST: {
                    "work": [
                        [
                            {
                                "name": "Primary",
                                "links": [
                                    {"agent": "cx", "meter": "krill", "model": "gpt-6.2-sol"}
                                ],
                            }
                        ]
                    ]
                }
            },
        }
    )
    work_type = settings.work_types[0]
    link = settings.hosts[HOST]["work"][0][0].links[0]
    readings = {
        "krill": UsageAccountView(
            id="codex-router-tmb",
            kind="account",
            display_name="Codex Router",
            state="ok",
            freshness="fresh",
            read_at=now - 5,
            windows=[
                UsageWindowView(
                    id="5h",
                    kind="session",
                    state="ok",
                    percent_used=10.0,
                    percent_remaining=90.0,
                    window_minutes=300,
                    resets_at=now + 3600,
                )
            ],
        )
    }

    for blocked_key in ("krill", "codex-router-tmb", "codex:gpt-6.2-sol"):
        request = ChoiceRequest(
            owner=RESERVED_USER_LOCAL,
            host=HOST,
            products={"cx": "codex"},
            pool_admission_blocks={blocked_key: now + 300},
            pool_admission_retry_at={blocked_key: now + 600},
        )
        skipped, skipped_pool, _, _ = evaluate_candidate_link(
            settings,
            work_type,
            link,
            request,
            readings,
            {},
            {},
            {},
            now,
        )
        assert skipped is not None, f"expected admission skip for key={blocked_key}"
        assert skipped.why == "pool_unavailable"
        assert skipped_pool == "krill"
        assert skipped.clears_at == pytest.approx(now + 600)


@pytest.mark.asyncio
async def test_create_200_and_409_include_all_candidate_pool_state_and_skipped_lines(choice_env):
    from omnigent.usage.contract import UsageReport

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    ag_one = await create_test_agent(
        env.client,
        name="p-one",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    ag_two = await create_test_agent(
        env.client,
        name="p-two",
        executor={"type": "omnigent", "config": {"harness": "claude-native"}},
        include_llm=False,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex",
        UsageReport.model_validate(
            {
                "schema_version": 1,
                "observed_at": now,
                "status": "available",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "claude",
        UsageReport.model_validate(
            {
                "schema_version": 1,
                "observed_at": now,
                "status": "available",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 95.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work", "ifFull": "ask"}],
        "hosts": {
            HOST: {
                "work": [
                    [{"links": [{"agent": ag_one["id"], "meter": "codex", "effort": "high"}]}],
                    [{"links": [{"agent": ag_two["id"], "meter": "claude", "effort": "high"}]}],
                ]
            }
        },
        "limitRules": [
            {
                "id": "r-cx",
                "agent": ag_one["id"],
                "reserve": {"mode": "total", "window": "7d", "stopPct": 10},
            },
            {
                "id": "r-cl",
                "agent": ag_two["id"],
                "reserve": {"mode": "total", "window": "7d", "stopPct": 10},
            },
        ],
    }
    env.prefs.replace_session_choice(owner, settings, env.prefs.session_choice(owner)["revision"])
    res_ok = await create(env, require_work_type=True, title="ok-child")
    assert res_ok.status_code == 201, res_ok.text
    pool_state = res_ok.json()["session_choice"]["pool_state"]
    assert {entry["pool"] for entry in pool_state} == {"codex", "claude"}

    # Now put codex into stop line -> 409 carries all candidate pool_state + skipped[].lines.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex",
        UsageReport.model_validate(
            {
                "schema_version": 1,
                "observed_at": now + 1,
                "status": "available",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 95.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now + 1,
    )
    res_409 = await create(env, require_work_type=True, title="blocked-child")
    assert res_409.status_code == 409, res_409.text
    detail = res_409.json()["detail"]
    assert {entry["pool"] for entry in detail["pool_state"]} == {"codex", "claude"}
    assert all(entry["admission"] == "stop" for entry in detail["pool_state"])
    assert all(
        "lines" in skipped_item and skipped_item["lines"] for skipped_item in detail["skipped"]
    )


@pytest.mark.asyncio
async def test_choice_revision_persists_in_label_and_flags_stale_children_on_table_change(
    choice_env,
):
    from omnigent.runner.tool_dispatch import _child_rows_to_entries

    env = choice_env
    owner = RESERVED_USER_LOCAL
    rev1 = env.prefs.session_choice(owner)["revision"]
    res_old = await create(env, title="worker-old")
    assert res_old.status_code == 201, res_old.text
    old_id = res_old.json()["id"]
    old_conv = env.store.get_conversation(old_id)
    assert choice_record(old_conv)["choice_revision"] == rev1
    assert old_conv.labels[CHOICE_LABEL]

    # Swap agent tiers in SessionChoice -> rev2; running worker-old stays untouched.
    new_settings = json.loads(json.dumps(env.settings))
    new_settings["hosts"][HOST]["work"] = [
        [new_settings["hosts"][HOST]["work"][1][0]],
    ]
    rev2_saved = env.prefs.replace_session_choice(owner, new_settings, rev1)
    rev2 = rev2_saved["revision"]
    assert rev2 != rev1

    res_new = await create(env, title="worker-new")
    assert res_new.status_code == 201, res_new.text
    new_id = res_new.json()["id"]
    assert res_new.json()["agent_id"] == env.agents[1]["id"]
    assert choice_record(env.store.get_conversation(old_id))["agent"] == env.agents[0]["id"]
    assert choice_record(env.store.get_conversation(new_id))["choice_revision"] == rev2

    children_resp = await env.client.get(f"/v1/sessions/{env.parent.id}/child_sessions")
    assert children_resp.status_code == 200, children_resp.text
    rows = children_resp.json()["data"]
    by_id = {row["id"]: row for row in rows}
    assert by_id[old_id]["choice_revision"] == rev1
    assert by_id[old_id]["stale_choice_revision"] is True
    assert by_id[new_id]["choice_revision"] == rev2
    assert by_id[new_id]["stale_choice_revision"] is False

    tool_entries = {e["conversation_id"]: e for e in _child_rows_to_entries(rows)}
    assert tool_entries[old_id]["choice_revision"] == rev1
    assert tool_entries[old_id]["stale_choice_revision"] is True
    assert tool_entries[new_id]["choice_revision"] == rev2
    assert tool_entries[new_id]["stale_choice_revision"] is False


@pytest.mark.asyncio
async def test_g10_cxrouter_route_claim_switches_from_outer_krill_and_keeps_queued_bound_pool(
    choice_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.usage.contract import UsageReportV2

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()
    codex = await create_test_agent(
        env.client,
        name="g10-codex",
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    env.settings["schemaVersion"] = 2
    env.settings["limitRules"] = []
    env.settings["codexRoutePools"] = {"cxrouter": "krill", "official": "codex-pro"}
    env.settings["limits"] = {
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0, "stopPct": 4.0}},
    }
    link = {
        "agent": codex["id"],
        "model": "cxrouter/gpt-6.2-sol",
        "meter": "krill",
        "effort": "high",
    }
    env.settings["hosts"][HOST]["work"] = [[{"links": [link]}]]
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *args, **kwargs: "codex-native",
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None),
                    owner=owner,
                    codex_relay_route=(
                        time.monotonic(),
                        LiveRoute("cxrouter", ("cxrouter", "krill"), now),
                    ),
                )
                if hid == HOST
                else None
            )
        ),
    )
    # krill at 1% (below 4% stop), codex-pro healthy 68%.
    env.app.state.agent_quota_service.report_account(
        owner,
        "krill",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "krill",
                "product": "codex",
                "windows": [
                    {
                        "id": "card",
                        "kind": "other",
                        "percent_used": 99.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "codex",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 32.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    # Publish active codex-router RouteClaim combining [codex-pro, krill] with pick=codex-pro.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "codex-pro"}, {"account_id": "krill"}],
                    "pick": "codex-pro",
                },
                "route": {
                    "product": "codex",
                    "host_id": HOST,
                    "model_prefixes": ["cxrouter"],
                },
            }
        ),
        now=now,
    )
    res_claimed = await create(env, title="g10-claimed")
    assert res_claimed.status_code == 201, res_claimed.text
    sc = res_claimed.json()["session_choice"]
    assert sc["outcome"] == "pick"
    assert sc["pool"] == "krill"
    assert "poolLabel" not in sc

    # Expire RouteClaim -> falls back cleanly to QTA-011 / krill stop line.
    env.app.state.agent_quota_service.report_account(
        owner,
        "codex-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 10,
                "source": "cx-router",
                "route": None,
                "account_group": None,
            }
        ),
        now=now + 10,
    )
    env.settings["workTypes"][0]["ifFull"] = "ask"
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    res_fallback = await create(env, title="g10-fallback-stop")
    assert res_fallback.status_code == 409, res_fallback.text
    assert res_fallback.json()["detail"]["skipped"][0]["why"] == "stop"


@pytest.mark.asyncio
async def test_round1_fixes_visibility_batch_scaling_error_boundary_and_hold_recovery(
    choice_env, monkeypatch
):
    from omnigent.server.session_choice import (
        ChoiceRequest,
        Link,
        _readings_for_candidate,
        state_for,
    )
    from omnigent.server.session_choice_runtime import with_resolved_quotas
    from omnigent.usage.contract import UsageAccountView, UsageReportV2

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()

    # 1. Receipt visibility: pool_state returns on POST create response but never persists to
    #    conversation label or LEVEL_READ session snapshot.
    res = await create(env, title="visibility-check")
    assert res.status_code == 201, res.text
    created = res.json()
    assert isinstance(created["session_choice"].get("pool_state"), list)
    conv = env.store.get_conversation(created["id"])
    assert conv is not None
    stored_label = choice_record(conv)
    assert stored_label is not None and "pool_state" not in stored_label

    snap_res = await env.client.get(f"/v1/sessions/{created['id']}")
    assert snap_res.status_code == 200
    snap_sc = snap_res.json().get("session_choice") or {}
    assert "pool_state" not in snap_sc

    # Non-owner session_choice label & LEVEL_READ snapshot parity check.
    from omnigent.server.auth import LEVEL_READ

    collab_user = "collaborator@example.test"
    perms = getattr(env.app.state, "permission_store", None)
    if perms is not None:
        perms.ensure_user(collab_user)
        perms.grant(collab_user, created["id"], LEVEL_READ)
    collab_snap = await env.client.get(
        f"/v1/sessions/{created['id']}",
        headers={"X-Test-User": collab_user},
    )
    if collab_snap.status_code == 200:
        assert "pool_state" not in (collab_snap.json().get("session_choice") or {})

    # 2. Request scaling + error boundary: 4-link host tier uses 1 settings read in batch resolver
    #    and degrades cleanly without crashing create when the quota resolver fails.
    import omnigent.server.agent_quota as aq_mod

    prefs_reads = 0
    orig_read_settings = aq_mod.read_collab_settings

    def counting_settings(*args, **kwargs):
        nonlocal prefs_reads
        prefs_reads += 1
        return orig_read_settings(*args, **kwargs)

    monkeypatch.setattr(aq_mod, "read_collab_settings", counting_settings)
    multi_links = (
        *(
            Link(agent=agent["id"], model=f"model-{idx}")
            for idx, agent in enumerate(env.agents[:2])
        ),
        Link(agent=env.agents[0]["id"], model="model-extra-a"),
        Link(agent=env.agents[0]["id"], model="model-extra-b"),
    )
    req = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={agent["id"]: "codex" for agent in env.agents},
    )
    from omnigent.server.session_choice import Row, SessionChoice

    resolved_settings = SessionChoice.model_validate(env.prefs.session_choice(owner)["settings"])
    patched_tiers = dict(resolved_settings.hosts[HOST])
    wt_id = next(iter(patched_tiers))

    patched_tiers[wt_id] = ((Row(links=multi_links),),)
    resolved_settings = resolved_settings.model_copy(
        update={"hosts": {**resolved_settings.hosts, HOST: patched_tiers}}
    )
    prefs_reads = 0
    _ = with_resolved_quotas(env.app, resolved_settings, req, {}, now, work_type=wt_id)
    assert prefs_reads <= 1

    def failing_batch(*args, **kwargs):
        raise RuntimeError("transient quota failure")

    monkeypatch.setattr(env.app.state.agent_quota_service, "resolve_quotas_batch", failing_batch)
    degraded = with_resolved_quotas(env.app, resolved_settings, req, {}, now, work_type=wt_id)
    assert degraded is not None

    # 3. Hold recovery requires strictly newer claim (observed_at > hold.observed_at),
    #    available router pick, and successful durable write; proxied view=None clears native.
    aq = env.app.state.agent_quota_service
    aq.report_account(
        owner,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "codex",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 100.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    aq.report_account(
        owner,
        "codex-backup",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "codex",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    # Pick points at exhausted codex-pro while backup is usable; claim matches hold observed_at.
    route_str = json.dumps([HOST, "codex-native", "cxrouter"])
    state = state_for(env.app)
    from omnigent.usage.route_holds import RouteHold

    state.route_holds.record(
        owner,
        RouteHold(
            route=route_str,
            state="limited",
            code="relay_limit",
            observed_at=now,
            until=now + 600,
        ),
        aq.snapshot_store,
    )
    aq.report_account(
        owner,
        "codex-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 3600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "codex-pro"}, {"account_id": "codex-backup"}],
                    "pick": "codex-pro",
                },
                "route": {
                    "product": "codex",
                    "host_id": HOST,
                    "model_prefixes": ["cxrouter"],
                },
            }
        ),
        now=now,
    )
    same_ts = aq.resolve_quota(
        owner,
        "codex-router",
        route_str,
        now + 5,
        host_id=HOST,
        product="codex",
        model="gpt-5",
        route_holds=state.route_holds,
    )
    assert same_ts.hold_state == "active"

    # Even with strictly newer timestamp, if durable write fails, hold_state stays active.
    aq.report_account(
        owner,
        "codex-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 20,
                "fresh_until": now + 3600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "codex-pro"}, {"account_id": "codex-backup"}],
                    "pick": "codex-backup",
                },
                "route": {
                    "product": "codex",
                    "host_id": HOST,
                    "model_prefixes": ["cxrouter"],
                },
            }
        ),
        now=now + 20,
    )
    # Selected leaf reading is still within TTL from `now` (<= hold.observed_at), so it
    # must not clear the hold until a post-hold member reading arrives.
    prehold_leaf = aq.resolve_quota(
        owner,
        "codex-router",
        route_str,
        now + 22,
        host_id=HOST,
        product="codex",
        model="gpt-5",
        route_holds=state.route_holds,
    )
    assert prehold_leaf.hold_state == "active"

    aq.report_account(
        owner,
        "codex-backup",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 20,
                "source": "codex",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now + 20,
    )
    orig_record = state.route_holds.record
    monkeypatch.setattr(state.route_holds, "record", lambda *a, **k: False)
    failed_write = aq.resolve_quota(
        owner,
        "codex-router",
        route_str,
        now + 25,
        host_id=HOST,
        product="codex",
        model="gpt-5",
        route_holds=state.route_holds,
    )
    assert failed_write.hold_state == "active"
    monkeypatch.setattr(state.route_holds, "record", orig_record)
    cleared = aq.resolve_quota(
        owner,
        "codex-router",
        route_str,
        now + 26,
        host_id=HOST,
        product="codex",
        model="gpt-5",
        route_holds=state.route_holds,
    )
    assert cleared.hold_state == "cleared"

    # Proxied candidate with QuotaResolution(view=None) drops native reading from scoped pool.
    from omnigent.usage.contract import QuotaResolution

    proxy_link = Link(agent=env.agents[0]["id"], model="cxrouter/gpt-5")
    proxy_req = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={proxy_link.agent_id: "codex"},
        quota_resolutions={(proxy_link.agent_id, proxy_link.model): QuotaResolution()},
    )
    native_view = UsageAccountView(
        id="codex", kind="account", display_name="Codex", state="ok", freshness="fresh"
    )
    scoped = _readings_for_candidate(
        resolved_settings, proxy_link, proxy_req, {"codex": native_view}, "codex"
    )
    assert "codex" not in scoped


@pytest.mark.asyncio
async def test_round2_fixes_refusal_visibility_holds_antigravity_and_readiness(
    choice_env, monkeypatch
):
    from omnigent.server.session_choice import (
        ChoiceRequest,
        EffectiveQuotaReadings,
        Link,
        SessionChoice,
        _readings_for_candidate,
        build_pool_state_summary,
        cxrouter_pool_candidates,
        provider_route,
        state_for,
    )
    from omnigent.server.session_choice_runtime import (
        admit_create,
        with_resolved_quotas,
    )
    from omnigent.usage.contract import QuotaResolution, UsageAccountView, UsageReportV2
    from omnigent.usage.route_holds import RouteHold
    from omnigent.usage.routes import HarnessRoutes, read_harness_routes

    env = choice_env
    owner = RESERVED_USER_LOCAL
    now = time.time()

    # 1. Item 1: 409 refusal omits pool_state for collaborator user_id, keeps it for owner.
    from omnigent.server.schemas import ProjectSessionCreateRequest

    env.settings["limits"]["pool-0"] = {
        "reserve": {"mode": "total", "window": "7d", "stopPct": 10}
    }
    env.settings["limits"]["pool-1"] = {
        "reserve": {"mode": "total", "window": "7d", "stopPct": 10}
    }
    env.settings["workTypes"][0]["ifFull"] = "ask"
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    for pid in ("pool-0", "pool-1"):
        env.app.state.agent_quota_service.report_account(
            owner,
            pid,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": now,
                    "source": "codex",
                    "product": "codex",
                    "windows": [
                        {
                            "id": "7d",
                            "kind": "weekly",
                            "percent_used": 95.0,
                            "window_minutes": 10080,
                            "resets_at": now + 86400,
                        }
                    ],
                }
            ),
            now=now,
        )
    perms = env.app.state.permission_store
    if perms is not None:
        from omnigent.server.auth import LEVEL_READ

        perms.ensure_user("collab@example.test")
        perms.grant("collab@example.test", env.parent.id, LEVEL_READ)
    create_body = ProjectSessionCreateRequest(parent_session_id=env.parent.id, work_type="work")
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as owner_exc:
        async with admit_create(env.app, create_body, env.parent, owner):
            pass
    assert isinstance(owner_exc.value.detail, dict)
    assert isinstance(owner_exc.value.detail.get("pool_state"), list)

    with pytest.raises(HTTPException) as collab_exc:
        async with admit_create(env.app, create_body, env.parent, "collab@example.test"):
            pass
    assert isinstance(collab_exc.value.detail, dict)
    assert "pool_state" not in collab_exc.value.detail

    # 2. Item 2: matched RouteClaim keeps configured candidate instead of live relay fallback.
    link = Link(agent=env.agents[0]["id"], model="cxrouter/gpt-5", meter="pool-0")
    s_live = resolved_settings = SessionChoice.model_validate(env.settings)
    s_live = s_live.model_copy(
        update={"codex_route_pools": {"cxrouter": "pool-0", "live-r": "pool-1"}}
    )
    from omnigent.host.cxrouter_live_route import LiveRoute

    req_claim = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={link.agent_id: "codex"},
        harnesses={link.agent_id: "codex-native"},
        codex_relay_route=LiveRoute("live-r", ("live-r",), now),
        quota_resolutions={
            (link.agent_id, link.model): QuotaResolution(
                view=UsageAccountView(
                    id="codex-router",
                    kind="account",
                    display_name="Router",
                    state="ok",
                    freshness="fresh",
                ),
                matched_claim=True,
                claim_source="router",
            )
        },
    )
    assert cxrouter_pool_candidates(s_live, link, req_claim) == (("pool-0", "pool-0"),)

    # 3. Item 3: QuotaResolution(view=None) strips raw reading BEFORE route hold overlay.
    state = state_for(env.app)

    route_str = provider_route(HOST, link.agent_id, link.model, product="codex")
    aq = env.app.state.agent_quota_service
    state.route_holds.record(
        owner,
        RouteHold(route=route_str, state="stopped", observed_at=now, until=now + 600),
        aq.snapshot_store,
    )
    eff = EffectiveQuotaReadings(
        {
            "codex": UsageAccountView(
                id="codex", kind="account", display_name="Codex", state="ok", freshness="fresh"
            )
        },
        state,
        owner,
        now,
    )
    req_empty = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={link.agent_id: "codex"},
        quota_resolutions={(link.agent_id, link.model): QuotaResolution()},
    )
    scoped_hold = _readings_for_candidate(resolved_settings, link, req_empty, eff, "codex")
    assert "codex" in scoped_hold and scoped_hold["codex"].state == "stopped"

    # 4. Item 6 + 11: Official Antigravity launcher route + candidate_period group filtering.
    from pathlib import Path

    from omnigent.host.frames import AntigravityQuotaWindow, AntigravityUsageBuckets

    assert read_harness_routes("antigravity", Path("/opt/work/ag")) == HarnessRoutes(launcher=True)
    ag_id = env.agents[1]["id"]
    ag_settings = SessionChoice.model_validate(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {HOST: {"work": [[{"links": [{"agent": ag_id, "model": "gemini-3-pro"}]}]]}},
        }
    )
    aq.note_antigravity_usage(
        owner,
        HOST,
        AntigravityUsageBuckets.model_validate(
            {
                "gemini": {"5h": AntigravityQuotaWindow(percent_used=20.0, resets_at=now + 3600)},
                "claude-gpt": {},
            }
        ),
    )
    ag_req = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={ag_id: "antigravity"},
        harnesses={ag_id: "antigravity"},
        host_routes={"antigravity": HarnessRoutes(launcher=True)},
    )
    ag_resolved = with_resolved_quotas(env.app, ag_settings, ag_req, {}, now, work_type="work")
    ag_res = ag_resolved.quota_resolutions.get((ag_id, "gemini-3-pro"))
    assert ag_res is not None and ag_res.view is not None
    ag_scoped = _readings_for_candidate(
        ag_settings,
        Link(agent=ag_id, model="gemini-3-pro"),
        ag_resolved,
        {},
        "antigravity:gemini-3-pro",
    )
    assert "antigravity:gemini-3-pro" in ag_scoped
    ag_meter_link = Link(agent=ag_id, model="gemini-3-pro", meter="gemini")
    ag_meter_req = (
        ag_resolved.model_copy(
            update={
                "quota_resolutions": {(ag_id, "gemini-3-pro"): ag_res},
            }
        )
        if hasattr(ag_resolved, "model_copy")
        else ChoiceRequest(
            owner=owner,
            host=HOST,
            products={ag_id: "antigravity"},
            harnesses={ag_id: "antigravity"},
            quota_resolutions={(ag_id, "gemini-3-pro"): ag_res},
        )
    )
    assert "gemini" in _readings_for_candidate(
        ag_settings, ag_meter_link, ag_meter_req, {}, "gemini"
    )

    # Item 11: candidate_period flows through with_resolved_quotas to group evaluation.
    aq.report_account(
        owner,
        "period-mem",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 3600,
                "product": "codex",
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 10.0,
                        "window_minutes": 300,
                        "resets_at": now + 3000,
                    },
                    {
                        "id": "7d-spark",
                        "kind": "weekly_model",
                        "models": ["spark"],
                        "percent_used": 100.0,
                        "window_minutes": 10080,
                        "resets_at": now + 86400,
                    },
                ],
            }
        ),
        now=now,
    )
    aq.report_account(
        owner,
        "period-grp",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 3600,
                "product": "codex",
                "account_group": {
                    "members": [{"account_id": "period-mem"}],
                    "bucket": "period-grp",
                },
            }
        ),
        now=now,
    )
    period_settings = SessionChoice.model_validate(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                HOST: {
                    "work": [
                        [
                            {
                                "links": [
                                    {"agent": link.agent_id, "model": "m1", "meter": "period-grp"}
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    period_req = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={link.agent_id: "codex"},
        quota_periods={(link.agent_id, None): "7d-spark"},
    )
    p_resolved = with_resolved_quotas(
        env.app, period_settings, period_req, {}, now, work_type="work"
    )
    p_res = p_resolved.quota_resolutions.get((link.agent_id, "m1"))
    assert p_res is not None and p_res.view is not None and p_res.view.state == "exhausted"

    # 5. Item 12: unready host overcome by managed model still enforces exclusion.
    from omnigent.models.model_reference import ModelResolution

    unready_settings = SessionChoice.model_validate(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                HOST: {
                    "work": [
                        [
                            {
                                "links": [
                                    {
                                        "agent": link.agent_id,
                                        "model": "mapped-m",
                                        "meter": "pool-0",
                                    }
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    unready_req = ChoiceRequest(
        owner=owner,
        host=HOST,
        products={link.agent_id: "codex"},
        routing_host_unready=frozenset({link.agent_id}),
        managed_models={link.agent_id: frozenset({"mapped-m"})},
        link_exclusions={link.agent_id: now + 300},
    )
    object.__setattr__(
        unready_settings.hosts[HOST]["work"][0][0].links[0],
        "_model_resolution",
        ModelResolution(saved="mapped-m", model="mapped-m", row_id="mapped-m", outcome="mapped"),
    )
    entries = build_pool_state_summary(unready_settings, unready_req, {}, {}, {}, {}, now=now)
    assert entries and entries[0].admission == "unavailable" and entries[0].clears_at == now + 300


@pytest.mark.asyncio
async def test_ag_acp_context_request_and_two_host_route_claims_resolve_without_extra_meters(
    choice_env, monkeypatch
):
    from omnigent.host.frames import CAP_AGY_ACP_PERMISSIONS_PREFIX, HostHelloFrame
    from omnigent.server.session_choice import (
        Link,
        SessionChoice,
        build_pool_state_summary,
        pool_of,
        pool_of_session,
    )
    from omnigent.server.session_choice_runtime import (
        context_request,
        inputs,
        session_identity,
        session_products,
        stop_targets,
        tile_of_session,
        with_resolved_quotas,
    )
    from omnigent.usage.contract import UsageAccountView, UsageReportV2
    from omnigent.usage.routes import HarnessRoutes

    env = choice_env
    owner = RESERVED_USER_LOCAL
    host_b = "2" * 32
    env.app.state.host_store.upsert_on_connect(host_b, "secondary-host", owner)

    ag_agent = await create_test_agent(
        env.client,
        name="ag-acp-choice",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "ag-acp"}},
    )
    harness_table = [
        ("claude-sdk", "claude"),
        ("claude-native", "claude"),
        ("codex", "codex"),
        ("codex-native", "codex"),
        ("pi", "pi"),
        ("pi-native", "pi"),
        ("opencode", "opencode"),
        ("opencode-native", "opencode"),
        ("cursor-native", "cursor"),
        ("kiro-native", "kiro"),
        ("goose-native", "goose"),
        ("devin-native", "devin"),
        ("antigravity-native", "antigravity"),
        ("qwen-native", "qwen"),
        ("kimi-native", "kimi"),
        ("hermes-native", "hermes"),
        ("openai-agents", "openai-agents"),
        ("acp:other", "acp"),
        ("acp:remotex", "acp"),
        ("acp:ag", "antigravity"),
        ("acp:custom-ag", "antigravity"),
    ]
    monkeypatch.setattr(
        "omnigent.onboarding.acp_auth.acp_agents",
        lambda: [
            SimpleNamespace(slug="ag", name="Antigravity ACP", command="agy acp --stdio"),
            SimpleNamespace(slug="other", name="Other ACP", command="other-cli --acp"),
            SimpleNamespace(slug="custom-ag", name="Custom AG", command="other-cli --acp"),
        ],
    )
    harness_agents = {}
    for harness, _ in harness_table:
        created = await create_test_agent(
            env.client,
            name=f"tbl-{harness.replace(':', '-')}",
            include_llm=False,
            executor={"type": "omnigent", "config": {"harness": harness}},
        )
        harness_agents[harness] = created["id"]

    now = time.time()
    aq = env.app.state.agent_quota_service
    for mid, host, used in (
        ("gw-gem-a", HOST, 15.0),
        ("gw-gem-b", host_b, 35.0),
        ("gw-cl-a", HOST, 25.0),
        ("gw-cl-b", host_b, 55.0),
    ):
        aq.report_account(
            owner,
            mid,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": now,
                    "fresh_until": now + 3600,
                    "product": "antigravity",
                    "host_id": host,
                    "source": "ag-router",
                    "windows": [
                        {
                            "id": "5h",
                            "kind": "session",
                            "percent_used": used,
                            "window_minutes": 300,
                            "resets_at": now + 3600,
                        }
                    ],
                }
            ),
            now=now,
        )
    aq.report_account(
        owner,
        "gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 3600,
                "product": "antigravity",
                "host_id": HOST,
                "source": "ag-router",
                "account_group": {
                    "bucket": "gemini",
                    "hosts": [HOST, host_b],
                    "host_picks": {HOST: "gw-gem-a", host_b: "gw-gem-b"},
                    "members": [{"account_id": "gw-gem-a"}, {"account_id": "gw-gem-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "host_ids": [HOST, host_b],
                    "launcher": True,
                    "models": ["gemini-"],
                },
            }
        ),
        now=now,
    )
    aq.report_account(
        owner,
        "claude-gpt",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 3600,
                "product": "antigravity",
                "host_id": HOST,
                "source": "ag-router",
                "account_group": {
                    "bucket": "claude-gpt",
                    "hosts": [HOST, host_b],
                    "host_picks": {HOST: "gw-cl-a", host_b: "gw-cl-b"},
                    "members": [{"account_id": "gw-cl-a"}, {"account_id": "gw-cl-b"}],
                },
                "route": {
                    "product": "antigravity",
                    "host_ids": [HOST, host_b],
                    "launcher": True,
                    "models": [],
                },
            }
        ),
        now=now,
    )

    tier_links = [
        {"agent": ag_agent["id"], "model": "gemini-3-pro", "meter": "gemini"},
        {"agent": ag_agent["id"], "model": "claude-sonnet-4-6", "meter": "claude-gpt"},
    ]
    ag_settings = SessionChoice.model_validate(
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                HOST: {"work": [[{"links": tier_links}]]},
                host_b: {"work": [[{"links": tier_links}]]},
            },
            "limitRules": [],
        }
    )
    for host_id, name in ((HOST, "sample-host"), (host_b, "secondary-host")):
        conn = env.app.state.host_registry.register(
            host_id,
            AsyncMock(),
            HostHelloFrame(
                "test",
                1,
                name,
                capabilities=[f"{CAP_AGY_ACP_PERMISSIONS_PREFIX}acp:custom-ag"],
                routes={"antigravity": HarnessRoutes(launcher=True)},
            ),
            owner,
        )
        conn.owner = owner

    for host_id, expected_picks in (
        (HOST, {"gemini": ("gw-gem-a", 85.0), "claude-gpt": ("gw-cl-a", 75.0)}),
        (host_b, {"gemini": ("gw-gem-b", 65.0), "claude-gpt": ("gw-cl-b", 45.0)}),
    ):
        req = await context_request(
            env.app,
            owner,
            host_id,
            ag_settings,
            None,
            additional_agents=tuple(harness_agents.values()),
        )
        assert req.products[ag_agent["id"]] == "antigravity"
        for harness, expected_product in harness_table:
            assert req.products[harness_agents[harness]] == expected_product, harness

        readings, running, floors = inputs(env.app, ag_settings, req, now)
        resolved_req = with_resolved_quotas(
            env.app, ag_settings, req, floors, now, work_type="work"
        )
        gem_claim = resolved_req.quota_resolutions[(ag_agent["id"], "gemini-3-pro")]
        cl_claim = resolved_req.quota_resolutions[(ag_agent["id"], "claude-sonnet-4-6")]
        assert gem_claim.matched_claim is True
        assert gem_claim.view is not None and gem_claim.view.id == "gemini"
        assert cl_claim.matched_claim is True
        assert cl_claim.view is not None and cl_claim.view.id == "claude-gpt"

        entries = build_pool_state_summary(
            ag_settings, resolved_req, readings, running, floors, {}, now=now, work_type="work"
        )
        by_pool = {entry.pool: entry.payload() for entry in entries}
        for pool_name, (pick_id, remaining_pct) in expected_picks.items():
            assert pool_name in by_pool
            assert by_pool[pool_name]["source"] == "router_group"
            assert by_pool[pool_name]["remaining_pct"] == pytest.approx(remaining_pct)
            assert by_pool[pool_name]["group"]["pick"] == pick_id

    products_map = session_products(env.app, ag_settings, owner=owner)
    assert products_map[ag_agent["id"]] == "antigravity"
    ag_conv = env.store.create_conversation(
        agent_id=ag_agent["id"],
        host_id=host_b,
        workspace="/opt/work/project",
        model_override="gemini-3-pro",
    )
    assert session_identity(env.app, ag_conv, ag_settings).product == "antigravity"
    assert pool_of_session(ag_conv, ag_settings, products=products_map, groups=None) == "gemini"
    assert (
        tile_of_session(
            ag_conv,
            ag_settings,
            {},
            products_map,
            agent_store=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            host=host_b,
        )
        == "gemini"
    )
    # Custom AG ACP and remote non-AG ACP stay consistent outside context_request.
    custom_settings = SessionChoice.model_validate(
        {
            "schemaVersion": 1,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                host_b: {
                    "work": [
                        [
                            {
                                "links": [
                                    {
                                        "agent": harness_agents["acp:custom-ag"],
                                        "model": "gemini-3-pro",
                                    },
                                    {
                                        "agent": harness_agents["acp:remotex"],
                                        "model": "remote-model",
                                    },
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    custom_products = session_products(env.app, custom_settings, host=host_b, owner=owner)
    assert custom_products[harness_agents["acp:custom-ag"]] == "antigravity"
    assert custom_products[harness_agents["acp:remotex"]] == "acp"
    custom_conv = env.store.create_conversation(
        agent_id=harness_agents["acp:custom-ag"],
        host_id=host_b,
        workspace="/opt/work/project",
        model_override="gemini-3-pro",
    )
    host_b_caps = (f"{CAP_AGY_ACP_PERMISSIONS_PREFIX}acp:custom-ag",)
    assert session_identity(env.app, custom_conv, custom_settings).product == "antigravity"
    assert (
        pool_of_session(
            custom_conv,
            custom_settings,
            products=custom_products,
            host_capabilities=host_b_caps,
        )
        == "antigravity:gemini-3-pro"
    )
    assert (
        tile_of_session(
            custom_conv,
            custom_settings,
            {"antigravity:gemini-3-pro": gem_claim.view},
            custom_products,
            agent_store=env.app.state.agent_store,
            agent_cache=env.app.state.agent_cache,
            host=host_b,
            host_capabilities=host_b_caps,
        )
        == "antigravity:gemini-3-pro"
    )
    # Heterogeneous host capabilities: host_b advertises custom-ag, host_no_cap does not.
    host_no_cap = "3" * 32
    env.app.state.host_store.upsert_on_connect(host_no_cap, "plain-host", owner)
    plain_conn = env.app.state.host_registry.register(
        host_no_cap,
        AsyncMock(),
        HostHelloFrame("test", 1, "plain-host", capabilities=[], routes={}),
        owner,
    )
    plain_conn.owner = owner
    hetero_settings = SessionChoice.model_validate(
        {
            "schemaVersion": 1,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                host_b: {
                    "work": [
                        [{"links": [{"agent": harness_agents["acp:custom-ag"], "model": "m1"}]}]
                    ]
                },
                host_no_cap: {
                    "work": [
                        [{"links": [{"agent": harness_agents["acp:custom-ag"], "model": "m1"}]}]
                    ]
                },
            },
        }
    )
    running_custom_b = env.store.create_conversation(
        agent_id=harness_agents["acp:custom-ag"],
        host_id=host_b,
        workspace="/opt/work/project",
        model_override="m1",
    )
    running_custom_plain = env.store.create_conversation(
        agent_id=harness_agents["acp:custom-ag"],
        host_id=host_no_cap,
        workspace="/opt/work/project",
        model_override="m1",
    )
    env.store.set_runner_id(running_custom_b.id, "r" * 32)
    env.store.set_runner_id(running_custom_plain.id, "r" * 32)
    env.store.touch_runner_liveness(["r" * 32], int(now))
    env.store.set_session_live_status(running_custom_b.id, "running")
    env.store.set_session_live_status(running_custom_plain.id, "running")
    hetero_readings = {
        "antigravity:m1": gem_claim.view,
        "acp:m1": UsageAccountView(
            id="acp:m1",
            kind="account",
            display_name="ACP",
            product="acp",
            state="ok",
            freshness="fresh",
        ),
    }
    hetero_targets = stop_targets(
        env.app,
        owner,
        hetero_settings,
        hetero_readings,
        {},
        {"antigravity:m1", "acp:m1"},
        now,
    )
    assert running_custom_b.id in hetero_targets["antigravity:m1"]
    assert running_custom_plain.id in hetero_targets["acp:m1"]
    hetero_doc = hetero_settings.model_dump(by_alias=True, exclude_none=True)
    env.prefs.replace_session_choice(
        owner, hetero_doc, env.prefs.session_choice(owner)["revision"]
    )
    usage_readings = {
        **hetero_readings,
        "antigravity:m2": UsageAccountView(
            id="antigravity:m2",
            kind="account",
            display_name="AG 2",
            product="antigravity",
            state="ok",
            freshness="fresh",
        ),
    }
    with monkeypatch.context() as mp:
        mp.setattr(
            env.app.state.agent_quota_service,
            "pool_readings",
            lambda *args, **kwargs: usage_readings,
        )
        lines_resp = await env.client.get("/v1/me/usage/lines?running=1")
    assert lines_resp.status_code == 200, lines_resp.text
    tiles = lines_resp.json()["tiles"]
    assert running_custom_b.id in tiles["antigravity:m1"]["running"]
    assert running_custom_plain.id in tiles["acp:m1"]["running"]

    # Unmetered link resolves via pool_of to antigravity:<model>.
    unmetered = Link(agent=ag_agent["id"], model="gemini-3-pro")
    assert pool_of(custom_settings, unmetered, products_map[unmetered.agent_id]) == (
        "antigravity:gemini-3-pro"
    )
    assert (
        pool_of_session(
            env.store.create_conversation(
                agent_id=ag_agent["id"],
                host_id=host_b,
                workspace="/opt/work/project",
                model_override="gemini-3-pro",
            ),
            SessionChoice.model_validate({"schemaVersion": 1, "enabled": True}),
        )
        is None
    )


@pytest.mark.asyncio
async def test_agent_create_refuses_missing_effort_and_allows_ag_o_mode(
    project_choice_env, db_uri
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore

    env = project_choice_env
    claude = await create_test_agent(
        env.client,
        name="choice-claude-req",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "claude-opus-4-6",
            "config": {"harness": "claude-native"},
        },
    )
    ag_o = await create_test_agent(
        env.client,
        name="choice-ag-o",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "gemini-pro-orchestrator-neon",
            "config": {"harness": "ag-acp"},
        },
    )
    acp_cursor = await create_test_agent(
        env.client,
        name="choice-cursor-no-effort",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "cursor-no-effort",
            "config": {"harness": "acp:cursor"},
        },
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        HOST,
        "acp:cursor",
        [{"id": "cursor-no-effort", "efforts": []}],
        int(time.time()),
    )
    env.app.state.host_model_catalog_cache_store = catalogs

    # 1. Refused named agent create when effort is missing on an effort-capable model.
    refused = await create(
        env, agent_id=claude["id"], model_override="claude-opus-4-6", user_named=True
    )
    assert refused.status_code == 400, refused.text
    assert "choice-claude-req" in refused.text
    assert "claude-opus-4-6" in refused.text
    assert "high" in refused.text

    # 2. Allowed create for AG O mode via allow-list, recording effort source.
    allowed_o = await create(
        env, agent_id=ag_o["id"], model_override="gemini-pro-orchestrator-neon", user_named=True
    )
    assert allowed_o.status_code == 201, allowed_o.text
    o_json = allowed_o.json()
    assert o_json["reasoning_effort"] is None
    assert o_json["reasoning_effort_source"] == "allowlist"
    assert o_json["session_choice"]["effortSource"] == "allowlist"

    # 3. Allowed create for model advertising empty efforts list, recording none_supported.
    allowed_cursor = await create(
        env, agent_id=acp_cursor["id"], model_override="cursor-no-effort", user_named=True
    )
    assert allowed_cursor.status_code == 201, allowed_cursor.text
    c_json = allowed_cursor.json()
    assert c_json["reasoning_effort"] is None
    assert c_json["reasoning_effort_source"] == "none_supported"

    # 4. work_type create fills effort from its saved link and exposes link source.
    save_links = [
        {"agent": claude["id"], "model": "claude-opus-4-6", "effort": "high"},
    ]
    env.settings["presets"][0]["links"] = save_links
    env.settings["hosts"][HOST]["work"][0][0]["links"] = save_links
    env.prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        env.settings,
        env.prefs.session_choice(RESERVED_USER_LOCAL)["revision"],
    )
    by_work_type = await create(env)
    assert by_work_type.status_code == 201, by_work_type.text
    w_json = by_work_type.json()
    assert w_json["reasoning_effort"] == "high"
    assert w_json["reasoning_effort_source"] == "link"

    # 5. No-catalog model on a multi-vendor harness is allowed and records unknown source.
    pi_uncataloged = await create_test_agent(
        env.client,
        name="choice-pi-uncataloged",
        include_llm=False,
        executor={"type": "omnigent", "model": "custom-open-model", "config": {"harness": "pi"}},
    )
    allowed_unknown = await create(
        env, agent_id=pi_uncataloged["id"], model_override="custom-open-model", user_named=True
    )
    assert allowed_unknown.status_code == 201, allowed_unknown.text
    u_json = allowed_unknown.json()
    assert u_json["reasoning_effort"] is None
    assert u_json["reasoning_effort_source"] == "unknown"

    # 6. Named sub_agent_name create without X-Omnigent-Create-Origin header still enforces effort.
    claude_sub_parent = await create_test_agent(
        env.client,
        name="choice-claude-sub-parent",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "claude-opus-4-6",
            "config": {"harness": "claude-native"},
        },
        sub_agents=[
            {
                "name": "helper-without-header",
                "executor": {
                    "type": "omnigent",
                    "model": "claude-opus-4-6",
                    "config": {"harness": "claude-native"},
                },
            }
        ],
    )
    sub_refused = await env.client.post(
        "/v1/sessions",
        json={
            "parent_session_id": env.parent.id,
            "agent_id": claude_sub_parent["id"],
            "model_override": "claude-opus-4-6",
            "sub_agent_name": "helper-without-header",
        },
    )
    assert sub_refused.status_code == 400, sub_refused.text
    assert "choice-claude-sub-parent" in sub_refused.text
    assert "claude-opus-4-6" in sub_refused.text
    assert "high" in sub_refused.text
    assert w_json["session_choice"]["effortSource"] == "link"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "grant_fails_no_on_persisted",
        "drain_fails_no_on_persisted",
        "admit_fails_with_on_persisted",
        "admit_fails_no_on_persisted",
        "cancel_during_admit_route_commit",
        "cancel_after_admit_route_commit_no_on_persisted",
        "cancel_after_admit_route_commit_preserves_newer_failure",
        "cancel_before_admit_route_commit_via_http_caller_cleanup",
        "cancel_after_admit_route_commit_via_http_caller_cleanup",
        "cancel_after_noop_admission_via_http_caller_cleanup",
        "prelaunch_failure_after_noop_admission",
        "prelaunch_cancel_after_noop_admission",
        "prelaunch_failure_after_route_commit",
    ],
)
async def test_r2_f1_persisted_failure_and_cancel_cleanup_consistency(
    choice_env, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import threading

    from fastapi import HTTPException
    from starlette.requests import Request

    from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
    from omnigent.server.routes._host_worktree import CreatedWorktree
    from omnigent.server.routes._sessions import orchestration as orch
    from omnigent.server.routes._sessions.orchestration import _create_session_from_existing_agent
    from omnigent.server.schemas import ProjectSessionCreateRequest, SessionGitOptions
    from omnigent.server.session_choice import state_for
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    env = choice_env
    owner = RESERVED_USER_LOCAL
    codex_agent = await create_test_agent(
        env.client,
        name="choice-codex-r2cancel",
        include_llm=False,
        executor={
            "type": "omnigent",
            "model": "cxrouter/model",
            "config": {"harness": "codex-native"},
        },
    )
    agent_id = codex_agent["id"]
    model = "cxrouter/model"
    link = {"agent": agent_id, "model": model, "meter": "pool-a"}
    env.settings["presets"] = [{"id": "p0", "name": "Codex", "links": [link]}]
    env.settings["hosts"][HOST]["work"] = [[{"preset": "p0", "links": [link], "weight": 1}]]
    env.settings["limits"] = {}
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    permissions = SqlAlchemyPermissionStore(env.store.storage_location)
    # External DB fixtures clear the local admin seeded by migrations. Both
    # entry points need the caller and its session-scoped agent before we
    # inject failures in the new child's grants or admission.
    permissions.ensure_user(owner)
    permissions.grant(owner, env.parent.id, LEVEL_OWNER)
    permissions.grant(owner, codex_agent["_session_id"], LEVEL_EDIT)
    env.app.state.permission_store = permissions
    aq = env.app.state.agent_quota_service
    t0 = time.time() - 30.0
    pool_route = json.dumps([HOST, agent_id, "cxrouter"])
    state = state_for(env.app)
    noop_admission = "noop_admission" in case
    if not noop_admission:
        state.route_holds.record(
            owner,
            RouteHold(
                route=pool_route,
                state="limited",
                code="relay_limit",
                observed_at=t0,
                until=t0 + 600,
            ),
            aq.snapshot_store,
        )
    aq.report_account(
        owner,
        "m-r2cancel",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 3600,
                "source": "pool-a",
                "product": "codex",
                "host_id": HOST,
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
    aq.report_account(
        owner,
        "grp-r2cancel",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "m-r2cancel"}],
                    "pick": "m-r2cancel",
                    "bucket": "pool-a",
                },
            }
        ),
        now=t0 + 10,
    )
    aq.report_account(
        owner,
        "grp-r2cancel",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["cxrouter"]},
            }
        ),
        now=t0 + 10,
    )

    removed_worktrees: list[tuple[str, str, str]] = []

    async def _fake_create_wt(**_kwargs):
        return CreatedWorktree(
            worktree_path="/opt/work/project-wt",
            branch="feature/r2cancel",
            workspace="/opt/work/project-wt",
        )

    async def _fake_canon_wt(*, worktree_path: str, **_kwargs) -> str:
        return worktree_path

    async def _spy_remove_wt(*, host_id: str, worktree_path: str, branch: str, **_kwargs) -> bool:
        removed_worktrees.append((host_id, worktree_path, branch))
        return True

    async def _fake_validate_ws(*, workspace: str, **_kwargs) -> str:
        return workspace

    monkeypatch.setattr(orch, "_create_session_worktree", _fake_create_wt)
    monkeypatch.setattr(orch, "_canonical_worktree_path", _fake_canon_wt)
    monkeypatch.setattr(orch, "_remove_session_worktree_best_effort", _spy_remove_wt)
    monkeypatch.setattr(orch, "_validate_session_workspace", _fake_validate_ws)

    delete_calls: list[str] = []
    orig_delete = env.store.delete_conversation

    async def _spy_delete(conversation_id: str, *args, **kwargs):
        delete_calls.append(conversation_id)
        return await orig_delete(conversation_id, *args, **kwargs)

    monkeypatch.setattr(env.store, "delete_conversation", _spy_delete)

    persisted_records: list[tuple[str, object, object]] = []

    def _on_persisted(sid, conv, remove_wt) -> None:
        persisted_records.append((sid, conv, remove_wt))

    body = ProjectSessionCreateRequest(
        parent_session_id=env.parent.id,
        work_type="work",
        host_id=HOST,
        workspace="/opt/work/project",
        git=SessionGitOptions(branch_name="feature/r2cancel"),
    )
    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/sessions",
            "headers": [(b"x-omnigent-session-choice", b"1")],
            "app": env.app,
        }
    )

    def _fresh_holds() -> RouteHolds:
        hydrated = RouteHolds()
        hydrated.hydrate(owner, aq.snapshot_store, time.time())
        return hydrated

    def _remaining_ids() -> set[str]:
        return {row.id for row in env.store.list_conversations(limit=50, kind=None).data}

    before_ids = _remaining_ids()

    if case == "grant_fails_no_on_persisted":

        def _boom_grant(*_args, **_kwargs):
            raise RuntimeError("grant failed")

        monkeypatch.setattr(permissions, "grant", _boom_grant)
        with pytest.raises(RuntimeError, match="grant failed"):
            await _create_session_from_existing_agent(
                env.store,
                env.app.state.agent_store,
                None,
                body,
                req,
                user_id=owner,
                permission_store=permissions,
            )
        assert _fresh_holds().get(owner, pool_route).blocks(time.time())
        assert len(delete_calls) == 1
        assert _remaining_ids() == before_ids
        assert len(removed_worktrees) == 1
        return

    if case == "drain_fails_no_on_persisted":
        from dataclasses import replace

        from omnigent.server import session_choice_runtime as scr
        from omnigent.server.session_choice import DrainLock, Link

        orig_select = state.select
        saved_rev = env.prefs.session_choice(owner)["revision"]

        def _select_with_drain(*args, **kwargs):
            plan = orig_select(*args, **kwargs)
            return replace(
                plan,
                lock=DrainLock(
                    host_id=HOST,
                    work_type="work",
                    tier_index=0,
                    row_position=0,
                    saved_link=Link(agent=agent_id, model=model, meter="pool-a"),
                    row_identity="r0",
                    settings_revision=saved_rev,
                    since=time.time(),
                    pool="pool-a",
                    route=pool_route,
                ),
            )

        async def _boom_drain(*_args, **_kwargs):
            raise RuntimeError("drain failed")

        monkeypatch.setattr(state, "select", _select_with_drain)
        monkeypatch.setattr(scr, "_persist_admitted_drain", _boom_drain)
        with pytest.raises(RuntimeError, match="drain failed"):
            await _create_session_from_existing_agent(
                env.store,
                env.app.state.agent_store,
                None,
                body,
                req,
                user_id=owner,
                permission_store=permissions,
            )
        assert _fresh_holds().get(owner, pool_route).blocks(time.time())
        assert len(delete_calls) == 1
        assert _remaining_ids() == before_ids
        assert len(removed_worktrees) == 1
        return

    if case in {"admit_fails_with_on_persisted", "admit_fails_no_on_persisted"}:
        orig_grant = permissions.grant

        def _grant_then_late_hold(*args, **kwargs):
            orig_grant(*args, **kwargs)
            other = RouteHolds()
            other.record(
                owner,
                RouteHold(
                    route=pool_route,
                    state="limited",
                    code="relay_limit",
                    observed_at=time.time(),
                    until=time.time() + 600,
                ),
                aq.snapshot_store,
            )

        monkeypatch.setattr(permissions, "grant", _grant_then_late_hold)
        with_cb = case == "admit_fails_with_on_persisted"
        with pytest.raises(HTTPException) as exc:
            await _create_session_from_existing_agent(
                env.store,
                env.app.state.agent_store,
                None,
                body,
                req,
                user_id=owner,
                permission_store=permissions,
                on_persisted=_on_persisted if with_cb else None,
            )
        assert exc.value.status_code == 409
        assert _fresh_holds().get(owner, pool_route).blocks(time.time())
        if with_cb:
            assert len(persisted_records) == 1
            sid = persisted_records[0][0]
            assert delete_calls == []
            assert env.store.get_conversation(sid) is not None
            assert removed_worktrees == []
        else:
            assert len(delete_calls) == 1
            assert _remaining_ids() == before_ids
            assert len(removed_worktrees) == 1
        return

    if case == "cancel_during_admit_route_commit":
        entered = threading.Event()
        allow_finish = threading.Event()
        settled = threading.Event()
        orig_admit = state.route_holds.admit_routes

        def _blocking_admit(*args, **kwargs):
            entered.set()
            assert allow_finish.wait(5.0)
            try:
                return orig_admit(*args, **kwargs)
            finally:
                settled.set()

        monkeypatch.setattr(state.route_holds, "admit_routes", _blocking_admit)
        task = asyncio.create_task(
            _create_session_from_existing_agent(
                env.store,
                env.app.state.agent_store,
                None,
                body,
                req,
                user_id=owner,
                permission_store=permissions,
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        allow_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(settled.wait, 5.0)
        assert _fresh_holds().get(owner, pool_route).blocks(time.time())
        assert len(delete_calls) == 1
        assert _remaining_ids() == before_ids
        assert len(removed_worktrees) == 1
        return

    if case in {
        "cancel_after_admit_route_commit_no_on_persisted",
        "cancel_after_admit_route_commit_preserves_newer_failure",
    }:
        from dataclasses import replace

        from omnigent.server import session_choice_runtime as scr
        from omnigent.server.session_choice import DrainLock, Link

        closed_drains: list[tuple[tuple, dict]] = []
        orig_close_drain = scr._close_drain_locks

        async def _spy_close_drain(*args, **kwargs):
            closed_drains.append((args, kwargs))
            return await orig_close_drain(*args, **kwargs)

        if case == "cancel_after_admit_route_commit_no_on_persisted":
            orig_select = state.select
            saved_rev = env.prefs.session_choice(owner)["revision"]

            def _select_with_drain(*args, **kwargs):
                plan = orig_select(*args, **kwargs)
                return replace(
                    plan,
                    lock=DrainLock(
                        host_id=HOST,
                        work_type="work",
                        tier_index=0,
                        row_position=0,
                        saved_link=Link(agent=agent_id, model=model, meter="pool-a"),
                        row_identity="r0",
                        settings_revision=saved_rev,
                        since=time.time(),
                        pool="pool-a",
                        route=pool_route,
                    ),
                )

            monkeypatch.setattr(state, "select", _select_with_drain)
            monkeypatch.setattr(scr, "_close_drain_locks", _spy_close_drain)

        entered = threading.Event()
        allow_finish = threading.Event()
        settled = threading.Event()
        admit_calls = 0
        orig_admit = state.route_holds.admit_routes

        def _post_commit_blocking_admit(*args, **kwargs):
            nonlocal admit_calls
            admit_calls += 1
            try:
                result = orig_admit(*args, **kwargs)
                entered.set()
                assert allow_finish.wait(5.0)
                return result
            finally:
                settled.set()

        monkeypatch.setattr(state.route_holds, "admit_routes", _post_commit_blocking_admit)
        task = asyncio.create_task(
            _create_session_from_existing_agent(
                env.store,
                env.app.state.agent_store,
                None,
                body,
                req,
                user_id=owner,
                permission_store=permissions,
            )
        )
        assert await asyncio.to_thread(entered.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        if case == "cancel_after_admit_route_commit_preserves_newer_failure":
            RouteHolds().record(
                owner,
                RouteHold(
                    route=pool_route,
                    state="stopped",
                    code="newer_stop",
                    observed_at=time.time() + 1.0,
                ),
                aq.snapshot_store,
            )
        allow_finish.set()
        _resp, conv, _resolved = await task
        assert await asyncio.to_thread(settled.wait, 5.0)
        assert admit_calls == 1
        assert delete_calls == []
        assert removed_worktrees == []
        assert env.store.get_conversation(conv.id) is not None
        assert _remaining_ids() == before_ids | {conv.id}
        if case == "cancel_after_admit_route_commit_no_on_persisted":
            assert closed_drains == []
            assert not _fresh_holds().get(owner, pool_route).blocks(time.time())
        else:
            newer = _fresh_holds().get(owner, pool_route)
            assert newer is not None
            assert newer.state == "stopped"
            assert newer.code == "newer_stop"
            assert newer.blocks(time.time() + 2.0)
        return

    import contextlib

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._require_user",
        lambda *_a, **_kw: owner,
    )
    payload = {
        "parent_session_id": env.parent.id,
        "work_type": "work",
        "host_id": HOST,
        "workspace": "/opt/work/project",
        "reasoning_effort": "high",
        "git": {"branch_name": "feature/r2cancel"},
    }

    if case.startswith("prelaunch_"):
        from omnigent.server.routes.sessions import routes_core

        lookup_entered = asyncio.Event()
        lookup_ids: list[str] = []

        async def fail_runner_lookup(session_id, _router, *, conversation):
            assert conversation.id == session_id
            lookup_ids.append(session_id)
            lookup_entered.set()
            if case == "prelaunch_cancel_after_noop_admission":
                await asyncio.Future()
            raise HTTPException(503, "runner lookup failed")

        monkeypatch.setattr(routes_core, "_get_runner_client", fail_runner_lookup)
        task = asyncio.create_task(env.client.post("/v1/sessions", headers=HEADERS, json=payload))
        if case == "prelaunch_cancel_after_noop_admission":
            await asyncio.wait_for(lookup_entered.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            response = await task
            assert response.status_code == 503, response.text
            assert "runner lookup failed" in response.text
        assert len(lookup_ids) == 1
        session_id = lookup_ids[0]
        if noop_admission:
            assert delete_calls == [session_id]
            assert _remaining_ids() == before_ids
            assert permissions.get(owner, session_id) is None
            assert len(removed_worktrees) == 1
            assert _fresh_holds().get(owner, pool_route) is None
        else:
            assert delete_calls == []
            assert removed_worktrees == []
            assert _remaining_ids() == before_ids | {session_id}
            assert not _fresh_holds().get(owner, pool_route).blocks(time.time())
        return

    before_commit = case == "cancel_before_admit_route_commit_via_http_caller_cleanup"
    entered = threading.Event()
    allow_finish = threading.Event()
    settled = threading.Event()
    admit_calls = 0
    orig_admit = state.route_holds.admit_routes

    def _http_blocking_admit(*args, **kwargs):
        nonlocal admit_calls
        admit_calls += 1
        try:
            if before_commit:
                entered.set()
                # HTTP cancellation must reach the worker before we let it
                # commit. One event-loop turn need not cross every middleware.
                assert kwargs["cancel_event"].wait(5.0)
                return orig_admit(*args, **kwargs)
            result = orig_admit(*args, **kwargs)
            entered.set()
            assert allow_finish.wait(5.0)
            return result
        finally:
            settled.set()

    monkeypatch.setattr(state.route_holds, "admit_routes", _http_blocking_admit)
    task = asyncio.create_task(env.client.post("/v1/sessions", headers=HEADERS, json=payload))
    waited = await asyncio.to_thread(entered.wait, 5.0)
    if not waited:
        resp = task.result() if task.done() and not task.cancelled() else None
        pytest.fail(
            f"admit_routes not reached; done={task.done()} "
            f"status={getattr(resp, 'status_code', None)} body={getattr(resp, 'text', None)}"
        )
    task.cancel()
    await asyncio.sleep(0)
    allow_finish.set()
    if before_commit or noop_admission:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(settled.wait, 5.0)
        assert admit_calls == 1
        hold = _fresh_holds().get(owner, pool_route)
        if noop_admission:
            assert hold is None
        else:
            assert hold.blocks(time.time())
        assert len(delete_calls) == 1
        assert _remaining_ids() == before_ids
        assert len(removed_worktrees) == 1
    else:
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(settled.wait, 5.0)
        await asyncio.sleep(0)
        assert admit_calls == 1
        assert not _fresh_holds().get(owner, pool_route).blocks(time.time())
        assert delete_calls == []
        assert removed_worktrees == []
        created_ids = _remaining_ids() - before_ids
        assert len(created_ids) == 1
        created_id = next(iter(created_ids))
        assert env.store.get_conversation(created_id) is not None
        grant = permissions.get(owner, created_id)
        assert grant is not None
        assert grant.level == LEVEL_OWNER


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lookup", "cancel", "append"])
async def test_excluded_drain_is_unchanged_if_child_fails_before_first_input(
    drain_choice_env, monkeypatch, failure
):
    from fastapi import HTTPException

    from omnigent.server import session_choice_runtime as runtime
    from omnigent.server.routes.sessions import routes_core

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    state = runtime.state_for(env.app)
    state.exhausted[(owner, "pool-0")] = time.time() + 600
    first = await create(env)
    assert first.status_code == 201, first.text
    state.exhausted.clear()
    old = env.prefs.session_choice_snapshot(owner).locks
    assert [lock.pool for lock in old.values()] == ["pool-1"]
    seen = []
    entered = asyncio.Event()

    async def lookup(sid, router, *, conversation):
        seen.append(sid)
        entered.set()
        if failure == "cancel":
            await asyncio.Future()
        if failure != "append":
            raise HTTPException(503, "runner lookup failed")

    def fail_append(sid, items, **kwargs):
        assert seen == [sid]
        raise HTTPException(503, "input append failed")

    if failure == "append":
        monkeypatch.setattr(env.app.state.startup_inputs.conversations, "append", fail_append)
    monkeypatch.setattr(routes_core, "_get_runner_client", lookup)
    task = asyncio.create_task(
        create(
            env,
            exclude=["pool-1"],
            host_type="managed",
            initial_input={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "first"}]},
            },
        )
    )
    if failure == "cancel":
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    else:
        response = await task
        assert response.status_code == 503, response.text
        if failure == "append":
            assert "input append failed" in response.text
    assert len(seen) == 1
    assert env.store.get_conversation(seen[0]) is None
    assert env.prefs.session_choice_snapshot(owner).locks == old
    assert (owner, "pool-1") not in state.cooldowns


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["settings_save", "write_failure", "cancel", "shutdown", "late"])
async def test_excluded_drain_swap_keeps_the_old_lock_until_atomic_replacement(
    drain_choice_env, monkeypatch, race
):
    import threading

    from omnigent.server import session_choice_runtime as runtime
    from omnigent.server.managed_hosts import (
        ManagedLaunchTracker,
        ManagedSandboxConfig,
        ManagedSandboxDeployment,
    )
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.startup_inputs import STARTUP_LABEL

    env = drain_choice_env
    owner = RESERVED_USER_LOCAL
    links = env.settings["hosts"][HOST]["work"][0][0]["links"]
    links.append({**links[1], "meter": "pool-2", "model": "second-fallback"})
    env.prefs.replace_session_choice(
        owner, env.settings, env.prefs.session_choice(owner)["revision"]
    )
    state = runtime.state_for(env.app)
    state.exhausted[(owner, "pool-0")] = time.time() + 600
    first = await create(env)
    assert first.status_code == 201, first.text
    [old] = env.prefs.session_choice_snapshot(owner).locks.values()
    assert old.pool == "pool-1"
    before = {row.id for row in env.store.list_conversations(limit=50, kind=None).data}

    entered, resume = asyncio.Event(), asyncio.Event()
    persist = runtime._persist_admitted_drain
    writes = []

    async def pause_replacement(app, user, snapshot, admitted, **kwargs):
        writes.append(admitted.pool)
        assert kwargs["replacing"] == old
        entered.set()
        await resume.wait()
        return await persist(app, user, snapshot, admitted, **kwargs)

    def fail_write(*args, **kwargs):
        raise RuntimeError("replacement write failed")

    monkeypatch.setattr(runtime, "_persist_admitted_drain", pause_replacement)
    env.app.state.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.test",
            launcher_factory=AsyncMock(),
            token_ttl_s=3600,
            provider="test",
        )
    )
    env.app.state.managed_launches = ManagedLaunchTracker()

    async def provision(**_kwargs):
        if race == "shutdown":
            await asyncio.Event().wait()

    launch = AsyncMock(side_effect=provision)
    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    first_input = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "first"}]},
    }
    task = asyncio.create_task(
        create(
            env,
            exclude=["pool-1"],
            initial_input=first_input,
            host_type="managed",
        )
    )
    writing, release = threading.Event(), threading.Event()
    written = threading.Event()
    insert_label = env.store.insert_label_if_absent

    def pause_label(session_id, key, value):
        if key != STARTUP_LABEL:
            return insert_label(session_id, key, value)
        writing.set()
        assert release.wait(10)
        result = insert_label(session_id, key, value)
        written.set()
        return result

    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        between = env.prefs.session_choice_snapshot(owner)
        assert between.locks == {old.key: old}
        [new_id] = {
            row.id for row in env.store.list_conversations(limit=50, kind=None).data
        } - before
        assert len(env.store.list_pending_inputs(new_id)) == 1
        if race == "settings_save":
            env.settings["workTypes"][0]["label"] = "Updated work"
            env.prefs.replace_session_choice(owner, env.settings, between.revision)
        elif race == "write_failure":
            monkeypatch.setattr(env.prefs, "apply_drain_lock_delta", fail_write)
        else:
            task.cancel()
            await asyncio.sleep(0)
            if race in {"shutdown", "late"}:
                monkeypatch.setattr(env.store, "insert_label_if_absent", pause_label)
                resume.set()
                assert await asyncio.to_thread(writing.wait, 5)
                if race == "late":
                    await helpers.cancel_managed_launch_tasks()
                    [saved] = env.store.list_pending_inputs(new_id)
                    assert saved.status == "failed"
                    # The worker can outlive even the joined scheduling task.
                    [prep] = [
                        t
                        for t in asyncio.all_tasks()
                        if getattr(t.get_coro(), "__name__", "") == "_schedule_managed_launch"
                    ]
                    prep.cancel()
                    await asyncio.gather(prep, return_exceptions=True)
                    assert prep.cancelled()
                    release.set()
                    assert await asyncio.to_thread(written.wait, 5)
                else:
                    shutdown = asyncio.create_task(helpers.cancel_managed_launch_tasks(drain_s=2))
                    await asyncio.sleep(0)
                    assert not shutdown.done()
                    release.set()
                    await asyncio.wait_for(shutdown, 10)
    finally:
        release.set()
        resume.set()
        [result] = await asyncio.gather(task, return_exceptions=True)
    if race in {"cancel", "shutdown", "late"}:
        assert isinstance(result, asyncio.CancelledError)
        if race == "late":
            launch.assert_not_called()
        else:
            launch.assert_awaited_once()
            assert launch.await_args.kwargs["session_id"] == new_id
        if race != "cancel":
            assert env.store.get_conversation(new_id).labels[STARTUP_LABEL] == "failed"
            [saved] = env.store.list_pending_inputs(new_id)
            assert saved.status == "failed"
    else:
        assert isinstance(result, httpx.Response) and result.status_code == 201, result
        assert result.json()["session_choice"]["pool"] == "pool-2"
    after = {row.id for row in env.store.list_conversations(limit=50, kind=None).data}
    assert len(after - before) == 1
    assert writes == ["pool-2"]
    assert (owner, "pool-1") in state.cooldowns
    locks = env.prefs.session_choice_snapshot(owner).locks
    if race in {"cancel", "shutdown", "late"}:
        assert locks[old.key].pool == "pool-2"
    else:
        assert locks[old.key].pool == "pool-1"
        assert "Started draining" not in result.json()["session_choice"]["reason"]


@pytest.mark.asyncio
async def test_repeated_exclude_does_not_renew_cooldown_and_failed_create_rolls_back(
    quota_runner, monkeypatch
):
    from omnigent.server.session_choice import POOL_COOLDOWN_SECONDS, state_for
    from omnigent.stores.conversation_store import NameAlreadyExistsError

    env = quota_runner
    owner = RESERVED_USER_LOCAL
    env.prefs.patch_namespace(owner, "session_collab", {"openRateCount": 25})
    t0 = 1_800_000_000.0
    clock = [t0]
    monkeypatch.setattr("omnigent.server.session_choice_runtime.time.time", lambda: clock[0])

    link0 = {"agent": env.agents[0]["id"], "model": "model-0", "effort": "high", "meter": "pool-0"}
    link1 = {
        "agent": env.agents[1]["id"],
        "model": "model-1",
        "effort": "high",
        "meter": "pool-1",
        "fallbackMode": "drain",
    }
    link2 = {
        "agent": env.agents[1]["id"],
        "model": "model-2",
        "effort": "high",
        "meter": "pool-2",
        "fallbackMode": "drain",
    }
    settings = {
        "enabled": True,
        "workTypes": [
            {"id": "work", "label": "Work", "ifFull": "ask"},
            {"id": "single-pool-ask", "label": "Single", "ifFull": "ask"},
            {"id": "drain-ask", "label": "Drain", "ifFull": "ask"},
            {"id": "drain-chain", "label": "Drain Chain", "ifFull": "ask"},
        ],
        "presets": [
            {"id": "p0", "name": "Choice 0", "links": [link0]},
            {"id": "p1", "name": "Choice 1", "links": [link1]},
            {"id": "pdrain", "name": "Drain Chain", "links": [link0, link1]},
            {"id": "pchain", "name": "Drain 3", "links": [link0, link1, link2]},
        ],
        "hosts": {
            HOST: {
                "work": [
                    [{"preset": "p0", "links": [link0]}],
                    [{"preset": "p1", "links": [link1]}],
                ],
                "single-pool-ask": [[{"preset": "p0", "links": [link0]}]],
                "drain-ask": [[{"preset": "pdrain", "links": [link0, link1]}]],
                "drain-chain": [[{"preset": "pchain", "links": [link0, link1, link2]}]],
            }
        },
        "limits": {},
    }
    env.prefs.replace_session_choice(owner, settings, env.prefs.session_choice(owner)["revision"])
    state = state_for(env.app)

    # 1. First admitted exclude starts one 600s cooldown.
    first = await create(env, exclude=["pool-0"])
    assert first.status_code == 201, first.text
    assert first.json()["session_choice"]["pool"] == "pool-1"
    assert state.cooldowns[(owner, "pool-0")] == t0 + POOL_COOLDOWN_SECONDS

    # 2. Repeat exclude before expiry must not renew the cooldown.
    clock[0] = t0 + 575
    second = await create(env, exclude=["pool-0"])
    assert second.status_code == 201, second.text
    assert second.json()["session_choice"]["pool"] == "pool-1"
    assert state.cooldowns[(owner, "pool-0")] == t0 + POOL_COOLDOWN_SECONDS

    # 3. Required model with empty exclude sees cooldown before expiry and succeeds at expiry.
    clock[0] = t0 + 580
    blocked = await create(env, model_override="model-0", work_type="work", require_work_type=True)
    assert blocked.status_code == 409, blocked.text
    blocked_skip = blocked.json()["detail"]["skipped"][0]
    assert blocked_skip["why"] == "cooldown"
    assert blocked_skip["until"] == t0 + POOL_COOLDOWN_SECONDS

    clock[0] = t0 + POOL_COOLDOWN_SECONDS + 1
    recovered = await create(
        env, model_override="model-0", work_type="work", require_work_type=True
    )
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()["session_choice"]["pool"] == "pool-0"
    recovered_id = recovered.json()["id"]

    # 4. Refused 409 ask leaves cooldowns empty and preserves active drain locks.
    state.exhausted[(owner, "pool-0")] = clock[0] + 60
    draining = await create(env, work_type="drain-ask", require_work_type=True)
    assert draining.status_code == 201, draining.text
    assert draining.json()["session_choice"]["pool"] == "pool-1"
    locks_before = env.prefs.session_choice_snapshot(owner).locks
    assert locks_before
    state.exhausted.clear()

    refused_single = await create(
        env, work_type="single-pool-ask", exclude=["pool-0"], require_work_type=True
    )
    assert refused_single.status_code == 409, refused_single.text
    refused_drain = await create(
        env, work_type="drain-ask", exclude=["pool-0", "pool-1"], require_work_type=True
    )
    assert refused_drain.status_code == 409, refused_drain.text
    assert state.cooldowns == {}
    assert state.non_router_cooldowns == {}
    assert env.prefs.session_choice_snapshot(owner).locks == locks_before

    # Existing cooldown on the locked fallback must not be dropped by a refused ask.
    cooled_until = clock[0] + 300
    state.cooldowns[(owner, "pool-1")] = cooled_until
    refused_cooled = await create(
        env, work_type="drain-ask", exclude=["pool-0"], require_work_type=True
    )
    assert refused_cooled.status_code == 409, refused_cooled.text
    assert state.cooldowns == {(owner, "pool-1"): cooled_until}
    assert state.non_router_cooldowns == {}
    assert env.prefs.session_choice_snapshot(owner).locks == locks_before
    state.cooldowns.clear()

    # Refused ask with no exclusions still clears stale locks and surfaces 503 on close failure.
    from omnigent.server import session_choice_runtime as scr

    state.exhausted[(owner, "pool-0")] = clock[0] + 60
    state.exhausted[(owner, "pool-1")] = clock[0] + 60

    async def fail_close(*_args, **_kwargs):
        return False

    with monkeypatch.context() as patch:
        patch.setattr(scr, "_close_drain_locks", fail_close)
        close_failed = await create(env, work_type="drain-ask", require_work_type=True)
    assert close_failed.status_code == 503, close_failed.text
    assert env.prefs.session_choice_snapshot(owner).locks == locks_before

    refused_no_exclude = await create(env, work_type="drain-ask", require_work_type=True)
    assert refused_no_exclude.status_code == 409, refused_no_exclude.text
    assert env.prefs.session_choice_snapshot(owner).locks == {}

    state.exhausted.pop((owner, "pool-1"), None)
    re_draining = await create(env, work_type="drain-ask", require_work_type=True)
    assert re_draining.status_code == 201, re_draining.text
    assert re_draining.json()["session_choice"]["pool"] == "pool-1"
    locks_before = env.prefs.session_choice_snapshot(owner).locks
    assert locks_before
    state.exhausted.clear()

    # 5. Failed create after selection rolls back exclude cooldowns and keeps DrainLocks.
    conflict_calls = 0

    def conflict(*args, **kwargs):
        nonlocal conflict_calls
        conflict_calls += 1
        raise NameAlreadyExistsError("session title already exists")

    with monkeypatch.context() as patch:
        patch.setattr(env.store, "create_conversation", conflict)
        failed_create = await create(
            env, work_type="drain-ask", exclude=["pool-1"], require_work_type=True
        )
    assert failed_create.status_code == 409, failed_create.text
    assert conflict_calls == 1
    assert state.cooldowns == {}
    assert state.non_router_cooldowns == {}
    assert env.prefs.session_choice_snapshot(owner).locks == locks_before

    # Successful admission clears the deferred drop and keeps the new exclude cooldown.
    admitted_drop = await create(
        env, work_type="drain-ask", exclude=["pool-1"], require_work_type=True
    )
    assert admitted_drop.status_code == 201, admitted_drop.text
    assert admitted_drop.json()["session_choice"]["pool"] == "pool-0"
    assert state.cooldowns[(owner, "pool-1")] == clock[0] + POOL_COOLDOWN_SECONDS
    assert env.prefs.session_choice_snapshot(owner).locks == {}
    state.cooldowns.clear()
    state.non_router_cooldowns.clear()

    # Same-key drop-then-admit keeps the old lock on failure and persists the new lock on success.
    state.exhausted[(owner, "pool-0")] = clock[0] + 60
    chain_first = await create(env, work_type="drain-chain", require_work_type=True)
    assert chain_first.status_code == 201, chain_first.text
    assert chain_first.json()["session_choice"]["pool"] == "pool-1"
    chain_locks = env.prefs.session_choice_snapshot(owner).locks
    assert len(chain_locks) == 1
    chain_key = next(iter(chain_locks))
    assert chain_locks[chain_key].pool == "pool-1"

    with monkeypatch.context() as patch:
        patch.setattr(env.store, "create_conversation", conflict)
        chain_failed = await create(
            env, work_type="drain-chain", exclude=["pool-1"], require_work_type=True
        )
    assert chain_failed.status_code == 409, chain_failed.text
    assert state.cooldowns == {}
    assert state.non_router_cooldowns == {}
    assert env.prefs.session_choice_snapshot(owner).locks == chain_locks

    chain_next = await create(
        env, work_type="drain-chain", exclude=["pool-1"], require_work_type=True
    )
    assert chain_next.status_code == 201, chain_next.text
    assert chain_next.json()["session_choice"]["pool"] == "pool-2"
    assert "Started draining model-2" in chain_next.json()["session_choice"]["reason"]
    updated_locks = env.prefs.session_choice_snapshot(owner).locks
    assert list(updated_locks) == [chain_key]
    assert updated_locks[chain_key].pool == "pool-2"
    state.exhausted.clear()
    state.cooldowns.clear()
    state.non_router_cooldowns.clear()

    # 6. Confirmed provider capacity failure still sets, deduplicates, and renews cooldown.
    events_url = f"/v1/sessions/{recovered_id}/events"
    cap_1 = {
        "type": "external_session_status",
        "data": {"status": "failed", "output": "server_busy", "response_id": "cap-turn-1"},
    }
    first_fail = await env.client.post(events_url, json=cap_1)
    assert first_fail.status_code == 202, first_fail.text
    first_until = clock[0] + POOL_COOLDOWN_SECONDS
    assert state.cooldowns[(owner, "pool-0")] == first_until

    clock[0] += 50
    replay_fail = await env.client.post(events_url, json=cap_1)
    assert replay_fail.status_code == 202, replay_fail.text
    assert state.cooldowns[(owner, "pool-0")] == first_until

    clock[0] += 50
    cap_2 = {
        "type": "external_session_status",
        "data": {"status": "failed", "output": "server_busy", "response_id": "cap-turn-2"},
    }
    second_fail = await env.client.post(events_url, json=cap_2)
    assert second_fail.status_code == 202, second_fail.text
    assert state.cooldowns[(owner, "pool-0")] == clock[0] + POOL_COOLDOWN_SECONDS
