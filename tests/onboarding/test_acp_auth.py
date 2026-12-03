from __future__ import annotations

import pytest

from omnigent.onboarding.acp_auth import (
    acp_agents,
    acp_agents_settings,
    shadowed_builtin_acp_rows,
)


@pytest.mark.parametrize("value", [30, 120, 180, 0.5])
def test_init_timeout_parses_and_round_trips(value: float) -> None:
    row = {"name": "Slow", "command": "slow acp", "init_timeout_s": value}
    entries = acp_agents({"acp": {"agents": [row]}})
    assert entries[0].init_timeout_s == value
    assert entries[0].init_timeout_explicit is True
    assert acp_agents_settings(entries) == {"acp": {"agents": [row]}}


def test_init_timeout_defaults_to_one_hundred_eighty_seconds() -> None:
    row = {"name": "Fast", "command": "fast acp"}
    entries = acp_agents({"acp": {"agents": [row]}})
    assert entries[0].init_timeout_s == 180.0
    assert acp_agents_settings(entries) == {"acp": {"agents": [row]}}


def test_permission_concepts_survive_registry_rewrites() -> None:
    row = {
        "name": "Neutral",
        "command": "neutral acp",
        "permission_concepts": {"yolo": "full-access", "review": "manual"},
    }
    entries = acp_agents({"acp": {"agents": [row]}})
    assert entries[0].permission_concepts == {"yolo": "full-access", "review": "manual"}
    assert acp_agents_settings(entries) == {"acp": {"agents": [row]}}


@pytest.mark.parametrize("tier", ["ask", "plan", "accept-edits", "auto", "full"])
def test_permission_tier_round_trips_including_full(tier: str) -> None:
    row = {"name": "Neutral", "command": "neutral acp", "permission_tier": tier}
    entries = acp_agents({"acp": {"agents": [row]}})
    assert entries[0].permission_tier == tier
    assert acp_agents_settings(entries) == {"acp": {"agents": [row]}}


def test_permission_tier_rejects_unknown_value() -> None:
    with pytest.raises(ValueError, match="permission_tier"):
        acp_agents(
            {
                "acp": {
                    "agents": [
                        {"name": "Neutral", "command": "neutral acp", "permission_tier": "x"}
                    ]
                }
            }
        )


@pytest.mark.parametrize(
    "value", [[], "manual", {"plan": "plan"}, {"plan": []}, {1: "manual"}, {"": "manual"}]
)
def test_permission_concepts_reject_invalid_meanings(value: object) -> None:
    with pytest.raises(ValueError, match="permission_concepts"):
        acp_agents(
            {
                "acp": {
                    "agents": [
                        {"name": "Neutral", "command": "neutral acp", "permission_concepts": value}
                    ]
                }
            }
        )


@pytest.mark.parametrize(
    "value",
    [0, -1, float("inf"), float("-inf"), float("nan"), "120", "bad", None, True, [], {}, 10**400],
)
def test_init_timeout_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError, match="init_timeout_s must be a positive finite number"):
        acp_agents({"acp": {"agents": [{"name": "A", "command": "a", "init_timeout_s": value}]}})


def test_omnigent_mcp_round_trips_only_when_disabled() -> None:
    entries = acp_agents(
        {
            "acp": {
                "agents": [
                    {
                        "name": "OpenClaw",
                        "command": "openclaw acp --url https://gateway --token token",
                        "omnigent_mcp": False,
                    },
                    {
                        "name": "Goose",
                        "command": "goose acp",
                        "model": "gpt-5.3",
                        "session_id_mode": "client",
                    },
                ]
            }
        }
    )

    assert [entry.omnigent_mcp for entry in entries] == [False, True]
    assert acp_agents_settings(entries) == {
        "acp": {
            "agents": [
                {
                    "name": "OpenClaw",
                    "command": "openclaw acp --url https://gateway --token token",
                    "omnigent_mcp": False,
                },
                {
                    "name": "Goose",
                    "command": "goose acp",
                    "model": "gpt-5.3",
                    "session_id_mode": "client",
                },
            ]
        }
    }


@pytest.mark.parametrize("value", ["false", None, 0, 1])
def test_omnigent_mcp_requires_boolean(value: object) -> None:
    with pytest.raises(ValueError, match="omnigent_mcp must be a boolean"):
        acp_agents(
            {
                "acp": {
                    "agents": [
                        {
                            "name": "OpenClaw",
                            "command": "openclaw acp",
                            "omnigent_mcp": value,
                        }
                    ]
                }
            }
        )


def test_env_passthrough_parses_and_round_trips() -> None:
    """Declared names survive parse → persist, so the config is stable."""
    entries = acp_agents(
        {
            "acp": {
                "agents": [
                    {
                        "name": "Grok Build",
                        "command": "grok agent stdio",
                        "env_passthrough": ["XAI_API_KEY", "XAI_API_KEY", " GROK_TOKEN "],
                    },
                    {"name": "Goose", "command": "goose acp"},
                ]
            }
        }
    )

    # De-duplicated, trimmed, order preserved; absent → empty.
    assert entries[0].env_passthrough == ("XAI_API_KEY", "GROK_TOKEN")
    assert entries[1].env_passthrough == ()
    assert acp_agents_settings(entries) == {
        "acp": {
            "agents": [
                {
                    "name": "Grok Build",
                    "command": "grok agent stdio",
                    "env_passthrough": ["XAI_API_KEY", "GROK_TOKEN"],
                },
                {"name": "Goose", "command": "goose acp"},
            ]
        }
    }


def test_env_passthrough_accepts_a_bare_string() -> None:
    entries = acp_agents(
        {"acp": {"agents": [{"name": "A", "command": "a", "env_passthrough": "XAI_API_KEY"}]}}
    )
    assert entries[0].env_passthrough == ("XAI_API_KEY",)


def test_env_passthrough_rejects_a_value_instead_of_a_name() -> None:
    """``NAME=secret`` would put a credential in plaintext and not reach the agent."""
    with pytest.raises(ValueError, match="NAMES, not values"):
        acp_agents(
            {
                "acp": {
                    "agents": [
                        {"name": "A", "command": "a", "env_passthrough": ["XAI_API_KEY=sk-secret"]}
                    ]
                }
            }
        )


@pytest.mark.parametrize("value", [5, {"a": 1}, [""], [None]])
def test_env_passthrough_rejects_non_names(value: object) -> None:
    with pytest.raises(ValueError, match="env_passthrough"):
        acp_agents({"acp": {"agents": [{"name": "A", "command": "a", "env_passthrough": value}]}})


def test_shadowed_builtin_acp_rows_matches_row_ids_only() -> None:
    """Only a slug equal to a row id shadows it — an alias-shaped name does not.

    "Grok" slugifies onto the ``grok`` row id, so the two name the same harness
    and the row is dropped in favor of the user's command. "Grok Build" slugifies
    to ``grok-build``, which is a *different* harness id from the ``grok`` row
    (the ``acp:`` prefix survives canonicalization), so both stay addressable.

    "Devin" is the negative case that used to be the positive one: Devin's ACP
    row is keyed ``devin-acp`` now (the bare spelling belongs to the native
    ``devin-native`` wrap), so a configured agent named "Devin" shadows nothing.
    """
    entries = acp_agents(
        {
            "acp": {
                "agents": [
                    {"name": "Grok", "command": "grok agent stdio"},
                    {"name": "Grok Build", "command": "grok agent stdio"},
                    {"name": "Devin", "command": "devin acp --model swe-2-medium"},
                    {"name": "Gemini CLI", "command": "gemini --experimental-acp"},
                ]
            }
        }
    )
    assert [e.slug for e in entries] == ["grok", "grok-build", "devin", "gemini-cli"]
    assert shadowed_builtin_acp_rows(entries) == {"grok"}


def test_shadowed_builtin_acp_rows_empty_without_config() -> None:
    """No configured agents → no rows suppressed (the common case)."""
    assert shadowed_builtin_acp_rows([]) == frozenset()
