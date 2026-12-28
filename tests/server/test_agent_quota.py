"""Quota reports stay owner/host/tenant scoped and use current deciding periods."""

import time
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.server.agent_quota import AgentQuotaService, QuotaContext, UsageAccountLimitError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.routes.agent_quota import create_agent_quota_router
from omnigent.server.session_choice import Reserve, TileLimits, tile_line
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore
from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
from omnigent.usage.contract import UsageReport, UsageReportV2
from tests.server.integration.test_global_instructions_routes import (
    _headers,
    _make_user,
    auth_app,  # noqa: F401
)

NOW = 2_000_000
OWNER = "owner@example.test"
HOST = "a" * 32


def snapshot(now=NOW, used=85, period="5h"):
    return {
        "captured_at": now,
        "windows": [
            {"label": period, "used_percent": used, "duration_mins": 300, "resets_at": now + 10800}
        ],
    }


def usage_report(*, account_product=None, windows=None, **changes):
    payload = {
        "schema_version": 1,
        "observed_at": NOW,
        "status": "available",
        "windows": windows
        or [
            {
                "id": "weekly",
                "kind": "weekly",
                "percent_used": 40,
                "window_minutes": 10_080,
                "resets_at": NOW + 4 * 86400,
            }
        ],
        **changes,
    }
    if account_product is not None:
        payload["product"] = account_product
    return UsageReport.model_validate(payload)


def service_with_store(db_uri, store=None):
    return AgentQuotaService(
        SqlAlchemyConversationStore(db_uri),
        None,
        SqlAlchemyUserPreferencesStore(db_uri),
        None,
        HostStore(db_uri),
        store if store is not None else UsageSnapshotStore(db_uri),
    )


@pytest.mark.parametrize("usage_enabled", [True, False])
def test_pool_readings_use_tile_not_latest_product_projection(db_uri, usage_enabled):
    service = service_with_store(db_uri)
    service.usage_enabled = usage_enabled
    service.report_account(OWNER, "a", usage_report(account_product="codex"), now=NOW)
    service.report_account(
        OWNER,
        "b",
        usage_report(
            account_product="codex",
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 100,
                    "window_minutes": 10080,
                    "resets_at": NOW + 86400,
                }
            ],
        ),
        now=NOW,
    )
    readings = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW)
    assert readings["a"].windows[0].remaining_pct == 60
    assert readings["b"].windows[0].remaining_pct == 0
    assert readings["a"].windows[0].resets_at == NOW + 4 * 86400
    assert (
        service.pool_readings(QuotaContext("other", HOST), now=NOW).keys().isdisjoint({"a", "b"})
    )
    assert service.pool_readings(QuotaContext(OWNER, HOST), now=NOW + 3601)["a"].freshness == "old"


def test_pool_readings_skip_the_board_activity_scan(service, db_uri, monkeypatch):
    from omnigent.stores.usage_hours_store import UsageHoursStore

    service.usage_enabled = True
    service.hours_store = UsageHoursStore(db_uri)
    service.report(OWNER, HOST, "claude", snapshot(), now=NOW)
    history_reads = []
    read_chunks = service.hours_store.read_chunks

    def track_history_read(owner, start, until, **options):
        history_reads.append((start, until))
        return read_chunks(owner, start, until, **options)

    monkeypatch.setattr(service.hours_store, "read_chunks", track_history_read)
    reading = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW)["claude"]
    assert reading.windows[0].remaining_pct == 15
    assert reading.windows[0].resets_at == NOW + 10800
    assert history_reads == []

    service.overview(OWNER, now=NOW)
    assert history_reads


@pytest.mark.parametrize("report_host", [None, HOST])
@pytest.mark.parametrize("read_host", [None, HOST])
def test_pool_readings_with_board_disabled_use_reported_products(service, report_host, read_host):
    service.usage_enabled = False
    service.report(OWNER, report_host, "claude", snapshot(), now=NOW)
    readings = service.pool_readings(QuotaContext(OWNER, read_host), now=NOW)
    assert "claude" in readings
    assert readings["claude"].windows[0].remaining_pct == 15
    assert (
        service.pool_readings(QuotaContext("other", read_host), now=NOW)["claude"].freshness
        == "none"
    )


def test_discovery_lists_pools_for_exclusion_without_duplicate_or_extra_prompt(service):
    conv = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    owner = service.context(conv).owner_id
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {"id": "code", "name": "Code", "links": [{"agent": "codex-native", "meter": "plan"}]}
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": "codex-native", "meter": "plan"},
                                {"agent": "pi", "model": "kimi"},
                            ]
                        }
                    ]
                ]
            }
        },
    }
    service.preferences.replace_session_choice(
        owner, settings, service.preferences.session_choice(owner)["revision"]
    )
    assert service.payload(conv)["session_choice"] == {
        "enabled": True,
        "work_types": ["work"],
        "pools": ["plan", "pi:kimi"],
    }


@pytest.mark.parametrize("registered", [False, True])
def test_discovery_repeated_choice_links_bound_agent_database_reads(
    service, db_uri, tmp_path, registered
):
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from tests._helpers.session import bundle_files

    conv = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    owner = service.context(conv).owner_id
    agents = SqlAlchemyAgentStore(db_uri)
    service.agent_store = agents
    # Missing agents must also be resolved once, even across many host rows.
    agent_id = "b" * 32
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    cache = AgentCache(artifacts, tmp_path / "cache")
    service.agent_cache = cache
    if registered:
        artifacts.put(
            "bundle",
            bundle_files(
                {
                    "config.yaml": (
                        b"spec_version: 1\nname: test-agent\nexecutor:\n"
                        b"  type: omnigent\n  config:\n    harness: codex\n"
                    )
                }
            ),
        )
        agents.create(agent_id, "test-agent", "bundle")
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "hosts": {
            f"host-{index}": {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": agent_id, "meter": "plan", "model": "m"},
                                {"agent": agent_id, "model": "other"},
                            ]
                        }
                    ]
                ]
            }
            for index in range(40)
        },
    }
    service.preferences.replace_session_choice(
        owner, settings, service.preferences.session_choice(owner)["revision"]
    )
    agent_reads = []

    def record_read(conn, cursor, statement, parameters, context, executemany):
        if "FROM agents" in statement:
            agent_reads.append(statement)

    event.listen(agents._engine, "before_cursor_execute", record_read)
    try:
        payload = service.payload(conv, requester_id=owner, agent_store=agents, agent_cache=cache)
    finally:
        event.remove(agents._engine, "before_cursor_execute", record_read)
    assert payload["session_choice"]["pools"] == [
        "plan",
        f"{'codex' if registered else agent_id}:other",
    ]
    assert payload["agents"]["antigravity"]["reason"] == "no_report"
    assert 1 <= len(agent_reads) <= 2, f"repeated links caused {len(agent_reads)} agent reads"


@pytest.mark.parametrize("default_model", [None, "test-default"])
def test_activity_meters_reuse_default_model_and_refresh_next_call(
    service, db_uri, tmp_path, default_model
):
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from tests._helpers.session import bundle_files

    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    service.agent_store = agents
    service.agent_cache = AgentCache(artifacts, tmp_path / "cache")
    agent_id = "c" * 32

    def bundle(model):
        config = (
            "spec_version: 1\nname: test-agent\nexecutor:\n"
            "  type: omnigent\n  config:\n    harness: codex\n"
        )
        if model is not None:
            config += f"llm:\n  model: {model}\n"
        return bundle_files({"config.yaml": config.encode()})

    artifacts.put("original", bundle(default_model))
    agents.create(agent_id, "test-agent", "original")
    settings = {
        "workTypes": [{"id": "work", "label": "Work"}],
        "hosts": {
            f"host-{index}": {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": agent_id, "meter": "plan-a"},
                                {"agent": agent_id, "meter": "plan-b"},
                                {"agent": agent_id, "model": "explicit", "meter": "plan-c"},
                            ]
                        }
                    ]
                ]
            }
            for index in range(40)
        },
    }
    service.preferences.replace_session_choice(
        OWNER, settings, service.preferences.session_choice(OWNER)["revision"]
    )
    agent_reads = []

    def record_read(conn, cursor, statement, parameters, context, executemany):
        if "FROM agents" in statement:
            agent_reads.append(statement)

    event.listen(agents._engine, "before_cursor_execute", record_read)
    try:
        assert service._activity_meters(OWNER) == {
            ("codex", default_model or ""): {"plan-a", "plan-b"},
            ("codex", "explicit"): {"plan-c"},
        }
        assert len(agent_reads) <= 2, f"default model caused {len(agent_reads)} agent reads"
        artifacts.put("updated", bundle("test-updated"))
        agents.update(agent_id, "updated")
        agent_reads.clear()
        assert service._activity_meters(OWNER) == {
            ("codex", "test-updated"): {"plan-a", "plan-b"},
            ("codex", "explicit"): {"plan-c"},
        }
        assert len(agent_reads) <= 2, f"updated model caused {len(agent_reads)} agent reads"
    finally:
        event.remove(agents._engine, "before_cursor_execute", record_read)


@pytest.fixture
def service(db_uri):
    return AgentQuotaService(
        SqlAlchemyConversationStore(db_uri),
        None,
        SqlAlchemyUserPreferencesStore(db_uri),
        None,
        HostStore(db_uri),
    )


def test_reported_accounts_share_host_lookup_only_within_one_overview(service, monkeypatch):
    for account_id in ("first", "second", "third"):
        service.report_account(
            OWNER, account_id, usage_report(account_product="codex", host_id=HOST), now=NOW
        )

    hosts = service.host_store
    reads = []
    get_host = hosts.get_host

    def read(host_id):
        reads.append(host_id)
        return get_host(host_id)

    monkeypatch.setattr(hosts, "get_host", read)
    for name in ("original", "renamed"):
        hosts.upsert_on_connect(HOST, name, OWNER)
        reads.clear()
        view = service.overview(OWNER, now=NOW, include_marks=False, record_evidence=False)
        assert [account(view, k).hosts[0].name for k in ("first", "second", "third")] == [name] * 3
        assert reads == [HOST]

    def transient(host_id):
        if not reads:
            reads.append(host_id)
            raise OSError("temporary read failure")
        return read(host_id)

    reads.clear()
    monkeypatch.setattr(hosts, "get_host", transient)
    view = service.overview(OWNER, now=NOW, include_marks=False, record_evidence=False)
    assert account(view, "first").hosts[0].name == HOST
    assert account(view, "second").hosts[0].name == "renamed"
    assert account(view, "third").hosts[0].name == "renamed"
    assert reads == [HOST, HOST]


def test_newest_fresh_host_or_owner_report_and_recovery(service):
    context = QuotaContext(OWNER, HOST)
    service.report(OWNER, HOST, "opencode", snapshot(used=100), now=NOW)
    service.report(OWNER, None, "opencode", snapshot(NOW + 1), now=NOW)
    assert service.quotas(context, now=NOW)[1]["opencode"].state == "tight"
    assert not service.report(OWNER, HOST, "opencode", snapshot(NOW + 301), now=NOW)
    assert service.report(OWNER, HOST, "opencode", snapshot(NOW + 2, used=0), now=NOW)
    assert service.quotas(context, now=NOW)[1]["opencode"].state == "ok"
    assert service.quotas(QuotaContext("someone-else", HOST), now=NOW)[1] == {}
    assert service.quotas(context, now=NOW + 3603)[1]["opencode"].state == "unknown"
    service.report("another-owner", None, "claude", snapshot(NOW + 3604), now=NOW + 3604)
    assert service.quotas(context, now=NOW + 3604)[1]["opencode"].state == "unknown"


@pytest.mark.parametrize("product", ["opencode", "claude"])
def test_external_period_ids_are_preserved(service, product):
    report = {**snapshot(used=100, period="w"), "pinned_period": "w"}
    service.report(OWNER, None, product, report, now=NOW)
    quota = service.quotas(QuotaContext(OWNER, HOST), now=NOW)[1][product]
    assert quota.state == "exhausted"
    assert quota.deciding_window == "w"


def test_native_source_uses_authenticated_tunnel_owner(service):
    service.permissions = SqlAlchemyPermissionStore(service.conversations.storage_location)
    native = {
        "captured_at": NOW,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 100,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 100,
                    }
                ],
            }
        ],
    }
    service.host_registry = SimpleNamespace(
        get=lambda _: SimpleNamespace(owner=OWNER, hello=SimpleNamespace(codex_rate_limits=native))
    )
    assert service.quotas(QuotaContext(OWNER, HOST), now=NOW)[1]["codex"].state == "exhausted"
    assert service.quotas(QuotaContext("another-owner", HOST), now=NOW)[1] == {}


def test_cache_does_not_cross_workspaces(service):
    service.report(OWNER, None, "opencode", snapshot(), now=NOW)
    with workspace_scope(42):
        assert service.quotas(QuotaContext(OWNER, HOST), now=NOW)[1] == {}


@pytest.mark.parametrize(
    ("report_kind", "reason"),
    [
        ("missing", "no_report"),
        ("fresh", None),
        ("stale", "stale_report"),
        ("empty", "empty_report"),
    ],
)
def test_external_quota_payload_explains_unknown_reports(
    service, monkeypatch, report_kind, reason
):
    now = time.time()
    conv = service.conversations.create_conversation(harness_override="antigravity-native")
    context = service.context(conv)
    if report_kind != "missing":
        report = snapshot(now)
        assert service.report(context.owner_id, None, "antigravity", report, now=now)
        if report_kind == "empty":
            # An explicit retraction replaces the previously usable report.
            assert service.report(
                context.owner_id,
                None,
                "antigravity",
                {"captured_at": now + 1, "windows": []},
                now=now,
            )
        elif report_kind == "stale":
            monkeypatch.setattr(time, "time", lambda: now + 3601)
    quota = service.payload(conv)["agents"]["antigravity"]
    assert quota["state"] == ("tight" if report_kind == "fresh" else "unknown")
    assert quota["reason"] == reason
    if report_kind != "fresh":
        assert quota["pace_pct"] is None
        assert quota["deciding_window"] is None
        assert not quota["windows"]
    if report_kind == "missing":
        assert service.context_line(context) == ""


@pytest.mark.parametrize("foreign_scope", ["owner", "host", "workspace"])
def test_missing_report_projection_does_not_expose_other_scopes(service, foreign_scope):
    now = time.time()
    conv = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    context = service.context(conv)
    owner = "another-owner" if foreign_scope == "owner" else context.owner_id
    host = "another-host" if foreign_scope == "host" else None
    with workspace_scope(42 if foreign_scope == "workspace" else 0):
        assert service.report(owner, host, "antigravity", snapshot(now, used=100), now=now)
    quota = service.payload(conv)["agents"]["antigravity"]
    assert quota["state"] == "unknown"
    assert quota["reason"] == "no_report"
    assert not quota["windows"]


def test_pinned_and_user_selected_period_keep_other_evidence(service):
    report = snapshot()
    report["windows"].append(
        {
            "label": "month",
            "used_percent": 0,
            "duration_mins": 43200,
            "resets_at": NOW + 30 * 86400,
        }
    )
    report["pinned_period"] = "month"
    service.report(OWNER, None, "opencode", report, now=NOW)
    context = QuotaContext(OWNER, HOST)
    assert service.quotas(context, now=NOW)[1]["opencode"].deciding_window == "month"
    service.preferences.patch_namespace(
        OWNER, "session_collab", {"quotaPeriods": {"opencode": "5h"}}
    )
    quota = service.quotas(context, now=NOW)[1]["opencode"]
    assert quota.state == "tight"
    assert quota.deciding_window == "5h"
    assert len(quota.windows) == 2


def test_product_exception_then_default_then_pinned_then_tightest(service):
    report = snapshot(used=85)
    report["windows"].append(
        {
            "label": "month",
            "used_percent": 0,
            "duration_mins": 43200,
            "resets_at": NOW + 30 * 86400,
        }
    )
    report["pinned_period"] = "month"
    context = QuotaContext(OWNER, HOST)
    for product in ("codex", "claude", "opencode"):
        assert service.report(OWNER, None, product, report, now=NOW)
    service.preferences.patch_namespace(
        OWNER,
        "session_collab",
        {"quotaPeriodDefault": "5h", "quotaPeriods": {"codex": "month"}},
    )
    quotas = service.quotas(context, now=NOW)[1]
    assert quotas["codex"].deciding_window == "month"
    assert quotas["claude"].deciding_window == "5h"

    service.preferences.patch_namespace(
        OWNER, "session_collab", {"quotaPeriodDefault": None, "quotaPeriods": {}}
    )
    assert service.quotas(context, now=NOW)[1]["opencode"].deciding_window == "month"
    unpinned = {key: value for key, value in report.items() if key != "pinned_period"}
    assert service.report(OWNER, None, "opencode", {**unpinned, "captured_at": NOW + 1}, now=NOW)
    assert service.quotas(context, now=NOW)[1]["opencode"].deciding_window == "5h"


def test_agent_model_period_overrides_agent_without_affecting_other_products(service):
    report = snapshot(used=85)
    report["windows"].append(
        {
            "label": "month",
            "used_percent": 0,
            "duration_mins": 43200,
            "resets_at": NOW + 30 * 86400,
        }
    )
    for product in ("claude", "codex"):
        service.report(OWNER, None, product, report, now=NOW)
    service.preferences.patch_namespace(
        OWNER,
        "session_collab",
        {
            "quotaPeriods": {"codex": "5h"},
            "quotaPeriodRules": [
                {"agent": "agent-a", "period": "month"},
                {"agent": "agent-a", "model": "model-x", "period": "5h"},
            ],
        },
    )
    from omnigent.server.user_preferences_store import read_collab_settings

    settings = read_collab_settings(service.preferences, OWNER)
    assert settings.quota_period("codex", "agent-a", "model-x") == "5h"
    assert settings.quota_period("codex", "agent-a", "model-y") == "month"
    assert settings.quota_period("codex", "agent-b", "model-x") == "5h"
    quotas = service.quotas(QuotaContext(OWNER, HOST, "agent-a", "model-y", "codex"), now=NOW)[1]
    assert quotas["codex"].deciding_window == "month"
    assert quotas["claude"].deciding_window == "5h"


def test_claude_capture_uses_ancestor_owner_and_inherited_host(service, db_uri):
    _make_user(db_uri, OWNER, is_admin=False)
    root = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    child = service.conversations.create_conversation(parent_conversation_id=root.id)
    service.permissions = SqlAlchemyPermissionStore(db_uri)
    service.permissions.grant(OWNER, root.id, 4)
    context = service.context(child)
    assert context == QuotaContext(OWNER, HOST)
    report = snapshot(int(time.time()))
    service.report_claude(child, {**report, "provider": "Claude"})
    assert service.quotas(context)[1]["claude"].state == "tight"
    newborn = service.conversations.create_conversation()
    assert service.context(newborn, OWNER).owner_id == OWNER


def test_native_codex_competes_with_external_report(service):
    service.host_store.upsert_on_connect(HOST, "Host", OWNER)
    native = {
        "captured_at": NOW,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 100,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 100,
                    }
                ],
            }
        ],
    }
    service.host_registry = SimpleNamespace(
        get=lambda _: SimpleNamespace(hello=SimpleNamespace(codex_rate_limits=native))
    )
    context = QuotaContext(OWNER, HOST)
    assert service.quotas(context, now=NOW)[1]["codex"].state == "exhausted"
    service.report(OWNER, None, "codex", snapshot(NOW + 1, used=0), now=NOW)
    assert service.quotas(context, now=NOW)[1]["codex"].state == "ok"


def test_pi_limits_stay_separate_from_claude_and_codex(service):
    conv = service.conversations.create_conversation(harness_override="pi")
    report = {**snapshot(int(time.time()), used=100), "provider": "Anthropic API"}
    service.report_pi(conv, report)
    quotas = service.quotas(service.context(conv))[1]
    assert set(quotas) == {"pi"}
    assert quotas["pi"].state == "exhausted"


@pytest.mark.asyncio
async def test_report_and_session_read_auth_and_bounds(request, db_uri):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    _make_user(db_uri, OWNER, is_admin=False)
    other = "other@example.test"
    _make_user(db_uri, other, is_admin=False)
    service.host_store.upsert_on_connect(HOST, "Host", OWNER)
    root = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    service.permissions.grant(OWNER, root.id, 4)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/agent-quota/opencode"
        missing = await client.get(f"/v1/sessions/{root.id}/agent-quota", headers=_headers(OWNER))
        assert missing.status_code == 200
        assert missing.json()["agents"]["antigravity"] == {
            "state": "unknown",
            "reason": "no_report",
            "pace_pct": None,
            "deciding_window": None,
            "windows": [],
        }
        report = {**snapshot(int(time.time())), "host_id": HOST}
        assert (await client.put(path, json=report)).status_code == 401
        assert (await client.put(path, json=report, headers=_headers(other))).status_code == 404
        assert (await client.put(path, json=report, headers=_headers(OWNER))).status_code == 204
        result = await client.get(f"/v1/sessions/{root.id}/agent-quota", headers=_headers(OWNER))
        assert result.status_code == 200
        quota = result.json()["agents"]["opencode"]
        assert quota["state"] == "tight"
        assert quota["windows"][0]["remaining_pct"] == 15
        assert (
            await client.get(f"/v1/sessions/{root.id}/agent-quota", headers=_headers(other))
        ).status_code == 404
        for bad in (
            {"captured_at": time.time() + 301},
            {"windows": report["windows"] * 17},
            {"captured_at": True},
            {"pinned_period": "missing"},
        ):
            response = await client.put(path, json={**report, **bad}, headers=_headers(OWNER))
            assert response.status_code == 422, response.text
        assert (
            await client.put(
                "/v1/me/agent-quota/unknown-product", json=report, headers=_headers(OWNER)
            )
        ).status_code == 422


def account(overview, account_id):
    return next(item for item in overview.accounts if item.id == account_id)


@pytest.mark.parametrize(
    "reading",
    [
        {"windows": [{"id": "weekly", "percent_used": 5}]},
        {"balances": [{"id": "credits", "remaining": 5, "unit": "USD"}]},
    ],
    ids=["windows", "balances"],
)
def test_older_report_keeps_accepted_host_and_freshness(service, reading):
    for stamp, host in ((NOW, HOST), (NOW - 600, "b" * 32)):
        service.report_account(
            OWNER,
            "reported-pool",
            UsageReportV2(
                schema_version=2,
                observed_at=stamp,
                host_id=host,
                fresh_until=stamp + 60,
                **reading,
            ),
            now=NOW,
        )
    hosts = account(service.overview(OWNER, now=NOW), "reported-pool").hosts
    assert [(host.host_id, host.observed_at, host.freshness) for host in hosts] == [
        (HOST, NOW, "fresh")
    ]


def test_attention_uses_short_freshness_window(service):
    from omnigent.usage.attention import usage_attention

    service.report_account(OWNER, "short-lived", usage_report(fresh_until=NOW + 60), now=NOW)
    account_view = account(service.overview(OWNER, now=NOW + 120), "short-lived")
    assert account_view.freshness == "old"
    assert usage_attention([account_view])[0].reasons == ["stale_report"]


def test_reported_models_are_account_display_suggestions(service):
    service.report_account(
        OWNER, "plan", usage_report(models=[{"id": "model-a"}, {"id": "model-b"}]), now=NOW
    )
    tile = account(service.overview(OWNER, now=NOW), "plan")
    assert [model.id for model in tile.models] == ["model-a", "model-b"]
    assert "plan" not in {tile.id for tile in service.overview("other", now=NOW).accounts}


def test_push_value_and_percent_windows_stay_out_of_agents(service):
    report = usage_report(
        windows=[
            {
                "id": "spend",
                "percent_used": 41,
                "used_value": 41,
                "limit_value": 100,
                "unit": "USD",
            }
        ]
    )
    service.report_account(OWNER, "gw", report, now=NOW)

    overview = service.overview(OWNER, now=NOW)
    tile = account(overview, "gw")
    assert tile.windows[0].percent_used == 41
    assert tile.windows[0].used_value == 41
    assert tile.windows[0].limit_value == 100
    assert overview.agents["codex"]["reason"] == "no_report"


@pytest.mark.parametrize(
    ("window", "state", "window_state"),
    [
        # Amount-only card at its limit: empty until the reset whatever its length.
        (
            {"id": "card", "used_value": 50, "limit_value": 50, "resets_at": NOW + 3600},
            "exhausted",
            "exhausted",
        ),
        # Named periods without window_minutes take their nominal length.
        (
            {"id": "7d", "kind": "weekly", "percent_used": 20, "resets_at": NOW + 86400},
            "ok",
            "ok",
        ),
        (
            {
                "id": "month",
                "kind": "monthly",
                "used_value": 10,
                "limit_value": 40,
                "resets_at": NOW + 86400,
            },
            "ok",
            "ok",
        ),
        # A partial window of unknown length still has no pace.
        (
            {"id": "card", "used_value": 10, "limit_value": 40, "resets_at": NOW + 3600},
            "unknown",
            "unknown",
        ),
    ],
)
def test_windows_without_length_or_percent_still_decide_state(
    service, window, state, window_state
):
    service.report_account(OWNER, "gw", usage_report(windows=[window]), now=NOW)

    tile = account(service.overview(OWNER, now=NOW), "gw")
    assert (tile.state, tile.windows[0].state) == (state, window_state)
    assert tile.windows[0].window_minutes is None


def test_linked_account_replaces_native_tile_and_projects_to_routing(service):
    service.report(OWNER, None, "codex", snapshot(), now=NOW)
    service.report_account(OWNER, "gw", usage_report(account_product="codex"), now=NOW)

    overview = service.overview(OWNER, now=NOW)
    assert "codex" not in {item.id for item in overview.accounts if item.kind == "native"}
    assert account(overview, "gw").product == "codex"
    assert overview.agents["codex"]["state"] == "ok"


def test_v2_pin_only_change_updates_routing_without_refreshing_windows(service):
    service.report_account(
        OWNER,
        "gw",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 60,
                "product": "codex",
                "pinned_window": "short",
                "windows": [
                    {
                        "id": "short",
                        "kind": "session",
                        "percent_used": 85,
                        "window_minutes": 300,
                        "resets_at": NOW + 10800,
                    },
                    {
                        "id": "weekly",
                        "kind": "weekly",
                        "percent_used": 40,
                        "window_minutes": 10080,
                        "resets_at": NOW + 4 * 86400,
                    },
                ],
            }
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "gw",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 30,
                "pinned_window": "weekly",
            }
        ),
        now=NOW + 30,
    )
    overview = service.overview(OWNER, now=NOW + 30)
    assert account(overview, "gw").deciding_window == "weekly"
    assert account(overview, "gw").read_at == NOW
    assert overview.agents["codex"]["deciding_window"] == "weekly"
    assert account(service.overview(OWNER, now=NOW + 61), "gw").freshness == "old"
    assert service.overview(OWNER, now=NOW + 61).agents["codex"]["state"] == "unknown"


def test_successful_read_removes_missing_window_but_keeps_pin_for_its_return(service):
    windows = [
        {
            "id": "five_hour",
            "kind": "session",
            "percent_used": 85,
            "window_minutes": 300,
            "resets_at": NOW + 10800,
        },
        {
            "id": "weekly",
            "kind": "weekly",
            "percent_used": 40,
            "window_minutes": 10_080,
            "resets_at": NOW + 4 * 86400,
        },
    ]
    service.report_account(
        OWNER, "gw", usage_report(windows=windows, pinned_window="five_hour"), now=NOW
    )
    service.report_account(OWNER, "gw", usage_report(windows=windows[1:]), now=NOW + 1)

    tile = account(service.overview(OWNER, now=NOW + 1), "gw")
    assert [window.id for window in tile.windows] == ["weekly"]
    assert tile.state == "unknown"

    service.report_account(OWNER, "gw", usage_report(windows=windows), now=NOW + 2)
    tile = account(service.overview(OWNER, now=NOW + 2), "gw")
    assert {window.id for window in tile.windows} == {"five_hour", "weekly"}
    assert tile.deciding_window == "five_hour"


def test_failed_read_keeps_last_rings_dim_and_withdraws_linked_routing(service):
    service.report_account(OWNER, "codex", usage_report(), now=NOW)
    service.report_account(
        OWNER,
        "codex",
        usage_report(observed_at=NOW + 10, status="unavailable", fresh_until=NOW, windows=[]),
        now=NOW + 10,
    )

    overview = service.overview(OWNER, now=NOW + 10)
    tile = account(overview, "codex")
    assert tile.freshness == "old"
    assert tile.read_at == NOW
    assert tile.windows[0].percent_used == 40
    assert tile.windows[0].pace_pct is None
    assert overview.agents["codex"]["reason"] == "empty_report"


def test_host_linked_account_enters_session_less_overview(service):
    service.report_account(
        OWNER,
        "gw",
        usage_report(account_product="codex", host_id=HOST),
        now=NOW,
    )
    overview = service.overview(OWNER, now=NOW)
    assert overview.agents["codex"]["state"] == "ok"
    assert account(overview, "gw").hosts[0].host_id == HOST


def test_window_ids_drive_pins_and_duplicate_labels_keep_their_own_pace(service):
    windows = [
        {
            "id": "fast",
            "label": "days",
            "percent_used": 40,
            "window_minutes": 10_080,
            "resets_at": NOW + 4 * 86400,
        },
        {
            "id": "slow",
            "label": "days",
            "percent_used": 90,
            "window_minutes": 300,
            "resets_at": NOW + 1000,
        },
    ]
    service.report_account(
        OWNER,
        "gw",
        usage_report(account_product="codex", windows=windows, pinned_window="slow"),
        now=NOW,
    )
    tile = account(service.overview(OWNER, now=NOW), "gw")
    assert tile.deciding_window == "slow"
    assert service.quotas(QuotaContext(OWNER, None), now=NOW)[1]["codex"].deciding_window == "slow"
    views = {window.id: window for window in tile.windows}
    assert views["fast"].pace_pct != views["slow"].pace_pct
    assert views["fast"].label == views["slow"].label == "days"


def test_deleting_one_account_keeps_other_sources_projection(service):
    service.report_account(OWNER, "a", usage_report(account_product="codex"), now=NOW)
    service.report_account(
        OWNER, "b", usage_report(account_product="codex", observed_at=NOW + 1), now=NOW + 1
    )
    service.delete_account(OWNER, "a")
    assert service.quotas(QuotaContext(OWNER, None), now=NOW + 1)[1]["codex"].state == "ok"

    service.report_account(OWNER, "a", usage_report(account_product="codex"), now=NOW + 2)
    service.delete_account(OWNER, "b")
    quota = service.quotas(QuotaContext(OWNER, None), now=NOW + 2)[1]["codex"]
    assert quota.state == "ok"


def test_unavailable_without_identity_withdraws_its_previous_projection(service):
    service.report_account(
        OWNER, "gw", usage_report(account_product="codex", host_id=HOST), now=NOW
    )
    service.report_account(
        OWNER,
        "gw",
        usage_report(observed_at=NOW + 1, status="unavailable", windows=[]),
        now=NOW + 1,
    )
    quota = service.quotas(QuotaContext(OWNER, HOST), now=NOW + 1)[1]["codex"]
    assert quota.state == "unknown"
    assert quota.reason == "empty_report"


def test_linked_account_includes_native_host_readings(service):
    service.report(OWNER, HOST, "claude", snapshot(), now=NOW)
    service.report_account(OWNER, "gw", usage_report(account_product="claude"), now=NOW)
    tile = account(service.overview(OWNER, now=NOW), "gw")
    assert [host.host_id for host in tile.hosts] == [HOST]
    assert tile.hosts[0].windows[0].percent_used == 85


@pytest.mark.parametrize("native_host", [HOST, "b" * 32])
def test_linked_account_uses_the_newest_reading_per_host(service, native_host):
    report = usage_report(account_product="claude", host_id=HOST)
    service.report_account(OWNER, "claude", report, now=NOW)
    later = NOW + 3601
    service.report(OWNER, native_host, "claude", snapshot(later, used=58), now=later)

    tile = account(service.overview(OWNER, now=later), "claude")
    assert tile.windows[0].percent_used == 58
    assert tile.read_at == later
    assert tile.freshness == "fresh"
    hosts = {host.host_id: host for host in tile.hosts}
    assert len(tile.hosts) == len({HOST, native_host})
    assert hosts[native_host].windows[0].percent_used == 58
    assert hosts[native_host].read_at == later
    if native_host != HOST:
        assert hosts[HOST].windows[0].percent_used == 40
        assert hosts[HOST].read_at == NOW

    service.report_account(
        OWNER, "claude", report.model_copy(update={"observed_at": later + 1}), now=later + 1
    )
    tile = account(service.overview(OWNER, now=later + 1), "claude")
    assert tile.windows[0].percent_used == 40
    assert tile.read_at == later + 1
    hosts = {host.host_id: host for host in tile.hosts}
    assert len(tile.hosts) == len({HOST, native_host})
    assert hosts[HOST].windows[0].percent_used == 40
    assert hosts[HOST].read_at == later + 1
    if native_host != HOST:
        assert hosts[native_host].windows[0].percent_used == 58
        assert hosts[native_host].read_at == later


def test_overview_includes_live_native_codex_evidence(service):
    native = {
        "captured_at": NOW,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 25,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 1000,
                    }
                ],
            }
        ],
    }
    conn = SimpleNamespace(owner=OWNER, hello=SimpleNamespace(codex_rate_limits=native))
    service.host_registry = SimpleNamespace(
        online_host_ids=lambda workspace_id: [HOST],
        get=lambda host_id, workspace_id=None: conn,
    )
    service.note_reading(OWNER, HOST, "codex", native, now=NOW)
    overview = service.overview(OWNER, now=NOW)
    assert overview.agents["codex"]["state"] == "ok"
    assert account(overview, "codex").windows[0].percent_used == 25


def test_old_empty_report_also_keeps_display_but_not_routing(service):
    service.report(OWNER, None, "claude", snapshot(), now=NOW)
    service.report(OWNER, None, "claude", {"captured_at": NOW + 1, "windows": []}, now=NOW + 1)

    tile = account(service.overview(OWNER, now=NOW + 1), "claude")
    assert tile.freshness == "old"
    assert tile.windows[0].percent_used == 85
    quota = service.quotas(QuotaContext(OWNER, None), now=NOW + 1)[1]["claude"]
    assert quota.reason == "empty_report"


def test_usage_off_allows_explicit_empty_claude_retraction(service):
    service.usage_enabled = False
    conversation = service.conversations.create_conversation()
    now = time.time()
    good = {**snapshot(now), "provider": "Claude"}
    service.report_claude(conversation, good)
    assert service.quotas(QuotaContext(RESERVED_USER_LOCAL, None))[1]["claude"].state == "tight"

    service.report_claude(
        conversation,
        {"provider": "Claude", "captured_at": now + 1, "windows": []},
    )
    quota = service.quotas(QuotaContext(RESERVED_USER_LOCAL, None), now=now + 1)[1]["claude"]
    assert quota.state == "unknown"
    assert quota.reason == "empty_report"


def test_older_attempt_cannot_replace_or_dim_a_newer_reading(service):
    service.report_account(
        OWNER, "codex", usage_report(observed_at=NOW + 20, pinned_window="weekly"), now=NOW + 20
    )
    service.report_account(
        OWNER,
        "codex",
        usage_report(observed_at=NOW + 10, status="unavailable", windows=[]),
        now=NOW + 21,
    )
    overview = service.overview(OWNER, now=NOW + 21)
    tile = account(overview, "codex")
    assert tile.freshness == "fresh"
    assert tile.read_at == NOW + 20
    assert tile.deciding_window == "weekly"
    assert overview.agents["codex"]["state"] == "ok"


def test_fresh_until_and_past_reset_are_distinct(service):
    service.report_account(OWNER, "codex", usage_report(fresh_until=NOW + 5), now=NOW)
    overview = service.overview(OWNER, now=NOW + 6)
    assert account(overview, "codex").freshness == "old"
    assert overview.agents["codex"]["reason"] == "stale_report"
    assert overview.agents["codex"]["state"] == "unknown"
    assert overview.agents["codex"]["pace_pct"] is None
    assert overview.agents["codex"]["deciding_window"] is None
    assert not overview.agents["codex"]["windows"]

    service.report_account(
        OWNER,
        "gw",
        usage_report(
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 40,
                    "window_minutes": 10_080,
                    "resets_at": NOW - 1,
                }
            ]
        ),
        now=NOW,
    )
    window = account(service.overview(OWNER, now=NOW), "gw").windows[0]
    assert window.past_reset is True
    assert window.percent_used is None
    assert window.remaining_pct is None


@pytest.mark.parametrize("usage_enabled", [True, False])
def test_restart_hydrates_accounts_and_native_readings(db_uri, usage_enabled):
    store = UsageSnapshotStore(db_uri)
    first = service_with_store(db_uri, store)
    first.usage_enabled = usage_enabled
    first.report_account(OWNER, "gw", usage_report(), now=NOW)
    first.report(OWNER, None, "claude", snapshot(), now=NOW)
    native = {
        "captured_at": NOW,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 25,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 1000,
                    }
                ],
            }
        ],
    }
    first.note_reading(OWNER, HOST, "codex", native, now=NOW)
    assert first.flush(now=NOW, force=True) == 3

    second = service_with_store(db_uri, store)
    second.usage_enabled = usage_enabled
    overview = second.overview(OWNER, now=NOW)
    assert account(overview, "gw").read_at == NOW
    assert account(overview, "claude").windows[0].percent_used == 85
    assert account(overview, "codex").hosts[0].host_id == HOST
    assert second.quotas(QuotaContext(OWNER, HOST), now=NOW)[1]["claude"].state == "tight"
    assert "codex" not in second.quotas(QuotaContext(OWNER, HOST), now=NOW)[1]


async def test_quota_lockout_retirement_put_replaces_legacy_block(db_uri):
    app = FastAPI()
    service = service_with_store(db_uri)
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None),
        prefix="/v1",
    )
    now = time.time()
    weekly = {
        "id": "7d",
        "kind": "weekly",
        "percent_used": 14.14455,
        "window_minutes": 10080,
        "resets_at": int(now) + 604800,
    }
    sample = {
        "schema_version": 2,
        "source": "example-agent",
        "observed_at": now - 120,
        "fresh_until": now + 2580,
        "pinned_window": "7d",
        "windows": [weekly],
        "quota_lockout_retirement": {
            "account_id": "example",
            "window_id": "7d",
            "published_at": now - 30,
        },
    }
    exhausted = sample | {
        "schema_version": 1,
        "observed_at": now - 60,
        "windows": [weekly | {"percent_used": 100}],
    }
    del exhausted["quota_lockout_retirement"]
    context = QuotaContext(RESERVED_USER_LOCAL, None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/example"
        assert (await client.put(path, json=exhausted)).status_code == 204
        assert (await client.put(f"{path}-other", json=exhausted)).status_code == 204
        assert service.pool_readings(context, now=now)["example"].state == "exhausted"
        invalid = await client.put(f"{path}-other", json=sample)
        assert invalid.status_code == 422
        assert invalid.json()["detail"].startswith("quota_lockout_retirement_account_mismatch")
        response = await client.put(path, json=sample)
        assert response.status_code == 200
        assert response.json()["older_sections"] == []
        accounts = (await client.get("/v1/me/usage")).json()["accounts"]
        tiles = {tile["id"]: tile for tile in accounts}
        assert tiles["example"]["windows"][0]["percent_used"] == 14.14455
        assert tiles["example"]["read_at"] == now - 120
        assert service.pool_readings(context, now=now)["example"].state != "exhausted"
        assert service.pool_readings(context, now=now)["example"].freshness == "fresh"
        assert service.pool_readings(context, now=now + 2581)["example"].freshness == "old"
        assert tiles["example-other"]["state"] == "exhausted"
        # A legacy producer can replay the same lockout at the fence.
        replay = exhausted | {"observed_at": now - 30}
        assert (await client.put(path, json=replay)).status_code == 204
        reading = service.pool_readings(context, now=now)["example"]
        assert reading.windows[0].percent_used == 14.14455
        assert reading.read_at == now - 120


def test_quota_lockout_retirement_orders_only_the_named_window_across_restart(db_uri):
    service = service_with_store(db_uri)
    week = {"id": "7d", "kind": "weekly", "resets_at": NOW + 3600, "percent_used": 100}
    session = {"id": "5h", "kind": "session", "resets_at": NOW + 1800, "percent_used": 40}

    def write(observed, windows, published=None, fresh_until=NOW + 600):
        body = {
            "schema_version": 2,
            "observed_at": observed,
            "windows": windows,
            "pinned_window": "7d",
            "product": "antigravity",
            "fresh_until": fresh_until,
        }
        if published is not None:
            body["quota_lockout_retirement"] = {
                "account_id": "example",
                "window_id": "7d",
                "published_at": published,
            }
        report = UsageReportV2.model_validate(body)
        return service.report_account(OWNER, "example", report, now=NOW)

    def percentages():
        view = service.pool_readings(QuotaContext(OWNER, None), now=NOW)["example"]
        return {window.id: window.percent_used for window in view.windows}

    measured = week | {"percent_used": 14}
    write(NOW - 60, [week, session])
    # Equal publication cannot replace the stored lockout even at equal observation time.
    write(NOW - 60, [measured], published=NOW - 60)
    assert percentages() == {"7d": 100, "5h": 40}
    write(NOW - 90, [measured, session | {"percent_used": 5}], published=NOW - 30)
    assert percentages() == {"7d": 14, "5h": 40}
    context = QuotaContext(OWNER, None)
    assert service.quotas(context, now=NOW)[1]["antigravity"].state != "exhausted"
    service = service_with_store(db_uri)
    # An equal-fence replay cannot resurrect 7d, but its newer 5h reading still applies.
    write(NOW - 30, [week, session | {"percent_used": 60}])
    assert percentages() == {"7d": 14, "5h": 60}
    write(NOW - 90, [measured], published=NOW - 30)
    assert percentages() == {"7d": 14, "5h": 60}
    write(NOW - 29, [week, session | {"percent_used": 70}])
    assert percentages() == {"7d": 100, "5h": 70}
    write(NOW - 90, [measured], published=NOW - 30)
    assert percentages() == {"7d": 100, "5h": 70}


def _write_retirement_reading(
    service, observed_at, windows, *, published_at=None, fresh_until=NOW + 120, pin="7d"
):
    body = {
        "schema_version": 2,
        "observed_at": observed_at,
        "fresh_until": fresh_until,
        "pinned_window": pin if any(window["id"] == pin for window in windows) else None,
        "product": "antigravity",
        "windows": windows,
    }
    if published_at is not None:
        body["quota_lockout_retirement"] = {
            "account_id": "example",
            "window_id": "7d",
            "published_at": published_at,
        }
    return service.report_account(OWNER, "example", UsageReportV2.model_validate(body), now=NOW)


def _retirement_window(window_id, used, *, minutes=300):
    return {
        "id": window_id,
        "percent_used": used,
        "window_minutes": minutes,
        "resets_at": NOW + minutes * 30,
    }


def test_quota_retirement_replay_preserves_each_windows_expiry(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 40)
    _write_retirement_reading(service, NOW - 60, [week, session])
    _write_retirement_reading(
        service,
        NOW - 90,
        [week | {"percent_used": 14}],
        published_at=NOW - 30,
        fresh_until=NOW + 5,
    )
    _write_retirement_reading(service, NOW - 30, [week, session])
    service = service_with_store(db_uri)
    context = QuotaContext(OWNER, None)
    current = service.pool_readings(context, now=NOW + 6)["example"]
    assert current.read_at == NOW - 90
    assert {window.id: window.state for window in current.windows} == {"7d": "stale", "5h": "ok"}
    assert service.quotas(context, now=NOW + 6)[1]["antigravity"].state == "unknown"
    limit = TileLimits(reserve=Reserve(mode="total", window="7d", pct=5.0))
    line = tile_line(limit, current, None, NOW + 6)
    assert (line.state, line.read_at) == ("unknown", NOW - 90)


def test_quota_retirement_does_not_expire_an_unrelated_exhausted_window(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 100)
    _write_retirement_reading(service, NOW - 60, [week, session], pin="5h")
    _write_retirement_reading(
        service,
        NOW - 90,
        [week | {"percent_used": 14}],
        published_at=NOW - 30,
        fresh_until=NOW + 5,
    )
    context = QuotaContext(OWNER, None)
    current = service.pool_readings(context, now=NOW + 6)["example"]
    line = tile_line(TileLimits(), current, None, NOW + 6)
    assert line.state == "exhausted"
    assert line.read_at == NOW - 60


def test_quota_retirement_orders_later_lockout_by_its_own_window(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 40)
    _write_retirement_reading(service, NOW - 60, [week])
    _write_retirement_reading(
        service, NOW - 90, [week | {"percent_used": 10}], published_at=NOW - 30
    )
    _write_retirement_reading(service, NOW - 10, [session], pin="5h")
    outcome = _write_retirement_reading(service, NOW - 20, [week])
    assert outcome is not None and outcome.older_sections == []
    context = QuotaContext(OWNER, None)
    reading = service.pool_readings(context, now=NOW)["example"]
    assert {window.id: window.percent_used for window in reading.windows} == {"7d": 100, "5h": 40}
    # A newer measurement of the same window still outranks a delayed block.
    _write_retirement_reading(service, NOW - 5, [week | {"percent_used": 20}])
    outcome = _write_retirement_reading(service, NOW - 15, [week])
    assert outcome is not None and outcome.older_sections == ["windows"]


def test_quota_retirement_projects_recovery_beyond_the_request_window_limit(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    _write_retirement_reading(service, NOW - 60, [week])
    other_windows = [_retirement_window(f"other-{n}", 40) for n in range(16)]
    # Keep all 16 in the current report, with room in reserve history for the older lockout.
    other_windows[-1]["resets_at"] = NOW - 1
    _write_retirement_reading(service, NOW - 45, other_windows)
    outcome = _write_retirement_reading(
        service, NOW - 90, [week | {"percent_used": 14}], published_at=NOW - 30
    )
    assert outcome is not None and outcome.older_sections == []
    service = service_with_store(db_uri)
    context = QuotaContext(OWNER, None)
    reading = service.pool_readings(context, now=NOW)["example"]
    assert len(reading.windows) == 17
    assert next(window.percent_used for window in reading.windows if window.id == "7d") == 14
    assert service.quotas(context, now=NOW)[1]["antigravity"].deciding_window == "7d"


def test_quota_retirement_ranks_product_sources_by_fresh_windows(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 40)
    _write_retirement_reading(service, NOW - 60, [week, session])
    _write_retirement_reading(
        service, NOW - 90, [week | {"percent_used": 14}], published_at=NOW - 10
    )
    # This refresh keeps the fenced 7d measurement but its own 5h reading soon expires.
    _write_retirement_reading(service, NOW - 10, [week, session], fresh_until=NOW + 5)
    host_quota = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW - 20,
            "product": "antigravity",
            "host_id": HOST,
            "pinned_window": "7d",
            "windows": [week],
        }
    )
    service.report_account(OWNER, "host-account", host_quota, now=NOW)
    context = QuotaContext(OWNER, HOST)
    assert service.quotas(context, now=NOW)[1]["antigravity"].state == "ok"
    assert service.quotas(context, now=NOW + 6)[1]["antigravity"].state == "exhausted"


@pytest.mark.parametrize("version", [1, 2])
def test_quota_retirement_keeps_unwritten_windows_withdrawn(db_uri, version):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 100)
    _write_retirement_reading(service, NOW - 60, [week, session])
    model = UsageReport if version == 1 else UsageReportV2
    unavailable = model.model_validate(
        {
            "schema_version": version,
            "observed_at": NOW - 40,
            "status": "unavailable",
            "windows": [],
        }
    )
    service.report_account(OWNER, "example", unavailable, now=NOW)
    _write_retirement_reading(
        service, NOW - 90, [week | {"percent_used": 14}], published_at=NOW - 30
    )
    service.flush(force=True)
    service = service_with_store(db_uri)
    context = QuotaContext(OWNER, None)
    reading = service.pool_readings(context, now=NOW)["example"]
    assert tile_line(TileLimits(), reading, None, NOW).state == "ok"
    assert {window.id: window.state for window in reading.windows} == {"7d": "ok", "5h": "stale"}


def test_quota_retirement_orders_delayed_v1_lockout_by_its_own_window(db_uri):
    service = service_with_store(db_uri)
    week = _retirement_window("7d", 100, minutes=10080)
    session = _retirement_window("5h", 40)
    _write_retirement_reading(service, NOW - 60, [week])
    _write_retirement_reading(
        service, NOW - 90, [week | {"percent_used": 14}], published_at=NOW - 30
    )
    _write_retirement_reading(service, NOW - 10, [session], pin="5h")
    delayed = usage_report(observed_at=NOW - 20, windows=[week])
    service.report_account(OWNER, "example", delayed, now=NOW)
    service.flush(force=True)
    service = service_with_store(db_uri)
    context = QuotaContext(OWNER, None)
    reading = service.pool_readings(context, now=NOW)["example"]
    assert tile_line(TileLimits(), reading, None, NOW).state == "exhausted"
    assert {window.id: window.percent_used for window in reading.windows} == {"7d": 100, "5h": 40}


def test_linked_account_restart_restores_routing_projection(db_uri):
    store = UsageSnapshotStore(db_uri)
    first = service_with_store(db_uri, store)
    first.report_account(OWNER, "gw", usage_report(account_product="codex"), now=NOW)
    first.flush(now=NOW, force=True)

    second = service_with_store(db_uri, store)
    quota = second.quotas(QuotaContext(OWNER, None), now=NOW)[1]["codex"]
    assert quota.state == "ok"
    assert account(second.overview(OWNER, now=NOW), "gw").read_at == NOW


def test_legacy_failure_restart_keeps_latest_attempt_and_last_good_rings(db_uri):
    store = UsageSnapshotStore(db_uri)
    first = service_with_store(db_uri, store)
    first.report(OWNER, None, "claude", snapshot(), now=NOW)
    first.report(OWNER, None, "claude", {"captured_at": NOW + 1, "windows": []}, now=NOW + 1)
    first.flush(now=NOW + 1, force=True)

    second = service_with_store(db_uri, store)
    quota = second.quotas(QuotaContext(OWNER, None), now=NOW + 1)[1]["claude"]
    assert quota.reason == "empty_report"
    assert quota.state == "unknown"
    tile = account(second.overview(OWNER, now=NOW + 1), "claude")
    assert tile.windows[0].percent_used == 85


def test_empty_before_first_hydrate_still_loads_good_rings(db_uri):
    store = UsageSnapshotStore(db_uri)
    first = service_with_store(db_uri, store)
    first.report(OWNER, None, "claude", snapshot(), now=NOW)
    first.flush(now=NOW, force=True)

    second = service_with_store(db_uri, store)
    second.report(OWNER, None, "claude", {"captured_at": NOW + 1, "windows": []}, now=NOW + 1)
    quota = second.quotas(QuotaContext(OWNER, None), now=NOW + 1)[1]["claude"]
    assert quota.reason == "empty_report"
    tile = account(second.overview(OWNER, now=NOW + 1), "claude")
    assert tile.windows[0].percent_used == 85

    second.flush(now=NOW + 2, force=True)
    third = service_with_store(db_uri, store)
    tile = account(third.overview(OWNER, now=NOW + 2), "claude")
    assert tile.windows[0].percent_used == 85
    assert (
        third.quotas(QuotaContext(OWNER, None), now=NOW + 2)[1]["claude"].reason == "empty_report"
    )


class MemorySnapshotStore:
    def __init__(self):
        self.records = {}

    def read(self, owner):
        return dict(self.records.get((current_workspace_id(), owner), {}))

    def write(self, owner, key, record):
        self.records.setdefault((current_workspace_id(), owner), {})[key] = record

    def delete(self, owner, key):
        self.records.get((current_workspace_id(), owner), {}).pop(key, None)


def test_write_behind_waits_for_window_change_or_five_minutes(db_uri):
    store = MemorySnapshotStore()
    service = service_with_store(db_uri, store)
    service.report_account(OWNER, "gw", usage_report(), now=NOW)
    assert service.flush(now=NOW) == 1

    service.report_account(OWNER, "gw", usage_report(observed_at=NOW + 1), now=NOW + 1)
    assert service.flush(now=NOW + 2) == 0
    assert service.flush(now=NOW + 301) == 1

    changed = usage_report(
        observed_at=NOW + 302,
        windows=[
            {
                "id": "weekly",
                "kind": "weekly",
                "percent_used": 50,
                "window_minutes": 10_080,
                "resets_at": NOW + 4 * 86400,
            }
        ],
    )
    service.report_account(OWNER, "gw", changed, now=NOW + 302)
    assert service.flush(now=NOW + 302) == 1
    assert service.delete_account(OWNER, "gw") is True
    assert service.flush(now=NOW + 303) == 1
    assert store.read(OWNER) == {}


def test_flush_binds_each_dirty_records_workspace(db_uri):
    store = MemorySnapshotStore()
    service = service_with_store(db_uri, store)
    with workspace_scope(7):
        service.report_account(OWNER, "gw", usage_report(), now=NOW)
    with workspace_scope(0):
        assert service.flush(now=NOW, force=True) == 1
    assert set(store.records) == {(7, OWNER)}


class FailingSnapshotStore:
    def __init__(self):
        self.calls = 0

    def read(self, owner):
        self.calls += 1
        raise OSError("store down")

    def write(self, owner, key, record):
        self.calls += 1
        raise OSError("store down")

    def delete(self, owner, key):
        self.calls += 1
        raise OSError("store down")


def test_status_path_never_touches_store_and_hydrate_failure_is_fail_open(db_uri):
    store = FailingSnapshotStore()
    service = service_with_store(db_uri, store)
    conversation = service.conversations.create_conversation(
        host_id=HOST, workspace="/opt/work/project"
    )
    report = {**snapshot(int(time.time())), "provider": "Claude"}
    for _ in range(1000):
        service.report_claude(conversation, report)
    assert store.calls == 0
    assert service.flush(force=True) == 0
    assert store.calls > 0

    calls = store.calls
    quota = service.quotas(QuotaContext(RESERVED_USER_LOCAL, HOST))[1]["claude"]
    assert quota.state == "unknown"
    assert quota.reason == "storage_unavailable"
    assert store.calls == calls + 1
    tile = account(service.overview(RESERVED_USER_LOCAL), "claude")
    assert tile.read_at == report["captured_at"]


def test_account_limit_is_bounded(service, monkeypatch, caplog):
    for index in range(128):
        service.report_account(OWNER, f"gw-{index}", usage_report(), now=NOW)
    with pytest.raises(UsageAccountLimitError, match="128"):
        service.report_account(OWNER, "gw-128", usage_report(), now=NOW)

    # Configured below floor clamps to 32; invalid value warns and falls back to 128.
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "10")
    low_owner = "low@example.test"
    for index in range(32):
        service.report_account(low_owner, f"low-{index}", usage_report(), now=NOW)
    with pytest.raises(UsageAccountLimitError, match="32"):
        service.report_account(low_owner, "low-32", usage_report(), now=NOW)

    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "not-a-number")
    with caplog.at_level("WARNING"):
        service.report_account(low_owner, "low-32", usage_report(), now=NOW)
    assert "OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS" in caplog.text

    # Configured above ceiling clamps to 512.
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "9999")
    high_owner = "high@example.test"
    for index in range(512):
        service.report_account(high_owner, f"hi-{index}", usage_report(), now=NOW)
    with pytest.raises(UsageAccountLimitError, match="512"):
        service.report_account(high_owner, "hi-512", usage_report(), now=NOW)

    # Silent (>7d) accounts do not consume active slots.
    monkeypatch.delenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", raising=False)
    silent_owner = "silent-cap@example.test"
    for index in range(10):
        service.report_account(
            silent_owner, f"old-{index}", usage_report(observed_at=NOW), now=NOW
        )
    later = NOW + 8 * 86400
    for index in range(128):
        service.report_account(
            silent_owner, f"new-{index}", usage_report(observed_at=later), now=later
        )
    with pytest.raises(UsageAccountLimitError, match="128"):
        service.report_account(silent_owner, "new-128", usage_report(observed_at=later), now=later)


@pytest.mark.parametrize(
    ("used", "missing", "days", "pace", "state"),
    [
        ([100, 80, 10], False, 2, 70, "ok"),
        ([100, 100, 100], False, 1, 0, "exhausted"),
        ([100, 100, 100], True, None, None, "unknown"),
    ],
)
def test_krill_pool_uses_staggered_card_windows(service, used, missing, days, pace, state):
    def push(account_id, amount, limit, days_left, kind):
        service.report_account(
            OWNER,
            account_id,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "source": "krill",
                    "windows": [
                        {
                            "id": "card",
                            "kind": kind,
                            "used_value": amount,
                            "limit_value": limit,
                            "unit": "USD",
                            "resets_at": NOW + days_left * 86400,
                        }
                    ],
                }
            ),
            now=NOW,
        )

    push("krill", sum(used), 300, 1, "other")
    for index, days_left in enumerate((1, 2, 5)):
        if missing and index == 2:
            continue
        push(f"gw-{index:028x}", used[index], 100, days_left, "weekly")

    view = account(service.overview(OWNER, now=NOW), "krill")
    routing = service.pool_readings(QuotaContext(OWNER, None), now=NOW)["krill"]
    _, quotas = service.quotas(QuotaContext(OWNER, None, product="codex", pool="krill"), now=NOW)
    for reading in (view, routing, quotas["codex"]):
        assert reading.state == state
        assert reading.pace_pct == pace
    if days is not None:
        assert routing.windows[0].resets_at == NOW + days * 86400
        assert routing.windows[0].window_minutes == 10080
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"krill": "krill"}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    limits = service.codex_rate_limits_for_session(
        owner_id=OWNER, host_id=HOST, model="krill/test", now=NOW
    )["provider_usage_limits"]
    if days is None:
        assert limits is None
    else:
        assert limits["windows"][0]["resets_at"] == NOW + days * 86400
        assert limits["windows"][0]["duration_mins"] == 10080


@pytest.mark.asyncio
async def test_new_meter_admitted_with_33_existing_accounts(request, db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    app = request.getfixturevalue("auth_app")
    _make_user(db_uri, OWNER, is_admin=False)
    now = int(time.time())
    old = now - 8 * 86400
    writer = service_with_store(db_uri)
    for index in range(32):
        observed = old if index < 2 else now
        writer.report_account(
            OWNER, f"meter-{index}", usage_report(observed_at=observed), now=observed
        )
    writer.flush(force=True)
    # Simulate a legacy owner already over the 32-account limit after upgrade.
    store = writer.snapshot_store
    assert store is not None
    existing = store.read(OWNER)["usage.account.meter-2"]
    store.write(OWNER, "usage.account.meter-32", existing | {"account_id": "meter-32"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/v1/me/usage/accounts/"
        report = {"schema_version": 2, "observed_at": now, "windows": []}
        added = await client.put(url + "pi-tmb", json=report, headers=_headers(OWNER))
        assert added.status_code == 200, added.text
        full = await client.put(url + "one-more", json=report, headers=_headers(OWNER))
        assert full.status_code == 409, full.text
        fresh = {
            "schema_version": 2,
            "observed_at": now,
            "windows": [
                {"id": "weekly", "kind": "weekly", "percent_used": 10, "resets_at": now + 86400}
            ],
        }
        recovered = await client.put(url + "meter-0", json=fresh, headers=_headers(OWNER))
        assert recovered.status_code == 200, recovered.text
        assert (
            app.state.agent_quota_service.pool_readings(QuotaContext(OWNER, None), now=now)[
                "meter-0"
            ].state
            == "ok"
        )
    stored = store.read(OWNER)
    assert all(f"usage.account.meter-{index}" in stored for index in range(33))


def test_silent_account_is_disabled_then_recovers_without_losing_history(db_uri):
    service = service_with_store(db_uri)
    meter = "gw-old"
    context = QuotaContext(OWNER, None)
    week = 7 * 86400
    service.report_account(OWNER, meter, usage_report(), now=NOW)
    service.flush(force=True)
    store = service.snapshot_store
    assert store is not None
    before = store.read(OWNER)["usage.account.gw-old"]
    restarted = service_with_store(db_uri)
    assert account(restarted.overview(OWNER, now=NOW + week), meter).state != "disabled"

    after_week = NOW + week + 1
    silent = account(restarted.overview(OWNER, now=after_week), meter)
    assert (silent.state, silent.pace_pct) == ("disabled", None)
    assert restarted.pool_readings(context, now=after_week)[meter].state == "disabled"
    assert store.read(OWNER)["usage.account.gw-old"] == before

    restarted.report_account(
        OWNER,
        meter,
        usage_report(
            observed_at=after_week,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 40,
                    "resets_at": after_week + week,
                }
            ],
        ),
        now=after_week,
    )
    assert restarted.pool_readings(context, now=after_week)[meter].state == "ok"
    assert account(restarted.overview(OWNER, now=after_week), meter).read_at == after_week


def test_silent_meter_ignores_legacy_failures_and_empty_activity(db_uri):
    from omnigent.stores.usage_hours_store import UsageHoursStore

    now = int(time.time())
    old = now - 8 * 86400
    service = service_with_store(db_uri)
    service.hours_store = UsageHoursStore(db_uri)
    store = service.snapshot_store
    assert store is not None
    store.write(
        OWNER,
        "usage.account.activity",
        {
            "schema_version": 1,
            "account_id": "activity",
            "report": {"schema_version": 2, "observed_at": now},
            "activity_schema_version": 2,
            "has_activity": True,
            "last_report_at": now,
            "last_attempt_at": now,
            "last_attempt_status": "unavailable",
            "report_log": [{"kind": "read_failed", "at": old}],
        },
    )
    assert account(service.overview(OWNER, now=now), "activity").state == "disabled"
    report = UsageReportV2(schema_version=2, observed_at=now, activity=[])
    service.report_account(OWNER, "activity", report, now=now)
    assert account(service.overview(OWNER, now=now), "activity").state == "disabled"
    skipped = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": now,
            "activity": [{"hour": now + 86400, "uncached_input_tokens": 5}],
        }
    )
    outcome = service.report_account(OWNER, "activity", skipped, now=now)
    assert outcome is not None and outcome.skipped and not outcome.applied
    assert account(service.overview(OWNER, now=now), "activity").state == "disabled"
    backfill = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": now,
            "activity": [
                {"hour": old, "uncached_input_tokens": 5},
                {"hour": now - 3600, "coverage": "partial"},
            ],
        }
    )
    outcome = service.report_account(OWNER, "activity", backfill, now=now)
    assert outcome is not None and outcome.applied == 2
    assert account(service.overview(OWNER, now=now), "activity").state == "disabled"
    reading = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": now,
            "activity": [{"hour": now - 3600, "uncached_input_tokens": 5}],
        }
    )
    service.report_account(OWNER, "activity", reading, now=now)
    assert account(service.overview(OWNER, now=now), "activity").state != "disabled"


def test_silent_otlp_account_preserves_backfill_without_reactivation(db_uri, monkeypatch):
    from omnigent.stores.usage_hours_store import UsageBuckets, UsageHoursStore
    from omnigent.usage.otlp import UsageDelta

    now = 2_000_000
    old = now - 8 * 86400
    service = service_with_store(db_uri)
    hours = service.hours_store = UsageHoursStore(db_uri)
    delta = UsageDelta("metrics", old, "model", "", "list", False, UsageBuckets(input_tokens=4))
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: old)
    service.add_otlp(OWNER, delta)
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: now)
    service.add_otlp(OWNER, replace(delta, hour=old + 3600))
    assert len(hours.read(OWNER, old - 3600, old + 7200, "metrics")) == 2
    assert account(service.overview(OWNER, now=now), "metrics").state == "disabled"
    service.add_otlp(OWNER, replace(delta, hour=now))
    assert account(service.overview(OWNER, now=now), "metrics").state != "disabled"


def test_v1_activity_backfill_keeps_meter_silent_until_recent_measurement(db_uri):
    from omnigent.stores.usage_hours_store import UsageHoursStore

    now = int(time.time())
    old = now - 8 * 86400
    service = service_with_store(db_uri)
    service.hours_store = UsageHoursStore(db_uri)
    for observed, hour in ((old, old), (now, old + 3600)):
        body = UsageReport.model_validate(
            {"observed_at": observed, "windows": [], "activity": [{"hour": hour, "requests": 1}]}
        )
        service.report_account(OWNER, "legacy", body, now=observed)
    assert account(service.overview(OWNER, now=now), "legacy").state == "disabled"
    assert len(service.hours_store.read(OWNER, old - 3600, old + 7200, "legacy")) == 2

    body = UsageReport.model_validate(
        {"observed_at": now, "windows": [], "activity": [{"hour": now - 3600, "requests": 1}]}
    )
    service.report_account(OWNER, "legacy", body, now=now)
    assert account(service.overview(OWNER, now=now), "legacy").state != "disabled"


@pytest.mark.asyncio
async def test_account_limit_http_204_and_409(request, db_uri):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    _make_user(db_uri, OWNER, is_admin=False)
    now = time.time()
    for index in range(127):
        service.report_account(OWNER, f"acct-{index}", usage_report(observed_at=now), now=now)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ok = await client.put(
            "/v1/me/usage/accounts/acct-127",
            json={"schema_version": 1, "observed_at": now, "windows": []},
            headers=_headers(OWNER),
        )
        assert ok.status_code == 204
        blocked = await client.put(
            "/v1/me/usage/accounts/acct-128",
            json={"schema_version": 2, "observed_at": now, "windows": []},
            headers=_headers(OWNER),
        )
        assert blocked.status_code == 409
        assert "128" in blocked.text


def test_rejected_reports_also_respect_account_bound(service, monkeypatch):
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    for index in range(32):
        service.note_rejected(OWNER, f"bad-{index}", now=NOW)
    with pytest.raises(UsageAccountLimitError):
        service.note_rejected(OWNER, "bad-33", now=NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_enabled", [True, False])
async def test_usage_routes_auth_isolation_validation_and_delete(request, db_uri, usage_enabled):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    service.usage_enabled = usage_enabled
    other = "other@example.test"
    _make_user(db_uri, OWNER, is_admin=False)
    _make_user(db_uri, other, is_admin=False)
    body = {
        "observed_at": time.time(),
        "windows": [
            {
                "id": "spend",
                "used_value": 41,
                "limit_value": 100,
                "unit": "USD",
                "future": "dropped",
            }
        ],
        "future": "dropped",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/gw"
        assert (await client.put(path, json=body)).status_code == 401
        assert (await client.put(path, json=body, headers=_headers(OWNER))).status_code == 204
        readings = service.pool_readings(QuotaContext(OWNER, None))
        assert readings["gw"].windows[0].used_value == 41
        assert "future" not in readings["gw"].windows[0].model_dump()
        assert "gw" not in service.pool_readings(QuotaContext(other, None))
        if usage_enabled:
            owned = await client.get("/v1/me/usage", headers=_headers(OWNER))
            assert owned.status_code == 200
            assert any(item["id"] == "gw" for item in owned.json()["accounts"])
            foreign = await client.get("/v1/me/usage", headers=_headers(other))
            assert "gw" not in {item["id"] for item in foreign.json()["accounts"]}
        assert (await client.delete(path, headers=_headers(other))).status_code == 404

        rejected = await client.put(path, json={"bad": True}, headers=_headers(OWNER))
        assert rejected.status_code == 422
        service.flush(force=True)
        stored = service.snapshot_store.read(OWNER)["usage.account.gw"]
        assert stored["report_log"][-1]["kind"] == "rejected"
        assert "bad" not in str(stored)
        assert (await client.delete(path, headers=_headers(OWNER))).status_code == 204
        assert (await client.delete(path, headers=_headers(OWNER))).status_code == 404


@pytest.mark.asyncio
async def test_usage_overview_attention_and_host_observations_are_owner_scoped(request, db_uri):
    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    service.usage_enabled = True
    other = "other@example.test"
    _make_user(db_uri, OWNER, is_admin=False)
    _make_user(db_uri, other, is_admin=False)
    service.host_store.upsert_on_connect(HOST, "Host", OWNER)
    now = int(time.time())
    old = now - 3700
    window = {
        "id": "weekly",
        "kind": "weekly",
        "percent_used": 94,
        "window_minutes": 10080,
        "resets_at": now + 4 * 86400,
    }
    for account_id, observed in (("fresh-pool", now), ("old-pool", old)):
        service.report_account(
            OWNER,
            account_id,
            usage_report(windows=[window], observed_at=observed, host_id=HOST),
            now=observed,
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/me/usage", headers=_headers(OWNER))
        assert response.status_code == 200
        payload = response.json()
        foreign = await client.get("/v1/me/usage", headers=_headers(other))
        assert foreign.status_code == 200
        assert "attention" not in foreign.json()
        assert "fresh-pool" not in {item["id"] for item in foreign.json()["accounts"]}
    assert payload["attention"] == [
        {
            "account_id": "fresh-pool",
            "severity": "critical",
            "reasons": ["over_90", "fast_pace"],
            "window_id": "weekly",
            "used_pct": 94,
            "reset_at": window["resets_at"],
        },
        {
            "account_id": "old-pool",
            "severity": "warning",
            "reasons": ["stale_report"],
            "window_id": None,
            "used_pct": None,
            "reset_at": None,
        },
    ]
    accounts = {item["id"]: item for item in payload["accounts"]}
    for account_id, observed, expected in (("fresh-pool", now, "fresh"), ("old-pool", old, "old")):
        host = accounts[account_id]["hosts"][0]
        assert (host["host_id"], host["observed_at"], host["freshness"]) == (
            HOST,
            observed,
            expected,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_deployment_off_keeps_quota_ingest_and_hides_usage_display(db_uri, version):
    service = service_with_store(db_uri)
    service.usage_enabled = False
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get("/v1/me/usage")).status_code == 404
        for route in ("activity", "issues", "models?account=gw", "price-source"):
            assert (await client.get(f"/v1/me/usage/{route}")).status_code == 404
        path = "/v1/me/usage/accounts/gw"
        now = time.time()
        body = usage_report(
            observed_at=now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 40,
                    "window_minutes": 10080,
                    "resets_at": now + 4 * 86400,
                }
            ],
        ).model_dump(mode="json")
        body["schema_version"] = version
        response = await client.put(path, json=body)
        assert response.status_code == (204 if version == 1 else 200), response.text
        service.flush(force=True)
        restarted = service_with_store(db_uri)
        restarted.usage_enabled = False
        reading = restarted.pool_readings(QuotaContext(RESERVED_USER_LOCAL, None))["gw"]
        assert reading.windows[0].remaining_pct == 60
        assert restarted.delete_account(RESERVED_USER_LOCAL, "gw")
        restarted.flush(force=True)
        assert "usage.account.gw" not in restarted.snapshot_store.read(RESERVED_USER_LOCAL)
        assert (await client.delete(path)).status_code == 204
        old = {"captured_at": time.time(), "windows": []}
        assert (await client.put("/v1/me/agent-quota/codex", json=old)).status_code == 204


def test_usage_request_openapi_references_resolve(request):
    app = request.getfixturevalue("auth_app")
    document = app.openapi()
    schema = document["paths"]["/v1/me/usage/accounts/{account_id}"]["put"]["requestBody"]

    def check(node):
        if isinstance(node, dict):
            reference = node.get("$ref")
            if reference is not None:
                target = document
                for part in reference.removeprefix("#/").split("/"):
                    target = target[part.replace("~1", "/").replace("~0", "~")]
                assert target is not None
            for value in node.values():
                check(value)
        elif isinstance(node, list):
            for value in node:
                check(value)

    check(schema)


async def test_project_usage_days_group_models_and_scope_by_owner(request, db_uri):
    app = request.getfixturevalue("auth_app")
    app.state.agent_quota_service.usage_enabled = True
    other = "other@example.test"
    for owner in (OWNER, other):
        _make_user(db_uri, owner, is_admin=False)
    store = UsageProjectRollupStore(db_uri)
    for owner, model, tokens in ((OWNER, "a", 12), (OWNER, "b", 20), (other, "a", 80)):
        store.add_turn(
            owner,
            "project-a",
            "2026-12-01",
            model,
            "session-a",
            input_tokens=tokens,
            cached_tokens=0,
            cache_write_tokens=0,
            output_tokens=0,
            total_tokens=tokens,
            cost_usd=0.125,
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        route = "/v1/me/usage/projects"
        params = {"from": "2026-12-01", "to": "2026-12-07", "project": "project-a"}
        response = await client.get(route, headers=_headers(OWNER), params=params)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "days": [
                {
                    "day": "2026-12-01",
                    "project_id": "project-a",
                    "total_tokens": 32,
                    "cost_usd": 0.25,
                    "sessions": 1,
                }
            ],
            "truncated": False,
        }
        assert (await client.get(route, headers=_headers(other), params=params)).json()["days"][0][
            "total_tokens"
        ] == 80
        assert (
            await client.get(
                route,
                headers=_headers(OWNER),
                params={
                    **params,
                    "to": "2026-12-01",
                    "from": "2026-11-01",
                },
            )
        ).status_code == 200
        assert (
            await client.get(
                route,
                headers=_headers(OWNER),
                params={
                    **params,
                    "to": "2027-01-01",
                },
            )
        ).status_code == 422


@pytest.mark.parametrize("mode", ["structured", "binary"])
async def test_cloud_event_v2_report_and_partial_updates(db_uri, mode):
    service = service_with_store(db_uri)
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    body = {
        "schema_version": 2,
        "observed_at": time.time(),
        "balances": [{"id": "wallet", "remaining": 3, "unit": "USD"}],
    }
    envelope = {
        "specversion": "1.0",
        "id": "event-1",
        "source": "vendor-reader",
        "type": "dev.omnigent.usage.report",
        "time": "2026-11-06T05:00:00Z",
    }
    headers = (
        {"Content-Type": "application/cloudevents+json"}
        if mode == "structured"
        else {f"ce-{key}": value for key, value in envelope.items()}
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/me/usage/accounts/gw"
        reply = await client.put(
            path,
            json={**envelope, "data": body} if mode == "structured" else body,
            headers=headers,
        )
        assert reply.status_code == 200
        assert reply.json() == {"applied": 0, "held": [], "skipped": [], "older_sections": []}
        assert (
            await client.put(
                path,
                json={"schema_version": 2, "observed_at": time.time(), "display_name": "Wallet"},
            )
        ).status_code == 200
        tile = next(
            a for a in (await client.get("/v1/me/usage")).json()["accounts"] if a["id"] == "gw"
        )
        assert tile["balances"][0]["remaining"] == 3
        assert tile["source"] == "vendor-reader" and tile["read_at"] is None
        service.flush(force=True)
        stored = service.snapshot_store.read(RESERVED_USER_LOCAL)["usage.account.gw"]
        event = next(e for e in stored["report_log"] if e["kind"] == "cloudevent")
        assert event["id"] == "event-1" and event["time"] == envelope["time"]
        assert (
            await client.put(path, json=body, headers={"ce-specversion": "1.0"})
        ).status_code == 422
        assert (
            await client.put(
                path,
                json=[{**envelope, "data": body}],
                headers={"Content-Type": "application/cloudevents+json"},
            )
        ).status_code == 422


def test_report_failure_is_archived_live_and_import_is_idempotent(db_uri):
    from omnigent.server.usage_evidence import UsageEvidenceService
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore

    service = service_with_store(db_uri)
    evidence = UsageEvidenceService(UsageEvidenceStore(db_uri))
    service.event_store = evidence.store
    for schema in (1, 2):
        payload = {
            "schema_version": schema,
            "observed_at": time.time(),
            "status": "unavailable",
            "windows": [],
        }
        report = (UsageReport if schema == 1 else UsageReportV2).model_validate(payload)
        service.report_account(OWNER, f"account{schema}", report)
    service.flush(force=True)
    count = evidence.read_events(OWNER)["stored"]
    assert count == 2
    assert all(row["type"] == "read_failed" for row in evidence.read_events(OWNER)["events"])
    evidence.import_report_logs()
    evidence.import_report_logs()
    assert evidence.read_events(OWNER)["stored"] == count


@pytest.mark.parametrize("schema", [1, 2])
def test_success_receipts_only_advance_header_times(db_uri, monkeypatch, schema):
    from omnigent.server.usage_evidence import UsageEvidenceService
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore
    from omnigent.stores.usage_hours_store import UsageHoursStore

    service = service_with_store(db_uri)
    evidence = UsageEvidenceService(UsageEvidenceStore(db_uri))
    service.event_store = evidence.store
    service.hours_store = UsageHoursStore(db_uri)
    base = int(time.time())
    times = []
    for step in range(3):
        now = base + step
        monkeypatch.setattr(
            "omnigent.stores.usage_hours_store.now_epoch", lambda observed=now: observed
        )
        report = (UsageReport if schema == 1 else UsageReportV2).model_validate(
            {
                "schema_version": schema,
                "observed_at": now,
                "fresh_until": now + 300,
                "windows": [
                    {
                        "id": "day",
                        "kind": "daily",
                        "percent_used": 10,
                        "window_minutes": 1440,
                        "resets_at": base + 86400,
                    }
                ],
                "activity": [{"hour": base // 3600 * 3600, "tokens": 100 + step}],
            }
        )
        service.report_account(
            OWNER,
            "a",
            report,
            now=now,
            event={
                "id": str(step),
                "source": "reader",
                "type": "dev.omnigent.usage.report",
            },
        )
        tile = next(row for row in service.overview(OWNER, now=now).accounts if row.id == "a")
        activity = next(
            row for row in service.activity(OWNER, now=now)["accounts"] if row["account"] == "a"
        )
        times.append((tile.read_at, activity["totals"]["last_at"]))
    assert times == [(base + step, base + step) for step in range(3)]
    assert evidence.read_events(OWNER)["stored"] == 0
    service.flush(force=True)
    evidence.import_report_logs()
    evidence.import_report_logs()
    assert evidence.read_events(OWNER)["stored"] == 0


def test_repeated_overview_and_pool_reads_do_not_write(db_uri):
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore

    service = service_with_store(db_uri)
    service.event_store = UsageEvidenceStore(db_uri)
    now = int(time.time())
    service.report_account(
        OWNER,
        "a",
        UsageReport.model_validate(
            {
                "observed_at": now,
                "fresh_until": now + 300,
                "windows": [
                    {
                        "id": "day",
                        "percent_used": 90,
                        "window_minutes": 1440,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    context = QuotaContext(OWNER, HOST)
    service.overview(OWNER, now=now)
    service.pool_readings(context, now=now)
    dml = []

    def observe(_conn, _cursor, statement, _parameters, execution, _many):
        if execution.isinsert or execution.isupdate or execution.isdelete:
            dml.append(statement)

    engine = get_or_create_engine(db_uri)
    event.listen(engine, "after_cursor_execute", observe)
    try:
        for _ in range(3):
            service.overview(OWNER, now=now)
            service.pool_readings(context, now=now)
        assert dml == []
    finally:
        event.remove(engine, "after_cursor_execute", observe)


def test_tier_recorder_failure_is_logged_and_reads_continue(db_uri, monkeypatch, caplog):
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore

    service = service_with_store(db_uri)
    service.event_store = UsageEvidenceStore(db_uri)

    def fail(*_args):
        raise RuntimeError("tier store unavailable")

    monkeypatch.setattr(service.event_store, "record_quota_tiers", fail)
    now = int(time.time())
    service.report_account(
        OWNER,
        "a",
        UsageReport.model_validate(
            {
                "observed_at": now,
                "fresh_until": now + 300,
                "windows": [
                    {
                        "id": "day",
                        "percent_used": 90,
                        "window_minutes": 1440,
                        "resets_at": now + 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    assert "a" in [account.id for account in service.overview(OWNER, now=now).accounts]
    assert "a" in service.pool_readings(QuotaContext(OWNER, HOST), now=now)
    assert "Recording quota tier changes failed" in caplog.text


@pytest.mark.parametrize(
    "native_limits,expected_ids",
    [
        (
            [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 97.0,
                            "window_duration_mins": 10080,
                            "resets_at": NOW + 4 * 86400,
                        }
                    ],
                }
            ],
            ["7d"],
        ),
        (
            [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 40.0,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 10800,
                        },
                        {
                            "kind": "secondary",
                            "used_percent": 97.0,
                            "window_duration_mins": 10080,
                            "resets_at": NOW + 4 * 86400,
                        },
                    ],
                }
            ],
            ["codex-primary", "7d"],
        ),
        (
            [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 40.0,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 10800,
                        },
                        {
                            "kind": "secondary",
                            "used_percent": 97.0,
                            "window_duration_mins": 10080,
                            "resets_at": NOW + 4 * 86400,
                        },
                    ],
                },
                {
                    "limit_id": "relay",
                    "windows": [
                        {
                            "kind": "secondary",
                            "used_percent": 20.0,
                            "window_duration_mins": 10080,
                            "resets_at": NOW + 4 * 86400,
                        }
                    ],
                },
            ],
            ["codex-primary", "7d", "relay-secondary"],
        ),
    ],
)
def test_native_codex_weekly_window_maps_to_board_reserve_window_id(
    service, native_limits, expected_ids
):
    from omnigent.server.session_choice import parse_session_choice

    board = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW,
            "fresh_until": NOW + 900,
            "status": "available",
            "product": "codex",
            "windows": [
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 96.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 4 * 86400,
                }
            ],
            "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
        }
    )
    service.report_account(OWNER, "codex-pro", board, now=NOW)
    native = {"captured_at": NOW + 60, "limits": native_limits}
    service.note_reading(OWNER, HOST, "codex", native, now=NOW + 60)

    tile = account(service.overview(OWNER, now=NOW + 60), "codex-pro")
    assert [w.id for w in tile.windows] == expected_ids
    weekly = next(w for w in tile.windows if w.id == "7d")
    assert weekly.remaining_pct == pytest.approx(3.0)
    assert weekly.kind == "weekly"

    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limits": {"codex-pro": {"reserve": {"mode": "total", "window": "7d", "pct": 4}}},
        }
    )
    line = service.tile_lines(OWNER, now=NOW + 60, settings=settings)["tiles"]["codex-pro"]
    assert line["state"] == "warn"
    assert line["remaining_pct"] == pytest.approx(3.0)
    assert line["read_at"] == NOW + 60


@pytest.mark.parametrize("fresh_source", ["native", "account", "wallet"])
def test_fresh_secondary_evidence_keeps_base_primary_and_release(service, fresh_source):
    from omnigent.server.session_choice import FloorOff, TileLimits, tile_line

    pool = "codex"
    if fresh_source == "native":
        service.note_reading(OWNER, HOST, "codex", snapshot(NOW, used=10), now=NOW)
    elif fresh_source == "account":
        pool = "codex-pro"
        service.report_account(
            OWNER,
            pool,
            usage_report(
                account_product="codex",
                windows=[{"id": "5h", "percent_used": 10, "resets_at": NOW + 10800}],
            ),
            now=NOW,
        )
    weekly_host = "b" * 32 if fresh_source == "native" else HOST
    reset_at = NOW + 86400
    weekly = snapshot(NOW + 60, used=98, period="7d")
    weekly["windows"][0].update(duration_mins=10080, resets_at=reset_at)
    service.note_reading(OWNER, weekly_host, "codex", weekly, now=NOW + 60)
    context = QuotaContext(OWNER, None if fresh_source == "native" else HOST)
    limits = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "7d", "stopPct": 4}}
    )
    floor = FloorOff(until="reset", windows={"7d": (reset_at, 98)})
    initial = service.pool_readings(context, now=NOW + 60)[pool]
    assert tile_line(limits, initial, floor, NOW + 60).released
    service.note_reading(
        OWNER, weekly_host, "codex", {"captured_at": NOW + 120, "windows": []}, now=NOW + 120
    )
    if fresh_source == "wallet":
        service.report_account(
            OWNER,
            pool,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW + 120,
                    "fresh_until": NOW + 1010,
                    "balances": [{"id": "credits", "remaining": 0, "unit": "credits"}],
                }
            ),
            now=NOW + 120,
        )
    for now in (NOW + 121, NOW + 1000):
        reading = service.pool_readings(context, now=now)[pool]
        if fresh_source == "account":
            released = tile_line(limits, reading, floor, now)
            assert (released.state, released.released) == ("unknown", True)
        assert (reading.read_at, reading.freshness) == (NOW + 60, "old")
        assert tile_line(limits, reading, None, now).state == "stop"
    if fresh_source == "wallet":
        for now, expected in ((NOW + 1019, "stop"), (NOW + 1020, "unknown")):
            reading = service.pool_readings(context, now=now)[pool]
            assert tile_line(limits, reading, None, now).state == expected


@pytest.mark.parametrize("source", ["v1", "v2", "native"])
def test_reserve_grace_caps_future_observations_at_receipt(db_uri, source):
    from omnigent.server.session_choice import TileLimits, tile_line

    service = service_with_store(db_uri)
    pool = "codex-pro"
    report = usage_report(
        account_product="codex",
        observed_at=NOW + 300,
        fresh_until=NOW + 360,
        windows=[{"id": "7d", "percent_used": 98, "resets_at": NOW + 86400}],
    )
    if source == "native":
        pool = "codex"
        native = {
            "captured_at": report.observed_at,
            "fresh_until": report.fresh_until,
            "windows": [
                {
                    "label": "7d",
                    "used_percent": 98,
                    "duration_mins": 10080,
                    "resets_at": NOW + 86400,
                }
            ],
        }
        service.note_reading(OWNER, HOST, "codex", native, now=NOW)
        service.note_reading(OWNER, HOST, "codex", native, now=NOW + 100)
    else:
        if source == "v2":
            report = UsageReportV2.model_validate({**report.stored(), "schema_version": 2})
        service.report_account(OWNER, pool, report, now=NOW)
        service.report_account(OWNER, pool, report, now=NOW + 100)

    context = QuotaContext(OWNER, HOST)
    limits = TileLimits.model_validate({"reserve": {"mode": "total", "window": "7d", "pct": 4}})
    service.flush(force=True)
    reading = service_with_store(db_uri).pool_readings(context, now=NOW + 899)[pool]
    before_cutoff = tile_line(limits, reading, None, NOW + 899)
    assert (before_cutoff.state, before_cutoff.clears_at) == ("warn", NOW + 86400)
    assert tile_line(limits, reading, None, NOW + 900).state == "unknown"


def test_empty_and_null_reports_retain_last_known_windows_until_reset(db_uri):
    from omnigent.server.session_choice import parse_session_choice

    service = service_with_store(db_uri)
    reset_at = NOW + 4 * 86400
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limits": {
                "codex-pro": {"reserve": {"mode": "total", "window": "7d", "pct": 4}},
                "legacy-pool": {"reserve": {"mode": "total", "window": "7d", "pct": 4}},
            },
        }
    )

    good = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW,
            "fresh_until": NOW + 300,
            "status": "available",
            "product": "codex",
            "windows": [
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 96.0,
                    "window_minutes": 10080,
                    "resets_at": reset_at,
                }
            ],
            "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
        }
    )
    service.report_account(OWNER, "codex-pro", good, now=NOW)

    # An available report with windows=[] must not erase stored windows.
    empty_v2 = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW + 60,
            "fresh_until": NOW + 600,
            "status": "available",
            "windows": [],
            "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
        }
    )
    service.report_account(OWNER, "codex-pro", empty_v2, now=NOW + 60)
    tile = account(service.overview(OWNER, now=NOW + 60), "codex-pro")
    assert tile.freshness == "old"
    assert tile.read_at == NOW
    assert len(tile.windows) == 1 and tile.windows[0].remaining_pct == pytest.approx(4.0)
    line = service.tile_lines(OWNER, now=NOW + 60, settings=settings)["tiles"]["codex-pro"]
    assert line["state"] == "warn"
    assert line["remaining_pct"] == pytest.approx(4.0)
    assert line["read_at"] == NOW

    # Same empty-refresh guard for v1 UsageReport.
    v1_good = usage_report(
        windows=[
            {
                "id": "7d",
                "kind": "weekly",
                "percent_used": 97.0,
                "window_minutes": 10080,
                "resets_at": reset_at,
            }
        ],
        fresh_until=NOW + 300,
    )
    service.report_account(OWNER, "legacy-pool", v1_good, now=NOW)
    v1_empty = UsageReport.model_validate(
        {"observed_at": NOW + 60, "fresh_until": NOW + 600, "status": "available", "windows": []}
    )
    service.report_account(OWNER, "legacy-pool", v1_empty, now=NOW + 60)
    v1_line = service.tile_lines(OWNER, now=NOW + 60, settings=settings)["tiles"]["legacy-pool"]
    assert v1_line["state"] == "warn"
    assert v1_line["remaining_pct"] == pytest.approx(3.0)
    assert v1_line["read_at"] == NOW

    # A fresh report whose 7d window has no computable remaining_pct (or omits 7d)
    # still enforces reserve on the retained unexpired value.
    omitted_v2 = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW + 100,
            "fresh_until": NOW + 900,
            "status": "available",
            "windows": [
                {
                    "id": "5h",
                    "kind": "session",
                    "percent_used": 20.0,
                    "window_minutes": 300,
                    "resets_at": NOW + 10800,
                }
            ],
            "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
        }
    )
    service.report_account(OWNER, "codex-pro", omitted_v2, now=NOW + 100)
    omitted_line = service.tile_lines(OWNER, now=NOW + 100, settings=settings)["tiles"][
        "codex-pro"
    ]
    assert omitted_line["state"] == "warn"
    assert omitted_line["remaining_pct"] == pytest.approx(4.0)
    assert omitted_line["read_at"] == NOW

    unbounded_v2 = UsageReportV2.model_validate(
        {
            "schema_version": 2,
            "observed_at": NOW + 120,
            "fresh_until": NOW + 900,
            "status": "available",
            "windows": [
                {
                    "id": "7d",
                    "kind": "weekly",
                    "used_value": 50.0,
                    "window_minutes": 10080,
                }
            ],
            "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
        }
    )
    service.report_account(OWNER, "codex-pro", unbounded_v2, now=NOW + 120)
    service.flush(force=True)

    # Retained last_windows also survives restart hydration.
    restarted = service_with_store(db_uri)
    restarted_line = restarted.tile_lines(OWNER, now=NOW + 120, settings=settings)["tiles"][
        "codex-pro"
    ]
    assert restarted_line["state"] == "warn"
    assert restarted_line["remaining_pct"] == pytest.approx(4.0)
    assert restarted_line["read_at"] == NOW

    # Once resets_at passes, the retained reading expires and no longer blocks.
    after_reset = restarted.tile_lines(OWNER, now=reset_at + 1, settings=settings)["tiles"][
        "codex-pro"
    ]
    assert after_reset["state"] == "unknown"
    assert after_reset["remaining_pct"] is None


def test_partial_refresh_across_sources_upgrade_bounds_and_weekly_model_mapping(db_uri):
    from omnigent.server.session_choice import parse_session_choice
    from tests.server.test_session_choice import pick, table

    service = service_with_store(db_uri)
    reset_at = NOW + 4 * 86400
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limits": {
                "codex-pro": {
                    "reserve": {"mode": "total", "window": "7d", "pct": 10, "stopPct": 5}
                },
                "claude-max": {
                    "reserve": {"mode": "total", "window": "7d", "pct": 10, "stopPct": 5}
                },
            },
        }
    )

    # 1. Native-to-native and native-to-board partial refreshes keep the newer native 2% stop.
    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    }
                ],
                "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
            }
        ),
        now=NOW,
    )
    service.note_reading(
        OWNER,
        HOST,
        "codex",
        {
            "captured_at": NOW + 100,
            "limits": [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 98.0,
                            "window_duration_mins": 10080,
                            "resets_at": reset_at,
                        }
                    ],
                }
            ],
        },
        now=NOW + 100,
    )
    # Native-to-native partial refresh: primary now carries only 5h.
    service.note_reading(
        OWNER,
        HOST,
        "codex",
        {
            "captured_at": NOW + 110,
            "limits": [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 10.0,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 10800,
                        }
                    ],
                }
            ],
        },
        now=NOW + 110,
    )
    line_n2n = service.tile_lines(OWNER, now=NOW + 110, settings=settings)["tiles"]["codex-pro"]
    assert line_n2n["state"] == "stop"
    assert line_n2n["remaining_pct"] == pytest.approx(2.0)
    assert line_n2n["read_at"] == NOW + 100
    readings_n2n = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW + 110)
    assert (
        pick(
            table(
                limits={
                    "pool-0": {
                        "reserve": {"mode": "total", "window": "7d", "pct": 10, "stopPct": 5}
                    }
                }
            ),
            readings={"pool-0": readings_n2n["codex-pro"]},
            now=NOW + 110,
        )
        .skipped[0]
        .why
        == "stop"
    )

    # Native-to-board partial refresh: board wins read_at with only 5h.
    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 120,
                "fresh_until": NOW + 900,
                "status": "available",
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 10.0,
                        "window_minutes": 300,
                        "resets_at": NOW + 10800,
                    }
                ],
                "balances": [{"id": "credits", "remaining": 5000.0, "unit": "credits"}],
            }
        ),
        now=NOW + 120,
    )
    line_n2b = service.tile_lines(OWNER, now=NOW + 120, settings=settings)["tiles"]["codex-pro"]
    assert line_n2b["state"] == "stop"
    assert line_n2b["remaining_pct"] == pytest.approx(2.0)
    assert line_n2b["read_at"] == NOW + 100

    # 2. Retained last_windows stays bounded (<= 16 entries) across many reset-free IDs.
    for batch in range(3):
        service.report_account(
            OWNER,
            "bounded-acc",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW + batch,
                    "status": "available",
                    "windows": [{"id": f"w-{batch}-{i}", "percent_used": 50.0} for i in range(16)],
                }
            ),
            now=NOW + batch,
        )
    bounded_record = service._accounts[(current_workspace_id(), OWNER, "bounded-acc")]
    assert len(bounded_record["last_windows"]) <= 16

    # 3. Pre-upgrade row (no last_windows) seeded before overwrite + past-reset null refresh
    # does not suppress an unexpired retained stop.
    store = UsageSnapshotStore(db_uri)
    legacy_row = {
        "schema_version": 1,
        "account_id": "pre-upgrade",
        "report": {
            "schema_version": 2,
            "observed_at": NOW,
            "status": "available",
            "windows": [
                {
                    "id": "7d",
                    "kind": "weekly",
                    "percent_used": 98.0,
                    "window_minutes": 10080,
                    "resets_at": reset_at,
                }
            ],
            "balances": [{"id": "credits", "remaining": 100.0, "unit": "credits"}],
        },
        "read_at": NOW,
        "fresh_until": NOW + 300,
        "last_attempt_at": NOW,
        "last_attempt_status": "available",
        "sections": {
            "windows": {
                "read_at": NOW,
                "fresh_until": NOW + 300,
                "last_attempt_at": NOW,
                "last_attempt_status": "available",
            },
            "balances": {
                "read_at": NOW,
                "fresh_until": NOW + 300,
                "last_attempt_at": NOW,
                "last_attempt_status": "available",
            },
        },
        "reset_marks": {},
        "report_log": [],
    }
    store.write(OWNER, "usage.account.pre-upgrade", legacy_row)
    upgraded = service_with_store(db_uri, store=store)
    upgraded.report_account(
        OWNER,
        "pre-upgrade",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 60,
                "fresh_until": NOW + 600,
                "status": "available",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "used_value": 50.0,
                        "window_minutes": 10080,
                        "resets_at": NOW - 10,
                    }
                ],
                "balances": [{"id": "credits", "remaining": 100.0, "unit": "credits"}],
            }
        ),
        now=NOW + 60,
    )
    upgrade_settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limits": {
                "pre-upgrade": {
                    "reserve": {"mode": "total", "window": "7d", "pct": 10, "stopPct": 5}
                }
            },
        }
    )
    upgraded_line = upgraded.tile_lines(OWNER, now=NOW + 60, settings=upgrade_settings)["tiles"][
        "pre-upgrade"
    ]
    assert upgraded_line["state"] == "stop"
    assert upgraded_line["remaining_pct"] == pytest.approx(2.0)
    assert upgraded_line["read_at"] == NOW

    # 4. Empty refresh preserves projected fresh_until (allowing fallback to fresh native probe
    # once expired) and applies V1 metadata updates.
    svc_empty = service_with_store(db_uri)
    native_live = {
        "captured_at": NOW + 10,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 30.0,
                        "window_duration_mins": 10080,
                        "resets_at": reset_at,
                    }
                ],
            }
        ],
    }
    conn = SimpleNamespace(owner=OWNER, hello=SimpleNamespace(codex_rate_limits=native_live))
    svc_empty.host_registry = SimpleNamespace(
        online_host_ids=lambda workspace_id: [HOST],
        get=lambda host_id, workspace_id=None: conn,
    )
    svc_empty.report_account(
        OWNER,
        "v1-codex",
        usage_report(
            account_product="codex",
            display_name="Old Name",
            observed_at=NOW,
            fresh_until=NOW + 300,
        ),
        now=NOW,
    )
    svc_empty.report_account(
        OWNER,
        "v1-codex",
        UsageReport.model_validate(
            {
                "observed_at": NOW + 20,
                "fresh_until": NOW + 60,
                "status": "available",
                "display_name": "Updated Name",
                "windows": [],
            }
        ),
        now=NOW + 20,
    )
    v1_tile = account(svc_empty.overview(OWNER, now=NOW + 20), "v1-codex")
    assert v1_tile.display_name == "Updated Name"
    assert len(v1_tile.windows) == 1 and v1_tile.read_at == NOW
    # After the empty report's fresh_until (NOW + 60) expires, live Host probe wins routing.
    assert svc_empty.quotas(QuotaContext(OWNER, HOST), now=NOW + 61)[1]["codex"].state == "ok"

    # 5. Claude board listing a weekly_model window before 7d maps native 'w' to '7d'.
    service.report_account(
        OWNER,
        "claude-max",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 900,
                "status": "available",
                "product": "claude",
                "windows": [
                    {
                        "id": "opus-7d",
                        "kind": "weekly_model",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    },
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    },
                ],
            }
        ),
        now=NOW,
    )
    service.report(
        OWNER,
        HOST,
        "claude",
        {
            "captured_at": NOW + 50,
            "windows": [
                {
                    "label": "w",
                    "used_percent": 98.0,
                    "duration_mins": 10080,
                    "resets_at": reset_at,
                }
            ],
        },
        now=NOW + 50,
    )
    claude_line = service.tile_lines(OWNER, now=NOW + 50, settings=settings)["tiles"]["claude-max"]
    assert claude_line["state"] == "stop"
    assert claude_line["remaining_pct"] == pytest.approx(2.0)
    assert claude_line["read_at"] == NOW + 50


def test_ag_acp_and_acp_ag_share_host_antigravity_quota(db_uri):
    from omnigent.stores.conversation_store import Conversation

    owner = RESERVED_USER_LOCAL
    conversations = SqlAlchemyConversationStore(db_uri)
    host_a_conn = SimpleNamespace(
        owner=owner,
        hello=SimpleNamespace(
            codex_rate_limits=None,
            capabilities=("agy_acp_permissions:acp:custom-ag",),
        ),
    )
    host_b_conn = SimpleNamespace(
        owner=owner,
        hello=SimpleNamespace(codex_rate_limits=None, capabilities=()),
    )
    registry = SimpleNamespace(
        get=lambda hid, workspace_id=0: {"host-a": host_a_conn, "host-b": host_b_conn}.get(hid),
        online_host_ids=lambda workspace_id=0: ["host-a", "host-b"],
    )
    service = AgentQuotaService(conversations, None, None, registry, None)
    now = time.time()
    reset_at = now + 7200
    service.report(
        owner,
        "host-a",
        "antigravity",
        {
            "captured_at": now,
            "windows": [
                {"label": "5h", "used_percent": 98.0, "duration_mins": 300, "resets_at": reset_at}
            ],
        },
        now=now,
    )
    service.report(
        owner,
        "host-b",
        "antigravity",
        {
            "captured_at": now,
            "windows": [
                {"label": "5h", "used_percent": 10.0, "duration_mins": 300, "resets_at": reset_at}
            ],
        },
        now=now,
    )
    for harness in ("ag-acp", "acp:ag", "acp:custom-ag"):
        conv_a = Conversation(
            id=f"conv-{harness}",
            created_at=int(now),
            updated_at=int(now),
            root_conversation_id=f"conv-{harness}",
            host_id="host-a",
            harness_override=harness,
        )
        ctx = service.context(conv_a, owner_hint=owner)
        assert ctx.product == "antigravity", harness
        payload_a = service.payload(conv_a)
        assert payload_a["agents"]["antigravity"]["state"] == "low"
        assert payload_a["harness_products"] == {"acp:custom-ag": "antigravity"}

    conv_b = Conversation(
        id="conv-b",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-b",
        host_id="host-b",
        harness_override="ag-acp",
    )
    payload_b = service.payload(conv_b)
    assert payload_b["agents"]["antigravity"]["state"] == "ok"
    assert "harness_products" not in payload_b


def test_codex_route_pools_display_selected_pool_and_labelled_pools(db_uri):
    from omnigent.stores.conversation_store import Conversation

    owner = RESERVED_USER_LOCAL
    conversations = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    now = time.time()
    reset_at = now + 7 * 86400 - 3600

    # Without codexRoutePools, payload keeps its existing shape.
    plain_service = AgentQuotaService(conversations, None, preferences, None, None)
    plain_service.report_account(
        owner,
        "pool-a",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 98.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    }
                ],
            }
        ),
        now=now,
    )
    conv_plain = Conversation(
        id="conv-plain",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-plain",
        host_id=HOST,
        harness_override="claude-native",
    )
    plain_payload = plain_service.payload(conv_plain)
    assert "harnesses" not in plain_payload
    assert "pool" not in plain_payload["agents"]["codex"]
    assert "pools" not in plain_payload["agents"]["codex"]

    # Configure codexRoutePools and calling_defaults for host harnesses.
    preferences.replace_session_choice(
        owner,
        {
            "codexRoutePools": {
                "official": "pool-a",
                "route-b": "pool-b",
                "route-c": "pool-c",
            }
        },
        preferences.session_choice(owner)["revision"],
    )
    preferences.patch_namespace(
        owner,
        "calling_defaults",
        {
            HOST: {
                "codex-native": {"model": "route-b/model-x"},
                "codex": {"model": "model-x"},
            }
        },
    )
    service = AgentQuotaService(conversations, None, preferences, None, None)
    service.report_account(
        owner,
        "pool-a",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 98.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    }
                ],
            }
        ),
        now=now,
    )
    service.report_account(
        owner,
        "pool-b",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 900,
                "status": "available",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    }
                ],
            }
        ),
        now=now,
    )

    # Routed Codex session sees pool-b, never pool-a.
    _, routed_quotas = service.quotas(
        QuotaContext(owner, HOST, model="route-b/model-x", product="codex"), now=now
    )
    assert routed_quotas["codex"].state == "ok"

    # Unreported mapped route pool returns unknown/no_report, never falls back to pool-a.
    _, missing_quotas = service.quotas(
        QuotaContext(owner, HOST, model="route-c/model-x", product="codex"), now=now
    )
    assert missing_quotas["codex"].state == "unknown"
    assert missing_quotas["codex"].reason == "no_report"

    # context_line labels the active route pool for a Codex session and all pools for host preview.
    routed_line = service.context_line(
        QuotaContext(owner, HOST, model="route-b/model-x", product="codex")
    )
    assert "codex (pool-b): ok" in routed_line
    assert "pool-a" not in routed_line

    host_preview_line = service.context_line(QuotaContext(owner, HOST))
    assert "codex (pool-a): low" in host_preview_line
    assert "codex (pool-b): ok" in host_preview_line
    assert "codex (pool-c): unknown" in host_preview_line

    # Payload exposes per-harness route pool selection + labelled pools map.
    conv = Conversation(
        id="conv-routed",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-routed",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-b/model-x",
    )
    payload = service.payload(conv)
    assert payload["agents"]["codex"]["pool"] == "pool-b"
    assert payload["agents"]["codex"]["state"] == "ok"
    assert payload["harnesses"]["codex-native"]["pool"] == "pool-b"
    assert payload["harnesses"]["codex-native"]["state"] == "ok"
    assert payload["harnesses"]["codex"]["pool"] == "pool-a"
    assert payload["harnesses"]["codex"]["state"] == "low"
    pools = payload["harnesses"]["codex-native"]["pools"]
    assert pools["pool-a"]["state"] == "low"
    assert pools["pool-a"]["routes"] == ["official"]
    assert pools["pool-b"]["state"] == "ok"
    assert pools["pool-b"]["routes"] == ["route-b"]
    assert pools["pool-c"]["state"] == "unknown"
    assert pools["pool-c"]["reason"] == "no_report"
    assert pools["pool-c"]["routes"] == ["route-c"]


def test_codex_route_pool_edge_cases_review_guards(db_uri, monkeypatch):
    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL
    from omnigent.stores.conversation_store import Conversation

    owner = RESERVED_USER_LOCAL
    conversations = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    now = time.time()
    reset_at = now + 7 * 86400 - 3600

    # Global "*" calling_defaults row sets routed Codex model without a host-specific cell.
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"official": "pool-a", "route-b": "pool-b"}},
        preferences.session_choice(owner)["revision"],
    )
    preferences.patch_namespace(
        owner,
        "calling_defaults",
        {"*": {"codex-native": {"model": "route-b/model-x"}}},
    )
    service = AgentQuotaService(conversations, None, preferences, None, None)
    # Only pool-b is reported with product="codex", while native codex has a newer low reading.
    service.report_account(
        owner,
        "pool-b",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "window_minutes": 10080,
                        "resets_at": reset_at,
                    }
                ],
            }
        ),
        now=now,
    )
    service.report(
        owner,
        HOST,
        "codex",
        {
            "captured_at": now + 30,
            "windows": [
                {
                    "label": "7d",
                    "used_percent": 98.0,
                    "duration_mins": 10080,
                    "resets_at": reset_at,
                }
            ],
        },
        now=now + 30,
    )

    # 1. External pool-b never inherits the newer unbound native official reading.
    # 2. Global "*" calling_defaults row drives codex-native's displayed pool.
    # 3. Bare reported_model preserves the routed model_override's pool.
    conv_bare_report = Conversation(
        id="conv-bare-report",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-bare-report",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-b/model-x",
        reported_model="model-x",
    )
    payload = service.payload(conv_bare_report)
    assert payload["agents"]["codex"]["pool"] == "pool-b"
    assert payload["agents"]["codex"]["state"] == "ok"
    assert payload["harnesses"]["codex-native"]["pool"] == "pool-b"
    assert payload["harnesses"]["codex-native"]["state"] == "ok"
    assert payload["harnesses"]["codex-native"]["pools"]["pool-b"]["state"] == "ok"
    assert "codex (pool-b): ok" in service.line(conv_bare_report)

    # 4. Unmapped external route returns unknown/no_report rather than official default.
    conv_unmapped = Conversation(
        id="conv-unmapped",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-unmapped",
        host_id=HOST,
        harness_override="codex-native",
        model_override="other-route/model-x",
        reported_model="model-x",
    )
    unmapped_payload = service.payload(conv_unmapped)
    assert unmapped_payload["agents"]["codex"]["pool"] is None
    assert unmapped_payload["agents"]["codex"]["state"] == "unknown"
    assert unmapped_payload["agents"]["codex"]["reason"] == "no_report"

    # 5. Admitted CHOICE_LABEL pool stays bound even after codexRoutePools is remapped.
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"official": "pool-a", "route-b": "pool-c"}},
        preferences.session_choice(owner)["revision"],
    )
    conv_admitted = Conversation(
        id="conv-admitted",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-admitted",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-b/model-x",
        reported_model="model-x",
        labels={
            CHOICE_LABEL: '{"pool":"pool-b","model":"route-b/model-x"}',
            SLOT_LABEL: f"admitted@{HOST}",
        },
    )
    admitted_payload = service.payload(conv_admitted)
    assert admitted_payload["agents"]["codex"]["pool"] == "pool-b"
    assert admitted_payload["agents"]["codex"]["state"] == "ok"

    # 6. Storage outage stays storage_unavailable on every pool and harness entry.
    monkeypatch.setattr(service, "_hydrate", lambda _owner, **_kw: False)
    outage_payload = service.payload(conv_bare_report)
    assert outage_payload["agents"]["codex"]["reason"] == "storage_unavailable"
    assert outage_payload["harnesses"]["codex-native"]["reason"] == "storage_unavailable"
    assert all(
        entry["reason"] == "storage_unavailable"
        for entry in outage_payload["harnesses"]["codex-native"]["pools"].values()
    )


def test_codex_overview_and_empty_route_map_isolate_external_pools(db_uri, monkeypatch):
    from omnigent.server.session_choice import CHOICE_LABEL, SLOT_LABEL
    from omnigent.stores.conversation_store import Conversation

    now = time.time()
    owner = RESERVED_USER_LOCAL
    conversations = SqlAlchemyConversationStore(db_uri)
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"official": "pool-a", "route-b": "pool-b"}},
        preferences.session_choice(owner)["revision"],
    )
    service = AgentQuotaService(conversations, None, preferences, None, None)
    # External router pool reported at now-30 with healthy 20% usage; official
    # native Codex reported newer at now-10 with 98% usage.
    service.report_account(
        owner,
        "pool-b",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now - 30,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": now + 600_000,
                    }
                ],
            }
        ),
        now=now - 30,
    )
    service.report(
        owner,
        HOST,
        "codex",
        {
            "captured_at": now - 10,
            "windows": [
                {
                    "label": "7d",
                    "used_percent": 98,
                    "duration_mins": 10080,
                    "resets_at": now + 600_000,
                }
            ],
        },
        now=now - 10,
    )

    # 1. Settings overview / meters never merges newer native Codex into pool-b.
    overview = service.overview(owner, now=now)
    by_id = {acct.id: acct for acct in overview.accounts}
    assert by_id["pool-b"].windows[0].percent_used == 20
    assert by_id["pool-b"].state == "ok"

    # 2. External route mapped to "codex" without "official" never inherits native Codex.
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"route-b": "codex"}},
        preferences.session_choice(owner)["revision"],
    )
    conv_ext = Conversation(
        id="conv-ext-codex",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-ext-codex",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-b/model-x",
    )
    ext_payload = service.payload(conv_ext)
    assert ext_payload["agents"]["codex"]["pool"] == "codex"
    assert ext_payload["agents"]["codex"]["state"] == "unknown"
    assert ext_payload["agents"]["codex"]["reason"] == "no_report"

    # 3. Newer empty official report overrides an older retained display snapshot.
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"official": "pool-a", "route-b": "pool-b"}},
        preferences.session_choice(owner)["revision"],
    )
    service.report(
        owner,
        HOST,
        "codex",
        {"captured_at": now, "windows": []},
        now=now,
    )
    conv_official = Conversation(
        id="conv-official-empty",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-official-empty",
        host_id=HOST,
        harness_override="codex-native",
        model_override="model-x",
    )
    official_payload = service.payload(conv_official)
    assert official_payload["agents"]["codex"]["state"] == "unknown"
    assert official_payload["agents"]["codex"]["reason"] == "empty_report"

    # 4. Clearing codexRoutePools still keeps external sessions and saved bindings isolated.
    service.report(
        owner,
        HOST,
        "codex",
        {
            "captured_at": now + 1,
            "windows": [
                {
                    "label": "7d",
                    "used_percent": 98,
                    "duration_mins": 10080,
                    "resets_at": now + 600_000,
                }
            ],
        },
        now=now + 1,
    )
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {}},
        preferences.session_choice(owner)["revision"],
    )
    unmapped_after_clear = service.payload(conv_ext)
    assert unmapped_after_clear["agents"]["codex"]["state"] == "unknown"
    assert unmapped_after_clear["agents"]["codex"]["reason"] == "no_report"

    conv_saved = Conversation(
        id="conv-saved-after-clear",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-saved-after-clear",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-b/model-x",
        reported_model="model-x",
        labels={
            CHOICE_LABEL: '{"pool":"pool-b","model":"route-b/model-x"}',
            SLOT_LABEL: f"admitted@{HOST}",
        },
    )
    saved_after_clear = service.payload(conv_saved)
    assert saved_after_clear["agents"]["codex"]["state"] == "ok"

    line = service.context_line(service.context(conv_saved))
    assert "codex: ok" in line
    assert "codex: low" not in line

    # 6. Empty-map admitted external session keeps native harness row even if pool-b is newer.
    assert saved_after_clear["harnesses"]["codex-native"]["state"] == "low"
    service.report_account(
        owner,
        "pool-b",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 2,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": now + 600_000,
                    }
                ],
            }
        ),
        now=now + 2,
    )
    saved_newer_external = service.payload(conv_saved)
    assert saved_newer_external["agents"]["codex"]["state"] == "ok"
    assert saved_newer_external["harnesses"]["codex-native"]["state"] == "low"

    # 7. Empty-map plain model_override does not mask a route-qualified reported_model.
    conv_masked = Conversation(
        id="conv-masked-route",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-masked-route",
        host_id=HOST,
        harness_override="codex-native",
        model_override="model-x",
        reported_model="route-b/model-x",
    )
    masked_payload = service.payload(conv_masked)
    assert masked_payload["agents"]["codex"]["state"] == "unknown"
    assert masked_payload["agents"]["codex"]["reason"] == "no_report"

    # 8. Unlabeled plain-model Codex session matching a configured link uses that link's meter.
    preferences.replace_session_choice(
        owner,
        {
            "codexRoutePools": {"official": "pool-a", "route-b": "pool-b"},
            "presets": [
                {
                    "id": "p1",
                    "name": "P1",
                    "links": [{"agent": "codex-native", "model": "model-x", "meter": "pool-b"}],
                }
            ],
        },
        preferences.session_choice(owner)["revision"],
    )
    conv_linked_plain = Conversation(
        id="conv-linked-plain",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-linked-plain",
        host_id=HOST,
        agent_id="codex-native",
        harness_override="codex-native",
        model_override="model-x",
    )
    linked_payload = service.payload(conv_linked_plain)
    assert linked_payload["agents"]["codex"]["pool"] == "pool-b"
    assert linked_payload["agents"]["codex"]["state"] == "ok"

    # 9. Literal "codex" external pool collision with both native (98%) and external (20%) reports.
    service.delete_account(owner, "pool-b")
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"route-b": "codex"}},
        preferences.session_choice(owner)["revision"],
    )
    service.report_account(
        owner,
        "codex",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 2,
                "fresh_until": now + 900,
                "status": "available",
                "product": "codex",
                "windows": [
                    {
                        "id": "7d",
                        "kind": "weekly",
                        "percent_used": 20.0,
                        "window_minutes": 10080,
                        "resets_at": now + 600_000,
                    }
                ],
            }
        ),
        now=now + 2,
    )
    collision_overview = service.overview(owner, now=now + 3)
    collision_tiles = {acct.id: acct for acct in collision_overview.accounts}
    assert collision_tiles["codex"].kind == "account"
    assert collision_tiles["codex"].windows[0].percent_used == 20.0
    assert collision_tiles["native:codex"].kind == "native"
    assert collision_tiles["native:codex"].windows[0].percent_used == 98.0

    collision_native = service.payload(conv_official)
    assert collision_native["agents"]["codex"]["pool"] == "native:codex"
    assert collision_native["agents"]["codex"]["state"] == "low"
    collision_routed = service.payload(conv_ext)
    assert collision_routed["agents"]["codex"]["pool"] == "codex"
    assert collision_routed["agents"]["codex"]["state"] == "ok"

    # 10. Synthetic native ID stays disjoint even if another route maps to "native:codex".
    preferences.replace_session_choice(
        owner,
        {"codexRoutePools": {"route-b": "codex", "route-c": "native:codex"}},
        preferences.session_choice(owner)["revision"],
    )
    conv_route_c = Conversation(
        id="conv-route-c",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-route-c",
        host_id=HOST,
        harness_override="codex-native",
        model_override="route-c/model-x",
    )
    route_c_payload = service.payload(conv_route_c)
    assert route_c_payload["agents"]["codex"]["pool"] == "native:codex"
    assert route_c_payload["agents"]["codex"]["state"] == "unknown"
    assert route_c_payload["agents"]["codex"]["reason"] == "no_report"
    disjoint_native = service.payload(conv_official)
    assert disjoint_native["agents"]["codex"]["pool"] == "native:codex:2"
    assert disjoint_native["agents"]["codex"]["state"] == "low"

    # 11. Host-specific link lookup never borrows another host's meter.
    host_b = "b" * 32
    preferences.replace_session_choice(
        owner,
        {
            "codexRoutePools": {"official": "pool-a", "route-b": "pool-b"},
            "workTypes": [{"id": "w", "label": "Work"}],
            "hosts": {
                HOST: {
                    "w": [
                        [
                            {
                                "links": [
                                    {
                                        "agent": "codex-native",
                                        "model": "model-x",
                                        "meter": "pool-b",
                                    }
                                ]
                            }
                        ]
                    ]
                },
                host_b: {
                    "w": [
                        [
                            {
                                "links": [
                                    {
                                        "agent": "codex-native",
                                        "model": "model-x",
                                        "meter": "pool-a",
                                    }
                                ]
                            }
                        ]
                    ]
                },
            },
        },
        preferences.session_choice(owner)["revision"],
    )
    conv_host_b = Conversation(
        id="conv-host-b",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-host-b",
        host_id=host_b,
        agent_id="codex-native",
        harness_override="codex-native",
        model_override="model-x",
    )
    host_b_payload = service.payload(conv_host_b)
    assert host_b_payload["agents"]["codex"]["pool"] == "pool-a"

    # 12. An unmetered host row never suppresses a matching shared preset's meter.
    preferences.replace_session_choice(
        owner,
        {
            "codexRoutePools": {"official": "pool-a", "route-b": "codex"},
            "presets": [
                {
                    "id": "shared",
                    "name": "Shared",
                    "links": [{"agent": "codex-native", "model": "model-x", "meter": "codex"}],
                }
            ],
            "workTypes": [{"id": "w", "label": "Work"}],
            "hosts": {
                HOST: {"w": [[{"links": [{"agent": "codex-native", "model": "model-x"}]}]]},
            },
        },
        preferences.session_choice(owner)["revision"],
    )
    conv_preset_fallback = Conversation(
        id="conv-preset-fallback",
        created_at=int(now),
        updated_at=int(now),
        root_conversation_id="conv-preset-fallback",
        host_id=HOST,
        agent_id="codex-native",
        harness_override="codex-native",
        model_override="model-x",
    )
    preset_fallback_payload = service.payload(conv_preset_fallback)
    assert preset_fallback_payload["agents"]["codex"]["pool"] == "codex"
    assert preset_fallback_payload["agents"]["codex"]["state"] == "ok"


def test_agent_quota_payload_reports_paused_entries_and_agent_overrides(service):
    from omnigent.server.session_choice import PAUSED_REASON

    conv = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    owner = service.context(conv).owner_id
    settings = {
        "enabled": True,
        "schemaVersion": 2,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": "p",
                "name": "P",
                "links": [
                    {"agent": "codex-native", "model": "m-open"},
                    {"agent": "pi", "model": "kimi"},
                ],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": "codex-native", "model": "m-open"},
                                {"agent": "pi", "model": "kimi"},
                            ]
                        }
                    ]
                ]
            }
        },
        "limitRules": [
            {"id": "pause-pi", "agent": "pi", "maxRunning": 0},
            {"id": "pause-codex", "agent": "codex-native", "maxRunning": 0},
            {
                "id": "open-codex-model",
                "agent": "codex-native",
                "model": "m-open",
                "maxRunning": 2,
            },
        ],
    }
    service.preferences.replace_session_choice(
        owner, settings, service.preferences.session_choice(owner)["revision"]
    )
    sc = service.payload(conv, requester_id=owner)["session_choice"]
    assert sc["paused_agents"]["pi"] == {"paused": True, "paused_reason": PAUSED_REASON}
    assert sc["paused_agents"]["codex-native"] == {
        "paused_except_models": ["m-open"],
        "paused_reason": PAUSED_REASON,
    }
    assert {entry["ruleId"] for entry in sc["paused"]} == {"pause-pi", "pause-codex"}

    shared_viewer_sc = service.payload(conv, requester_id="other@example.test")["session_choice"]
    assert "paused" not in shared_viewer_sc
    assert "paused_agents" not in shared_viewer_sc


def test_pool_scope_validation_and_resolution_order():
    from pydantic import ValidationError

    from omnigent.server.agent_quota import resolve_pool_scope
    from omnigent.server.session_choice import SessionChoice, TileLimits
    from omnigent.usage.contract import AccountGroupSection, GroupMember, PoolScope

    shared = PoolScope(mode="shared")
    excl_hds = PoolScope(mode="exclusive", host_id="hds")
    assert shared.mode == "shared" and shared.host_id is None
    assert excl_hds.mode == "exclusive" and excl_hds.host_id == "hds"

    with pytest.raises(ValidationError):
        PoolScope(mode="exclusive")
    with pytest.raises(ValidationError):
        PoolScope(mode="shared", host_id="tmb")

    group_shared = AccountGroupSection(
        members=[GroupMember(account_id="codex-pro")],
        scope=shared,
    )
    settings_excl = SessionChoice(limits={"codex-pro": TileLimits(scope=excl_hds)})
    assert (
        resolve_pool_scope(
            "codex-pro",
            settings_excl,
            group_shared,
            {"host_id": "tmb"},
        )
        == excl_hds
    )
    assert resolve_pool_scope("codex-pro", None, group_shared, {"host_id": "tmb"}) == shared
    assert resolve_pool_scope("codex-pro", None, None, {"host_id": "tmb"}) == PoolScope(
        mode="exclusive", host_id="tmb"
    )


def test_pool_readings_isolates_unannotated_native_and_respects_scope(service):
    from omnigent.usage.contract import AccountGroupSection, GroupMember, PoolScope

    other_host = "22222222222222222222222222222222"
    service.note_reading(
        OWNER,
        HOST,
        "codex",
        {
            "captured_at": NOW,
            "limits": [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 100.0,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 3600,
                        }
                    ],
                }
            ],
        },
        now=NOW,
    )
    # HDS has no native codex reading -> unannotated pool must stay isolated (unknown), never 100%.
    hds_unannotated = service.pool_readings(QuotaContext(OWNER, other_host), now=NOW)
    assert hds_unannotated["codex"].state == "unknown"

    # Annotate combined pool official-shared as PoolScope(mode="shared") backed by codex-pro.
    service.report_account(
        OWNER,
        "codex-pro",
        usage_report(
            account_product="codex",
            host_id=HOST,
            observed_at=NOW,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 30.0,
                    "window_minutes": 10_080,
                    "resets_at": NOW + 4 * 86400,
                }
            ],
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "official-shared",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            product="codex",
            account_group=AccountGroupSection(
                members=[GroupMember(account_id="codex-pro")],
                pick="codex-pro",
                scope=PoolScope(mode="shared"),
            ),
        ),
        now=NOW,
    )
    hds_shared = service.pool_readings(QuotaContext(OWNER, other_host), now=NOW)
    assert hds_shared["official-shared"].source_host == HOST
    assert hds_shared["official-shared"].windows[0].percent_used == pytest.approx(30.0)

    # Exclusive limit scope stays hidden from non-owning host and unknown without own reading.
    service.preferences.replace_session_choice(
        OWNER,
        {
            "enabled": True,
            "schemaVersion": 2,
            "limitRules": [],
            "limits": {
                "official-shared": {"scope": {"mode": "exclusive", "hostId": other_host}},
            },
        },
        service.preferences.session_choice(OWNER)["revision"],
    )
    tmb_after_excl = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW)
    assert "official-shared" not in tmb_after_excl
    hds_after_excl = service.pool_readings(QuotaContext(OWNER, other_host), now=NOW)
    assert hds_after_excl["official-shared"].state == "unknown"
    assert hds_after_excl["official-shared"].windows == []


def test_reported_account_native_fallback_requires_official_route(service):
    import json

    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW - 3600,
            fresh_until=NOW - 1800,
            product="codex",
            windows=[
                {
                    "id": "5h",
                    "kind": "session",
                    "percent_used": 90.0,
                    "window_minutes": 300,
                    "resets_at": NOW + 3600,
                }
            ],
        ),
        now=NOW - 3600,
    )
    service.note_reading(
        OWNER,
        HOST,
        "codex",
        {
            "captured_at": NOW,
            "limits": [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": 25.0,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 3600,
                        }
                    ],
                }
            ],
        },
        now=NOW,
    )

    proxied = service.resolve_quota_view(
        OWNER,
        "codex-pro",
        json.dumps({"host_id": HOST, "product": "codex", "endpoint": "ep-relay"}),
        NOW,
    )
    assert proxied is not None
    assert proxied.freshness != "fresh"
    assert proxied.windows[0].percent_used == pytest.approx(90.0)

    official = service.resolve_quota_view(
        OWNER,
        "codex-pro",
        json.dumps({"host_id": HOST, "product": "codex"}),
        NOW,
    )
    assert official is not None
    assert official.freshness == "fresh"
    assert official.windows[0].percent_used == pytest.approx(25.0)


def test_native_windows_annotates_codex_spark_and_claude_weekly_model():
    from omnigent.server.agent_quota import _native_windows

    codex_snap = {
        "captured_at": NOW,
        "limits": [
            {
                "limit_id": "codex",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 12,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 3600,
                    }
                ],
            },
            {
                "limit_id": "codex_spark",
                "windows": [
                    {
                        "kind": "primary",
                        "used_percent": 90,
                        "window_duration_mins": 300,
                        "resets_at": NOW + 3600,
                    }
                ],
            },
        ],
    }
    c_windows = _native_windows(codex_snap, "codex")
    by_id = {w.id: w for w in c_windows}
    assert by_id["codex-primary"].models is None
    assert by_id["codex_spark-primary"].models == ["codex-spark", "codex_spark"]

    claude_snap = {
        "captured_at": NOW,
        "windows": [
            {
                "id": "sonnet-wk",
                "label": "Sonnet",
                "kind": "weekly_model",
                "used_percent": 20,
                "duration_mins": 10080,
            },
            {
                "id": "custom-wk",
                "label": "Fable",
                "kind": "weekly_model",
                "used_percent": 10,
                "duration_mins": 10080,
            },
        ],
    }
    cl_windows = _native_windows(claude_snap, "claude")
    cl_by_id = {w.id: w for w in cl_windows}
    assert cl_by_id["sonnet-wk"].models == ["claude-sonnet"]
    assert cl_by_id["custom-wk"].models is None


def test_codex_quota_uses_reported_endpoints_not_pool_labels(db_uri, monkeypatch):
    from types import SimpleNamespace

    from omnigent.server.session_choice import ChoiceRequest, Link, Row, SessionChoice
    from omnigent.server.session_choice_runtime import with_resolved_quotas
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.routes import HarnessRoutes

    service = service_with_store(db_uri)
    now = time.time()
    primary, reviewer = "ep-111111111111", "ep-222222222222"
    for name, endpoint in (("main", primary), ("review", reviewer)):
        service.report_account(
            OWNER,
            name,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": now,
                    "source": "router",
                    "product": "codex",
                    "host_id": HOST,
                    "route": {"product": "codex", "host_id": HOST, "endpoint": endpoint},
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
    settings = SessionChoice.model_validate(
        {"codexRoutePools": {"cxrouter": "pool-a", "unknown": reviewer}}
    )
    app = SimpleNamespace(state=SimpleNamespace(agent_quota_service=service))
    queries = []
    resolve = service.resolve_quotas_batch

    def capture(owner, batch, *args, **kwargs):
        queries.extend(batch)
        return resolve(owner, batch, *args, **kwargs)

    monkeypatch.setattr(service, "resolve_quotas_batch", capture)
    for providers, expected in (
        ({"openai": primary, "review": reviewer}, None),
        ({"openai": reviewer, "cxrouter": primary, "review": reviewer}, primary),
    ):
        queries.clear()
        request = ChoiceRequest(
            OWNER,
            HOST,
            preview=True,
            products={"agent": "codex"},
            host_routes={"codex": HarnessRoutes("openai", providers)},
        )
        resolved = with_resolved_quotas(
            app,
            settings,
            request,
            {},
            now,
            extra_links=[
                Link(agent="agent", model=f"{prefix}/model")
                for prefix in ("cxrouter", "unknown", "review")
            ],
        )
        assert queries[0]["pool"] == "pool-a"
        assert [q["endpoint"] for q in queries] == [expected, None, reviewer]
        results = resolved.quota_resolutions
        assert results["agent", "cxrouter/model"].matched_claim == (expected is not None)
        assert not results["agent", "unknown/model"].matched_claim
        assert results["agent", "review/model"].matched_claim

    # Release uses the queued endpoint even if the same candidate now routes
    # elsewhere. A live pool resembling an endpoint is still only a pool.
    queued = Link(agent="agent", model="cxrouter/model")
    legacy = Link(agent="agent", model="unknown/model")
    settings = settings.model_copy(
        update={
            "hosts": {HOST: {"work": ((Row(links=(queued.model_copy(),)),),)}},
            "codex_route_pools": {"cxrouter": primary, "unknown": reviewer},
        }
    )
    for link, provider in ((queued, primary), (legacy, reviewer)):
        object.__setattr__(link, "_bound_pool", "pool-a")
        object.__setattr__(link, "_bound_routes", (f'["{HOST}", "agent", "{provider}"]',))
    request = ChoiceRequest(
        OWNER,
        HOST,
        preview=True,
        products={"agent": "codex"},
        host_routes={"codex": HarnessRoutes("openai", {"cxrouter": reviewer})},
    )
    released = with_resolved_quotas(
        app,
        settings,
        request,
        {},
        now,
        extra_links=(queued, legacy),
        saved_route=queued._bound_routes[0],
    )
    main = released.quota_resolutions["agent", "cxrouter/model"]
    assert main.matched_claim and main.view is not None and main.view.id == "main"
    assert not released.quota_resolutions["agent", "unknown/model"].matched_claim


def test_resolve_quota_route_model_adapter_precedence_and_hold_recovery(db_uri):
    import json

    from omnigent.host.frames import AntigravityUsageBuckets
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    service = service_with_store(db_uri)
    now = time.time()
    # Native QTA-009 probes on host TMB
    service.note_antigravity_usage(
        OWNER,
        HOST,
        AntigravityUsageBuckets.model_validate(
            {
                "gemini": {
                    "5h": {"percent_used": 15.0, "resets_at": now + 3600},
                },
                "claude-gpt": {
                    "5h": {"percent_used": 88.0, "resets_at": now + 7200},
                },
            }
        ),
    )
    # Without router groups, single user reads QTA-009 native probe by bucket/model.
    native_res = service.resolve_quota(
        OWNER,
        "gemini",
        route=None,
        now=now,
        host_id=HOST,
        product="antigravity",
        is_launcher=True,
        is_official=True,
        model="gemini-3-pro",
    )
    assert native_res.view is not None
    assert native_res.view.kind == "native"
    assert native_res.matched_claim is False
    assert native_res.view.windows[0].remaining_pct == pytest.approx(85.0)

    # Add router-declared gemini group (without route claim yet) + native QTA-009 -> router wins.
    service.report_account(
        OWNER,
        "gw-gem-1",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "ag-router",
                "windows": [
                    {
                        "id": "5h",
                        "kind": "session",
                        "percent_used": 45.0,
                        "window_minutes": 300,
                        "resets_at": now + 1800,
                    }
                ],
            }
        ),
        now=now,
    )
    service.report_account(
        OWNER,
        "gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "ag-router",
                "product": "antigravity",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "gw-gem-1"}],
                    "pick": "gw-gem-1",
                    "bucket": "gemini",
                },
            }
        ),
        now=now,
    )
    grp_no_claim = service.resolve_quota(
        OWNER,
        "gemini",
        route=None,
        now=now,
        host_id=HOST,
        product="antigravity",
        is_launcher=True,
        model="gemini-3-pro",
    )
    assert grp_no_claim.view is not None
    assert grp_no_claim.view.id == "gemini"
    assert grp_no_claim.view.group is not None
    assert grp_no_claim.matched_claim is False
    assert grp_no_claim.claim_source == "router"

    # Now add explicit RouteClaim on gemini (bucket gemini-) vs claude-gpt (catch-all)
    # and verify RouteHold recovery ONLY when fresh router claim has usable > 0.
    holds = RouteHolds()
    route_key = json.dumps([HOST, "ag", "launcher"])
    holds.record(
        OWNER,
        RouteHold(
            route=route_key,
            state="limited",
            until=now + 600,
            probe_after=now + 600,
            code="relay_limit",
            observed_at=now - 30,
        ),
        store=service.snapshot_store,
    )
    # RouteClaim arrives later (observed_at > hold.observed_at) with available pick -> clears hold.
    service.report_account(
        OWNER,
        "gemini",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now + 5,
                "source": "ag-router",
                "product": "antigravity",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "gw-gem-1"}],
                    "pick": "gw-gem-1",
                    "bucket": "gemini",
                },
                "route": {
                    "product": "antigravity",
                    "host_id": HOST,
                    "launcher": True,
                    "models": ["gemini-"],
                },
            }
        ),
        now=now + 5,
    )
    claimed_res = service.resolve_quota(
        OWNER,
        "claude-gpt",
        route=route_key,
        now=now + 5,
        product="antigravity",
        model="gemini-3-pro",
        is_launcher=True,
        route_holds=holds,
    )
    assert claimed_res.matched_claim is True
    assert claimed_res.claim_source == "router"
    assert claimed_res.view is not None and claimed_res.view.id == "gemini"
    assert claimed_res.hold_state == "cleared"

    # Only limited/relay_limit holds clear on a fresh router claim.
    for blocked_state, blocked_code in (
        ("limited", "provider_quota_reached"),
        ("limited", "provider_rate_limit"),
        ("limited", "rate_limit"),
        ("limited", None),
        ("stopped", "billing_disabled"),
    ):
        other_route = json.dumps([HOST, "ag", f"launcher-{blocked_code or 'none'}"])
        holds.record(
            OWNER,
            RouteHold(
                route=other_route,
                state=blocked_state,
                until=now + 600 if blocked_state == "limited" else None,
                probe_after=now + 600 if blocked_state == "limited" else None,
                code=blocked_code,
                observed_at=now - 30,
            ),
            store=service.snapshot_store,
        )
        blocked_res = service.resolve_quota(
            OWNER,
            "claude-gpt",
            other_route,
            now + 6,
            product="antigravity",
            model="gemini-3-pro",
            is_launcher=True,
            route_holds=holds,
        )
        assert blocked_res.hold_state == "active", (blocked_state, blocked_code)
        still = holds.get(OWNER, other_route)
        assert still is not None and still.blocks(now + 6)


@pytest.mark.asyncio
async def test_agent_quota_payload_pool_state_visibility_and_context_line_group_summary(
    request, db_uri
):
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.usage.contract import UsageReportV2

    app = request.getfixturevalue("auth_app")
    service = app.state.agent_quota_service
    service.preferences = SqlAlchemyUserPreferencesStore(db_uri)
    app.state.user_preferences_store = service.preferences
    _make_user(db_uri, OWNER, is_admin=False)
    reader = "reader@example.test"
    _make_user(db_uri, reader, is_admin=False)
    service.host_store.upsert_on_connect(HOST, "TMB", OWNER)
    root = service.conversations.create_conversation(host_id=HOST, workspace="/opt/work/project")
    service.permissions.grant(OWNER, root.id, 4)
    service.permissions.grant(reader, root.id, 1)

    now = time.time()
    service.report_account(
        OWNER,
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
    service.report_account(
        OWNER,
        "codex-router",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": now,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {
                    "members": [{"account_id": "codex-pro"}],
                    "pick": "codex-pro",
                },
            }
        ),
        now=now,
    )
    service.preferences.replace_session_choice(
        OWNER,
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                HOST: {
                    "work": [[{"links": [{"agent": "codex", "meter": "codex-router"}]}]],
                }
            },
            "limitRules": [],
            "codexRoutePools": {"official": "codex-router"},
        },
        service.preferences.session_choice(OWNER)["revision"],
    )
    service.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(
                owner=OWNER,
                hello=SimpleNamespace(capabilities=(), codex_rate_limits=None),
                codex_relay_route=(
                    time.monotonic(),
                    LiveRoute("official", ("official", "krill"), now),
                ),
            )
            if hid == HOST
            else None
        )
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        owner_resp = await client.get(
            f"/v1/sessions/{root.id}/agent-quota", headers=_headers(OWNER)
        )
        assert owner_resp.status_code == 200, owner_resp.text
        owner_data = owner_resp.json()
        assert owner_data["session_choice"]["pools"] == ["codex-router"]
        owner_ps = owner_data["session_choice"]["pool_state"]
        assert any(
            e["pool"] == "codex-router"
            and e["group"] is not None
            and e["group"]["pick"] == "codex-pro"
            for e in owner_ps
        )
        assert owner_data["harnesses"]["codex"]["pools"]["codex-router"]["routes"] == ["official"]

        reader_resp = await client.get(
            f"/v1/sessions/{root.id}/agent-quota", headers=_headers(reader)
        )
        assert reader_resp.status_code == 200, reader_resp.text
        reader_data = reader_resp.json()
        reader_ps = reader_data["session_choice"]["pool_state"]
        assert any(
            e["pool"] == "codex-router" and e["group"] is None and e["live_route"] is None
            for e in reader_ps
        )
        assert "routes" not in reader_data["harnesses"]["codex"]["pools"]["codex-router"]

    ctx_line = service.context_line(QuotaContext(OWNER, HOST))
    assert "codex-pro 1/1" in ctx_line


def test_f1_windowless_cost_and_relay_rows_attach_under_parent_without_cap_or_overview(
    db_uri, monkeypatch
):
    from pydantic import ValidationError

    from omnigent.server.agent_quota import UsagePoolRelationError
    from omnigent.stores.usage_hours_store import UsageHoursStore
    from omnigent.stores.usage_pool_store import UsagePoolStore
    from omnigent.usage.contract import ActivityEntryV2, PoolRelationClaim

    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    monkeypatch.setattr("omnigent.stores.usage_hours_store.now_epoch", lambda: NOW)
    service = service_with_store(db_uri)
    service.hours_store = UsageHoursStore(db_uri)
    service.pool_store = UsagePoolStore(db_uri)
    service.usage_enabled = True
    hour = (NOW // 3600) * 3600
    for idx in range(31):
        service.report_account(
            OWNER,
            f"acct-{idx:02d}",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW,
        )
    service.report_account(
        OWNER,
        "codex-pro",
        UsageReportV2.model_validate(
            usage_report(account_product="codex").stored() | {"schema_version": 2}
        ),
        now=NOW,
    )
    # Attachments with no windows/balances/group/route must not consume or fail the 32 cap.
    service.report_account(
        OWNER,
        "codex-relay-official",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            source_type="relay",
            parent_account_id="codex-pro",
            activity=[
                ActivityEntryV2(
                    hour=hour,
                    model="gpt-5",
                    tokens=250,
                    requests=5,
                    failed=0,
                    cost_usd=1.25,
                    cost_basis="metered",
                )
            ],
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "gw-eb88",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            source="list_cost",
            pool_relation=PoolRelationClaim(
                parent_account_id="codex-pro",
                pool_id="source:codex-pro",
                channel="list_cost",
                effective_from_hour=hour,
            ),
            activity=[
                ActivityEntryV2(
                    hour=hour,
                    model="gpt-5",
                    tokens=0,
                    cost_usd=4.5,
                    cost_basis="list",
                )
            ],
        ),
        now=NOW,
    )
    service.report_account(
        OWNER,
        "gw-a55d",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            source="metered_cost",
            source_type="metered",
            parent_account_id="codex-pro",
            activity=[
                ActivityEntryV2(
                    hour=hour,
                    model="gpt-5",
                    tokens=50,
                    requests=1,
                    failed=0,
                    cost_usd=0.75,
                    cost_basis="metered",
                )
            ],
        ),
        now=NOW,
    )
    with pytest.raises(UsageAccountLimitError):
        service.report_account(
            OWNER,
            "extra-quota",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW,
        )
    with pytest.raises(ValidationError):
        UsageReportV2(
            schema_version=2,
            observed_at=NOW,
            parent_account_id="other",
            pool_relation=PoolRelationClaim(
                parent_account_id="codex-pro",
                pool_id="source:codex-pro",
                channel="usage",
                effective_from_hour=hour,
            ),
        )
    with pytest.raises(UsagePoolRelationError):
        service.report_account(
            OWNER,
            "codex-pro",
            UsageReportV2(schema_version=2, observed_at=NOW, parent_account_id="codex-pro"),
            now=NOW,
        )

    ov_ids = {item.id for item in service.overview(OWNER, now=NOW).accounts}
    assert "codex-pro" in ov_ids
    assert {"codex-relay-official", "gw-eb88", "gw-a55d"}.isdisjoint(ov_ids)

    act = service.activity(OWNER, range_key="h24", account="codex-pro", now=NOW)
    assert len(act["accounts"]) == 1
    totals = act["accounts"][0]["totals"]
    assert totals["tokens"] == 300
    assert totals["requests"] == 6
    assert totals["cost_usd"] == 6.5
    assert totals["metered"]["cost_usd"] == 2.0


async def test_f3_and_f6_archived_cards_and_legacy_rows_exit_main_table_keeping_history(
    db_uri, monkeypatch
):
    from datetime import UTC, datetime

    from omnigent.stores.usage_hours_store import UsageHoursStore
    from omnigent.usage.contract import ActivityEntryV2

    owner = RESERVED_USER_LOCAL
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    monkeypatch.setattr("omnigent.stores.usage_hours_store.now_epoch", lambda: NOW)
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW + 15)
    service = service_with_store(db_uri)
    service.hours_store = UsageHoursStore(db_uri)
    service.usage_enabled = True
    hour = (NOW // 3600) * 3600
    card_a = "gw-" + "a" * 28
    card_b = "gw-" + "b" * 28
    legacy_silent = "gw-" + "1454" + "0" * 24

    for idx in range(28):
        service.report_account(
            owner,
            f"filler-{idx:02d}",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW,
        )
    # Two Krill cards with start dates in display_name + one krill group + one silent legacy row.
    for cid, label in ((card_a, "尊享月卡 (2026-11-01)"), (card_b, "尊享月卡 (2026-12-01)")):
        service.report_account(
            owner,
            cid,
            UsageReportV2(
                schema_version=2,
                observed_at=NOW,
                fresh_until=NOW + 3600,
                source="krill",
                display_name=label,
                windows=[
                    {
                        "id": "card",
                        "kind": "weekly",
                        "percent_used": 10.0,
                        "resets_at": NOW + 86400,
                    }
                ],
                activity=[ActivityEntryV2(hour=hour, model="gpt-5", tokens=120, cost_usd=1.0)],
            ),
            now=NOW,
        )
    service.report_account(
        owner,
        "krill",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "source": "krill",
                "product": "codex",
                "account_group": {
                    "members": [{"account_id": card_a}, {"account_id": card_b}],
                    "pick": card_b,
                },
            }
        ),
        now=NOW,
    )
    old_ts = datetime(2026, 1, 1, tzinfo=UTC).timestamp() if NOW > 10**9 else NOW - 20 * 86400
    service.report_account(
        owner,
        legacy_silent,
        UsageReportV2(
            schema_version=2,
            observed_at=old_ts,
            windows=[{"id": "weekly", "kind": "weekly", "percent_used": 50.0}],
            activity=[ActivityEntryV2(hour=hour, model="gpt-5", tokens=80, cost_usd=0.5)],
        ),
        now=old_ts,
    )

    # F3: Explicit exit signal status="archived" archives expired card_a immediately
    # without touching hours_store history, excluding it from cap and krill group counts.
    service.report_account(
        owner,
        card_a,
        UsageReportV2(schema_version=2, observed_at=NOW + 10, status="archived"),
        now=NOW + 10,
    )
    # Cap now has a freed slot for a new card_c despite 28 fillers + card_b + krill.
    card_c = "gw-" + "c" * 28
    service.report_account(
        owner,
        card_c,
        UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
        now=NOW + 11,
    )

    # F6: HTTP POST archives legacy silent row without deleting DB hours.
    app = FastAPI()
    app.include_router(
        create_agent_quota_router(service, auth_provider=None, host_store=None), prefix="/v1"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        arch = await client.post(
            f"/v1/me/usage/accounts/{legacy_silent}/archive?reason=legacy_silent"
        )
        assert arch.status_code == 204
        assert (
            await client.post("/v1/me/usage/accounts/no-such-account/archive")
        ).status_code == 404

        default_resp = await client.get("/v1/me/usage")
        assert default_resp.status_code == 200
        default_accts = default_resp.json()["accounts"]
        default_ids = {item["id"] for item in default_accts}
        assert {card_a, legacy_silent}.isdisjoint(default_ids)
        assert {card_b, "krill"}.issubset(default_ids)
        krill_tile = next(item for item in default_accts if item["id"] == "krill")
        assert krill_tile["group"]["total"] == 1
        assert krill_tile["group"]["usable"] == 1
        card_b_tile = next(item for item in default_accts if item["id"] == card_b)
        assert card_b_tile["display_name"] == "尊享月卡 (2026-12-01)"

        archived_resp = await client.get("/v1/me/usage?include_archived=true")
        assert archived_resp.status_code == 200
        by_id = {item["id"]: item for item in archived_resp.json()["accounts"]}
        assert by_id[card_a]["state"] == "archived"
        assert by_id[legacy_silent]["state"] == "archived"

    assert len(service.hours_store.read(owner, hour, hour + 3600, card_a)) == 1
    assert len(service.hours_store.read(owner, hour, hour + 3600, legacy_silent)) == 1


def test_f4_and_f5_claude_product_merge_and_generic_router_group(db_uri, monkeypatch):
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW + 70)
    service = service_with_store(db_uri)
    service.note_claude_usage(
        OWNER,
        HOST,
        {
            "schema_version": 1,
            "observed_at": NOW + 10,
            "status": "available",
            "windows": [
                {
                    "id": "5h",
                    "kind": "session",
                    "label": "5h",
                    "percent_used": 20.0,
                    "window_minutes": 300,
                    "resets_at": NOW + 3600,
                },
                {
                    "id": "7d",
                    "kind": "weekly",
                    "label": "7d",
                    "percent_used": 35.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 4 * 86400,
                },
                {
                    "id": "7d-sonnet",
                    "kind": "weekly_model",
                    "label": "Sonnet",
                    "percent_used": 50.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 4 * 86400,
                },
            ],
        },
        now=NOW + 10,
    )
    # Metadata/empty-window pusher declaration after statusline keeps merging native frames.
    service.report_account(
        OWNER,
        "claude-max",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 60,
            fresh_until=NOW + 3600,
            product="claude",
            source_type="subscription",
            display_name="Claude Max",
            host_id=HOST,
            windows=[],
        ),
        now=NOW + 60,
    )

    ov = service.overview(OWNER, now=NOW + 60)
    ov_ids = {item.id for item in ov.accounts}
    assert "claude" not in ov_ids
    claude_tile = next(item for item in ov.accounts if item.id == "claude-max")
    assert claude_tile.display_name == "Claude Max"
    assert claude_tile.state == "ok"
    assert {w.id for w in claude_tile.windows} >= {"5h", "7d", "7d-sonnet"}

    tmb_claude = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW + 60)["claude-max"]
    assert {w.id for w in tmb_claude.windows} >= {"5h", "7d"}
    resolved_claude = service.resolve_quota(
        OWNER, "claude-max", None, NOW + 60, host_id=HOST, product="claude"
    )
    assert resolved_claude.view is not None and resolved_claude.view.id == "claude-max"
    assert any(w.id == "7d" and w.remaining_pct == 65.0 for w in resolved_claude.view.windows)

    # F5: Generic router group (pi-tmb) over LiteLLM members evaluates all members and switches.
    service.report_account(
        OWNER,
        "cc-hotmail",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 60,
            fresh_until=NOW + 3600,
            product="openai",
            host_id=HOST,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 25.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 86400,
                }
            ],
        ),
        now=NOW + 60,
    )
    service.report_account(
        OWNER,
        "cc-gmail",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 60,
            fresh_until=NOW + 3600,
            product="openai",
            host_id=HOST,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 10.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 3 * 86400,
                }
            ],
        ),
        now=NOW + 60,
    )
    service.report_account(
        OWNER,
        "pi-tmb",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 60,
                "fresh_until": NOW + 3600,
                "source": "litellm",
                "product": "openai",
                "host_id": HOST,
                "account_group": {
                    "bucket": "pi-tmb",
                    "members": [
                        {"account_id": "cc-hotmail"},
                        {"account_id": "cc-gmail"},
                    ],
                    "pick": "cc-hotmail",
                },
            }
        ),
        now=NOW + 60,
    )
    ov_pi = service.overview(OWNER, now=NOW + 60)
    pi_tile = next(item for item in ov_pi.accounts if item.id == "pi-tmb")
    assert pi_tile.group is not None
    assert pi_tile.group.total == 2 and pi_tile.group.usable == 2
    assert pi_tile.group.pick == "cc-hotmail"
    hotmail_tile = next(item for item in ov_pi.accounts if item.id == "cc-hotmail")
    assert hotmail_tile.member_of == ["pi-tmb"]

    # When cc-hotmail hits 100%, pi-tmb immediately flips pick to cc-gmail (1/2 usable).
    service.report_account(
        OWNER,
        "cc-hotmail",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 70,
            fresh_until=NOW + 3600,
            product="openai",
            host_id=HOST,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 100.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 86400,
                }
            ],
        ),
        now=NOW + 70,
    )
    ctx_line = service.context_line(QuotaContext(OWNER, HOST))
    pi_after = service.pool_readings(QuotaContext(OWNER, HOST), now=NOW + 70)["pi-tmb"]
    assert pi_after.group is not None
    assert pi_after.group.usable == 1 and pi_after.group.total == 2
    assert pi_after.group.pick == "cc-gmail"
    assert pi_after.group.pick_disagrees is True
    assert pi_after.group.pick_source == "soonest_reset"
    assert "[pi-tmb: cc-gmail 1/2]" in ctx_line


async def test_round1_fixes_host_validation_archival_safety_f1_parent_and_claude_harness(
    db_uri, monkeypatch
):
    from omnigent.server.agent_quota import UsagePoolRelationError
    from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
    from omnigent.server.session_choice import TileLimits
    from omnigent.usage.contract import PoolScope

    owner = OWNER
    other_user = "stranger@example.test"
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    monkeypatch.setattr("omnigent.server.agent_quota.time.time", lambda: NOW + 20)
    app = FastAPI()
    service = service_with_store(db_uri)
    service.usage_enabled = True
    conv_store = service.conversations
    perm_store = SqlAlchemyPermissionStore(db_uri)
    perm_store.ensure_user(owner)
    perm_store.ensure_user(other_user)
    host_store = HostStore(db_uri)
    owned_host = "b" * 32
    foreign_host = "c" * 32
    host_store.upsert_on_connect(owned_host, "Owned", owner)
    host_store.upsert_on_connect(foreign_host, "Foreign", other_user)
    service.host_store = host_store
    service.permissions = perm_store
    provider = UnifiedAuthProvider(source="header", local_single_user=False)
    app.include_router(
        create_agent_quota_router(service, auth_provider=provider, host_store=host_store),
        prefix="/v1",
    )

    # 1. Host ownership checks all declared host fields on PUT.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for bad_payload in (
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "antigravity",
                "host_id": owned_host,
                "route": {"product": "antigravity", "host_ids": [owned_host, foreign_host]},
            },
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "antigravity",
                "host_id": owned_host,
                "account_group": {
                    "hosts": [owned_host, foreign_host],
                    "members": [{"account_id": "m1"}],
                },
            },
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "antigravity",
                "host_id": owned_host,
                "account_group": {
                    "host_picks": {foreign_host: "m1"},
                    "members": [{"account_id": "m1"}],
                },
            },
            {
                "schema_version": 2,
                "observed_at": NOW,
                "product": "antigravity",
                "host_id": owned_host,
                "account_group": {
                    "scope": {"mode": "exclusive", "hostId": foreign_host},
                    "members": [{"account_id": "m1"}],
                },
            },
        ):
            bad = await client.put(
                "/v1/me/usage/accounts/ag-bad", json=bad_payload, headers=_headers(owner)
            )
            assert bad.status_code == 404, bad.text

    # 2. Archival atomicity: failed snapshot write leaves in-memory state active;
    #    archived route claims never match; reactivation enforces active cap.
    for idx in range(31):
        service.report_account(
            owner,
            f"cap-{idx:02d}",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW,
        )
    service.report_account(
        owner,
        "routed-acct",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW,
                "fresh_until": NOW + 3600,
                "product": "codex",
                "host_id": owned_host,
                "windows": usage_report().stored()["windows"],
                "route": {"product": "codex", "host_id": owned_host},
            }
        ),
        now=NOW,
    )
    orig_write = service.snapshot_store.write

    def boom_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service.snapshot_store, "write", boom_write)
    with pytest.raises(OSError, match="disk full"):
        service.archive_account(owner, "routed-acct", now=NOW + 5)
    monkeypatch.setattr(service.snapshot_store, "write", orig_write)
    assert any(item.id == "routed-acct" for item in service.overview(owner, now=NOW + 5).accounts)

    assert service.archive_account(owner, "routed-acct", now=NOW + 6) is True
    assert (
        service.resolve_quota(
            owner, "routed-acct", None, NOW + 7, host_id=owned_host, product="codex"
        ).matched_claim
        is False
    )

    service.report_account(
        owner,
        "cap-31",
        UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
        now=NOW + 8,
    )
    with pytest.raises(UsageAccountLimitError):
        service.report_account(
            owner,
            "routed-acct",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW + 9,
        )

    # 3. F1: parent_account_id validates parent existence.
    with pytest.raises(UsagePoolRelationError):
        service.report_account(
            owner,
            "orphan-relay",
            UsageReportV2(
                schema_version=2,
                observed_at=NOW + 10,
                source_type="relay",
                parent_account_id="does-not-exist",
            ),
            now=NOW + 10,
        )

    # 4. F4 + M7: note_claude_usage surfaces in harnesses["claude"] for that host only,
    #    and session_quota passes live choice_state (running/cooldowns) into pool_state.
    service.note_claude_usage(
        owner,
        owned_host,
        {
            "schema_version": 1,
            "observed_at": NOW + 10,
            "status": "available",
            "windows": [
                {
                    "id": "7d",
                    "kind": "weekly",
                    "label": "7d",
                    "percent_used": 30.0,
                    "window_minutes": 10080,
                    "resets_at": NOW + 86400,
                }
            ],
        },
        now=NOW + 10,
    )
    from omnigent.server.session_choice import SessionChoice, state_for

    service.preferences.replace_session_choice(
        owner,
        SessionChoice(
            enabled=True,
            limits={"claude": TileLimits()},
        ).model_dump(by_alias=True, exclude_none=True),
        service.preferences.session_choice(owner)["revision"],
    )
    root_owned = conv_store.create_conversation(
        title="owned", host_id=owned_host, workspace="/opt/work/project", project_id=None
    )
    perm_store.grant(owner, root_owned.id, LEVEL_OWNER)
    owned_payload = service.payload(root_owned, requester_id=owner, choice_state=state_for(app))
    assert owned_payload["agents"]["claude"]["state"] == "ok"

    other_owned = conv_store.create_conversation(
        title="other", host_id=foreign_host, workspace="/opt/work/project", project_id=None
    )
    perm_store.grant(owner, other_owned.id, LEVEL_OWNER)
    other_payload = service.payload(other_owned, requester_id=owner, choice_state=state_for(app))
    assert other_payload["agents"]["claude"]["state"] == "unknown"

    # 5. F2 section-host provenance + F4 legacy claude row hiding with history preserved.
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "64")
    second_owned_host = "d" * 32
    host_store.upsert_on_connect(second_owned_host, "Second Owned", owner)
    service.report_account(
        owner,
        "scoped-win-acct",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 11,
                "fresh_until": NOW + 3600,
                "product": "codex",
                "host_id": owned_host,
                "windows": usage_report().stored()["windows"],
            }
        ),
        now=NOW + 11,
    )
    service.report_account(
        owner,
        "scoped-win-acct",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 12,
                "host_id": second_owned_host,
            }
        ),
        now=NOW + 12,
    )
    assert (
        service.resolve_quota(
            owner,
            "scoped-win-acct",
            None,
            NOW + 12,
            host_id=owned_host,
        ).view
        is not None
    )
    assert (
        service.resolve_quota(
            owner,
            "scoped-win-acct",
            None,
            NOW + 12,
            host_id=second_owned_host,
        ).view
        is None
    )

    service.report_account(
        owner,
        "claude",
        UsageReportV2.model_validate(
            usage_report().stored() | {"schema_version": 2, "product": "claude"}
        ),
        now=NOW + 11,
    )
    service.report_account(
        owner,
        "claude-max",
        UsageReportV2.model_validate(
            usage_report().stored() | {"schema_version": 2, "product": "claude"}
        ),
        now=NOW + 12,
    )
    active_ids = {acct.id for acct in service.overview(owner, now=NOW + 12).accounts}
    assert "claude-max" in active_ids and "claude" not in active_ids
    with_history_ids = {
        acct.id for acct in service.overview(owner, now=NOW + 12, include_archived=True).accounts
    }
    assert "claude" in with_history_ids
    _ = PoolScope(mode="shared")


@pytest.mark.asyncio
async def test_round2_fixes_router_pick_archival_cap_and_cycle(db_uri, monkeypatch):
    from omnigent.server.agent_quota import UsagePoolRelationError
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    owner = OWNER
    service = service_with_store(db_uri)
    service.usage_enabled = True
    host_store = HostStore(db_uri)
    host_id = "e" * 32
    host_store.upsert_on_connect(host_id, "Owned", owner)
    service.host_store = host_store

    # 1. Item 4 & 7: Router claim with pick=None cannot clear hold; archived member is disabled.
    service.report_account(
        owner,
        "arch-mem",
        UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
        now=NOW,
    )
    service.report_account(
        owner,
        "healthy-mem",
        UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
        now=NOW,
    )
    assert service.archive_account(owner, "arch-mem", now=NOW + 1) is True
    route_str = f'["{host_id}", "codex-native", "cxrouter"]'
    holds = RouteHolds()
    holds.record(
        owner,
        RouteHold(
            route=route_str,
            state="limited",
            code="relay_limit",
            observed_at=NOW + 2,
            until=NOW + 600,
        ),
        service.snapshot_store,
    )
    service.report_account(
        owner,
        "router-nopick",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": NOW + 5,
                "fresh_until": NOW + 3600,
                "source": "cx-router",
                "product": "codex",
                "host_id": host_id,
                "account_group": {
                    "members": [{"account_id": "arch-mem"}, {"account_id": "healthy-mem"}],
                    "pick": "arch-mem",
                },
                "route": {"product": "codex", "host_id": host_id, "model_prefixes": ["cxrouter"]},
            }
        ),
        now=NOW + 5,
    )
    res_no_pick = service.resolve_quota(
        owner,
        "router-nopick",
        route_str,
        NOW + 6,
        host_id=host_id,
        product="codex",
        model="cxrouter/gpt-5",
        route_holds=holds,
    )
    assert res_no_pick.view is not None and res_no_pick.view.group is not None
    assert res_no_pick.view.group.pick == "healthy-mem"
    assert res_no_pick.view.group.pick_disagrees is True
    assert res_no_pick.hold_state == "active"

    # 2. Item 9: Snapshot failure during archive writes no durable archived event.
    before_events = len(service.event_store.read_events(owner)) if service.event_store else 0

    def boom_snapshot(*args, **kwargs):
        raise OSError("snapshot boom")

    monkeypatch.setattr(service.snapshot_store, "write", boom_snapshot)
    with pytest.raises(OSError, match="snapshot boom"):
        service.archive_account(owner, "healthy-mem", now=NOW + 7)
    monkeypatch.undo()
    if service.event_store:
        assert len(service.event_store.read_events(owner)) == before_events

    # 3. Item 8: Reactivating archived row with retained windows hits cap even without windows.
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "32")
    for idx in range(30):
        service.report_account(
            owner,
            f"cap-extra-{idx:02d}",
            UsageReportV2.model_validate(usage_report().stored() | {"schema_version": 2}),
            now=NOW + 7,
        )
    with pytest.raises(UsageAccountLimitError):
        service.report_account(
            owner,
            "arch-mem",
            UsageReportV2(
                schema_version=2,
                observed_at=NOW + 8,
                status="available",
                parent_account_id="healthy-mem",
            ),
            now=NOW + 8,
        )

    # 4. Item 10: Mixed top-level parent_account_id and pool_relation cycle raises relation error.
    monkeypatch.setenv("OMNIGENT_USAGE_MAX_ACTIVE_ACCOUNTS", "64")
    service.report_account(
        owner,
        "mix-parent",
        UsageReportV2(schema_version=2, observed_at=NOW + 9, windows=[]),
        now=NOW + 9,
    )
    service.report_account(
        owner,
        "mix-child",
        UsageReportV2(
            schema_version=2,
            observed_at=NOW + 10,
            source_type="relay",
            parent_account_id="mix-parent",
        ),
        now=NOW + 10,
    )
    with pytest.raises(UsagePoolRelationError):
        service.report_account(
            owner,
            "mix-parent",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW + 11,
                    "pool_relation": {
                        "parent_account_id": "mix-child",
                        "pool_id": "pool",
                        "channel": "metered_cost",
                        "effective_from_hour": 3600,
                    },
                }
            ),
            now=NOW + 11,
        )


def test_codex_footer_orders_group_changes_without_borrowing_other_hosts(service):
    from unittest.mock import patch

    other = "b" * 32
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"r": "router"}, "limits": {"router": {"scope": {"mode": "shared"}}}},
        service.preferences.session_choice(OWNER)["revision"],
    )

    def publish(offset, pick, *, missing=False, **fields):
        members = [
            {
                "inline_id": member,
                "windows": []
                if missing and member == "y"
                else [
                    {
                        "id": "5h",
                        "kind": "other",
                        "percent_used": used,
                        "window_minutes": 300,
                        "resets_at": NOW + 14000,
                    }
                ],
            }
            for member, used in [("x", 20), ("y", 70)]
        ]
        group = (
            {
                "members": members,
                "hosts": [HOST, other],
                "pick": pick,
                "host_picks": {HOST: pick, other: "y" if pick == "x" else "x"},
            }
            if pick
            else None
        )
        service.report_account(
            OWNER,
            "router",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW + offset,
                    "product": "codex",
                    "account_group": group,
                    **fields,
                }
            ),
            now=NOW + 10,
        )

    samples = []

    def read(host):
        response = service.codex_rate_limits_for_session(
            owner_id=OWNER, host_id=host, model="r/model", now=NOW + 20
        )
        if "group_observed_at" in response:
            samples.append(response["group_snapshot_at"])
        limits = response["provider_usage_limits"]
        used = limits["windows"][0]["used_percent"] if limits else None
        return response.get("group_observed_at"), used

    publish(0, "y")
    publish(-1, "x")
    assert read(HOST) == (NOW, 70)
    assert read(other) == (NOW, 20)
    assert read("c" * 32) == (None, None)
    publish(0, "x")
    assert read(HOST) == (NOW, 20)
    assert samples[-1] > samples[0]
    resolve = service._resolve_quota_snapshot

    def clear_before_projection(*args, **kwargs):
        publish(1, None)
        return resolve(*args, **kwargs)

    with patch.object(service, "_resolve_quota_snapshot", clear_before_projection):
        assert read(HOST) == (NOW + 1, None)
    publish(1, "y")
    assert read(HOST) == (NOW + 1, None)
    publish(2, "y", missing=True)
    assert read(HOST) == (NOW + 2, None)
    assert read(other) == (NOW + 2, 20)
    publish(3, "y")
    assert read(HOST) == (NOW + 3, 70)

    def replace_with_other_host(*args, **kwargs):
        publish(
            4,
            None,
            host_id=other,
            status="available",
            windows=[
                {
                    "id": "5h",
                    "kind": "session",
                    "percent_used": 33,
                    "window_minutes": 300,
                    "resets_at": NOW + 14000,
                }
            ],
        )
        return resolve(*args, **kwargs)

    with patch.object(service, "_resolve_quota_snapshot", replace_with_other_host):
        assert read(HOST) == (None, None)
    assert read(HOST) == (None, None)
    assert read(other) == (NOW + 4, 33)


def test_codex_footer_keeps_group_order_when_native_wins(db_uri):
    service = service_with_store(db_uri)
    service.preferences.replace_session_choice(
        OWNER,
        {"codexRoutePools": {"official": "router"}},
        service.preferences.session_choice(OWNER)["revision"],
    )
    _report_codex_member(service, "member", observed_at=NOW, percent_used=70)
    _report_group_and_route(service, "router", "member", observed_at=NOW + 50)

    def read(offset):
        return service.codex_rate_limits_for_session(
            owner_id=OWNER,
            host_id=HOST,
            model="model",
            native_snapshot={
                "captured_at": NOW + offset,
                "limits": [
                    {
                        "limit_id": "codex",
                        "windows": [
                            {"kind": "primary", "used_percent": 20, "window_duration_mins": 300}
                        ],
                    }
                ],
            },
            now=NOW + 60,
        )

    member = read(-10)
    assert member["provider_usage_limits"]["windows"][0]["used_percent"] == 70
    for offset in (25, 51):
        native = read(offset)
        assert native["rate_limits"]["captured_at"] == NOW + offset
        assert native["group_observed_at"] == member["group_observed_at"] == NOW + 50
        assert native["group_snapshot_at"] > member["group_snapshot_at"]

    _report_codex_member(service, "member", observed_at=NOW + 54, percent_used=35)
    latest = read(51)
    assert latest["provider_usage_limits"]["windows"][0]["used_percent"] == 35
    assert latest["group_snapshot_at"] > native["group_snapshot_at"]


def test_pool_readings_delegates_through_overview_with_host_and_settings(db_uri, monkeypatch):
    service = service_with_store(db_uri)
    service.report_account(
        OWNER,
        "acc-deleg",
        usage_report(account_product="codex", observed_at=NOW),
        now=NOW,
    )
    calls: list[dict[str, object]] = []
    original = service.overview

    def spy_overview(owner: str, **kwargs: object):
        calls.append({"owner": owner, **kwargs})
        return original(owner, **kwargs)

    monkeypatch.setattr(service, "overview", spy_overview)
    from omnigent.server.session_choice import SessionChoice

    custom_settings = SessionChoice()
    readings = service.pool_readings(
        QuotaContext(OWNER, "host-x"), now=NOW, settings=custom_settings
    )
    assert "acc-deleg" in readings
    assert len(calls) == 1
    assert calls[0]["owner"] == OWNER
    assert calls[0]["host_id"] == "host-x"
    assert calls[0]["settings"] is not None
    assert calls[0]["include_marks"] is False


def _report_group_and_route(
    service: AgentQuotaService,
    group_id: str,
    member_id: str,
    *,
    observed_at: float,
    route_observed_at: float | None = None,
    host_id: str = HOST,
    endpoint: str | None = None,
    model_prefixes: list[str] | None = None,
    launcher: bool = False,
    route_fresh_until: float | None = None,
    group_fresh_until: float | None = None,
    pick: str | None = None,
    include_pick: bool = True,
    host_picks: dict[str, str] | None = None,
    members: list[dict[str, object]] | None = None,
    source: str = "cx-router",
) -> None:
    route_ts = observed_at if route_observed_at is None else route_observed_at
    group_body: dict[str, object] = {
        "members": members if members is not None else [{"account_id": member_id}],
        "bucket": "pool-a",
    }
    if include_pick:
        group_body["pick"] = member_id if pick is None else pick
    if host_picks is not None:
        group_body["host_picks"] = host_picks
    service.report_account(
        OWNER,
        group_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": observed_at,
                "fresh_until": (
                    observed_at + 600 if group_fresh_until is None else group_fresh_until
                ),
                "source": source,
                "product": "codex",
                "host_id": host_id,
                "account_group": group_body,
            }
        ),
        now=observed_at,
    )
    route_claim: dict[str, object] = {
        "product": "codex",
        "host_id": host_id,
        "launcher": launcher,
    }
    if endpoint is not None:
        route_claim["endpoint"] = endpoint
    if model_prefixes is not None:
        route_claim["model_prefixes"] = model_prefixes
    service.report_account(
        OWNER,
        group_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": route_ts,
                "fresh_until": route_ts + 600 if route_fresh_until is None else route_fresh_until,
                "source": source,
                "product": "codex",
                "host_id": host_id,
                "route": route_claim,
            }
        ),
        now=route_ts,
    )


def _report_codex_member(
    service: AgentQuotaService,
    account_id: str,
    *,
    observed_at: float,
    percent_used: float = 10.0,
    fresh_until: float | None = None,
    host_id: str = HOST,
) -> None:
    service.report_account(
        OWNER,
        account_id,
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": observed_at,
                "fresh_until": observed_at + 3600 if fresh_until is None else fresh_until,
                "source": "pool-a",
                "product": "codex",
                "host_id": host_id,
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


def test_exact_endpoint_pin_precedence_and_no_prefix_clear(tmp_path):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    ep_other = "ep-333333333333"
    route_pinned = json.dumps([HOST, "codex-native", ep_other])
    service = service_with_store(f"sqlite:///{tmp_path / 'one.db'}")
    holds = RouteHolds()
    holds.record(
        OWNER,
        RouteHold(
            route=route_pinned,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        service.snapshot_store,
    )
    # Older exact-endpoint claim with exhausted member outranks newer prefix claim.
    _report_codex_member(service, "m-ep-empty", observed_at=t0 + 5, percent_used=100.0)
    _report_group_and_route(
        service,
        "grp-ep-pin",
        "m-ep-empty",
        observed_at=t0 + 5,
        endpoint=ep_other,
        source="pin-router",
    )
    _report_codex_member(service, "m-prefix-ok", observed_at=t0 + 15, percent_used=10.0)
    _report_group_and_route(
        service,
        "grp-prefix",
        "m-prefix-ok",
        observed_at=t0 + 15,
        model_prefixes=["cxrouter"],
        source="prefix-router",
    )
    pinned = service.resolve_quota(
        OWNER,
        "pool-a",
        route_pinned,
        t0 + 20,
        host_id=HOST,
        product="codex",
        endpoint=ep_other,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=holds,
    )
    assert pinned.view is not None and pinned.view.id == "grp-ep-pin"
    assert pinned.hold_state == "active"

    # Even with no exact-endpoint claim, a pinned endpoint rejects prefix-only recovery.
    service2 = service_with_store(f"sqlite:///{tmp_path / 'two.db'}")
    holds2 = RouteHolds()
    route_ep = json.dumps([HOST, "codex-native", "ep-222222222222"])
    holds2.record(
        OWNER,
        RouteHold(
            route=route_ep,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        service2.snapshot_store,
    )
    _report_codex_member(service2, "m-ok", observed_at=t0 + 10)
    _report_group_and_route(
        service2,
        "grp-prefix-only",
        "m-ok",
        observed_at=t0 + 10,
        model_prefixes=["cxrouter"],
    )
    blocked = service2.resolve_quota(
        OWNER,
        "pool-a",
        route_ep,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint="ep-222222222222",
        infer_endpoint=False,
        require_exact_endpoint_for_clear=True,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=holds2,
    )
    assert blocked.matched_claim is True
    assert blocked.hold_state == "active"
    still = holds2.get(OWNER, route_ep)
    assert still is not None and still.blocks(t0 + 15)


def test_relay_limit_clear_preserves_reserves_scoped_rules_floors_and_pause(tmp_path):
    import json

    from omnigent.server.session_choice import FloorOff, SessionChoice
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])

    def setup(name: str, percent_used: float = 90.0):
        svc = service_with_store(f"sqlite:///{tmp_path / f'{name}.db'}")
        h = RouteHolds()
        h.record(
            OWNER,
            RouteHold(
                route=route,
                state="limited",
                until=t0 + 600,
                code="relay_limit",
                observed_at=t0,
            ),
            svc.snapshot_store,
        )
        _report_codex_member(svc, "m-low", observed_at=t0 + 10, percent_used=percent_used)
        _report_group_and_route(
            svc, "grp-cx", "m-low", observed_at=t0 + 10, model_prefixes=["cxrouter"]
        )
        return svc, h

    # Pool-level stopPct blocks clearing.
    svc, h = setup("stop", 90.0)
    stop_limit = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "7d", "stopPct": 20}}
    )
    res_stop = svc.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": stop_limit},
        route_holds=h,
    )
    assert res_stop.hold_state == "active"

    # Pool-level warn pct blocks normal admission, respects reserve_exempt and user_named.
    warn_limit = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "7d", "pct": 20}, "reserveExempt": ["urgent"]}
    )
    svc_w, h_w = setup("warn", 85.0)
    res_warn = svc_w.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": warn_limit},
        work_type_id="work",
        route_holds=h_w,
    )
    assert res_warn.hold_state == "active"
    res_exempt = svc_w.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": warn_limit},
        work_type_id="urgent",
        route_holds=h_w,
    )
    assert res_exempt.hold_state == "cleared"

    svc_u, h_u = setup("named", 85.0)
    res_named = svc_u.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": warn_limit},
        user_named=True,
        route_holds=h_u,
    )
    assert res_named.hold_state == "cleared"

    # Manual floor_off on picked member releases pool stop line.
    svc_f, h_f = setup("floor", 90.0)
    res_floor = svc_f.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": stop_limit},
        member_floors={"m-low": FloorOff(until="manual")},
        route_holds=h_f,
    )
    assert res_floor.hold_state == "cleared"

    # Schema-v2 scoped limitRules stopPct protects hold even without member_limits entry.
    svc_v2, h_v2 = setup("v2", 90.0)
    v2_settings = SessionChoice.model_validate(
        {
            "schemaVersion": 2,
            "enabled": True,
            "limitRules": [
                {
                    "id": "rule-stop",
                    "agent": "codex-native",
                    "host": HOST,
                    "model": "cxrouter/model",
                    "reserve": {"mode": "total", "window": "7d", "stopPct": 20},
                }
            ],
        }
    )
    svc_v2.preferences.replace_session_choice(
        OWNER,
        v2_settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        svc_v2.preferences.session_choice(OWNER)["revision"],
    )
    res_v2 = svc_v2.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=h_v2,
    )
    assert res_v2.hold_state == "active"

    # Paused maxRunning=0 limit prevents clearing.
    svc_p, h_p = setup("paused", 10.0)
    paused_limit = TileLimits.model_validate({"maxRunning": 0})
    res_paused = svc_p.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        member_limits={"pool-a": paused_limit},
        route_holds=h_p,
    )
    assert res_paused.hold_state == "active"


def test_relay_limit_clear_requires_fresh_group_and_member_chain(tmp_path):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])

    def resolve_with(service: AgentQuotaService, holds: RouteHolds, eval_ts: float):
        return service.resolve_quota(
            OWNER,
            "pool-a",
            route,
            eval_ts,
            host_id=HOST,
            product="codex",
            endpoint=None,
            infer_endpoint=False,
            is_launcher=False,
            model="cxrouter/model",
            route_holds=holds,
        )

    def new_hold(service: AgentQuotaService) -> RouteHolds:
        h = RouteHolds()
        h.record(
            OWNER,
            RouteHold(
                route=route,
                state="limited",
                until=t0 + 600,
                code="relay_limit",
                observed_at=t0,
            ),
            service.snapshot_store,
        )
        return h

    # 7a: stale both (pre-hold group and equal-ts route)
    s7a = service_with_store(f"sqlite:///{tmp_path / 's7a.db'}")
    h7a = new_hold(s7a)
    _report_codex_member(s7a, "m-ok", observed_at=t0 - 5)
    _report_group_and_route(
        s7a,
        "grp-cx",
        "m-ok",
        observed_at=t0 - 5,
        route_observed_at=t0,
        model_prefixes=["cxrouter"],
    )
    assert resolve_with(s7a, h7a, t0 + 10).hold_state == "active"

    # 7b: route refreshed post-hold, account_group still pre-hold within fresh_until
    s7b = service_with_store(f"sqlite:///{tmp_path / 's7b.db'}")
    h7b = new_hold(s7b)
    _report_codex_member(s7b, "m-ok", observed_at=t0 - 10)
    _report_group_and_route(
        s7b,
        "grp-cx",
        "m-ok",
        observed_at=t0 - 10,
        route_observed_at=t0 + 10,
        group_fresh_until=t0 + 590,
        route_fresh_until=t0 + 610,
        model_prefixes=["cxrouter"],
    )
    assert resolve_with(s7b, h7b, t0 + 15).hold_state == "active"

    # 7c: both expired at eval_ts
    s7c = service_with_store(f"sqlite:///{tmp_path / 's7c.db'}")
    h7c = new_hold(s7c)
    _report_codex_member(s7c, "m-ok", observed_at=t0 + 10)
    _report_group_and_route(
        s7c,
        "grp-cx",
        "m-ok",
        observed_at=t0 + 10,
        group_fresh_until=t0 + 20,
        route_fresh_until=t0 + 20,
        model_prefixes=["cxrouter"],
    )
    assert resolve_with(s7c, h7c, t0 + 25).hold_state == "active"

    # Fresh route with expired group
    sg = service_with_store(f"sqlite:///{tmp_path / 'sg.db'}")
    hg = new_hold(sg)
    _report_codex_member(sg, "m-ok", observed_at=t0 + 10)
    _report_group_and_route(
        sg,
        "grp-cx",
        "m-ok",
        observed_at=t0 + 10,
        route_observed_at=t0 + 15,
        group_fresh_until=t0 + 20,
        route_fresh_until=t0 + 615,
        model_prefixes=["cxrouter"],
    )
    assert resolve_with(sg, hg, t0 + 25).hold_state == "active"

    # Fresh group with expired leaf member
    sm = service_with_store(f"sqlite:///{tmp_path / 'sm.db'}")
    hm = new_hold(sm)
    _report_codex_member(sm, "m-ok", observed_at=t0 + 10, fresh_until=t0 + 20)
    _report_group_and_route(
        sm,
        "grp-cx",
        "m-ok",
        observed_at=t0 + 10,
        group_fresh_until=t0 + 610,
        route_fresh_until=t0 + 610,
        model_prefixes=["cxrouter"],
    )
    assert resolve_with(sm, hm, t0 + 25).hold_state == "active"

    # Nested group with pre-hold inner account_group
    sn = service_with_store(f"sqlite:///{tmp_path / 'sn.db'}")
    hn = new_hold(sn)
    _report_codex_member(sn, "m-ok", observed_at=t0 + 10)
    sn.report_account(
        OWNER,
        "inner-grp",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 - 5,
                "fresh_until": t0 + 595,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {"members": [{"account_id": "m-ok"}], "pick": "m-ok"},
            }
        ),
        now=t0 - 5,
    )
    _report_group_and_route(
        sn, "outer-grp", "inner-grp", observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )
    assert resolve_with(sn, hn, t0 + 15).hold_state == "active"


@pytest.mark.parametrize(
    "case",
    [
        "8a_pick_none",
        "8a_route_none",
        "8a_member_unavailable",
        "8b_old_route_newer_group",
        "8b_unavailable_after_active",
        "8b_unavailable_after_prehold",
        "8c_sibling_open_alias",
        "8c_inline_closed_plus_open_shared",
        "8c_unscoped_newer_open_host",
        "8d_wire_pick_none",
        "8d_flat_picked_elapsed",
        "8d_nested_picked_elapsed",
        "8d_host_pick_elapsed",
        "8d_nested_pick_none",
        "8e_revoke_route_only",
        "8e_revoke_both",
        "8e_revoke_group_only",
    ],
)
def test_relay_limit_clear_rejects_negative_families_8a_to_8e(db_uri, case: str):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])
    service = service_with_store(db_uri)
    holds = RouteHolds()
    holds.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        service.snapshot_store,
    )
    eval_ts = t0 + 20

    if case.startswith("8a_"):
        _report_codex_member(service, "m-ok", observed_at=t0 + 10)
        if case == "8a_pick_none":
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                include_pick=False,
                model_prefixes=["cxrouter"],
            )
        elif case == "8a_route_none":
            _report_group_and_route(
                service, "grp-cx", "m-ok", observed_at=t0 + 5, model_prefixes=["cxrouter"]
            )
            service.report_account(
                OWNER,
                "grp-cx",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 10,
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": HOST,
                        "route": None,
                    }
                ),
                now=t0 + 10,
            )
        else:
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                members=[{"account_id": "m-ok", "available": False}],
                model_prefixes=["cxrouter"],
            )
    elif case.startswith("8b_"):
        if case == "8b_old_route_newer_group":
            _report_codex_member(service, "m-ok", observed_at=t0 + 10)
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                route_observed_at=t0 - 10,
                route_fresh_until=t0 + 590,
                model_prefixes=["cxrouter"],
            )
        elif case == "8b_unavailable_after_active":
            _report_codex_member(service, "m-ok", observed_at=t0 + 10)
            _report_group_and_route(
                service, "grp-cx", "m-ok", observed_at=t0 + 10, model_prefixes=["cxrouter"]
            )
            service.report_account(
                OWNER,
                "grp-cx",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 15,
                        "status": "unavailable",
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": HOST,
                    }
                ),
                now=t0 + 15,
            )
        else:
            _report_codex_member(service, "m-ok", observed_at=t0 - 10)
            _report_group_and_route(
                service, "grp-cx", "m-ok", observed_at=t0 - 10, model_prefixes=["cxrouter"]
            )
            service.report_account(
                OWNER,
                "grp-cx",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 10,
                        "status": "unavailable",
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": HOST,
                    }
                ),
                now=t0 + 10,
            )
    elif case.startswith("8c_"):
        _report_codex_member(service, "acct-shared", observed_at=t0 + 10)
        if case == "8c_sibling_open_alias":
            _report_group_and_route(
                service,
                "grp-open",
                "acct-shared",
                observed_at=t0 + 10,
                model_prefixes=["openalias"],
                source="open-router",
            )
            _report_group_and_route(
                service,
                "grp-cx",
                "acct-shared",
                observed_at=t0 + 10,
                include_pick=False,
                members=[{"account_id": "acct-shared", "available": True}],
                model_prefixes=["cxrouter"],
            )
        elif case == "8c_inline_closed_plus_open_shared":
            _report_group_and_route(
                service,
                "grp-cx",
                "alias-closed",
                observed_at=t0 + 10,
                pick="alias-closed",
                members=[
                    {"inline_id": "alias-closed", "available": False},
                    {"account_id": "acct-shared", "available": True},
                ],
                model_prefixes=["cxrouter"],
            )
        else:
            _report_group_and_route(
                service,
                "grp-open-host",
                "acct-shared",
                observed_at=t0 + 15,
                model_prefixes=None,
                source="open-router",
            )
            _report_group_and_route(
                service,
                "grp-cx",
                "acct-shared",
                observed_at=t0 + 10,
                include_pick=False,
                members=[{"account_id": "acct-shared", "available": True}],
                model_prefixes=["cxrouter"],
            )
    elif case.startswith("8d_"):
        _report_codex_member(service, "m-ok", observed_at=t0 + 10)
        closed_elapsed = [{"account_id": "m-ok", "available": False, "available_at": t0 + 15}]
        if case == "8d_wire_pick_none":
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                include_pick=False,
                members=closed_elapsed,
                model_prefixes=["cxrouter"],
            )
        elif case == "8d_flat_picked_elapsed":
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                pick="m-ok",
                members=closed_elapsed,
                model_prefixes=["cxrouter"],
            )
        elif case == "8d_host_pick_elapsed":
            _report_group_and_route(
                service,
                "grp-cx",
                "m-ok",
                observed_at=t0 + 10,
                include_pick=False,
                host_picks={HOST: "m-ok"},
                members=closed_elapsed,
                model_prefixes=["cxrouter"],
            )
        elif case == "8d_nested_pick_none":
            service.report_account(
                OWNER,
                "inner-grp",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 10,
                        "fresh_until": t0 + 610,
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": HOST,
                        "account_group": {"members": [{"account_id": "m-ok"}]},
                    }
                ),
                now=t0 + 10,
            )
            _report_group_and_route(
                service, "grp-cx", "inner-grp", observed_at=t0 + 10, model_prefixes=["cxrouter"]
            )
        else:
            service.report_account(
                OWNER,
                "inner-grp",
                UsageReportV2.model_validate(
                    {
                        "schema_version": 2,
                        "observed_at": t0 + 10,
                        "fresh_until": t0 + 610,
                        "source": "cx-router",
                        "product": "codex",
                        "host_id": HOST,
                        "account_group": {"members": closed_elapsed, "pick": "m-ok"},
                    }
                ),
                now=t0 + 10,
            )
            _report_group_and_route(
                service, "grp-cx", "inner-grp", observed_at=t0 + 10, model_prefixes=["cxrouter"]
            )
    else:
        _report_codex_member(service, "m-ok", observed_at=t0 + 10)
        _report_group_and_route(
            service, "grp-cx", "m-ok", observed_at=t0 + 10, model_prefixes=["cxrouter"]
        )
        revoke: dict[str, object] = {
            "schema_version": 2,
            "observed_at": t0 + 20,
            "source": "cx-router",
            "product": "codex",
            "host_id": HOST,
        }
        if case in {"8e_revoke_route_only", "8e_revoke_both"}:
            revoke["route"] = None
        if case in {"8e_revoke_group_only", "8e_revoke_both"}:
            revoke["account_group"] = None
        service.report_account(OWNER, "grp-cx", UsageReportV2.model_validate(revoke), now=t0 + 20)
        eval_ts = t0 + 25
        if case in {"8e_revoke_route_only", "8e_revoke_both"}:
            for ts in (t0 + 10, t0 + 20):
                replay: dict[str, object] = {
                    "schema_version": 2,
                    "observed_at": ts,
                    "fresh_until": ts + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": HOST,
                    "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["cxrouter"]},
                }
                if case == "8e_revoke_both":
                    replay["account_group"] = {"members": [{"account_id": "m-ok"}], "pick": "m-ok"}
                out = service.report_account(
                    OWNER, "grp-cx", UsageReportV2.model_validate(replay), now=t0 + 26
                )
                assert out is not None and "route" in out.older_sections
                if case == "8e_revoke_both":
                    assert "account_group" in out.older_sections

    res = service.resolve_quota(
        OWNER,
        "pool-a",
        route,
        eval_ts,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=holds,
    )
    assert res.hold_state == "active"
    hold = holds.get(OWNER, route)
    assert hold is not None and hold.blocks(eval_ts)


def test_unavailable_then_empty_available_stays_active_until_full_fresh_report(tmp_path):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])

    def query(svc: AgentQuotaService, holds: RouteHolds, ts: float):
        return svc.resolve_quota(
            OWNER,
            "pool-a",
            route,
            ts,
            host_id=HOST,
            product="codex",
            endpoint=None,
            infer_endpoint=False,
            is_launcher=False,
            model="cxrouter/model",
            route_holds=holds,
        )

    service = service_with_store(f"sqlite:///{tmp_path / 'group.db'}")
    holds = RouteHolds()
    holds.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        service.snapshot_store,
    )
    _report_codex_member(service, "m-ok", observed_at=t0 + 10)
    _report_group_and_route(
        service, "grp-cx", "m-ok", observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )
    # Explicit unavailable at t0+15 poisons pre-unavailable t0+10 route and group.
    service.report_account(
        OWNER,
        "grp-cx",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 15,
                "status": "unavailable",
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
            }
        ),
        now=t0 + 15,
    )
    # Older out-of-order available (t0+12) and empty available (t0+20, no sections / empty
    # windows) must NOT revive pre-unavailable evidence.
    for payload in (
        {"schema_version": 2, "observed_at": t0 + 12, "status": "available", "product": "codex"},
        {"schema_version": 2, "observed_at": t0 + 20, "status": "available", "product": "codex"},
        {
            "schema_version": 2,
            "observed_at": t0 + 21,
            "status": "available",
            "product": "codex",
            "windows": [],
        },
    ):
        service.report_account(OWNER, "grp-cx", UsageReportV2.model_validate(payload), now=t0 + 22)
        assert query(service, holds, t0 + 23).hold_state == "active"

    # Partial route-only refresh after unavailable stays active.
    service.report_account(
        OWNER,
        "grp-cx",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 25,
                "fresh_until": t0 + 625,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["cxrouter"]},
            }
        ),
        now=t0 + 25,
    )
    assert query(service, holds, t0 + 26).hold_state == "active"

    # Full fresh group refresh newer than unavailable clears hold.
    service.report_account(
        OWNER,
        "grp-cx",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 30,
                "fresh_until": t0 + 630,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {"members": [{"account_id": "m-ok"}], "pick": "m-ok"},
            }
        ),
        now=t0 + 30,
    )
    assert query(service, holds, t0 + 31).hold_state == "cleared"

    # Leaf member unavailable followed by empty available stays active until fresh member reading.
    svc_m = service_with_store(f"sqlite:///{tmp_path / 'leaf.db'}")
    holds_m = RouteHolds()
    holds_m.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        svc_m.snapshot_store,
    )
    _report_codex_member(svc_m, "m-leaf", observed_at=t0 + 10)
    _report_group_and_route(
        svc_m, "grp-cx", "m-leaf", observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )
    svc_m.report_account(
        OWNER,
        "m-leaf",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 15,
                "status": "unavailable",
                "product": "codex",
            }
        ),
        now=t0 + 15,
    )
    svc_m.report_account(
        OWNER,
        "m-leaf",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 20,
                "status": "available",
                "product": "codex",
                "windows": [],
            }
        ),
        now=t0 + 20,
    )
    assert query(svc_m, holds_m, t0 + 21).hold_state == "active"


def test_route_hold_conditional_clear_protects_competing_failure(db_uri):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])
    store_a = UsageSnapshotStore(db_uri)
    store_b = UsageSnapshotStore(db_uri)
    holds_a = RouteHolds()
    holds_b = RouteHolds()

    initial = RouteHold(
        route=route,
        state="limited",
        until=t0 + 600,
        code="relay_limit",
        observed_at=t0,
    )
    assert holds_a.record(OWNER, initial, store_a)
    holds_b.hydrate(OWNER, store_b, t0 + 1)

    for competing in (
        RouteHold(
            route=route,
            state="stopped",
            code="billing_disabled",
            observed_at=t0 + 5,
        ),
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 700,
            code="provider_quota_reached",
            observed_at=t0 + 5,
        ),
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 700,
            code="relay_limit",
            observed_at=t0 + 20,
        ),
    ):
        assert holds_a.record(OWNER, competing, store_a)
        cleared = holds_b.record(
            OWNER,
            RouteHold(route=route, state=None, observed_at=t0 + 10, last_success_at=t0 + 10),
            store_b,
            require_state="limited",
            require_code="relay_limit",
        )
        assert cleared is False
        assert holds_a.get(OWNER, route) == competing
        # Reset durable row back to initial limited/relay_limit for next competing case.
        store_a.write(OWNER, initial.storage_key(), initial.model_dump())
        holds_a.hydrate(OWNER, store_a, t0 + 1)


@pytest.mark.parametrize("case", ["skew_replay", "two_replicas", "prehold_ttl_leaf"])
def test_clock_skew_replay_two_replicas_and_prehold_ttl_leaf(db_uri, case: str):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])

    def report_bundle(
        svc: AgentQuotaService, *, claim_obs: float, recv_now: float, group_id: str = "grp-cx"
    ) -> None:
        svc.report_account(
            OWNER,
            "m-ok",
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": claim_obs,
                    "fresh_until": claim_obs + 3600,
                    "source": "pool-a",
                    "product": "codex",
                    "host_id": HOST,
                    "windows": [
                        {
                            "id": "7d",
                            "kind": "weekly",
                            "percent_used": 10.0,
                            "window_minutes": 10080,
                            "resets_at": recv_now + 86400,
                        }
                    ],
                }
            ),
            now=recv_now,
        )
        svc.report_account(
            OWNER,
            group_id,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": claim_obs,
                    "fresh_until": claim_obs + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": HOST,
                    "account_group": {
                        "members": [{"account_id": "m-ok"}],
                        "pick": "m-ok",
                        "bucket": "pool-a",
                    },
                }
            ),
            now=recv_now,
        )
        svc.report_account(
            OWNER,
            group_id,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": claim_obs,
                    "fresh_until": claim_obs + 600,
                    "source": "cx-router",
                    "product": "codex",
                    "host_id": HOST,
                    "route": {
                        "product": "codex",
                        "host_id": HOST,
                        "model_prefixes": ["cxrouter"],
                    },
                }
            ),
            now=recv_now,
        )

    def resolve(svc: AgentQuotaService, holds: RouteHolds, eval_ts: float):
        return svc.resolve_quota(
            OWNER,
            "pool-a",
            route,
            eval_ts,
            host_id=HOST,
            product="codex",
            endpoint=None,
            infer_endpoint=False,
            is_launcher=False,
            model="cxrouter/model",
            route_holds=holds,
        )

    if case == "prehold_ttl_leaf":
        svc = service_with_store(db_uri)
        holds = RouteHolds()
        _report_codex_member(svc, "m-ok", observed_at=t0 - 60, fresh_until=t0 + 3540)
        holds.record(
            OWNER,
            RouteHold(
                route=route,
                state="limited",
                until=t0 + 600,
                code="relay_limit",
                observed_at=t0,
            ),
            svc.snapshot_store,
        )
        _report_group_and_route(
            svc, "grp-cx", "m-ok", observed_at=t0 + 20, model_prefixes=["cxrouter"]
        )
        stale_leaf_res = resolve(svc, holds, t0 + 25)
        assert stale_leaf_res.view is not None and stale_leaf_res.view.freshness == "fresh"
        assert stale_leaf_res.hold_state == "active"

        _report_codex_member(svc, "m-ok", observed_at=t0 + 26, fresh_until=t0 + 3626)
        assert resolve(svc, holds, t0 + 27).hold_state == "cleared"
        return

    svc_a = service_with_store(db_uri)
    holds_a = RouteHolds()
    svc_b = service_with_store(db_uri) if case == "two_replicas" else svc_a
    holds_b = RouteHolds() if case == "two_replicas" else holds_a
    if case == "two_replicas":
        # Hydrate replica B early so OWNER is already cached before replica A writes.
        svc_b._hydrate(OWNER)

    # Skewed report (+210s ahead of receipt) received BEFORE hold at t0 - 10.
    report_bundle(svc_a, claim_obs=t0 + 200, recv_now=t0 - 10)
    holds_a.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        svc_a.snapshot_store,
    )
    if case == "two_replicas":
        holds_b.hydrate(OWNER, svc_b.snapshot_store, t0 + 15)
    assert resolve(svc_b, holds_b, t0 + 15).hold_state == "active"

    # Replaying the exact same observed_at=t0+200 report must NOT promote first receipt.
    report_bundle(svc_b, claim_obs=t0 + 200, recv_now=t0 + 20)
    assert resolve(svc_b, holds_b, t0 + 25).hold_state == "active"
    if case == "two_replicas":
        assert resolve(svc_a, holds_a, t0 + 25).hold_state == "active"

    # Genuinely newer skewed report clears using first receipt (<= t0+30), never t0+230.
    report_bundle(svc_a, claim_obs=t0 + 230, recv_now=t0 + 30)
    if case == "two_replicas":
        holds_b.hydrate(OWNER, svc_b.snapshot_store, t0 + 35)
    cleared_res = resolve(svc_b, holds_b, t0 + 35)
    assert cleared_res.hold_state == "cleared"
    cleared_hold = holds_b.get(OWNER, route)
    assert cleared_hold is not None and cleared_hold.last_success_at is not None
    assert cleared_hold.last_success_at <= t0 + 30

    competing = RouteHold(
        route=route,
        state="limited",
        until=t0 + 700,
        code="relay_limit",
        observed_at=t0 + 35,
    )
    assert holds_a.record(OWNER, competing, svc_a.snapshot_store, attempt_started_at=t0 + 35)
    assert holds_a.get(OWNER, route) == competing.model_copy(
        update={"last_success_at": cleared_hold.last_success_at}
    )
    assert holds_a.get(OWNER, route).blocks(t0 + 35)


def test_nested_floor_off_matches_outer_selector_scoped_stop(tmp_path):
    import json

    from omnigent.server.session_choice import (
        ChoiceRequest,
        FloorOff,
        Link,
        SessionChoice,
        candidate_lines,
    )
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    agent = "codex-native"
    model = "cxrouter/model"
    route = json.dumps([HOST, agent, "cxrouter"])
    service = service_with_store(f"sqlite:///{tmp_path / 'nested_floor.db'}")
    v2_settings = SessionChoice.model_validate(
        {
            "schemaVersion": 2,
            "enabled": True,
            "limitRules": [
                {
                    "id": "rule-stop",
                    "agent": agent,
                    "host": HOST,
                    "model": model,
                    "reserve": {"mode": "total", "window": "7d", "stopPct": 20},
                }
            ],
        }
    )
    service.preferences.replace_session_choice(
        OWNER,
        v2_settings.model_dump(mode="json", by_alias=True, exclude_none=True),
        service.preferences.session_choice(OWNER)["revision"],
    )
    holds = RouteHolds()
    holds.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0,
        ),
        service.snapshot_store,
    )
    _report_codex_member(service, "m-leaf", observed_at=t0 + 10, percent_used=90.0)
    service.report_account(
        OWNER,
        "inner-grp",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 10,
                "fresh_until": t0 + 610,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {"members": [{"account_id": "m-leaf"}], "pick": "m-leaf"},
            }
        ),
        now=t0 + 10,
    )
    _report_group_and_route(
        service, "outer-grp", "inner-grp", observed_at=t0 + 10, model_prefixes=["cxrouter"]
    )

    deep_floors = {"m-leaf": FloorOff(until="manual")}
    res_deep = service.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model=model,
        member_floors=deep_floors,
        route_holds=holds,
    )
    assert res_deep.view is not None
    outer_req = ChoiceRequest(owner=OWNER, host=HOST, products={agent: "codex"})
    outer_lines = candidate_lines(
        v2_settings,
        Link(agent=agent, model=model, meter="pool-a"),
        outer_req,
        {"pool-a": res_deep.view},
        deep_floors,
        t0 + 15,
    )
    assert any(line.state == "stop" for _, line in outer_lines)
    assert res_deep.hold_state == "active"

    # Direct pick FloorOff releases both outer selector and hold recovery.
    direct_floors = {"inner-grp": FloorOff(until="manual")}
    direct_lines = candidate_lines(
        v2_settings,
        Link(agent=agent, model=model, meter="pool-a"),
        outer_req,
        {"pool-a": res_deep.view},
        direct_floors,
        t0 + 15,
    )
    assert all(line.state != "stop" for _, line in direct_lines)
    res_direct = service.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 15,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model=model,
        member_floors=direct_floors,
        route_holds=holds,
    )
    assert res_direct.hold_state == "cleared"


def test_r2_f3_unstamped_legacy_fails_closed_and_v1_flush_preserves_order(tmp_path):
    import json

    from omnigent.usage.route_holds import RouteHold, RouteHolds

    t0 = float(NOW)
    route = json.dumps([HOST, "codex-native", "cxrouter"])
    db_uri = f"sqlite:///{tmp_path / 'f3.db'}"
    service_a = service_with_store(db_uri)
    service_b = service_with_store(db_uri)
    holds = RouteHolds()
    holds.record(
        OWNER,
        RouteHold(
            route=route,
            state="limited",
            until=t0 + 600,
            code="relay_limit",
            observed_at=t0 + 10,
        ),
        service_a.snapshot_store,
    )

    # (a) Unstamped legacy route/group/window row with skewed observed_at: display ok, no clear.
    legacy_member = {
        "schema_version": 1,
        "account_id": "m-leg",
        "product": "codex",
        "host_id": HOST,
        "read_at": t0 + 120,
        "fresh_until": t0 + 3600,
        "last_attempt_at": t0 + 120,
        "last_attempt_status": "available",
        "report": {
            "schema_version": 2,
            "observed_at": t0 + 120,
            "fresh_until": t0 + 3600,
            "status": "available",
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
            "balances": [],
        },
        "sections": {
            "windows": {
                "read_at": t0 + 120,
                "fresh_until": t0 + 3600,
                "last_attempt_at": t0 + 120,
                "last_attempt_status": "available",
                "host_id": HOST,
            }
        },
    }
    legacy_group = {
        "schema_version": 1,
        "account_id": "grp-leg",
        "product": "codex",
        "host_id": HOST,
        "read_at": t0 + 120,
        "fresh_until": t0 + 600,
        "last_attempt_at": t0 + 120,
        "last_attempt_status": "available",
        "report": {
            "schema_version": 2,
            "observed_at": t0 + 120,
            "fresh_until": t0 + 600,
            "status": "available",
            "source": "cx-router",
            "product": "codex",
            "host_id": HOST,
            "windows": [],
            "balances": [],
            "account_group": {"members": [{"account_id": "m-leg"}], "pick": "m-leg"},
            "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["cxrouter"]},
        },
        "sections": {
            "account_group": {
                "observed_at": t0 + 120,
                "last_attempt_at": t0 + 120,
                "fresh_until": t0 + 600,
                "host_id": HOST,
                "source": "cx-router",
            },
            "route": {
                "observed_at": t0 + 120,
                "last_attempt_at": t0 + 120,
                "fresh_until": t0 + 600,
                "host_id": HOST,
                "source": "cx-router",
            },
        },
    }
    service_a.snapshot_store.write(OWNER, "usage.account.m-leg", legacy_member)
    service_a.snapshot_store.write(OWNER, "usage.account.grp-leg", legacy_group)
    res_leg = service_a.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 20,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=holds,
    )
    assert res_leg.view is not None
    assert res_leg.hold_state == "active"
    assert holds.get(OWNER, route).blocks(t0 + 20)

    # (b) Replaying unstamped legacy route/group must not stamp first_received_at or clear.
    service_a.report_account(
        OWNER,
        "grp-leg",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 120,
                "fresh_until": t0 + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "account_group": {"members": [{"account_id": "m-leg"}], "pick": "m-leg"},
            }
        ),
        now=t0 + 25,
    )
    service_a.report_account(
        OWNER,
        "grp-leg",
        UsageReportV2.model_validate(
            {
                "schema_version": 2,
                "observed_at": t0 + 120,
                "fresh_until": t0 + 600,
                "source": "cx-router",
                "product": "codex",
                "host_id": HOST,
                "route": {"product": "codex", "host_id": HOST, "model_prefixes": ["cxrouter"]},
            }
        ),
        now=t0 + 25,
    )
    res_replay = service_a.resolve_quota(
        OWNER,
        "pool-a",
        route,
        t0 + 25,
        host_id=HOST,
        product="codex",
        endpoint=None,
        infer_endpoint=False,
        is_launcher=False,
        model="cxrouter/model",
        route_holds=holds,
    )
    assert res_replay.hold_state == "active"
    assert holds.get(OWNER, route).blocks(t0 + 25)

    # (c) v1 leaf report replay and stale flush must preserve earliest first_received_at.
    v1_report = usage_report(
        account_product="codex",
        observed_at=t0 + 120,
        fresh_until=t0 + 3600,
        host_id=HOST,
        windows=[
            {
                "id": "7d",
                "kind": "weekly",
                "percent_used": 10.0,
                "window_minutes": 10080,
                "resets_at": t0 + 86400,
            }
        ],
    )
    service_a.report_account(OWNER, "v1-leaf", v1_report, now=t0 + 5)
    service_a.flush(force=True, now=t0 + 5)
    service_b.report_account(OWNER, "v1-leaf", v1_report, now=t0 + 20)
    service_b.flush(force=True, now=t0 + 20)
    persisted_v1 = service_a.snapshot_store.read(OWNER, prefix="usage.account.v1-leaf")[
        "usage.account.v1-leaf"
    ]
    assert persisted_v1.get("first_received_at") == t0 + 5

    # (d) Stale cached flush from service_b must not overwrite newer v2 section from service_a.
    _report_group_and_route(
        service_a, "grp-order", "v1-leaf", observed_at=t0 + 20, model_prefixes=["otherrouter"]
    )
    service_b.invalidate_read_cache(OWNER)
    # Seed service_b cache with an older route observation (t0 + 10) and force flush.
    older_route_rec = service_b.snapshot_store.read(OWNER, prefix="usage.account.grp-order")[
        "usage.account.grp-order"
    ]
    stale = dict(older_route_rec)
    stale_sections = dict(stale["sections"])
    stale_sections["route"] = {
        **stale_sections["route"],
        "observed_at": t0 + 10,
        "last_attempt_at": t0 + 10,
    }
    stale["sections"] = stale_sections
    stale["last_report_at"] = t0 + 10
    stale["last_attempt_at"] = t0 + 10
    key = (current_workspace_id(), OWNER, "grp-order")
    service_b._accounts[key] = stale
    service_b._dirty[(current_workspace_id(), OWNER, "usage.account.grp-order")] = stale
    service_b.flush(force=True, now=t0 + 30)
    persisted_grp = service_a.snapshot_store.read(OWNER, prefix="usage.account.grp-order")[
        "usage.account.grp-order"
    ]
    assert persisted_grp["sections"]["route"]["observed_at"] == t0 + 20
