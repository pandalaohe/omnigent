"""Reasoning-effort validation helpers shared across client/runtime paths."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType
from typing import Any, Literal, get_args

from omnigent.llms.errors import PermanentLLMError

EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
EFFORT_VALUES = frozenset(EFFORT_ORDER)
EFFORT_CLEAR_VALUES = frozenset({"default", "off", "reset"})

# Fold a value to a canonical one, but only where the target ladder lacks it:
# ``validate_effort`` applies an alias only when the raw value is unsupported
# but the canonical one is. When normalizing the copied ChatGPT-app config
# default against ``CODEX_EFFORTS`` (capped at ``xhigh``), ``ultra`` / retired
# ``max`` fold to ``xhigh``; explicit codex turns use ``CODEX_NATIVE_EFFORTS``
# and keep those values unchanged.
EFFORT_ALIASES: dict[str, str] = {"ultra": "xhigh", "max": "xhigh"}

OPENAI_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
ANTHROPIC_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
CLAUDE_EFFORTS = ANTHROPIC_EFFORTS
CODEX_EFFORTS = OPENAI_EFFORTS
# Codex advertises per-model reasoning levels via ``model/list``. Native launch
# and dispatch clamp incompatible pairs; accept the full vocabulary here so
# supported ``max``/``ultra`` settings survive harness-level validation.
CODEX_NATIVE_EFFORTS = EFFORT_VALUES
# Codex CLI exposes ``persistent`` ("Keep working on long-running tasks")
# only for selected models (e.g. gpt-6.3-astra) via ``codex-native``; never
# expose it in ``EFFORT_VALUES``, presets, or non-``codex-native`` harnesses.
CODEX_PERSISTENT_EFFORT = "persistent"
OPENAI_AGENTS_EFFORTS = OPENAI_EFFORTS
GEMINI_EFFORTS = frozenset({"low", "medium", "high"})
# agy supports xhigh on Gemini 4 Neon / Hydrogen; clamp_antigravity_effort
# checks model support when xhigh is requested.
ANTIGRAVITY_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
# The GitHub Copilot SDK's ``create_session(reasoning_effort=...)`` accepts
# exactly these levels (``copilot.session.ReasoningEffort`` literal); per-model
# support is gated by the Copilot backend (``list_models()``).
COPILOT_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
# pi's ``--thinking`` ladder is ``off|minimal|low|medium|high|xhigh|max``. Its
# ``off`` is omnigent's ``none`` — ``off`` is reserved here as a
# clear-to-default sentinel — so :func:`to_pi_thinking_level` translates.
PI_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})

#: pi's spelling of "no thinking", i.e. canonical ``none``.
PI_THINKING_OFF = "off"


def to_pi_thinking_level(effort: str) -> str:
    """Translate a canonical effort to pi's ``--thinking`` / RPC level.

    ``none`` maps to pi's ``off``; ``ultra`` (not in pi's ladder) clamps to
    ``max`` (the highest rung pi advertises); every other value is identical.

    :param effort: A canonical effort from :data:`PI_EFFORTS`.
    :returns: The ``ThinkingLevel`` string pi accepts.
    """
    if effort == "none":
        return PI_THINKING_OFF
    # PI_THINKING_LADDER is resolved at call time (defined later in this module).
    if effort not in PI_THINKING_LADDER:
        return PI_THINKING_LADDER[-1]  # clamp ultra → max (pi's highest rung)
    return effort


#: pi's ladder ascending, in pi's spelling. Index distance here is what
#: "nearest supported level" means.
PI_THINKING_LADDER: tuple[str, ...] = (
    PI_THINKING_OFF,
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


def nearest_pi_thinking_level(level: str, available: Iterable[str]) -> str | None:
    """Clamp a pi thinking *level* to the nearest one the model supports.

    pi reports a per-model ladder via the ``get_available_thinking_levels``
    RPC; a model that doesn't offer the requested rung must not 400 the turn,
    so pick the closest offered rung instead. Ties resolve downward, spending
    fewer tokens than asked for rather than more.

    :param level: The requested level in pi's spelling (see
        :func:`to_pi_thinking_level`).
    :param available: Levels pi reports for the current model.
    :returns: The level to send, or ``None`` when *available* is empty (pi
        reported nothing usable, so the caller should leave the level alone).
    """
    offered = [value for value in PI_THINKING_LADDER if value in set(available)]
    if not offered:
        return None
    if level in offered:
        return level
    if level not in PI_THINKING_LADDER:
        return None
    target = PI_THINKING_LADDER.index(level)
    # Ascending order + stable min(): an equidistant pair resolves downward.
    return min(offered, key=lambda value: abs(PI_THINKING_LADDER.index(value) - target))


def efforts_for_harness(harness: str | None) -> frozenset[str] | None:
    """
    Return the effort vocabulary *harness* accepts.

    Three outcomes, and the difference between the last two matters:

    - a non-empty set — the harness takes an effort from that vocabulary;
    - an empty set — the harness is known and has no effort plumbing
      (``EffortFamily.NONE``), so any effort is meaningless to it;
    - ``None`` — the harness is not in the capability registry, so it
      cannot be classified. Callers that filter should pass the value
      through rather than drop it, since a plugin-registered harness may
      handle an effort this process knows nothing about.

    :param harness: Harness name or alias, e.g. ``"claude-native"``.
    :returns: Accepted values, an empty set, or ``None`` when unknown.
    """
    # Imported inside the function: harness_plugins pulls in a large slice
    # of the package, and a module-level edge from here has produced an
    # import cycle before.
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.harness_capabilities import EffortFamily
    from omnigent.harness_plugins import harness_capabilities

    if harness is None:
        return None
    canonical = canonicalize_harness(harness) or harness
    capabilities = harness_capabilities().get(canonical)
    if capabilities is None:
        return None
    if capabilities.effort is EffortFamily.DYNAMIC:
        return None
    # Every family that has a vocabulary must be listed: an unmapped family
    # falls through to the empty set, which callers read as "known harness with
    # no effort plumbing" and silently drop the effort. A new EffortFamily
    # therefore has to be added here in the same change that declares it.
    return {
        EffortFamily.ANTHROPIC: ANTHROPIC_EFFORTS,
        EffortFamily.OPENAI: OPENAI_EFFORTS,
        EffortFamily.GEMINI: GEMINI_EFFORTS,
        EffortFamily.ANTIGRAVITY: ANTIGRAVITY_EFFORTS,
        EffortFamily.COPILOT: COPILOT_EFFORTS,
        EffortFamily.PI: PI_EFFORTS,
        EffortFamily.CODEX_NATIVE: CODEX_NATIVE_EFFORTS,
    }.get(capabilities.effort, frozenset())


def format_supported(values: Iterable[str]) -> str:
    """Return a stable comma-separated supported-values string."""
    order = [
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
        CODEX_PERSISTENT_EFFORT,
    ]
    values_set = set(values)
    return ", ".join(value for value in order if value in values_set)


def codex_catalog_effort_levels(
    model: str | None,
    catalog: object,
    *,
    allow_default: bool = True,
) -> list[str] | None:
    """Return advertised Codex effort strings for *model*, or ``None`` if unavailable.

    Reads ``supportedReasoningEfforts`` or ``supported_reasoning_levels`` from a
    loaded Codex catalog (list of entries or ``{"models": [...]}`` dict). When
    *model* is ``None`` and *allow_default* is ``True``, checks the catalog's
    ``isDefault`` entry (or the lone entry when only one model is advertised).
    """
    models = catalog.get("models") if isinstance(catalog, Mapping) else catalog
    if not isinstance(models, list) or not models:
        return None
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    selected: Mapping[str, Any] | None = None
    if model is None:
        if not allow_default:
            return None
        selected = next(
            (row for row in models if isinstance(row, Mapping) and row.get("isDefault") is True),
            None,
        )
        if selected is None and len(models) == 1 and isinstance(models[0], Mapping):
            selected = models[0]
    else:
        model_key = comparable_model_id(model)
        for row in models:
            if not isinstance(row, Mapping):
                continue
            names = (row.get("slug"), row.get("id"), row.get("model"))
            if any(
                isinstance(name, str) and (name == model or comparable_model_id(name) == model_key)
                for name in names
            ):
                selected = row
                break
    if selected is None:
        return None
    raw = selected.get("supportedReasoningEfforts")
    if not isinstance(raw, list):
        raw = selected.get("supported_reasoning_levels")
    if not isinstance(raw, list):
        return None
    levels: list[str] = []
    for item in raw:
        if isinstance(item, str) and item:
            levels.append(item)
        elif isinstance(item, Mapping):
            value = item.get("reasoningEffort", item.get("effort"))
            if isinstance(value, str) and value:
                levels.append(value)
    return levels


def codex_model_supports_effort(
    model: str | None,
    catalog: object,
    effort: str,
) -> bool:
    """Return ``True`` when *model*'s loaded Codex catalog lists *effort*."""
    levels = codex_catalog_effort_levels(model, catalog)
    return levels is not None and effort in levels


def unsupported_effort_message(effort: str, provider: str, supported: Iterable[str]) -> str:
    """Build a clear unsupported-effort error message."""
    return (
        f"Effort {effort!r} is not supported by {provider}; "
        f"supported values: {format_supported(supported)}"
    )


# Some models served through a harness reject the harness's full effort ladder.
# GLM on the codex/Responses wire accepts only up to ``high`` (no ``xhigh``), so
# a user default of ``xhigh``/``max`` 400s the turn. Map such a model to the
# effort to use instead of failing — GLM falls back to ``medium``.
#
# These are probed facts about ONE gateway's serving, not properties of the
# effort ladders themselves, so a deployment whose gateway caps other models
# overrides them via ``routing.effort_caps`` (see
# :class:`~omnigent.server.smart_routing.RoutingSettings`). The provider ladders
# above stay frozen: they are the wire APIs' own vocabularies.
_MODEL_EFFORT_FALLBACK: Mapping[str, str] = MappingProxyType({"glm-5-2": "medium"})
# Efforts a fallback model cannot accept, so a pinned high value coerces down.
# GLM tops out at ``high``, so every rung above it (``xhigh``/``max``/``ultra``)
# is unsupported.
_MODEL_EFFORT_UNSUPPORTED: Mapping[str, frozenset[str]] = MappingProxyType(
    {"glm-5-2": frozenset({"xhigh", "max", "ultra"})}
)


@dataclass(frozen=True)
class ModelEffortCaps:
    """Per-model effort ceilings a deployment's gateway imposes.

    :param fallback: Bare model id → the effort to use when the requested one
        is barred. Also the effort a switch onto that model sends when the
        caller asked for none.
    :param unsupported: Bare model id → the efforts that model's backend
        rejects outright.
    """

    # default_factory, not default: a mapping is unhashable and dataclasses
    # rejects an unhashable default outright.
    fallback: Mapping[str, str] = field(default_factory=lambda: _MODEL_EFFORT_FALLBACK)
    unsupported: Mapping[str, frozenset[str]] = field(
        default_factory=lambda: _MODEL_EFFORT_UNSUPPORTED
    )


#: The caps every deployment gets unless its ``routing:`` block overrides them.
DEFAULT_MODEL_EFFORT_CAPS = ModelEffortCaps()

# agy serves several models that top out below ``xhigh`` (``agy models`` offers
# ``xhigh`` only for Gemini 4 Neon / Hydrogen). Kept separate from
# ``DEFAULT_MODEL_EFFORT_CAPS`` because Opus/Sonnet 5.5 support ``xhigh``/``max``
# on Anthropic harnesses and because ``routing.effort_caps`` overrides the
# gateway table independently of agy's CLI catalog.
_ANTIGRAVITY_XHIGH_FALLBACK_ORDER = ("xhigh", "high", "medium", "low")
_ANTIGRAVITY_DISPLAY_EFFORT_RE = re.compile(
    r"\s*\((?:low|medium|high|xhigh|max)\)$", re.IGNORECASE
)
_ANTIGRAVITY_SLUG_EFFORT_RE = re.compile(r"-(?:low|medium|high|xhigh|max)$", re.IGNORECASE)


def _strip_antigravity_effort_suffix(model: str) -> str:
    """Strip a trailing agy display-name or slug effort suffix."""
    without_display = _ANTIGRAVITY_DISPLAY_EFFORT_RE.sub("", model.strip())
    return _ANTIGRAVITY_SLUG_EFFORT_RE.sub("", without_display).strip()


def _antigravity_model_identity(model: str) -> str:
    """Fold an agy model id or display name into a comparison key."""
    base = _strip_antigravity_effort_suffix(model)
    return re.sub(r"[^a-z0-9]", "", _bare_model(base))


def _antigravity_row_efforts(row: Mapping[str, object]) -> frozenset[str] | None:
    """Extract advertised effort values from one agy catalog row."""
    raw = row.get("efforts")
    if isinstance(raw, (list, tuple)):
        levels = frozenset(v for v in raw if isinstance(v, str) and v)
        if levels:
            return levels
    supported = row.get("supportedReasoningEfforts")
    if isinstance(supported, (list, tuple)):
        levels = frozenset(
            item["reasoningEffort"]
            for item in supported
            if isinstance(item, Mapping)
            and isinstance(item.get("reasoningEffort"), str)
            and item["reasoningEffort"]
        )
        if levels:
            return levels
    return None


@lru_cache(maxsize=1)
def _antigravity_static_xhigh_efforts() -> dict[str, str]:
    """Return verified xhigh or fallback efforts by normalized agy model identity.

    Imported lazily because :mod:`omnigent.models.model_fallbacks` pulls in
    ``provider_config`` → ``spec.parser`` → ``spec.validator`` → this module.
    """
    from omnigent.models.model_fallbacks import (
        ANTIGRAVITY_MEDIUM_CAP_MODELS,
        ANTIGRAVITY_XHIGH_MODELS,
    )

    return {
        **dict.fromkeys(
            map(_antigravity_model_identity, ANTIGRAVITY_XHIGH_MODELS.model_ids), "xhigh"
        ),
        **dict.fromkeys(
            map(_antigravity_model_identity, ANTIGRAVITY_MEDIUM_CAP_MODELS.model_ids), "medium"
        ),
    }


def clamp_antigravity_effort(
    effort: str | None,
    model: str | None,
    *,
    catalog_models: Iterable[Mapping[str, object]] | None = None,
) -> str | None:
    """Clamp an Antigravity xhigh request (including aliases) by model.

    ``xhigh`` (and higher aliases ``max``/``ultra``) is allowed only when the
    resolved model is known to offer ``xhigh`` — either because its row in
    *catalog_models* advertises ``xhigh``, or (when no catalog row matches) its
    normalized identity is in :data:`ANTIGRAVITY_XHIGH_MODELS`. Any other or
    unknown model, including ``model=None``, fails closed to ``"high"`` (or the
    highest/nearest rung the model supports, such as ``"medium"`` for
    medium-only models).
    """
    if effort is None or EFFORT_ALIASES.get(effort, effort) != "xhigh":
        return effort
    identity = (
        _antigravity_model_identity(model) if isinstance(model, str) and model.strip() else ""
    )
    if identity and catalog_models is not None:
        for row in catalog_models:
            if not isinstance(row, Mapping):
                continue
            row_id = row.get("id")
            row_display = row.get("displayName")
            if (isinstance(row_id, str) and _antigravity_model_identity(row_id) == identity) or (
                isinstance(row_display, str)
                and _antigravity_model_identity(row_display) == identity
            ):
                offered = _antigravity_row_efforts(row)
                if offered:
                    for level in _ANTIGRAVITY_XHIGH_FALLBACK_ORDER:
                        if level in offered:
                            return level
                return "high"
    return _antigravity_static_xhigh_efforts().get(identity, "high")


def model_effort_caps(caps: ModelEffortCaps | None = None) -> ModelEffortCaps:
    """Resolve which effort caps apply, defaulting to this deployment's.

    ``None`` reads :class:`~omnigent.server.smart_routing.RoutingSettings` off
    the process caps, so a managed gateway that caps a different model set is
    honoured without every caller threading the value. Outside a server process
    (the runner holds no routing settings) that read yields the defaults, which
    are the frozen tables above — so runner-side clamping is unchanged.

    :param caps: Explicit caps, or ``None`` to read the deployment's.
    :returns: The caps to clamp with; never ``None``.
    """
    if caps is not None:
        return caps
    try:
        from omnigent.server.smart_routing import routing_settings
    except ImportError:  # pragma: no cover — a build without the server extra
        return DEFAULT_MODEL_EFFORT_CAPS
    return routing_settings().model_effort_caps or DEFAULT_MODEL_EFFORT_CAPS


def _bare_model(model: str) -> str:
    """Strip a catalog/gateway prefix and fold to the comparison spelling."""
    bare = model.rsplit("/", 1)[-1]
    for prefix in ("databricks-", "system.ai."):
        if bare.startswith(prefix):
            bare = bare[len(prefix) :]
    return bare.replace(".", "-").lower()


def clamp_effort_for_model(
    effort: str | None,
    model: str | None,
    *,
    caps: ModelEffortCaps | None = None,
) -> str | None:
    """Coerce *effort* to one *model* accepts, keeping the user's pick otherwise.

    A model whose backend rejects a high effort (e.g. GLM has no ``xhigh``)
    falls back to a supported value rather than 400-ing the turn. Any other
    model, or an already-accepted effort, is returned unchanged.

    :param caps: Effort ceilings to clamp against; ``None`` uses this
        deployment's (see :func:`model_effort_caps`).
    """
    if effort is None or model is None:
        return effort
    resolved = model_effort_caps(caps)
    key = _bare_model(model)
    unsupported = resolved.unsupported.get(key)
    if unsupported is not None and effort in unsupported:
        return resolved.fallback.get(key, effort)
    return effort


def effort_for_model_switch(
    effort: str | None,
    model: str | None,
    *,
    caps: ModelEffortCaps | None = None,
) -> str | None:
    """Effort to send when switching to *model*, guarding a rejected default.

    Like :func:`clamp_effort_for_model` for an explicit *effort*. When *effort*
    is ``None`` (no effort requested), a model that caps its ladder still needs
    guarding, because the switched-to thread inherits the config's default
    (which may be too high): return that model's fallback so the live turn does
    not 400. A model with no cap and no requested effort returns ``None``.

    :param caps: Effort ceilings to clamp against; ``None`` uses this
        deployment's (see :func:`model_effort_caps`).
    """
    if effort is not None:
        return clamp_effort_for_model(effort, model, caps=caps)
    if model is None:
        return None
    return model_effort_caps(caps).fallback.get(_bare_model(model))


def validate_effort(effort: object, provider: str, supported: Iterable[str] | None) -> str | None:
    """Validate *effort* against *supported*, returning a string or None.

    A deprecated alias (see :data:`EFFORT_ALIASES`) is coerced to its
    canonical value when the raw value is unsupported but the canonical one
    is — e.g. the ChatGPT app's ``ultra`` becomes ``xhigh`` for codex, while
    ``max`` stays ``max`` for providers that still support it (Anthropic).
    """
    if effort is None or effort == "":
        return None
    if supported is None:
        if (
            not isinstance(effort, str)
            or not effort.strip()
            or len(effort) > 128
            or any(ord(char) < 32 for char in effort)
        ):
            raise ValueError(
                "effort must be a non-empty string of at most 128 characters "
                "without control characters"
            )
        return effort
    effort_str = str(effort)
    supported_set = set(supported)
    if effort_str not in supported_set:
        alias = EFFORT_ALIASES.get(effort_str)
        if alias is not None and alias in supported_set:
            return alias
        raise ValueError(unsupported_effort_message(effort_str, provider, supported_set))
    return effort_str


def validate_effort_for_harness(
    effort: str,
    harness: str | None,
    *,
    allow_codex_persistent: bool = False,
) -> str:
    """
    Validate an explicitly requested *effort* against the harness's declared family.

    A harness whose family is ``NONE`` has no effort plumbing, and an
    unrecognized one cannot be checked at all — the caller asked for this
    explicitly, so reject rather than accept-and-drop. (Delivery of a
    persisted effort takes the opposite tack and filters quietly; see the
    reasoning guard in :mod:`omnigent.runner.app`.)

    :param effort: Requested effort, e.g. ``"high"``.
    :param harness: Resolved harness, e.g. ``"claude-native"``.
    :param allow_codex_persistent: Allow ``"persistent"`` through harness-level
        validation when ``harness`` resolves to ``"codex-native"`` (callers
        using this must also verify against the model's Codex catalog).
    :returns: The canonical effort that harness accepts.
    :raises ValueError: If the harness supports no effort override, or
        the value falls outside its vocabulary.
    """
    from omnigent.harness_aliases import canonicalize_harness

    canonical = canonicalize_harness(harness) if harness is not None else None
    supported = efforts_for_harness(harness)
    if not supported:
        raise ValueError(
            f"harness {canonical or harness or 'unknown'!r} does not support "
            "a reasoning-effort override"
        )
    if allow_codex_persistent and (canonical or harness) == "codex-native":
        supported = supported | {CODEX_PERSISTENT_EFFORT}
    validated = validate_effort(effort, canonical or harness or "unknown", supported)
    assert validated is not None
    return validated


EFFORT_SOURCE_LABEL_KEY = "omnigent.effort_source"

EffortSource = Literal[
    "explicit",
    "link",
    "project_host",
    "master",
    "master_native",
    "agent_spec",
    "inherited",
    "allowlist",
    "none_supported",
    "unknown",
]

EFFORT_SOURCE_VALUES: frozenset[str] = frozenset(get_args(EffortSource))


def parse_effort_source(labels: Mapping[str, str] | None) -> EffortSource | None:
    """Return a validated :data:`EffortSource` from session *labels*, or ``None``."""
    if not isinstance(labels, Mapping):
        return None
    raw = labels.get(EFFORT_SOURCE_LABEL_KEY)
    if not isinstance(raw, str):
        return None
    normalized = raw.strip()
    if normalized in EFFORT_SOURCE_VALUES:
        return normalized  # type: ignore[return-value]
    return None


@dataclass(frozen=True)
class NoEffortModelEntry:
    """Explicit allow-list entry for a model that rejects reasoning effort."""

    harness: str | None
    model: str
    reason: str


NO_EFFORT_MODELS: tuple[NoEffortModelEntry, ...] = (
    NoEffortModelEntry(
        harness="ag-acp",
        model="gemini-pro-orchestrator-neon",
        reason=(
            "AG O mode does not advertise or accept reasoning effort over ACP; "
            "passing an effort fails with HTTP 400."
        ),
    ),
    NoEffortModelEntry(
        harness="acp:ag-acp",
        model="gemini-pro-orchestrator-neon",
        reason=(
            "AG O mode does not advertise or accept reasoning effort over ACP; "
            "passing an effort fails with HTTP 400."
        ),
    ),
    NoEffortModelEntry(
        harness="antigravity-native",
        model="gemini-pro-orchestrator-neon",
        reason="AG O mode has no reasoning effort ladder.",
    ),
)

# Harnesses whose effort ladder applies uniformly across all of their models
# even before a host catalog is cached (prevents host ~/.codex or Claude defaults
# from silently supplying effort). Multi-vendor / dynamic harnesses treat missing
# catalog rows as unknown instead of fail-closing.
UNIFORM_EFFORT_HARNESSES: frozenset[str] = frozenset(
    {
        "claude-native",
        "claude-sdk",
        "codex",
        "codex-native",
    }
)


@dataclass(frozen=True)
class ModelEffortSupport:
    """Resolved reasoning-effort requirement and supported levels for a launch target."""

    requires_effort: bool
    supported_efforts: frozenset[str]
    source_when_omitted: Literal["allowlist", "none_supported", "unknown"] | None
    reason: str | None = None


def _harness_match_forms(harness: str | None) -> set[str]:
    """Return exact match keys for explicit allow-list harness matching."""
    if not isinstance(harness, str):
        return set()
    raw = harness.strip().lower()
    if not raw:
        return set()
    forms = {raw}
    if raw.startswith("acp:"):
        stripped = raw[4:].strip()
        if stripped:
            forms.add(stripped)
    else:
        from omnigent.harness_aliases import canonicalize_harness

        canonical = canonicalize_harness(raw)
        if canonical and canonical != "acp":
            forms.add(canonical.lower())
    return forms


def no_effort_model_entry(harness: str | None, model: str | None) -> NoEffortModelEntry | None:
    """Return matching allow-list entry when *harness* + *model* rejects effort."""
    if not isinstance(model, str) or not model.strip():
        return None
    bare_target = _bare_model(model)
    agy_target = _antigravity_model_identity(model)
    harness_forms = _harness_match_forms(harness)
    for entry in NO_EFFORT_MODELS:
        entry_bare = _bare_model(entry.model)
        entry_agy = _antigravity_model_identity(entry.model)
        if bare_target != entry_bare and agy_target != entry_agy:
            continue
        if entry.harness is None:
            return entry
        if entry.harness.lower() in harness_forms:
            return entry
    return None


def pi_catalog_row(
    rows: Iterable[Mapping[str, Any]], model: str, *, allow_missing_id: bool = False
) -> Mapping[str, Any] | None:
    """Prefer exact Pi IDs, accepting only an unambiguous provider alias."""
    from omnigent.models.model_reference import split_model_id

    provider, name = split_model_id(model)
    matches = []
    for row in rows:
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            if allow_missing_id:
                identity = next(
                    (
                        value
                        for value in (row.get("model"), row.get("slug"))
                        if isinstance(value, str) and value
                    ),
                    None,
                )
                if identity and (
                    identity == model
                    or ("/" not in model and split_model_id(identity)[1] == model)
                ):
                    matches.append(row)
            continue
        if row_id == model:
            return row
        if "/" in model:
            if provider and name and row_id == name and row.get("model") == model:
                matches.append(row)
        elif split_model_id(row_id)[1] == model:
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def _select_catalog_model_row(
    catalog_models: object, model: str | None, *, harness: str | None
) -> Mapping[str, Any] | None:
    """Locate the catalog model row for *model* (or default row when unset)."""
    models = (
        catalog_models.get("models") if isinstance(catalog_models, Mapping) else catalog_models
    )
    if not isinstance(models, list) or not models:
        return None
    if model is None:
        default_row = next(
            (row for row in models if isinstance(row, Mapping) and row.get("isDefault") is True),
            None,
        )
        if default_row is not None:
            return default_row
        if len(models) == 1 and isinstance(models[0], Mapping):
            return models[0]
        return None
    normalized_harness = harness.strip().lower() if isinstance(harness, str) else None
    if normalized_harness in {"ag-acp", "acp:ag-acp"}:
        return next(
            (row for row in models if isinstance(row, Mapping) and row.get("id") == model),
            None,
        )
    if normalized_harness in {"pi", "pi-native"}:
        # Validation also accepts provider catalogs without an explicit id.
        return pi_catalog_row(
            (row for row in models if isinstance(row, Mapping)), model, allow_missing_id=True
        )
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    model_bare = _bare_model(model)
    model_comp = comparable_model_id(model)
    for row in models:
        if not isinstance(row, Mapping):
            continue
        for candidate in (row.get("slug"), row.get("id"), row.get("model")):
            if not isinstance(candidate, str) or not candidate:
                continue
            if (
                candidate == model
                or _bare_model(candidate) == model_bare
                or comparable_model_id(candidate) == model_comp
            ):
                return row
    return None


def _extract_catalog_effort_set(raw: object) -> frozenset[str] | None:
    """Parse an effort list/sequence from a catalog field, preserving explicit emptiness."""
    if not isinstance(raw, list):
        return None
    levels: set[str] = set()
    for item in raw:
        if isinstance(item, str) and item.strip():
            levels.add(item.strip().lower())
        elif isinstance(item, Mapping):
            value = item.get("reasoningEffort", item.get("effort"))
            if isinstance(value, str) and value.strip():
                levels.add(value.strip().lower())
    return frozenset(levels)


def resolve_model_effort_support(
    harness: str | None,
    model: str | None = None,
    *,
    catalog_models: object = None,
    allow_codex_persistent: bool = False,
) -> ModelEffortSupport:
    """Determine whether *harness* + *model* requires reasoning effort and accepted levels."""
    allow_entry = no_effort_model_entry(harness, model)
    if allow_entry is not None:
        return ModelEffortSupport(
            requires_effort=False,
            supported_efforts=frozenset(),
            source_when_omitted="allowlist",
            reason=allow_entry.reason,
        )

    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.harness_capabilities import EffortFamily
    from omnigent.harness_plugins import harness_capabilities

    canonical = canonicalize_harness(harness) if harness is not None else None
    if model is not None and isinstance(canonical, str) and canonical.strip().lower() == "ag-acp":
        canonical = "ag-acp"
    row = _select_catalog_model_row(
        catalog_models,
        model,
        harness=canonical if canonical in {"pi", "pi-native"} else harness,
    )
    if row is not None:
        if row.get("reasoning") is False:
            return ModelEffortSupport(
                requires_effort=False,
                supported_efforts=frozenset(),
                source_when_omitted="none_supported",
                reason="Catalog advertises reasoning=false for this model.",
            )
        advertised: frozenset[str] | None = None
        for field_name in (
            "supportedReasoningEfforts",
            "supported_reasoning_levels",
            "efforts",
        ):
            if field_name in row and isinstance(row.get(field_name), list):
                advertised = _extract_catalog_effort_set(row.get(field_name))
                break
        if advertised:
            supported = advertised
        else:
            start_levels = _extract_catalog_effort_set(row.get("start_efforts"))
            if start_levels:
                supported = start_levels
            elif advertised is not None or (
                "start_efforts" in row and isinstance(row.get("start_efforts"), list)
            ):
                return ModelEffortSupport(
                    requires_effort=False,
                    supported_efforts=frozenset(),
                    source_when_omitted="none_supported",
                    reason="Catalog advertises no reasoning effort levels for this model.",
                )
            else:
                supported = frozenset()
        if supported:
            if supported <= {"none", "off"}:
                return ModelEffortSupport(
                    requires_effort=False,
                    supported_efforts=frozenset(),
                    source_when_omitted="none_supported",
                    reason="Catalog only advertises off/none effort for this model.",
                )
            if allow_codex_persistent and canonical == "codex-native":
                supported = supported | {CODEX_PERSISTENT_EFFORT}
            return ModelEffortSupport(
                requires_effort=True,
                supported_efforts=supported,
                source_when_omitted=None,
            )

    if harness is None or canonical == "auto":
        return ModelEffortSupport(
            requires_effort=False,
            supported_efforts=frozenset(),
            source_when_omitted="none_supported",
        )
    caps = harness_capabilities().get(canonical or harness)
    if caps is None or caps.effort is EffortFamily.NONE:
        return ModelEffortSupport(
            requires_effort=False,
            supported_efforts=frozenset(),
            source_when_omitted="none_supported",
        )
    if (canonical or harness) not in UNIFORM_EFFORT_HARNESSES:
        return ModelEffortSupport(
            requires_effort=False,
            supported_efforts=frozenset(),
            source_when_omitted="unknown",
            reason="No cached catalog row advertises reasoning effort support for this model.",
        )
    harness_levels = efforts_for_harness(harness)
    if not harness_levels:
        return ModelEffortSupport(
            requires_effort=False,
            supported_efforts=frozenset(),
            source_when_omitted="none_supported",
        )
    supported_levels = frozenset(harness_levels)
    if allow_codex_persistent and canonical == "codex-native":
        supported_levels = supported_levels | {CODEX_PERSISTENT_EFFORT}
    return ModelEffortSupport(
        requires_effort=True,
        supported_efforts=supported_levels,
        source_when_omitted=None,
    )


def missing_effort_error_message(
    *,
    agent: str | None,
    harness: str | None,
    model: str | None,
    supported_efforts: Iterable[str],
) -> str:
    """Format a clear refusal naming agent, model, and supported reasoning efforts."""
    agent_label = (
        agent.strip()
        if isinstance(agent, str) and agent.strip()
        else (harness.strip() if isinstance(harness, str) and harness.strip() else "unknown")
    )
    model_label = model.strip() if isinstance(model, str) and model.strip() else "default model"
    levels = format_supported(supported_efforts)
    if not levels:
        extra = sorted({value for value in supported_efforts if value})
        levels = ", ".join(extra)
    if levels:
        return (
            f"Reasoning effort is required for agent {agent_label!r} (model {model_label!r}); "
            f"supported reasoning_effort values: {levels}."
        )
    return f"Reasoning effort is required for agent {agent_label!r} (model {model_label!r})."


def validate_effort_or_llm_error(
    effort: object,
    provider: str,
    supported: Iterable[str],
) -> str | None:
    """Validate for native LLM paths, raising non-retryable PermanentLLMError."""
    try:
        return validate_effort(effort, provider, supported)
    except ValueError as exc:
        raise PermanentLLMError(str(exc), code="unsupported_reasoning_effort") from exc
