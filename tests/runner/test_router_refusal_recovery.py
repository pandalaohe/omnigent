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
    assert parse_router_refusal(json.dumps(busy_non_quota)) is None
    assert classify_native_turn_error("codex_turn_error", json.dumps(busy_non_quota)) == (
        "codex_turn_error"
    )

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

    # Busy refusals with "agrouter: upstream busy" or clears_at alone must NOT match as quota.
    busy_ag = json.dumps(
        {
            "error": {
                "code": "busy",
                "message": "agrouter: upstream busy",
                "refusal": {"pool": "p0", "reason": "busy", "clears_at": _iso(1797392803.0)},
            }
        }
    )
    assert parse_router_refusal(busy_ag) is None
    assert (
        parse_router_refusal("[codex-relay-refused:busy clears_at=2026-12-16T03:46:43Z]") is None
    )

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
