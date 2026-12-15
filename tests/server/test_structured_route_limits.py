import json
from datetime import UTC, datetime
from email.utils import format_datetime

import pytest

NOW = datetime(2026, 1, 1, tzinfo=UTC).timestamp()


@pytest.mark.parametrize(
    ("context", "message", "delay"),
    [
        ({"http_status": 429}, "", None),
        ({"provider_error_type": "usageLimitExceeded"}, "", None),
        ({}, 'HTTP 429: {"headers":{"Retry-After":120}}', 120),
        ({}, 'HTTP 429: {"headers":{"retry-after-ms":2000}}', 2),
        ({}, 'HTTP 429: {"error":{"resets_at":"2026-01-01T00:01:00Z"}}', 60),
        (
            {},
            json.dumps(
                {
                    "status": 429,
                    "headers": {
                        "Retry-After": format_datetime(datetime.fromtimestamp(NOW + 60, UTC))
                    },
                }
            ),
            60,
        ),
        ({}, 'HTTP 429: {"headers":{"Retry-After":999999999}}', None),
    ],
)
def test_provider_limit_uses_only_bounded_reset_hints(context, message, delay) -> None:
    from omnigent.runner.launch_failure import provider_limit_error

    limit = provider_limit_error(message, NOW, context=context)
    assert limit is not None and limit.code == "provider_rate_limit"
    assert limit.until == (NOW + delay if delay is not None else None)


@pytest.mark.parametrize(
    "detail", ["所有供应商已熔断，无可用渠道", "超过最大重试次数", "无可用的Provider"]
)
def test_cc_switch_failover_uses_a_verified_circuit_timeout(detail: str) -> None:
    from omnigent.runner.launch_failure import provider_limit_error

    message = "unexpected status 503 Service Unavailable: " + json.dumps(
        {"error": {"type": "proxy_error", "message": detail}}
    )
    unknown = provider_limit_error(message, NOW)
    assert unknown is not None and unknown.code == "cc_switch_failover_exhausted"
    assert unknown.until is None
    timed = provider_limit_error(message, NOW, circuit_timeout_seconds=120)
    assert timed is not None and timed.until == NOW + 120
    assert provider_limit_error("Quoted: " + message, NOW) is None


def test_unknown_reset_admits_one_probe_at_the_boundary(db_uri) -> None:
    from omnigent.stores.usage_snapshot_store import UsageSnapshotStore
    from omnigent.usage.route_holds import RouteHold, RouteHolds

    store = UsageSnapshotStore(db_uri)
    route = '["example-host", "codex", "ep-0123456789ab"]'
    owner = "example-owner"
    first = RouteHolds()
    hold = RouteHold(route=route, state="limited", observed_at=NOW, probe_after=NOW + 600)
    assert first.record(owner, hold, store)
    assert not first.claim_probe(owner, route, store, NOW + 599)
    assert first.claim_probe(owner, route, store, NOW + 600)
    assert not first.claim_probe(owner, route, store, NOW + 600)

    restarted = RouteHolds()
    restarted.hydrate(owner, store, NOW + 601)
    assert not restarted.claim_probe(owner, route, store, NOW + 601)
    assert restarted.record(
        owner, RouteHold(route=route, observed_at=NOW + 601, last_success_at=NOW + 601), store
    )
    healthy = restarted.get(owner, route)
    assert healthy is not None and healthy.status(NOW + 602) == "usable"
