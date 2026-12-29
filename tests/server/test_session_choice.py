"""Session selection settings use one validated, revision-checked writer."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from typing import Any, cast

import httpx
import pytest
from pydantic import ValidationError

from omnigent.entities import Conversation
from omnigent.server.session_choice import (
    CHOICE_LABEL,
    PAUSED_REASON,
    SLOT_LABEL,
    ChoiceRequest,
    ChoiceRevisionConflict,
    ChoiceState,
    FloorOff,
    Link,
    candidate_quota,
    choice_document,
    choice_revision,
    choose,
    floor_off_active,
    holds_slot,
    model_family,
    parse_session_choice,
    paused_summary,
    plan_choice,
    pool_of_session,
    quota_reset_at,
    resolve_limit_rules,
)
from omnigent.server.user_preferences_store import (
    SqlAlchemyUserPreferencesStore,
    UserPreferencesValidationError,
    read_collab_settings,
)
from omnigent.usage.contract import UsageAccountView, UsageWindowView
from tests.server.test_user_preferences import _preferences_app

OWNER = "owner@example.test"


@pytest.mark.parametrize(
    "model,rows,requested,expected",
    [
        ("gemini-pro-orchestrator-neon", [], "high", None),
        ("plain", [{"id": "plain", "efforts": []}], "high", None),
        ("limited", [{"id": "limited", "efforts": ["low", "medium"]}], "high", "medium"),
        ("tie", [{"id": "tie", "efforts": ["high", "low"]}], "medium", "low"),
        ("start", [{"id": "start", "start_efforts": ["medium"], "efforts": []}], "high", "medium"),
        (
            "both-prefer-live",
            [{"id": "both-prefer-live", "efforts": ["low"], "start_efforts": ["high"]}],
            "high",
            "low",
        ),
    ],
)
def test_routed_model_effort(model, rows, requested, expected):
    from omnigent.server.session_choice_runtime import _choice_effort

    effort, warning = _choice_effort(requested, "acp:ag-acp", model, rows, named=False)
    assert effort == expected
    assert warning and model in warning and requested in warning
    assert ("ignored" if expected is None else f"mapped to {expected}") in warning


def test_named_model_effort_reports_advertised_levels():
    from fastapi import HTTPException

    from omnigent.server.session_choice_runtime import _choice_effort

    rows = [{"id": "limited", "efforts": ["medium", "low"]}]
    with pytest.raises(HTTPException) as error:
        _choice_effort("high", "acp:example", "limited", rows, named=True)
    assert error.value.status_code == 400
    assert "limited" in error.value.detail and "low, medium" in error.value.detail

    # Model-specific live `efforts` take precedence over server-wide `start_efforts`.
    rows_both = [{"id": "both", "efforts": ["low"], "start_efforts": ["high"]}]
    with pytest.raises(HTTPException) as both_error:
        _choice_effort("high", "acp:example", "both", rows_both, named=True)
    assert both_error.value.status_code == 400
    assert "Supported levels: low." in both_error.value.detail
    assert _choice_effort("low", "acp:example", "both", rows_both, named=True) == ("low", None)


def rules_document(rules):
    return parse_session_choice({"schemaVersion": 2, "limitRules": rules})


@pytest.mark.parametrize("model_first", [False, True])
def test_rule_fields_use_specificity_then_visible_order(model_first):
    base = {
        "id": "base",
        "agent": "agent-a",
        "maxRunning": 3,
        "reserve": {"mode": "total", "window": "weekly", "pct": 20, "stopPct": 5},
    }
    host = {
        "id": "host",
        "agent": "agent-a",
        "host": "host-a",
        "maxRunning": 2,
        "reserve": {"pct": 10},
    }
    model = {
        "id": "model",
        "agent": "agent-a",
        "model": "model-x",
        "maxRunning": 4,
        "reserve": {"stopPct": 2},
    }
    rules = rules_document([base, *([model, host] if model_first else [host, model])]).limit_rules
    result = resolve_limit_rules(rules, agent="agent-a", host="host-a", model="model-x")
    assert result["maxRunning"].value == (4 if model_first else 2)
    assert result["maxRunning"].source_rule_id == ("model" if model_first else "host")
    assert result["maxRunning"].scope.model == ("model-x" if model_first else None)
    assert result["maxRunning"].scope.host == (None if model_first else "host-a")
    assert result["reserve.pct"].value == 10
    assert result["reserve.pct"].source_rule_id == "host"
    assert result["reserve.stopPct"].value == 2
    assert result["reserve.stopPct"].source_rule_id == "model"
    assert result["reserve.mode"].value == "total"
    assert result["reserve.window"].source_rule_id == "base"
    assert result["reserve.window"].specificity == 1
    exact = {
        "id": "exact",
        "agent": "agent-a",
        "host": "host-a",
        "model": "model-x",
        "maxRunning": None,
    }
    exact_rules = rules_document([base, host, model, exact]).limit_rules
    unlimited = resolve_limit_rules(exact_rules, agent="agent-a", host="host-a", model="model-x")
    assert unlimited["maxRunning"].payload() == {
        "defined": True,
        "value": None,
        "sourceRuleId": "exact",
        "specificity": 3,
        "scope": {"agent": "agent-a", "host": "host-a", "model": "model-x"},
    }


def test_specific_looser_cap_overrides_broad_and_identity_is_exact():
    rules = rules_document(
        [
            {"id": "base", "agent": "agent-a", "maxRunning": 3},
            {"id": "specific", "agent": "agent-a", "model": "model-x", "maxRunning": 4},
            {"id": "empty", "agent": "agent-a", "host": "host-a", "model": "model-x"},
        ]
    ).limit_rules
    for host in ("host-a", "other-host"):
        result = resolve_limit_rules(rules, agent="agent-a", host=host, model="model-x")
        assert result["maxRunning"].value == 4
        assert result["maxRunning"].scope.host is None
    for model in ("Model-x", "model-x-extra", "provider/model-x", None):
        assert (
            resolve_limit_rules(rules, agent="agent-a", host="host-a", model=model)[
                "maxRunning"
            ].value
            == 3
        )
    missing = resolve_limit_rules(rules, agent="Agent-a", host="host-a", model="model-x")
    assert missing["maxRunning"].payload() == {
        "defined": False,
        "value": None,
        "sourceRuleId": None,
        "specificity": None,
        "scope": None,
    }


def test_patch_roundtrip_preserves_absence_null_zero_empty_and_copies():
    raw = {
        "schemaVersion": 2,
        "workTypes": [{"id": "work", "label": "Work"}],
        "limitRules": [
            {
                "id": "base",
                "agent": "agent-a",
                "maxRunning": 3,
                "reserve": {"mode": "total", "window": "weekly", "pct": 10, "stopPct": 0},
                "reserveExempt": ["work"],
            },
            {
                "id": "specific",
                "agent": "agent-a",
                "host": "host-a",
                "maxRunning": None,
                "reserve": None,
                "reserveExempt": [],
            },
            {"id": "empty", "agent": "agent-a", "model": "model-x", "reserve": {}},
        ],
    }
    settings = parse_session_choice(raw)
    saved = choice_document(settings)
    assert saved["limitRules"][1]["reserve"] == {"pct": None, "stopPct": None}
    assert saved["limitRules"][1]["maxRunning"] is None
    assert saved["limitRules"][1]["reserveExempt"] == []
    assert saved["limitRules"][0]["reserve"]["stopPct"] == 0
    assert saved["limitRules"][2] == raw["limitRules"][2]
    assert choice_document(parse_session_choice(saved)) == saved
    result = resolve_limit_rules(
        settings.limit_rules, agent="agent-a", host="host-a", model="model-x"
    )
    assert result["reserve.pct"].defined and result["reserve.pct"].value is None
    assert result["reserve.mode"].source_rule_id == "base"
    assert result["reserveExempt"].value == ()
    copied = settings.limit_rules[2].model_copy(update={"max_running": None})
    saved_copy = choice_document(settings.model_copy(update={"limit_rules": (copied,)}))
    assert saved_copy["limitRules"][0]["maxRunning"] is None
    assert "schemaVersion" not in choice_document(parse_session_choice({}))
    assert "limitRules" not in choice_document(parse_session_choice({"schemaVersion": 1}))
    assert choice_document(rules_document([]))["limitRules"] == []
    assert choice_revision(saved) == choice_revision(dict(reversed(list(saved.items()))))


@pytest.mark.parametrize(
    "change",
    [{"maxRunning": value} for value in (-1, True, 1.5)]
    + [
        {"agent": ""},
        {"host": ""},
        {"model": "*"},
        {"reserveExempt": None},
        {"reserve": {"mode": None}},
        {"reserve": {"window": None}},
        {"reserveExempt": ["missing"]},
    ],
)
def test_invalid_rule_patch_is_rejected(change):
    with pytest.raises(ValidationError):
        rules_document([{"id": "rule", "agent": "agent-a", **change}])


@pytest.mark.parametrize("field", ["pct", "stopPct"])
@pytest.mark.parametrize("value", [-1, 101, float("inf"), float("-inf"), float("nan"), True, "10"])
def test_rule_threshold_validation_names_the_invalid_field(field, value):
    with pytest.raises(ValidationError) as error:
        rules_document(
            [
                {
                    "id": "rule",
                    "agent": "agent-a",
                    "reserve": {"mode": "total", "window": "weekly", field: value},
                }
            ]
        )
    assert error.value.errors()[0]["loc"] == ("limitRules", 0, "reserve", field)


@pytest.mark.parametrize(
    "raw",
    [
        {"limitRules": []},
        {"schemaVersion": 1, "limitRules": []},
        {"schemaVersion": 2},
        {"schemaVersion": 3},
        {"schemaVersion": True},
        {"schemaVersion": 2, "limitRules": None},
        {"schemaVersion": 2, "limitRules": [{"id": "same", "agent": "a"}] * 2},
    ],
)
def test_rule_document_version_and_ids_are_strict(raw):
    with pytest.raises(ValidationError):
        parse_session_choice(raw)


def test_composed_threshold_validation_includes_unlisted_combinations_and_order():
    base = {
        "id": "base",
        "agent": "agent-a",
        "reserve": {"mode": "total", "window": "weekly", "pct": 20, "stopPct": 5},
    }
    host = {"id": "host", "agent": "agent-a", "host": "host-a", "reserve": {"pct": 2}}
    model = {"id": "model", "agent": "agent-a", "model": "model-x", "reserve": {"stopPct": 1}}
    # The listed host/model intersection is valid; the host/other-model cell is not.
    with pytest.raises(ValidationError) as error:
        rules_document([base, host, model])
    assert "reserve.stopPct" in str(error.value)
    assert "host-a" in str(error.value) and "base" in str(error.value)
    cancel = {"id": "cancel", "agent": "agent-a", "host": "host-a", "reserve": None}
    rules_document([cancel, host, base])
    safe = {"id": "safe", "agent": "agent-a", "host": "host-a", "reserve": {"pct": 10}}
    rules_document([safe, host, base])
    with pytest.raises(ValidationError):
        rules_document([host, safe, base])
    with pytest.raises(ValidationError, match=r"reserve\.mode"):
        rules_document([{"id": "orphan", "agent": "agent-a", "reserve": {"pct": 0}}])
    rules_document([{"id": "cancel", "agent": "agent-a", "reserve": None}])


@pytest.mark.parametrize("patch", [None, "old-page", {"sessionChoice": {}, "childCap": 4}])
def test_saved_v2_roundtrip_namespace_preserves_null_and_rule_order(db_uri, patch):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    raw = {
        **document(),
        "schemaVersion": 2,
        "limitRules": [
            {"id": "first", "agent": "agent-a", "maxRunning": None},
            {"id": "second", "agent": "agent-a", "maxRunning": 3},
        ],
    }
    saved = save(store, raw)
    store.patch_namespace(OWNER, "session_collab", patch)
    assert store.session_choice(OWNER)["settings"] == saved["settings"]
    same = save(store, dict(reversed(list(saved["settings"].items()))))
    assert same["revision"] == saved["revision"]
    changed = deepcopy(saved["settings"])
    changed["limitRules"].reverse()
    assert save(store, changed)["revision"] != saved["revision"]
    before = store.session_choice(OWNER)
    with pytest.raises(ChoiceRevisionConflict):
        save(store, raw, saved["revision"])
    assert store.session_choice(OWNER) == before


def test_v2_downgrade_rejected_but_undo_keeps_v2_envelope(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    legacy = save(store, document())["settings"]
    converted = save(store, {**legacy, "schemaVersion": 2, "limitRules": []})
    with pytest.raises(ChoiceRevisionConflict, match="version"):
        save(store, legacy, converted["revision"])
    assert store.session_choice(OWNER)["revision"] == converted["revision"]
    undo = save(store, {**legacy, "schemaVersion": 2, "limitRules": []})
    assert undo["settings"]["limits"] == legacy["limits"]
    assert undo["settings"]["schemaVersion"] == 2
    assert save(store, None)["settings"] is None


def inject_stored_choice(store, raw):
    import json

    with store._write_session("inject_choice_fixture") as session:
        store._upsert_row(
            session,
            user_id=OWNER,
            key="settings.session_collab",
            value=json.dumps({"sessionChoice": raw}),
        )


@pytest.mark.parametrize("version,state", [(2, "invalid"), (99, "unsupported")])
def test_bad_stored_choice_remains_visible_and_cannot_downgrade(db_uri, version, state):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    raw = {"schemaVersion": version, "limitRules": [], "enabled": "invalid"}
    inject_stored_choice(store, raw)
    result = store.session_choice(OWNER)
    assert result["settings"] == raw
    assert result["configurationError"]["state"] == state
    parsed = read_collab_settings(store, OWNER)
    assert parsed.session_choice_error["state"] == state
    assert not parsed.session_choice.enabled
    with pytest.raises(ChoiceRevisionConflict):
        save(store, document(), result["revision"])
    assert store.session_choice(OWNER) == result


def _large_choice_document(target_bytes: int, *, with_stop_line: bool = False) -> dict[str, Any]:
    filler = "a" * 4096
    count = (target_bytes // len(filler)) + 2
    limit_rules = (
        [
            {
                "id": "stop-a",
                "agent": "agent-a",
                "reserve": {"mode": "total", "window": "weekly", "stopPct": 5},
            }
        ]
        if with_stop_line
        else []
    )
    return {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": f"p{index}",
                "name": f"Preset {index} {filler}",
                "links": [{"agent": "agent-a", "model": "model-a"}],
            }
            for index in range(count)
        ],
        "limitRules": limit_rules,
    }


def _exact_bytes_choice_document(target_bytes: int) -> dict[str, Any]:
    import json

    base = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": "p0",
                "name": "P",
                "links": [{"agent": "agent-a", "model": "model-a"}],
            }
        ],
        "limitRules": [],
    }
    encoded_base = len(
        json.dumps(
            choice_document(parse_session_choice(base)),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    base["presets"][0]["name"] = "P" + ("a" * (target_bytes - encoded_base))
    return base


def test_session_choice_has_dedicated_size_budget_apart_from_shared_envelope(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(OWNER, "usage_context", {"blob": "u" * (200 * 1024)})

    # 80 KiB doc pushes combined size past 256 KiB; exact 256 KiB doc also fits its own budget.
    for large in (
        _large_choice_document(80 * 1024, with_stop_line=True),
        _exact_bytes_choice_document(256 * 1024),
    ):
        saved = save(store, large)
        assert saved["settings"]["enabled"] is True
        assert store.session_choice(OWNER)["revision"] == saved["revision"]
        assert store.get(OWNER)["settings"]["session_collab"]["sessionChoice"] == saved["settings"]
        assert read_collab_settings(store, OWNER).session_choice.enabled is True
        assert any(user_id == OWNER for user_id, _ in store.namespace_values("session_collab"))
        if large["limitRules"]:
            assert any(owner == OWNER for _, owner, _ in store.stop_line_owners())

    # Sibling namespaces and sibling session_collab keys still save and still enforce 256 KiB.
    store.patch_namespace(OWNER, "session_collab", {"childCap": 4})
    assert read_collab_settings(store, OWNER).child_cap == 4
    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        store.patch_namespace(OWNER, "calling_last", {"blob": "c" * (70 * 1024)})

    # Session choice enforces its own exact 256 KiB budget without disturbing the saved document.
    before = store.session_choice(OWNER)
    with pytest.raises(UserPreferencesValidationError, match="256 KiB"):
        save(store, _exact_bytes_choice_document(256 * 1024 + 1))
    assert store.session_choice(OWNER) == before

    # A stored over-budget row stays visible for recovery without breaking sibling preferences.
    import json

    over_stored = _large_choice_document(260 * 1024, with_stop_line=True)
    with store._write_session("inject_oversized_choice_with_sibling") as session:
        store._upsert_row(
            session,
            user_id=OWNER,
            key="settings.session_collab",
            value=json.dumps({"childCap": 4, "sessionChoice": over_stored}),
        )
    snapshot = store.session_choice(OWNER)
    assert snapshot["configurationError"]["state"] == "invalid"
    collab = read_collab_settings(store, OWNER)
    assert collab.child_cap == 4
    assert not collab.session_choice.enabled
    assert store.get(OWNER)["settings"]["session_collab"]["childCap"] == 4
    store.patch_namespace(OWNER, "agent_badges", {"ok": True})
    assert store.get(OWNER)["settings"]["agent_badges"] == {"ok": True}
    assert not any(owner == OWNER for _, owner, _ in store.stop_line_owners())
    recovered = save(
        store,
        {**document(), "schemaVersion": 2, "limitRules": []},
        snapshot["revision"],
    )
    assert recovered["settings"]["enabled"] is True

    # Intersection validation bounds rule count and selector matrix cells.
    too_many_cells = {
        "schemaVersion": 2,
        "workTypes": [{"id": "work", "label": "Work"}],
        "limitRules": [
            *[
                {"id": f"h{i}", "agent": "agent-a", "host": f"host-{i}", "maxRunning": 1}
                for i in range(70)
            ],
            *[
                {"id": f"m{i}", "agent": "agent-a", "model": f"model-{i}", "maxRunning": 1}
                for i in range(70)
            ],
        ],
    }
    with pytest.raises(ValidationError, match="intersection cell limit"):
        parse_session_choice(too_many_cells)


@pytest.mark.asyncio
async def test_session_choice_api_accepts_large_document_and_rejects_over_budget(db_uri, tmp_path):
    app = _preferences_app(db_uri, tmp_path)
    headers = {"X-Test-User": OWNER}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    ) as client:
        assert (
            await client.patch(
                "/v1/me/preferences/usage_context", json={"value": {"blob": "u" * (200 * 1024)}}
            )
        ).status_code == 200
        initial = (await client.get("/v1/me/session-choice")).json()
        large = _exact_bytes_choice_document(256 * 1024)
        saved = await client.put(
            "/v1/me/session-choice",
            json={"settings": large, "expected_revision": initial["revision"]},
        )
        assert saved.status_code == 200, saved.text
        me = await client.get("/v1/me")
        assert me.status_code == 200, me.text
        assert me.json()["preferences"]["settings"]["session_collab"]["sessionChoice"]["enabled"]
        assert (
            await client.patch("/v1/me/preferences/calling_last", json={"value": {"last": "ok"}})
        ).status_code == 200
        oversized = await client.put(
            "/v1/me/session-choice",
            json={
                "settings": _exact_bytes_choice_document(256 * 1024 + 1),
                "expected_revision": saved.json()["revision"],
            },
        )
        assert oversized.status_code == 422
        assert "256 KiB" in oversized.text
        huge_body = await client.put(
            "/v1/me/session-choice",
            json={
                "settings": _large_choice_document(540 * 1024),
                "expected_revision": saved.json()["revision"],
            },
        )
        assert huge_body.status_code == 413


def test_stop_owner_discovery_includes_scoped_zero_stop_across_workspaces(db_uri):
    from omnigent.db.db_models import workspace_scope

    store = SqlAlchemyUserPreferencesStore(db_uri)
    for workspace, stop in [(0, 0), (17, 5), (18, None)]:
        with workspace_scope(workspace):
            save(
                store,
                {
                    "schemaVersion": 2,
                    "limitRules": [
                        {
                            "id": "stop",
                            "agent": "agent-a",
                            "reserve": {"mode": "total", "window": "weekly", "stopPct": stop},
                        },
                    ],
                },
            )
    assert {workspace for workspace, owner, _ in store.stop_line_owners() if owner == OWNER} == {
        0,
        17,
    }


def conversion_fixture(store):
    from omnigent.server.user_preferences_store import (
        ChoiceConversionProof,
        LegacyChoiceConversionPlan,
    )

    original = document()
    original["limits"]["unmapped"] = {"maxRunning": 2}
    saved = save(store, original)
    target = deepcopy(saved["settings"])
    target.update(
        schemaVersion=2,
        limitRules=[
            {
                "id": "converted",
                "agent": "agent-a",
                "model": "model-x",
                "reserve": {"mode": "daily", "window": "7d", "pct": 5},
            }
        ],
    )
    del target["limits"]["account-a"]
    proof = ChoiceConversionProof(
        source_revision=saved["revision"],
        mapping_fingerprint="mapping-a",
        replaced_paths=(("limits", "account-a"),),
        new_rule_ids=("converted",),
    )
    plan = LegacyChoiceConversionPlan(
        mapping_fingerprint="mapping-a",
        target=parse_session_choice(target),
        replaced_paths=proof.replaced_paths,
        new_rule_ids=proof.new_rule_ids,
    )
    return saved, target, proof, plan


def test_conversion_proof_and_v2_undo_are_one_revision_transaction(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before, target, proof, plan = conversion_fixture(store)
    calls = []

    def fresh(owner, stored):
        calls.append((owner, stored.schema_version))
        return plan

    saved = store.replace_session_choice(
        OWNER, target, before["revision"], conversion_proof=proof, conversion_plan=fresh
    )
    assert calls == [(OWNER, 1)]
    assert saved["settings"]["limits"] == {"unmapped": {"reserveExempt": [], "maxRunning": 2}}
    assert store.session_choice(OWNER)["settings"] == saved["settings"]
    # Undo restores legacy content in v2, keeping an independent later rule.
    later = deepcopy(saved["settings"])
    later["limitRules"].append({"id": "independent", "agent": "agent-b", "maxRunning": None})
    saved_later = save(store, later)
    undo = {**before["settings"], "schemaVersion": 2, "limitRules": [later["limitRules"][-1]]}
    with pytest.raises(ChoiceRevisionConflict):
        store.replace_session_choice(OWNER, undo, saved["revision"])
    restored = store.replace_session_choice(OWNER, undo, saved_later["revision"])
    assert restored["settings"]["limits"] == before["settings"]["limits"]
    assert restored["settings"]["limitRules"] == [later["limitRules"][-1]]


@pytest.mark.parametrize(
    "fault", ["missing-provider", "mapping", "source", "paths", "rules", "unmapped", "target"]
)
def test_conversion_conflict_does_not_half_clear_legacy(db_uri, fault):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    before, target, proof, plan = conversion_fixture(store)

    def provider(owner, stored):
        return plan

    if fault == "missing-provider":
        provider = None
    elif fault == "mapping":
        plan = replace(plan, mapping_fingerprint="changed")
    elif fault == "source":
        proof = proof.model_copy(update={"source_revision": "stale"})
    elif fault == "paths":
        proof = proof.model_copy(update={"replaced_paths": (("limits", "unmapped"),)})
    elif fault == "rules":
        proof = proof.model_copy(update={"new_rule_ids": ("wrong",)})
    elif fault == "unmapped":
        del target["limits"]["unmapped"]
        plan = replace(plan, target=parse_session_choice(target))
    else:
        target["limitRules"][0]["reserve"]["pct"] = 6
    with pytest.raises(ChoiceRevisionConflict):
        store.replace_session_choice(
            OWNER, target, before["revision"], conversion_proof=proof, conversion_plan=provider
        )
    assert store.session_choice(OWNER)["settings"] == before["settings"]
    assert store.session_choice(OWNER)["revision"] == before["revision"]


@pytest.mark.asyncio
async def test_api_version_capabilities_diagnostics_and_conversion_guard(db_uri, tmp_path):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        url = "/v1/me/session-choice"
        read = (await client.get(url)).json()
        assert read["capabilities"]["documentVersions"] == [1, 2]
        saved = await client.put(
            url,
            json={
                "settings": {"schemaVersion": 2, "limitRules": []},
                "expected_revision": read["revision"],
            },
        )
        assert saved.status_code == 200, saved.text
        revision = saved.json()["revision"]
        refused = await client.put(
            url, json={"settings": document(), "expected_revision": revision}
        )
        assert refused.status_code == 409
        bad = await client.put(
            url, json={"settings": {"schemaVersion": 99}, "expected_revision": revision}
        )
        assert bad.status_code == 422
        save(store, None)
        before, target, proof, _ = conversion_fixture(store)
        refused = await client.put(
            url,
            json={
                "settings": target,
                "expected_revision": before["revision"],
                "conversion_proof": proof.model_dump(mode="json"),
            },
        )
        assert refused.status_code == 409
        inject_stored_choice(store, {"schemaVersion": 99, "future": "preserve"})
        read = (await client.get(url)).json()
        assert read["configurationError"]["state"] == "unsupported"
        assert read["settings"] == {"schemaVersion": 99, "future": "preserve"}


@pytest.mark.asyncio
async def test_route_passes_proof_only_to_fresh_owner_scoped_server_plan(db_uri):
    from fastapi import FastAPI

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.child_cap import ChildCapLocks
    from omnigent.server.routes.session_choice import create_session_choice_router
    from tests.server.test_user_preferences import _HeaderAuthProvider

    store = SqlAlchemyUserPreferencesStore(db_uri)
    before, target, proof, plan = conversion_fixture(store)
    calls = []

    def fresh(owner, stored):
        calls.append(owner)
        return plan

    app = FastAPI()
    app.state.child_cap_locks = ChildCapLocks()
    app.include_router(
        create_session_choice_router(store, _HeaderAuthProvider(), conversion_plan=fresh),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        body = {
            "settings": target,
            "expected_revision": before["revision"],
            "conversion_proof": proof.model_dump(mode="json"),
        }
        # The standalone router has no main-app exception-to-HTTP handler.
        with pytest.raises(OmnigentError) as error:
            await client.put("/v1/me/session-choice", json=body)
        assert error.value.code == ErrorCode.UNAUTHORIZED
        other = await client.put(
            "/v1/me/session-choice", json=body, headers={"X-Test-User": "other@example.test"}
        )
        assert other.status_code == 409
        assert calls == []
        result = await client.put(
            "/v1/me/session-choice", json=body, headers={"X-Test-User": OWNER}
        )
        assert result.status_code == 200, result.text
        assert calls == [OWNER]
        assert result.json()["settings"]["limitRules"][0]["id"] == "converted"


@pytest.mark.parametrize("location", ["presets", "hosts"])
def test_conversion_replaces_only_the_proved_link_cap(db_uri, location):
    from omnigent.server.user_preferences_store import (
        ChoiceConversionProof,
        LegacyChoiceConversionPlan,
    )

    store = SqlAlchemyUserPreferencesStore(db_uri)
    original = document()
    if location == "presets":
        link = original["presets"][0]["links"][0]
        path = ("presets", 0, "links", 0, "maxRunning")
    else:
        link = original["hosts"]["host-a"]["implementation"][0][0]["links"][0]
        path = ("hosts", "host-a", "implementation", 0, 0, "links", 0, "maxRunning")
    link.pop("meter")
    link["maxRunning"] = 2
    before = save(store, original)
    target = deepcopy(before["settings"])
    target.update(
        schemaVersion=2,
        limitRules=[{"id": "cap", "agent": "agent-a", "model": "model-x", "maxRunning": 2}],
    )
    entry = target
    for segment in path[:-1]:
        entry = entry[segment]
    del entry[path[-1]]
    proof = ChoiceConversionProof(
        source_revision=before["revision"],
        mapping_fingerprint="mapping",
        replaced_paths=(path,),
        new_rule_ids=("cap",),
    )
    plan = LegacyChoiceConversionPlan(
        "mapping", parse_session_choice(target), proof.replaced_paths, proof.new_rule_ids
    )

    def fresh(owner, stored):
        return plan

    saved = store.replace_session_choice(
        OWNER, target, before["revision"], conversion_proof=proof, conversion_plan=fresh
    )
    assert saved["settings"]["limits"] == before["settings"]["limits"]
    assert saved["settings"]["limitRules"][0]["maxRunning"] == 2


def document():
    links = [
        {"agent": "codex-native", "model": "gpt-example", "meter": "account-a", "effort": "high"}
    ]
    return {
        "enabled": True,
        "workTypes": [{"id": "implementation", "label": "Implementation"}],
        "defaultWorkType": "implementation",
        "presets": [{"id": "code", "name": "Code", "links": deepcopy(links)}],
        "hosts": {
            "host-a": {
                "implementation": [[{"preset": "code", "weight": 2, "links": deepcopy(links)}]]
            }
        },
        "limits": {"account-a": {"reserve": {"mode": "daily", "window": "7d", "pct": 5}}},
    }


def save(store, value, revision=None):
    revision = revision or store.session_choice(OWNER)["revision"]
    return store.replace_session_choice(OWNER, value, revision)


def test_saved_row_name_is_a_snapshot_and_survives_preset_rename(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    value = document()
    value["hosts"]["host-a"]["implementation"][0][0]["name"] = "Original code"
    initial = save(store, value)
    value["presets"][0]["name"] = "Renamed code"
    saved = save(store, value, initial["revision"])
    row = saved["settings"]["hosts"]["host-a"]["implementation"][0][0]
    assert row["name"] == "Original code"
    assert row["adjusted"] is False


@pytest.mark.parametrize("schema_version", [1, 2])
def test_revision_is_atomic_and_other_preferences_survive(db_uri, schema_version):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(OWNER, "session_collab", {"childCap": 3})
    initial = store.session_choice(OWNER)

    def attempt(value):
        try:
            return save(store, value, initial["revision"])
        except ChoiceRevisionConflict:
            return "conflict"

    value = document()
    if schema_version == 2:
        value.update(schemaVersion=2, limitRules=[])
    other = deepcopy(value)
    other["strategy"] = "balance"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [value, other]))
    assert results.count("conflict") == 1
    stored = store.session_choice(OWNER)
    assert stored["revision"] != initial["revision"]
    assert store.get(OWNER)["settings"]["session_collab"]["childCap"] == 3
    assert read_collab_settings(store, OWNER).session_choice.enabled
    assert store.session_choice("another@example.test")["settings"] is None


@pytest.mark.parametrize("patch", [None, {"sessionChoice": {"enabled": False}}, "old-page"])
def test_legacy_patch_cannot_replace_or_clear_document(db_uri, patch):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    saved = save(store, document())
    store.patch_namespace(OWNER, "session_collab", patch)
    assert store.session_choice(OWNER) == {key: saved[key] for key in ("settings", "revision")}
    assert save(store, None)["settings"] is None


def test_initial_migration_is_not_a_choice_writer(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.initialize(
        OWNER,
        {
            "version": 1,
            "settings": {"session_collab": {"sessionChoice": document(), "childCap": 2}},
        },
    )
    assert store.session_choice(OWNER)["settings"] is None
    assert read_collab_settings(store, OWNER).child_cap == 2


def test_normalizes_only_link_edits_and_keeps_unapplied_copies(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    saved = save(store, document())
    changed = deepcopy(saved["settings"])
    row = changed["hosts"]["host-a"]["implementation"][0][0]
    row["weight"] = 7
    changed["presets"][0]["links"][0]["meter"] = "account-b"
    saved = save(store, changed)
    assert saved["corrected"] == []
    assert not saved["settings"]["hosts"]["host-a"]["implementation"][0][0]["adjusted"]
    changed = deepcopy(saved["settings"])
    row = changed["hosts"]["host-a"]["implementation"][0][0]
    row["links"][0]["model"] = "other-model"
    saved = save(store, changed)
    assert saved["corrected"] == ["hosts.host-a.implementation.0.0"]
    row = saved["settings"]["hosts"]["host-a"]["implementation"][0][0]
    assert row["adjusted"]
    row["adjusted"] = False
    saved = save(store, saved["settings"])
    assert saved["corrected"] == ["hosts.host-a.implementation.0.0"]
    changed = deepcopy(saved["settings"])
    row = changed["hosts"]["host-a"]["implementation"][0][0]
    row["links"] = deepcopy(changed["presets"][0]["links"])
    row["adjusted"] = False
    saved = save(store, changed)
    assert saved["corrected"] == []
    assert saved["settings"]["hosts"]["host-a"]["implementation"][0][0]["weight"] == 7
    changed = deepcopy(saved["settings"])
    changed["presets"] = []
    assert save(store, changed)["corrected"] == ["hosts.host-a.implementation.0.0"]


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": 1},
        {"unknown": True},
        {"defaultWorkType": "missing"},
        {"workTypes": [{"id": "Bad id", "label": "Bad id"}]},
        {"workTypes": [{"id": "implementation", "label": "I", "definition": "x" * 501}]},
        {"presets": [{"id": "empty", "name": "Empty", "links": []}]},
    ],
)
def test_strict_document_and_fail_safe_runtime(db_uri, change):
    bad = {**document(), **change}
    with pytest.raises(ValidationError):
        parse_session_choice(bad)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    # Persisted older/corrupt data may be read; it must turn selection off.
    from omnigent.server.user_preferences_store import _parse_collab_settings

    assert not _parse_collab_settings({"sessionChoice": bad}).session_choice.enabled
    assert not read_collab_settings(store, OWNER).session_choice.enabled


@pytest.mark.asyncio
async def test_api_registered_owner_scoped_revision_and_field_errors(db_uri, tmp_path):
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {"X-Test-User": OWNER}
        url = "/v1/me/session-choice"
        initial = (await client.get(url, headers=headers)).json()
        route_pools = {"route-a": "pool-a"}
        body = {
            "settings": {**document(), "codexRoutePools": route_pools},
            "expected_revision": initial["revision"],
        }
        result = await client.put(url, headers=headers, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["corrected"] == []
        assert (await client.get(url, headers=headers)).json()["settings"]["codexRoutePools"] == (
            route_pools
        )
        assert (await client.put(url, headers=headers, json=body)).status_code == 409
        bad = deepcopy(result.json()["settings"])
        bad["hosts"]["host-a"]["implementation"][0][0]["weight"] = 12
        failed = await client.put(
            url,
            headers=headers,
            json={"settings": bad, "expected_revision": result.json()["revision"]},
        )
        assert failed.status_code == 422
        assert "weight" in failed.text
        assert (await client.get(url, headers={"X-Test-User": "other@example.test"})).json()[
            "settings"
        ] is None
        assert (await client.get(url)).status_code == 401


@pytest.mark.asyncio
async def test_fallback_mode_round_trips_without_changing_return_copies(db_uri, tmp_path):
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/v1/me/session-choice"
        headers = {"X-Test-User": OWNER}
        value: dict[str, Any] = document()
        preset = value["presets"][0]["links"]
        row = value["hosts"]["host-a"]["implementation"][0][0]["links"]
        for links in (preset, row):
            links.append({"agent": "alternate", "model": "example-fallback"})
        initial = (await client.get(url, headers=headers)).json()

        async def put(revision):
            return await client.put(
                url, headers=headers, json={"settings": value, "expected_revision": revision}
            )

        base = (await put(initial["revision"])).json()
        for return_mode in ("return", None):
            for links in (preset, row):
                links[1]["fallbackMode"] = return_mode
            returned = await put(base["revision"])
            assert returned.status_code == 200, returned.text
            assert returned.json() == base
            saved = (await client.get(url, headers=headers)).json()
            assert saved["revision"] == base["revision"]
            assert saved["settings"] == base["settings"]
        for links in (preset, row):
            links[1]["fallbackMode"] = "drain"
        drained = await put(base["revision"])
        assert drained.status_code == 200, drained.text
        saved = (await client.get(url, headers=headers)).json()
        assert saved["revision"] != base["revision"]
        assert saved["settings"]["presets"][0]["links"][1]["fallbackMode"] == "drain"
        assert saved["settings"]["hosts"]["host-a"]["implementation"][0][0]["adjusted"] is False
        assert (
            saved["settings"]["hosts"]["host-a"]["implementation"][0][0]["links"][1][
                "fallbackMode"
            ]
            == "drain"
        )
        assert saved["runtime"] == {"settingsRevision": saved["revision"], "drainLocks": []}
        row[1]["fallbackMode"] = "sideways"
        assert (await put(saved["revision"])).status_code == 422


@pytest.mark.asyncio
async def test_floor_controls_and_preview_use_owner_tiles_without_changing_document(
    db_uri, tmp_path
):
    import time

    from omnigent.stores.host_store import HostStore
    from omnigent.usage.contract import UsageReport

    hosts = HostStore(db_uri)
    host = "1" * 32
    hosts.upsert_on_connect(host, "sample-host", OWNER)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts)
    agent_id = "a" * 32
    app.state.agent_store.create(agent_id, "code", "test:///bundle")
    settings = document()
    settings["hosts"] = {host: settings["hosts"]["host-a"]}
    settings["presets"][0]["links"][0]["agent"] = agent_id
    settings["hosts"][host]["implementation"][0][0]["links"][0]["agent"] = agent_id
    now = time.time()
    app.state.agent_quota_service.report_account(
        OWNER,
        "account-a",
        UsageReport.model_validate(
            {
                "observed_at": now,
                "windows": [
                    {
                        "id": "7d",
                        "percent_used": 90,
                        "window_minutes": 10080,
                        "resets_at": now + 4 * 86400,
                    }
                ],
            }
        ),
        now=now,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        url = "/v1/me/session-choice"
        revision = (await client.get(url)).json()["revision"]
        saved = await client.put(url, json={"settings": settings, "expected_revision": revision})
        assert saved.status_code == 200, saved.text
        revision = saved.json()["revision"]
        preview = await client.post(url + "/preview", json={"host_id": host})
        assert preview.status_code == 200 and preview.json()["outcome"] == "ask", preview.text
        query_preview = await client.get(url + "/preview", params={"host_id": host})
        assert query_preview.status_code == 200, query_preview.text
        assert query_preview.json() == preview.json()
        floor = await client.post(url + "/floor", json={"tile": "account-a", "off": True})
        assert floor.status_code == 200, floor.text
        assert floor.json()["account-a"]["until"] == "reset"
        assert (await client.get(url)).json()["revision"] == revision
        for _ in range(2):
            preview = await client.post(url + "/preview", json={"host_id": host})
            assert preview.json()["outcome"] == "pick", preview.text
        from omnigent.server.session_choice import state_for

        assert state_for(app).counters == {}
        meters = await client.get(url + f"/meters?host_id={host}")
        assert (
            meters.json()["products"]["codex-native"]
            == meters.json()["products"]["codex"]
            == "codex"
        )
        assert meters.json()["products"]["ag-acp"] == "antigravity"
        assert meters.json()["floors"]["account-a"]["active"]
        assert (
            await client.post(url + "/floor", json={"tile": "missing", "off": True})
        ).status_code == 409
        assert (
            await client.post(
                url + "/floor", json={"tile": "account-a", "off": True, "keep": True}
            )
        ).json()["account-a"]["until"] == "manual"
        assert (
            await client.post(url + "/floor", json={"tile": "account-a", "off": False})
        ).json() == {}
        result = await client.put(url, json={"settings": settings, "expected_revision": revision})
        assert result.status_code == 200, result.text


@pytest.mark.asyncio
async def test_save_reads_per_host_antigravity_pool_past_a_tier_line(db_uri, tmp_path):
    import time

    from omnigent.host.frames import AntigravityUsageBuckets
    from omnigent.stores.host_store import HostStore

    hosts = HostStore(db_uri)
    host = "1" * 32
    hosts.upsert_on_connect(host, "sample-host", OWNER)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts)
    agent_id = "a" * 32
    app.state.agent_store.create(agent_id, "code", "test:///bundle")
    window = {"percent_used": 90, "resets_at": int(time.time()) + 3600}
    app.state.agent_quota_service.note_antigravity_usage(
        OWNER,
        host,
        AntigravityUsageBuckets.model_validate({"gemini": {}, "claude-gpt": {"7d": window}}),
    )
    settings = {
        "schemaVersion": 2,
        "limitRules": [{"id": "base", "agent": agent_id, "maxRunning": 3}],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        url = "/v1/me/session-choice"
        revision = (await client.get(url)).json()["revision"]
        saved = await client.put(url, json={"settings": settings, "expected_revision": revision})
        assert saved.status_code == 200, saved.text
    rows = app.state.agent_quota_service.event_store.read_events(OWNER)[0]
    assert {row["source"] for row in rows} == {f"quota:native:antigravity:{host}:claude-gpt"}


@pytest.mark.asyncio
async def test_session_choice_meters_maps_host_agy_acp_harnesses_to_antigravity(db_uri, tmp_path):
    from types import SimpleNamespace

    from omnigent.stores.host_store import HostStore

    hosts = HostStore(db_uri)
    host_id = "2" * 32
    hosts.upsert_on_connect(host_id, "AG Host", OWNER)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts)
    app.state.host_registry = SimpleNamespace(
        get=lambda hid, workspace_id=0: (
            SimpleNamespace(
                owner=OWNER,
                hello=SimpleNamespace(
                    codex_rate_limits=None,
                    capabilities=("agy_acp_permissions:acp:custom-ag",),
                    configured_harnesses={
                        "acp:ag": True,
                        "acp:custom-ag": True,
                        "acp:other": True,
                    },
                ),
            )
            if hid == host_id
            else None
        ),
        online_host_ids=lambda workspace_id=0: [host_id],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        response = await client.get(f"/v1/me/session-choice/meters?host_id={host_id}")
        assert response.status_code == 200, response.text
        products = response.json()["products"]
        assert products["ag-acp"] == "antigravity"
        assert products["acp:ag"] == "antigravity"
        assert products["acp:custom-ag"] == "antigravity"
        assert products.get("acp:other") != "antigravity"


@pytest.mark.asyncio
async def test_session_choice_meters_reports_cxrouter_live_route_pool(
    db_uri, tmp_path, monkeypatch
):
    import time
    from types import SimpleNamespace

    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.stores.host_store import HostStore

    hosts = HostStore(db_uri)
    host_id = "3" * 32
    hosts.upsert_on_connect(host_id, "Relay Host", OWNER)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts)
    connection = SimpleNamespace(
        owner=OWNER,
        hello=SimpleNamespace(codex_rate_limits=None, capabilities=(), configured_harnesses={}),
    )
    app.state.host_registry = SimpleNamespace(
        get=lambda hid, workspace_id=0: connection if hid == host_id else None,
        online_host_ids=lambda workspace_id=0: [host_id],
    )
    live: dict[str, LiveRoute | None] = {"route": None}
    monkeypatch.setattr(
        "omnigent.server.session_choice_runtime.codex_relay_route",
        lambda app, owner, host: live["route"] if host == host_id else None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        url = "/v1/me/session-choice"
        initial = (await client.get(url)).json()
        route_pools = {
            "cxrouter": "pool-krill",
            "official": "pool-official",
            "krill": "pool-krill",
        }
        settings = {
            "enabled": True,
            "strategy": "drain",
            "workTypes": [],
            "presets": [],
            "hosts": {},
            "abilityOrder": [],
            "limits": {},
            "codexRoutePools": route_pools,
        }
        saved = await client.put(
            url, json={"settings": settings, "expected_revision": initial["revision"]}
        )
        assert saved.status_code == 200, saved.text
        meters = f"{url}/meters?host_id={host_id}"
        first = await client.get(meters)
        assert first.status_code == 200, first.text
        unknown = first.json()["codex_route"]
        assert unknown == {"route": None, "at": None, "pool": None, "fallback_pool": "pool-krill"}
        at = time.time()
        live["route"] = LiveRoute("official", ("official", "krill"), at)
        current = (await client.get(meters)).json()["codex_route"]
        assert current == {
            "route": "official",
            "at": at,
            "pool": "pool-official",
            "fallback_pool": "pool-krill",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("tile", ["claude", "claude-pro"])
async def test_floor_until_reset_with_board_disabled_reads_host_scoped_report(
    db_uri, tmp_path, tile
):
    import time

    app = _preferences_app(db_uri, tmp_path)
    service = app.state.agent_quota_service
    service.usage_enabled = False
    now = time.time()
    service.report(
        OWNER,
        "host-a",
        "claude",
        {
            "captured_at": now,
            "windows": [
                {
                    "label": "7d",
                    "used_percent": 90,
                    "duration_mins": 10080,
                    "resets_at": now + 86400,
                },
            ],
        },
        now=now,
    )
    if tile != "claude":
        from omnigent.usage.contract import UsageReport

        service.report_account(
            OWNER,
            tile,
            UsageReport.model_validate(
                {
                    "observed_at": now,
                    "windows": [
                        {
                            "id": "7d",
                            "percent_used": 90,
                            "window_minutes": 10080,
                            "resets_at": now + 86400,
                        }
                    ],
                }
            ),
            now=now,
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        floor = await client.post("/v1/me/session-choice/floor", json={"tile": tile, "off": True})
    assert floor.status_code == 200, floor.text
    assert floor.json()[tile]["windows"]["7d"] == [now + 86400, 90]


NOW = 2_000_000


def table(weights=(2, 1), *, strategy="drain", tiers=None, **changes):
    rows = [
        {
            "preset": f"p{index}",
            "weight": weight,
            "links": [
                {"agent": f"agent-{index}", "model": f"model-{index}", "meter": f"pool-{index}"}
            ],
        }
        for index, weight in enumerate(weights)
    ]
    return parse_session_choice(
        {
            "enabled": True,
            "strategy": strategy,
            "workTypes": [{"id": "work", "label": "Work"}],
            "presets": [
                {"id": row["preset"], "name": row["preset"], "links": row["links"]} for row in rows
            ],
            "hosts": {"host-a": {"work": tiers or [rows]}},
            **changes,
        }
    )


def reading(pool="pool-0", *, used=40, days=4, state="ok", pace=70, freshness="fresh"):
    return UsageAccountView(
        id=pool,
        kind="account",
        display_name=pool,
        state=state,
        pace_pct=pace,
        freshness=freshness,
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                percent_used=used,
                remaining_pct=100 - used,
                window_minutes=10080,
                resets_at=NOW + days * 86400,
                state=state,
            )
        ],
    )


def pick(
    settings,
    *,
    counters=None,
    readings=None,
    running=None,
    floors=None,
    request=None,
    name="work",
    now=NOW,
):
    return choose(
        settings,
        name,
        request or ChoiceRequest(OWNER, "host-a"),
        readings or {},
        running if running is not None else {},
        floors or {},
        {},
        counters if counters is not None else {},
        now=now,
    )


def test_silent_pool_is_skipped_even_with_a_cached_provider_exhaustion():
    state = ChoiceState()
    state.exhausted[(OWNER, "pool-0")] = NOW + 86400
    silent = reading(state="disabled", freshness="old")
    views = state.quota_readings(OWNER, {"pool-0": silent}, NOW)
    chosen = pick(table(), readings=views)
    assert chosen.pool == "pool-1"
    assert chosen.skipped[0].why == "paused"

    state.exhausted.clear()
    views = state.quota_readings(OWNER, {"pool-0": reading()}, NOW)
    assert pick(table(), readings=views).pool == "pool-0"


def fallback_table(*, second_mode="drain", third_mode="return", **changes):
    links = [
        {"agent": "route-primary", "model": "gpt-primary", "meter": "pool-0"},
        {
            "agent": "alternate",
            "model": "gpt-alternate",
            "meter": "pool-1",
            "fallbackMode": second_mode,
        },
        {"agent": "other", "model": "claude-other", "meter": "pool-2", "fallbackMode": third_mode},
    ]
    return table(tiers=[[{"links": links}]], **changes)


def test_drain_matches_route_reconciliation_sequence():
    settings = fallback_table()
    revision = choice_revision(choice_document(settings))
    request = ChoiceRequest(OWNER, "host-a")
    locks = {}
    steps = [
        ((0,), "pool-1", True, False),
        ((), "pool-1", False, False),
        ((0, 1), "pool-2", False, True),
        ((0,), "pool-1", True, False),
        ((), "pool-1", False, False),
        ((1,), "pool-0", False, True),
        ((), "pool-0", False, False),
    ]
    for index, (closed, expected, sets, drops) in enumerate(steps):
        readings = {f"pool-{n}": reading(f"pool-{n}", used=100) for n in closed}
        counters = {}
        result = plan_choice(
            settings,
            "work",
            request,
            readings,
            {},
            {},
            {},
            counters,
            now=NOW + index,
            drain_locks=locks,
            settings_revision=revision,
        )
        assert counters == {}
        assert result.choice.pool == expected
        assert bool(result.lock) == sets
        assert bool(result.drops) == drops
        for lock in result.drops:
            assert locks.pop(lock.key) == lock
        if result.lock:
            locks[result.lock.key] = result.lock
        if locks and not sets:
            assert "Continuing to drain" in result.choice.reason
            assert next(iter(locks.values())).since < NOW + index


def test_drain_uses_reserve_but_ignores_busy_and_return():
    limits = {"pool-0": {"maxRunning": 1, "reserve": {"mode": "total", "window": "7d", "pct": 20}}}
    settings = fallback_table(limits=limits)
    request = ChoiceRequest(OWNER, "host-a")
    busy = plan_choice(
        settings,
        "work",
        request,
        {},
        {"pool-0": ("running",)},
        {},
        {},
        {},
        now=NOW,
        drain_locks={},
    )
    assert busy.choice.pool == "pool-1" and busy.lock is None
    assert busy.choice.skipped[0].why == "busy"
    reserved = {"pool-0": reading(used=90)}
    drained = plan_choice(
        settings, "work", request, reserved, {}, {}, {}, {}, now=NOW, drain_locks={}
    )
    assert drained.choice.skipped[0].why == "reserve" and drained.lock is not None
    for returned_readings, expected in ((reserved, "pool-1"), ({}, "pool-0")):
        returned = plan_choice(
            fallback_table(second_mode="return", limits=limits),
            "work",
            request,
            returned_readings,
            {},
            {},
            {},
            {},
            now=NOW,
            drain_locks={},
        )
        assert returned.choice.pool == expected and returned.lock is None


def test_drain_keeps_request_filtered_lock_until_actual_closure():
    settings = fallback_table(third_mode="drain", limits={"pool-2": {"maxRunning": 1}})
    request = ChoiceRequest(OWNER, "host-a")
    stopped = {f"pool-{n}": reading(f"pool-{n}", used=100) for n in (0, 1)}
    first = plan_choice(
        settings, "work", request, stopped, {}, {}, {}, {}, now=NOW, drain_locks={}
    )
    lock = first.lock
    assert lock is not None and first.choice.pool == "pool-2"
    readings = {"pool-0": stopped["pool-0"]}

    def retry(request, *, running=None, cooldowns=None, extra_readings=None):
        return plan_choice(
            settings,
            "work",
            request,
            readings | (extra_readings or {}),
            running or {},
            {},
            cooldowns or {},
            {},
            now=NOW + 1,
            drain_locks={lock.key: lock},
        )

    caller_filter = replace(request, differ_family=model_family("claude-other"))
    busy = {"pool-2": ("running",)}
    preview = replace(request, preview=True, exclude=("pool-2",))
    for result, skipped in (
        (retry(request, running=busy), "busy"),
        (retry(caller_filter), "same_family"),
        (retry(preview), "excluded"),
    ):
        assert result.choice.pool == "pool-1"
        assert result.choice.skipped[0].why == skipped
        assert result.drops == () and result.lock is None
    assert retry(request).choice.pool == "pool-2"
    for result in (
        retry(request, running=busy, cooldowns={"pool-2": NOW + 40}),
        retry(caller_filter, extra_readings={"pool-2": reading("pool-2", used=100)}),
        retry(replace(request, link_exclusions={"other": NOW + 40})),
    ):
        assert result.choice.pool == "pool-1"
        assert result.drops == (lock,)
        assert result.lock is not None and result.lock.pool == "pool-1"


def test_drain_lock_save_validates_saved_rows_and_preserves_since(db_uri):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    document = cast(dict[str, Any], choice_document(fallback_table()))
    original = document["hosts"]["host-a"]["work"][0][0]["links"]
    document["hosts"]["host-a"]["work"].append(
        [{"links": [{"agent": "different-head"}, original[1]]}]
    )
    saved = save(store, document)
    snapshot = store.session_choice_snapshot(OWNER)
    planned = plan_choice(
        parse_session_choice(saved["settings"]),
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {"pool-0": reading(used=100)},
        {},
        {},
        {},
        {},
        now=NOW,
        drain_locks=snapshot.locks,
        settings_revision=snapshot.revision,
    )
    lock = planned.lock
    assert lock is not None

    def replace_links(links, *, other_row=None, swap=False):
        changed = deepcopy(saved["settings"])
        tiers = changed["hosts"]["host-a"]["work"]
        tiers[0][0]["links"] = links
        if other_row is not None:
            tiers[1][0]["links"] = other_row
        if swap:
            tiers.reverse()
        return save(store, changed)

    assert store.apply_drain_lock_delta(OWNER, snapshot, admitted=lock)
    assert store.session_choice_snapshot(OWNER).revision == snapshot.revision
    swap_inside_row = replace_links([original[0], original[2], original[1]])
    after = store.session_choice_snapshot(OWNER)
    assert after.locks[lock.key].since == NOW
    assert after.locks[lock.key].settings_revision == swap_inside_row["revision"]

    for links, other_row, swap in (
        (original, None, True),
        ([{"agent": "preset-head"}, *original[1:]], None, False),
        ([*original, original[1]], None, False),
        (original, original, False),
        ([original[1], original[0], original[2]], None, False),
        ([original[0], {**original[1], "fallbackMode": "return"}, original[2]], None, False),
    ):
        save(store, saved["settings"])
        current = store.session_choice_snapshot(OWNER)
        current_lock = lock.model_copy(update={"settings_revision": current.revision})
        store.apply_drain_lock_delta(OWNER, current, admitted=current_lock)
        assert store.session_choice_snapshot(OWNER).locks
        replace_links(links, other_row=other_row, swap=swap)
        assert store.session_choice_snapshot(OWNER).locks == {}
        save(store, saved["settings"])
        assert store.session_choice_snapshot(OWNER).revision == current.revision
        assert not store.apply_drain_lock_delta(OWNER, current, admitted=current_lock)
        assert store.session_choice_snapshot(OWNER).locks == {}


def test_drain_proposal_belongs_to_weighted_winner():
    settings = cast(dict[str, Any], choice_document(fallback_table()))
    tier = settings["hosts"]["host-a"]["work"][0]
    other = deepcopy(tier[0])
    other["weight"] = 4
    other["links"][1].update(agent="weighted", model="gpt-weighted", meter="pool-3")
    tier.append(other)
    plan = plan_choice(
        parse_session_choice(settings),
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {"pool-0": reading(used=100)},
        {},
        {},
        {},
        {},
        now=NOW,
        drain_locks={},
    )
    assert plan.choice.pool == "pool-3"
    assert plan.lock is not None and plan.lock.key == ("host-a", "work", 0, 1)


def test_drain_lock_merges_simultaneous_owner_host_writes(db_uri):
    settings = cast(dict[str, Any], choice_document(fallback_table()))
    settings["hosts"]["host-b"] = deepcopy(settings["hosts"]["host-a"])
    store = SqlAlchemyUserPreferencesStore(db_uri)
    save(store, settings)
    snapshot = store.session_choice_snapshot(OWNER)

    def admit(host):
        plan = plan_choice(
            parse_session_choice(snapshot.document),
            "work",
            ChoiceRequest(OWNER, host),
            {"pool-0": reading(used=100)},
            {},
            {},
            {},
            {},
            now=NOW,
            drain_locks=snapshot.locks,
            settings_revision=snapshot.revision,
        )
        assert plan.lock is not None
        return store.apply_drain_lock_delta(OWNER, snapshot, admitted=plan.lock)

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert all(executor.map(admit, ("host-a", "host-b")))
    after = SqlAlchemyUserPreferencesStore(db_uri).session_choice_snapshot(OWNER)
    assert set(after.locks) == {("host-a", "work", 0, 0), ("host-b", "work", 0, 0)}
    assert after.revision == snapshot.revision
    assert store.session_choice_snapshot("other@example.test").locks == {}


def test_exhausted_without_reset_is_skipped_without_an_invented_until():
    exhausted = reading(used=100)
    exhausted.windows[0].resets_at = None
    result = pick(table(), readings={"pool-0": exhausted})
    assert result.pool == "pool-1"
    assert result.skipped[0].why == "exhausted"
    assert result.skipped[0].until is None


@pytest.mark.parametrize(
    "message,seconds",
    [
        ("Individual quota reached. Resets in 132h0m26s", 475226),
        ("Error: Quota exceeded. Resets in 1d 2h 3m 4s.", 93784),
        ("Individual quota reached. Resets in 20m", 1200),
        ("⚠ Third-party quota reached. Please try again later. Resets in 2h15m", 8100),
        (
            "[antigravity: Error: RESOURCE_EXHAUSTED (code 429): "
            "Third-party quota reached. Resets in 45m]",
            2700,
        ),
        ("Individual quota reached. Resets in 0s", None),
        ("Individual quota reached. Resets in -1h", None),
        ("Individual quota reached. Resets in 1.5h", None),
        ("Individual quota reached. Resets in 9999h", None),
        ("Individual quota reached. Resets in 12hours", None),
        ("Individual quota reached. Resets in unknown", None),
        ("HTTP 429: too many requests", None),
        ("The docs say: Individual quota reached. Resets in 1h", None),
    ],
)
def test_explicit_provider_quota_reset(message, seconds):
    assert quota_reset_at(message, NOW) == (NOW + seconds if seconds else None)


CC_SWITCH_LIVE_REFUSAL = (
    "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
    "Provider: OpenAI Official; model: gpt-6.2-sol; cause: Codex 官方额度保护: "
    "每周 98.00% ≥ 98%（重置 2026-11-22T03:19:03Z）"
)


@pytest.mark.parametrize(
    "message,reset",
    [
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
        (
            "Claude Code terminal did not become ready within 30.1s (...). "
            "The message was not delivered. Last terminal output:\n" + CC_SWITCH_LIVE_REFUSAL,
            None,
        ),
        (
            "Claude Code terminal did not become ready within 30.1s (...). "
            "The message was not delivered. Last captured terminal output:\n"
            + CC_SWITCH_LIVE_REFUSAL,
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly 98.00% ≥ 98% "
            "(reset: 2027-11-19T03:19:03+00:00)",
            "2027-11-19T03:19:03+00:00",
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly; detail: retry later; "
            "reset: 2026-11-22T03:19:03Z",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex 官方额度保护: 每周\n重置: 2026-11-22T03:19:03Z",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex 官方额度保护: 每周 98.00% ≥ 98%（重置:\n"
            "2026-11-22T03:19:03Z）",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex 官方额度保护: 每周 98.00% ≥ 98%（重置\n"
            "2026-11-22T03:19:03Z）",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly 98.00% ≥ 98% "
            "(reset\n:2026-11-22T03:19:03Z)",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            '{"cause":"Codex quota protection: weekly","reset":"2026-11-22T03:19:03Z"}',
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly (reset: 2026-11-22T03:19:03)",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly. "
            "Account metadata reset: 2026-11-22T03:19:03Z",
            None,
        ),
        (
            "unexpected status 500 Internal Server Error: upstream returned "
            '"unexpected status 403 Forbidden: Codex quota protection: weekly '
            '98.00% ≥ 98% (reset: 2026-11-22T03:19:03Z)"',
            None,
        ),
        (
            "unexpected status 403 Forbidden: Other Provider local proxy failed ... "
            "cause: Codex quota protection: weekly 98.00% ≥ 98% "
            "(reset: 2026-11-22T03:19:03Z)",
            None,
        ),
        (
            "unexpected status 403 Forbidden: quota exceeded; reset: 2026-11-22T03:19:03+00:00",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly (reset: 2026-11-18T03:19:02+00:00)",
            None,
        ),
        (
            "unexpected status 403 Forbidden: CC Switch local proxy failed ... "
            "cause: Codex quota protection: weekly (reset: 2027-11-20T03:19:03+00:00)",
            None,
        ),
    ],
)
def test_quota_protection_absolute_reset(message, reset):
    now = datetime.fromisoformat("2026-11-18T03:19:03+00:00").timestamp()
    expected = datetime.fromisoformat(reset).timestamp() if reset else None
    assert quota_reset_at(message, now) == expected


def test_non_quota_router_refusals_do_not_trigger_quota_reset_and_keep_family_skip_wording():
    import json

    from omnigent.router_refusal import RouterRefusalInfo
    from omnigent.server.session_choice import _pool_recovery_skip

    busy_json = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "busy",
                "refusal": {"pool": "codex", "reason": "health", "clears_at": NOW + 120},
            }
        }
    )
    auth_json = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "auth",
                "refusal": {"pool": "codex", "reason": "auth", "clears_at": NOW + 120},
            }
        }
    )
    assert quota_reset_at(busy_json, NOW) is None
    assert quota_reset_at(auth_json, NOW) is None

    skip = _pool_recovery_skip(
        "cooldown",
        Link(agent="agent-a"),
        "codex",
        until=NOW + 120,
        clears_at=NOW + 120,
        earliest_candidate="route-a",
        refusal=RouterRefusalInfo(
            pool="codex",
            reason="health",
            relay_code="busy",
            clears_at=NOW + 120,
            earliest_candidate="route-a",
        ),
    )
    assert skip.message is not None
    assert skip.message.startswith("Upstream codex busy; retry at ")
    assert "quota" not in skip.message.lower()

    state = ChoiceState()
    mixed_info = RouterRefusalInfo(
        pool="codex",
        engine="cx",
        reason="mixed",
        relay_code="busy",
        blocker_reasons=("auth", "health"),
        clears_at=NOW + 120,
    )
    assert state.record_router_refusal(
        OWNER,
        "codex",
        mixed_info,
        host="host-a",
        source="cooldown",
        source_until=NOW + 120,
        observed_at=NOW,
        expires_at=NOW + 120,
    )
    stored = state.router_refusals[(OWNER, "host-a", "codex", "cooldown")]
    assert stored.info.relay_code == "busy"
    assert stored.info.blocker_reasons == ("auth", "health")

    # Follow-up metadata with reason=None preserves blockers; fresh single reason resets them.
    state.record_router_refusal(
        OWNER,
        "codex",
        RouterRefusalInfo(pool="codex", clears_at=NOW + 240),
        host="host-a",
        source="cooldown",
        source_until=NOW + 240,
        observed_at=NOW + 1,
        expires_at=NOW + 240,
    )
    preserved = state.router_refusals[(OWNER, "host-a", "codex", "cooldown")]
    assert preserved.info.relay_code == "busy"
    assert preserved.info.blocker_reasons == ("auth", "health")

    state.record_router_refusal(
        OWNER,
        "codex",
        RouterRefusalInfo(pool="codex", engine="cx", reason="health", relay_code="busy"),
        host="host-a",
        source="cooldown",
        source_until=NOW + 300,
        observed_at=NOW + 2,
        expires_at=NOW + 300,
    )
    replaced = state.router_refusals[(OWNER, "host-a", "codex", "cooldown")]
    assert replaced.info.reason == "health"
    assert replaced.info.blocker_reasons == ()


def test_provider_rejection_overrides_balance_for_only_its_owner_until_reset():
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageBalance

    state = ChoiceState()
    state.exhausted[(OWNER, "pool-0")] = NOW + 60
    quota = reading()
    quota.balances = [UsageBalance(id="credit", remaining=20, unit="USD")]
    quota.balance_freshness = "fresh"
    readings = {"pool-0": quota}
    for preview in (True, False):
        result = state.select(
            table((1,)),
            "work",
            ChoiceRequest(OWNER, "host-a", preview=preview),
            readings,
            {},
            {"pool-0": FloorOff(until="manual")},
            now=NOW,
        )
        assert result.outcome == "ask"
        assert result.skipped[0].why == "exhausted"
        assert result.clears_at == NOW + 60
    assert tile_line(TileLimits(), quota, None, NOW).state == "ok"
    other = state.select(
        table((1,)),
        "work",
        ChoiceRequest("other@example.test", "host-a"),
        readings,
        {},
        {},
        now=NOW,
    )
    assert other.outcome == "pick"
    assert (
        state.select(
            table((1,)),
            "work",
            ChoiceRequest(OWNER, "host-a"),
            readings,
            {},
            {},
            now=NOW + 60,
        ).outcome
        == "pick"
    )


@pytest.mark.parametrize("strategy", ["drain", "balance"])
def test_weighted_picks_and_preview(strategy):
    settings = table(strategy=strategy)
    counters = {}
    result = [pick(settings, counters=counters).pool for _ in range(9)]
    assert result == ["pool-0", "pool-1", "pool-0"] * 3
    saved = dict(counters)
    preview = ChoiceRequest(OWNER, "host-a", preview=True)
    assert pick(settings, counters=counters, request=preview).pool == "pool-0"
    assert pick(settings, counters=counters, request=preview).pool == "pool-0"
    assert counters == saved
    assert pick(table((3, 2, 1)), counters={}).pool == "pool-0"
    counters = {}
    result = [pick(table((3, 2, 1)), counters=counters).pool for _ in range(30)]
    assert [result.count(f"pool-{i}") for i in range(3)] == [15, 10, 5]


def test_limit_before_weights_and_next_tier():
    settings = table((4, 3, 2), limits={"pool-2": {"maxRunning": 1}})
    counters = {}
    result = []
    for _ in range(9):
        running = {"pool-2": ("child-c",)} if "pool-2" in result else {}
        result.append(pick(settings, counters=counters, running=running).pool)
    assert result == [
        "pool-0",
        "pool-1",
        "pool-2",
        "pool-0",
        "pool-1",
        "pool-0",
        "pool-0",
        "pool-1",
        "pool-0",
    ]
    rows = table().model_dump(mode="json", by_alias=True)["hosts"]["host-a"]["work"][0]
    settings = table(tiers=[[rows[0]], [rows[1]]], limits={"pool-0": {"maxRunning": 1}})
    chosen = pick(settings, running={"pool-0": ("child-a",)})
    assert chosen.pool == "pool-1" and chosen.tier == 2
    assert chosen.skipped[0].running == ("child-a",)


def test_chain_keeps_weight_and_row_positions_are_separate():
    raw = table().model_dump(mode="json", by_alias=True)
    tier = raw["hosts"]["host-a"]["work"][0]
    tier[0]["links"].append({"agent": "agent-0", "model": "provider/other"})
    tier[1] = {**deepcopy(tier[0]), "weight": 1}
    tier[1]["links"][0]["meter"] = "pool-1"
    settings = parse_session_choice(raw)
    counters = {}
    pools = []
    for index in range(9):
        picked = pick(
            settings,
            counters=counters,
            readings={"pool-0": reading(used=100)} if index > 3 else {},
        )
        if index > 3 and picked.pool != "pool-1":
            assert picked.link.model == "provider/other"
        pools.append(picked.pool)
    assert pools.count("pool-1") == 3
    assert {key[-1] for key in counters} == {0, 1}
    assert len(counters) == 2


def test_daily_reserve_releases_before_reset_and_total_waits():
    settings = table(limits={"pool-0": {"reserve": {"mode": "daily", "window": "7d", "pct": 5}}})
    quota = reading(used=74.5, days=4.9)
    assert pick(settings, readings={"pool-0": quota}).pool == "pool-0"
    quota = reading(used=75.5, days=4.9)
    skipped = pick(settings, readings={"pool-0": quota})
    assert skipped.pool == "pool-1" and skipped.skipped[0].why == "reserve"
    assert skipped.skipped[0].until == NOW + 0.9 * 86400
    assert pick(settings, readings={"pool-0": quota}, now=NOW + 1).pool == "pool-1"
    assert pick(settings, readings={"pool-0": quota}, now=NOW + 86400).pool == "pool-0"
    total = table(limits={"pool-0": {"reserve": {"mode": "total", "window": "7d", "pct": 20}}})
    quota = reading(used=81)
    assert pick(total, readings={"pool-0": quota}).pool == "pool-1"
    assert pick(total, readings={"pool-0": quota}, now=NOW + 86400).pool == "pool-1"


@pytest.mark.parametrize("mode", ["daily", "total"])
def test_exempt_and_floor_release_never_ignore_exhaustion(mode):
    settings = table(
        limits={
            "pool-0": {
                "reserve": {"mode": mode, "window": "7d", "pct": 30},
                "reserveExempt": ["work"],
            }
        }
    )
    for floors in ({}, {"pool-0": FloorOff(until="manual")}):
        assert (
            pick(settings, readings={"pool-0": reading(used=99)}, floors=floors).pool == "pool-0"
        )
        exhausted = pick(settings, readings={"pool-0": reading(used=100)}, floors=floors)
        assert exhausted.pool == "pool-1" and exhausted.skipped[0].why == "exhausted"


def test_floor_reset_detection_and_use_up():
    entry = FloorOff(windows={"7d": (NOW + 4 * 86400, 80)})
    assert floor_off_active(entry, None, NOW)
    assert floor_off_active(entry, reading(used=80), NOW)
    assert not floor_off_active(entry, reading(used=74), NOW)
    assert not floor_off_active(entry, reading(used=80, days=5), NOW)
    assert not floor_off_active(entry, reading(used=80), NOW + 4 * 86400)
    assert floor_off_active(entry, reading(used=80, days=4 + 600 / 86400), NOW)
    empty = reading().model_copy(update={"windows": []})
    assert not floor_off_active(entry, empty, NOW)
    assert floor_off_active(FloorOff(until="manual"), empty, NOW + 30 * 86400)


def test_unknown_stale_balance_and_reversed_low_pace():
    settings = table(strategy="balance")
    for data in ({}, {"pool-0": reading(used=100, freshness="old")}):
        assert pick(settings, readings=data).pool == "pool-0"
    assert pick(settings, readings={"pool-0": reading(state="low", pace=5)}).pool == "pool-1"
    assert (
        pick(
            settings,
            readings={
                "pool-0": reading(state="low", pace=5),
                "pool-1": reading("pool-1", state="low", pace=10),
            },
        ).pool
        == "pool-1"
    )


def test_hold_and_ask_do_not_bind_unavailable_or_excluded():
    settings = table((1,), limits={"pool-0": {"maxRunning": 1}})
    held = pick(settings, running={"pool-0": ("running",)})
    assert held.outcome == "hold" and held.pool == "pool-0"
    assert (
        pick(
            settings,
            running={"pool-0": ("running",)},
            request=ChoiceRequest(OWNER, "host-a", independent=True),
        ).outcome
        == "ask"
    )
    for request in (
        ChoiceRequest(OWNER, "host-a", unavailable=frozenset({"agent-0"})),
        ChoiceRequest(OWNER, "host-a", exclude=("pool-0",)),
    ):
        assert pick(settings, request=request).outcome == "ask"
    assert pick(settings, request=ChoiceRequest(OWNER, "host-b")).outcome == "ask"


def test_legacy_ability_order_does_not_override_availability_pin_family_or_type():
    raw = table().model_dump(mode="json", by_alias=True)
    raw["abilityOrder"] = [["p0"], ["p1"]]
    raw["workTypes"][0]["aliases"] = ["old-work"]
    settings = parse_session_choice(raw)
    assert pick(settings, name="old-work").flags == ()
    assert pick(settings, name="missing").flags == ("unknown_work_type",)
    assert pick(settings, name=None).flags == ("work_type_omitted",)
    above = ChoiceRequest(OWNER, "host-a", caller_product="agent-1", caller_model="model-1")
    assert pick(settings, request=above).pool == "pool-0"
    unavailable = replace(above, caller_product=None, models={"agent-0": frozenset({"other"})})
    assert pick(settings, request=unavailable).pool == "pool-0"
    family = replace(above, caller_product=None, differ_family="model-0")
    assert pick(settings, request=family).skipped[0].why == "same_family"
    assert pick(settings, request=ChoiceRequest(OWNER, "host-a", pin="p1")).pool == "pool-1"
    assert pick(settings, request=replace(above, pin="p0")).pool == "pool-0"


def test_no_meter_limit_and_two_windows_first_reset():
    raw = table((1,)).model_dump(mode="json", by_alias=True)
    link = raw["hosts"]["host-a"]["work"][0][0]["links"][0]
    link.pop("meter")
    link["maxRunning"] = 2
    settings = parse_session_choice(raw)
    assert pick(settings).pool == "agent-0:model-0"
    assert pick(settings, running={"agent-0:model-0": ("one", "two")}).outcome == "hold"
    quota = reading(used=90)
    quota.windows.append(
        UsageWindowView(
            id="5h",
            kind="session",
            percent_used=100,
            remaining_pct=0,
            resets_at=NOW + 300,
            state="exhausted",
        )
    )
    exhausted = pick(table(), readings={"pool-0": quota})
    assert exhausted.skipped[0].until == NOW + 300
    entry = FloorOff(windows={"7d": (NOW + 4 * 86400, 90), "5h": (NOW + 300, 100)})
    assert not floor_off_active(entry, quota, NOW + 300)


def test_host_counters_saves_and_global_cooldown():
    raw = table((1, 1)).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-b"] = deepcopy(raw["hosts"]["host-a"])
    settings = parse_session_choice(raw)
    state = ChoiceState()

    def select(host, **kwargs):
        return state.select(
            settings, "work", ChoiceRequest(OWNER, host, **kwargs), {}, {}, {}, now=NOW
        )

    assert [select(host).pool for host in ("host-a", "host-b", "host-a", "host-b")] == [
        "pool-0",
        "pool-0",
        "pool-1",
        "pool-1",
    ]
    select("host-a", exclude=("pool-0",))
    assert select("host-b").pool == "pool-1"
    changed = deepcopy(raw)
    changed["hosts"]["host-a"]["work"][0].reverse()
    state.saved(OWNER, parse_session_choice(changed))
    assert not any(key[1] == "host-a" for key in state.counters)
    assert any(key[1] == "host-b" for key in state.counters)


def test_exact_attribution_order_label_and_model_families():
    raw = document()
    raw["hosts"]["host-a"]["implementation"][0][0]["links"][0]["meter"] = "old-meter"
    settings = parse_session_choice(raw)
    conv = Conversation(
        id="child",
        created_at=NOW,
        updated_at=NOW,
        root_conversation_id="child",
        model_override="gpt-example",
    )
    assert pool_of_session(conv, settings, product="codex") == "account-a"
    conv.labels[CHOICE_LABEL] = '{"pool":"old-meter"}'
    assert pool_of_session(conv, settings, product="codex") == "old-meter"
    conv.labels = {}
    assert pool_of_session(conv, settings, product="codex", model="different") is None
    assert [
        model_family(name)
        for name in (
            "opus",
            "ccs-provider/gpt-model",
            "litellm/llm_kimi_x",
            "gemini-x",
            "litellm/llm_deepseek_flash",
            "glm-5",
        )
    ] == ["claude", "gpt", "kimi", "gemini", "deepseek", "glm-5"]


@pytest.mark.parametrize(
    "caller_model",
    [
        "gpt-small",
        "route-primary/gpt-small",
        "route-secondary/gpt-small",
        "route-secondary-alt/gpt-small",
    ],
)
def test_codex_route_pins_ignore_legacy_ability_order(caller_model):
    raw = table(
        codexRoutePools={
            "route-primary": "pool-primary",
            "route-secondary": "pool-secondary",
            "route-secondary-alt": "pool-secondary",
        }
    ).model_dump(mode="json", by_alias=True)
    raw["abilityOrder"] = [["p0"], ["p1"]]
    rows = raw["hosts"]["host-a"]["work"][0]
    for index, model in enumerate(("gpt-large", "gpt-small")):
        link = {"agent": f"agent-{index}", "model": model, "meter": "pool-primary"}
        rows[index]["links"] = [link]
        raw["presets"][index]["links"] = [link]
    choice = pick(
        parse_session_choice(raw),
        request=ChoiceRequest(
            OWNER,
            "host-a",
            products={"agent-0": "codex", "agent-1": "codex"},
            caller_product="codex",
            caller_model=caller_model,
        ),
    )
    assert choice.link.model == "gpt-large"
    assert choice.pool == "pool-primary"
    assert not choice.skipped


def test_codex_route_pins_select_by_tile_with_plain_catalog_models():
    raw = table(
        codexRoutePools={
            "route-primary": "pool-primary",
            "route-secondary": "pool-secondary",
        }
    ).model_dump(mode="json", by_alias=True)
    rows = raw["hosts"]["host-a"]["work"][0]
    for row, route in zip(rows, ("route-primary", "route-secondary"), strict=True):
        row["links"][0] = {"agent": row["links"][0]["agent"], "model": f"{route}/gpt-example"}
    raw["limits"] = {
        "pool-primary": {
            "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
            "maxRunning": 1,
        },
        "pool-secondary": {"maxRunning": 1},
    }
    # A router that offers route pins lists the pinned ids themselves.
    pinned = frozenset({"gpt-example", "route-primary/gpt-example", "route-secondary/gpt-example"})
    request = ChoiceRequest(
        OWNER,
        "host-a",
        products={"agent-0": "codex", "agent-1": "codex"},
        models=dict.fromkeys(("agent-0", "agent-1"), pinned),
    )
    settings = parse_session_choice(raw)
    selected = pick(settings, request=request)
    assert (selected.pool, selected.link.model) == ("pool-primary", "route-primary/gpt-example")
    assert selected.warnings == ()
    warned = pick(settings, request=request, readings={"pool-primary": reading(used=90)})
    assert (warned.pool, warned.link.model) == ("pool-secondary", "route-secondary/gpt-example")
    assert warned.skipped[0].why == "reserve"
    raw["limits"]["pool-primary"]["reserveExempt"] = ["work"]
    exempt = parse_session_choice(raw)
    assert (
        pick(exempt, request=request, readings={"pool-primary": reading(used=90)}).pool
        == "pool-primary"
    )
    assert (
        pick(exempt, request=request, readings={"pool-primary": reading(used=95)}).pool
        == "pool-secondary"
    )
    busy = pick(settings, request=request, running={"pool-primary": ("primary-child",)})
    assert busy.pool == "pool-secondary" and busy.skipped[0].why == "busy"


def test_route_pool_is_opt_in_and_survives_document_round_trip():
    raw = table((1,)).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-a"]["work"][0][0]["links"][0] = {
        "agent": "agent-0",
        "model": "route-a/gpt-example",
        "meter": "pool-default",
    }
    request = ChoiceRequest(OWNER, "host-a", products={"agent-0": "codex"})
    assert pick(parse_session_choice(raw), request=request).pool == "pool-default"

    configured = parse_session_choice({**raw, "codexRoutePools": {"route-a": "pool-a"}})
    saved = choice_document(configured)
    assert saved["codexRoutePools"] == {"route-a": "pool-a"}
    assert pick(parse_session_choice(saved), request=request).pool == "pool-a"
    assert pick(parse_session_choice({**saved, "codexRoutePools": {}}), request=request).pool == (
        "pool-default"
    )


def test_mapped_pool_alias_uses_the_same_quota_and_running_ids_as_a_meter():
    from omnigent.models.model_reference import provider_groups

    pool = "codex:new/account"
    settings = table(
        (1,),
        codexRoutePools={"route-a": "codex:old/account"},
        tiers=[[{"links": [{"agent": "agent-0", "model": "route-a/gpt-example"}]}]],
        limits={pool: {"maxRunning": 1}},
    )
    groups = provider_groups([("new", "old")])
    request = ChoiceRequest(OWNER, "host-a", products={"agent-0": "codex"}, provider_groups=groups)
    assert pick(settings, request=request).pool == pool
    assert pick(settings, request=request, running={pool: ("child",)}).reason == "busy"
    session = Conversation(
        id="child",
        created_at=NOW,
        updated_at=NOW,
        root_conversation_id="child",
        model_override="route-a/gpt-example",
    )
    assert pool_of_session(session, settings, product="codex", groups=groups) == pool


@pytest.mark.parametrize("meter", ["pool-primary", "pool-secondary"])
def test_codex_meter_keeps_the_link_model_as_written(meter):
    raw = table((1,)).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-a"]["work"][0][0]["links"][0] = {
        "agent": "agent-0",
        "model": "gpt-6.1-sol",
        "meter": meter,
    }
    raw["limits"] = {meter: {"maxRunning": 1}}
    settings = parse_session_choice(raw)
    request = ChoiceRequest(
        OWNER,
        "host-a",
        products={"agent-0": "codex"},
        models={"agent-0": frozenset({"route-primary/gpt-6.1-sol"})},
    )
    for running, outcome in (({}, "pick"), ({meter: ("child",)}, "hold")):
        choice = pick(settings, request=request, running=running)
        assert (choice.outcome, choice.pool, choice.link.model) == (
            outcome,
            meter,
            "gpt-6.1-sol",
        )


@pytest.mark.parametrize(
    "route,pool", [("route-primary", "pool-primary"), ("route-secondary", "pool-secondary")]
)
def test_explicit_codex_route_pin_keeps_its_launch_model(route, pool):
    raw = table((1,), codexRoutePools={route: pool}).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-a"]["work"][0][0]["links"][0] = {
        "agent": "agent-0",
        "model": f"{route}/gpt-6.1-sol",
    }
    raw["limits"] = {pool: {"maxRunning": 1}}
    settings = parse_session_choice(raw)
    request = ChoiceRequest(OWNER, "host-a", products={"agent-0": "codex"})
    for running, outcome in (({}, "pick"), ({pool: ("child",)}, "hold")):
        choice = pick(settings, request=request, running=running)
        assert (choice.outcome, choice.pool, choice.link.model) == (
            outcome,
            pool,
            f"{route}/gpt-6.1-sol",
        )


@pytest.mark.parametrize(
    "route,pool",
    [
        ("route-primary", "pool-primary"),
        ("route-secondary", "pool-secondary"),
        ("route-secondary-alt", "pool-secondary"),
    ],
)
def test_codex_pin_attribution_survives_plain_reports_and_stale_meter(route, pool):
    from omnigent.server.json_labels import encode_json_labels

    conv = Conversation(
        id="child",
        created_at=NOW,
        updated_at=NOW,
        root_conversation_id="child",
        model_override=f"{route}/gpt-example",
        reported_model="gpt-example",
        labels={CHOICE_LABEL: '{"pool":"outdated-meter"}'},
    )
    assert pool_of_session(conv, parse_session_choice({}), product="codex") == "outdated-meter"
    settings = parse_session_choice({"codexRoutePools": {route: pool}})
    assert pool_of_session(conv, settings, product="codex") == pool
    conv.labels[CHOICE_LABEL] = f'{{"pool":"outdated-meter","model":"{route}/gpt-example"}}'
    conv.model_override = None
    assert pool_of_session(conv, settings, product="codex") == pool
    conv.model_override = f"{route}/gpt-example"
    conv.labels = {
        **encode_json_labels(
            CHOICE_LABEL,
            {"pool": pool, "model": conv.model_override, "reason": "x" * 300},
            metadata={"pool": pool},
        ),
        SLOT_LABEL: f"admitted@host-a@{pool}@{NOW}",
    }
    remapped = parse_session_choice({"codexRoutePools": {route: "pool-replacement"}})
    assert pool_of_session(conv, remapped, product="codex") == pool


@pytest.mark.parametrize(
    "product,model",
    [
        ("pi", "route-secondary/gpt-example"),
        ("codex", "other/gpt-example"),
        ("codex", "route-secondary-alt/gpt-example"),
        ("codex", "route-primary/gpt-example"),
    ],
)
def test_catalog_has_no_alias_for_a_configured_link_model(product, model):
    # A catalog miss is unknown, not a refusal: only a real launch failure excludes a
    # model. A route pin is likewise launched as written, never as its bare id.
    raw = table((1,)).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-a"]["work"][0][0]["links"][0]["model"] = model
    result = pick(
        parse_session_choice(raw),
        request=ChoiceRequest(
            OWNER,
            "host-a",
            products={"agent-0": product},
            models={"agent-0": frozenset({"gpt-example"})},
        ),
    )
    assert result.outcome == "pick"
    assert result.link.model == model
    assert result.notes[0]["outcome"] == "missing"
    assert result.notes[0]["saved"] == model
    assert result.warnings
    assert result.skipped == ()


def test_provider_rename_keeps_selection_limits_running_and_cooldown_identity():
    from omnigent.models.model_reference import provider_groups
    from omnigent.server.session_choice import RunningIdentity, RunningSnapshot

    raw = table((1,)).model_dump(mode="json", by_alias=True)
    link = {"agent": "agent-0", "model": "old/x", "maxRunning": 1}
    raw["hosts"]["host-a"]["work"][0][0]["links"] = [link]
    raw["presets"][0]["links"] = [link]
    raw["limits"] = {"pi:old/x": {"maxRunning": 1}}
    request = ChoiceRequest(
        OWNER,
        "host-a",
        products={"agent-0": "pi"},
        models={"agent-0": frozenset({"new/x"})},
        provider_groups=provider_groups([("old", "new")]),
    )
    settings = parse_session_choice(raw)
    result = pick(settings, request=request)
    assert result.link.model == "new/x" and result.pool == "pi:new/x"
    assert result.notes[0]["saved"] == "old/x"
    busy = pick(settings, request=request, running={"pi:old/x": ("running",)})
    assert busy.outcome == "hold" and busy.reason == "busy"
    excluded = pick(settings, request=replace(request, exclude=("pi:old/x",)))
    assert excluded.outcome == "ask" and excluded.skipped[0].why == "excluded"

    scoped = parse_session_choice(
        {
            **raw,
            "schemaVersion": 2,
            "limitRules": [
                {"id": "model-cap", "agent": "agent-0", "model": "old/x", "maxRunning": 1}
            ],
        }
    )
    running = RunningSnapshot({}, (RunningIdentity("other", "agent-0", "host-a", "new/x"),))
    assert pick(scoped, request=request, running=running).reason == "busy"
    state = ChoiceState()
    state.cooldowns[(OWNER, "pi:old/x")] = NOW + 30
    cooled = state.select(settings, "work", request, {}, {}, {}, now=NOW)
    assert cooled.outcome == "ask" and cooled.skipped[0].why == "cooldown"
    state.exhausted[(OWNER, "pi:old/x")] = NOW + 40
    exhausted = state.quota_readings(
        OWNER, {"pi:new/x": reading("pi:new/x")}, NOW, request.provider_groups
    )
    assert exhausted["pi:new/x"].state == "exhausted"


def test_ambiguous_catalog_miss_tries_the_saved_link_without_exclusion():
    raw = table((1,)).model_dump(mode="json", by_alias=True)
    raw["hosts"]["host-a"]["work"][0][0]["links"][0]["model"] = "old/x"
    result = pick(
        parse_session_choice(raw),
        request=ChoiceRequest(OWNER, "host-a", models={"agent-0": frozenset({"a/x", "b/x"})}),
    )
    assert result.outcome == "pick" and result.link.model == "old/x"
    assert result.skipped == () and result.notes[0]["outcome"] == "missing"
    assert any("passing it to the host unchanged" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "status,age,marker,expected",
    [
        ("running", 10, "", True),
        ("waiting", 10, "", False),
        ("running", 301, "", False),
        (None, None, f"admitted@host-a@pool-0@{NOW - 60}", True),
        (None, None, f"admitted@host-a@pool-0@{NOW - 121}", False),
        (None, None, f"releasing@host-a@pool-0@{NOW - 60}", True),
        ("running", 10, "queued@host-a@pool-0", False),
    ],
)
def test_slot_states(status, age, marker, expected):
    conv = Conversation(
        id="child",
        created_at=NOW,
        updated_at=NOW,
        root_conversation_id="parent",
        parent_conversation_id="parent",
        kind="sub_agent",
        live_status=status,
        runner_last_seen=NOW - age if age is not None else None,
        labels={SLOT_LABEL: marker},
    )
    assert holds_slot(conv, NOW) == expected
    top_level = replace(
        conv, id="mother", root_conversation_id="mother", parent_conversation_id=None
    )
    assert not holds_slot(top_level, NOW)
    conv.archived = True
    assert not holds_slot(conv, NOW)


@pytest.mark.parametrize("values", [{}, {"pct": 5, "stopPct": 10}, {"stopPct": -1}])
def test_invalid_quota_lines(values):
    from omnigent.server.session_choice import Reserve

    with pytest.raises(ValidationError):
        Reserve.model_validate({"mode": "total", "window": "7d", **values})


@pytest.mark.parametrize(
    "mode,pct,stop,used,days,state,warn,cut",
    [
        ("total", 15, 5, 85.1, 2.5, "warn", 15, 5),
        ("total", 15, 5, 95, 2.5, "stop", 15, 5),
        ("total", None, 5, 97, 2.5, "stop", None, 5),
        ("total", 15, 0, 100, 2.5, "stop", 15, 0),
        ("daily", 4, 2, 92, 2.5, "warn", 12, 6),
        ("daily", 4, 2, 92, 2, "warn", 8, 4),
        ("daily", 4, 2, 92, 1.99, "warn", 8, 4),
        ("daily", 4, 2, 94, 2.5, "stop", 12, 6),
    ],
)
def test_tile_lines(mode, pct, stop, used, days, state, warn, cut):
    from omnigent.server.session_choice import TileLimits, tile_line

    limits = TileLimits.model_validate(
        {
            "reserve": {
                "mode": mode,
                "window": "7d",
                "pct": pct,
                "stopPct": stop,
            }
        }
    )
    quota = reading(used=used, days=days)
    line = tile_line(limits, quota, None, NOW)
    assert (line.state, line.warn_line_pct, line.stop_line_pct) == (state, warn, cut)
    if mode == "daily" and used == 92:
        assert line.clears_at == quota.windows[0].resets_at - 86400
    assert tile_line(limits, quota, FloorOff(until="manual"), NOW).state == (
        "exhausted" if used == 100 else "ok"
    )
    stale_line = tile_line(limits, quota.model_copy(update={"freshness": "old"}), None, NOW)
    assert stale_line.state == (state if state in {"warn", "stop"} else "unknown")
    assert stale_line.remaining_pct == pytest.approx(100 - used)
    assert stale_line.read_at == quota.read_at
    assert (
        tile_line(
            limits,
            quota.model_copy(update={"freshness": "old"}),
            None,
            NOW + days * 86400,
        ).state
        == "unknown"
    )
    quota.windows[0].window_minutes = 300
    if mode == "daily":
        assert tile_line(limits, quota, None, NOW).state == "ok"


@pytest.mark.parametrize(
    "windows,freshness,amount,expires,state",
    [
        (True, "fresh", 3, None, "ok"),
        (True, "old", 3, None, "exhausted"),
        (True, "fresh", 3, NOW, "exhausted"),
        (False, "fresh", 0, None, "exhausted"),
        (False, "fresh", 3, None, "ok"),
        (False, "old", 0, None, "unknown"),
    ],
)
def test_exhaustion_counts_balance_sections(windows, freshness, amount, expires, state):
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageBalance

    quota = reading(used=100)
    if not windows:
        quota.windows = []
        quota.freshness = "none"
    quota.balances = [UsageBalance(id="credit", remaining=amount, unit="USD", expires_at=expires)]
    quota.balance_freshness = freshness
    assert tile_line(TileLimits(), quota, None, NOW).state == state
    assert tile_line(TileLimits(), quota, FloorOff(until="manual"), NOW).state == state


@pytest.mark.parametrize("fresh_section", ["windows", "wallet"])
def test_fresh_quota_keeps_base_retained_hard_stop(fresh_section):
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageBalance

    limits = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "7d", "stopPct": 4}}
    )
    reset_at = NOW + 86400
    quota = reading(used=100).model_copy(update={"read_at": NOW - 60})
    retained = reading(used=98).windows[0]
    retained.resets_at = reset_at
    if fresh_section == "windows":
        quota.windows[0].id = "5h"
    else:
        quota.windows = []
        quota.freshness = "none"
        quota.balances = [UsageBalance(id="credit", remaining=0, unit="USD")]
        quota.balance_freshness = "fresh"
        quota.balance_read_at = NOW
    quota._retained_windows = {"7d": (retained, NOW - 1000)}
    line = tile_line(limits, quota, None, NOW)
    assert (line.state, line.remaining_pct, line.clears_at) == ("stop", 2, reset_at)


@pytest.mark.parametrize("until", ["manual", "reset"])
def test_unknown_reserve_keeps_active_floor_release(until):
    from omnigent.server.session_choice import TileLimits, tile_line

    limits = TileLimits.model_validate({"reserve": {"mode": "total", "window": "7d", "pct": 4}})
    quota = reading(used=98, freshness="old").model_copy(update={"read_at": NOW - 900})
    floor = FloorOff(until=until, windows={"7d": (NOW + 3600, 98)})
    for evidence in (quota, None):
        line = tile_line(limits, evidence, floor, NOW)
        assert (line.state, line.released) == ("unknown", True)


def test_stop_ignores_warning_exemption_and_is_holdable():
    settings = table(
        (1,),
        limits={
            "pool-0": {
                "reserve": {"mode": "total", "window": "7d", "pct": 15, "stopPct": 5},
                "reserveExempt": ["work"],
            }
        },
    )
    assert pick(settings, readings={"pool-0": reading(used=90)}).outcome == "pick"
    held = pick(settings, readings={"pool-0": reading(used=95)})
    assert held.outcome == "ask" and held.skipped[0].why == "stop"


def test_value_windows_derive_remaining_without_changing_percent():
    from omnigent.quota_pace import QuotaTiers
    from omnigent.server.agent_quota import AgentQuotaService
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageWindow

    windows, _ = AgentQuotaService._window_views(
        [UsageWindow(id="credits", used_value=12, limit_value=10)],
        True,
        NOW,
        QuotaTiers(),
        None,
    )
    assert windows[0].percent_used is None
    assert windows[0].remaining_pct == pytest.approx(-20)
    quota = reading().model_copy(update={"windows": windows})
    assert tile_line(TileLimits(), quota, None, NOW).state == "exhausted"


@pytest.mark.parametrize("used,state", [(85, "warn"), (95, "stop"), (100, "stop")])
def test_value_window_line_equality(used, state):
    from omnigent.quota_pace import QuotaTiers
    from omnigent.server.agent_quota import AgentQuotaService
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageWindow

    windows, _ = AgentQuotaService._window_views(
        [UsageWindow(id="7d", used_value=used, limit_value=100)],
        True,
        NOW,
        QuotaTiers(),
        None,
    )
    quota = reading().model_copy(update={"windows": windows})
    limits = TileLimits.model_validate(
        {
            "reserve": {
                "mode": "total",
                "window": "7d",
                "pct": 15,
                "stopPct": 5,
            }
        }
    )
    assert tile_line(limits, quota, None, NOW).state == state


SHARED_LINKS = (
    {"agent": "agent-0", "model": "model-0", "meter": "pool-0"},
    {"agent": "agent-1", "model": "model-1", "meter": "pool-0"},
)


def shared_pool(*links, strategy="balance", **changes):
    """One balance tier whose links all report into the same pool."""
    raw = table(tuple(1 for _ in links), strategy=strategy, **changes).model_dump(
        mode="json", by_alias=True
    )
    for row, link in zip(raw["hosts"]["host-a"]["work"][0], links, strict=True):
        row["links"] = [dict(link)]
        row["weight"] = 1
    return parse_session_choice(raw)


def windowed(*windows, pool="pool-0", state="ok", pace=70, freshness="fresh"):
    """A pool reading whose windows carry their own pace evidence."""
    quota = reading(pool, state=state, pace=pace, freshness=freshness)
    quota.windows = [
        UsageWindowView(
            id=name,
            kind="other",
            label=name,
            percent_used=used,
            remaining_pct=None if days_left <= 0 else 100 - used,
            window_minutes=minutes,
            resets_at=NOW + days_left * 86400,
            state=window_state,
            past_reset=days_left <= 0,
        )
        for name, used, minutes, days_left, window_state in windows
    ]
    quota.read_at = NOW
    return quota


def period_request(**changes):
    return ChoiceRequest(OWNER, "host-a", **changes)


@pytest.mark.parametrize("same_agent", [False, True])
def test_deciding_period_exception_flips_the_balance_rank(same_agent):
    links = [dict(link) for link in SHARED_LINKS]
    if same_agent:
        links[1]["agent"] = links[0]["agent"]
    settings = shared_pool(*links)
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"))}
    assert pick(settings, readings=quotas).link.model == "model-0"
    for exception in ({("agent-0", "model-0"): "5h"}, {("agent-0", None): "5h"}):
        picked = pick(settings, readings=quotas, request=period_request(quota_periods=exception))
        if same_agent and ("agent-0", None) in exception:
            # An agent-wide exception affects both models equally.
            assert picked.link.model == "model-0"
        else:
            assert (picked.link.model, picked.pool) == ("model-1", "pool-0")
    overrides = {("agent-0", None): "5h", ("agent-0", "model-0"): "7d"}
    picked = pick(settings, readings=quotas, request=period_request(quota_periods=overrides))
    assert picked.link.model == "model-0"
    assert quotas["pool-0"].state == "ok"


def test_period_exception_only_moves_its_own_agent_and_model():
    settings = shared_pool(*SHARED_LINKS)
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"))}
    for exception in ({("agent-0", "model-9"): "5h"}, {("agent-8", "model-0"): "5h"}):
        picked = pick(settings, readings=quotas, request=period_request(quota_periods=exception))
        assert picked.link.agent_id == "agent-0"


@pytest.mark.parametrize("model_rule", ["old/x", None], ids=["renamed-model", "agent-only"])
def test_period_exception_survives_provider_rename_in_rank_and_warning(model_rule):
    from omnigent.models.model_reference import provider_groups

    first = {"agent": "agent-0", "model": "old/x", "meter": "pool-0"}
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"))}
    exceptions = {("agent-0", model_rule): "5h"}
    if model_rule is not None:
        exceptions[("agent-0", None)] = "7d"
        exceptions[("agent-0", "new/x")] = "7d"
    else:
        exceptions[("agent-0", "old/other")] = "7d"
    saved = dict(exceptions)
    request = period_request(
        models={"agent-0": frozenset({"new/x"})},
        provider_groups=provider_groups([("old", "new")]),
        quota_periods=exceptions,
    )
    settings = shared_pool(first, SHARED_LINKS[1])
    without_exception = replace(request, quota_periods={})
    assert pick(settings, readings=quotas, request=without_exception).link.model == "new/x"
    assert pick(settings, readings=quotas, request=request).link.agent_id == "agent-1"
    warning = pick(shared_pool(first), readings=quotas, request=request)
    assert warning.link.model == "new/x"
    assert warning.warnings == ("pool-0 may not last until its reset",)
    assert exceptions == saved


@pytest.mark.parametrize(
    "route,pool", [("route-primary", "pool-primary"), ("route-secondary", "pool-secondary")]
)
def test_route_pin_candidate_matches_only_the_exact_model_period(route, pool):
    settings = shared_pool(
        {"agent": "agent-0", "model": f"{route}/gpt-large"},
        {"agent": "agent-1", "model": f"{route}/gpt-small"},
        codexRoutePools={route: pool},
    )
    quotas = {pool: windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"), pool=pool)}
    request = period_request(
        products={"agent-0": "codex", "agent-1": "codex"},
        models={"agent-0": frozenset({"gpt-large"}), "agent-1": frozenset({"gpt-small"})},
    )
    assert pick(settings, readings=quotas, request=request).link.model == f"{route}/gpt-large"
    for other_model in ("gpt-large", "other/gpt-large"):
        unmatched = replace(request, quota_periods={("agent-0", other_model): "5h"})
        assert (
            pick(settings, readings=quotas, request=unmatched).link.model == f"{route}/gpt-large"
        )
    demoted = replace(request, quota_periods={("agent-0", f"{route}/gpt-large"): "5h"})
    picked = pick(settings, readings=quotas, request=demoted)
    assert (picked.pool, picked.link.model) == (pool, f"{route}/gpt-small")


@pytest.mark.parametrize("period", ["5h", "codex-primary", "relay-primary"])
def test_period_exception_matches_native_labels_and_preserves_bucket_ids(db_uri, period):
    from omnigent.server.agent_quota import QuotaContext
    from tests.server.test_agent_quota import service_with_store, usage_report

    service = service_with_store(db_uri)
    service.report_account(OWNER, "pool-primary", usage_report(account_product="codex"), now=NOW)
    service.report(
        OWNER,
        "host-a",
        "codex",
        {
            "captured_at": NOW + 1,
            "limits": [
                {
                    "limit_id": bucket,
                    "windows": [
                        {
                            "kind": "primary",
                            "used_percent": used,
                            "window_duration_mins": 300,
                            "resets_at": NOW + 1 + 18000,
                        }
                    ],
                }
                for bucket, used in (("codex", 90), ("relay", 65))
            ],
        },
        now=NOW + 1,
    )
    quotas = service.pool_readings(QuotaContext(OWNER, "host-a"), now=NOW + 1)
    assert [(w.id, w.label) for w in quotas["pool-primary"].windows] == [
        ("codex-primary", "5h"),
        ("relay-primary", "5h"),
    ]
    # The other pool's tight reading beats low quota, but loses a weighted tie.
    quotas["other"] = reading("other", state="tight", pace=35)
    first = {"agent": "agent-0", "model": "route-primary/gpt-large"}
    second = {"agent": "agent-1", "model": "model-1", "meter": "other"}
    request = period_request(
        products={"agent-0": "codex"},
        quota_periods={("agent-0", "route-primary/gpt-large"): period},
    )
    route_pools = {"route-primary": "pool-primary"}
    picked = pick(
        shared_pool(first, second, codexRoutePools=route_pools),
        readings=quotas,
        request=request,
        now=NOW + 1,
    )
    assert picked.link.agent_id == ("agent-0" if period == "relay-primary" else "agent-1")
    warning = pick(
        shared_pool(first, codexRoutePools=route_pools),
        readings=quotas,
        request=request,
        now=NOW + 1,
    )
    assert warning.warnings == (
        () if period == "relay-primary" else ("pool-primary may not last until its reset",)
    )


def test_candidate_period_keeps_the_owners_custom_tiers():
    from omnigent.quota_pace import QuotaTiers

    settings = shared_pool(*SHARED_LINKS)
    quotas = {"pool-0": windowed(("7d", 60, 10080, 7, "tight"), state="tight", pace=40)}
    request = period_request(quota_periods={("agent-0", "model-0"): "7d"})
    assert pick(settings, readings=quotas, request=request).link.agent_id == "agent-0"
    custom = replace(request, quota_tiers=QuotaTiers(tight_below_pct=90, low_below_pct=45))
    assert pick(settings, readings=quotas, request=custom).link.agent_id == "agent-1"


def test_low_pace_tie_uses_each_candidates_deciding_window():
    settings = shared_pool(*SHARED_LINKS)
    low = windowed(("7d", 85, 10080, 7, "low"), ("5h", 90, 300, 4, "low"), state="low", pace=15)
    quotas = {"pool-0": low}
    assert pick(settings, readings=quotas).link.agent_id == "agent-0"
    exceptions = {("agent-0", "model-0"): "5h", ("agent-1", "model-1"): "7d"}
    request = period_request(quota_periods=exceptions)
    assert pick(settings, readings=quotas, request=request).link.agent_id == "agent-1"


def test_missing_window_and_stale_evidence_stay_fail_open():
    settings = shared_pool(*SHARED_LINKS)
    link = Link.model_validate({"agent": "agent-0", "model": "model-0", "meter": "pool-0"})
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"))}
    absent = period_request(quota_periods={("agent-0", "model-0"): "30d"})
    quota = candidate_quota(absent, link, quotas["pool-0"], NOW)
    assert quota is not None and (quota.state, quota.pace_pct) == ("unknown", None)
    assert pick(settings, readings=quotas, request=absent).link.agent_id == "agent-0"
    demote = period_request(quota_periods={("agent-0", "model-0"): "5h"})
    past_reset = windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, -1, "low"))
    assert candidate_quota(demote, link, past_reset, NOW).state == "unknown"
    stale = windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"), freshness="old")
    for readings in ({}, {"pool-0": stale}):
        assert pick(settings, readings=readings, request=demote).link.agent_id == "agent-0"


def test_candidate_period_never_bypasses_an_exhausted_pool_window():
    settings = shared_pool(*SHARED_LINKS)
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"), ("5h", 100, 300, 4, "exhausted"))}
    request = period_request(quota_periods={("agent-0", "model-0"): "7d"})
    held = pick(settings, readings=quotas, request=request)
    assert (held.outcome, held.skipped[0].why, held.clears_at) == (
        "ask",
        "exhausted",
        NOW + 4 * 86400,
    )
    assert [item.why for item in held.skipped] == ["exhausted", "exhausted"]


def test_warning_follows_the_picked_candidates_deciding_window():
    settings = shared_pool({"agent": "agent-0", "model": "model-0", "meter": "pool-0"})
    quotas = {"pool-0": windowed(("7d", 40, 10080, 4, "ok"), ("5h", 90, 300, 4, "low"))}
    assert pick(settings, readings=quotas).warnings == ()
    request = period_request(quota_periods={("agent-0", "model-0"): "5h"})
    assert pick(settings, readings=quotas, request=request).warnings == (
        "pool-0 may not last until its reset",
    )


def test_multi_member_rule_parsing_roundtrip_and_refusals():
    raw = {
        "schemaVersion": 2,
        "workTypes": [{"id": "work", "label": "Work"}],
        "limitRules": [
            {
                "id": "opus-group",
                "members": [
                    {"agent": "agent-a", "host": "host-a", "model": "opus-5"},
                    {"agent": "agent-b", "host": "host-b", "model": "opus-5"},
                ],
                "maxRunning": 3,
            },
            {
                "id": "single-member-form",
                "members": [{"agent": "agent-c"}],
                "maxRunning": 2,
            },
        ],
    }
    parsed = parse_session_choice(raw)
    saved = choice_document(parsed)
    assert saved["limitRules"] == raw["limitRules"]
    assert choice_document(parse_session_choice(saved)) == saved

    invalid_rules = [
        {"id": "empty-members", "members": [], "maxRunning": 2},
        {"id": "missing-selector", "maxRunning": 2},
        {
            "id": "both-forms",
            "agent": "agent-a",
            "members": [{"agent": "agent-a"}],
            "maxRunning": 2,
        },
        {
            "id": "host-and-members",
            "host": "host-a",
            "members": [{"agent": "agent-a"}],
            "maxRunning": 2,
        },
        {
            "id": "wildcard-member",
            "members": [{"agent": "agent-a", "model": "*"}],
            "maxRunning": 2,
        },
        {
            "id": "multi-reserve",
            "members": [{"agent": "agent-a"}, {"agent": "agent-b"}],
            "maxRunning": 3,
            "reserve": {"mode": "total", "window": "weekly", "pct": 10},
        },
        {
            "id": "multi-reserve-null",
            "members": [{"agent": "agent-a"}, {"agent": "agent-b"}],
            "maxRunning": 3,
            "reserve": None,
        },
        {
            "id": "multi-exempt",
            "members": [{"agent": "agent-a"}, {"agent": "agent-b"}],
            "maxRunning": 3,
            "reserveExempt": ["work"],
        },
        {
            "id": "multi-exempt-empty",
            "members": [{"agent": "agent-a"}, {"agent": "agent-b"}],
            "maxRunning": 3,
            "reserveExempt": [],
        },
    ]
    for bad in invalid_rules:
        with pytest.raises(ValidationError):
            parse_session_choice(
                {
                    "schemaVersion": 2,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "limitRules": [bad],
                }
            )


def test_multi_member_sum_across_two_agents_and_deduplicates_overlap():
    from omnigent.server.session_choice import (
        RunningIdentity,
        RunningSnapshot,
        check_candidate_limits,
    )

    settings = parse_session_choice(
        {
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limitRules": [
                {
                    "id": "opus-group",
                    "members": [
                        {"agent": "agent-a", "host": "host-a", "model": "opus-5"},
                        {"agent": "agent-b", "host": "host-b", "model": "opus-5"},
                    ],
                    "maxRunning": 3,
                }
            ],
        }
    )
    work = settings.work_types[0]
    link_a = Link(agent="agent-a", model="opus-5")
    link_b = Link(agent="agent-b", model="opus-5")
    req_a = ChoiceRequest(OWNER, "host-a")
    req_b = ChoiceRequest(OWNER, "host-b")

    two_running = RunningSnapshot(
        identities=(
            RunningIdentity("s1", "agent-a", "host-a", "opus-5"),
            RunningIdentity("s2", "agent-b", "host-b", "opus-5"),
            RunningIdentity("s-other", "agent-a", "host-a", "sonnet-5"),
        )
    )
    assert check_candidate_limits(settings, work, link_a, req_a, {}, two_running, {}, NOW) is None
    assert check_candidate_limits(settings, work, link_b, req_b, {}, two_running, {}, NOW) is None

    three_running = RunningSnapshot(
        identities=(
            *two_running.identities,
            RunningIdentity("s3", "agent-a", "host-a", "opus-5"),
        )
    )
    refused_a = check_candidate_limits(settings, work, link_a, req_a, {}, three_running, {}, NOW)
    refused_b = check_candidate_limits(settings, work, link_b, req_b, {}, three_running, {}, NOW)
    assert refused_a is not None and refused_a.why == "busy" and refused_a.rule_id == "opus-group"
    assert set(refused_a.running) == {"s1", "s2", "s3"}
    assert refused_b is not None and refused_b.why == "busy" and refused_b.rule_id == "opus-group"
    assert set(refused_b.running) == {"s1", "s2", "s3"}

    # Overlapping members in the same rule never double-count one session.
    overlap = parse_session_choice(
        {
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limitRules": [
                {
                    "id": "overlap",
                    "members": [
                        {"agent": "agent-a"},
                        {"agent": "agent-a", "model": "opus-5"},
                    ],
                    "maxRunning": 2,
                }
            ],
        }
    )
    one_running = RunningSnapshot(
        identities=(RunningIdentity("s1", "agent-a", "host-a", "opus-5"),)
    )
    assert check_candidate_limits(overlap, work, link_a, req_a, {}, one_running, {}, NOW) is None

    # A definite broad member match counts once even when a narrower member's model is unknown.
    unresolved_narrow = RunningSnapshot(
        identities=(RunningIdentity("s1", "agent-a", "host-a", None),)
    )
    assert (
        check_candidate_limits(overlap, work, link_a, req_a, {}, unresolved_narrow, {}, NOW)
        is None
    )
    two_broad = RunningSnapshot(
        identities=(
            RunningIdentity("s1", "agent-a", "host-a", None),
            RunningIdentity("s2", "agent-a", "host-a", "opus-5"),
        )
    )
    busy_broad = check_candidate_limits(overlap, work, link_a, req_a, {}, two_broad, {}, NOW)
    assert busy_broad is not None and busy_broad.why == "busy"
    assert set(busy_broad.running) == {"s1", "s2"}

    # A candidate with missing model still resolves against a rule whose broad member matches it.
    assert (
        check_candidate_limits(
            overlap, work, Link(agent="agent-a"), req_a, {}, one_running, {}, NOW
        )
        is None
    )

    # Unknown owner still fails closed even when agent matches a broad member.
    unknown_owner = RunningSnapshot(
        identities=(RunningIdentity("s1", "agent-a", "host-a", "opus-5", owner_known=False),)
    )
    unowned = check_candidate_limits(overlap, work, link_a, req_a, {}, unknown_owner, {}, NOW)
    assert unowned is not None and unowned.why == "count_unavailable"

    # Unknown member identity fails closed when no broader member definitely matches.
    unknown_model = RunningSnapshot(identities=(RunningIdentity("s1", "agent-b", "host-b", None),))
    unavailable = check_candidate_limits(settings, work, link_a, req_a, {}, unknown_model, {}, NOW)
    assert unavailable is not None and unavailable.why == "count_unavailable"

    # Candidate without resolved model fails closed against a model-scoped multi-member rule.
    no_model = check_candidate_limits(
        settings, work, Link(agent="agent-a"), req_a, {}, two_running, {}, NOW
    )
    assert no_model is not None and no_model.why == "identity_unavailable"


@pytest.mark.parametrize("reverse_order", [False, True])
def test_every_matching_cap_holds_and_tightest_wins_independent_of_order(reverse_order):
    from omnigent.server.session_choice import (
        RunningIdentity,
        RunningSnapshot,
        check_candidate_limits,
        evaluate_binding_caps,
        resolve_binding_caps,
    )

    rules = [
        {"id": "single-wide", "agent": "agent-a", "maxRunning": 4},
        {
            "id": "group-tight",
            "members": [{"agent": "agent-a"}, {"agent": "agent-b"}],
            "maxRunning": 2,
        },
        {
            "id": "group-wide",
            "members": [{"agent": "agent-a"}, {"agent": "agent-c"}],
            "maxRunning": 5,
        },
    ]
    if reverse_order:
        rules = list(reversed(rules))
    settings = parse_session_choice(
        {
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limitRules": rules,
        }
    )
    work = settings.work_types[0]
    link = Link(agent="agent-a", model="opus-5")
    request = ChoiceRequest(OWNER, "host-a")

    # 1 running on agent-a + 1 on agent-b fills group-tight (2/2), while single-wide (1/4) and
    # group-wide (1/5) still have room. Tightest blocked cap wins regardless of list order.
    running = RunningSnapshot(
        identities=(
            RunningIdentity("s1", "agent-a", "host-a", "opus-5"),
            RunningIdentity("s2", "agent-b", "host-b", "opus-5"),
        )
    )
    caps = resolve_binding_caps(
        settings.limit_rules, agent="agent-a", host="host-a", model="opus-5"
    )
    evaluated = evaluate_binding_caps(caps, running)
    assert [item.cap.rule_id for item in evaluated] == ["group-tight", "single-wide", "group-wide"]
    refused = check_candidate_limits(settings, work, link, request, {}, running, {}, NOW)
    assert refused is not None and refused.why == "busy" and refused.rule_id == "group-tight"

    # Even if group-wide is numerically looser (5), once 4 sessions run on agent-c + 1 on agent-a
    # (5/5), group-wide blocks regardless of order.
    wide_full = RunningSnapshot(
        identities=(
            RunningIdentity("s1", "agent-a", "host-a", "opus-5"),
            RunningIdentity("c1", "agent-c", "host-c", "opus-5"),
            RunningIdentity("c2", "agent-c", "host-c", "opus-5"),
            RunningIdentity("c3", "agent-c", "host-c", "opus-5"),
            RunningIdentity("c4", "agent-c", "host-c", "opus-5"),
        )
    )
    refused_wide = check_candidate_limits(settings, work, link, request, {}, wide_full, {}, NOW)
    assert refused_wide is not None and refused_wide.why == "busy"
    assert refused_wide.rule_id == "group-wide"

    # Mixed compatibility boundary: overlapping single-scope rules keep specificity resolution
    # while every matching members-form rule stays additive in both orders.
    mixed_rules = [
        {"id": "legacy-broad", "agent": "agent-a", "maxRunning": 2},
        {"id": "legacy-specific", "agent": "agent-a", "model": "opus-5", "maxRunning": 4},
        {
            "id": "group-cap",
            "members": [{"agent": "agent-a", "model": "opus-5"}, {"agent": "agent-b"}],
            "maxRunning": 3,
        },
    ]
    if reverse_order:
        mixed_rules = list(reversed(mixed_rules))
    mixed = parse_session_choice(
        {
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "limitRules": mixed_rules,
        }
    )
    mixed_caps = resolve_binding_caps(
        mixed.limit_rules, agent="agent-a", host="host-a", model="opus-5"
    )
    assert {cap.rule_id: cap.max_running for cap in mixed_caps} == {
        "legacy-specific": 4,
        "group-cap": 3,
    }


def test_link_permission_tier_schema_roundtrip_and_tool_docs():
    from omnigent.tools.builtins.session_choice import SysSessionChoiceUpdateTool

    for tier in ("ask", "plan", "accept-edits", "auto"):
        doc = parse_session_choice(
            {
                "workTypes": [{"id": "work", "label": "Work"}],
                "presets": [
                    {
                        "id": "p1",
                        "name": "P1",
                        "links": [{"agent": "agent-a", "permissionTier": tier}],
                    }
                ],
            }
        )
        saved = choice_document(doc)
        assert saved["presets"][0]["links"][0]["permissionTier"] == tier

    omitted = choice_document(
        parse_session_choice(
            {
                "workTypes": [{"id": "work", "label": "Work"}],
                "presets": [{"id": "p1", "name": "P1", "links": [{"agent": "agent-a"}]}],
            }
        )
    )
    assert "permissionTier" not in omitted["presets"][0]["links"][0]

    for bad in ("full", "", "unknown", 123):
        with pytest.raises(ValidationError):
            Link.model_validate({"agent": "agent-a", "permissionTier": bad})

    schema = SysSessionChoiceUpdateTool().get_schema()["function"]
    assert "members" in schema["description"]
    assert "permissionTier" in schema["description"]


def test_all_stale_quota_releases_the_eligible_pick_after_grace():
    settings = table(
        limits={
            "pool-0": {"reserve": {"mode": "total", "window": "7d", "pct": 4}, "maxRunning": 1}
        }
    )
    stale = reading(used=96, freshness="old").model_copy(update={"read_at": NOW})
    quotas = {"pool-0": stale}
    assert pick(settings, readings=quotas, now=NOW + 899).skipped[0].why == "reserve"
    choice = pick(settings, readings=quotas, now=NOW + 900)
    assert choice.pool == "pool-0"
    assert choice.warnings == ("pool-0: quota unknown",)
    busy = pick(settings, readings=quotas, running={"pool-0": ("running",)}, now=NOW + 900)
    assert busy.skipped[0].why == "busy"


def test_stale_unavailable_and_null_readings_enforce_retained_reserve_until_reset():
    from omnigent.server.session_choice import TileLimits, tile_line
    from omnigent.usage.contract import UsageBalance, UsageWindowView

    limits = TileLimits.model_validate(
        {"reserve": {"mode": "total", "window": "7d", "pct": 4, "stopPct": 2}}
    )
    settings = table(
        limits={"pool-0": {"reserve": {"mode": "total", "window": "7d", "pct": 4, "stopPct": 2}}}
    )

    # Stale reading below warn line enforces reserve and keeps its age/value.
    stale_warn = reading(used=96, freshness="old")
    warn_line = tile_line(limits, stale_warn, None, NOW)
    assert warn_line.state == "warn"
    assert warn_line.remaining_pct == pytest.approx(4.0)
    assert warn_line.read_at == stale_warn.read_at
    assert warn_line.reason == "stale_report"
    picked = pick(settings, readings={"pool-0": stale_warn})
    assert picked.pool == "pool-1" and picked.skipped[0].why == "reserve"

    # Stale reading below stop line enforces stop even when exempt/user-named.
    stale_stop = reading(used=98, freshness="old")
    stop_line = tile_line(limits, stale_stop, None, NOW)
    assert stop_line.state == "stop"
    assert stop_line.remaining_pct == pytest.approx(2.0)
    assert stop_line.read_at == stale_stop.read_at

    # Stale reading above reserve stays unknown (admits) while keeping remaining_pct and age.
    stale_above = reading(used=80, freshness="old")
    above_line = tile_line(limits, stale_above, None, NOW)
    assert above_line.state == "unknown"
    assert above_line.remaining_pct == pytest.approx(20.0)
    assert above_line.read_at == stale_above.read_at
    assert pick(settings, readings={"pool-0": stale_above}).pool == "pool-0"

    # Past resets_at expires the retained reading so it never blocks into the next cycle.
    expired_line = tile_line(limits, stale_warn, None, NOW + 4 * 86400)
    assert expired_line.state == "unknown"
    assert expired_line.remaining_pct is None

    # Fresh credits balance with missing reserve window never fails open as ok.
    balance_only = reading(used=96).model_copy(
        update={
            "windows": [],
            "freshness": "none",
            "balances": [UsageBalance(id="credits", remaining=100.0, unit="credits")],
            "balance_freshness": "fresh",
            "balance_read_at": NOW,
        }
    )
    missing_line = tile_line(limits, balance_only, None, NOW)
    assert missing_line.state == "unknown"
    assert missing_line.remaining_pct is None

    # Fresh balance + null/missing window with retained window enforces reserve.
    retained_win = UsageWindowView(
        id="7d",
        kind="weekly",
        percent_used=96.0,
        remaining_pct=4.0,
        window_minutes=10080,
        resets_at=NOW + 4 * 86400,
        state="stale",
    )
    balance_only._retained_windows = {"7d": (retained_win, NOW - 600)}
    retained_line = tile_line(limits, balance_only, None, NOW)
    assert retained_line.state == "warn"
    assert retained_line.remaining_pct == pytest.approx(4.0)
    assert retained_line.read_at == NOW - 600
    assert pick(settings, readings={"pool-0": balance_only}).pool == "pool-1"


def test_select_skips_project_blocked_agent_before_unavailable() -> None:
    """Scenario 5: project-blocked agents are skipped with reason blocked_for_project."""
    doc = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "impl", "label": "Implementation"}],
            "presets": [
                {
                    "id": "p1",
                    "name": "P1",
                    "links": [
                        {"agent": "ag_blocked", "model": "m1"},
                        {"agent": "ag_codex", "model": "m2"},
                    ],
                }
            ],
            "hosts": {
                "host-a": {
                    "impl": [
                        [
                            {
                                "preset": "p1",
                                "links": [
                                    {"agent": "ag_blocked", "model": "m1"},
                                    {"agent": "ag_codex", "model": "m2"},
                                ],
                                "weight": 1,
                            }
                        ]
                    ]
                }
            },
        }
    )
    req = ChoiceRequest(
        owner=OWNER,
        host="host-a",
        blocked=frozenset({"ag_blocked"}),
        unavailable=frozenset({"ag_blocked"}),
    )
    outcome = choose(doc, "impl", req, {}, {}, {}, {}, {}, now=NOW)
    assert outcome.link is not None
    assert outcome.link.agent_id == "ag_codex"
    assert any(
        skip.link.agent_id == "ag_blocked" and skip.why == "blocked_for_project"
        for skip in outcome.skipped
    )


def _pause_doc(
    *,
    link_cap: int | None = None,
    pool_cap: int | None = None,
    limit_rules: list[dict[str, Any]] | None = None,
    if_full: str = "queue",
):
    first_link: dict[str, Any] = {"agent": "agent-0", "model": "model-0", "meter": "pool-0"}
    if link_cap is not None:
        first_link.pop("meter")
        first_link["maxRunning"] = link_cap
    raw: dict[str, Any] = {
        "enabled": True,
        "workTypes": [{"id": "work", "label": "Work", "ifFull": if_full}],
        "limits": {"pool-0": {"maxRunning": pool_cap}} if pool_cap is not None else {},
        "presets": [
            {"id": "p0", "name": "P0", "links": [first_link]},
            {"id": "p1", "name": "P1", "links": [{"agent": "agent-1", "model": "model-1"}]},
        ],
        "hosts": {
            "host-a": {
                "work": [
                    [{"preset": "p0", "links": [first_link]}],
                    [{"preset": "p1", "links": [{"agent": "agent-1", "model": "model-1"}]}],
                ]
            }
        },
    }
    if limit_rules is not None:
        raw["schemaVersion"] = 2
        raw["limitRules"] = limit_rules
    return parse_session_choice(raw)


@pytest.mark.parametrize("scope", ["link", "pool", "rule", "members"])
def test_zero_max_running_is_accepted_and_negative_refused(scope):
    if scope == "link":
        doc = _pause_doc(link_cap=0)
        assert doc.presets[0].links[0].max_running == 0
        with pytest.raises(ValidationError):
            _pause_doc(link_cap=-1)
    elif scope == "pool":
        doc = _pause_doc(pool_cap=0)
        assert doc.limits["pool-0"].max_running == 0
        with pytest.raises(ValidationError):
            _pause_doc(pool_cap=-1)
    elif scope == "rule":
        doc = _pause_doc(limit_rules=[{"id": "r0", "agent": "agent-0", "maxRunning": 0}])
        assert doc.limit_rules[0].max_running == 0
        with pytest.raises(ValidationError):
            _pause_doc(limit_rules=[{"id": "r0", "agent": "agent-0", "maxRunning": -1}])
    else:
        doc = _pause_doc(
            limit_rules=[{"id": "g0", "members": [{"agent": "agent-0"}], "maxRunning": 0}]
        )
        assert doc.limit_rules[0].max_running == 0
        with pytest.raises(ValidationError):
            _pause_doc(
                limit_rules=[{"id": "g0", "members": [{"agent": "agent-0"}], "maxRunning": -1}]
            )


@pytest.mark.parametrize("scope", ["link", "pool", "rule", "members"])
def test_selection_skips_paused_link_across_scopes_and_moves_to_next_tier(scope):
    if scope == "link":
        doc = _pause_doc(link_cap=0)
    elif scope == "pool":
        doc = _pause_doc(pool_cap=0)
    elif scope == "rule":
        doc = _pause_doc(limit_rules=[{"id": "r0", "agent": "agent-0", "maxRunning": 0}])
    else:
        doc = _pause_doc(
            limit_rules=[{"id": "g0", "members": [{"agent": "agent-0"}], "maxRunning": 0}]
        )
    # Even when running counts are unavailable, zero cap must skip as paused.
    from omnigent.server.session_choice import RunningSnapshot

    choice = choose(
        doc,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {},
        RunningSnapshot(available=False),
        {},
        {},
        {},
        now=NOW,
    )
    assert choice.outcome == "pick"
    assert choice.tier == 2
    assert choice.link is not None and choice.link.agent_id == "agent-1"
    assert [(s.link.agent_id, s.why) for s in choice.skipped] == [("agent-0", "paused")]


def test_paused_skip_is_never_holdable_and_only_paused_refuses_with_pause_reason():
    doc = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
            "limits": {
                "pool-0": {
                    "maxRunning": 0,
                    "reserve": {"mode": "total", "window": "7d", "pct": 20},
                }
            },
            "presets": [
                {
                    "id": "p0",
                    "name": "P0",
                    "links": [{"agent": "agent-0", "model": "model-0", "meter": "pool-0"}],
                },
                {"id": "p1", "name": "P1", "links": [{"agent": "agent-1", "model": "model-1"}]},
            ],
            "hosts": {
                "host-a": {
                    "work": [
                        [
                            {
                                "preset": "p0",
                                "links": [
                                    {"agent": "agent-0", "model": "model-0", "meter": "pool-0"}
                                ],
                            }
                        ],
                        [
                            {
                                "preset": "p1",
                                "links": [
                                    {"agent": "agent-1", "model": "model-1", "maxRunning": 0}
                                ],
                            }
                        ],
                    ]
                }
            },
        }
    )
    # Quota stop/reserve on paused link must not turn paused into a hold.
    readings = {"pool-0": reading("pool-0", used=100)}
    choice = choose(
        doc,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        readings,
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert choice.outcome == "ask"
    assert choice.reason == PAUSED_REASON
    assert all(s.why == "paused" for s in choice.skipped)

    # Requested model matching only paused link ignores model_mismatch links when naming pause.
    model_choice = choose(
        doc,
        "work",
        ChoiceRequest(OWNER, "host-a", required_model="model-0"),
        {},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert model_choice.outcome == "ask"
    assert PAUSED_REASON in model_choice.reason
    assert [(s.link.agent_id, s.why) for s in model_choice.skipped] == [
        ("agent-0", "paused"),
        ("agent-1", "model_mismatch"),
    ]


def test_paused_drain_target_drops_drain_lock_cleanly():
    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                "host-a": {
                    "work": [
                        [
                            {
                                "links": [
                                    {"agent": "agent-0", "model": "m0"},
                                    {
                                        "agent": "agent-1",
                                        "model": "m1",
                                        "meter": "pool-1",
                                        "fallbackMode": "drain",
                                    },
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    readings = {"agent-0:m0": reading("agent-0:m0", used=100, state="exhausted")}
    plan1 = plan_choice(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        readings,
        {},
        {},
        {},
        {},
        now=NOW,
        drain_locks={},
    )
    assert plan1.lock is not None
    paused = parse_session_choice(
        {
            **choice_document(settings),
            "limits": {"pool-1": {"maxRunning": 0}},
        }
    )
    rev = choice_revision(choice_document(paused))
    plan2 = plan_choice(
        paused,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {},
        {},
        {},
        {},
        {},
        now=NOW + 1,
        drain_locks={plan1.lock.key: plan1.lock.model_copy(update={"settings_revision": rev})},
        settings_revision=rev,
    )
    assert len(plan2.drops) == 1
    assert "Drain target m1 is closed" in plan2.choice.reason
    assert plan2.choice.link is not None and plan2.choice.link.agent_id == "agent-0"


def test_paused_summary_distinguishes_blanket_from_model_overrides():
    doc = parse_session_choice(
        {
            "enabled": True,
            "schemaVersion": 2,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {
                "host-a": {
                    "work": [
                        [
                            {
                                "links": [
                                    {"agent": "agent-blanket", "model": "m1"},
                                    {"agent": "agent-override", "model": "m-open"},
                                    {"agent": "agent-model-only", "model": "m-open"},
                                    {
                                        "agent": "agent-tier-model",
                                        "model": "m-opus",
                                        "maxRunning": 0,
                                    },
                                    {
                                        "agent": "agent-pinned-conflict",
                                        "model": "m-opus",
                                        "maxRunning": 0,
                                    },
                                    {"agent": "agent-modelless", "maxRunning": 0},
                                ]
                            }
                        ]
                    ]
                }
            },
            "limitRules": [
                {"id": "p-blanket", "agent": "agent-blanket", "maxRunning": 0},
                {"id": "p-broad", "agent": "agent-override", "maxRunning": 0},
                {"id": "p-open", "agent": "agent-override", "model": "m-open", "maxRunning": 2},
                {
                    "id": "p-pos",
                    "agent": "agent-pinned-conflict",
                    "model": "m-opus",
                    "maxRunning": 2,
                },
                {
                    "id": "p-model",
                    "agent": "agent-model-only",
                    "model": "m-paused",
                    "maxRunning": 0,
                },
            ],
        }
    )
    entries, by_agent = paused_summary(doc, "host-a", {})
    assert {entry["ruleId"] for entry in entries if entry["scope"] == "rule"} == {
        "p-blanket",
        "p-broad",
        "p-model",
    }
    assert by_agent["agent-blanket"] == {"paused": True, "paused_reason": PAUSED_REASON}
    assert by_agent["agent-modelless"] == {"paused": True, "paused_reason": PAUSED_REASON}
    assert by_agent["agent-tier-model"] == {
        "paused_models": ["m-opus"],
        "paused_reason": PAUSED_REASON,
    }
    assert by_agent["agent-pinned-conflict"] == {
        "paused_models": ["m-opus"],
        "paused_reason": PAUSED_REASON,
    }
    assert by_agent["agent-override"] == {
        "paused_except_models": ["m-open"],
        "paused_reason": PAUSED_REASON,
    }
    assert by_agent["agent-model-only"] == {
        "paused_models": ["m-paused"],
        "paused_reason": PAUSED_REASON,
    }


def test_paused_codex_route_without_model_reports_paused_instead_of_model_unavailable():
    doc = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "codexRoutePools": {"official": "codex"},
            "limits": {"codex": {"maxRunning": 0}},
            "presets": [
                {"id": "p", "name": "P", "links": [{"agent": "codex-native", "meter": "codex"}]}
            ],
            "hosts": {
                "host-a": {
                    "work": [
                        [{"preset": "p", "links": [{"agent": "codex-native", "meter": "codex"}]}]
                    ]
                }
            },
        }
    )
    choice = choose(
        doc,
        "work",
        ChoiceRequest(OWNER, "host-a", products={"codex-native": "codex"}),
        {},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert choice.outcome == "ask"
    assert choice.reason == PAUSED_REASON
    assert [(s.link.agent_id, s.why) for s in choice.skipped] == [("codex-native", "paused")]


def test_paused_codex_route_respects_eligibility_filters_before_pause():
    doc = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "abilityOrder": [["p"], ["caller-high"]],
            "codexRoutePools": {"official": "codex"},
            "limits": {"codex": {"maxRunning": 0}},
            "presets": [
                {"id": "p", "name": "P", "links": [{"agent": "codex-native", "meter": "codex"}]},
                {
                    "id": "caller-high",
                    "name": "Caller",
                    "links": [{"agent": "caller-high", "model": "m-caller"}],
                },
            ],
            "hosts": {
                "host-a": {
                    "work": [
                        [{"preset": "p", "links": [{"agent": "codex-native", "meter": "codex"}]}]
                    ]
                }
            },
        }
    )
    base = ChoiceRequest(OWNER, "host-a", products={"codex-native": "codex"})
    caller = replace(base, caller_product="caller-high", caller_model="m-caller")
    assert choose(doc, "work", caller, {}, {}, {}, {}, {}, now=NOW).reason == PAUSED_REASON
    for request, expected_why in (
        (replace(base, differ_family="gpt"), "same_family"),
        (replace(base, exclude=("codex",)), "excluded"),
    ):
        choice = choose(doc, "work", request, {}, {}, {}, {}, {}, now=NOW)
        assert choice.outcome == "ask"
        assert choice.reason != PAUSED_REASON
        assert [(s.link.agent_id, s.why) for s in choice.skipped] == [
            ("codex-native", expected_why)
        ]


@pytest.mark.asyncio
async def test_f2_read_bare_vs_scoped_diagnostics(db_uri, tmp_path):
    """Bare read is unchanged; scoped read returns read-only authorized diagnostics."""
    from types import SimpleNamespace

    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    host_a = "1" * 32
    host_b = "2" * 32
    other_host = "3" * 32
    agent_a = "a" * 32
    agent_b = "b" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_a, "host-alpha", OWNER)
    hosts.upsert_on_connect(host_b, "host-beta", OWNER)
    hosts.upsert_on_connect(other_host, "host-other", "other@example.test")
    perms = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts, permission_store=perms)
    app.state.project_store = projects
    app.state.host_model_catalog_cache_store = HostModelCatalogCacheStore(db_uri)
    app.state.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(hello=SimpleNamespace(configured_harnesses=None, capabilities=()))
            if hid == host_a
            else None
        )
    )
    agents = app.state.agent_store
    agents.create(agent_a, "Agent A", "test:///a")
    agents.create(agent_b, "Agent B", "test:///b")
    app.state.host_model_catalog_cache_store.upsert(
        host_a, "claude-sdk", [{"id": "m-a"}, {"id": "m-b"}], 9999999999
    )

    off_proj = projects.create(
        "1" * 31 + "a", "OffProject", OWNER, {"orchestration": {"session_choice": "off"}}
    )
    pin_proj = projects.create(
        "1" * 31 + "b", "PinProject", OWNER, {"orchestration": {"session_choice": {"pin": "p-b"}}}
    )
    block_proj = projects.create(
        "1" * 31 + "c",
        "BlockProject",
        OWNER,
        {"blocked_agents": {host_a: [agent_a]}},
    )
    other_proj = projects.create("1" * 31 + "d", "OtherProject", "other@example.test", {})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        bare = await client.get("/v1/me/session-choice")
        assert bare.status_code == 200
        bare_body = bare.json()
        assert "mode" not in bare_body
        link_a = {"agent": agent_a, "model": "m-a", "fallbackMode": "drain"}
        link_b = {"agent": agent_b, "model": "m-b"}
        tier_links = [{"agent": agent_a, "model": "m-a"}, link_b]
        settings = {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [
                {"id": "work", "label": "Work"},
                {"id": "review", "label": "Review", "aliases": ["code-review"]},
            ],
            "presets": [
                {"id": "p-a", "name": "Preset A", "links": [link_a, link_b]},
                {"id": "p-b", "name": "Preset B", "links": [link_b]},
            ],
            "hosts": {
                host_a: {
                    "work": [[{"preset": "p-a", "links": tier_links}]],
                    "review": [[{"preset": "p-a", "links": tier_links}]],
                }
            },
            "limitRules": [
                {"id": "cap-a", "agent": agent_a, "host": host_a, "model": "m-a", "maxRunning": 1},
                {
                    "id": "pause-b",
                    "agent": agent_b,
                    "host": host_a,
                    "model": "m-b",
                    "maxRunning": 0,
                },
            ],
        }
        saved = await client.put(
            "/v1/me/session-choice",
            json={"settings": settings, "expected_revision": bare_body["revision"]},
        )
        assert saved.status_code == 200, saved.text
        rev = saved.json()["revision"]

        # Scoped diagnostic by host name + profile alias resolves without mutating state.
        scoped = await client.get(
            "/v1/me/session-choice",
            params={"target_host": "host-alpha", "profile": "code-review"},
        )
        assert scoped.status_code == 200, scoped.text
        body = scoped.json()
        assert body["mode"] == "scoped"
        assert body["revision"] == rev
        assert body["savedRevision"] == rev
        assert body["available"] is True
        assert body["profileMatched"] is True
        assert body["resolvedRow"]["work_type"] == "review"
        assert body["resolvedRow"]["agent"] == agent_a
        assert body["resolvedRow"]["effectiveLimits"]["maxRunning"]["sourceRuleId"] == "cap-a"
        assert body["pausedAgents"][agent_b]["paused_models"] == ["m-b"]
        assert {p["id"]: p["configuredOnHost"] for p in body["profiles"]} == {
            "work": True,
            "review": True,
        }
        assert (await client.get("/v1/me/session-choice")).json()["runtime"]["drainLocks"] == []

        # Unknown profile does NOT fall back to default work_type.
        unknown = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "profile": "orchestration"},
        )
        assert unknown.status_code == 200, unknown.text
        u_body = unknown.json()
        assert u_body["available"] is False
        assert u_body["profileMatched"] is False
        assert u_body["reason"] == "unknown_work_type"
        assert u_body["resolvedRow"] is None
        assert set(u_body["eligibleProfiles"]) == {"work", "review"}

        # Project overrides and host mismatch / block reporting.
        off_res = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": off_proj.name, "profile": "review"},
        )
        assert off_res.status_code == 200
        assert off_res.json()["available"] is False
        assert off_res.json()["reason"] == "project_session_choice_off"
        assert off_res.json()["project"]["override"] == "off"

        pin_res = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": pin_proj.id, "profile": "review"},
        )
        assert pin_res.status_code == 200
        assert pin_res.json()["project"]["override"] == {"pin": "p-b"}

        blk_res = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": block_proj.name, "profile": "review"},
        )
        assert blk_res.status_code == 200
        assert blk_res.json()["project"]["blockedAgents"] == [agent_a]
        assert blk_res.json()["available"] is False

        host_unconf = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_b, "profile": "review"},
        )
        assert host_unconf.status_code == 200
        assert host_unconf.json()["available"] is False

        # Cross-owner host or project cannot be read.
        assert (
            await client.get("/v1/me/session-choice", params={"target_host": other_host})
        ).status_code == 404
        assert (
            await client.get(
                "/v1/me/session-choice",
                params={"target_host": host_a, "project": other_proj.id},
            )
        ).status_code == 404


@pytest.mark.asyncio
async def test_r1_f4_scoped_get_single_user_project_by_name_id_and_caller(db_uri, tmp_path):
    """Single-user mode looks up projects with user_id=None separately from preferences owner."""
    from types import SimpleNamespace

    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    host_a = "1" * 32
    agent_a = "a" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_a, "host-alpha", RESERVED_USER_LOCAL)
    projects = SqlAlchemyProjectStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts-local"))
    # No auth_provider -> single-user local mode.
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache-local"),
        auth_provider=None,
        user_preferences_store=SqlAlchemyUserPreferencesStore(db_uri),
        host_store=hosts,
    )
    app.state.project_store = projects
    app.state.host_registry = SimpleNamespace(
        get=lambda hid: (
            SimpleNamespace(hello=SimpleNamespace(configured_harnesses=None, capabilities=()))
            if hid == host_a
            else None
        )
    )
    app.state.agent_store.create(agent_a, "Agent A", "test:///a")

    off_proj = projects.create(
        "5" * 31 + "1", "LocalOffProj", None, {"orchestration": {"session_choice": "off"}}
    )
    block_proj = projects.create(
        "5" * 31 + "2", "LocalBlockProj", None, {"blocked_agents": {host_a: [agent_a]}}
    )
    parent = app.state.conversation_store.create_conversation(
        agent_id=agent_a, host_id=host_a, workspace="/opt/work/project", project_id=off_proj.id
    )

    prefs = app.state.user_preferences_store
    bare_rev = prefs.session_choice(RESERVED_USER_LOCAL)["revision"]
    prefs.replace_session_choice(
        RESERVED_USER_LOCAL,
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "hosts": {host_a: {"work": [[{"links": [{"agent": agent_a, "model": "m-a"}]}]]}},
            "limitRules": [],
        },
        bare_rev,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        by_name = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": "LocalOffProj", "profile": "work"},
        )
        assert by_name.status_code == 200, by_name.text
        assert by_name.json()["project"]["id"] == off_proj.id
        assert by_name.json()["reason"] == "project_session_choice_off"

        by_id = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": block_proj.id, "profile": "work"},
        )
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()["project"]["blockedAgents"] == [agent_a]

        inherited = await client.get(
            "/v1/me/session-choice",
            params={"caller_id": parent.id, "profile": "work"},
        )
        assert inherited.status_code == 200, inherited.text
        assert inherited.json()["project"]["id"] == off_proj.id
        assert inherited.json()["project"]["override"] == "off"
        assert inherited.json()["available"] is False


@pytest.mark.asyncio
async def test_r1_f5_scoped_active_host_pin_and_invalid_inferred_host_guards(
    db_uri, tmp_path, monkeypatch
):
    """Scoped read enforces active-host/pin checks and rejects invalid/__sandbox__ hosts."""
    from omnigent.server import session_choice_preview
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    host_active = "1" * 32
    host_inactive = "2" * 32
    agent_a = "a" * 32
    agent_b = "b" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_active, "host-active", OWNER)
    hosts.upsert_on_connect(host_inactive, "host-inactive", OWNER)
    perms = SqlAlchemyPermissionStore(db_uri)
    projects = SqlAlchemyProjectStore(db_uri)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts, permission_store=perms)
    app.state.project_store = projects
    app.state.agent_store.create(agent_a, "Agent A", "test:///a")
    app.state.agent_store.create(agent_b, "Agent B", "test:///b")

    pin_proj = projects.create(
        "6" * 31 + "1",
        "PinActiveCheck",
        OWNER,
        {"orchestration": {"session_choice": {"pin": "p-b"}}},
    )
    sandbox_proj = projects.create(
        "6" * 31 + "2", "SandboxProj", OWNER, {"host_id": "__sandbox__"}
    )
    bad_host_proj = projects.create(
        "6" * 31 + "3", "BadHostProj", OWNER, {"host_id": "not-a-uuid-host"}
    )
    missing_host_proj = projects.create(
        "6" * 31 + "4", "MissingHostProj", OWNER, {"host_id": "9" * 32}
    )

    prefs = app.state.user_preferences_store
    rev = prefs.session_choice(OWNER)["revision"]
    prefs.replace_session_choice(
        OWNER,
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [
                {"id": "work", "label": "Work"},
                {"id": "review", "label": "Review"},
            ],
            "presets": [
                {"id": "p-a", "name": "PA", "links": [{"agent": agent_a, "model": "m-a"}]},
                {"id": "p-b", "name": "PB", "links": [{"agent": agent_b, "model": "m-b"}]},
            ],
            # host_active configures ONLY "work", not "review"; host_inactive configures nothing.
            "hosts": {
                host_active: {
                    "work": [[{"preset": "p-a", "links": [{"agent": agent_a, "model": "m-a"}]}]]
                }
            },
            "limitRules": [],
        },
        rev,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        # 1. Inactive host cannot report available=True under a project pin.
        inactive_pin = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_inactive, "project": pin_proj.id, "profile": "work"},
        )
        assert inactive_pin.status_code == 200, inactive_pin.text
        assert inactive_pin.json()["policyActive"] is False
        assert inactive_pin.json()["available"] is False
        assert inactive_pin.json()["reason"] == "host_unconfigured"

        # 2. Active host without "review" keeps pinned row blocked as unconfigured.
        pin_unconfigured_row = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_active, "project": pin_proj.id, "profile": "review"},
        )
        assert pin_unconfigured_row.status_code == 200, pin_unconfigured_row.text
        assert pin_unconfigured_row.json()["available"] is False
        assert pin_unconfigured_row.json()["reason"] == "profile_unconfigured_on_host"

        # 3. Invalid inferred hosts (__sandbox__, non-UUID, missing) fail before get_host.
        seen_lookups: list[str] = []
        orig_get_host = hosts.get_host

        def spy_get_host(hid: str, *, include_deleted: bool = False):
            seen_lookups.append(hid)
            return orig_get_host(hid, include_deleted=include_deleted)

        monkeypatch.setattr(hosts, "get_host", spy_get_host)

        async def forbid_context(*_a: Any, **_k: Any):
            raise AssertionError("context_request must not run on invalid inferred host")

        monkeypatch.setattr(session_choice_preview, "context_request", forbid_context)

        for proj_id in (sandbox_proj.id, bad_host_proj.id, missing_host_proj.id):
            res = await client.get("/v1/me/session-choice", params={"project": proj_id})
            assert res.status_code >= 400
        assert "__sandbox__" not in seen_lookups
        assert "not-a-uuid-host" not in seen_lookups


@pytest.mark.asyncio
async def test_r2_3_scoped_get_intersects_project_pin_with_work_type(db_uri, tmp_path):
    """A project pin is available exactly where it intersects a configured profile."""
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    host_a = "1" * 32
    agent_a = "a" * 32
    agent_b = "b" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_a, "host-alpha", OWNER)
    projects = SqlAlchemyProjectStore(db_uri)
    app = _preferences_app(
        db_uri, tmp_path, host_store=hosts, permission_store=SqlAlchemyPermissionStore(db_uri)
    )
    app.state.project_store = projects
    app.state.agent_store.create(agent_a, "Agent A", "test:///a")
    app.state.agent_store.create(agent_b, "Agent B", "test:///b")

    pin_proj = projects.create(
        "7" * 31 + "1",
        "PinnedActiveProfileProj",
        OWNER,
        {"orchestration": {"session_choice": {"pin": "p-b"}}},
    )
    compatible = projects.create(
        "7" * 31 + "2",
        "MatchingProfileProj",
        OWNER,
        {"orchestration": {"session_choice": {"pin": "p-a"}}},
    )
    prefs = app.state.user_preferences_store
    rev = prefs.session_choice(OWNER)["revision"]
    prefs.replace_session_choice(
        OWNER,
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work"}],
            "presets": [
                {"id": "p-a", "name": "PA", "links": [{"agent": agent_a, "model": "m-a"}]},
                {"id": "p-b", "name": "PB", "links": [{"agent": agent_b, "model": "m-b"}]},
            ],
            "hosts": {
                host_a: {
                    "work": [[{"preset": "p-a", "links": [{"agent": agent_a, "model": "m-a"}]}]]
                }
            },
            "limitRules": [],
        },
        rev,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        for params in (
            {"target_host": host_a, "project": pin_proj.id, "profile": "work"},
            {"target_host": host_a, "project": pin_proj.id},
        ):
            res = await client.get("/v1/me/session-choice", params=params)
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["policyActive"] is True
            assert body["available"] is False
            assert body["reason"] == "session_choice_pinned"
            assert body["project"]["override"] == {"pin": "p-b"}
            assert body["selection"] is None
            assert body["resolvedRow"] is None

        res = await client.get(
            "/v1/me/session-choice",
            params={"target_host": host_a, "project": compatible.id, "profile": "work"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["available"] is True, res.text
        assert res.json()["resolvedRow"]["agent"] == agent_a


@pytest.mark.parametrize(
    "reported_config",
    [None, {}, {"openai_base_url": "https://default.example.test/v1"}],
    ids=["no-route-report", "empty-codex-config", "default-provider-only"],
)
def test_qualified_codex_pools_keep_distinct_keys_without_reported_endpoints(reported_config):
    import json

    from omnigent.server.session_choice import provider_route
    from omnigent.server.session_choice_runtime import _quota_route_query_params
    from omnigent.usage.routes import codex_routes_from_config

    host_routes = (
        {} if reported_config is None else {"codex": codex_routes_from_config(reported_config)}
    )
    route_pools = {
        "route-a": "pool-a",
        "route-b": "pool-b",
        "krill": "pool-c",
        "cxrouter": "pool-d",
    }
    for prefix, pool in route_pools.items():
        model = f"{prefix}/example-model"
        route = provider_route(
            "host-a",
            "codex-native",
            model,
            route_pools=route_pools,
            product="codex",
            host_routes=host_routes,
        )
        assert json.loads(route) == ["host-a", "codex-native", pool]
        query = _quota_route_query_params(
            host="host-a",
            agent_id="codex-native",
            product="codex",
            model=model,
            pool=pool,
            raw_pool=pool,
            route=route,
            groups={},
            host_routes=host_routes,
        )
        assert query["endpoint"] is None
        assert query["require_exact_endpoint_for_clear"] is False
        assert query["is_official"] is False


@pytest.mark.parametrize(
    "advertise_provider", [False, True], ids=["default-only", "named-provider"]
)
def test_codex_predispatch_claim_uses_decoded_host_route_and_exact_zone(
    advertise_provider, monkeypatch
):
    from types import SimpleNamespace

    from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
    from omnigent.inner.codex_config_sync import apply_codex_omnigent_zone
    from omnigent.server.agent_quota import AgentQuotaService
    from omnigent.server.session_choice_runtime import with_resolved_quotas
    from omnigent.usage.contract import UsageReportV2
    from omnigent.usage.routes import codex_routes_from_config, endpoint_id

    user_zone = "http://127.0.0.1:7312/codex"
    launch_config = {"openai_base_url": user_zone}
    monkeypatch.setattr(
        "omnigent.inner.codex_config_sync._read_codex_route_file",
        lambda _filename: b"port = 7312\n",
    )
    assert apply_codex_omnigent_zone(launch_config)
    launch_zone = launch_config["openai_base_url"]
    assert launch_zone == f"{user_zone}/omnigent"
    user_endpoint, launch_endpoint = endpoint_id(user_zone), endpoint_id(launch_zone)
    assert user_endpoint and launch_endpoint and user_endpoint != launch_endpoint

    config = {"openai_base_url": user_zone}
    if advertise_provider:
        config["model_providers"] = {"example": {"base_url": launch_zone}}
    host_routes = {"codex": codex_routes_from_config(config)}
    hello = decode_host_frame(
        encode_host_frame(HostHelloFrame("0.1.0", 1, "Example host", routes=host_routes))
    )
    assert isinstance(hello, HostHelloFrame)

    service = AgentQuotaService(SimpleNamespace(), None, None, None, None)
    app = SimpleNamespace(state=SimpleNamespace(agent_quota_service=service))
    settings = parse_session_choice({"codexRoutePools": {"example": "pool-a"}})
    link = Link(agent="codex-native", model="example/model")
    request = ChoiceRequest(
        OWNER,
        "host-a",
        products={"codex-native": "codex"},
        host_routes=hello.routes,
    )

    def report_claim(account, **scope):
        service.report_account(
            OWNER,
            account,
            UsageReportV2.model_validate(
                {
                    "schema_version": 2,
                    "observed_at": NOW,
                    "source": "router",
                    "product": "codex",
                    "host_id": "host-a",
                    "route": {"product": "codex", "model_prefixes": ["example"], **scope},
                }
            ),
            now=NOW,
        )

    report_claim("prefix-claim", host_id="host-a")
    report_claim("default-zone-claim", host_id="host-a", endpoint=user_endpoint)
    report_claim("other-host-claim", host_id="host-b", endpoint=launch_endpoint)
    key = (link.agent_id, link.model)

    initial = with_resolved_quotas(
        app, settings, request, {}, NOW, extra_links=(link,)
    ).quota_resolutions[key]
    assert initial.matched_claim and initial.view is not None
    assert initial.view.id == "prefix-claim"

    report_claim("launch-zone-claim", host_id="host-a", endpoint=launch_endpoint)
    resolved = with_resolved_quotas(
        app, settings, request, {}, NOW, extra_links=(link,)
    ).quota_resolutions[key]
    assert resolved.matched_claim and resolved.view is not None
    assert resolved.view.id == ("launch-zone-claim" if advertise_provider else "prefix-claim")


def test_cxrouter_live_route_meters_on_official_and_falls_back_to_krill():
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.session_choice import evaluate_candidate_limits, link_closed

    settings = parse_session_choice(
        {
            "schemaVersion": 2,
            "enabled": True,
            "workTypes": [{"id": "debug", "label": "Debug"}],
            "codexRoutePools": {
                "cxrouter": "krill",
                "krill": "krill",
                "official": "codex-pro",
            },
            "limits": {
                "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4.0}},
                "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14.0}},
            },
            "presets": [
                {
                    "id": "p-sol",
                    "name": "Sol",
                    "links": [{"agent": "codex-native", "model": "cxrouter/gpt-6.2-sol"}],
                }
            ],
            "hosts": {
                "host-a": {
                    "debug": [
                        [
                            {
                                "preset": "p-sol",
                                "links": [
                                    {"agent": "codex-native", "model": "cxrouter/gpt-6.2-sol"}
                                ],
                            }
                        ]
                    ]
                }
            },
            "limitRules": [],
        }
    )
    krill_below = UsageAccountView(
        id="krill",
        kind="account",
        display_name="Krill",
        state="ok",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="card",
                kind="other",
                remaining_pct=1.14,
                resets_at=NOW + 4 * 86400,
                state="ok",
            )
        ],
    )
    krill_ok = UsageAccountView(
        id="krill",
        kind="account",
        display_name="Krill",
        state="ok",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="card",
                kind="other",
                remaining_pct=50.0,
                resets_at=NOW + 4 * 86400,
                state="ok",
            )
        ],
    )
    official_ok = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        state="ok",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=95.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 6 * 86400,
                state="ok",
            )
        ],
    )
    official_at_line = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        state="ok",
        freshness="fresh",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=10.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 86400,
                state="ok",
            )
        ],
    )
    live = LiveRoute("official", ("official", "krill"), NOW)
    base_req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"codex-native": "codex"},
        harnesses={"codex-native": "codex-native"},
        codex_relay_route=live,
    )
    link = Link(agent="codex-native", model="cxrouter/gpt-6.2-sol")
    work = settings.work_types[0]

    # 1. Official fresh + ok -> admitted on codex-pro while krill is below 4%.
    picked = choose(
        settings,
        "debug",
        base_req,
        {"krill": krill_below, "codex-pro": official_ok},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert (picked.outcome, picked.pool) == ("pick", "codex-pro")
    assert not link_closed(
        settings,
        work,
        link,
        base_req,
        {"krill": krill_below, "codex-pro": official_ok},
        {},
        {},
        NOW,
    )

    # 2. Official at line + krill below line -> falls back to krill and skips reserve.
    both_reserved = choose(
        settings,
        "debug",
        base_req,
        {"krill": krill_below, "codex-pro": official_at_line},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert both_reserved.outcome == "ask"
    assert [(s.why, s.pool, s.until) for s in both_reserved.skipped] == [
        ("reserve", "krill", NOW + 4 * 86400)
    ]
    assert link_closed(
        settings,
        work,
        link,
        base_req,
        {"krill": krill_below, "codex-pro": official_at_line},
        {},
        {},
        NOW,
    )

    # 3. Official at line + krill ok -> falls back and admits on krill.
    fallback_admit = choose(
        settings,
        "debug",
        base_req,
        {"krill": krill_ok, "codex-pro": official_at_line},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert (fallback_admit.outcome, fallback_admit.pool) == ("pick", "krill")

    # The explicitly qualified link keeps its own reserve when the live pool is healthy.
    explicit = Link(agent="codex-native", model="official/gpt-6.2-sol")
    skipped, pool, _, _ = evaluate_candidate_limits(
        settings,
        work,
        explicit,
        replace(base_req, codex_relay_route=replace(live, route="krill")),
        {"krill": krill_ok, "codex-pro": official_at_line},
        {},
        {},
        NOW,
    )
    assert skipped is not None
    assert (skipped.why, pool) == ("reserve", "codex-pro")

    # 4. Stale/unknown or unmapped live route -> today's behaviour (judges krill).
    for req in (
        replace(base_req, codex_relay_route=None),
        replace(base_req, codex_relay_route=LiveRoute("unmapped", ("unmapped", "krill"), NOW)),
    ):
        unchanged = choose(
            settings,
            "debug",
            req,
            {"krill": krill_below, "codex-pro": official_ok},
            {},
            {},
            {},
            {},
            now=NOW,
        )
        assert unchanged.outcome == "ask"
        assert [(s.why, s.pool) for s in unchanged.skipped] == [("reserve", "krill")]

    # 5. Live pool ok on quota but on cooldown -> skipped on codex-pro without bypassing.
    cooled = choose(
        settings,
        "debug",
        base_req,
        {"krill": krill_ok, "codex-pro": official_ok},
        {},
        {},
        {"codex-pro": NOW + 300},
        {},
        now=NOW,
    )
    assert cooled.outcome == "ask"
    assert [(s.why, s.pool) for s in cooled.skipped] == [("cooldown", "codex-pro")]

    # 6. Balance strategy ranks official's reading against competing candidates instead of krill's.
    balanced_raw = deepcopy(choice_document(settings))
    balanced_raw["hosts"]["host-a"]["debug"].append(
        [{"links": [{"agent": "claude", "model": "claude-sonnet"}]}]
    )
    balanced_raw["limits"]["codex-pro"] = {"reserve": {"mode": "total", "window": "7d", "pct": 5}}
    balanced_settings = parse_session_choice({**balanced_raw, "strategy": "balance"})
    official_low = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        freshness="fresh",
        state="low",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=15.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 6 * 86400,
                state="low",
            ),
        ],
    )
    claude_ok = UsageAccountView(
        id="claude",
        kind="account",
        display_name="Claude",
        freshness="fresh",
        state="ok",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=90.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 6 * 86400,
                state="ok",
            ),
        ],
    )
    claude_tight = UsageAccountView(
        id="claude",
        kind="account",
        display_name="Claude",
        freshness="fresh",
        state="tight",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=60.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 6 * 86400,
                state="tight",
            ),
        ],
    )
    krill_low_reading = UsageAccountView(
        id="krill",
        kind="account",
        display_name="Krill",
        freshness="fresh",
        state="low",
        windows=[
            UsageWindowView(
                id="card",
                kind="other",
                remaining_pct=15.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 6 * 86400,
                state="low",
            ),
        ],
    )
    bal_req = replace(
        base_req,
        products={"codex-native": "codex", "claude": "claude"},
        harnesses={"codex-native": "codex-native", "claude": "claude-code"},
    )
    prefers_claude = choose(
        balanced_settings,
        "debug",
        bal_req,
        {"krill": krill_ok, "codex-pro": official_low, "claude:claude-sonnet": claude_ok},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert prefers_claude.link is not None
    assert (prefers_claude.outcome, prefers_claude.link.agent_id, prefers_claude.pool) == (
        "pick",
        "claude",
        "claude:claude-sonnet",
    )

    prefers_official = choose(
        balanced_settings,
        "debug",
        bal_req,
        {
            "krill": krill_low_reading,
            "codex-pro": official_ok,
            "claude:claude-sonnet": claude_tight,
        },
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert prefers_official.link is not None
    assert (prefers_official.outcome, prefers_official.link.agent_id, prefers_official.pool) == (
        "pick",
        "codex-native",
        "codex-pro",
    )


def test_unmetered_non_codex_link_keeps_link_max_running_over_derived_pool_cap():
    settings = parse_session_choice(
        {
            "defaultWorkType": "work",
            "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
            "limits": {"claude:claude-sonnet": {"maxRunning": 3}},
            "hosts": {
                "host-a": {
                    "work": [
                        [
                            {
                                "links": [
                                    {
                                        "agent": "claude-agent",
                                        "model": "claude-sonnet",
                                        "maxRunning": 1,
                                    }
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"claude-agent": "claude"},
        harnesses={"claude-agent": "claude-code"},
    )
    held = choose(
        settings,
        "work",
        req,
        {},
        {"claude:claude-sonnet": ("child-1",)},
        {},
        {},
        {},
        now=NOW,
    )
    assert held.outcome == "hold"
    assert [(s.why, s.running) for s in held.skipped] == [("busy", ("child-1",))]


def test_pool_of_session_keeps_admitted_live_pool_after_slot_marker_cleared():
    import json

    settings = parse_session_choice(
        {"codexRoutePools": {"cxrouter": "krill", "official": "codex-pro"}}
    )
    # Runner live-status reporting strips SLOT_LABEL; the recorded admission pool remains
    # authoritative for the admitted model while changing model_override still re-derives.
    running_conv = Conversation(
        id="child-live",
        created_at=NOW,
        updated_at=NOW,
        root_conversation_id="child-live",
        model_override="cxrouter/gpt-6.2-sol",
        reported_model="gpt-6.2-sol",
        labels={
            CHOICE_LABEL: json.dumps(
                {
                    "outcome": "pick",
                    "pool": "codex-pro",
                    "poolRoute": '["host-a", "codex-native", "codex-pro"]',
                    "model": "cxrouter/gpt-6.2-sol",
                }
            )
        },
    )
    assert pool_of_session(running_conv, settings, product="codex") == "codex-pro"
    switched = replace(running_conv, model_override="cxrouter/gpt-5.4")
    assert pool_of_session(switched, settings, product="codex") == "krill"


def test_drain_lock_continuing_on_fallback_refreshes_pool_and_route():
    from omnigent.host.cxrouter_live_route import LiveRoute

    raw: dict[str, Any] = {
        "defaultWorkType": "debug",
        "workTypes": [{"id": "debug", "label": "Debug", "ifFull": "queue"}],
        "codexRoutePools": {"cxrouter": "krill", "official": "codex-pro"},
        "limits": {
            "codex-pro": {"reserve": {"mode": "daily", "window": "7d", "pct": 14}},
            "krill": {"reserve": {"mode": "total", "window": "card", "pct": 4}},
        },
        "hosts": {
            "host-a": {
                "debug": [
                    [
                        {
                            "links": [
                                {"agent": "claude", "model": "claude-opus"},
                                {
                                    "agent": "codex-native",
                                    "model": "cxrouter/gpt-6.2-sol",
                                    "fallbackMode": "drain",
                                },
                            ]
                        }
                    ]
                ]
            }
        },
    }
    revision = "rev-drain"
    req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"claude": "claude", "codex-native": "codex"},
        harnesses={"claude": "claude-code", "codex-native": "codex-native"},
        codex_relay_route=LiveRoute("official", ("official", "krill"), NOW),
    )
    claude_low = UsageAccountView(
        id="claude",
        kind="account",
        display_name="Claude",
        freshness="fresh",
        state="warn",
        windows=[
            UsageWindowView(
                id="7d", kind="weekly", remaining_pct=1.0, resets_at=NOW + 4 * 86400, state="warn"
            ),
        ],
    )
    settings_with_claude = parse_session_choice(
        {
            **raw,
            "limits": {
                **raw["limits"],
                "claude:claude-opus": {"reserve": {"mode": "total", "window": "7d", "pct": 10}},
            },
        }
    )
    official_ok = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        freshness="fresh",
        state="ok",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=90.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 4 * 86400,
                state="ok",
            ),
        ],
    )
    official_reserved = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        freshness="fresh",
        state="warn",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=10.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 86400,
                state="warn",
            ),
        ],
    )
    krill_ok = UsageAccountView(
        id="krill",
        kind="account",
        display_name="Krill",
        freshness="fresh",
        state="ok",
        windows=[
            UsageWindowView(
                id="card", kind="other", remaining_pct=80.0, resets_at=NOW + 4 * 86400, state="ok"
            ),
        ],
    )
    started = plan_choice(
        settings_with_claude,
        "debug",
        req,
        {"claude:claude-opus": claude_low, "codex-pro": official_ok, "krill": krill_ok},
        {},
        {},
        {},
        {},
        now=NOW,
        drain_locks={},
        settings_revision=revision,
    )
    assert started.choice.pool == "codex-pro"
    assert started.lock is not None
    assert started.replacing_lock is None
    assert started.lock.pool == "codex-pro"
    assert started.lock.route == '["host-a", "codex-native", "codex-pro"]'

    continued = plan_choice(
        settings_with_claude,
        "debug",
        req,
        {"claude:claude-opus": claude_low, "codex-pro": official_reserved, "krill": krill_ok},
        {},
        {},
        {},
        {},
        now=NOW + 10,
        drain_locks={started.lock.key: started.lock},
        settings_revision=revision,
    )
    assert continued.choice.pool == "krill"
    assert "Continuing to drain" in continued.choice.reason
    assert continued.replacing_lock == started.lock
    assert continued.lock is not None
    assert continued.lock.since == started.lock.since
    assert continued.lock.pool == "krill"
    assert continued.lock.route == '["host-a", "codex-native", "krill"]'


def test_router_refusal_display_pool_keeps_evaluated_pool_for_queue_hold() -> None:
    """Keep router display pool names in recovery payloads without altering queue pool binding."""
    from omnigent.router_refusal import RouterRefusalInfo

    settings = parse_session_choice(
        {
            "enabled": True,
            "workTypes": [{"id": "work", "label": "Work", "ifFull": "queue"}],
            "hosts": {
                "host-a": {
                    "work": [
                        [
                            {
                                "links": [
                                    {"agent": "claude-native", "model": "claude-opus"},
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    pool = "claude:claude-opus"
    clears_at = NOW + 1800
    refusal = RouterRefusalInfo(
        pool="claude-gpt",
        clears_at=clears_at,
        earliest_candidate="acct-1",
    )
    req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"claude-native": "claude"},
        pool_refusals={pool: refusal},
    )

    cooldown_plan = plan_choice(
        settings,
        "work",
        req,
        {},
        {},
        {},
        {pool: NOW + 600},
        {},
        now=NOW,
    )
    assert cooldown_plan.choice.outcome == "ask"
    assert cooldown_plan.choice.skipped[0].pool == pool
    assert cooldown_plan.choice.skipped[0].payload()["pool"] == "claude-gpt"
    assert "claude-gpt" in (cooldown_plan.choice.skipped[0].message or "")

    exhausted_reading = UsageAccountView(
        id=pool,
        kind="account",
        display_name="Claude Opus",
        freshness="fresh",
        state="exhausted",
        windows=[
            UsageWindowView(
                id="5h",
                kind="rolling",
                remaining_pct=0.0,
                resets_at=clears_at,
                window_minutes=300,
                state="exhausted",
            ),
        ],
    )
    exhausted_plan = plan_choice(
        settings,
        "work",
        req,
        {pool: exhausted_reading},
        {},
        {},
        {},
        {},
        now=NOW,
    )
    assert exhausted_plan.choice.outcome == "ask"
    assert exhausted_plan.choice.skipped[0].pool == pool
    assert exhausted_plan.choice.skipped[0].payload()["pool"] == "claude-gpt"
    assert "claude-gpt" in (exhausted_plan.choice.skipped[0].message or "")


def test_resolved_provider_route_separates_host_endpoint_from_pool_override() -> None:
    from omnigent.host.cxrouter_live_route import LiveRoute
    from omnigent.server.session_choice import (
        ChoiceState,
        EffectiveQuotaReadings,
        candidate_lines,
        provider_route,
    )
    from omnigent.usage.route_holds import RouteHold
    from omnigent.usage.routes import HarnessRoutes

    settings = parse_session_choice(
        {
            "defaultWorkType": "debug",
            "workTypes": [{"id": "debug", "label": "Debug", "ifFull": "queue"}],
            "codexRoutePools": {"cxrouter": "krill", "official": "codex-pro"},
            "limits": {
                "claude:claude-opus": {"reserve": {"mode": "total", "window": "7d", "pct": 10}},
            },
            "hosts": {
                "host-a": {
                    "debug": [
                        [
                            {
                                "links": [
                                    {"agent": "claude", "model": "claude-opus"},
                                    {
                                        "agent": "codex-native",
                                        "model": "cxrouter/gpt-6.2-sol",
                                        "fallbackMode": "drain",
                                    },
                                ]
                            }
                        ]
                    ]
                }
            },
        }
    )
    endpoint_route = '["host-a", "codex-native", "ep-1234567890ab"]'
    req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"claude": "claude", "codex-native": "codex"},
        harnesses={"claude": "claude-code", "codex-native": "codex-native"},
        host_routes={
            "codex": HarnessRoutes(
                default_provider="cxrouter",
                providers={"cxrouter": "ep-1234567890ab"},
            )
        },
        codex_relay_route=LiveRoute("official", ("official", "krill"), NOW),
    )
    claude_low = UsageAccountView(
        id="claude",
        kind="account",
        display_name="Claude",
        freshness="fresh",
        state="warn",
        windows=[
            UsageWindowView(
                id="7d", kind="weekly", remaining_pct=1.0, resets_at=NOW + 86400, state="warn"
            )
        ],
    )
    codex_ok = UsageAccountView(
        id="codex-pro",
        kind="account",
        display_name="Official",
        freshness="fresh",
        state="ok",
        windows=[
            UsageWindowView(
                id="7d",
                kind="weekly",
                remaining_pct=90.0,
                window_minutes=7 * 1440,
                resets_at=NOW + 4 * 86400,
                state="ok",
            )
        ],
    )
    plan = plan_choice(
        settings,
        "debug",
        req,
        {"claude:claude-opus": claude_low, "codex-pro": codex_ok},
        {},
        {},
        {},
        {},
        now=NOW,
        drain_locks={},
        settings_revision="rev-ep",
    )
    assert plan.lock is not None
    assert plan.lock.pool == "codex-pro"
    assert plan.lock.route == endpoint_route

    link = settings.hosts["host-a"]["debug"][0][0].links[1]
    assert (
        provider_route(
            req.host,
            link.agent_id,
            link.model,
            route_pools=settings.codex_route_pools,
            product="codex",
            host_routes=req.host_routes,
            harness="codex-native",
        )
        == endpoint_route
    )

    state = ChoiceState()
    state.route_holds.record(
        OWNER,
        RouteHold(route=endpoint_route, state="limited", observed_at=NOW, until=NOW + 600),
        None,
    )
    readings = EffectiveQuotaReadings({}, state, OWNER, NOW, {})
    lines = candidate_lines(settings, link, req, readings, {}, NOW, pool_override="codex-pro")
    assert any(line.state == "stop" for _, line in lines)

    # Legacy hosts without endpoint reports still match their cxrouter hold under policy overrides.
    legacy_route = '["host-a", "codex-native", "krill"]'
    legacy_req = ChoiceRequest(
        OWNER,
        "host-a",
        products={"codex-native": "codex"},
        harnesses={"codex-native": "codex-native"},
        codex_relay_route=LiveRoute("official", ("official", "krill"), NOW),
    )
    state.route_holds.record(
        OWNER,
        RouteHold(route=legacy_route, state="limited", observed_at=NOW, until=NOW + 600),
        None,
    )
    legacy_lines = candidate_lines(
        settings, link, legacy_req, readings, {}, NOW, pool_override="codex-pro"
    )
    assert any(line.state == "stop" for _, line in legacy_lines)


@pytest.mark.asyncio
async def test_put_session_choice_rejects_missing_effort_and_allows_no_effort_models(
    db_uri, tmp_path
):
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from omnigent.stores.host_store import HostStore

    host_id = "1" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host-alpha", OWNER)
    app = _preferences_app(db_uri, tmp_path, host_store=hosts)
    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        host_id,
        "acp:cursor",
        [{"id": "cursor-no-effort", "efforts": []}],
        9999999999,
    )
    app.state.host_model_catalog_cache_store = catalogs

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        rev = (await client.get("/v1/me/session-choice")).json()["revision"]
        missing = await client.put(
            "/v1/me/session-choice",
            json={
                "settings": {
                    "schemaVersion": 2,
                    "enabled": True,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "limitRules": [],
                    "presets": [
                        {
                            "id": "p-codex",
                            "name": "Codex",
                            "links": [{"agent": "codex", "model": "gpt-5.4"}],
                        }
                    ],
                },
                "expected_revision": rev,
            },
        )
        assert missing.status_code == 422, missing.text
        assert "codex" in missing.text
        assert "gpt-5.4" in missing.text
        assert "high" in missing.text

        allowed = await client.put(
            "/v1/me/session-choice",
            json={
                "settings": {
                    "schemaVersion": 2,
                    "enabled": True,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "limitRules": [],
                    "presets": [
                        {
                            "id": "p-ag-o",
                            "name": "AG O",
                            "links": [
                                {
                                    "agent": "ag-acp",
                                    "model": "gemini-pro-orchestrator-neon",
                                }
                            ],
                        },
                        {
                            "id": "p-cursor-no-effort",
                            "name": "Cursor no effort",
                            "links": [{"agent": "acp:cursor", "model": "cursor-no-effort"}],
                        },
                        {
                            "id": "p-codex-ok",
                            "name": "Codex",
                            "links": [
                                {
                                    "agent": "codex",
                                    "model": "gpt-5.4",
                                    "effort": "high",
                                }
                            ],
                        },
                    ],
                },
                "expected_revision": rev,
            },
        )
        assert allowed.status_code == 200, allowed.text

        # Stale expected_revision with an effortless link must return 409 (not 422).
        stale = await client.put(
            "/v1/me/session-choice",
            json={
                "settings": {
                    "schemaVersion": 2,
                    "enabled": True,
                    "workTypes": [{"id": "work", "label": "Work"}],
                    "limitRules": [],
                    "presets": [
                        {
                            "id": "p-codex-stale",
                            "name": "Codex",
                            "links": [{"agent": "codex", "model": "gpt-5.4"}],
                        }
                    ],
                },
                "expected_revision": rev,
            },
        )
        assert stale.status_code == 409, stale.text


@pytest.mark.asyncio
async def test_put_session_choice_grandfathers_stored_links_and_rejects_new_or_cleared(
    db_uri, tmp_path
):
    store = SqlAlchemyUserPreferencesStore(db_uri)
    legacy_doc = {
        "schemaVersion": 2,
        "enabled": True,
        "workTypes": [
            {"id": "work", "label": "Work"},
            {"id": "review", "label": "Review"},
        ],
        "limitRules": [],
        "presets": [
            {
                "id": "p-legacy",
                "name": "Legacy",
                "links": [{"agent": "codex", "model": "gpt-5.4"}],
            },
            {
                "id": "p-effortful",
                "name": "Effortful",
                "links": [{"agent": "codex", "model": "gpt-5.4", "effort": "high"}],
            },
        ],
        "hosts": {
            "h-1": {
                "work": [[{"links": [{"agent": "codex", "model": "gpt-5.4"}]}]],
                "review": [
                    [{"links": [{"agent": "codex", "model": "gpt-5.4", "effort": "high"}]}]
                ],
            }
        },
    }
    rev0 = store.session_choice(OWNER)["revision"]
    stored = store.replace_session_choice(OWNER, legacy_doc, rev0)
    rev1 = stored["revision"]

    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": OWNER},
    ) as client:
        # Unrelated rename preserves effortless links across presets and workTypes.
        renamed = deepcopy(legacy_doc)
        renamed["presets"][0]["name"] = "Legacy Renamed"
        ok = await client.put(
            "/v1/me/session-choice",
            json={"settings": renamed, "expected_revision": rev1},
        )
        assert ok.status_code == 200, ok.text
        rev2 = ok.json()["revision"]

        # Adding a new effortless link fails 422.
        added = deepcopy(renamed)
        added["presets"].append(
            {
                "id": "p-new",
                "name": "New",
                "links": [{"agent": "codex", "model": "gpt-5.4"}],
            }
        )
        add_fail = await client.put(
            "/v1/me/session-choice",
            json={"settings": added, "expected_revision": rev2},
        )
        assert add_fail.status_code == 422, add_fail.text

        # Clearing effort on an existing effortful link fails 422.
        cleared = deepcopy(renamed)
        cleared["presets"][1]["links"][0].pop("effort", None)
        clear_fail = await client.put(
            "/v1/me/session-choice",
            json={"settings": cleared, "expected_revision": rev2},
        )
        assert clear_fail.status_code == 422, clear_fail.text

        # Deleting a legacy effortless preset must not credit clearing effort in another preset.
        cross_preset = deepcopy(renamed)
        cross_preset["presets"][0]["links"] = []
        cross_preset["presets"][1]["links"][0].pop("effort", None)
        cross_preset_fail = await client.put(
            "/v1/me/session-choice",
            json={"settings": cross_preset, "expected_revision": rev2},
        )
        assert cross_preset_fail.status_code == 422, cross_preset_fail.text

        # Deleting a legacy effortless host work-type link must not credit another work-type.
        cross_wt = deepcopy(renamed)
        cross_wt["hosts"]["h-1"]["work"] = [[{"links": []}]]
        cross_wt["hosts"]["h-1"]["review"][0][0]["links"][0].pop("effort", None)
        cross_wt_fail = await client.put(
            "/v1/me/session-choice",
            json={"settings": cross_wt, "expected_revision": rev2},
        )
        assert cross_wt_fail.status_code == 422, cross_wt_fail.text


def test_exclude_does_not_renew_active_cooldown_shorten_longer_or_pollute_router_refusal():
    from datetime import UTC

    from omnigent.router_refusal import RouterRefusalInfo
    from omnigent.usage.contract import PoolAdmissionObservation

    t0 = NOW
    settings = table((1, 1))
    state = ChoiceState()

    def select(now, *, exclude=(), required_model=None, provider_groups=None):
        return state.select(
            settings,
            "work",
            ChoiceRequest(
                OWNER,
                "host-a",
                exclude=exclude,
                required_model=required_model,
                provider_groups=provider_groups or {},
            ),
            {},
            {},
            {},
            now=now,
        )

    # First admitted exclude starts one 600s cooldown.
    first = select(t0, exclude=("pool-0",))
    assert first.pool == "pool-1"
    assert state.cooldowns[(OWNER, "pool-0")] == t0 + 600

    # Repeat excludes before expiry skip pool-0 without sliding the cooldown window.
    for offset in (575, 596):
        repeated = select(t0 + offset, exclude=("pool-0",))
        assert repeated.pool == "pool-1"
        assert repeated.skipped[0].why == "excluded"
        assert state.cooldowns[(OWNER, "pool-0")] == t0 + 600

    # Canonical alias excludes also avoid sliding the active cooldown.
    from omnigent.models.model_reference import provider_groups

    alias_groups = provider_groups([("old", "new")])
    alias_raw = table((1, 1)).model_dump(mode="json", by_alias=True)
    alias_raw["presets"][0]["links"][0].update({"model": "new/x", "meter": "pi:new/x"})
    alias_raw["hosts"]["host-a"]["work"][0][0]["links"][0].update(
        {"model": "new/x", "meter": "pi:new/x"}
    )
    alias_settings = parse_session_choice(alias_raw)
    alias_state = ChoiceState()
    alias_state.select(
        alias_settings,
        "work",
        ChoiceRequest(OWNER, "host-a", exclude=("pi:new/x",), provider_groups=alias_groups),
        {},
        {},
        {},
        now=t0,
    )
    assert alias_state.cooldowns[(OWNER, "pi:new/x")] == t0 + 600
    aliased = alias_state.select(
        alias_settings,
        "work",
        ChoiceRequest(OWNER, "host-a", exclude=("pi:old/x",), provider_groups=alias_groups),
        {},
        {},
        {},
        now=t0 + 580,
    )
    assert aliased.pool == "pool-1"
    assert alias_state.cooldowns[(OWNER, "pi:new/x")] == t0 + 600

    # Expiry unlocks required_model requests carrying no excludes.
    recovered = select(t0 + 600, required_model="model-0")
    assert recovered.outcome == "pick" and recovered.pool == "pool-0"
    assert (OWNER, "pool-0") not in state.cooldowns

    # Exclude never shortens a longer active provider cooldown.
    state.non_router_cooldowns[(OWNER, "pool-0")] = t0 + 1800
    state.cooldowns[(OWNER, "pool-0")] = t0 + 1800
    shorter = select(t0 + 600, exclude=("pool-0",))
    assert shorter.pool == "pool-1"
    assert state.cooldowns[(OWNER, "pool-0")] == t0 + 1800
    assert state.non_router_cooldowns[(OWNER, "pool-0")] == t0 + 1800

    # Exclude does not pollute an active router refusal cooldown into non_router_cooldowns.
    state.non_router_cooldowns.clear()
    state.cooldowns.clear()
    state.record_router_refusal(
        OWNER,
        "pool-0",
        RouterRefusalInfo(pool="pool-0", reason="health"),
        host="host-a",
        source="cooldown",
        source_until=t0 + 900,
        observed_at=t0 + 600,
        expires_at=t0 + 900,
    )
    during_refusal = select(t0 + 700, exclude=("pool-0",))
    assert during_refusal.pool == "pool-1"
    assert (OWNER, "pool-0") not in state.non_router_cooldowns
    assert state.cooldowns[(OWNER, "pool-0")] == t0 + 900

    ready = PoolAdmissionObservation.model_validate(
        {
            "host": "host-a",
            "pool": "pool-0",
            "admission": "ready",
            "reason": None,
            "observedAt": datetime.fromtimestamp(t0 + 710, tz=UTC).isoformat(),
            "validUntil": datetime.fromtimestamp(t0 + 1310, tz=UTC).isoformat(),
            "retryAt": None,
        }
    )
    state.pool_admission.record(OWNER, (ready,), t0 + 710)
    assert (OWNER, "pool-0") not in state.cooldowns


def test_refused_ask_exclude_does_not_start_cooldown_or_drop_drain_lock():
    settings = fallback_table(second_mode="drain", third_mode="return")
    state = ChoiceState()
    stopped = {
        "pool-0": reading("pool-0", used=100),
        "pool-2": reading("pool-2", used=100),
    }
    first = state.select(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        stopped,
        {},
        {},
        now=NOW,
        drain_locks={},
        settings_revision="rev",
    )
    lock = first.lock
    assert lock is not None and lock.pool == "pool-1"

    refused = state.select(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a", exclude=("pool-0", "pool-1", "pool-2")),
        {},
        {},
        {},
        now=NOW + 1,
        drain_locks={lock.key: lock},
        settings_revision="rev",
    )
    assert refused.choice.outcome == "ask"
    assert refused.drops == ()
    assert state.cooldowns == {}
    assert state.non_router_cooldowns == {}

    # Existing provider cooldown closing the locked fallback also drops nothing on refused ask.
    ask_settings = fallback_table(
        second_mode="drain",
        third_mode="return",
        workTypes=[{"id": "work", "label": "Work", "ifFull": "ask"}],
    )
    state.cooldowns[(OWNER, "pool-1")] = NOW + 300
    refused_cooled = state.select(
        ask_settings,
        "work",
        ChoiceRequest(OWNER, "host-a", exclude=("pool-0",)),
        {"pool-2": reading("pool-2", used=100)},
        {},
        {},
        now=NOW + 1,
        drain_locks={lock.key: lock},
        settings_revision="rev",
    )
    assert refused_cooled.choice.outcome == "ask"
    assert refused_cooled.drops == ()
    assert state.cooldowns == {(OWNER, "pool-1"): NOW + 300}
    assert state.non_router_cooldowns == {}
    state.cooldowns.clear()

    unlocked = state.select(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {},
        {},
        {},
        now=NOW + 2,
        drain_locks={lock.key: lock},
        settings_revision="rev",
    )
    assert unlocked.choice.outcome == "pick"
    assert unlocked.choice.pool == "pool-1"


@pytest.mark.parametrize("active", [False, True])
def test_held_exclusion_does_not_start_a_cooldown_or_drop_a_lock(active):
    settings = fallback_table(
        second_mode="drain",
        third_mode="return",
        limits={"pool-1": {"maxRunning": 1}, "pool-2": {"maxRunning": 1}},
    )
    state = ChoiceState()
    first = state.select(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a"),
        {pool: reading(pool, used=100) for pool in ("pool-0", "pool-2")},
        {},
        {},
        now=NOW,
        drain_locks={},
        settings_revision="rev",
    )
    lock = first.lock
    assert lock and lock.pool == "pool-1"
    if active:
        state.cooldowns[OWNER, "pool-0"] = NOW + 300
    before = state.cooldowns.copy()
    held = state.select(
        settings,
        "work",
        ChoiceRequest(OWNER, "host-a", exclude=("pool-0",)),
        {},
        {"pool-1": ("busy",), "pool-2": ("other",)},
        {},
        now=NOW + 1,
        drain_locks={lock.key: lock},
        settings_revision="rev",
    )
    assert held.choice.outcome == "hold"
    assert not held.drops
    assert state.cooldowns == before
    assert not state.non_router_cooldowns
