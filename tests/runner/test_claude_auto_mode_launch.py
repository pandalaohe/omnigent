"""Saved Claude auto-mode lists reach a claude-sdk worker at spawn."""

from __future__ import annotations

import json

import pytest

from omnigent.inner import claude_sdk_harness
from omnigent.official_permission_rules import CLAUDE_SDK_AUTO_MODE_ENV
from omnigent.runner.app import _with_claude_sdk_auto_mode


class _Response:
    status_code = 200

    def __init__(self, body: object) -> None:
        self._body = body

    def json(self) -> object:
        return self._body


class _Server:
    def __init__(self, body: object) -> None:
        self.body = body
        self.urls: list[str] = []

    async def get(self, url: str, timeout: float | None = None) -> _Response:
        self.urls.append(url)
        return _Response(self.body)


async def test_claude_sdk_spawn_env_carries_the_lists_with_defaults_kept() -> None:
    server = _Server(
        {"agents": {"claude-sdk": {"auto_mode": {"hard_deny": ["Never publish packages"]}}}}
    )
    env = await _with_claude_sdk_auto_mode({"A": "1"}, "claude-sdk", "conv_1", server)  # type: ignore[arg-type]
    assert env is not None
    assert json.loads(env[CLAUDE_SDK_AUTO_MODE_ENV]) == {
        "hard_deny": ["$defaults", "Never publish packages"]
    }
    assert env["A"] == "1"


@pytest.mark.parametrize("harness", ["codex", "pi", "claude-native"])
async def test_other_harnesses_spawn_unchanged_without_a_server_read(harness: str) -> None:
    server = _Server({"agents": {}})
    assert await _with_claude_sdk_auto_mode(None, harness, "conv_1", server) is None  # type: ignore[arg-type]
    assert server.urls == []


async def test_claude_sdk_without_saved_lists_keeps_the_env() -> None:
    server = _Server({"agents": {}})
    assert await _with_claude_sdk_auto_mode(None, "claude-sdk", "conv_1", server) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"allow": ["$defaults", "x"]}', {"allow": ["$defaults", "x"]}),
        ("not json", None),
        ('["list"]', None),
        ("", None),
    ],
)
def test_harness_reads_the_stamped_lists(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: object
) -> None:
    monkeypatch.setenv(CLAUDE_SDK_AUTO_MODE_ENV, raw)
    assert claude_sdk_harness._resolve_auto_mode() == expected
