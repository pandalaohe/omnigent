"""Private parent-approval preference API and dedicated row behavior."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference, current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.routes import parent_approval_preference
from omnigent.server.session_collab import AGENT_SESSION_HEADER
from omnigent.server.user_preferences_store import (
    _PARENT_APPROVAL_PREFERENCE_KEY,
    SqlAlchemyUserPreferencesStore,
    UserPreferencesUserNotFoundError,
)
from omnigent.stores import ConversationStore
from tests.server.test_user_preferences import _preferences_app

PREFERENCE_URL = "/v1/me/parent-approval-preference"
ALICE = "alice@example.test"
BOB = "bob@example.test"


@pytest.mark.asyncio
async def test_preference_is_revisioned_and_survives_legacy_preferences_writes(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    withdrawals: list[str] = []

    async def withdraw(conversation_store: ConversationStore, owner: str, revision: str) -> None:
        assert conversation_store is app.state.conversation_store
        assert owner == ALICE
        async with asyncio.timeout(2):
            async with parent_approval_preference.preference_lock(owner):
                assert store.get_parent_approval_preference(owner)["enabled"] is False
        withdrawals.append(revision)

    monkeypatch.setattr(parent_approval_preference, "withdraw_parent_offers", withdraw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": ALICE},
    ) as client:
        response = await client.get(PREFERENCE_URL)
        assert response.status_code == 200
        initial = response.json()
        assert set(initial) == {
            "version",
            "enabled",
            "has_explicit_levels",
            "has_explicit_high_risk_categories",
            "high_risk_categories",
            "available_high_risk_categories",
            "levels",
            "offer_guidance",
            "decline_guidance",
            "default_offer_guidance",
            "default_decline_guidance",
            "guidance_max_chars",
            "revision",
            "eligible_classes",
            "constraint",
        }
        assert initial["version"] == 2
        assert initial["has_explicit_levels"] is False
        assert initial["has_explicit_high_risk_categories"] is False
        assert initial["high_risk_categories"] == [
            "destructive_ops",
            "external_actions",
            "secrets_credentials",
            "governance_controls",
        ]
        assert initial["available_high_risk_categories"] == [
            "destructive_ops",
            "external_actions",
            "secrets_credentials",
            "governance_controls",
        ]
        assert initial["enabled"] is False
        assert isinstance(initial["revision"], str) and initial["revision"]
        assert initial["eligible_classes"] == ["C1", "C2", "C3"]
        assert initial["constraint"] == "none"

        enable = {"enabled": True, "expected_revision": initial["revision"]}
        attempts = await asyncio.gather(
            client.patch(PREFERENCE_URL, json=enable), client.patch(PREFERENCE_URL, json=enable)
        )
        success, stale = sorted(attempts, key=lambda result: result.status_code)
        assert success.status_code == 200
        assert stale.status_code == 409
        enabled = success.json()
        assert enabled["enabled"] is True
        assert enabled["revision"] != initial["revision"]
        assert enabled["eligible_classes"] == initial["eligible_classes"]
        assert enabled["constraint"] == initial["constraint"]
        assert store.get(ALICE) is None

        envelope = {"version": 1, "settings": {"session_collab": {"enabled": False}}}
        imported = await client.put("/v1/me/preferences", json=envelope)
        assert imported.status_code == 200
        assert imported.json() == envelope
        patched = await client.patch(
            "/v1/me/preferences/session_collab", json={"value": {"parentApprovalEnabled": False}}
        )
        assert patched.status_code == 200
        removed = await client.patch("/v1/me/preferences/session_collab", json={"value": None})
        assert removed.status_code == 200
        # A legacy reset must preserve the explicit collaboration opt-out.
        assert removed.json() == envelope
        assert (await client.get(PREFERENCE_URL)).json() == enabled
        assert (await client.get(PREFERENCE_URL, headers={"x-test-user": BOB})).json() == initial

        disabled = await client.patch(
            PREFERENCE_URL, json={"enabled": False, "expected_revision": enabled["revision"]}
        )
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        disabled_revision = disabled.json()["revision"]
        assert disabled_revision not in {initial["revision"], enabled["revision"]}
        noop = await client.patch(
            PREFERENCE_URL, json={"enabled": False, "expected_revision": disabled_revision}
        )
        assert noop.status_code == 200
        assert noop.json() == disabled.json()
        assert withdrawals == [enabled["revision"]]
        assert (await client.patch(PREFERENCE_URL, json=enable)).status_code == 409

        reenabled = await client.patch(
            PREFERENCE_URL, json={"enabled": True, "expected_revision": disabled_revision}
        )
        assert reenabled.status_code == 200
        assert reenabled.json()["revision"] not in {enabled["revision"], disabled_revision}
        assert (await client.get(PREFERENCE_URL)).json() == reenabled.json()


@pytest.mark.asyncio
async def test_preference_reads_the_account_ceiling_without_rewriting_rules(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": ALICE},
    ) as client:
        pref = (await client.get(PREFERENCE_URL)).json()
        original = {
            "future": {"unrecognized": True},
            "policy": {
                "mode": "advanced",
                "classes": {"C1": {"degree": "blind"}, "C2": {"degree": "advise"}},
                "timeout_minutes": 90,
                "stop_turn": False,
            },
        }
        path = "/v1/me/preferences/approval_timeout"
        assert (await client.patch(path, json={"value": original})).status_code == 200
        on = await client.patch(
            PREFERENCE_URL, json={"enabled": True, "expected_revision": pref["revision"]}
        )
        assert on.json()["eligible_classes"] == ["C3"]
        assert on.json()["constraint"] == "restricted"
        assert (
            SqlAlchemyUserPreferencesStore(db_uri).get(ALICE)["settings"]["approval_timeout"]
            == original
        )
        original["policy"]["mother_first_for_children"] = False
        assert (await client.patch(path, json={"value": original})).status_code == 200
        limited = (await client.get(PREFERENCE_URL)).json()
        assert limited["enabled"] and limited["constraint"] == "routing_off"
        assert limited["eligible_classes"] == []
        assert (await client.patch(path, json={"value": "legacy"})).status_code == 200
        unknown = (await client.get(PREFERENCE_URL)).json()
        assert unknown["constraint"] == "unavailable"
        assert unknown["eligible_classes"] == []


@pytest.mark.asyncio
async def test_preference_rejects_non_account_callers_and_invalid_writes(
    db_uri: str, runtime_init: None, tmp_path: Path
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(PREFERENCE_URL)).status_code == 401
        headers = {"x-test-user": ALICE}
        initial = (await client.get(PREFERENCE_URL, headers=headers)).json()
        valid = {"enabled": True, "expected_revision": initial["revision"]}
        for untrusted in (
            {"authorization": "Bearer synthetic"},
            {ORCHESTRATION_SOURCE_HEADER: "synthetic"},
            {RUNNER_TUNNEL_TOKEN_HEADER: "synthetic"},
            {AGENT_SESSION_HEADER: "synthetic"},
        ):
            denied = await client.get(PREFERENCE_URL, headers={**headers, **untrusted})
            assert denied.status_code == 403
            denied = await client.patch(
                PREFERENCE_URL, headers={**headers, **untrusted}, json=valid
            )
            assert denied.status_code == 403
        for invalid in (
            {**valid, "enabled": "true"},
            {**valid, "enabled": 1},
            {**valid, "expected_revision": 0},
            {**valid, "expected_revision": ""},
            {**valid, "user_id": BOB},
            {"enabled": True},
        ):
            rejected = await client.patch(PREFERENCE_URL, headers=headers, json=invalid)
            assert rejected.status_code == 422
        rejected = await client.patch(
            PREFERENCE_URL, headers={**headers, "content-type": "application/json"}, content="{"
        )
        assert rejected.status_code == 422
        non_json = await client.patch(PREFERENCE_URL, headers=headers, data=valid)
        assert non_json.status_code == 415
        assert (await client.get(PREFERENCE_URL, headers=headers)).json() == initial


def test_dedicated_row_retains_unknown_fields_and_checks_workspace_and_account(
    db_uri: str,
) -> None:
    store = SqlAlchemyUserPreferencesStore(db_uri)
    key = (current_workspace_id(), ALICE, _PARENT_APPROVAL_PREFERENCE_KEY)
    unknown = {"future": {"option": [1, 2]}}
    with Session(get_or_create_engine(db_uri)) as session:
        session.add(
            SqlPreference(
                workspace_id=key[0],
                user_id=key[1],
                key=key[2],
                value=json.dumps({"enabled": False, "revision": "prior", **unknown}),
            )
        )
        session.commit()

    with pytest.raises(UserPreferencesUserNotFoundError):
        store.update_parent_approval_preference(
            ALICE, enabled=True, expected_revision="prior", create_if_missing=False
        )
    assert store.get_parent_approval_preference(ALICE) == {
        "version": 1,
        "enabled": False,
        "levels": None,
        "high_risk_categories": None,
        "revision": "prior",
        "authorization_revision": "prior",
        "offer_guidance": None,
        "decline_guidance": None,
    }
    updated = store.update_parent_approval_preference(
        ALICE, enabled=True, expected_revision="prior"
    )
    assert updated == store.get_parent_approval_preference(ALICE)
    assert updated["enabled"] is True
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlPreference, key)
        assert row is not None
        assert json.loads(row.value) == {
            "enabled": updated["enabled"],
            "revision": updated["revision"],
            **unknown,
        }
    with workspace_scope(101):
        assert store.get_parent_approval_preference(ALICE)["enabled"] is False


@pytest.mark.asyncio
async def test_v2_five_class_levels_confirm_expansion_narrow_withdraw_and_no_promotion(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    withdraw_calls: list[tuple[set[str] | None, set[str] | None]] = []

    async def withdraw(
        conversation_store: ConversationStore,
        owner: str,
        revision: str,
        *,
        classes=None,
        hidden_classes=None,
    ) -> None:
        assert conversation_store is app.state.conversation_store
        assert owner == ALICE
        withdraw_calls.append((set(classes) if classes else None, set(hidden_classes or ())))

    monkeypatch.setattr(parent_approval_preference, "withdraw_parent_offers", withdraw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": ALICE},
    ) as client:
        initial = (await client.get(PREFERENCE_URL)).json()
        assert initial["version"] == 2
        assert initial["has_explicit_levels"] is False
        assert initial["levels"] == {
            "C1": "approve",
            "C2": "advice",
            "C3": "advice",
            "C4": "hidden",
            "C5": "advice",
        }

        # Legacy v1 opt-in must never promote C4/C5 to approve.
        legacy_on = await client.patch(
            PREFERENCE_URL, json={"enabled": True, "expected_revision": initial["revision"]}
        )
        assert legacy_on.status_code == 200
        legacy_body = legacy_on.json()
        assert legacy_body["has_explicit_levels"] is False
        assert legacy_body["levels"]["C4"] == "hidden"
        assert legacy_body["levels"]["C5"] == "advice"

        # Expanding levels without confirm_expansion is rejected with 422.
        expanded_levels = {
            "C1": "approve",
            "C2": "approve",
            "C3": "approve",
            "C4": "approve",
            "C5": "approve",
        }
        refused = await client.patch(
            PREFERENCE_URL,
            json={"levels": expanded_levels, "expected_revision": legacy_body["revision"]},
        )
        assert refused.status_code == 422

        # Confirmed expansion succeeds and updates revision.
        confirmed = await client.patch(
            PREFERENCE_URL,
            json={
                "levels": expanded_levels,
                "expected_revision": legacy_body["revision"],
                "confirm_expansion": True,
            },
        )
        assert confirmed.status_code == 200
        saved = confirmed.json()
        assert saved["has_explicit_levels"] is True
        assert saved["levels"] == expanded_levels
        assert saved["eligible_classes"] == ["C1", "C2", "C3", "C4", "C5"]
        assert saved["constraint"] == "none"

        # Stale revision returns 409.
        stale = await client.patch(
            PREFERENCE_URL,
            json={
                "levels": {**expanded_levels, "C2": "advice"},
                "expected_revision": legacy_body["revision"],
            },
        )
        assert stale.status_code == 409

        # Pure reduction requires no confirm_expansion and withdraws only narrowed/hidden classes.
        reduced_levels = {
            "C1": "approve",
            "C2": "advice",
            "C3": "approve",
            "C4": "hidden",
            "C5": "hidden",
        }
        reduced = await client.patch(
            PREFERENCE_URL,
            json={"levels": reduced_levels, "expected_revision": saved["revision"]},
        )
        assert reduced.status_code == 200
        assert reduced.json()["levels"] == reduced_levels
        assert withdraw_calls == [({"C2", "C4", "C5"}, {"C4", "C5"})]

        # Reject mixing enabled and levels or incomplete class keys.
        assert (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "enabled": False,
                    "levels": reduced_levels,
                    "expected_revision": reduced.json()["revision"],
                },
            )
        ).status_code == 422
        assert (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "levels": {"C1": "approve"},
                    "expected_revision": reduced.json()["revision"],
                },
            )
        ).status_code == 422

        # Stored unknown fields survive v2 writes.
        persisted = store.get_parent_approval_preference(ALICE)
        assert persisted["version"] == 2
        assert persisted["levels"] == reduced_levels


@pytest.mark.asyncio
async def test_guidance_fields_validate_save_readback_clear_and_preserve_levels(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.parent_approval_preference import (
        format_guidance_instructions_block,
        format_guidance_instructions_inline,
    )

    app = _preferences_app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    withdrawals: list[object] = []

    async def record_withdraw(*args: object, **kwargs: object) -> None:
        withdrawals.append((args, kwargs))

    monkeypatch.setattr(parent_approval_preference, "withdraw_parent_offers", record_withdraw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": ALICE},
    ) as client:
        initial = (await client.get(PREFERENCE_URL)).json()
        assert initial["offer_guidance"] is None
        assert initial["decline_guidance"] is None
        assert isinstance(initial["default_offer_guidance"], str)
        assert isinstance(initial["default_decline_guidance"], str)
        assert initial["guidance_max_chars"] == 2000

        levels = {
            "C1": "approve",
            "C2": "approve",
            "C3": "advice",
            "C4": "hidden",
            "C5": "advice",
        }
        with_levels = (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "levels": levels,
                    "expected_revision": initial["revision"],
                    "confirm_expansion": True,
                },
            )
        ).json()

        # Guidance-only save requires no confirm_expansion and does not withdraw live offers.
        saved_guidance = await client.patch(
            PREFERENCE_URL,
            json={
                "offer_guidance": "  Approve safe checks proactively.\r\nReturn next steps.  ",
                "decline_guidance": "Follow the alternative path immediately.",
                "expected_revision": with_levels["revision"],
            },
        )
        assert saved_guidance.status_code == 200
        body = saved_guidance.json()
        assert body["levels"] == levels
        assert body["offer_guidance"] == "Approve safe checks proactively.\nReturn next steps."
        assert body["decline_guidance"] == "Follow the alternative path immediately."
        assert body["revision"] != with_levels["revision"]
        assert (
            store.get_parent_approval_preference(ALICE)["authorization_revision"]
            == with_levels["revision"]
        )
        assert withdrawals == []

        # Readback matches and a subsequent levels-only edit preserves saved guidance.
        assert (await client.get(PREFERENCE_URL)).json() == body
        updated_levels = {**levels, "C2": "advice"}
        after_levels = await client.patch(
            PREFERENCE_URL,
            json={"levels": updated_levels, "expected_revision": body["revision"]},
        )
        assert after_levels.status_code == 200
        assert (
            store.get_parent_approval_preference(ALICE)["authorization_revision"]
            == after_levels.json()["revision"]
        )
        assert after_levels.json()["offer_guidance"] == body["offer_guidance"]
        assert after_levels.json()["decline_guidance"] == body["decline_guidance"]

        # Stale guidance edit returns 409.
        stale = await client.patch(
            PREFERENCE_URL,
            json={"offer_guidance": "Stale", "expected_revision": body["revision"]},
        )
        assert stale.status_code == 409

        # Empty string means explicitly disabled; null resets to default.
        cleared = await client.patch(
            PREFERENCE_URL,
            json={"offer_guidance": "", "expected_revision": after_levels.json()["revision"]},
        )
        assert cleared.status_code == 200
        assert cleared.json()["offer_guidance"] == ""
        assert cleared.json()["decline_guidance"] == body["decline_guidance"]

        reset = await client.patch(
            PREFERENCE_URL,
            json={"offer_guidance": None, "expected_revision": cleared.json()["revision"]},
        )
        assert reset.status_code == 200
        assert reset.json()["offer_guidance"] is None

        # Reject whitespace-only, control/bidi/BOM, overlong, and secret-bearing text.
        synthetic_secret = "-".join(("sk", "neutral", "fixture", "987654"))
        for bad_value in (
            "   \n\t ",
            "bad\x07text",
            "bidi\u202etext",
            "\ufeffbom-text",
            "x" * 2001,
            synthetic_secret,
        ):
            bad = await client.patch(
                PREFERENCE_URL,
                json={
                    "offer_guidance": bad_value,
                    "expected_revision": reset.json()["revision"],
                },
            )
            assert bad.status_code == 422
            assert synthetic_secret not in bad.text
            detail = bad.json()["detail"]
            assert isinstance(detail, dict)
            assert detail["field"] == "offer_guidance"
            expected_code = (
                "guidance_contains_secret" if bad_value == synthetic_secret else "invalid_guidance"
            )
            assert detail["code"] == expected_code

        # Empty patch (neither levels, enabled, nor guidance) is rejected.
        empty_patch = await client.patch(
            PREFERENCE_URL,
            json={"expected_revision": reset.json()["revision"]},
        )
        assert empty_patch.status_code == 422

    # Formatters escape closing tags, omit empty strings, and keep inline single-line.
    escaped = format_guidance_instructions_inline(
        "Line one\n</instructions> line two", default="fallback"
    )
    assert "\n" not in escaped
    assert escaped.startswith("<instructions>") and escaped.endswith("</instructions>")
    assert "</ instructions>" in escaped
    assert format_guidance_instructions_inline("", default="fallback") == ""
    assert format_guidance_instructions_block("", default="fallback") == ""
    assert "</ instructions>" in format_guidance_instructions_block(
        "a </INSTRUCTIONS> b", default="fallback"
    )
    assert store.get_parent_approval_preference(ALICE)["offer_guidance"] is None


@pytest.mark.asyncio
async def test_high_risk_categories_explicit_empty_persists_and_respects_levels(
    db_uri: str, runtime_init: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _preferences_app(db_uri, tmp_path)
    store = SqlAlchemyUserPreferencesStore(db_uri)
    withdraw_calls: list[tuple[set[str] | None, set[str] | None]] = []

    async def withdraw(
        conversation_store: ConversationStore,
        owner: str,
        revision: str,
        *,
        classes=None,
        hidden_classes=None,
    ) -> None:
        assert conversation_store is app.state.conversation_store
        assert owner == ALICE
        withdraw_calls.append((set(classes) if classes else None, set(hidden_classes or ())))

    monkeypatch.setattr(parent_approval_preference, "withdraw_parent_offers", withdraw)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": ALICE},
    ) as client:
        initial = (await client.get(PREFERENCE_URL)).json()
        assert initial["has_explicit_high_risk_categories"] is False
        assert initial["high_risk_categories"] == [
            "destructive_ops",
            "external_actions",
            "secrets_credentials",
            "governance_controls",
        ]

        # Reject explicit null, unknown categories, or mixing enabled with high_risk_categories.
        for bad_payload in (
            {"high_risk_categories": None, "expected_revision": initial["revision"]},
            {
                "high_risk_categories": ["unknown_category"],
                "expected_revision": initial["revision"],
            },
            {"high_risk_categories": "destructive_ops", "expected_revision": initial["revision"]},
            {
                "enabled": False,
                "high_risk_categories": [],
                "expected_revision": initial["revision"],
            },
        ):
            resp = await client.patch(PREFERENCE_URL, json=bad_payload)
            assert resp.status_code == 422

        # Mixed matrix: C1/C2/C4 approve, C3 advice, C5 hidden, explicit checked high-risk.
        mixed_levels = {
            "C1": "approve",
            "C2": "approve",
            "C3": "advice",
            "C4": "approve",
            "C5": "hidden",
        }
        mixed_saved = (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "levels": mixed_levels,
                    "high_risk_categories": ["destructive_ops", "secrets_credentials"],
                    "expected_revision": initial["revision"],
                    "confirm_expansion": True,
                },
            )
        ).json()
        assert mixed_saved["has_explicit_high_risk_categories"] is True
        assert mixed_saved["high_risk_categories"] == ["destructive_ops", "secrets_credentials"]
        assert mixed_saved["eligible_classes"] == ["C1"]
        # A v1 row has no explicit category clamps. The first explicit save
        # withdraws C2 and C4 offers as well as hiding the C5 decision.
        first_withdrawal = ({"C2", "C4", "C5"}, {"C5"})
        assert withdraw_calls == [first_withdrawal]

        # Clearing to explicit [] requires confirm_expansion=True.
        unconfirmed = await client.patch(
            PREFERENCE_URL,
            json={"high_risk_categories": [], "expected_revision": mixed_saved["revision"]},
        )
        assert unconfirmed.status_code == 422

        cleared = await client.patch(
            PREFERENCE_URL,
            json={
                "high_risk_categories": [],
                "expected_revision": mixed_saved["revision"],
                "confirm_expansion": True,
            },
        )
        assert cleared.status_code == 200
        cleared_body = cleared.json()
        assert cleared_body["has_explicit_high_risk_categories"] is True
        assert cleared_body["high_risk_categories"] == []
        # Empty [] removes high-risk overrides only; C3 (advice) and C5 (hidden) stay human-only.
        assert cleared_body["eligible_classes"] == ["C1", "C2", "C4"]
        assert cleared_body["constraint"] == "restricted"

        # Reload and partial PATCHes (guidance-only & levels-only) preserve explicit [].
        assert (await client.get(PREFERENCE_URL)).json()["high_risk_categories"] == []
        after_guidance = (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "offer_guidance": "Review each card carefully.",
                    "expected_revision": cleared_body["revision"],
                },
            )
        ).json()
        assert after_guidance["has_explicit_high_risk_categories"] is True
        assert after_guidance["high_risk_categories"] == []

        all_approve = dict.fromkeys(("C1", "C2", "C3", "C4", "C5"), "approve")
        after_levels = (
            await client.patch(
                PREFERENCE_URL,
                json={
                    "levels": all_approve,
                    "expected_revision": after_guidance["revision"],
                    "confirm_expansion": True,
                },
            )
        ).json()
        assert after_levels["has_explicit_high_risk_categories"] is True
        assert after_levels["high_risk_categories"] == []
        assert after_levels["eligible_classes"] == ["C1", "C2", "C3", "C4", "C5"]
        assert after_levels["constraint"] == "none"

        # Re-checking categories needs no confirmation and withdraws pending offers
        # for those classes.
        tightened = await client.patch(
            PREFERENCE_URL,
            json={
                "high_risk_categories": ["destructive_ops", "governance_controls"],
                "expected_revision": after_levels["revision"],
            },
        )
        assert tightened.status_code == 200
        assert tightened.json()["eligible_classes"] == ["C1", "C3", "C4"]
        assert withdraw_calls == [first_withdrawal, ({"C2", "C5"}, set())]

        # Stored row keeps explicit [] distinct from unset None.
        stored_row = store.get_parent_approval_preference(ALICE)
        assert stored_row["high_risk_categories"] == ["destructive_ops", "governance_controls"]
        cleared_again = await client.patch(
            PREFERENCE_URL,
            json={
                "high_risk_categories": [],
                "expected_revision": tightened.json()["revision"],
                "confirm_expansion": True,
            },
        )
        assert cleared_again.status_code == 200
        assert store.get_parent_approval_preference(ALICE)["high_risk_categories"] == []


def test_resolved_high_risk_categories_legacy_compatibility() -> None:
    from omnigent.server.parent_approval_preference import resolved_high_risk_categories

    assert resolved_high_risk_categories({"version": 1, "levels": None}) == [
        "destructive_ops",
        "external_actions",
        "secrets_credentials",
        "governance_controls",
    ]
    assert resolved_high_risk_categories({"version": 2, "levels": {"C1": "approve"}}) == []
    assert (
        resolved_high_risk_categories(
            {"version": 2, "levels": {"C1": "approve"}, "high_risk_categories": []}
        )
        == []
    )
    assert resolved_high_risk_categories(
        {"version": 1, "levels": None, "high_risk_categories": ["external_actions"]}
    ) == ["external_actions"]
