"""Regression checks for catalog row selection in ``_choice_effort``."""

from __future__ import annotations

from fastapi import HTTPException

from omnigent.server.session_choice_runtime import _choice_effort


def _expect_rejected(
    effort: str,
    harness: str | None,
    model: str | None,
    rows: list[dict[str, object]],
    *,
    expected_substring: str,
) -> None:
    try:
        _choice_effort(effort, harness, model, rows, named=True)
    except HTTPException as exc:
        assert exc.status_code == 400, (harness, model, effort, exc.status_code, exc.detail)
        assert expected_substring in str(exc.detail), (harness, model, effort, exc.detail)
    else:
        raise AssertionError(f"Expected 400 for {(harness, model, effort)}")


def test_pi_gateway_collision_prefers_exact_id_in_both_orders() -> None:
    alias_row = {"id": "shared", "model": "omnigent/shared", "efforts": ["low"]}
    exact_row = {
        "id": "omnigent/shared",
        "model": "proxy/omnigent/shared",
        "efforts": ["high", "xhigh"],
    }
    for harness in ("pi", "pi-native", "native-pi"):
        for rows in ([alias_row, exact_row], [exact_row, alias_row]):
            assert _choice_effort("high", harness, "omnigent/shared", rows, named=True) == (
                "high",
                None,
            )
            assert _choice_effort("xhigh", harness, "omnigent/shared", rows, named=True) == (
                "xhigh",
                None,
            )
            _expect_rejected(
                "low", harness, "omnigent/shared", rows, expected_substring="high, xhigh"
            )
            clamped, warning = _choice_effort("low", harness, "omnigent/shared", rows, named=False)
            assert clamped == "high" and warning and "mapped to high" in warning

            assert _choice_effort("low", harness, "shared", rows, named=True) == ("low", None)
            _expect_rejected("high", harness, "shared", rows, expected_substring="low")
            clamped_bare, warning_bare = _choice_effort(
                "high", harness, "shared", rows, named=False
            )
            assert clamped_bare == "low" and warning_bare and "mapped to low" in warning_bare


def test_pi_gateway_qualified_alias_and_duplicates() -> None:
    single = [
        {
            "id": "claude-sonnet-5-5",
            "model": "omnigent/claude-sonnet-5-5",
            "efforts": ["low", "high"],
        }
    ]
    nested = [
        {
            "id": "moonshotai/kimi-k2.6",
            "model": "omnigent/moonshotai/kimi-k2.6",
            "efforts": ["low", "high"],
        }
    ]
    for harness in ("pi", "pi-native", "native-pi"):
        for rows, query, other in (
            (single, "omnigent/claude-sonnet-5-5", "other/claude-sonnet-5-5"),
            (nested, "omnigent/moonshotai/kimi-k2.6", "other/moonshotai/kimi-k2.6"),
        ):
            assert _choice_effort("high", harness, query, rows, named=True) == ("high", None)
            _expect_rejected("xhigh", harness, query, rows, expected_substring="low, high")
            clamped, warning = _choice_effort("xhigh", harness, query, rows, named=False)
            assert clamped == "high" and warning and "mapped to high" in warning
            # Unknown provider retains existing PI_EFFORTS pass-through.
            assert _choice_effort("xhigh", harness, other, rows, named=True) == ("xhigh", None)

    dup_a = {"id": "one", "model": "omnigent/one", "efforts": ["low"]}
    dup_b = {"id": "one", "model": "omnigent/one", "efforts": ["high"]}
    for rows in ([dup_a, dup_b], [dup_b, dup_a]):
        assert _choice_effort("xhigh", "pi", "omnigent/one", rows, named=True) == ("xhigh", None)


def test_pi_bare_nested_ambiguity_and_synthetic_rows() -> None:
    unique = [{"id": "alpha/shared", "model": "alpha/shared", "efforts": ["low", "high"]}]
    for harness in ("pi", "pi-native", "native-pi"):
        assert _choice_effort("high", harness, "shared", unique, named=True) == ("high", None)
        _expect_rejected("xhigh", harness, "shared", unique, expected_substring="low, high")
        clamped, warning = _choice_effort("xhigh", harness, "shared", unique, named=False)
        assert clamped == "high" and warning and "mapped to high" in warning

    alpha = {"id": "alpha/shared", "model": "alpha/shared", "efforts": ["high"]}
    beta_low = {"id": "beta/shared", "model": "beta/shared", "efforts": ["low"]}
    beta_empty = {"id": "beta/shared", "model": "beta/shared", "efforts": []}
    for beta in (beta_low, beta_empty):
        for rows in ([alpha, beta], [beta, alpha]):
            assert _choice_effort("xhigh", "pi", "shared", rows, named=True) == ("xhigh", None)

    nested = [
        {
            "id": "openrouter/anthropic/claude-sonnet",
            "model": "openrouter/anthropic/claude-sonnet",
            "efforts": ["low", "high"],
        }
    ]
    for query in ("anthropic/claude-sonnet", "claude-sonnet"):
        assert _choice_effort("xhigh", "pi", query, nested, named=True) == ("xhigh", None)

    s1_a = {"id": "alpha/shared", "model": "shared", "efforts": ["high", "xhigh"]}
    s1_b = {"id": "beta/shared", "model": "shared", "efforts": []}
    for rows in ([s1_a, s1_b], [s1_b, s1_a]):
        assert _choice_effort("low", "pi", "shared", rows, named=True) == ("low", None)

    s2 = [
        {"id": "alpha/beta/shared", "model": "beta/shared", "slug": "shared", "efforts": ["high"]}
    ]
    for query in ("beta/shared", "shared"):
        assert _choice_effort("low", "pi", query, s2, named=True) == ("low", None)

    fallback_empty = {"model": "beta/shared", "efforts": []}
    fallback_low = {"model": "beta/shared", "efforts": ["low"]}
    fallback_high = {"model": "beta/shared", "efforts": ["high"]}
    exact = {"id": "beta/shared", "efforts": ["high"]}
    for rows in ([fallback_empty, exact], [exact, fallback_empty]):
        assert _choice_effort("high", "pi", "beta/shared", rows, named=True) == ("high", None)
    for rows in ([fallback_low, fallback_high], [fallback_high, fallback_low]):
        assert _choice_effort("xhigh", "pi", "beta/shared", rows, named=True) == ("xhigh", None)

    empty_id = [{"id": "", "model": "omnigent/", "efforts": ["low"]}]
    assert _choice_effort("high", "pi", "omnigent/", empty_id, named=True) == ("high", None)
    missing_id = [{"model": "omnigent/one", "efforts": ["low"]}]
    assert _choice_effort("high", "pi", "omnigent/one", missing_id, named=True) == ("high", None)
    assert _choice_effort("high", "pi", "one", missing_id, named=True) == ("high", None)


def test_pi_no_effort_silent_and_default_rows() -> None:
    rows = [
        {"id": "alpha/no-reason", "reasoning": False, "efforts": ["low", "high"]},
        {"id": "alpha/none-only", "efforts": ["none"]},
        {"id": "alpha/empty", "efforts": []},
        {"id": "alpha/silent", "model": "alpha/silent"},
    ]
    for model in ("alpha/no-reason", "alpha/none-only", "alpha/empty"):
        _expect_rejected(
            "high", "pi", model, rows, expected_substring="none (no supported effort levels)"
        )
        ignored, warning = _choice_effort("high", "pi", model, rows, named=False)
        assert ignored is None and warning and "ignored" in warning
    _expect_rejected(
        "none",
        "pi",
        "alpha/none-only",
        rows,
        expected_substring="none (no supported effort levels)",
    )
    assert _choice_effort("xhigh", "pi", "alpha/silent", rows, named=True) == ("xhigh", None)

    default_rows = [
        {"id": "alpha/first", "efforts": ["high"]},
        {"id": "beta/default", "isDefault": True, "efforts": ["low"]},
    ]
    assert _choice_effort("low", "pi", None, default_rows, named=True) == ("low", None)
    _expect_rejected("high", "pi", None, default_rows, expected_substring="low")
    single = [{"id": "alpha/only", "efforts": ["medium"]}]
    assert _choice_effort("medium", "pi", None, single, named=True) == ("medium", None)
    _expect_rejected("high", "pi", None, single, expected_substring="medium")


def test_ag_acp_exact_id_and_alias_collisions() -> None:
    decoy_model = {"id": "alias-row", "model": "neon", "efforts": []}
    decoy_slug = {"id": "alias-row", "slug": "neon", "efforts": []}
    exact_neon = {
        "id": "neon",
        "efforts": ["low", "medium", "high", "xhigh"],
        "isActive": True,
        "isDefault": True,
    }
    carbon = {"id": "carbon", "efforts": [], "start_efforts": ["low", "medium", "high"]}
    empty = {"id": "empty", "efforts": []}
    silent = {"id": "silent"}
    dot = {"id": "neon.v1", "efforts": []}
    dash = {"id": "neon-v1", "efforts": ["high"]}

    for harness in ("ag-acp", "acp:ag-acp", "AG-ACP"):
        for decoy in (decoy_model, decoy_slug):
            for rows in ([decoy, exact_neon], [exact_neon, decoy]):
                assert _choice_effort("high", harness, "neon", rows, named=True) == ("high", None)
                assert _choice_effort("high", harness, "neon", rows, named=False) == ("high", None)
        assert _choice_effort("medium", harness, "carbon", [carbon], named=True) == (
            "medium",
            None,
        )
        _expect_rejected(
            "xhigh", harness, "carbon", [carbon], expected_substring="low, medium, high"
        )
        _expect_rejected(
            "high",
            harness,
            "empty",
            [empty],
            expected_substring="none (no supported effort levels)",
        )
        assert _choice_effort("xhigh", harness, "silent", [silent], named=True) == ("xhigh", None)
        assert _choice_effort("high", harness, "neon-v1", [dot, dash], named=True) == (
            "high",
            None,
        )
        _expect_rejected(
            "high",
            harness,
            "gemini-pro-orchestrator-neon",
            [],
            expected_substring="none (no supported effort levels)",
        )
        assert _choice_effort("xhigh", harness, None, [exact_neon], named=True) == ("xhigh", None)


def test_non_pi_ag_harnesses_unchanged() -> None:
    codex_rows = [
        {
            "id": "codex-row",
            "slug": "gpt-6.2-astra",
            "supported_reasoning_levels": [
                {"effort": "low"},
                {"effort": "high"},
                {"effort": "xhigh"},
            ],
        }
    ]
    assert _choice_effort("high", "codex", "gpt-6.2-astra", codex_rows, named=True) == (
        "high",
        None,
    )
    assert _choice_effort("ultra", "codex", "gpt-6.2-astra", codex_rows, named=True) == (
        "xhigh",
        None,
    )
    assert _choice_effort("high", "codex-native", "gpt-6.2-astra", codex_rows, named=True) == (
        "high",
        None,
    )
    acp_rows = [{"id": "limited", "efforts": ["medium", "low"]}]
    _expect_rejected("high", "acp:example", "limited", acp_rows, expected_substring="low, medium")
    claude_rows = [{"id": "alias-claude", "model": "claude-sonnet-5", "efforts": ["low"]}]
    _expect_rejected(
        "high", "claude-native", "claude-sonnet-5", claude_rows, expected_substring="low"
    )
