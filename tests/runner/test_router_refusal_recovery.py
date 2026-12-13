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
