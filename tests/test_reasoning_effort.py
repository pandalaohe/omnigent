"""Unit tests for deprecated reasoning-effort alias handling.

The ChatGPT desktop app writes ``model_reasoning_effort = "ultra"`` into
``~/.codex/config.toml``; the codex CLI forwards it as the retired ``max``
wire value. Neither is accepted by the OpenAI Responses API anymore, so
``validate_effort`` coerces those aliases to ``xhigh`` — but only for
providers whose supported set doesn't already contain the raw value.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from omnigent.util.reasoning_effort import (
    ANTHROPIC_EFFORTS,
    ANTIGRAVITY_EFFORTS,
    CODEX_EFFORTS,
    CODEX_NATIVE_EFFORTS,
    DEFAULT_MODEL_EFFORT_CAPS,
    EFFORT_VALUES,
    GEMINI_EFFORTS,
    PI_EFFORTS,
    ModelEffortCaps,
    clamp_antigravity_effort,
    clamp_effort_for_model,
    effort_for_model_switch,
    model_effort_caps,
    nearest_pi_thinking_level,
    to_pi_thinking_level,
    validate_effort,
)


def test_ultra_coerces_to_xhigh_for_codex() -> None:
    """The ChatGPT-app ``ultra`` maps to ``xhigh`` on the codex ladder."""
    assert validate_effort("ultra", "codex", CODEX_EFFORTS) == "xhigh"


def test_max_coerces_to_xhigh_for_codex() -> None:
    """The retired ``max`` wire value maps to ``xhigh`` on the codex ladder."""
    assert validate_effort("max", "codex", CODEX_EFFORTS) == "xhigh"


def test_codex_native_accepts_max_and_ultra() -> None:
    """Codex-native honors the real per-model ladder — max/ultra pass through.

    Explicit SDK and native turns use the codex process's full ladder; only
    the copied ChatGPT-app default is normalized against ``CODEX_EFFORTS``.
    """
    assert validate_effort("ultra", "codex", CODEX_NATIVE_EFFORTS) == "ultra"
    assert validate_effort("max", "codex", CODEX_NATIVE_EFFORTS) == "max"


def test_ultra_preserved_in_session_metadata_vocabulary() -> None:
    """A terminal-observed ``ultra`` effort change is stored as ``ultra``.

    The codex-native forwarder mirrors the level the codex TUI reports; Sol's
    ``ultra`` is a real reasoning level, so the session metadata keeps it
    verbatim (the UI shows the true level) rather than folding it to ``xhigh``.
    """
    assert validate_effort("ultra", "session metadata", EFFORT_VALUES) == "ultra"


def test_max_stays_max_where_supported() -> None:
    """``max`` is NOT coerced for providers that genuinely support it."""
    assert validate_effort("max", "Claude Agent SDK", ANTHROPIC_EFFORTS) == "max"
    assert validate_effort("max", "session metadata", EFFORT_VALUES) == "max"


def test_unknown_effort_still_raises() -> None:
    """Values with no alias keep failing loud — no silent guessing."""
    with pytest.raises(ValueError, match="not supported"):
        validate_effort("turbo", "codex", CODEX_EFFORTS)


def test_supported_values_pass_through_unchanged() -> None:
    """In-vocabulary values are returned verbatim."""
    assert validate_effort("xhigh", "codex", CODEX_EFFORTS) == "xhigh"
    assert validate_effort("high", "codex", CODEX_EFFORTS) == "high"


def test_none_and_empty_clear_effort() -> None:
    """``None`` / empty string still mean "no explicit effort"."""
    assert validate_effort(None, "codex", CODEX_EFFORTS) is None
    assert validate_effort("", "codex", CODEX_EFFORTS) is None


# ── Per-model effort ceiling: GLM has no xhigh ──────────────────────────────
#
# GLM serves through the codex/Responses wire but rejects the top of the codex
# ladder: its only efforts are (disabled/none/minimal/low/medium/high). A user
# default of xhigh/max 400s the turn, so a routed GLM pick clamps down to
# medium. GLM appears in several catalog/gateway spellings and all must clamp.


@pytest.mark.parametrize(
    "model",
    ["glm-5-2", "databricks-glm-5-2", "system.ai.glm-5-2", "GLM-5-2", "system.ai.glm-5.2"],
)
@pytest.mark.parametrize("effort", ["xhigh", "max", "ultra"])
def test_glm_clamps_unsupported_effort_to_medium(model: str, effort: str) -> None:
    """Every GLM spelling coerces every above-high rung (xhigh/max/ultra) to medium."""
    assert clamp_effort_for_model(effort, model) == "medium"


@pytest.mark.parametrize("effort", ["none", "minimal", "low", "medium", "high"])
def test_glm_keeps_efforts_it_supports(effort: str) -> None:
    """GLM's own supported ladder passes through unchanged."""
    assert clamp_effort_for_model(effort, "system.ai.glm-5-2") == effort


@pytest.mark.parametrize("effort", ["xhigh", "max", "high", "medium", "low", None])
def test_non_glm_models_are_never_clamped(effort: str | None) -> None:
    """A model with no ceiling keeps whatever effort it was given, incl. xhigh."""
    for model in ("databricks-gpt-5-6-sol", "gpt-5-6-luna", "databricks-claude-opus-4-8"):
        assert clamp_effort_for_model(effort, model) == effort


def test_clamp_is_a_noop_without_a_model() -> None:
    """No model to key on ⇒ the effort is returned untouched."""
    assert clamp_effort_for_model("xhigh", None) == "xhigh"
    assert clamp_effort_for_model(None, "system.ai.glm-5-2") is None


def test_switch_to_glm_forces_medium_when_no_effort_requested() -> None:
    """Switching to GLM with no explicit effort still guards the live turn.

    Regression: a routed GLM turn sends ``thread/settings/update`` with a model
    but no effort, so the thread inherits config.toml's xhigh and 400s. The
    switch helper supplies GLM's fallback so the turn does not fail.
    """
    assert effort_for_model_switch(None, "system.ai.glm-5-2") == "medium"


def test_switch_to_glm_clamps_an_explicit_effort() -> None:
    """An explicit xhigh on a GLM switch still coerces to medium."""
    assert effort_for_model_switch("xhigh", "glm-5-2") == "medium"
    assert effort_for_model_switch("high", "glm-5-2") == "high"


def test_switch_to_uncapped_model_without_effort_stays_none() -> None:
    """A model with no ceiling and no requested effort sends no override."""
    assert effort_for_model_switch(None, "databricks-gpt-5-6-sol") is None
    assert effort_for_model_switch(None, None) is None


# ── Deployment-configurable effort caps ────────────────────────────────────
#
# The GLM ceiling above is one gateway's probed fact, not a property of the
# effort ladders. A deployment whose gateway caps a different model set puts it
# in ``routing.effort_caps`` instead of forking the module, so both clamps must
# read the caps rather than the frozen tables.


def _caps(fallback: dict[str, str], unsupported: dict[str, frozenset[str]]) -> ModelEffortCaps:
    return ModelEffortCaps(fallback=fallback, unsupported=unsupported)


def test_default_caps_are_the_frozen_tables() -> None:
    assert model_effort_caps(None).fallback["glm-5-2"] == "medium"
    assert model_effort_caps(DEFAULT_MODEL_EFFORT_CAPS) is DEFAULT_MODEL_EFFORT_CAPS


def test_explicit_caps_replace_the_glm_ceiling() -> None:
    caps = _caps({"gpt-5-6-sol": "low"}, {"gpt-5-6-sol": frozenset({"high", "xhigh"})})
    assert clamp_effort_for_model("xhigh", "databricks-gpt-5-6-sol", caps=caps) == "low"
    # GLM is uncapped under these caps, so its effort passes through.
    assert clamp_effort_for_model("xhigh", "system.ai.glm-5-2", caps=caps) == "xhigh"


def test_explicit_caps_drive_the_model_switch_default() -> None:
    caps = _caps({"gpt-5-6-sol": "low"}, {})
    assert effort_for_model_switch(None, "databricks-gpt-5-6-sol", caps=caps) == "low"
    assert effort_for_model_switch(None, "system.ai.glm-5-2", caps=caps) is None


def test_routing_settings_effort_caps_reach_the_clamp() -> None:
    """A ``routing.effort_caps`` override reaches the clamp with no threading."""
    from omnigent.server.smart_routing import RoutingSettings, parse_routing_tables

    settings = RoutingSettings(
        **parse_routing_tables(
            {"effort_caps": {"gpt-5.6-sol": {"fallback": "medium", "unsupported": ["xhigh"]}}}
        )
    )
    with patch("omnigent.runtime._globals._caps", new=SimpleNamespace(routing_settings=settings)):
        assert clamp_effort_for_model("xhigh", "databricks-gpt-5-6-sol") == "medium"
        # The configured table REPLACES the default, so GLM is no longer capped.
        assert clamp_effort_for_model("xhigh", "system.ai.glm-5-2") == "xhigh"
    # Outside that deployment the frozen default is back.
    assert clamp_effort_for_model("xhigh", "system.ai.glm-5-2") == "medium"


def test_pi_ladder_is_the_full_canonical_set() -> None:
    """pi accepts every canonical effort, so nothing is rejected at validation."""
    assert PI_EFFORTS == EFFORT_VALUES
    for effort in sorted(EFFORT_VALUES):
        assert validate_effort(effort, "pi", PI_EFFORTS) == effort
    with pytest.raises(ValueError):
        validate_effort("turbo", "pi", PI_EFFORTS)


def test_pi_thinking_level_translates_none_to_off() -> None:
    """Canonical ``none`` is pi's ``off``; the rest are spelled identically."""
    assert to_pi_thinking_level("none") == "off"
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
        assert to_pi_thinking_level(effort) == effort
    # ``off`` stays a clear-to-default sentinel on the omnigent side, so it is
    # never handed to the translator — validation rejects it first.
    with pytest.raises(ValueError):
        validate_effort("off", "pi", PI_EFFORTS)


def test_pi_thinking_level_clamps_ultra_to_max() -> None:
    """``ultra`` is not in pi's ladder; it clamps to ``max`` (the top rung)."""
    assert to_pi_thinking_level("ultra") == "max"


def test_nearest_pi_thinking_level_clamps_to_reported_levels() -> None:
    """An unsupported rung clamps to the closest one pi reports, ties downward."""
    assert nearest_pi_thinking_level("high", ["off", "low", "high"]) == "high"
    assert nearest_pi_thinking_level("xhigh", ["off", "low", "high"]) == "high"
    assert nearest_pi_thinking_level("max", ["off", "minimal"]) == "minimal"
    # medium is equidistant from low and high → the lower rung wins.
    assert nearest_pi_thinking_level("medium", ["low", "high"]) == "low"
    # Nothing reported (or an unknown rung) → the caller leaves the level alone.
    assert nearest_pi_thinking_level("high", []) is None
    assert nearest_pi_thinking_level("bogus", ["low"]) is None


def test_efforts_for_harness_distinguishes_unsupported_from_unknown() -> None:
    """The three outcomes are distinct, and the last two must not be conflated.

    A harness with no effort plumbing returns an empty set (callers should
    refuse or filter), while a harness absent from the capability registry
    returns ``None`` (callers cannot classify it, so a filter must pass the
    value through rather than drop what a plugin harness might accept).
    """
    from omnigent.util.reasoning_effort import efforts_for_harness

    assert efforts_for_harness("claude-sdk") == ANTHROPIC_EFFORTS
    assert efforts_for_harness("claude-native") == ANTHROPIC_EFFORTS
    assert efforts_for_harness("antigravity-native") == ANTIGRAVITY_EFFORTS
    assert set(ANTIGRAVITY_EFFORTS) == {"low", "medium", "high", "xhigh"}
    # Gemini-family harnesses other than Antigravity keep the 3-level ladder.
    assert set(GEMINI_EFFORTS) == {"low", "medium", "high"}
    # pi declares its own family, so it resolves to a real vocabulary.
    assert efforts_for_harness("pi") == PI_EFFORTS
    assert efforts_for_harness("pi-native") == PI_EFFORTS
    # SDK and native both drive the codex process and preserve max/ultra.
    assert efforts_for_harness("codex-native") == CODEX_NATIVE_EFFORTS
    assert efforts_for_harness("codex") == CODEX_NATIVE_EFFORTS
    # Known, but declared EffortFamily.NONE.
    assert efforts_for_harness("opencode-native") == frozenset()
    # Not in the registry at all — unclassifiable, not unsupported.
    assert efforts_for_harness("some-plugin-harness") is None
    assert efforts_for_harness(None) is None


def test_efforts_for_harness_resolves_aliases() -> None:
    """An alias resolves to the same vocabulary as its canonical name."""
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.util.reasoning_effort import efforts_for_harness

    canonical = canonicalize_harness("claude-code") or "claude-code"
    assert efforts_for_harness("claude-code") == efforts_for_harness(canonical)


@pytest.mark.parametrize("model", ["gemini-4-neon", "gemini-4-hydrogen", "gemini-helium"])
@pytest.mark.parametrize("effort", ["xhigh", "max", "ultra"])
def test_antigravity_caps_keep_xhigh_for_gemini_models_that_offer_it(
    model: str, effort: str
) -> None:
    """Verified Gemini models support xhigh and its aliases."""
    assert clamp_antigravity_effort(effort, model) == "xhigh"


@pytest.mark.parametrize(
    "model",
    [
        "claude-opus-5-5",
        "claude-opus-5.5",
        "claude-sonnet-5-5",
        "claude-sonnet-5.5",
        "gemini-4-carbon",
        "gemini-4-argon",
        "gemini-3.8-flash",
    ],
)
@pytest.mark.parametrize("effort", ["xhigh", "max", "ultra"])
def test_antigravity_caps_clamp_above_high_for_high_only_models(model: str, effort: str) -> None:
    """Antigravity models capped at high never receive xhigh/max/ultra."""
    assert clamp_antigravity_effort(effort, model) == "high"


def test_antigravity_caps_clamp_gpt_oss_to_medium_and_leave_default_caps_unchanged() -> None:
    """GPT-OSS xhigh falls back to medium; default caps leave Claude 5.5 alone."""
    assert clamp_antigravity_effort("xhigh", "gpt-oss-120b") == "medium"
    # Anthropic/Claude harnesses use the default table and must not lose xhigh/max on 5.5.
    assert clamp_effort_for_model("xhigh", "claude-opus-5-5") == "xhigh"
    assert clamp_effort_for_model("xhigh", "claude-sonnet-5-5") == "xhigh"
    # A gateway routing.effort_caps override does not weaken Antigravity's per-model cap.
    from omnigent.server.smart_routing import RoutingSettings, parse_routing_tables

    settings = RoutingSettings(
        **parse_routing_tables(
            {"effort_caps": {"gpt-5.6-sol": {"fallback": "medium", "unsupported": ["xhigh"]}}}
        )
    )
    with patch("omnigent.runtime._globals._caps", new=SimpleNamespace(routing_settings=settings)):
        assert clamp_antigravity_effort("xhigh", "claude-opus-5-5") == "high"


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_antigravity_clamp_preserves_ordinary_efforts(effort: str) -> None:
    assert clamp_antigravity_effort(effort, "gpt-oss-120b") == effort
    assert (
        clamp_antigravity_effort(
            effort,
            "claude-opus-5-5",
            catalog_models=[{"id": "claude-opus-5-5", "efforts": ["high"]}],
        )
        == effort
    )


def test_antigravity_clamp_fails_closed_for_unknown_and_omitted_model_and_honors_catalog() -> None:
    """Omitted or unseen AG models fail closed to high; catalog advertising xhigh allows it."""
    assert clamp_antigravity_effort("xhigh", None) == "high"
    assert clamp_antigravity_effort("high", None) == "high"
    assert clamp_antigravity_effort("xhigh", "gemini-5-unseen") == "high"
    assert clamp_antigravity_effort("xhigh", "unconfirmed") == "high"
    assert clamp_antigravity_effort("xhigh", "Gemini 4 Hydrogen (High)") == "xhigh"
    assert clamp_antigravity_effort("xhigh", "Claude Opus 5.5 (High)") == "high"
    catalog = [
        {
            "id": "gemini-5-unseen",
            "displayName": "Gemini 5 Unseen",
            "efforts": ["low", "medium", "high", "xhigh"],
        },
        {
            "id": "gemini-4-hydrogen",
            "displayName": "Gemini 4 Hydrogen",
            "efforts": ["low", "medium", "high"],
        },
        {
            "id": "gemini-4-neon",
            "displayName": "Gemini 4 Neon",
            "efforts": ["max"],
        },
    ]
    assert clamp_antigravity_effort("xhigh", "gemini-5-unseen", catalog_models=catalog) == "xhigh"
    assert (
        clamp_antigravity_effort("xhigh", "Gemini 5 Unseen (High)", catalog_models=catalog)
        == "xhigh"
    )
    # When the live catalog explicitly omits xhigh for a model, the catalog wins.
    assert clamp_antigravity_effort("xhigh", "gemini-4-hydrogen", catalog_models=catalog) == "high"
    assert clamp_antigravity_effort("xhigh", "gemini-4-neon", catalog_models=catalog) == "high"
    assert (
        clamp_antigravity_effort(
            "xhigh",
            "gemini-4-hydrogen",
            catalog_models=[
                {
                    "id": "gemini-4-hydrogen",
                    "displayName": "Gemini 4 Hydrogen",
                    "efforts": [],
                }
            ],
        )
        == "high"
    )


def test_codex_persistent_effort_vocab_and_catalog_helpers() -> None:
    """``persistent`` stays outside global ladders and matches only cataloged Codex models."""
    from omnigent.calling_defaults import _catalog_efforts
    from omnigent.server.routes._session_create_validation import validate_session_model_metadata
    from omnigent.server.session_choice import Link
    from omnigent.tools.builtins.session_open import SysSessionOpenTool
    from omnigent.tools.builtins.spawn import SysSessionCreateTool, SysSessionSendTool
    from omnigent.util.reasoning_effort import (
        CODEX_NATIVE_EFFORTS,
        CODEX_PERSISTENT_EFFORT,
        EFFORT_VALUES,
        PI_EFFORTS,
        codex_model_supports_effort,
        efforts_for_harness,
        format_supported,
        validate_effort_for_harness,
    )

    assert CODEX_PERSISTENT_EFFORT == "persistent"
    assert CODEX_PERSISTENT_EFFORT not in EFFORT_VALUES
    assert CODEX_PERSISTENT_EFFORT not in CODEX_NATIVE_EFFORTS
    assert CODEX_PERSISTENT_EFFORT not in PI_EFFORTS
    assert efforts_for_harness("codex-native") == CODEX_NATIVE_EFFORTS
    assert efforts_for_harness("codex") == CODEX_NATIVE_EFFORTS
    assert format_supported(["low", "persistent", "high"]) == "low, high, persistent"

    catalog = [
        {
            "id": "gpt-6.3-astra",
            "isDefault": True,
            "supportedReasoningEfforts": [
                {"reasoningEffort": "high"},
                {"reasoningEffort": "ultra"},
                {"reasoningEffort": "persistent"},
            ],
        },
        {
            "id": "gpt-6.2-astra",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "high"},
                {"reasoningEffort": "xhigh"},
            ],
        },
    ]
    assert codex_model_supports_effort("gpt-6.3-astra", catalog, "persistent") is True
    assert codex_model_supports_effort(None, catalog, "persistent") is True
    assert codex_model_supports_effort("gpt-6.2-astra", catalog, "persistent") is False
    assert codex_model_supports_effort("gpt-6.3-astra", [], "persistent") is False

    # Calling defaults catalog extraction & writer never admit persistent (including acp:*).
    from omnigent.calling_defaults import validate_project_calling_defaults

    assert _catalog_efforts(catalog, "gpt-6.3-astra") == {"high", "ultra"}
    with pytest.raises(Exception, match="calling defaults"):
        validate_project_calling_defaults(
            {"host1": {"harnesses": {"acp:cursor": {"effort": "persistent"}}}}
        )

    # Session choice links never accept persistent.
    with pytest.raises(ValueError, match="session choice"):
        Link(agent="codex", model="gpt-6.3-astra", effort="persistent")

    # Harness-level validator only passes persistent when opted in for codex-native.
    with pytest.raises(ValueError):
        validate_effort_for_harness("persistent", "codex-native")
    assert (
        validate_effort_for_harness("persistent", "codex-native", allow_codex_persistent=True)
        == "persistent"
    )
    for bad_harness in ("codex", "claude-native", "pi", "antigravity-native"):
        with pytest.raises(ValueError):
            validate_effort_for_harness("persistent", bad_harness, allow_codex_persistent=True)

    # Metadata validation rejects persistent everywhere except explicit codex-native opt-in.
    assert validate_session_model_metadata(
        model_override="gpt-6.3-astra",
        reasoning_effort="persistent",
        harness="codex-native",
        allow_codex_persistent=True,
    ) == ("gpt-6.3-astra", "persistent")
    for harness in ("codex-native", "codex", "claude-native", "acp:cursor"):
        with pytest.raises(Exception, match="invalid reasoning_effort"):
            validate_session_model_metadata(
                model_override="gpt-6.3-astra",
                reasoning_effort="persistent",
                harness=harness,
                allow_codex_persistent=False,
            )
    with pytest.raises(Exception, match="invalid reasoning_effort"):
        validate_session_model_metadata(
            model_override="gpt-6.3-astra",
            reasoning_effort="persistent",
            harness="codex",
            allow_codex_persistent=True,
        )

    create_props = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]
    send_args = SysSessionSendTool({}).get_schema()["function"]["parameters"]["properties"]["args"]
    open_props = SysSessionOpenTool().get_schema()["function"]["parameters"]["properties"]
    assert "persistent" in create_props["reasoning_effort"]["enum"]
    assert "persistent" in send_args["anyOf"][1]["properties"]["reasoning_effort"]["enum"]
    assert "persistent" in open_props["reasoning_effort"]["enum"]


def test_resolve_model_effort_support_allowlist_catalog_and_harness() -> None:
    from omnigent.util.reasoning_effort import (
        EFFORT_SOURCE_LABEL_KEY,
        NO_EFFORT_MODELS,
        missing_effort_error_message,
        no_effort_model_entry,
        parse_effort_source,
        resolve_model_effort_support,
    )

    assert len(NO_EFFORT_MODELS) >= 3
    for entry in NO_EFFORT_MODELS:
        assert entry.reason.strip()

    # AG O mode is allow-listed across all AG/ACP harness spellings.
    for harness in ("ag-acp", "acp:ag-acp", "antigravity-native"):
        entry = no_effort_model_entry(harness, "gemini-pro-orchestrator-neon")
        assert entry is not None
        support = resolve_model_effort_support(harness, "gemini-pro-orchestrator-neon")
        assert support.requires_effort is False
        assert support.source_when_omitted == "allowlist"
        assert support.supported_efforts == frozenset()

    # ACP non-matching model is not matched by AG O allow-list.
    assert no_effort_model_entry("acp:cursor", "gpt-5.4") is None

    # Catalog empty efforts / reasoning=False / only none+off mean no effort needed.
    assert (
        resolve_model_effort_support(
            "acp:cursor",
            "model-no-efforts",
            catalog_models=[{"id": "model-no-efforts", "efforts": []}],
        ).source_when_omitted
        == "none_supported"
    )
    assert (
        resolve_model_effort_support(
            "codex",
            "model-no-reasoning",
            catalog_models=[{"id": "model-no-reasoning", "reasoning": False}],
        ).requires_effort
        is False
    )
    assert (
        resolve_model_effort_support(
            "pi",
            "model-off-only",
            catalog_models=[{"id": "model-off-only", "efforts": ["off", "none"]}],
        ).requires_effort
        is False
    )

    # Start-only ACP catalog requires effort when start_efforts is non-empty.
    acp_start_only = resolve_model_effort_support(
        "ag-acp",
        "model-start-only",
        catalog_models=[
            {"id": "model-start-only", "efforts": [], "start_efforts": ["low", "high"]}
        ],
    )
    assert acp_start_only.requires_effort is True
    assert acp_start_only.supported_efforts == frozenset({"low", "high"})

    # Per-model `efforts` takes precedence over server-wide `start_efforts` when non-empty.
    acp_both = resolve_model_effort_support(
        "ag-acp",
        "model-both",
        catalog_models=[{"id": "model-both", "efforts": ["low"], "start_efforts": ["high"]}],
    )
    assert acp_both.requires_effort is True
    assert acp_both.supported_efforts == frozenset({"low"})

    # Explicit empty start_efforts with no efforts means no effort control.
    acp_empty_start = resolve_model_effort_support(
        "ag-acp",
        "model-empty-start",
        catalog_models=[{"id": "model-empty-start", "start_efforts": []}],
    )
    assert acp_empty_start.requires_effort is False
    assert acp_empty_start.source_when_omitted == "none_supported"

    # Unknown or multi-vendor / dynamic harnesses without a catalog row stay unknown instead
    # of failing closed; uniform harnesses still apply their ladder across all models.
    no_effort_harness = resolve_model_effort_support("generic-unknown-none", None)
    assert no_effort_harness.requires_effort is False
    assert no_effort_harness.source_when_omitted == "none_supported"

    for harness_name, sample_model in (
        ("pi", "custom-model"),
        ("pi-native", "custom-model"),
        ("openai-agents", "custom-model"),
        ("copilot", "custom-model"),
        ("antigravity-native", "custom-model"),
        ("ag-acp", "some-other-model"),
        ("acp:cursor", "some-other-model"),
    ):
        unknown_support = resolve_model_effort_support(harness_name, sample_model)
        assert unknown_support.requires_effort is False, harness_name
        assert unknown_support.source_when_omitted == "unknown", harness_name

    pi_catalog_req = resolve_model_effort_support(
        "pi",
        "thinking-model",
        catalog_models=[{"id": "thinking-model", "efforts": ["low", "high"]}],
    )
    assert pi_catalog_req.requires_effort is True
    assert pi_catalog_req.supported_efforts == frozenset({"low", "high"})

    for uniform in ("claude-native", "claude-sdk", "codex", "codex-native"):
        uniform_support = resolve_model_effort_support(
            uniform, "default-model", allow_codex_persistent=(uniform == "codex-native")
        )
        assert uniform_support.requires_effort is True, uniform
        assert "high" in uniform_support.supported_efforts
        if uniform == "codex-native":
            assert "persistent" in uniform_support.supported_efforts

    codex_support = resolve_model_effort_support(
        "codex-native", "gpt-5.4", allow_codex_persistent=True
    )
    assert codex_support.requires_effort is True
    assert {"low", "high", "persistent"} <= codex_support.supported_efforts

    err = missing_effort_error_message(
        agent="codex",
        harness="codex-native",
        model="gpt-5.4",
        supported_efforts=codex_support.supported_efforts,
    )
    assert "codex" in err
    assert "gpt-5.4" in err
    assert "high" in err

    assert parse_effort_source({EFFORT_SOURCE_LABEL_KEY: "link"}) == "link"
    assert parse_effort_source({EFFORT_SOURCE_LABEL_KEY: "invalid-value"}) is None
    assert parse_effort_source(None) is None
