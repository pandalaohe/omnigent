"""Official Claude Code auto-mode lists and Codex auto-review policy pass-through."""

from __future__ import annotations

import json
from typing import Any

import pytest
import tomlkit

from omnigent.agent_controls import (
    agent_controls_snapshot,
    parse_agent_controls_lenient,
    validate_agent_controls,
)
from omnigent.official_permission_rules import (
    MAX_CLAUDE_ENTRY_CHARS,
    MAX_CLAUDE_LIST_ENTRIES,
    MAX_OFFICIAL_CHARS,
    claude_auto_mode_settings,
    codex_auto_review_override,
    fetch_official_rules,
    merge_claude_auto_mode,
    merge_claude_auto_mode_json,
    validate_official_rules,
)


def _doc(harness: str, official: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "agents": {harness: {"official": official}}}


def test_saved_lists_and_policy_validate_and_survive_a_lenient_read() -> None:
    """A saved document keeps both vendors' texts, trimmed, and reads back unchanged."""
    document = {
        "version": 1,
        "agents": {
            "claude-native": {
                "official": {
                    "auto_mode": {
                        "environment": ["  Source control: git.example.com/team  ", ""],
                        "soft_deny": ["Never run migrations against prod-db"],
                        "allow": [],
                    }
                }
            },
            "codex-native": {"official": {"auto_review_policy": "  # Policy\n\nAllow pushes.\n"}},
        },
    }
    validated = validate_agent_controls(document)
    assert validated["agents"] == {
        "claude-native": {
            "official": {
                "auto_mode": {
                    "environment": ["Source control: git.example.com/team"],
                    "soft_deny": ["Never run migrations against prod-db"],
                }
            }
        },
        "codex-native": {"official": {"auto_review_policy": "# Policy\n\nAllow pushes."}},
    }
    parsed, warnings = parse_agent_controls_lenient(validated)
    assert warnings == []
    assert parsed["agents"] == validated["agents"]
    snapshot = agent_controls_snapshot(validated)
    assert snapshot["agents"]["claude-native"]["official_rules"] == "claude_auto_mode"
    assert snapshot["agents"]["claude-sdk"]["official_rules"] == "claude_auto_mode"
    assert snapshot["agents"]["codex-native"]["official_rules"] == "codex_auto_review"
    assert snapshot["agents"]["pi"]["official_rules"] is None
    assert snapshot["document"]["agents"]["codex-native"]["official"] == {
        "auto_review_policy": "# Policy\n\nAllow pushes."
    }


@pytest.mark.parametrize(
    ("harness", "official", "message"),
    [
        ("pi", {"auto_review_policy": "x"}, "only for Claude Code and Codex"),
        ("claude", {"auto_mode": {"allow": ["x"]}}, "only for Claude Code and Codex"),
        ("claude-native", {"auto_review_policy": "x"}, "unknown key"),
        ("codex-native", {"auto_mode": {"allow": ["x"]}}, "unknown key"),
        ("claude-native", {"auto_mode": {"deny": ["x"]}}, "unknown key 'deny'"),
        ("claude-native", {"auto_mode": {"allow": "x"}}, "list of strings"),
        ("claude-native", {"auto_mode": {"allow": ["two\nlines"]}}, "single lines"),
        ("claude-native", {"auto_mode": {"allow": ["x" * (MAX_CLAUDE_ENTRY_CHARS + 1)]}}, "500"),
        (
            "claude-native",
            {"auto_mode": {"allow": [f"rule {n}" for n in range(MAX_CLAUDE_LIST_ENTRIES + 1)]}},
            "at most 50 entries",
        ),
        (
            "claude-native",
            {
                "auto_mode": {
                    name: [f"{n}" + "y" * 400 for n in range(3)]
                    for name in ("environment", "allow", "soft_deny", "hard_deny")
                }
            },
            "total at most",
        ),
        ("codex-native", {"auto_review_policy": "a\x00b"}, "control characters"),
        ("codex-native", {"auto_review_policy": "\ud800"}, "control characters"),
        ("codex-native", {"auto_review_policy": "x" * (MAX_OFFICIAL_CHARS + 1)}, "4000"),
    ],
)
def test_save_refuses_unsupported_agents_shapes_and_sizes(
    harness: str, official: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_agent_controls(_doc(harness, official))


def test_a_stored_section_that_no_longer_validates_is_dropped_with_one_warning() -> None:
    """A later, stricter rule never sinks the whole document."""
    parsed, warnings = parse_agent_controls_lenient(
        {
            "version": 1,
            "agents": {
                "codex-native": {
                    "official": {"auto_review_policy": "a\x00b"},
                    "allow_terminals": False,
                }
            },
        }
    )
    assert parsed["agents"] == {"codex-native": {"allow_terminals": False}}
    assert warnings == ["Ignored malformed official rules on 'codex-native'."]


def test_claude_lists_keep_the_built_in_rules() -> None:
    """``$defaults`` is added unless the user placed it, and empty lists are skipped."""
    block = claude_auto_mode_settings(
        {"auto_mode": {"environment": ["Trusted: git.example.com"], "allow": ["x", "$defaults"]}}
    )
    assert block == {
        "environment": ["$defaults", "Trusted: git.example.com"],
        "allow": ["x", "$defaults"],
    }
    assert claude_auto_mode_settings(None) is None
    assert claude_auto_mode_settings({"auto_mode": {}}) is None


def test_claude_lists_merge_into_existing_settings_without_duplicates() -> None:
    settings: dict[str, Any] = {
        "autoMode": {"allow": ["$defaults", "Existing"], "classifyAllShell": True}
    }
    merge_claude_auto_mode(
        settings, {"allow": ["$defaults", "New"], "hard_deny": ["$defaults", "H"]}
    )
    assert settings["autoMode"] == {
        "allow": ["$defaults", "Existing", "New"],
        "classifyAllShell": True,
        "hard_deny": ["$defaults", "H"],
    }
    payload = merge_claude_auto_mode_json('{"env":{"A":"1"}}', {"environment": ["$defaults", "E"]})
    assert json.loads(payload) == {
        "env": {"A": "1"},
        "autoMode": {"environment": ["$defaults", "E"]},
    }
    assert merge_claude_auto_mode_json('{"env":{}}', None) == '{"env":{}}'


@pytest.mark.parametrize(
    "policy",
    ['Quotes " and \\ backslash', "Line one\n\tindented ✓ 中文 😀", "  padded  "],
)
def test_codex_policy_is_one_toml_string(policy: str) -> None:
    """The ``-c`` value parses back to the exact (trimmed) policy text."""
    clean = validate_official_rules("codex-native", {"auto_review_policy": policy}, "p")
    override = codex_auto_review_override(clean)
    assert override is not None
    key, _, raw = override.partition("=")
    assert key == "auto_review.policy"
    assert tomlkit.parse(f"value = {raw}")["value"] == policy.strip()
    assert codex_auto_review_override({"auto_review_policy": "  "}) is None
    assert codex_auto_review_override(None) is None


class _FakeResponse:
    def __init__(self, status_code: int, body: object) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        return self._body


class _FakeServer:
    def __init__(self, response: _FakeResponse | Exception) -> None:
        self.response = response
        self.urls: list[str] = []

    async def get(self, url: str, timeout: float | None = None) -> _FakeResponse:
        self.urls.append(url)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


async def test_fetch_reads_the_session_owner_texts_for_one_agent() -> None:
    server = _FakeServer(
        _FakeResponse(
            200,
            {"agents": {"codex-native": {"auto_review_policy": "Allow pushes."}}},
        )
    )
    assert await fetch_official_rules(server, "conv/1", "codex-native") == {
        "auto_review_policy": "Allow pushes."
    }
    assert await fetch_official_rules(server, "conv/1", "claude-native") is None
    assert server.urls[0] == "/v1/sessions/conv%2F1/official-permission-rules"


@pytest.mark.parametrize(
    "response",
    [
        _FakeResponse(404, {"detail": "not found"}),
        _FakeResponse(200, ["not", "an", "object"]),
        _FakeResponse(200, {"agents": {"codex-native": {"auto_review_policy": "a\x00"}}}),
        RuntimeError("server unreachable"),
    ],
)
async def test_fetch_failure_launches_with_vendor_defaults(response: object) -> None:
    server = _FakeServer(response)  # type: ignore[arg-type]
    assert await fetch_official_rules(server, "conv_1", "codex-native") is None


async def test_fetch_skips_agents_without_official_texts() -> None:
    server = _FakeServer(_FakeResponse(200, {"agents": {}}))
    assert await fetch_official_rules(server, "conv_1", "pi") is None
    assert await fetch_official_rules(None, "conv_1", "codex-native") is None
    assert server.urls == []


def test_sdk_settings_stay_short_enough_for_an_inline_windows_argument() -> None:
    """The largest accepted lists, all non-ASCII, fit far inside the 32,767-unit command line."""
    per_list = 1000 // 50
    block = claude_auto_mode_settings(
        {
            "auto_mode": {
                name: [f"{n:02d}" + "规" * (per_list - 2) for n in range(50)]
                for name in ("environment", "allow", "soft_deny", "hard_deny")
            }
        }
    )
    payload = merge_claude_auto_mode_json('{"env":{}}', block)
    assert "规" in payload
    # Windows quoting at worst doubles the quotes; stay well below the limit.
    assert len(payload) + payload.count('"') < 16_000


async def test_fetch_logs_a_server_refusal(caplog: pytest.LogCaptureFixture) -> None:
    server = _FakeServer(_FakeResponse(503, {"detail": "busy"}))
    with caplog.at_level("WARNING"):
        assert await fetch_official_rules(server, "conv_1", "codex-native") is None
    assert "HTTP 503" in caplog.text
