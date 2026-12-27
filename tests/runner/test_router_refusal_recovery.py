"""Tests for PoolAdmissionObservation null reason and router refusal recovery text."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from omnigent.runner.launch_failure import (
    classify_native_turn_error,
    describe_failure_code,
    turn_error_display_message,
)
from omnigent.usage.contract import PoolAdmissionObservation, PoolAdmissionReport


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat().replace("+00:00", "Z")


def test_pool_admission_observation_allows_null_and_legacy_reason() -> None:
    now = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    report = PoolAdmissionReport.model_validate(
        {
            "schemaVersion": 1,
            "observations": [
                {
                    "host": "host-a",
                    "pool": "gemini",
                    "admission": "ready",
                    "reason": None,
                    "observedAt": now.isoformat(),
                    "validUntil": (now + timedelta(minutes=15)).isoformat(),
                    "retryAt": None,
                },
                {
                    "host": "host-a",
                    "pool": "claude-gpt",
                    "admission": "ready",
                    "reason": "agrouter-exhausted",
                    "observedAt": now.isoformat(),
                    "validUntil": (now + timedelta(minutes=15)).isoformat(),
                    "retryAt": None,
                },
                {
                    "host": "host-b",
                    "pool": "claude-gpt",
                    "admission": "unavailable",
                    "reason": "agrouter-exhausted",
                    "observedAt": now.isoformat(),
                    "validUntil": (now + timedelta(minutes=15)).isoformat(),
                    "retryAt": (now + timedelta(days=3)).isoformat(),
                },
            ],
        }
    )
    assert isinstance(report.observations[0], PoolAdmissionObservation)
    assert report.observations[0].reason is None
    assert report.observations[1].reason == "agrouter-exhausted"
    assert report.observations[2].admission == "unavailable"


def test_pool_admission_observation_allows_omitted_reason() -> None:
    now = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    obs = PoolAdmissionObservation.model_validate(
        {
            "host": "host-a",
            "pool": "gemini",
            "admission": "ready",
            "observedAt": now.isoformat(),
            "validUntil": (now + timedelta(minutes=15)).isoformat(),
            "retryAt": None,
        }
    )
    assert obs.reason is None


def test_pool_admission_observation_accepts_generic_pool_keys_and_bounded_reasons() -> None:
    from pydantic import ValidationError

    now = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    for pool_key, reason in (
        ("kimi-code", "rate_limit"),
        ("codex-router-tmb", "agrouter-exhausted"),
        ("claude:claude-sonnet", "upstream_429"),
    ):
        obs = PoolAdmissionObservation.model_validate(
            {
                "host": "host-a",
                "pool": pool_key,
                "admission": "unavailable",
                "reason": reason,
                "observedAt": now.isoformat(),
                "validUntil": (now + timedelta(minutes=10)).isoformat(),
                "retryAt": None,
            }
        )
        assert obs.pool == pool_key
        assert obs.reason == reason

    with pytest.raises(ValidationError):
        PoolAdmissionObservation.model_validate(
            {
                "host": "host-a",
                "pool": "bad pool!",
                "admission": "ready",
                "observedAt": now.isoformat(),
                "validUntil": (now + timedelta(minutes=10)).isoformat(),
                "retryAt": None,
            }
        )
    with pytest.raises(ValidationError):
        PoolAdmissionObservation.model_validate(
            {
                "host": "host-a",
                "pool": "kimi-code",
                "admission": "unavailable",
                "reason": "bad reason!",
                "observedAt": now.isoformat(),
                "validUntil": (now + timedelta(minutes=10)).isoformat(),
                "retryAt": None,
            }
        )


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error", "executor_error"])
def test_kit_agrouter_refusal_message_classifies_and_formats_recovery(code: str) -> None:
    clears_epoch = 1797392803.0  # 2026-12-16T03:46:43Z
    clears_iso = _iso(clears_epoch)
    expected_local = (
        datetime.fromtimestamp(clears_epoch, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )
    msg = (
        "agrouter: ag/claude-gpt (model claude-opus-4-6): 7d quota used up for routing "
        "(acc-a, acc-b). Earliest expected recovery: acc-a at 2026-12-16 11:46 +08 "
        f"({clears_iso} UTC) (subject to fresh quota observations). "
        "See collab router status --engine ag"
    )
    classified = classify_native_turn_error(code, msg)
    assert classified == "router_quota_exhausted"
    rendered = turn_error_display_message(classified, msg)
    assert "claude-gpt" in rendered
    assert "quota is used up" in rendered.lower()
    assert expected_local in rendered
    assert "acc-a" in rendered
    assert "forbid:" not in rendered
    assert "collab" not in rendered.lower()


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error", "executor_error"])
def test_kit_cxrouter_json_refusal_classifies_and_formats_recovery(code: str) -> None:
    clears_epoch = 1797392803.0
    clears_iso = _iso(clears_epoch)
    expected_local = (
        datetime.fromtimestamp(clears_epoch, tz=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
    )
    payload = {
        "error": {
            "code": "quota_exhausted",
            "message": (
                f"[codex-relay-refused:nothing_admits clears_at={clears_iso}] quota exhausted"
            ),
            "relay_code": "nothing_admits",
            "clears_at": int(clears_epoch),
            "refusal": {
                "engine": "codex",
                "pool": "claude-gpt",
                "model": "gpt-5.4",
                "reason": "quota_exhausted",
                "quota_windows": ["7d"],
                "clears_at": clears_iso,
                "clears_at_local": "2026-12-16 11:46",
                "earliest_candidate": "acc-alpha",
                "blockers": [
                    {
                        "candidate": "acc-alpha",
                        "reason": "quota_exhausted",
                        "quota_windows": ["7d"],
                        "clears_at": clears_iso,
                        "clears_at_local": "2026-12-16 11:46",
                    }
                ],
                "message": "claude-gpt: 7d quota used up for routing",
            },
        }
    }
    raw = f"unexpected status 403 Forbidden: {json.dumps(payload)}"
    classified = classify_native_turn_error(code, raw)
    assert classified == "router_quota_exhausted"
    rendered = turn_error_display_message(classified, raw)
    assert "claude-gpt" in rendered
    assert "quota is used up" in rendered.lower()
    assert expected_local in rendered
    assert "acc-alpha" in rendered
    assert "[codex-relay-refused:" not in rendered


@pytest.mark.parametrize(
    "raw",
    [
        "agrouter: no AG account ready (acc-a:forbid:7d acc-b:forbid:7d)",
        "agrouter: no AG account ready (account=none)",
    ],
)
def test_legacy_agrouter_forbid_text_surfaces_plain_quota_message(raw: str) -> None:
    classified = classify_native_turn_error("executor_error", raw)
    assert classified == "router_quota_exhausted"
    rendered = turn_error_display_message(classified, raw)
    assert "quota is used up" in rendered.lower()
    assert "forbid:7d" not in rendered
    assert "no AG account ready" not in rendered


def test_describe_failure_code_includes_router_quota_exhausted() -> None:
    desc = describe_failure_code("router_quota_exhausted")
    assert desc is not None
    assert "quota" in desc.lower()


def test_router_refusal_guards_overflow_and_busy() -> None:
    from omnigent.router_refusal import parse_router_refusal
    from omnigent.runner.app import _response_failed_payload
    from omnigent.runner.tool_dispatch import _sanitize_last_task_error
    from omnigent.server.routes._sessions.helpers import (
        _LAST_TASK_ERROR_CODE_LABEL_KEY,
        _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
        _last_task_error_from_labels,
    )

    overflow_payload = {
        "error": {
            "code": "quota_exhausted",
            "clears_at": "1e100",
            "refusal": {"pool": "claude-gpt", "quota_windows": ["7d"], "clears_at": "1e100"},
        }
    }
    rendered_overflow = turn_error_display_message(
        "router_quota_exhausted", json.dumps(overflow_payload)
    )
    assert "recovery time unavailable" in rendered_overflow.lower()

    unsorted = {
        "error": {
            "code": "quota_exhausted",
            "refusal": {
                "pool": "claude-gpt",
                "quota_windows": ["7d"],
                "blockers": [
                    {"candidate": "later-acc", "clears_at": _iso(1797479203.0)},
                    {"candidate": "earlier-acc", "clears_at": _iso(1797392803.0)},
                ],
            },
        }
    }
    parsed_unsorted = parse_router_refusal(json.dumps(unsorted))
    assert parsed_unsorted is not None
    assert parsed_unsorted.clears_at == pytest.approx(1797392803.0)
    assert parsed_unsorted.earliest_candidate == "earlier-acc"

    busy_non_quota = {
        "error": {
            "code": "busy",
            "message": "pool busy",
            "refusal": {
                "pool": "claude-gpt",
                "reason": "busy",
                "clears_at": _iso(1797392803.0),
                "earliest_candidate": "acc-busy",
                "blockers": [{"candidate": "acc-busy", "reason": "busy"}],
            },
        }
    }
    parsed_busy = parse_router_refusal(json.dumps(busy_non_quota))
    assert parsed_busy is not None
    assert parsed_busy.is_busy
    assert not parsed_busy.is_quota
    assert classify_native_turn_error("codex_turn_error", json.dumps(busy_non_quota)) == (
        "router_upstream_busy"
    )
    busy_display = turn_error_display_message("router_upstream_busy", json.dumps(busy_non_quota))
    assert busy_display.startswith("Upstream claude-gpt busy; retry at ")
    assert "acc-busy" in busy_display
    assert "quota" not in busy_display.lower()

    raw_forbid = "agrouter: no AG account ready (acc-1:forbid:7d)"
    failed_payload = _response_failed_payload({"code": "executor_error", "message": raw_forbid})
    err_obj = failed_payload["error"]
    assert isinstance(err_obj, dict)
    assert err_obj["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in err_obj["message"]

    projected = _last_task_error_from_labels(
        {
            _LAST_TASK_ERROR_CODE_LABEL_KEY: "executor_error",
            _LAST_TASK_ERROR_MESSAGE_LABEL_KEY: raw_forbid,
        }
    )
    assert projected is not None
    assert projected["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in projected["message"]

    sanitized_snap = _sanitize_last_task_error({"code": "executor_error", "message": raw_forbid})
    assert isinstance(sanitized_snap, dict)
    assert sanitized_snap["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in sanitized_snap["message"]


def test_round2_guards_extreme_timestamps_busy_refusals_and_raw_cause_leaks() -> None:
    from omnigent.router_refusal import parse_router_refusal
    from omnigent.runner.app import _response_failed_payload
    from omnigent.runner.tool_dispatch import _sanitize_last_task_error
    from omnigent.server.routes._sessions.helpers import (
        _LAST_TASK_ERROR_CAUSE_LABEL_KEY,
        _LAST_TASK_ERROR_CODE_LABEL_KEY,
        _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
        _last_task_error_from_labels,
    )

    # 401-digit integer, 9999-12-31T23:59:59-01:00, and huge retry_after must not raise.
    huge_int_json = (
        '{"error":{"code":"quota_exhausted","clears_at":'
        + ("9" * 401)
        + ',"refusal":{"pool":"p0","quota_windows":["7d"]}}}'
    )
    parsed_huge = parse_router_refusal(huge_int_json)
    assert parsed_huge is not None and parsed_huge.clears_at is None
    parsed_max = parse_router_refusal(
        '{"error":{"code":"quota_exhausted","clears_at":"9999-12-31T23:59:59-01:00","refusal":{"pool":"p0","quota_windows":["7d"]}}}'
    )
    assert parsed_max is not None and parsed_max.clears_at is None
    inf_marker = parse_router_refusal(
        "[codex-relay-refused:quota_exhausted retry_after=1e309] quota used up", now=1700000000.0
    )
    assert inf_marker is not None and inf_marker.clears_at is None

    # Busy refusals with "agrouter: upstream busy" or relay marker classify as busy, not quota.
    busy_ag = json.dumps(
        {
            "error": {
                "code": "busy",
                "message": "agrouter: upstream busy",
                "refusal": {"pool": "p0", "reason": "busy", "clears_at": _iso(1797392803.0)},
            }
        }
    )
    parsed_busy_ag = parse_router_refusal(busy_ag)
    assert parsed_busy_ag is not None
    assert parsed_busy_ag.is_busy
    assert not parsed_busy_ag.is_quota
    assert parsed_busy_ag.error_code == "router_upstream_busy"
    parsed_busy_marker = parse_router_refusal(
        "[codex-relay-refused:busy clears_at=2026-12-16T03:46:43Z]"
    )
    assert parsed_busy_marker is not None
    assert parsed_busy_marker.is_busy
    assert not parsed_busy_marker.is_quota
    assert parsed_busy_marker.clears_at == pytest.approx(1797392803.0)

    # Generic message with raw cause holding forbid:7d must classify and sanitize cause too.
    raw_forbid = "agrouter: no AG account ready (acc-1:forbid:7d)"
    failed_payload = _response_failed_payload(
        {"code": "executor_error", "message": "Turn failed", "cause": raw_forbid}
    )
    failed_err = failed_payload["error"]
    assert isinstance(failed_err, dict)
    assert failed_err["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in str(failed_err.get("cause", ""))

    projected = _last_task_error_from_labels(
        {
            _LAST_TASK_ERROR_CODE_LABEL_KEY: "executor_error",
            _LAST_TASK_ERROR_MESSAGE_LABEL_KEY: "Turn failed",
            _LAST_TASK_ERROR_CAUSE_LABEL_KEY: raw_forbid,
        }
    )
    assert projected is not None
    assert projected["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in projected["cause"]

    sanitized_snap = _sanitize_last_task_error(
        {"code": "executor_error", "message": "Turn failed", "cause": raw_forbid}
    )
    assert isinstance(sanitized_snap, dict)
    assert sanitized_snap["code"] == "router_quota_exhausted"
    assert "forbid:7d" not in str(sanitized_snap.get("cause", ""))

    # Top-level clears_at differing from earliest blocker must not pair wrong account.
    mismatched = json.dumps(
        {
            "error": {
                "code": "quota_exhausted",
                "refusal": {
                    "pool": "claude-gpt",
                    "quota_windows": ["7d"],
                    "clears_at": _iso(1797300000.0),
                    "blockers": [{"candidate": "acc-later", "clears_at": _iso(1797392803.0)}],
                },
            }
        }
    )
    parsed_mismatch = parse_router_refusal(mismatched)
    assert parsed_mismatch is not None
    assert parsed_mismatch.clears_at == pytest.approx(1797300000.0)
    assert parsed_mismatch.earliest_candidate is None


def test_router_refusal_families_split_quota_busy_and_kit_labels() -> None:
    from omnigent.router_refusal import (
        KIT_REFUSAL_REASON_LABELS,
        ROUTER_QUOTA_EXHAUSTED_CODE,
        ROUTER_REFUSED_CODE,
        ROUTER_UPSTREAM_BUSY_CODE,
        format_router_refusal_message,
        parse_router_refusal,
    )
    from omnigent.runner.launch_failure import capacity_refusal, diagnose_router_refusal

    ts_utc = "2026-12-18T06:09:34Z"
    ts_epoch = 1797574174.0

    # 1. Quota family keeps quota_exhausted classification and quota wording across all 4 reasons.
    for reason in ("quota_exhausted", "quota_cooldown", "quota_recheck", "quota_stop"):
        label = KIT_REFUSAL_REASON_LABELS[reason]
        line = (
            f"[codex-relay-refused:{reason} clears_at={ts_utc} retry_after=90] "
            f"cxrouter: cx/codex: {label}. Earliest expected recovery: route-a at 14:09 ({ts_utc})"
        )
        parsed = parse_router_refusal(line)
        assert parsed is not None
        assert parsed.is_quota
        assert parsed.auto_resumable
        assert parsed.error_code == ROUTER_QUOTA_EXHAUSTED_CODE
        rendered = turn_error_display_message("codex_turn_error", line)
        assert rendered.startswith("Pool codex quota is used up; recovers ")
        assert "route-a" in rendered

    # 2. Real BusyRefused shape (inference_hook_denied + busy + health + trailing url).
    busy_refusal_text = (
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": "busy",
                    "clears_at": ts_utc,
                    "message": (
                        f"[codex-relay-refused:busy clears_at={ts_utc} retry_after=90] "
                        "cxrouter: cx/codex: upstream unhealthy or busy (route-a). "
                        f"Earliest expected recovery: route-a at 14:09 ({ts_utc})"
                    ),
                    "refusal": {
                        "engine": "cx",
                        "pool": "codex",
                        "reason": "health",
                        "clears_at": ts_utc,
                        "earliest_candidate": "route-a",
                    },
                }
            }
        )
        + ", url: https://api.example.test/v1/responses"
    )
    busy_info = parse_router_refusal(busy_refusal_text)
    assert busy_info is not None
    assert busy_info.reason == "health"
    assert busy_info.is_busy
    assert not busy_info.is_quota
    assert busy_info.auto_resumable
    assert busy_info.error_code == ROUTER_UPSTREAM_BUSY_CODE
    assert busy_info.clears_at == pytest.approx(ts_epoch)
    assert classify_native_turn_error("codex_turn_error", busy_refusal_text) == (
        ROUTER_UPSTREAM_BUSY_CODE
    )
    assert capacity_refusal(busy_refusal_text) is True
    busy_rendered = turn_error_display_message("codex_turn_error", busy_refusal_text)
    assert busy_rendered.startswith("Upstream codex busy; retry at ")
    assert f"({ts_utc}, route-a)." in busy_rendered
    assert "quota" not in busy_rendered.lower()
    busy_diag = diagnose_router_refusal(busy_refusal_text)
    assert busy_diag is not None
    assert busy_diag.title == "Upstream codex busy"
    assert busy_diag.cause == busy_rendered

    # 3. Cooldown non-quota reason renders its kit label cleanly and uses router_upstream_busy.
    cooldown_json = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "relay_code": "cooldown",
                "refusal": {
                    "engine": "cx",
                    "pool": "codex",
                    "reason": "cooldown",
                    "clears_at": ts_utc,
                    "earliest_candidate": "route-b",
                },
            }
        }
    )
    cooldown_info = parse_router_refusal(cooldown_json)
    assert cooldown_info is not None
    assert not cooldown_info.is_quota
    assert cooldown_info.auto_resumable
    assert cooldown_info.error_code == ROUTER_UPSTREAM_BUSY_CODE
    cooldown_rendered = format_router_refusal_message(cooldown_json)
    assert cooldown_rendered is not None
    assert cooldown_rendered.startswith("Pool codex: temporarily on cooldown; retry at ")
    assert "quota" not in cooldown_rendered.lower()

    # 4. Auth, login, route_missing, version render exact labels and do not retry.
    for reason in ("auth", "login", "route_missing", "version"):
        label = KIT_REFUSAL_REASON_LABELS[reason]
        payload = json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": reason,
                    "message": (
                        f"[codex-relay-refused:{reason} clears_at={ts_utc}] "
                        f"cxrouter: cx/codex: {label}."
                    ),
                    "refusal": {
                        "engine": "cx",
                        "pool": "codex",
                        "reason": reason,
                        "clears_at": ts_utc,
                    },
                }
            }
        )
        info = parse_router_refusal(payload)
        assert info is not None
        assert not info.is_quota
        assert not info.auto_resumable
        assert info.error_code == ROUTER_REFUSED_CODE
        assert classify_native_turn_error("codex_turn_error", payload) == ROUTER_REFUSED_CODE
        assert capacity_refusal(payload) is False
        rendered = turn_error_display_message("codex_turn_error", payload)
        assert f"Pool codex: {label}" in rendered
        assert "quota" not in rendered.lower()
        diag = diagnose_router_refusal(payload)
        assert diag is not None and label in diag.title and "quota" not in diag.title.lower()

    # 5. AG third-party quota variants classify as quota exhausted with reset and pool.
    now = 1_800_000_000.0
    for sample, expected_delta in (
        ("⚠ Third-party quota reached. Please try again later. Resets in 2h15m", 8100),
        (
            "[antigravity: Error: RESOURCE_EXHAUSTED (code 429): "
            "Third-party quota reached. Resets in 1d3h]",
            97200,
        ),
        ("ACP error: ⚠ Third-party quota exceeded; resets in 45m", 2700),
    ):
        ag_info = parse_router_refusal(sample, now=now)
        assert ag_info is not None
        assert ag_info.source == "ag_third_party_quota"
        assert ag_info.is_quota
        assert ag_info.error_code == ROUTER_QUOTA_EXHAUSTED_CODE
        assert ag_info.clears_at == pytest.approx(now + expected_delta)
        assert classify_native_turn_error("native_turn_error", sample) == (
            ROUTER_QUOTA_EXHAUSTED_CODE
        )
        assert capacity_refusal(sample) is False
        ag_msg = format_router_refusal_message(sample, now=now, pool="ag:acc-alpha")
        assert ag_msg is not None
        assert ag_msg.startswith("Pool ag:acc-alpha quota is used up; recovers ")
        ag_diag = diagnose_router_refusal(sample, pool="ag:acc-alpha", now=now)
        assert ag_diag is not None
        assert ag_diag.title == "Pool ag:acc-alpha quota is used up"
        assert ag_diag.cause == ag_msg

    assert "busy" in describe_failure_code(ROUTER_UPSTREAM_BUSY_CODE).lower()
    assert "refused" in describe_failure_code(ROUTER_REFUSED_CODE).lower()


@pytest.mark.parametrize(
    ("title", "expected_title"),
    [
        (
            "Pool pool-a refused: CLI capability check failed",
            "Pool pool-b refused: CLI capability check failed",
        ),
        ("Session transport failed", "Session transport failed"),
    ],
)
def test_orchestration_refreshes_generated_router_title(title: str, expected_title: str) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.orchestration import _enrich_router_error_with_pool
    from omnigent.server.schemas import ErrorDetail
    from omnigent.server.session_choice_runtime import CHOICE_LABEL

    conv = SimpleNamespace(labels={CHOICE_LABEL: json.dumps({"pool": "pool-a"})})
    previous = "Pool pool-a: CLI capability check failed."
    error = ErrorDetail(code="router_refused", message=previous, title=title, cause=previous)
    enriched, changed = _enrich_router_error_with_pool(
        error,
        conv,
        raw_detail="agrouter: ag/pool-b: CLI capability check failed (account-a).",
    )
    assert changed
    assert enriched.code == "router_refused"
    assert enriched.title == expected_title
    assert enriched.message == enriched.cause == "Pool pool-b: CLI capability check failed."


async def test_session_choice_runtime_and_orchestration_enrichment(db_uri: str) -> None:
    import time
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from omnigent.router_refusal import ROUTER_QUOTA_EXHAUSTED_CODE
    from omnigent.server.routes._sessions.orchestration import _enrich_router_error_with_pool
    from omnigent.server.schemas import ErrorDetail
    from omnigent.server.session_choice import state_for
    from omnigent.server.session_choice_runtime import record_quota_exhaustion
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    class _LockRegistry:
        @asynccontextmanager
        async def hold(self, _key: str):
            yield

    store = SqlAlchemyConversationStore(db_uri)
    ag_conv = store.create_conversation(
        title="AG turn", host_id="b" * 32, workspace="/opt/work/project"
    )
    store.set_labels(ag_conv.id, {"omnigent.session_choice": json.dumps({"pool": "ag:acc-alpha"})})
    ag_conv = store.get_conversation(ag_conv.id)
    assert ag_conv is not None

    enriched, changed = _enrich_router_error_with_pool(
        ErrorDetail(
            code=ROUTER_QUOTA_EXHAUSTED_CODE,
            message="Pool quota is used up; recovers 2026-12-18 14:09 (2026-12-18T06:09:34Z).",
        ),
        ag_conv,
        raw_detail="⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
    )
    assert changed is True
    assert enriched.code == ROUTER_QUOTA_EXHAUSTED_CODE
    assert enriched.message.startswith("Pool ag:acc-alpha quota is used up; recovers ")
    assert enriched.title == "Pool ag:acc-alpha quota is used up"
    assert enriched.cause == enriched.message

    app = SimpleNamespace(
        state=SimpleNamespace(conversation_store=store, child_cap_locks=_LockRegistry())
    )
    state = state_for(app)
    before = time.time()
    await record_quota_exhaustion(
        app,
        ag_conv,
        "⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
        actor=None,
        from_runner=True,
        response_id="resp-ag-1",
    )
    recorded_ag_holds = state.route_holds.active_for("local", time.time())
    assert len(recorded_ag_holds) == 1
    assert recorded_ag_holds[0].state == "limited"
    assert recorded_ag_holds[0].code == "provider_quota_reached"
    assert recorded_ag_holds[0].until is not None
    assert before + 8095 <= recorded_ag_holds[0].until <= time.time() + 8105

    ag_hostless = store.create_conversation(title="AG hostless", workspace="/opt/work/project")
    store.set_labels(
        ag_hostless.id, {"omnigent.session_choice": json.dumps({"pool": "ag:acc-beta"})}
    )
    ag_hostless = store.get_conversation(ag_hostless.id)
    assert ag_hostless is not None
    await record_quota_exhaustion(
        app,
        ag_hostless,
        "⚠ Third-party quota reached. Please try again later. Resets in 2h15m",
        actor=None,
        from_runner=True,
        response_id="resp-ag-hostless-1",
    )
    recorded_ag_until = state.non_router_exhausted.get(("local", "ag:acc-beta"))
    assert recorded_ag_until is not None
    assert before + 8095 <= recorded_ag_until <= time.time() + 8105

    cx_conv = store.create_conversation(
        title="CX turn", host_id="b" * 32, workspace="/opt/work/project"
    )
    store.set_labels(cx_conv.id, {"omnigent.session_choice": json.dumps({"pool": "codex"})})
    cx_conv = store.get_conversation(cx_conv.id)
    assert cx_conv is not None

    future_ts = _iso(time.time() + 180)
    await record_quota_exhaustion(
        app,
        cx_conv,
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": "auth",
                    "refusal": {
                        "engine": "cx",
                        "pool": "codex",
                        "reason": "auth",
                        "clears_at": future_ts,
                    },
                }
            }
        ),
        actor=None,
        from_runner=True,
        response_id="resp-auth-1",
    )
    assert ("local", "b" * 32, "codex", "exhausted") not in state.router_refusals
    assert ("local", "b" * 32, "codex", "cooldown") not in state.router_refusals
    assert len(state.route_holds.active_for("local", time.time())) == 1

    await record_quota_exhaustion(
        app,
        cx_conv,
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": "busy",
                    "refusal": {
                        "engine": "cx",
                        "pool": "codex",
                        "reason": "health",
                        "clears_at": future_ts,
                    },
                }
            }
        ),
        actor=None,
        from_runner=True,
        response_id="resp-busy-1",
    )
    assert ("local", "b" * 32, "codex", "exhausted") not in state.router_refusals
    assert ("local", "b" * 32, "codex", "cooldown") in state.router_refusals

    # Marker-only busy refusal without a pool must not fall through to RouteHold or drain closure.
    holds_before = len(state.route_holds.active_for("local", time.time()))
    await record_quota_exhaustion(
        app,
        cx_conv,
        f"[codex-relay-refused:busy clears_at={future_ts}]",
        actor=None,
        from_runner=True,
        response_id="resp-busy-marker-only",
    )
    assert len(state.route_holds.active_for("local", time.time())) == holds_before


def test_mixed_blockers_and_quoted_prose_tampering_guards() -> None:
    from omnigent.router_refusal import (
        ROUTER_QUOTA_EXHAUSTED_CODE,
        ROUTER_REFUSED_CODE,
        ROUTER_UPSTREAM_BUSY_CODE,
        format_router_refusal_info,
        format_router_refusal_message,
        parse_router_refusal,
    )

    future_iso = "2026-12-18T06:09:34Z"
    for combo_reason, blockers in (
        (
            "mixed",
            [
                {"candidate": "acc-a", "reason": "auth"},
                {"candidate": "acc-b", "reason": "health"},
            ],
        ),
        (
            "mixed",
            [
                {"candidate": "acc-a", "reason": "version"},
                {"candidate": "acc-b", "reason": "health"},
            ],
        ),
    ):
        payload = json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "relay_code": "busy",
                    "refusal": {
                        "engine": "cx",
                        "pool": "codex",
                        "reason": combo_reason,
                        "clears_at": future_iso,
                        "blockers": blockers,
                    },
                }
            }
        )
        info = parse_router_refusal(payload)
        assert info is not None
        assert not info.is_quota
        assert not info.is_busy
        assert not info.auto_resumable
        assert info.error_code == ROUTER_REFUSED_CODE
        rendered = format_router_refusal_message(payload)
        assert rendered is not None and "quota" not in rendered.lower()

    login_quota_mix = json.dumps(
        {
            "error": {
                "code": "inference_hook_denied",
                "refusal": {
                    "engine": "cx",
                    "pool": "codex",
                    "reason": "mixed",
                    "clears_at": future_iso,
                    "blockers": [
                        {"candidate": "acc-a", "reason": "quota_exhausted"},
                        {"candidate": "acc-b", "reason": "login"},
                    ],
                },
            }
        }
    )
    mix_info = parse_router_refusal(login_quota_mix)
    assert mix_info is not None
    assert not mix_info.is_quota
    assert not mix_info.auto_resumable
    assert mix_info.error_code == ROUTER_REFUSED_CODE
    mix_rendered = format_router_refusal_message(login_quota_mix)
    assert mix_rendered is not None
    assert "login required" in mix_rendered
    assert "quota" not in mix_rendered.lower()
    # Re-parsing the formatted mixed output must be idempotent.
    reparsed = parse_router_refusal(mix_rendered)
    assert reparsed is not None and reparsed.reason == "login" and not reparsed.is_quota

    # Quoted prose carrying markers or JSON payloads must not parse as router refusals.
    assert (
        parse_router_refusal(
            f"The assistant wrote: [codex-relay-refused:busy clears_at={future_iso}]"
        )
        is None
    )
    assert (
        parse_router_refusal(
            'User quoted: {"error": {"refusal": {"pool": "codex", "reason": "quota_exhausted"}}}'
        )
        is None
    )
    assert (
        parse_router_refusal("The docs explain: cxrouter: cx/codex: upstream unhealthy or busy.")
        is None
    )
    assert (
        parse_router_refusal(
            f"Docs follow:\ncxrouter: cx/codex: quota used up for routing. "
            f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
        )
        is None
    )
    assert (
        parse_router_refusal(
            f"An example; cxrouter: cx/codex: quota used up for routing. "
            f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
        )
        is None
    )

    # Genuine ACP stderr envelopes (direct or pipe-delimited with harness log suffix) parse.
    ag_acp_direct = parse_router_refusal(
        f"Antigravity ACP stderr: agrouter: ag/acc-alpha: quota used up for routing. "
        f"Earliest expected recovery: acc-alpha at 14:09 ({future_iso})"
    )
    assert (
        ag_acp_direct is not None
        and ag_acp_direct.error_code == ROUTER_QUOTA_EXHAUSTED_CODE
        and ag_acp_direct.pool == "acc-alpha"
        and ag_acp_direct.earliest_candidate == "acc-alpha"
    )
    ag_acp_piped = parse_router_refusal(
        f"ACP startup failed; AG ACP stderr: Initializing | "
        f"agrouter: ag/acc-alpha: quota used up for routing. "
        f"Earliest expected recovery: acc-alpha at 14:09 ({future_iso}) (harness log: /tmp/ag.log)"
    )
    assert (
        ag_acp_piped is not None
        and ag_acp_piped.error_code == ROUTER_QUOTA_EXHAUSTED_CODE
        and ag_acp_piped.pool == "acc-alpha"
        and ag_acp_piped.clears_at is not None
    )

    # Message-only JSON (without error.refusal) derives true blockers/reasons from anchored lines.
    msg_only_auth_busy = parse_router_refusal(
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "message": (
                        f"[codex-relay-refused:busy clears_at={future_iso}] "
                        "cxrouter: cx/codex: authentication failed, upstream unhealthy or busy. "
                        f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                    ),
                }
            }
        )
    )
    assert msg_only_auth_busy is not None
    assert msg_only_auth_busy.error_code == ROUTER_REFUSED_CODE
    assert not msg_only_auth_busy.auto_resumable

    msg_only_login_quota = parse_router_refusal(
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "message": (
                        f"[codex-relay-refused:busy clears_at={future_iso}] "
                        "cxrouter: cx/codex: login required, quota used up for routing. "
                        f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                    ),
                }
            }
        )
    )
    assert msg_only_login_quota is not None
    assert msg_only_login_quota.error_code == ROUTER_REFUSED_CODE
    assert not msg_only_login_quota.auto_resumable
    login_quota_text = format_router_refusal_info(msg_only_login_quota)
    assert "login required" in login_quota_text
    assert "quota" not in login_quota_text.lower()

    msg_only_pure_busy = parse_router_refusal(
        json.dumps(
            {
                "error": {
                    "code": "inference_hook_denied",
                    "message": (
                        f"[codex-relay-refused:busy clears_at={future_iso}] "
                        "cxrouter: cx/codex: upstream unhealthy or busy (route-a). "
                        f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                    ),
                }
            }
        )
    )
    assert msg_only_pure_busy is not None
    assert msg_only_pure_busy.error_code == ROUTER_UPSTREAM_BUSY_CODE
    assert msg_only_pure_busy.is_busy and msg_only_pure_busy.clears_at is not None

    code_busy_auth_mix = parse_router_refusal(
        json.dumps(
            {
                "error": {
                    "code": "busy",
                    "message": (
                        f"[codex-relay-refused:busy clears_at={future_iso}] "
                        "cxrouter: cx/codex: authentication failed, upstream unhealthy or busy. "
                        f"Earliest expected recovery: route-a at 14:09 ({future_iso})"
                    ),
                }
            }
        )
    )
    assert code_busy_auth_mix is not None
    assert code_busy_auth_mix.error_code == ROUTER_REFUSED_CODE
    assert code_busy_auth_mix.reason == "mixed"
    assert not code_busy_auth_mix.auto_resumable
    assert "authentication failed" in format_router_refusal_info(code_busy_auth_mix)
