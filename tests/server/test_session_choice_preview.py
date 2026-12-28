"""Exact draft previews share validation and never grant admission or mutate policy."""

import json
import time
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest

from omnigent.server.session_choice import SLOT_LABEL, state_for
from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.test_agent_quota import usage_report
from tests.server.test_user_preferences import _preferences_app

OWNER = "owner@example.test"
HOST = "1" * 32
URL = "/v1/me/session-choice"


@pytest.fixture
async def preview_env(db_uri, tmp_path):
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(HOST, "sample-host", OWNER)
    app = _preferences_app(
        db_uri, tmp_path, host_store=hosts, permission_store=SqlAlchemyPermissionStore(db_uri)
    )
    catalogs = HostModelCatalogCacheStore(db_uri)
    app.state.host_model_catalog_cache_store = catalogs
    catalogs.upsert(
        HOST,
        "codex-native",
        [{"id": "model-x", "isDefault": True}, {"id": "model-y"}],
        int(time.time()),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        agent = await create_test_agent(
            client,
            name="preview-agent",
            include_llm=False,
            executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        )
        saved = (await client.get(URL)).json()
        draft = {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limitRules": [{"id": "base", "agent": agent["id"], "maxRunning": 3}],
        }
        body = {
            "mode": "candidate",
            "host_id": HOST,
            "candidate": {"agent_id": agent["id"], "model": "model-x"},
            "settings": draft,
        }
        yield SimpleNamespace(
            app=app,
            client=client,
            agent=agent["id"],
            parent=agent["_session_id"],
            body=body,
            saved=saved,
            drafts=draft,
            catalogs=catalogs,
            hosts=hosts,
        )


@pytest.mark.asyncio
async def test_legacy_notice_keeps_quota_warning_across_provider_rename(preview_env, monkeypatch):
    from omnigent.models.model_reference import ALIASES_NAMESPACE
    from tests.server.test_session_choice import reading

    env = preview_env
    prefs = env.app.state.user_preferences_store
    prefs.patch_namespace(OWNER, ALIASES_NAMESPACE, {"pairs": [["old", "new"]]})
    link = {"agent": env.agent, "model": "old/model-x"}
    settings = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [{"id": "one", "name": "One", "links": [link]}],
        "hosts": {HOST: {"work": [[{"links": [link]}]]}},
        "limits": {
            "codex:old/model-x": {
                "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5}
            }
        },
    }
    prefs.replace_session_choice(OWNER, settings, env.saved["revision"])
    quota = reading("codex:new/model-x", used=96)
    quota.windows[0].resets_at = time.time() + 86400
    monkeypatch.setattr(
        env.app.state.agent_quota_service,
        "pool_readings",
        lambda *args, **kwargs: {"codex:new/model-x": quota},
    )
    query = {"host_id": HOST, "agent_id": env.agent, "model": "new/model-x"}
    response = await env.client.get(URL + "/notice", params=query)
    assert response.status_code == 200, response.text
    assert response.json()["notice"] and response.json()["pool"] == "codex:new/model-x"
    assert response.json()["remaining_pct"] == 4
    assert (
        await env.client.get(URL + "/notice", params={**query, "model": "unconfigured"})
    ).json() == {"notice": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", [False, True])
async def test_selection_preview_uses_saved_alias_limit(preview_env, collision):
    env = preview_env
    env.app.state.user_preferences_store.patch_namespace(
        OWNER, "model_provider_aliases", {"pairs": [["old", "new"]]}
    )
    env.catalogs.upsert(HOST, "codex-native", [{"id": "new/model-x"}], int(time.time()))
    link = {"agent": env.agent, "model": "old/model-x"}
    limits = {"codex:old/model-x": {"maxRunning": 1}}
    if collision:
        limits["codex:new/model-x"] = {"maxRunning": 2}
    response = await env.client.post(
        URL + "/preview",
        json={
            "host_id": HOST,
            "settings": {
                "enabled": True,
                "workTypes": [{"id": "work", "label": "Work"}],
                "presets": [{"id": "one", "name": "One", "links": [link]}],
                "hosts": {HOST: {"work": [[{"links": [link]}]]}},
                "limits": limits,
            },
            "work_type": "work",
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["pool"] == "codex:new/model-x"
    assert result["legacyChecks"]["limits"]["maxRunning"] == 1


@pytest.mark.asyncio
async def test_candidate_outside_tiers_explains_draft_and_preserves_saved_state(preview_env):
    env = preview_env
    state = state_for(env.app)
    cooldown_until = time.time() + 600
    state.cooldowns[(OWNER, "unrelated")] = cooldown_until
    state.counters[(OWNER, HOST, "work", 0, 0)] = 7
    before = deepcopy((state.counters, state.cooldowns))
    before_read = (await env.client.get(URL)).json()
    assert before_read["revision"] == env.saved["revision"]
    assert before_read["cooldowns"] == {"unrelated": cooldown_until}
    response = await env.client.post(URL + "/preview", json=env.body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["mode"] == "candidate" and result["admission"] is False
    assert result["candidate"] == {"agent_id": env.agent, "host_id": HOST, "model": "model-x"}
    assert result["configuredInTiers"] is False and result["policyActive"] is False
    cap = result["effectiveLimits"]["maxRunning"]
    assert (cap["value"], cap["sourceRuleId"], cap["runningCount"], cap["reservedCount"]) == (
        3,
        "base",
        0,
        0,
    )
    assert "runningSessionIds" not in cap
    assert result["savedRevision"] == env.saved["revision"] and result["draftFingerprint"]
    assert "outcome" not in result
    assert (await env.client.get(URL)).json() == before_read
    assert (state.counters, state.cooldowns) == before
    default = deepcopy(env.body)
    default["candidate"].pop("model")
    result = (await env.client.post(URL + "/preview", json=default)).json()
    assert result["candidate"]["model"] == "model-x" and result["requestedModel"] is None
    env.hosts.set_offline(HOST)
    offline = await env.client.post(URL + "/preview", json=env.body)
    assert offline.status_code == 200, offline.text
    assert offline.json()["effectiveLimits"]["maxRunning"]["value"] == 3
    assert offline.json()["check"] == {"state": "blocked", "reason": "host_offline"}


@pytest.mark.asyncio
async def test_scoped_count_and_rule_order_are_explained_without_pool_count_substitution(
    preview_env,
):
    env = preview_env
    rows = [
        env.app.state.conversation_store.create_conversation(
            agent_id=env.agent,
            parent_conversation_id=env.parent,
            kind="sub_agent",
            host_id=host,
            workspace="/opt/work/project",
            model_override=model,
            labels={SLOT_LABEL: f"admitted@{host}@shared@{time.time()}"},
        )
        for host, model in [(HOST, "model-x"), (HOST, "model-y"), ("2" * 32, "model-x")]
    ]
    rules = [
        {"id": "host", "agent": env.agent, "host": HOST, "maxRunning": 2},
        {"id": "model", "agent": env.agent, "model": "model-x", "maxRunning": 4},
    ]
    env.body.update(include_running=True)
    env.body["settings"]["limitRules"] = rules
    first = (await env.client.post(URL + "/preview", json=env.body)).json()
    cap = first["effectiveLimits"]["maxRunning"]
    assert cap["sourceRuleId"] == "host" and cap["runningCount"] == cap["reservedCount"] == 2
    assert set(cap["runningSessionIds"]) == {rows[0].id, rows[1].id}
    assert first["check"] == {"state": "blocked", "reason": "busy"}
    env.body["settings"]["limitRules"] = list(reversed(rules))
    second = (await env.client.post(URL + "/preview", json=env.body)).json()
    cap = second["effectiveLimits"]["maxRunning"]
    assert cap["value"] == 4 and cap["sourceRuleId"] == "model"
    assert set(cap["runningSessionIds"]) == {rows[0].id, rows[2].id}
    assert first["draftFingerprint"] != second["draftFingerprint"]


@pytest.mark.asyncio
async def test_candidate_preview_explains_multi_member_binding_caps(preview_env):
    env = preview_env
    second_agent = await create_test_agent(
        env.client,
        name="preview-agent-b",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    host_b = "2" * 32
    env.hosts.upsert_on_connect(host_b, "second-host", OWNER)
    rows = [
        env.app.state.conversation_store.create_conversation(
            agent_id=agent_id,
            parent_conversation_id=env.parent,
            kind="sub_agent",
            host_id=host_id,
            workspace="/opt/work/project",
            model_override="model-x",
            labels={SLOT_LABEL: f"admitted@{host_id}@shared@{time.time()}"},
        )
        for agent_id, host_id in [
            (env.agent, HOST),
            (second_agent["id"], host_b),
        ]
    ]
    env.body.update(include_running=True)
    env.body["settings"]["limitRules"] = [
        {"id": "single", "agent": env.agent, "maxRunning": 4},
        {
            "id": "shared-group",
            "members": [
                {"agent": env.agent, "host": HOST, "model": "model-x"},
                {"agent": second_agent["id"], "host": host_b, "model": "model-x"},
            ],
            "maxRunning": 2,
        },
    ]
    response = await env.client.post(URL + "/preview", json=env.body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["check"] == {"state": "blocked", "reason": "busy"}
    cap = result["effectiveLimits"]["maxRunning"]
    assert cap["sourceRuleId"] == "shared-group"
    assert cap["value"] == 2
    assert cap["runningCount"] == cap["reservedCount"] == 2
    assert set(cap["runningSessionIds"]) == {rows[0].id, rows[1].id}
    assert len(cap["members"]) == 2
    assert [
        (item["ruleId"], item["runningCount"], item["maxRunning"]) for item in cap["bindingRules"]
    ] == [
        ("shared-group", 2, 2),
        ("single", 1, 4),
    ]


@pytest.mark.asyncio
async def test_candidate_errors_and_owner_boundaries(preview_env):
    env = preview_env
    for change, status in [
        ({"pin": None}, 422),
        ({"conversion": False}, 422),
        ({"exclude": []}, 422),
        ({"settings": None}, 422),
        ({"candidate": None}, 422),
        ({"caller_id": "missing"}, 404),
        ({"host_id": "2" * 32}, 404),
        ({"candidate": {"agent_id": "missing", "model": "model-x"}}, 404),
        ({"candidate": {"agent_id": env.agent, "model": "not-in-catalog"}}, 200),
    ]:
        response = await env.client.post(URL + "/preview", json={**env.body, **change})
        assert response.status_code == status, (change, response.text)
    env.hosts.upsert_on_connect("2" * 32, "other-host", "other@example.test")
    response = await env.client.post(URL + "/preview", json={**env.body, "host_id": "2" * 32})
    assert response.status_code == 404
    missing_default = deepcopy(env.body)
    missing_default["candidate"].pop("model")
    env.catalogs.upsert(HOST, "codex-native", [{"id": "model-x"}], int(time.time()))
    response = await env.client.post(URL + "/preview", json=missing_default)
    assert (
        response.status_code == 409 and response.json()["detail"]["code"] == "candidate_unresolved"
    )
    assert (await env.client.get(URL)).json() == env.saved

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app),
        base_url="http://test",
        headers={"X-Test-User": "other@example.test"},
    ) as other:
        foreign = await create_test_agent(
            other,
            name="private-agent",
            include_llm=False,
            executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        )
    response = await env.client.post(
        URL + "/preview",
        json={**env.body, "candidate": {"agent_id": foreign["id"], "model": "model-x"}},
    )
    assert response.status_code == 404
    response = await env.client.post(
        URL + "/preview", json={**env.body, "caller_id": foreign["_session_id"]}
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_notice_lines_floor_and_daily_window_metadata_share_exact_scope(preview_env):
    env = preview_env
    draft = deepcopy(env.body["settings"])
    draft["presets"] = [
        {
            "id": "sample",
            "name": "Sample",
            "links": [
                {"agent": env.agent, "model": "model-x", "meter": "shared", "effort": "high"}
            ],
        }
    ]
    draft["limitRules"] = [
        {
            "id": "base",
            "agent": env.agent,
            "reserve": {"mode": "total", "window": "weekly", "pct": 10, "stopPct": 5},
        }
    ]
    draft["limits"] = {"shared": {"reserve": {"mode": "total", "window": "weekly", "pct": 10}}}
    now = time.time()
    env.app.state.agent_quota_service.report_account(
        OWNER,
        "shared",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 96,
                    "window_minutes": 10080,
                    "resets_at": now + 86400,
                }
            ],
        ),
        now=now,
    )
    saved = await env.client.put(
        URL, json={"settings": draft, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    query = {"host_id": HOST, "agent_id": env.agent, "model": "model-x"}
    notice = (await env.client.get(URL + "/notice", params=query)).json()
    assert (
        notice["notice"] and notice["effectiveLimits"]["reserve.stopPct"]["sourceRuleId"] == "base"
    )
    assert ": stop " in notice["notice"]
    lines = (await env.client.get("/v1/me/usage/lines", params=query)).json()
    assert lines["limitsVaryByCandidate"] is True
    assert lines["scoped"]["lines"][-1]["state"] == "stop"
    assert (
        await env.client.post(URL + "/floor", json={"tile": "shared", "off": True, "keep": True})
    ).status_code == 200
    notice = (await env.client.get(URL + "/notice", params=query)).json()
    assert notice["notice"] is None and notice["lines"][-1]["released"]
    # Known short windows reject daily mode; unknown/offline metadata is not fabricated.
    daily = deepcopy(draft)
    daily["limitRules"][0]["reserve"].update(mode="daily", window="short")
    env.app.state.agent_quota_service.report_account(
        OWNER,
        "shared",
        usage_report(
            account_product="codex",
            observed_at=now + 1,
            windows=[
                {
                    "id": "short",
                    "kind": "session",
                    "percent_used": 10,
                    "window_minutes": 60,
                    "resets_at": now + 3600,
                }
            ],
        ),
        now=now + 1,
    )
    # Explicit link metadata still counts when the model catalog is unavailable.
    env.app.state.host_model_catalog_cache_store = None
    response = await env.client.put(
        URL, json={"settings": daily, "expected_revision": saved.json()["revision"]}
    )
    assert (
        response.status_code == 422
        and response.json()["detail"]["code"] == "daily_window_unavailable"
    ), response.text
    assert (await env.client.get(URL)).json()["revision"] == saved.json()["revision"]
    unknown = deepcopy(daily)
    unknown["presets"][0]["links"][0]["meter"] = "not-reported"
    response = await env.client.put(
        URL, json={"settings": unknown, "expected_revision": saved.json()["revision"]}
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_conversion_reports_unproved_shared_ownership_and_never_clears_legacy(preview_env):
    env = preview_env
    legacy = {
        "enabled": False,
        "workTypes": [{"id": "work", "label": "Work"}],
        "limits": {"shared": {"maxRunning": 2}, "missing": {"maxRunning": 1}},
        "presets": [
            {
                "id": "sample",
                "name": "Sample",
                "links": [
                    {"agent": env.agent, "model": "model-x", "meter": "shared", "effort": "high"},
                    {"agent": env.agent, "model": "model-y", "meter": "shared", "effort": "high"},
                ],
            }
        ],
    }
    saved = (
        await env.client.put(
            URL, json={"settings": legacy, "expected_revision": env.saved["revision"]}
        )
    ).json()
    body = {"host_id": HOST, "conversion": True}
    response = await env.client.post(URL + "/preview", json=body)
    assert response.status_code == 200, response.text
    plan = response.json()["legacyConversion"]
    assert plan["sourceRevision"] == saved["revision"]
    assert not plan["convertible"] and not plan["replacedPaths"] and not plan["newRules"]
    assert {tuple(row["path"]): row["reason"] for row in plan["unmapped"]} == {
        ("limits", "shared"): "shared_pool",
        ("limits", "missing"): "pool_mapping_unavailable",
    }
    forged = deepcopy(saved["settings"])
    forged.update(
        schemaVersion=2, limitRules=[{"id": "converted", "agent": env.agent, "maxRunning": 2}]
    )
    del forged["limits"]["shared"]
    response = await env.client.put(
        URL,
        json={
            "settings": forged,
            "expected_revision": saved["revision"],
            "conversion_proof": {
                "source_revision": saved["revision"],
                "mapping_fingerprint": plan["mappingFingerprint"],
                "replaced_paths": [["limits", "shared"]],
                "new_rule_ids": ["converted"],
            },
        },
    )
    assert response.status_code == 409, response.text
    assert (await env.client.get(URL)).json()["settings"] == saved["settings"]
    assert (await env.client.get(URL)).json()["revision"] == saved["revision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["model-x", None])
async def test_conversion_keeps_pool_when_selector_can_reach_another_meter(preview_env, model):
    env = preview_env
    pool = "codex:model-x"
    legacy = {
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": "exact",
                "name": "Exact",
                "links": [{"agent": env.agent, "model": "model-x", "effort": "high"}],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": model,
                                    "meter": "shared",
                                    "effort": "high",
                                }
                            ]
                        }
                    ]
                ]
            }
        },
        "limits": {pool: {"reserve": {"mode": "total", "window": "weekly", "stopPct": 5}}},
    }
    saved = await env.client.put(
        URL, json={"settings": legacy, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    # The host catalog resolves the omitted model to model-x; there are no running sessions.
    assert env.catalogs.list([HOST])[0]["models"][0]["isDefault"] is True
    result = await env.client.post(URL + "/preview", json={"host_id": HOST, "conversion": True})
    assert result.status_code == 200, result.text
    plan = result.json()["legacyConversion"]
    assert not plan["convertible"] and not plan["newRules"] and not plan["replacedPaths"]
    assert plan["unmapped"] == [
        {"path": ["limits", pool], "reason": "selector_pool_scope_unproven"}
    ]
    current = (await env.client.get(URL)).json()
    assert current["settings"] == saved.json()["settings"]
    assert current["revision"] == saved.json()["revision"]


@pytest.mark.asyncio
async def test_conversion_keeps_ignored_generated_pool_cap_at_selection_boundary(preview_env):
    env = preview_env
    pool = "codex:model-x"
    link = {"agent": env.agent, "model": "model-x", "effort": "high"}
    legacy = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [{"id": "exact", "name": "Exact", "links": [link]}],
        "hosts": {HOST: {"work": [[{"links": [link]}]]}},
        "limits": {pool: {"maxRunning": 2}},
    }
    saved = await env.client.put(
        URL, json={"settings": legacy, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    for _ in range(2):
        env.app.state.conversation_store.create_conversation(
            agent_id=env.agent,
            parent_conversation_id=env.parent,
            kind="sub_agent",
            host_id=HOST,
            workspace="/opt/work/project",
            model_override="model-x",
            labels={SLOT_LABEL: f"admitted@{HOST}@{pool}@{time.time()}"},
        )
    before = await env.client.post(URL + "/preview", json={"host_id": HOST})
    assert before.status_code == 200 and before.json()["outcome"] == "pick", before.text
    result = await env.client.post(URL + "/preview", json={"host_id": HOST, "conversion": True})
    assert result.status_code == 200, result.text
    plan = result.json()["legacyConversion"]
    assert not plan["convertible"]
    assert plan["unmapped"] == [
        {"path": ["limits", pool], "reason": "generated_pool_cap_not_equivalent"}
    ]
    after = await env.client.post(URL + "/preview", json={"host_id": HOST})
    assert after.status_code == 200 and after.json() == before.json()
    current = (await env.client.get(URL)).json()
    assert current["settings"] == saved.json()["settings"]
    assert current["revision"] == saved.json()["revision"]


@pytest.mark.asyncio
async def test_selection_preview_keeps_get_contract_and_adds_effective_source(preview_env):
    env = preview_env
    draft = deepcopy(env.body["settings"])
    draft["hosts"] = {
        HOST: {"work": [[{"links": [{"agent": env.agent, "model": "model-x", "effort": "high"}]}]]}
    }
    saved = await env.client.put(
        URL, json={"settings": draft, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    post = await env.client.post(URL + "/preview", json={"host_id": HOST})
    get = await env.client.get(URL + "/preview", params={"host_id": HOST})
    assert post.status_code == get.status_code == 200
    assert post.json() == get.json()
    assert get.json()["mode"] == "selection" and get.json()["outcome"] == "pick"
    assert get.json()["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "base"
    assert state_for(env.app).counters == {} and state_for(env.app).cooldowns == {}
    session = env.app.state.conversation_store.get_conversation(env.parent)
    from dataclasses import replace

    summary = env.app.state.agent_quota_service.session_choice_line(
        replace(session, host_id=HOST, model_override="model-x")
    )
    assert "Session choice:" in summary
    assert "Scoped limits:" not in summary
    assert '"sourceRuleId":"base"' not in summary


@pytest.mark.asyncio
async def test_usage_lines_keeps_one_saved_snapshot_during_concurrent_save(
    preview_env, monkeypatch
):
    env = preview_env
    prefs = env.app.state.user_preferences_store
    draft = deepcopy(env.body["settings"])
    draft["limits"] = {"shared": {"maxRunning": 2}}
    old = prefs.replace_session_choice(OWNER, draft, env.saved["revision"])
    original = prefs.get
    changed_once = []

    def read_then_save(owner):
        snapshot = original(owner)
        if not changed_once:
            changed_once.append(True)
            changed = deepcopy(draft)
            changed["limits"] = {"new-pool": {"maxRunning": 4}}
            changed["limitRules"][0].update(id="new", maxRunning=7)
            prefs.replace_session_choice(owner, changed, old["revision"])
        return snapshot

    monkeypatch.setattr(prefs, "get", read_then_save)
    response = await env.client.get(
        "/v1/me/usage/lines",
        params={"host_id": HOST, "agent_id": env.agent, "model": "model-x"},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert "shared" in result["tiles"] and "new-pool" not in result["tiles"]
    assert result["savedRevision"] == result["scoped"]["savedRevision"] == old["revision"]
    cap = result["scoped"]["effectiveLimits"]["maxRunning"]
    assert (cap["value"], cap["sourceRuleId"]) == (3, "base")
    assert prefs.session_choice(OWNER)["revision"] != old["revision"]


@pytest.mark.asyncio
async def test_summary_uses_side_chat_routing_host_and_reports_unknown(preview_env):
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    env = preview_env
    prefs = env.app.state.user_preferences_store
    draft = deepcopy(env.body["settings"])
    draft["hosts"] = {
        HOST: {"work": [[{"links": [{"agent": env.agent, "model": "model-x", "effort": "high"}]}]]}
    }
    draft["limitRules"] = [{"id": "host", "agent": env.agent, "host": HOST, "maxRunning": 2}]
    prefs.replace_session_choice(OWNER, draft, env.saved["revision"])
    store = env.app.state.conversation_store
    source = store.create_conversation(
        agent_id=env.agent, host_id=HOST, workspace="/opt/work/project"
    )
    env.app.state.permission_store.grant(OWNER, source.id, 4)
    side = store.create_conversation(
        agent_id=env.agent,
        model_override="model-x",
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id},
    )
    for row in (source, side):
        store.set_runner_id(row.id, "f" * 32)
    side = store.get_conversation(side.id)
    unknown = store.create_conversation(agent_id=env.agent, model_override="model-x")
    for row in (side, unknown):
        env.app.state.permission_store.grant(OWNER, row.id, 4)
    service = env.app.state.agent_quota_service
    summary = service.session_choice_line(side)
    assert "Session choice:" in summary
    assert "host identity unresolved" not in summary.lower()
    assert "Scoped limits:" not in summary
    assert '"sourceRuleId":"host"' not in summary
    unresolved = service.session_choice_line(unknown)
    assert "host identity unresolved" in unresolved.lower()
    assert '"sourceRuleId":"host"' not in unresolved


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped_route", [False, True])
async def test_conversion_proves_exact_pool_and_undo_preserves_later_rules(
    preview_env, mapped_route
):
    env = preview_env
    model = "route-a/model-x" if mapped_route else "model-x"
    pool = "pool-a" if mapped_route else f"codex:{model}"
    legacy = {
        **({"codexRoutePools": {"route-a": pool}} if mapped_route else {}),
        "enabled": False,
        "workTypes": [{"id": "work", "label": "Work"}],
        "limits": {
            pool: {"reserve": {"mode": "total", "window": "weekly", "pct": 10, "stopPct": 5}},
            "missing": {"maxRunning": 1},
        },
        "presets": [
            {
                "id": "exact",
                "name": "Exact",
                "links": [
                    {"agent": env.agent, "model": model, "effort": "high"},
                    {"agent": env.agent, "model": "model-y", "meter": "shared", "effort": "high"},
                ],
            }
        ],
    }
    saved = (
        await env.client.put(
            URL, json={"settings": legacy, "expected_revision": env.saved["revision"]}
        )
    ).json()
    from omnigent.server.session_choice import CHOICE_LABEL

    store = env.app.state.conversation_store
    now = int(time.time())
    # A running top-level session with a different pool label must not enter running_pools
    # or break conversion equivalence between scoped and legacy running sets.
    top_level = store.create_conversation(
        agent_id=env.agent,
        host_id=HOST,
        workspace="/opt/work/project",
        model_override=model,
        labels={CHOICE_LABEL: json.dumps({"pool": "unrelated"})},
    )
    env.app.state.permission_store.grant(OWNER, top_level.id, 4)
    store.set_runner_id(top_level.id, "d" * 32)
    store.touch_runner_liveness(["d" * 32], now)
    store.set_session_live_status(top_level.id, "running")
    running = store.create_conversation(
        agent_id=env.agent,
        parent_conversation_id=env.parent,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        model_override=model,
        labels={SLOT_LABEL: f"admitted@{HOST}@{pool}@{time.time()}"},
    )
    response = await env.client.post(URL + "/preview", json={"host_id": HOST, "conversion": True})
    assert response.status_code == 200, response.text
    plan = response.json()["legacyConversion"]
    if mapped_route:
        assert not plan["convertible"]
        assert not plan["replacedPaths"]
        assert any(
            row["path"] == ["limits", pool] and row["reason"] == "shared_pool"
            for row in plan["unmapped"]
        )
        return
    assert plan["convertible"] is True
    assert plan["replacedPaths"] == [["limits", pool]]
    assert plan["newRules"][0]["agent"] == env.agent
    assert plan["newRules"][0]["model"] == "model-x"
    assert plan["newRules"][0]["reserve"] == {
        "mode": "total",
        "window": "weekly",
        "pct": 10,
        "stopPct": 5,
    }
    assert plan["newRules"][0].get("maxRunning") is None
    from omnigent.server.session_choice import LimitScope, parse_session_choice
    from omnigent.server.session_choice_runtime import running_pools, session_products

    settings = parse_session_choice(saved["settings"])
    counts = running_pools(
        env.app, OWNER, settings, session_products(env.app, settings), time.time()
    )
    assert counts.scoped(LimitScope(agent=env.agent, model="model-x")) == (running.id,)
    assert counts.get(pool) == (running.id,)
    proof = {
        "source_revision": plan["sourceRevision"],
        "mapping_fingerprint": plan["mappingFingerprint"],
        "replaced_paths": plan["replacedPaths"],
        "new_rule_ids": plan["newRuleIds"],
    }
    request = {
        "settings": plan["settings"],
        "expected_revision": saved["revision"],
        "conversion_proof": proof,
    }
    converted = await env.client.put(URL, json=request)
    assert converted.status_code == 200, converted.text
    assert converted.json()["settings"]["limits"] == {
        "missing": {"reserveExempt": [], "maxRunning": 1}
    }
    repeat = await env.client.put(URL, json=request)
    assert repeat.status_code == 409
    current = converted.json()
    later = deepcopy(current["settings"])
    later["limitRules"].append(
        {"id": "independent", "agent": env.agent, "model": "model-y", "maxRunning": 4}
    )
    latest = await env.client.put(
        URL, json={"settings": later, "expected_revision": current["revision"]}
    )
    assert latest.status_code == 200, latest.text
    undo = {**saved["settings"], "schemaVersion": 2, "limitRules": [later["limitRules"][-1]]}
    stale = await env.client.put(
        URL, json={"settings": undo, "expected_revision": current["revision"]}
    )
    assert stale.status_code == 409
    restored = await env.client.put(
        URL, json={"settings": undo, "expected_revision": latest.json()["revision"]}
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["settings"]["schemaVersion"] == 2
    assert restored.json()["settings"]["limits"] == saved["settings"]["limits"]
    assert restored.json()["settings"]["limitRules"] == [later["limitRules"][-1]]

    next_plan = (
        await env.client.post(URL + "/preview", json={"host_id": HOST, "conversion": True})
    ).json()["legacyConversion"]
    assert next_plan["convertible"]
    await create_test_agent(
        env.client,
        name="another-native-agent",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
    )
    stale_mapping = await env.client.put(
        URL,
        json={
            "settings": next_plan["settings"],
            "expected_revision": restored.json()["revision"],
            "conversion_proof": {
                "source_revision": next_plan["sourceRevision"],
                "mapping_fingerprint": next_plan["mappingFingerprint"],
                "replaced_paths": next_plan["replacedPaths"],
                "new_rule_ids": next_plan["newRuleIds"],
            },
        },
    )
    assert stale_mapping.status_code == 409, stale_mapping.text
    assert (await env.client.get(URL)).json()["revision"] == restored.json()["revision"]


@pytest.mark.asyncio
async def test_candidate_and_selection_preview_report_paused_state(preview_env):
    from omnigent.server.session_choice import PAUSED_REASON

    env = preview_env
    env.body["settings"]["limitRules"] = [
        {"id": "pause-base", "agent": env.agent, "maxRunning": 0}
    ]
    env.body["include_running"] = True
    env.hosts.set_offline(HOST)
    cand = (await env.client.post(URL + "/preview", json=env.body)).json()
    assert cand["check"] == {"state": "blocked", "reason": "paused"}
    assert cand["effectiveLimits"]["maxRunning"]["value"] == 0
    assert cand["effectiveLimits"]["maxRunning"]["paused"] is True
    assert cand["effectiveLimits"]["maxRunning"]["bindingRules"][0]["paused"] is True

    selection = (
        await env.client.post(
            URL + "/preview",
            json={
                "mode": "selection",
                "host_id": HOST,
                "settings": {
                    "enabled": True,
                    "schemaVersion": 2,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "presets": [
                        {
                            "id": "p",
                            "name": "P",
                            "links": [{"agent": env.agent, "model": "model-x"}],
                        }
                    ],
                    "hosts": {
                        HOST: {
                            "work": [
                                [
                                    {
                                        "preset": "p",
                                        "links": [{"agent": env.agent, "model": "model-x"}],
                                    }
                                ]
                            ]
                        }
                    },
                    "limitRules": [{"id": "pause-base", "agent": env.agent, "maxRunning": 0}],
                },
            },
        )
    ).json()
    assert selection["outcome"] == "ask"
    assert selection["reason"] == PAUSED_REASON
    assert selection["skipped"][0]["why"] == "paused"

    # Adjusted host row link cap overrides shared preset's non-zero cap in candidate preview.
    adjusted = (
        await env.client.post(
            URL + "/preview",
            json={
                "mode": "candidate",
                "host_id": HOST,
                "work_type": "work",
                "candidate": {"agent_id": env.agent, "model": "model-x"},
                "settings": {
                    "enabled": True,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "presets": [
                        {
                            "id": "p",
                            "name": "P",
                            "links": [{"agent": env.agent, "model": "model-x", "maxRunning": 2}],
                        }
                    ],
                    "hosts": {
                        HOST: {
                            "work": [
                                [
                                    {
                                        "preset": "p",
                                        "adjusted": True,
                                        "links": [
                                            {
                                                "agent": env.agent,
                                                "model": "model-x",
                                                "maxRunning": 0,
                                            }
                                        ],
                                    }
                                ]
                            ]
                        }
                    },
                },
            },
        )
    ).json()
    assert adjusted["check"] == {"state": "blocked", "reason": "paused"}
    assert adjusted["legacyChecks"]["linkMaxRunning"] == 0


@pytest.mark.asyncio
async def test_candidate_preview_matches_paused_adjusted_row_through_provider_alias(preview_env):
    env = preview_env
    env.app.state.user_preferences_store.patch_namespace(
        OWNER, "model_provider_aliases", {"pairs": [["old", "new"]]}
    )
    env.catalogs.upsert(HOST, "codex-native", [{"id": "new/model-x"}], int(time.time()))
    response = await env.client.post(
        URL + "/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "work_type": "work",
            "candidate": {"agent_id": env.agent, "model": "old/model-x"},
            "settings": {
                "enabled": True,
                "workTypes": [{"id": "work", "label": "Work"}],
                "presets": [
                    {
                        "id": "p",
                        "name": "P",
                        "links": [{"agent": env.agent, "model": "old/model-x", "maxRunning": 2}],
                    }
                ],
                "hosts": {
                    HOST: {
                        "work": [
                            [
                                {
                                    "preset": "p",
                                    "adjusted": True,
                                    "links": [
                                        {
                                            "agent": env.agent,
                                            "model": "new/model-x",
                                            "maxRunning": 0,
                                        }
                                    ],
                                }
                            ]
                        ]
                    }
                },
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["check"] == {"state": "blocked", "reason": "paused"}
    assert body["legacyChecks"]["linkMaxRunning"] == 0


@pytest.mark.asyncio
async def test_candidate_preview_matches_modelless_v1_link_and_configured_in_tiers(preview_env):
    env = preview_env
    response = await env.client.post(
        URL + "/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "work_type": "work",
            "candidate": {"agent_id": env.agent},
            "settings": {
                "enabled": True,
                "schemaVersion": 1,
                "workTypes": [{"id": "work", "label": "Work"}],
                "presets": [{"id": "p", "name": "P", "links": [{"agent": env.agent}]}],
                "hosts": {
                    HOST: {
                        "work": [
                            [
                                {
                                    "preset": "p",
                                    "adjusted": True,
                                    "links": [{"agent": env.agent, "maxRunning": 0}],
                                }
                            ]
                        ]
                    }
                },
            },
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configuredInTiers"] is True
    assert body["check"] == {"state": "blocked", "reason": "paused"}
    assert body["legacyChecks"]["linkMaxRunning"] == 0


@pytest.mark.asyncio
async def test_f2_scoped_read_matches_preview_and_includes_reserve_stop_exclude_paused(
    preview_env, db_uri
):
    """Scoped choice read reuses preview/admission state for reserve/stop/exclude/paused."""
    from omnigent.server.session_choice import state_for
    from omnigent.server.session_choice_external import ExternalAdmission, ExternalRefusal
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    env = preview_env
    agents: SqlAlchemyAgentStore = env.app.state.agent_store
    agent2 = agents.create("a" * 31 + "2", "agent-two", "test:///two")
    agent3 = agents.create("a" * 31 + "3", "agent-three", "test:///three")
    agent4 = agents.create("a" * 31 + "4", "agent-four", "test:///four")
    now = time.time()
    env.catalogs.upsert(
        HOST,
        "codex-native",
        [{"id": "model-x", "isDefault": True}, {"id": "model-y"}],
        int(now),
    )
    review_links = [
        {"agent": env.agent, "model": "model-x", "meter": "pool-stop", "effort": "high"},
        {"agent": agent2.id, "model": "model-y", "meter": "pool-reserve", "effort": "high"},
        {"agent": agent3.id, "model": "model-x", "meter": "pool-paused", "effort": "high"},
        {"agent": agent4.id, "model": "model-y", "meter": "pool-cool", "effort": "high"},
    ]
    ext_rule = {
        "host": HOST,
        "agent": agent2.id,
        "admittedByRouter": True,
        "routeTiles": ["pool-reserve"],
    }
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "review", "label": "Review", "ifFull": "ask"}],
        "presets": [{"id": "p0", "name": "P0", "links": review_links}],
        "hosts": {HOST: {"review": [[{"preset": "p0", "links": review_links}]]}},
        "externalAdmission": [ext_rule],
        "limits": {
            "pool-stop": {"reserve": {"mode": "total", "window": "weekly", "stopPct": 5}},
            "pool-reserve": {"reserve": {"mode": "total", "window": "weekly", "pct": 15}},
            "pool-paused": {"maxRunning": 0},
        },
        "limitRules": [
            {
                "id": "rule-stop",
                "agent": env.agent,
                "model": "model-x",
                "reserve": {"mode": "total", "window": "weekly", "stopPct": 5},
            },
            {
                "id": "rule-reserve",
                "agent": agent2.id,
                "model": "model-y",
                "reserve": {"mode": "total", "window": "weekly", "pct": 15},
            },
            {"id": "rule-paused", "agent": agent3.id, "model": "model-x", "maxRunning": 0},
            {
                "id": "rule-cool",
                "agent": agent4.id,
                "model": "model-y",
                "reserve": {"mode": "total", "window": "weekly", "pct": 15},
            },
        ],
    }
    env.app.state.agent_quota_service.report_account(
        OWNER,
        "pool-stop",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 97,
                    "window_minutes": 10080,
                    "resets_at": now + 3600,
                }
            ],
        ),
        now=now,
    )
    env.app.state.agent_quota_service.report_account(
        OWNER,
        "pool-reserve",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 90,
                    "window_minutes": 10080,
                    "resets_at": now + 3600,
                }
            ],
        ),
        now=now,
    )
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    state = state_for(env.app)
    state.cooldowns[(OWNER, "pool-cool")] = now + 500
    parsed_rule = ExternalAdmission.model_validate(ext_rule)
    state.external_admission.exclusions[(OWNER, HOST, agent2.id)] = ExternalRefusal(
        (OWNER, HOST, agent2.id), parsed_rule, now + 400, None
    )

    preview = await env.client.post(
        URL + "/preview", json={"mode": "selection", "host_id": HOST, "work_type": "review"}
    )
    assert preview.status_code == 200, preview.text
    scoped = await env.client.get(URL, params={"target_host": HOST, "profile": "review"})
    assert scoped.status_code == 200, scoped.text
    body = scoped.json()
    assert body["mode"] == "scoped"
    assert body["savedRevision"] == saved.json()["revision"]
    assert body["available"] is False
    assert body["selection"]["outcome"] == preview.json()["outcome"] == "ask"
    assert [item["why"] for item in body["selection"]["skipped"]] == [
        item["why"] for item in preview.json()["skipped"]
    ]
    assert body["exclusions"][agent2.id] >= now + 300
    assert body["cooldowns"]["pool-cool"] >= now + 400
    assert body["pausedAgents"][agent3.id]["paused_models"] == ["model-x"]


@pytest.mark.asyncio
async def test_r1_f3_scoped_get_never_refreshes_catalog_or_prunes_exclusions(
    preview_env, monkeypatch
):
    """Scoped GET is strictly read-only: no catalog sync/upsert or exclusion pruning."""
    from omnigent.host.frames import CAP_CACHED_MODEL_OPTIONS
    from omnigent.server import session_choice_runtime
    from omnigent.server.session_choice import SessionChoice
    from omnigent.server.session_choice_external import ExternalAdmission, ExternalRefusal

    env = preview_env
    agent2_created = await create_test_agent(
        env.client,
        name="pi-two",
        include_llm=False,
        executor={"type": "omnigent", "config": {"harness": "pi-native"}},
    )
    agent2_id = agent2_created["id"]
    now = time.time()

    # Persisted catalogs are intentionally stale/missing with online host advertising capability.
    env.catalogs.upsert(
        HOST,
        "codex-native",
        [{"id": "model-persisted", "isDefault": True}],
        1,
    )
    env.catalogs.upsert(
        HOST,
        "pi-native",
        [{"id": "pi-stale-model", "isDefault": True}],
        1,
    )
    env.app.state.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(
                hello=SimpleNamespace(
                    configured_harnesses=None,
                    capabilities=(CAP_CACHED_MODEL_OPTIONS,),
                )
            )
            if hid == HOST
            else None
        )
    )
    upsert_calls = []
    orig_upsert = env.catalogs.upsert

    def spy_upsert(*args, **kwargs):
        upsert_calls.append(args)
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(env.catalogs, "upsert", spy_upsert)

    async def forbid_sync(*_args, **_kwargs):
        raise AssertionError("_sync_pair must not run on scoped GET")

    from omnigent.server.routes import calling_defaults

    monkeypatch.setattr(calling_defaults, "_sync_pair", forbid_sync)

    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": "p0",
                "name": "P0",
                "links": [
                    {"agent": env.agent, "model": "model-persisted", "effort": "high"},
                    {
                        "agent": agent2_id,
                        "model": "model-missing-in-stale-cache",
                        "effort": "high",
                    },
                ],
            }
        ],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {"agent": env.agent, "model": "model-persisted", "effort": "high"},
                                {
                                    "agent": agent2_id,
                                    "model": "model-missing-in-stale-cache",
                                    "effort": "high",
                                },
                            ],
                        }
                    ]
                ]
            }
        },
        "limitRules": [],
        "externalAdmission": [
            {"host": HOST, "agent": env.agent, "admittedByRouter": True, "routeTiles": ["p0"]}
        ],
    }
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text

    state = state_for(env.app)
    ext_rule = settings["externalAdmission"][0]
    parsed_rule = ExternalAdmission.model_validate(ext_rule)
    active_key = (OWNER, HOST, env.agent)
    expired_key = (OWNER, HOST, agent2_id)
    pending_expired_key = ("resp-expired", "err-expired")
    state.external_admission.exclusions[active_key] = ExternalRefusal(
        active_key, parsed_rule, now + 400, None
    )
    state.external_admission.exclusions[expired_key] = ExternalRefusal(
        expired_key, parsed_rule, now - 10, None
    )
    state.external_admission.pending[pending_expired_key] = ExternalRefusal(
        expired_key, parsed_rule, now - 10, None
    )

    scoped = await env.client.get(URL, params={"target_host": HOST, "profile": "work"})
    assert scoped.status_code == 200, scoped.text
    assert upsert_calls == []
    assert (
        next(row for row in env.catalogs.list([HOST]) if row["harness"] == "pi-native")[
            "fetched_at"
        ]
        == 1
    )
    assert active_key in state.external_admission.exclusions
    assert expired_key in state.external_admission.exclusions
    assert pending_expired_key in state.external_admission.pending
    assert env.agent in scoped.json()["exclusions"]
    assert agent2_id not in scoped.json()["exclusions"]
    # Prove this exact stale pi-native fixture DOES trip _sync_pair when refresh_catalogs=True.
    with pytest.raises(AssertionError, match="_sync_pair must not run on scoped GET"):
        await session_choice_runtime.context_request(
            env.app,
            OWNER,
            HOST,
            SessionChoice.model_validate(settings),
            None,
            refresh_catalogs=True,
        )


@pytest.mark.asyncio
async def test_r1_f9_resolved_preset_carries_winning_row_identity_not_agent_model_rematch(
    preview_env,
):
    """resolvedRow.preset uses winning selector row identity over shared agent+model rows."""
    env = preview_env
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "strategy": "drain",
        "workTypes": [{"id": "review", "label": "Review"}],
        "presets": [
            {
                "id": "preset-capped",
                "name": "Capped",
                "links": [
                    {
                        "agent": env.agent,
                        "model": "model-x",
                        "meter": "meter-busy",
                        "effort": "high",
                    }
                ],
            },
            {
                "id": "preset-winner",
                "name": "Winner",
                "links": [
                    {
                        "agent": env.agent,
                        "model": "model-x",
                        "meter": "meter-free",
                        "effort": "high",
                    }
                ],
            },
        ],
        "hosts": {
            HOST: {
                "review": [
                    [
                        {
                            "preset": "preset-capped",
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": "model-x",
                                    "meter": "meter-busy",
                                    "effort": "high",
                                }
                            ],
                        },
                        {
                            "preset": "preset-winner",
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": "model-x",
                                    "meter": "meter-free",
                                    "effort": "high",
                                }
                            ],
                        },
                    ]
                ]
            }
        },
        "limits": {"meter-busy": {"maxRunning": 1}, "meter-free": {"maxRunning": 2}},
        "limitRules": [],
    }
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    # Occupy meter-busy so Row 0 is skipped and Row 1 (same agent + model) wins.
    from omnigent.server.session_choice import CHOICE_LABEL

    env.app.state.conversation_store.create_conversation(
        agent_id=env.agent,
        kind="sub_agent",
        host_id=HOST,
        workspace="/opt/work/project",
        model_override="model-x",
        parent_conversation_id=env.parent,
        labels={
            SLOT_LABEL: f"admitted@{HOST}@meter-busy@{int(time.time())}",
            CHOICE_LABEL: json.dumps({"pool": "meter-busy", "model": "model-x"}),
        },
    )
    scoped = await env.client.get(URL, params={"target_host": HOST, "profile": "review"})
    assert scoped.status_code == 200, scoped.text
    body = scoped.json()
    assert body["available"] is True
    assert body["resolvedRow"]["preset"] == "preset-winner"


@pytest.mark.asyncio
async def test_r2_1_scoped_get_writes_no_quota_evidence_or_tier_snapshot(
    preview_env, db_uri, monkeypatch
):
    """Scoped GET reads pool quota without persisting tier events or snapshots."""
    from omnigent.server.session_choice_external import ExternalAdmission, ExternalRefusal
    from omnigent.stores.usage_evidence_store import UsageEvidenceStore
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore

    env = preview_env
    evidence = UsageEvidenceStore(db_uri)
    service = env.app.state.agent_quota_service
    # Temporarily detach event_store during setup report_account (app shares db_uri store).
    service.event_store = None
    now = time.time()

    ext_rule = {
        "host": HOST,
        "agent": env.agent,
        "admittedByRouter": True,
        "routeTiles": ["pool-low"],
    }
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "review", "label": "Review"}],
        "presets": [
            {
                "id": "p0",
                "name": "P0",
                "links": [
                    {"agent": env.agent, "model": "model-x", "meter": "pool-low", "effort": "high"}
                ],
            }
        ],
        "hosts": {
            HOST: {
                "review": [
                    [
                        {
                            "preset": "p0",
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": "model-x",
                                    "meter": "pool-low",
                                    "effort": "high",
                                }
                            ],
                        }
                    ]
                ]
            }
        },
        "externalAdmission": [ext_rule],
        "limitRules": [
            {
                "id": "rule-stop",
                "agent": env.agent,
                "model": "model-x",
                "reserve": {"mode": "total", "window": "weekly", "stopPct": 5},
            }
        ],
    }
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text

    # 99% used pushes remaining_pct below low_below_pct, which record_quota_tiers would persist.
    service.report_account(
        OWNER,
        "pool-low",
        usage_report(
            account_product="codex",
            observed_at=now,
            windows=[
                {
                    "id": "weekly",
                    "kind": "weekly",
                    "percent_used": 99,
                    "window_minutes": 10080,
                    "resets_at": now + 3600,
                }
            ],
        ),
        now=now,
    )
    # Activate an external exclusion so external_link_exclusions ALSO evaluates quota readings.
    state = state_for(env.app)
    state.external_admission.exclusions[(OWNER, HOST, env.agent)] = ExternalRefusal(
        (OWNER, HOST, env.agent),
        ExternalAdmission.model_validate(ext_rule),
        now + 400,
        None,
    )

    service.event_store = evidence
    writes: list[tuple[str, object]] = []
    orig_insert = evidence.insert_events_in_session
    orig_snap_write = UsageSnapshotStore.write_in_session

    def spy_insert(*args, **kwargs):
        writes.append(("insert", args))
        return orig_insert(*args, **kwargs)

    def spy_snap_write(session, owner, key, payload):
        writes.append(("snapshot", key))
        return orig_snap_write(session, owner, key, payload)

    monkeypatch.setattr(evidence, "insert_events_in_session", spy_insert)
    monkeypatch.setattr(UsageSnapshotStore, "write_in_session", staticmethod(spy_snap_write))

    assert evidence.read_events(OWNER)[0] == []
    scoped = await env.client.get(URL, params={"target_host": HOST, "profile": "review"})
    assert scoped.status_code == 200, scoped.text
    assert writes == []
    assert evidence.read_events(OWNER)[0] == []
    assert "usage.events.tiers" not in UsageSnapshotStore(db_uri).read(OWNER)


@pytest.mark.asyncio
async def test_cxrouter_live_route_diagnostics_and_candidate_preview_name_judged_pool(
    preview_env, monkeypatch
):
    from types import SimpleNamespace

    from omnigent.host.cxrouter_live_route import LiveRoute
    from tests.server.test_agent_quota import usage_report

    env = preview_env
    now = time.time()
    service = env.app.state.agent_quota_service
    env.catalogs.upsert(
        HOST,
        "codex-native",
        [{"id": "cxrouter/gpt-6.2-sol", "isDefault": True}],
        int(now),
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "debug", "label": "Debug", "ifFull": "ask"}],
        "codexRoutePools": {
            "cxrouter": "krill",
            "krill": "krill",
            "official": "codex-pro",
        },
        "limits": {
            "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
            "codex-pro": {
                "maxRunning": 1,
                "reserve": {"mode": "daily", "window": "7d", "pct": 14.0},
            },
        },
        "presets": [
            {
                "id": "p-sol",
                "name": "Sol",
                "links": [{"agent": env.agent, "model": "cxrouter/gpt-6.2-sol", "effort": "high"}],
            }
        ],
        "hosts": {
            HOST: {
                "debug": [
                    [
                        {
                            "preset": "p-sol",
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": "cxrouter/gpt-6.2-sol",
                                    "effort": "high",
                                }
                            ],
                        }
                    ]
                ]
            }
        },
        "limitRules": [],
    }
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text

    service.report_account(
        OWNER,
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
    service.report_account(
        OWNER,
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
                    hello=SimpleNamespace(configured_harnesses=None, capabilities=()),
                    owner=OWNER,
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

    # 1. Official fresh + ok -> scoped diagnostics picks Sol on codex-pro while krill < 4%.
    scoped_ok = await env.client.get(URL, params={"target_host": HOST, "profile": "debug"})
    assert scoped_ok.status_code == 200, scoped_ok.text
    body_ok = scoped_ok.json()
    assert body_ok["available"] is True
    assert body_ok["selection"]["pool"] == "codex-pro"
    assert body_ok["selection"]["legacyChecks"]["pool"] == "codex-pro"
    assert body_ok["resolvedRow"]["pool"] == "codex-pro"
    assert "poolLabel" not in body_ok["selection"]

    cand_ok = await env.client.post(
        URL + "/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "work_type": "debug",
            "candidate": {"agent_id": env.agent, "model": "cxrouter/gpt-6.2-sol"},
        },
    )
    assert cand_ok.status_code == 200, cand_ok.text
    cand_ok_body = cand_ok.json()
    assert cand_ok_body["check"] == {"state": "passes_checks", "reason": None}
    assert cand_ok_body["legacyChecks"]["pool"] == "codex-pro"
    assert cand_ok_body["lines"][0]["window"] == "7d"
    assert cand_ok_body["lines"][0]["state"] == "ok"

    # 2. Official at line + krill below line -> diagnostics skip reserve and name krill.
    service.report_account(
        OWNER,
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
    scoped_fallback = await env.client.get(URL, params={"target_host": HOST, "profile": "debug"})
    assert scoped_fallback.status_code == 200, scoped_fallback.text
    body_fb = scoped_fallback.json()
    assert body_fb["available"] is False
    skipped_fb = body_fb["selection"]["skipped"][0]
    assert skipped_fb["why"] == "reserve"
    assert skipped_fb["pool"] == "krill"
    assert skipped_fb["legacyChecks"]["pool"] == "krill"
    assert skipped_fb["lines"][0]["window"] == "card"
    assert skipped_fb["lines"][0]["state"] == "warn"
    assert skipped_fb["lines"][0]["remaining_pct"] == pytest.approx(1.14)

    cand_fb = await env.client.post(
        URL + "/preview",
        json={
            "mode": "candidate",
            "host_id": HOST,
            "work_type": "debug",
            "candidate": {"agent_id": env.agent, "model": "cxrouter/gpt-6.2-sol"},
        },
    )
    assert cand_fb.status_code == 200, cand_fb.text
    cand_fb_body = cand_fb.json()
    assert cand_fb_body["check"] == {"state": "blocked", "reason": "reserve"}
    assert cand_fb_body["legacyChecks"]["pool"] == "krill"
    assert cand_fb_body["lines"][0]["window"] == "card"
    assert cand_fb_body["lines"][0]["state"] == "warn"

    notice_fb = await env.client.get(
        URL + "/notice",
        params={"host_id": HOST, "agent_id": env.agent, "model": "cxrouter/gpt-6.2-sol"},
    )
    assert notice_fb.status_code == 200, notice_fb.text
    assert notice_fb.json()["pool"] == "krill"
    assert "warn" in (notice_fb.json()["notice"] or "")

    # 3. Cooldown keeps skipped[].pool canonical; aliased raw limits match legacyChecks & lines.
    from omnigent.server.session_choice import state_for

    env.app.state.user_preferences_store.patch_namespace(
        OWNER, "model_provider_aliases", {"pairs": [["codex-pro", "official-alias"]]}
    )
    orig_readings = service.pool_readings
    monkeypatch.setattr(
        service,
        "pool_readings",
        lambda context, *, now=None, record_evidence=True: {
            ("codex:codex-pro/tier" if k == "codex-pro" else k): (
                v.model_copy(update={"id": "codex:codex-pro/tier"}) if k == "codex-pro" else v
            )
            for k, v in orig_readings(context, now=now, record_evidence=False).items()
        },
    )
    service.report_account(
        OWNER,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now + 2,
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
        now=now + 2,
    )
    state_for(env.app).cooldowns[(OWNER, "codex:codex-pro/tier")] = now + 300
    alias_doc = (await env.client.get(URL)).json()
    alias_settings = alias_doc["settings"]
    alias_settings["schemaVersion"] = 2
    alias_settings.setdefault("limitRules", [])
    alias_settings["codexRoutePools"] = {
        "cxrouter": "krill",
        "official": "codex:official-alias/tier",
    }
    alias_settings["limits"] = {
        "codex:official-alias/tier": {
            "reserve": {"mode": "daily", "window": "7d", "pct": 30},
            "reserveExempt": ["debug"],
        },
        "codex:codex-pro/tier": {"reserve": {"mode": "total", "window": "7d", "pct": 1}},
        "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4}},
    }
    save_alias = await env.client.put(
        URL,
        json={"settings": alias_settings, "expected_revision": alias_doc["revision"]},
    )
    assert save_alias.status_code == 200, save_alias.text
    # At 10%/1d left, alias daily pct=30% warns (exempt -> cooldown); canonical total=1% is ok.
    scoped_cooled = await env.client.get(URL, params={"target_host": HOST, "profile": "debug"})
    assert scoped_cooled.status_code == 200, scoped_cooled.text
    cooled_skipped = scoped_cooled.json()["selection"]["skipped"][0]
    assert (cooled_skipped["why"], cooled_skipped["pool"]) == ("cooldown", "codex:codex-pro/tier")
    assert cooled_skipped["legacyChecks"]["limits"]["reserve"]["pct"] == 30
    assert cooled_skipped["lines"][0]["state"] == "warn"


@pytest.mark.asyncio
async def test_cxrouter_v1_notice_respects_reserve_exempt_and_control_model_map(
    preview_env, monkeypatch
):
    from omnigent.host.cxrouter_live_route import LiveRoute

    env = preview_env
    now = time.time()
    service = env.app.state.agent_quota_service
    prefs = env.app.state.user_preferences_store
    env.catalogs.upsert(
        HOST,
        "codex-native",
        [{"id": "cxrouter/gpt-6.2-sol", "isDefault": True}],
        int(now),
    )
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.helpers._resolve_harness_impl",
        lambda *a, **kw: "codex-native",
    )
    settings = {
        "schemaVersion": 1,
        "enabled": True,
        "defaultWorkType": "debug",
        "workTypes": [{"id": "debug", "label": "Debug", "ifFull": "ask"}],
        "codexRoutePools": {
            "cxrouter": "krill",
            "krill": "krill",
            "official": "codex-pro",
        },
        "limits": {
            "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
            "codex-pro": {
                "reserve": {"mode": "daily", "window": "7d", "pct": 14.0},
                "reserveExempt": ["debug"],
            },
        },
        "presets": [
            {
                "id": "p-sol",
                "name": "Sol",
                "links": [{"agent": env.agent, "model": "cxrouter/gpt-6.2-sol", "effort": "high"}],
            }
        ],
        "hosts": {
            HOST: {
                "debug": [
                    [
                        {
                            "preset": "p-sol",
                            "links": [
                                {
                                    "agent": env.agent,
                                    "model": "cxrouter/gpt-6.2-sol",
                                    "effort": "high",
                                }
                            ],
                        }
                    ]
                ]
            }
        },
    }
    saved = await env.client.put(
        URL, json={"settings": settings, "expected_revision": env.saved["revision"]}
    )
    assert saved.status_code == 200, saved.text
    service.report_account(
        OWNER,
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
    service.report_account(
        OWNER,
        "codex-pro",
        usage_report(
            account_product="codex",
            observed_at=now,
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
        now=now,
    )
    monkeypatch.setattr(
        env.app.state,
        "host_registry",
        SimpleNamespace(
            get=lambda hid: (
                SimpleNamespace(
                    hello=SimpleNamespace(configured_harnesses=None, capabilities=()),
                    owner=OWNER,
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

    # Default work type is reserve-exempt on official -> schema v1 /notice stays on codex-pro.
    notice_exempt = await env.client.get(
        URL + "/notice",
        params={"host_id": HOST, "agent_id": env.agent, "model": "cxrouter/gpt-6.2-sol"},
    )
    assert notice_exempt.status_code == 200, notice_exempt.text
    assert notice_exempt.json()["pool"] == "codex-pro"
    assert "7d" in (notice_exempt.json()["notice"] or "")

    # Agent controls model map is resolved before enumerating pools in v1 /notice.
    monkeypatch.setattr(
        prefs,
        "read_agent_controls",
        lambda *_args: (
            {
                "version": 1,
                "agents": {
                    "codex-native": {
                        "model": {"map": {"krill/gpt-6.2-sol": "cxrouter/gpt-6.2-sol"}}
                    }
                },
            },
            False,
        ),
    )
    notice_mapped = await env.client.get(
        URL + "/notice",
        params={"host_id": HOST, "agent_id": env.agent, "model": "krill/gpt-6.2-sol"},
    )
    assert notice_mapped.status_code == 200, notice_mapped.text
    assert notice_mapped.json()["pool"] == "codex-pro"


@pytest.mark.asyncio
async def test_summary_only_preflight_schema_configured_and_unconfigured_advisory(preview_env):
    from omnigent.runner.tool_dispatch import _execute_session_choice_tool
    from omnigent.tools.builtins.session_choice import SysSessionChoiceReadTool

    env = preview_env
    tool = SysSessionChoiceReadTool()
    assert "summary_only" in tool.properties
    assert "summary_only" in tool.tool_description

    # Unconfigured host still yields advisory native + passive hold entries when summary_only=True.
    now = time.time()
    env.app.state.agent_quota_service.note_reading(
        OWNER,
        HOST,
        "codex",
        {
            "captured_at": now,
            "limits": [
                {
                    "limit_id": "codex",
                    "windows": [
                        {
                            "kind": "secondary",
                            "used_percent": 30.0,
                            "window_duration_mins": 10080,
                            "resets_at": now + 86400,
                        }
                    ],
                }
            ],
        },
        now=now,
    )
    unconf = await env.client.get(URL, params={"target_host": HOST, "summary_only": "true"})
    assert unconf.status_code == 200, unconf.text
    data = unconf.json()
    assert data["reason"] == "session_choice_disabled"
    assert "hosts" not in data
    assert "presets" not in data
    codex_row = next(e for e in data["poolState"] if e["pool"] == "codex")
    assert codex_row["source"] == "native"
    assert codex_row["freshness"] == "fresh"
    assert codex_row["remaining_pct"] == pytest.approx(70.0)

    # Configured two models with different per-model rules never coalesce.
    prefs = env.app.state.user_preferences_store
    settings = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "hosts": {
            HOST: {
                "work": [
                    [
                        {
                            "links": [
                                {"agent": env.agent, "model": "model-x"},
                                {"agent": env.agent, "model": "model-y"},
                            ]
                        }
                    ]
                ]
            }
        },
        "limitRules": [
            {
                "id": "mx",
                "agent": env.agent,
                "model": "model-x",
                "reserve": {"mode": "total", "window": "7d", "stopPct": 10},
            },
            {
                "id": "my",
                "agent": env.agent,
                "model": "model-y",
                "reserve": {"mode": "total", "window": "7d", "stopPct": 25},
            },
        ],
    }
    prefs.replace_session_choice(OWNER, settings, prefs.session_choice(OWNER)["revision"])
    raw_tool_out = await _execute_session_choice_tool(
        "sys_session_choice_read",
        json.dumps({"target_host": HOST, "summary_only": True}),
        server_client=env.client,
    )
    conf_data = json.loads(raw_tool_out)
    assert len(conf_data["poolState"]) == 2
    assert {e["stop_line_pct"] for e in conf_data["poolState"]} == {10.0, 25.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [True, False])
async def test_choice_model_metadata_reads_once_per_request(preview_env, monkeypatch, batch):
    from uuid import UUID

    from omnigent.server.session_choice import SessionChoice
    from omnigent.server.session_choice_runtime import context_request

    env = preview_env
    store = env.app.state.agent_store
    settings = SessionChoice.model_validate(
        dict(env.drafts, presets=[{"id": "p", "name": "P", "links": [{"agent": env.agent}]}])
    )
    missing = "0" * 32
    reads = []

    def read_one(agent_id):
        reads.append([agent_id])
        return store.get(agent_id)

    def read_many(ids):
        reads.append(list(ids))
        return store.get_many(ids)

    lookup = SimpleNamespace(get=read_one)
    if batch:
        lookup.get_many = read_many
    monkeypatch.setattr(env.app.state, "agent_store", lookup)

    async def resolve(*extra):
        return await context_request(
            env.app,
            OWNER,
            HOST,
            settings,
            None,
            additional_agents=extra,
            refresh_catalogs=False,
            load_controls=True,
        )

    request = await resolve(missing, env.agent)
    assert request.effective_models == {env.agent: "model-x"}
    assert request.harnesses == {env.agent: "codex-native"}
    assert missing in request.unavailable
    assert reads == ([[env.agent, missing]] if batch else [[env.agent], [missing]])

    # The SQL store accepts dashed ids but indexes a batch by canonical UUID.
    alternate = str(UUID(env.agent))
    assert (await resolve(alternate)).effective_models[alternate] == "model-x"
    if batch:
        reads.clear()
        extra = [f"{i:032x}" for i in range(1, 1000)]
        request = await resolve(*extra)
        assert all(len(ids) < 999 for ids in reads)
        assert set(extra) <= request.unavailable
        assert request.effective_models == {env.agent: "model-x"}
