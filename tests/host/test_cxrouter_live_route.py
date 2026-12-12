"""The relay's live route is a display-only input for pool labels."""

import json

import pytest

from omnigent.host.cxrouter_live_route import (
    LIVE_ROUTE_STALE_SECONDS,
    LiveRoute,
    read_live_route,
)

NOW = 1_800_000_000.0


def _write(path, payload):
    path.write_text(json.dumps(payload))
    return path


def test_present_file_yields_the_live_route(tmp_path):
    path = _write(
        tmp_path / "live-route.json",
        {
            "route": "official",
            "chain": ["official", "krill"],
            "at": NOW - 60,
            "host": "sample-host",
        },
    )
    assert read_live_route(path, now=NOW) == LiveRoute(
        "official", ("official", "krill"), NOW - 60, "sample-host"
    )


def test_absent_file_falls_back(tmp_path):
    assert read_live_route(tmp_path / "live-route.json", now=NOW) is None


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"[]",
        b'{"route":"official"}',
        b'{"route":"official","chain":"official","at":1}',
        b'{"route":"official","chain":["official"],"at":"now"}',
        b'{"route":"official","chain":["krill"],"at":1}',
        b'{"route":"official","chain":["official"],"at":true}',
        json.dumps(
            {"route": "official", "chain": ["official"] + [f"r{i}" for i in range(9)], "at": 1}
        ).encode(),
        json.dumps({"route": "Has Space", "chain": ["Has Space"], "at": 1}).encode(),
    ],
    ids=[
        "truncated-json",
        "not-an-object",
        "no-chain",
        "chain-not-a-list",
        "at-not-a-number",
        "route-outside-chain",
        "at-boolean",
        "chain-too-long",
        "invalid-name",
    ],
)
def test_malformed_file_falls_back(tmp_path, payload):
    path = tmp_path / "live-route.json"
    path.write_bytes(payload)
    assert read_live_route(path, now=NOW) is None


def test_stale_and_future_files_fall_back(tmp_path):
    path = tmp_path / "live-route.json"
    _write(path, {"route": "official", "chain": ["official"], "at": NOW})
    assert read_live_route(path, now=NOW + LIVE_ROUTE_STALE_SECONDS + 1) is None
    assert read_live_route(path, now=NOW - 600) is None
