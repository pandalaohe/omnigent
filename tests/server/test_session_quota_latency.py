"""Session quota reads share inputs for one response and pick up later edits."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference, current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.server import agent_quota as agent_quota_module
from omnigent.server import user_preferences_store
from omnigent.server.session_quota_reads import display_agent, quota_reads, session_quota_reads
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesValidationError,
)
from tests.budgets import budget
from tests.server.integration.test_global_instructions_routes import (
    _headers,
    _make_user,
    auth_app,  # noqa: F401
)

OWNER = "owner@example.test"
HOST = "a" * 32


@pytest.fixture
def quota_session(request, db_uri):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = service.preferences = prefs
    _make_user(db_uri, OWNER, is_admin=False)
    service.host_store.upsert_on_connect(HOST, "Host", OWNER)
    session = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/test")
    service.permissions.grant(OWNER, session.id, 4)
    return app, prefs, f"/v1/sessions/{session.id}/agent-quota"


def _save(prefs, meter):
    prefs.replace_session_choice(
        OWNER,
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {HOST: {"work": [[{"links": [{"agent": "b" * 32, "meter": meter}]}]]}},
            "limitRules": [],
        },
        prefs.session_choice(OWNER)["revision"],
    )


@pytest.mark.asyncio
async def test_quota_reuses_settings_until_the_next_request(quota_session, monkeypatch):
    app, prefs, path = quota_session
    rows = Mock(wraps=user_preferences_store._read_settings_rows)
    monkeypatch.setattr(user_preferences_store, "_read_settings_rows", rows)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for meter in ("initial", "revised"):
            _save(prefs, meter)
            rows.reset_mock()
            response = await client.get(path, headers=_headers(OWNER))
            assert response.status_code == 200
            assert response.json()["session_choice"]["pools"] == [meter]
            assert response.headers["cache-control"] == "private, no-store"
            assert rows.call_count == 1


@pytest.mark.asyncio
async def test_overlapping_quota_requests_keep_their_own_meter(quota_session, monkeypatch):
    app, prefs, path = quota_session
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def issues(owner):
        settings = user_preferences_store.read_collab_settings(prefs, owner)
        meter = settings.session_choice.hosts[HOST]["work"][0][0].links[0].meter
        if meter == "initial":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(budget(20))
        return [{"account": meter}]

    monkeypatch.setattr(app.state.agent_quota_service, "usage_issues", issues)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        _save(prefs, "initial")
        first = asyncio.create_task(client.get(path, headers=_headers(OWNER)))
        try:
            await asyncio.wait_for(entered.wait(), budget(10))
            _save(prefs, "revised")
            second = await asyncio.wait_for(client.get(path, headers=_headers(OWNER)), budget(10))
        finally:
            release.set()
            original = await first
        for response, meter in [(original, "initial"), (second, "revised")]:
            assert response.status_code == 200
            assert response.json()["session_choice"]["pools"] == [meter]
            assert response.json()["usage_issues"] == [{"account": meter}]


@pytest.mark.asyncio
async def test_metadata_does_not_outlive_its_request_or_cross_workspaces():
    first, other, fresh = object(), object(), object()
    store = Mock()
    store.get.side_effect = [OSError("offline"), None, first, other, fresh]
    released = asyncio.Event()

    async def late_read():
        await released.wait()
        return display_agent(store, "same")

    with session_quota_reads():
        with pytest.raises(OSError):
            display_agent(store, "same")
        assert display_agent(store, "same") is None
        assert await asyncio.to_thread(display_agent, store, "same") is first
        assert display_agent(store, "same") is first
        with workspace_scope(42):
            assert display_agent(store, "same") is other
        task = asyncio.create_task(late_read())
    released.set()
    assert await task is fresh
    assert quota_reads() is None


@pytest.mark.asyncio
async def test_cancelled_scope_releases_inherited_reads():
    entered, release = asyncio.Event(), asyncio.Event()
    children = []

    async def child():
        await release.wait()
        return quota_reads()

    async def request():
        with session_quota_reads():
            children.append(asyncio.create_task(child()))
            entered.set()
            await release.wait()

    current = asyncio.create_task(request())
    await asyncio.wait_for(entered.wait(), budget(10))
    current.cancel()
    with pytest.raises(asyncio.CancelledError):
        await current
    release.set()
    assert await children[0] is None


def test_strict_standing_bypasses_cached_collab_settings_inside_quota_scope(db_uri):
    prefs = SqlAlchemyUserPreferencesStore(db_uri)
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id=OWNER,
                key="settings.session_collab",
                value=json.dumps({"standingPassDefault": ["install"]}),
            )
        )
        session.commit()

    with session_quota_reads():
        warmed = user_preferences_store.read_collab_settings(prefs, OWNER)
        assert warmed.standing_approval_default == ["install"]
        reads = quota_reads()
        assert reads is not None
        assert (id(prefs), OWNER) in reads.preferences
        assert (id(prefs), OWNER) in reads.settings

        # Mutate the backing row after warming both in-scope caches.
        with Session(engine) as session:
            row = session.get(
                SqlPreference, (current_workspace_id(), OWNER, "settings.session_collab")
            )
            assert row is not None
            row.value = json.dumps(
                {
                    "standingPassDefault": "invalid",
                    "quotaPeriodRules": "invalid",
                }
            )
            session.commit()

        # Non-strict still reads the in-scope cached value, proving cache was warm.
        cached = user_preferences_store.read_collab_settings(prefs, OWNER)
        assert cached.standing_approval_default == ["install"]
        with pytest.raises(
            UserPreferencesValidationError, match="Invalid standing approval defaults"
        ):
            user_preferences_store.read_collab_settings(prefs, OWNER, strict_standing=True)
        with pytest.raises(
            UserPreferencesValidationError, match="quotaPeriodRules must be a list"
        ):
            user_preferences_store.read_collab_settings(prefs, OWNER, strict=True)
        with pytest.raises(
            UserPreferencesValidationError, match="quotaPeriodRules must be a list"
        ):
            user_preferences_store.read_authoritative_collab_policy(prefs, OWNER)


def test_resolve_quota_snapshot_preserves_sampled_at_inside_quota_scope(
    quota_session, monkeypatch
):
    app, _prefs, _path = quota_session
    service = app.state.agent_quota_service
    ws = current_workspace_id()
    raw_record = {
        "account_id": "acct-1",
        "schema_version": 1,
        "host_id": HOST,
        "product": "codex",
        "nested": {"k": "v"},
    }
    with service._lock:
        service._accounts[(ws, OWNER, "acct-1")] = raw_record

    ticks = iter([1001.25, 1002.5, 1003.75])
    # Replace the module binding so SQLAlchemy pool checkouts do not consume ticks.
    monkeypatch.setattr(agent_quota_module, "time", SimpleNamespace(time=lambda: next(ticks)))

    with session_quota_reads():
        snap_one = service._resolve_quota_snapshot(OWNER, host_id=HOST, now=1000.0)
        # In-place mutation mirrors the v1 CloudEvent writer updating source under lock.
        with service._lock:
            service._accounts[(ws, OWNER, "acct-1")]["source"] = "krill"
        snap_two = service._resolve_quota_snapshot(OWNER, host_id=HOST, now=1000.0)
        snap_fresh = service._resolve_quota_snapshot(
            OWNER, host_id=HOST, now=1000.0, refresh_accounts=True
        )

    assert snap_one.sampled_at == 1001.25
    assert snap_two.sampled_at == 1002.5
    assert snap_fresh.sampled_at == 1003.75
    assert snap_one.raw_accounts["acct-1"].get("source") is None
    assert snap_two.raw_accounts["acct-1"]["source"] == "krill"
    assert snap_fresh.raw_accounts["acct-1"]["source"] == "krill"
    assert snap_one.raw_accounts["acct-1"] is not raw_record
    assert snap_two.raw_accounts["acct-1"] is not snap_one.raw_accounts["acct-1"]
    assert snap_fresh.raw_accounts["acct-1"] is not snap_two.raw_accounts["acct-1"]
