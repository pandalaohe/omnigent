"""Editable per-agent permission control mapping and composite permission tiers.

One sparse account-level override document (stored under the ``agent_controls``
preference namespace, capped at 16 KiB) overlays the built-in harness mode
tables. :func:`effective_controls` is the single resolver that merges built-ins
with overrides, computes each entry's effective stance and live-switch
capability, and binds composite tiers (starting with ``omni-auto`` on Pi and
Antigravity native) with a deterministic recipe digest.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from omnigent.harness_capabilities import ModeContext

_logger = logging.getLogger(__name__)

AGENT_CONTROLS_NAMESPACE = "agent_controls"
AGENT_CONTROLS_VERSION = 1
AGENT_CONTROLS_MAX_BYTES = 16 * 1024
MAX_USER_TIERS = 8

PERMISSION_ENTRY_LABEL_KEY = "omnigent.permission.entry"
AGY_STAMPED_SETTING_LABEL_KEY = "omnigent.antigravity_native.permission_setting"
PERMISSION_FALLBACK_LABEL_KEY = "omnigent.permission.fallback"

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}\Z")
_HARNESS_KEY_RE = re.compile(r"^(?:[a-z][a-z0-9_-]{0,63}|acp:[a-zA-Z0-9._:/-]{1,120})\Z")

# Authority order from narrowest to widest; used to ensure launch fallback never widens.
CONCEPT_ORDER: dict[str, int] = {
    "deny": 0,
    "read-only": 1,
    "manual": 2,
    "edit-automatic": 3,
    "automatic": 4,
    "omni-automatic": 4,
    "full-access": 5,
}

# Built-in composite tiers declared in code; the account document stores only deltas.
BUILTIN_COMPOSITE_TIERS: dict[str, dict[str, Any]] = {
    "omni-auto": {
        "label": "Omni auto",
        "answerer": "rules",
        "agents": "all",
    }
}

# Harnesses with a built composite recipe in this release (D2: Pi and AG native only).
COMPOSITE_SUPPORTED_HARNESSES: frozenset[str] = frozenset(
    {"pi", "pi-native", "antigravity-native"}
)
# Pi has no official auto; its built-in "auto" entry is displayed as "Omni auto" (D4).
PI_COMPOSITE_ALIAS_HARNESSES: frozenset[str] = frozenset({"pi", "pi-native"})
DEFAULT_COMPOSITE_BASE: dict[str, str] = {
    "antigravity-native": "accept-edits",
    "pi": "auto",
    "pi-native": "auto",
}

_ALLOWED_ANSWERERS: frozenset[str] = frozenset({"rules"})
_CODEX_KNOWN_PRESETS: frozenset[str] = frozenset(
    {"ask-for-approval", "approve-for-me", "full-access", "read-only", "bypass", "default"}
)
_AGY_LIVE_MODES: frozenset[str] = frozenset({"default", "ask", "plan", "accept-edits", "auto"})
_CLAUDE_LIVE_MODES: frozenset[str] = frozenset({"default", "auto", "acceptEdits", "plan"})
_CODEX_LIVE_MODES: frozenset[str] = frozenset(
    {"ask-for-approval", "approve-for-me", "full-access"}
)
_DEVIN_LIVE_MODES: frozenset[str] = frozenset({"normal", "accept-edits", "smart", "dangerous"})


@dataclass(frozen=True)
class EffectiveEntry:
    """One resolved permission entry for a harness."""

    id: str
    label: str
    description: str
    concept: str
    contexts: tuple[ModeContext, ...]
    mode: str | None
    launch_args: tuple[str, ...] | None
    base: str | None
    answerer: Literal["user", "rules"]
    live_switch: bool
    source: Literal["builtin", "custom", "composite"]
    hidden: bool
    stance: str
    marks: tuple[str, ...]
    default_mode: str | None = None
    default_launch_args: tuple[str, ...] | None = None
    recipe_digest: str | None = None
    failure: dict[str, str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "concept": self.concept,
            "contexts": list(self.contexts),
            "mode": self.mode,
            "launch_args": list(self.launch_args) if self.launch_args is not None else None,
            "base": self.base,
            "answerer": self.answerer,
            "live_switch": self.live_switch,
            "source": self.source,
            "hidden": self.hidden,
            "stance": self.stance,
            "marks": list(self.marks),
            "default_mode": self.default_mode,
            "default_launch_args": (
                list(self.default_launch_args) if self.default_launch_args is not None else None
            ),
            "recipe_digest": self.recipe_digest,
            "failure": dict(self.failure) if self.failure is not None else None,
        }


@dataclass(frozen=True)
class EffectiveControls:
    """Merged built-in and account-overridden controls for one harness."""

    harness: str
    entries: tuple[EffectiveEntry, ...]
    customized: bool
    known_modes: tuple[dict[str, str], ...]
    model_map: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def map_model(self, model: str) -> str:
        """Return the exact-match mapped target model for *model*, else *model* unchanged."""
        return self.model_map.get(model, model)

    def entry_for(self, value: str) -> EffectiveEntry | None:
        if not isinstance(value, str) or not value:
            return None
        for entry in self.entries:
            if entry.id == value:
                return entry
        if self.harness in PI_COMPOSITE_ALIAS_HARNESSES and value == "omni-auto":
            for entry in self.entries:
                if entry.id == "auto":
                    return entry
        if self.harness in {"antigravity-native", "pi", "pi-native"}:
            from omnigent.permission_tiers import normalize_permission_tier

            try:
                normalized = normalize_permission_tier(value, harness=self.harness, legacy=True)
            except ValueError:
                normalized = None
            if normalized is not None:
                for entry in self.entries:
                    if entry.id == normalized:
                        return entry
        if self.harness == "codex" and value == "default":
            for entry in self.entries:
                if entry.id == "ask-for-approval":
                    return entry
        by_concept = self.mode_for_concept(value)
        if by_concept is not None:
            for entry in self.entries:
                if entry.id == by_concept:
                    return entry
        return None

    def mode_for_concept(self, concept: str) -> str | None:
        """Resolve a stored permission concept using the D3 rule for ``automatic``."""
        for entry in self.entries:
            if entry.concept == concept:
                return entry.id
        if concept == "automatic":
            for entry in self.entries:
                if entry.concept == "omni-automatic":
                    return entry.id
        return None


def _canonical_agent_lookup_key(harness: str) -> str:
    if harness.startswith("acp:"):
        return harness
    from omnigent.harness_aliases import canonicalize_harness

    return canonicalize_harness(harness) or harness


def _agent_cfg_for_harness(agents_map: Any, harness: str) -> tuple[Mapping[str, Any] | None, str]:
    canon = _canonical_agent_lookup_key(harness)
    if not isinstance(agents_map, Mapping):
        return None, canon
    raw_exact = agents_map.get(harness)
    if isinstance(raw_exact, Mapping):
        return raw_exact, harness
    raw_canon = agents_map.get(canon)
    if isinstance(raw_canon, Mapping):
        return raw_canon, canon
    return None, canon


def _model_identity(model_id: str, groups: Mapping[str, frozenset[str]] | None) -> str:
    if not groups:
        return model_id
    from omnigent.models.model_reference import canonical_model

    return canonical_model(model_id, groups)


def _extract_valid_model_map(
    raw_model: object,
    *,
    harness: str,
    warnings: list[str] | None,
    strict: bool,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, str]:
    from omnigent.models.model_override import validate_model_override

    if not isinstance(raw_model, Mapping):
        msg = f"agent_controls.agents[{harness!r}].model must be an object"
        if strict:
            raise ValueError(msg)
        if warnings is not None:
            warnings.append(msg)
        return {}
    unknown_keys = set(raw_model) - {"map"}
    if unknown_keys:
        msg = (
            f"agent_controls.agents[{harness!r}].model has unknown key {sorted(unknown_keys)[0]!r}"
        )
        if strict:
            raise ValueError(msg)
        if warnings is not None:
            warnings.append(msg)
    if "map" not in raw_model or raw_model["map"] is None:
        return {}
    raw_map = raw_model["map"]
    if not isinstance(raw_map, Mapping):
        msg = f"agent_controls.agents[{harness!r}].model.map must be an object"
        if strict:
            raise ValueError(msg)
        if warnings is not None:
            warnings.append(msg)
        return {}
    clean_map: dict[str, str] = {}
    for raw_requested, raw_target in raw_map.items():
        if not isinstance(raw_requested, str):
            msg = f"agent_controls.agents[{harness!r}].model.map keys must be strings"
            if strict:
                raise ValueError(msg)
            if warnings is not None:
                warnings.append(msg)
            continue
        try:
            clean_requested = validate_model_override(raw_requested)
        except ValueError as exc:
            msg = (
                f"agent_controls.agents[{harness!r}].model.map key "
                f"{raw_requested!r} invalid: {exc}"
            )
            if strict:
                raise ValueError(msg) from exc
            if warnings is not None:
                warnings.append(msg)
            continue
        if clean_requested in clean_map:
            msg = (
                f"agent_controls.agents[{harness!r}].model.map has duplicate key "
                f"{clean_requested!r}"
            )
            if strict:
                raise ValueError(msg)
            if warnings is not None:
                warnings.append(msg)
            continue
        if not isinstance(raw_target, str):
            msg = (
                f"agent_controls.agents[{harness!r}].model.map[{clean_requested!r}] "
                "must be a string"
            )
            if strict:
                raise ValueError(msg)
            if warnings is not None:
                warnings.append(msg)
            continue
        try:
            clean_target = validate_model_override(raw_target)
        except ValueError as exc:
            msg = (
                f"agent_controls.agents[{harness!r}].model.map[{clean_requested!r}] invalid: {exc}"
            )
            if strict:
                raise ValueError(msg) from exc
            if warnings is not None:
                warnings.append(msg)
            continue
        if clean_target != clean_requested:
            clean_map[clean_requested] = clean_target
    sources_by_identity: dict[str, list[str]] = {}
    for requested in clean_map:
        sources_by_identity.setdefault(_model_identity(requested, provider_groups), []).append(
            requested
        )

    def _next_mapped_source(candidate: str, current_requested: str) -> str | None:
        if candidate in clean_map:
            return candidate
        if not provider_groups:
            return None
        matches = [
            src
            for src in sources_by_identity.get(_model_identity(candidate, provider_groups), ())
            if src != current_requested
        ]
        return matches[0] if matches else None

    chained = []
    for requested, target in clean_map.items():
        next_source = _next_mapped_source(target, requested)
        if next_source is not None:
            chained.append((requested, target, next_source))
    if chained:
        if strict:
            requested, target, next_source = chained[0]
            seen = {requested, next_source}
            cursor_source: str | None = next_source
            is_cycle = False
            while cursor_source is not None:
                cursor_target = clean_map.get(cursor_source)
                if cursor_target is None:
                    break
                hop_source = _next_mapped_source(cursor_target, cursor_source)
                if hop_source is None:
                    break
                if hop_source in seen:
                    is_cycle = True
                    break
                seen.add(hop_source)
                cursor_source = hop_source
            subject = f"{target} (alias of {next_source})" if next_source != target else target
            if is_cycle:
                raise ValueError(
                    f"{subject} is itself mapped and forms a cycle with {requested}; "
                    f"map {requested} straight to the final model"
                )
            raise ValueError(
                f"{subject} is itself mapped; map {requested} straight to the final model"
            )
        for requested, target, _next_source in chained:
            clean_map.pop(requested, None)
            if warnings is not None:
                warnings.append(
                    f"Ignored chained agent_controls.agents[{harness!r}].model.map"
                    f"[{requested!r}] -> {target!r}."
                )
    return clean_map


def _validate_agent_model_section(
    harness: str,
    raw_model: object,
    *,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    clean_map = _extract_valid_model_map(
        raw_model,
        harness=harness,
        warnings=None,
        strict=True,
        provider_groups=provider_groups,
    )
    return {"map": clean_map} if clean_map else {}


def _is_valid_launch_args(value: object, path: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{path} must be a list of strings")
    if len(value) > 32:
        raise ValueError(f"{path} exceeds 32 arguments")
    cleaned: list[str] = []
    for index, arg in enumerate(value):
        if not isinstance(arg, str) or not arg:
            raise ValueError(f"{path}[{index}] must be a non-empty string")
        if arg == "--":
            raise ValueError(f"{path} cannot contain a bare '--' separator")
        if "\x00" in arg or "\n" in arg or "\r" in arg:
            raise ValueError(f"{path}[{index}] contains forbidden control characters")
        cleaned.append(arg)
    return cleaned


def _known_builtin_entries_for_validation(harness: str) -> set[str]:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.session_default_modes import BUILTIN_SESSION_MODES

    modes = BUILTIN_SESSION_MODES.get(harness)
    if (
        modes is not None
        and modes.permission is not None
        and modes.permission.options != "per-model"
    ):
        ids = {option.value for option in modes.permission.options}
        if harness == "codex-native":
            ids.add("bypass")
        return ids
    if harness in PERMISSION_LAUNCH_ARGS:
        return set(PERMISSION_LAUNCH_ARGS[harness])
    return set()


def validate_agent_controls(
    document: object,
    *,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """Strictly validate an ``agent_controls`` document before saving.

    Raises ``ValueError`` naming the offending key on structural violations.
    """
    if not isinstance(document, dict):
        raise ValueError("agent_controls must be a JSON object")
    unknown_top = set(document) - {"version", "tiers", "agents", "failures"}
    if unknown_top:
        raise ValueError(f"agent_controls has unknown key {sorted(unknown_top)[0]!r}")
    version = document.get("version", AGENT_CONTROLS_VERSION)
    if type(version) is not int or version != AGENT_CONTROLS_VERSION:
        raise ValueError("agent_controls.version must be 1")

    validated: dict[str, Any] = {"version": AGENT_CONTROLS_VERSION}

    all_tier_ids: set[str] = set(BUILTIN_COMPOSITE_TIERS)
    raw_tiers = document.get("tiers")
    if raw_tiers is not None:
        if not isinstance(raw_tiers, dict):
            raise ValueError("agent_controls.tiers must be an object")
        user_tier_count = sum(1 for key in raw_tiers if key not in BUILTIN_COMPOSITE_TIERS)
        if user_tier_count > MAX_USER_TIERS:
            raise ValueError(
                f"agent_controls.tiers exceeds the limit of {MAX_USER_TIERS} custom tiers"
            )
        clean_tiers: dict[str, Any] = {}
        for tier_id, tier_spec in raw_tiers.items():
            if not isinstance(tier_id, str) or not _ID_RE.fullmatch(tier_id):
                raise ValueError(f"agent_controls.tiers[{tier_id!r}] has an invalid tier id")
            if not isinstance(tier_spec, dict):
                raise ValueError(f"agent_controls.tiers[{tier_id!r}] must be an object")
            unknown_tier = set(tier_spec) - {"label", "answerer", "agents"}
            if unknown_tier:
                bad_key = sorted(unknown_tier)[0]
                raise ValueError(f"agent_controls.tiers[{tier_id!r}] has unknown key {bad_key!r}")
            clean_spec: dict[str, Any] = {}
            if "label" in tier_spec:
                label = tier_spec["label"]
                if not isinstance(label, str) or not label.strip() or len(label.strip()) > 64:
                    raise ValueError(
                        f"agent_controls.tiers[{tier_id!r}].label must be 1-64 characters"
                    )
                clean_spec["label"] = label.strip()
            if "answerer" in tier_spec:
                answerer = tier_spec["answerer"]
                if not isinstance(answerer, str) or answerer not in _ALLOWED_ANSWERERS:
                    raise ValueError(f"agent_controls.tiers[{tier_id!r}].answerer must be 'rules'")
                clean_spec["answerer"] = answerer
            if "agents" in tier_spec:
                agents = tier_spec["agents"]
                if agents == "all":
                    clean_spec["agents"] = "all"
                elif isinstance(agents, list) and all(
                    isinstance(item, str) and bool(_HARNESS_KEY_RE.fullmatch(item))
                    for item in agents
                ):
                    clean_spec["agents"] = list(dict.fromkeys(agents))
                else:
                    raise ValueError(
                        f"agent_controls.tiers[{tier_id!r}].agents must be 'all' "
                        "or a list of agent ids"
                    )
            clean_tiers[tier_id] = clean_spec
            all_tier_ids.add(tier_id)
        if clean_tiers:
            validated["tiers"] = clean_tiers

    raw_agents = document.get("agents")
    if raw_agents is not None:
        if not isinstance(raw_agents, dict):
            raise ValueError("agent_controls.agents must be an object")
        clean_agents: dict[str, Any] = {}
        for harness, agent_cfg in raw_agents.items():
            if not isinstance(harness, str) or not _HARNESS_KEY_RE.fullmatch(harness):
                raise ValueError(f"agent_controls.agents has invalid agent key {harness!r}")
            if not isinstance(agent_cfg, dict):
                raise ValueError(f"agent_controls.agents[{harness!r}] must be an object")
            unknown_agent = set(agent_cfg) - {"permission", "allow_terminals", "model", "official"}
            if unknown_agent:
                bad_key = sorted(unknown_agent)[0]
                raise ValueError(f"agent_controls.agents[{harness!r}] has unknown key {bad_key!r}")
            clean_agent: dict[str, Any] = {}
            if agent_cfg.get("official") is not None:
                from omnigent.official_permission_rules import validate_official_rules

                clean_official = validate_official_rules(
                    harness,
                    agent_cfg["official"],
                    f"agent_controls.agents[{harness!r}].official",
                )
                if clean_official:
                    clean_agent["official"] = clean_official
            raw_model = agent_cfg.get("model")
            if raw_model is not None:
                clean_model = _validate_agent_model_section(
                    harness, raw_model, provider_groups=provider_groups
                )
                if clean_model:
                    clean_agent["model"] = clean_model
            if "allow_terminals" in agent_cfg:
                allow_terminals_val = agent_cfg["allow_terminals"]
                if type(allow_terminals_val) is not bool:
                    raise ValueError(
                        f"agent_controls.agents[{harness!r}].allow_terminals must be a boolean"
                    )
                if allow_terminals_val is False:
                    clean_agent["allow_terminals"] = False
            perm = agent_cfg.get("permission")
            if perm is not None:
                if not isinstance(perm, dict):
                    raise ValueError(
                        f"agent_controls.agents[{harness!r}].permission must be an object"
                    )
                unknown_perm = set(perm) - {"entries", "hidden"}
                if unknown_perm:
                    raise ValueError(
                        f"agent_controls.agents[{harness!r}].permission has unknown key "
                        f"{sorted(unknown_perm)[0]!r}"
                    )
                clean_perm: dict[str, Any] = {}
                builtin_ids = _known_builtin_entries_for_validation(harness)
                if "entries" in perm:
                    entries = perm["entries"]
                    if not isinstance(entries, dict):
                        raise ValueError(
                            f"agent_controls.agents[{harness!r}].permission.entries "
                            "must be an object"
                        )
                    clean_entries: dict[str, Any] = {}
                    for entry_id, entry_cfg in entries.items():
                        if not isinstance(entry_id, str) or not entry_id.strip():
                            raise ValueError(
                                f"agent_controls.agents[{harness!r}].permission.entries "
                                "has empty id"
                            )
                        entry_path = (
                            f"agent_controls.agents[{harness!r}].permission.entries[{entry_id!r}]"
                        )
                        if not isinstance(entry_cfg, dict):
                            raise ValueError(f"{entry_path} must be an object")
                        is_composite_id = entry_id in all_tier_ids and not (
                            harness in PI_COMPOSITE_ALIAS_HARNESSES and entry_id == "auto"
                        )
                        if is_composite_id:
                            unknown_ec = set(entry_cfg) - {"base"}
                            if unknown_ec:
                                raise ValueError(
                                    f"{entry_path} has unknown key {sorted(unknown_ec)[0]!r}"
                                )
                            if "base" in entry_cfg:
                                base_val = entry_cfg["base"]
                                if not isinstance(base_val, str) or not base_val.strip():
                                    raise ValueError(
                                        f"{entry_path}.base must be a non-empty string"
                                    )
                                if base_val in all_tier_ids:
                                    raise ValueError(
                                        f"{entry_path}.base cannot reference a composite "
                                        f"tier {base_val!r}"
                                    )
                                if builtin_ids and base_val not in builtin_ids:
                                    raise ValueError(
                                        f"{entry_path}.base {base_val!r} is not a built-in "
                                        f"entry for {harness!r}"
                                    )
                                clean_entries[entry_id] = {"base": base_val}
                        else:
                            unknown_ec = set(entry_cfg) - {"native"}
                            if unknown_ec:
                                raise ValueError(
                                    f"{entry_path} has unknown key {sorted(unknown_ec)[0]!r}"
                                )
                            native_cfg = entry_cfg.get("native")
                            if native_cfg is not None:
                                if not isinstance(native_cfg, dict):
                                    raise ValueError(f"{entry_path}.native must be an object")
                                unknown_native = set(native_cfg) - {"mode", "launch_args"}
                                if unknown_native:
                                    raise ValueError(
                                        f"{entry_path}.native has unknown key "
                                        f"{sorted(unknown_native)[0]!r}"
                                    )
                                clean_native: dict[str, Any] = {}
                                if "mode" in native_cfg:
                                    mode_val = native_cfg["mode"]
                                    if not isinstance(mode_val, str) or not mode_val.strip():
                                        raise ValueError(
                                            f"{entry_path}.native.mode must be a non-empty string"
                                        )
                                    mode_val = mode_val.strip()
                                    if (
                                        harness in {"codex-native", "codex"}
                                        and mode_val not in _CODEX_KNOWN_PRESETS
                                    ):
                                        raise ValueError(
                                            f"{entry_path}.native.mode {mode_val!r} is not a "
                                            "Codex preset; use Launch arguments for this agent"
                                        )
                                    clean_native["mode"] = mode_val
                                if "launch_args" in native_cfg:
                                    clean_native["launch_args"] = _is_valid_launch_args(
                                        native_cfg["launch_args"],
                                        f"{entry_path}.native.launch_args",
                                    )
                                if clean_native:
                                    clean_entries[entry_id] = {"native": clean_native}
                    if clean_entries:
                        clean_perm["entries"] = clean_entries
                if "hidden" in perm:
                    hidden = perm["hidden"]
                    if not isinstance(hidden, list) or any(
                        not isinstance(item, str) or not item.strip() for item in hidden
                    ):
                        raise ValueError(
                            f"agent_controls.agents[{harness!r}].permission.hidden "
                            "must be a list of strings"
                        )
                    clean_hidden = list(dict.fromkeys(item.strip() for item in hidden))
                    if clean_hidden:
                        clean_perm["hidden"] = clean_hidden
                if clean_perm:
                    clean_agent["permission"] = clean_perm
            if clean_agent:
                clean_agents[harness] = clean_agent
        if clean_agents:
            validated["agents"] = clean_agents

    raw_failures = document.get("failures")
    if raw_failures is not None:
        if not isinstance(raw_failures, dict):
            raise ValueError("agent_controls.failures must be an object")
        clean_failures: dict[str, dict[str, dict[str, str]]] = {}
        for harness, entry_map in raw_failures.items():
            if not isinstance(harness, str) or not _HARNESS_KEY_RE.fullmatch(harness):
                raise ValueError(f"agent_controls.failures has invalid agent key {harness!r}")
            if not isinstance(entry_map, dict):
                raise ValueError(f"agent_controls.failures[{harness!r}] must be an object")
            clean_map: dict[str, dict[str, str]] = {}
            for entry_id, info in entry_map.items():
                if not isinstance(entry_id, str) or not entry_id.strip():
                    raise ValueError(f"agent_controls.failures[{harness!r}] has empty entry id")
                if not isinstance(info, dict):
                    raise ValueError(
                        f"agent_controls.failures[{harness!r}][{entry_id!r}] must be an object"
                    )
                host = info.get("host")
                date = info.get("date")
                message = info.get("message", "")
                if not isinstance(host, str) or not host or not isinstance(date, str) or not date:
                    raise ValueError(
                        f"agent_controls.failures[{harness!r}][{entry_id!r}] "
                        "requires host and date"
                    )
                if not isinstance(message, str):
                    raise ValueError(
                        f"agent_controls.failures[{harness!r}][{entry_id!r}].message "
                        "must be a string"
                    )
                clean_map[entry_id] = {
                    "host": host[:128],
                    "date": date[:32],
                    "message": message[:512],
                }
            if clean_map:
                clean_failures[harness] = clean_map
        if clean_failures:
            validated["failures"] = clean_failures

    encoded = json.dumps(
        validated, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    if len(encoded) > AGENT_CONTROLS_MAX_BYTES:
        raise ValueError(
            f"agent_controls exceeds the {AGENT_CONTROLS_MAX_BYTES // 1024} KiB limit"
        )
    return validated


def parse_agent_controls_lenient(
    raw: object,
    *,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Parse a stored ``agent_controls`` document, ignoring malformed keys with one warning."""
    empty: dict[str, Any] = {
        "version": AGENT_CONTROLS_VERSION,
        "tiers": {},
        "agents": {},
        "failures": {},
    }
    if raw is None:
        return empty, []
    warnings: list[str] = []
    if not isinstance(raw, Mapping):
        warnings.append("Ignored malformed agent_controls document; built-in defaults apply.")
        _logger.warning("Ignoring malformed agent_controls document (expected object)")
        return empty, warnings

    tiers: dict[str, dict[str, Any]] = {}
    raw_tiers = raw.get("tiers")
    if raw_tiers is not None:
        if not isinstance(raw_tiers, Mapping):
            warnings.append("Ignored malformed agent_controls.tiers.")
        else:
            for tier_id, spec in raw_tiers.items():
                if (
                    not isinstance(tier_id, str)
                    or not _ID_RE.fullmatch(tier_id)
                    or not isinstance(spec, Mapping)
                ):
                    warnings.append(f"Ignored malformed tier {tier_id!r}.")
                    continue
                parsed_spec: dict[str, Any] = {}
                if isinstance(spec.get("label"), str) and spec["label"].strip():
                    parsed_spec["label"] = spec["label"].strip()[:64]
                raw_answerer = spec.get("answerer")
                if isinstance(raw_answerer, str) and raw_answerer in _ALLOWED_ANSWERERS:
                    parsed_spec["answerer"] = raw_answerer
                elif "answerer" in spec:
                    warnings.append(f"Ignored unsupported answerer on tier {tier_id!r}.")
                agents_val = spec.get("agents")
                if agents_val == "all":
                    parsed_spec["agents"] = "all"
                elif isinstance(agents_val, list) and all(isinstance(a, str) for a in agents_val):
                    parsed_spec["agents"] = list(dict.fromkeys(agents_val))
                tiers[tier_id] = parsed_spec

    agents: dict[str, dict[str, Any]] = {}
    raw_agents = raw.get("agents")
    if raw_agents is not None:
        if not isinstance(raw_agents, Mapping):
            warnings.append("Ignored malformed agent_controls.agents.")
        else:
            for harness, cfg in raw_agents.items():
                if not isinstance(harness, str) or not isinstance(cfg, Mapping):
                    warnings.append(f"Ignored malformed agent entry {harness!r}.")
                    continue
                parsed_agent: dict[str, Any] = {}
                if "allow_terminals" in cfg:
                    raw_allow = cfg.get("allow_terminals")
                    if type(raw_allow) is bool:
                        if raw_allow is False:
                            parsed_agent["allow_terminals"] = False
                    else:
                        warnings.append(f"Ignored malformed allow_terminals on {harness!r}.")
                perm = cfg.get("permission")
                if isinstance(perm, Mapping):
                    parsed_perm: dict[str, Any] = {}
                    if isinstance(perm.get("entries"), Mapping):
                        parsed_entries: dict[str, dict[str, Any]] = {}
                        for entry_id, entry_cfg in perm["entries"].items():
                            if (
                                not isinstance(entry_id, str)
                                or not entry_id
                                or not isinstance(entry_cfg, Mapping)
                            ):
                                warnings.append(
                                    f"Ignored malformed permission entry {entry_id!r} "
                                    f"on {harness!r}."
                                )
                                continue
                            clean_ec: dict[str, Any] = {}
                            if (
                                isinstance(entry_cfg.get("base"), str)
                                and entry_cfg["base"].strip()
                            ):
                                clean_ec["base"] = entry_cfg["base"].strip()
                            if isinstance(entry_cfg.get("native"), Mapping):
                                native_in = entry_cfg["native"]
                                clean_native: dict[str, Any] = {}
                                if (
                                    isinstance(native_in.get("mode"), str)
                                    and native_in["mode"].strip()
                                ):
                                    clean_native["mode"] = native_in["mode"].strip()
                                if isinstance(native_in.get("launch_args"), list) and all(
                                    isinstance(a, str) and a and a != "--"
                                    for a in native_in["launch_args"]
                                ):
                                    clean_native["launch_args"] = list(native_in["launch_args"])
                                if clean_native:
                                    clean_ec["native"] = clean_native
                            if clean_ec:
                                parsed_entries[entry_id] = clean_ec
                        if parsed_entries:
                            parsed_perm["entries"] = parsed_entries
                    if isinstance(perm.get("hidden"), list):
                        hidden_list = [
                            h for h in perm["hidden"] if isinstance(h, str) and h.strip()
                        ]
                        if hidden_list:
                            parsed_perm["hidden"] = list(dict.fromkeys(hidden_list))
                    if parsed_perm:
                        parsed_agent["permission"] = parsed_perm
                if "official" in cfg:
                    from omnigent.official_permission_rules import parse_official_rules_lenient

                    parsed_official = parse_official_rules_lenient(harness, cfg.get("official"))
                    if parsed_official is not None:
                        parsed_agent["official"] = parsed_official
                    elif cfg.get("official"):
                        warnings.append(f"Ignored malformed official rules on {harness!r}.")
                if "model" in cfg:
                    parsed_model_map = _extract_valid_model_map(
                        cfg.get("model"),
                        harness=harness,
                        warnings=warnings,
                        strict=False,
                        provider_groups=provider_groups,
                    )
                    if parsed_model_map:
                        parsed_agent["model"] = {"map": parsed_model_map}
                if parsed_agent:
                    agents[harness] = parsed_agent

    failures: dict[str, dict[str, dict[str, str]]] = {}
    raw_failures = raw.get("failures")
    if isinstance(raw_failures, Mapping):
        for harness, entry_map in raw_failures.items():
            if not isinstance(harness, str) or not isinstance(entry_map, Mapping):
                continue
            parsed_map: dict[str, dict[str, str]] = {}
            for entry_id, info in entry_map.items():
                if (
                    isinstance(entry_id, str)
                    and isinstance(info, Mapping)
                    and isinstance(info.get("host"), str)
                    and isinstance(info.get("date"), str)
                ):
                    raw_msg = info.get("message")
                    parsed_map[entry_id] = {
                        "host": str(info["host"]),
                        "date": str(info["date"]),
                        "message": raw_msg if isinstance(raw_msg, str) else "",
                    }
            if parsed_map:
                failures[harness] = parsed_map

    if warnings:
        _logger.warning("agent_controls lenient parse warnings: %s", "; ".join(warnings))
    return {
        "version": AGENT_CONTROLS_VERSION,
        "tiers": tiers,
        "agents": agents,
        "failures": failures,
    }, warnings


def _split_flag_token(arg: str, next_arg: str | None) -> tuple[str, str | None, int]:
    """Split ``--flag=value`` or ``--flag value`` into ``(flag, value, consumed_count)``."""
    if "=" in arg:
        flag, val = arg.split("=", 1)
        return flag, val, 1
    return arg, next_arg, 2 if next_arg is not None else 1


def _infer_stance_from_launch_args(
    args: Sequence[str], fallback: str, *, harness: str = ""
) -> str:
    """Infer permission stance from explicit CLI launch arguments.

    Scans every argument (including ``--flag=value``, short aliases, and Codex
    ``-c``/``--config`` overrides) and returns the widest proven stance. Returns
    ``"unknown"`` whenever an argument's permission effect cannot be proven so
    neither automatic fallback nor delegated creates can assume a narrower stance.
    """
    arg_list = list(args)
    if not arg_list:
        return fallback

    if harness in {"codex-native", "codex"}:
        sandbox_stance: str | None = None
        approval_stance: str | None = None
        reviewer_stance: str | None = None
        idx = 0
        while idx < len(arg_list):
            arg = arg_list[idx]
            next_arg = arg_list[idx + 1] if idx + 1 < len(arg_list) else None
            if arg in {"--dangerously-bypass-approvals-and-sandbox", "--yolo"}:
                sandbox_stance = "full-access"
                approval_stance = "full-access"
                idx += 1
                continue
            if arg == "--approve-for-me":
                reviewer_stance = "automatic"
                idx += 1
                continue
            if arg in {"--sandbox", "-s"} or arg.startswith(("--sandbox=", "-s=")):
                _flag, val, step = _split_flag_token(arg, next_arg)
                if val == "danger-full-access":
                    sandbox_stance = "full-access"
                elif val == "read-only":
                    sandbox_stance = "read-only"
                elif val == "workspace-write":
                    sandbox_stance = "manual"
                else:
                    return "unknown"
                idx += step
                continue
            if arg in {"--ask-for-approval", "-a"} or arg.startswith(
                ("--ask-for-approval=", "-a=")
            ):
                _flag, val, step = _split_flag_token(arg, next_arg)
                if val == "never":
                    approval_stance = "full-access"
                elif val in {"untrusted", "on-request", "on-failure"}:
                    approval_stance = "manual"
                else:
                    return "unknown"
                idx += step
                continue
            if arg in {"--config", "-c"} or arg.startswith(("--config=", "-c=")):
                _flag, val, step = _split_flag_token(arg, next_arg)
                if not isinstance(val, str) or "=" not in val:
                    return "unknown"
                key, _, cfg_val = val.partition("=")
                cfg_val = cfg_val.strip().strip('"').strip("'")
                if key == "approval_policy":
                    if cfg_val == "never":
                        approval_stance = "full-access"
                    elif cfg_val in {"untrusted", "on-request", "on-failure"}:
                        approval_stance = "manual"
                    else:
                        return "unknown"
                elif key == "sandbox_mode":
                    if cfg_val == "danger-full-access":
                        sandbox_stance = "full-access"
                    elif cfg_val == "read-only":
                        sandbox_stance = "read-only"
                    elif cfg_val == "workspace-write":
                        sandbox_stance = "manual"
                    else:
                        return "unknown"
                elif key == "approvals_reviewer" and cfg_val == "auto_review":
                    reviewer_stance = "automatic"
                else:
                    return "unknown"
                idx += step
                continue
            return "unknown"
        if sandbox_stance is None and approval_stance is None and reviewer_stance is None:
            return "unknown"
        if sandbox_stance == "full-access" or approval_stance == "full-access":
            return "full-access"
        # Read-only sandbox stays read-only even with on-request/untrusted approval.
        if sandbox_stance == "read-only":
            return "read-only"
        if reviewer_stance == "automatic":
            return "automatic"
        return sandbox_stance or approval_stance or "unknown"

    stances = []
    idx = 0
    while idx < len(arg_list):
        arg = arg_list[idx]
        next_arg = arg_list[idx + 1] if idx + 1 < len(arg_list) else None
        if arg in {
            "--dangerously-skip-permissions",
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
        }:
            stances.append("full-access")
            idx += 1
            continue
        if arg in {"--approve-for-me", "--auto-review"}:
            stances.append("automatic")
            idx += 1
            continue
        if arg == "--permission-mode" or arg.startswith("--permission-mode="):
            _flag, val, step = _split_flag_token(arg, next_arg)
            if val in {"bypassPermissions", "dangerous"}:
                stances.append("full-access")
            elif val == "dontAsk":
                stances.append("deny")
            elif val == "plan":
                stances.append("read-only")
            elif val in {"default", "normal"}:
                stances.append("manual")
            elif val in {"acceptEdits", "accept-edits"}:
                stances.append("edit-automatic")
            elif val in {"auto", "smart"}:
                stances.append("automatic")
            else:
                return "unknown"
            idx += step
            continue
        if arg == "--mode" or arg.startswith("--mode="):
            _flag, val, step = _split_flag_token(arg, next_arg)
            if val in {"plan", "ask"}:
                stances.append("read-only")
            elif val == "accept-edits":
                stances.append("edit-automatic")
            elif val == "auto":
                stances.append("automatic")
            elif val == "default":
                stances.append("manual")
            elif val == "full":
                stances.append("full-access")
            else:
                return "unknown"
            idx += step
            continue
        if arg in {"--sandbox", "-s"} or arg.startswith(("--sandbox=", "-s=")):
            _flag, val, step = _split_flag_token(arg, next_arg)
            if val == "danger-full-access":
                stances.append("full-access")
            elif val == "read-only":
                stances.append("read-only")
            elif val == "workspace-write":
                stances.append("manual")
            else:
                return "unknown"
            idx += step
            continue
        if arg in {"--ask-for-approval", "-a"} or arg.startswith(("--ask-for-approval=", "-a=")):
            _flag, val, step = _split_flag_token(arg, next_arg)
            if val == "never":
                stances.append("full-access")
            elif val in {"untrusted", "on-request", "on-failure"}:
                stances.append("manual")
            else:
                return "unknown"
            idx += step
            continue
        return "unknown"
    if not stances:
        return "unknown"
    return max(stances, key=lambda item: CONCEPT_ORDER.get(item, 99))


def is_builtin_not_wider(builtin_stance: str, custom_stance: str) -> bool:
    """Return True only if *builtin_stance* grants no more authority than *custom_stance*."""
    return CONCEPT_ORDER.get(builtin_stance, 99) <= CONCEPT_ORDER.get(custom_stance, -1)


def is_approval_skipping_entry(entry: EffectiveEntry) -> bool:
    """Authority check on the resolved stance so overrides cannot launder a skip mode."""
    from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES

    if entry.stance in {"full-access", "deny", "unknown"}:
        return True
    if entry.mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return True
    if entry.base is not None and entry.base in APPROVAL_SKIPPING_PERMISSION_MODES:
        return True
    if entry.source == "builtin" and entry.id in APPROVAL_SKIPPING_PERMISSION_MODES:
        return True
    return False


def _default_args_for_builtin(harness: str, entry_id: str) -> tuple[str, ...]:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.session_default_modes import CODEX_NATIVE_PERMISSION_DEFAULT_ARGS

    if harness == "claude-native":
        return (
            ("--permission-mode", entry_id)
            if entry_id != "default"
            else ("--permission-mode", "default")
        )
    if harness == "codex-native":
        if entry_id in CODEX_NATIVE_PERMISSION_DEFAULT_ARGS:
            return tuple(CODEX_NATIVE_PERMISSION_DEFAULT_ARGS[entry_id])
        return tuple(PERMISSION_LAUNCH_ARGS.get("codex-native", {}).get(entry_id, ()))
    if harness == "antigravity-native":
        if entry_id == "full":
            return ("--dangerously-skip-permissions",)
        if entry_id == "plan":
            return ("--mode", "plan")
        if entry_id == "accept-edits":
            return ("--mode", "accept-edits")
        if entry_id == "auto":
            return ("--mode", "auto")
        return ()
    if harness in PERMISSION_LAUNCH_ARGS:
        return tuple(PERMISSION_LAUNCH_ARGS[harness].get(entry_id, ()))
    return ()


def _default_mode_for_builtin(harness: str, entry_id: str) -> str:
    if harness == "antigravity-native" and entry_id == "ask":
        return "default"
    return entry_id


def _builtin_description(harness: str, entry_id: str) -> str:
    descriptions: dict[str, dict[str, str]] = {
        "claude-native": {
            "default": "Ask before edits and commands",
            "auto": "Claude's official Auto mode",
            "acceptEdits": "Approve workspace edits automatically",
            "plan": "Planning and read-only analysis",
            "dontAsk": "Deny unapproved tools without prompting",
            "bypassPermissions": "Bypass all permission checks",
        },
        "codex-native": {
            "ask-for-approval": "Ask before running commands outside workspace rules",
            "approve-for-me": "Codex's official Auto approval reviewer",
            "full-access": "No sandbox and no approval prompts",
            "read-only": "Read files only; approval required to edit files or access the internet",
            "bypass": "Bypass approvals and command sandbox",
        },
        "antigravity-native": {
            "ask": "Ask before each tool call",
            "plan": "Planning and read-only tools only",
            "accept-edits": "Approve workspace edits automatically; ask for other actions",
            "auto": "Antigravity's official Auto mode",
            "full": "Skip tier approvals and rules",
        },
        "pi-native": {
            "plan": "Read-only tools only; other calls are refused",
            "auto": (
                "Allow tools by default; the auto reviewer, then you, decide severe-risk calls;"
                " no OS sandbox"
            ),
            "full": "No permission checks; policies still apply",
        },
        "cursor-native": {
            "default": "Normal agent mode; prompts before running commands",
            "auto-review": "Smart Auto: auto-runs safe tool calls and prompts for the rest",
            "plan": "Read-only planning; analyzes and proposes plans, no edits",
            "ask": "Q&A style; explains and answers questions",
            "yolo": "Runs everything without prompts or safety checks",
        },
        "devin-native": {
            "normal": "Auto-approves read-only tools; prompts for anything else",
            "accept-edits": "Also auto-approves edits inside the workspace",
            "smart": "Also auto-runs actions a fast model judges safe",
            "dangerous": "Auto-approves every tool, with no prompts",
        },
    }
    if harness == "pi":
        return descriptions["pi-native"].get(entry_id, "")
    if harness == "claude-sdk":
        if entry_id == "auto":
            return "Auto-runs; a classifier blocks risky actions; pre-approves Omnigent tools"
        return descriptions["claude-native"].get(entry_id, "")
    if harness == "codex":
        return descriptions["codex-native"].get(entry_id, "")
    return descriptions.get(harness, {}).get(entry_id, "")


def _builtin_rows_for_harness(
    harness: str,
    acp_options: Sequence[Mapping[str, str]] | None = None,
) -> list[tuple[str, str, str, tuple[ModeContext, ...]]]:
    """Return ``(id, label, concept, contexts)`` built-in rows for *harness*."""
    from omnigent.acp_cli_harnesses import is_acp_harness
    from omnigent.session_default_modes import BUILTIN_SESSION_MODES

    if is_acp_harness(harness):
        rows: list[tuple[str, str, str, tuple[ModeContext, ...]]] = []
        for opt in acp_options or ():
            val = opt.get("value")
            if isinstance(val, str) and val:
                rows.append(
                    (
                        val,
                        opt.get("label") or val,
                        opt.get("concept") or "manual",
                        ("create", "default"),
                    )
                )
        return rows

    modes = BUILTIN_SESSION_MODES.get(harness)
    if (
        modes is not None
        and modes.permission is not None
        and modes.permission.options != "per-model"
    ):
        rows = [
            (option.value, option.label, option.concept, tuple(sorted(option.contexts)))
            for option in modes.permission.options
        ]
        if harness == "codex-native":
            rows.append(("bypass", "Bypass approvals & sandbox", "full-access", ("create",)))
        return rows

    if harness == "cursor-native":
        return [
            ("default", "Default", "manual", ("create", "default")),
            ("auto-review", "Auto-review", "automatic", ("create", "default")),
            ("plan", "Plan", "read-only", ("create", "default")),
            ("ask", "Ask", "read-only", ("create", "default")),
            ("yolo", "Yolo", "full-access", ("create", "default")),
        ]
    if harness == "devin-native":
        return [
            ("normal", "Normal", "manual", ("create", "default")),
            ("accept-edits", "Accept edits", "edit-automatic", ("create", "default")),
            ("smart", "Smart", "automatic", ("create", "default")),
            ("dangerous", "Dangerous", "full-access", ("create", "default")),
        ]
    return []


def compute_recipe_digest(
    *,
    tier_id: str,
    harness: str,
    base_id: str,
    answerer: str,
    base_mode: str | None,
    base_launch_args: Sequence[str] | None,
) -> str:
    """Deterministic 16-hex digest binding a composite session to the owner's recipe."""
    payload = json.dumps(
        {
            "tier": tier_id,
            "harness": harness,
            "base": base_id,
            "answerer": answerer,
            "base_mode": base_mode,
            "base_launch_args": list(base_launch_args) if base_launch_args is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def encode_permission_entry_label(entry: EffectiveEntry) -> str:
    """Encode a composite entry binding for ``omnigent.permission.entry``."""
    return json.dumps(
        {
            "tier": entry.id,
            "base": entry.base or entry.id,
            "digest": entry.recipe_digest or "",
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def decode_permission_entry_label(raw: str | None) -> dict[str, str] | None:
    """Decode ``omnigent.permission.entry`` into ``{tier, base, digest}``, or ``None``."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if (
        isinstance(parsed, dict)
        and isinstance(parsed.get("tier"), str)
        and parsed["tier"]
        and isinstance(parsed.get("base"), str)
        and parsed["base"]
        and isinstance(parsed.get("digest"), str)
    ):
        return {
            "tier": parsed["tier"],
            "base": parsed["base"],
            "digest": parsed["digest"],
        }
    return None


def _can_live_switch(
    harness: str,
    entry_id: str,
    effective_mode: str | None,
    custom_args: tuple[str, ...] | None,
    *,
    is_custom: bool,
) -> bool:
    if custom_args is not None:
        return False
    if harness in {"pi", "pi-native"}:
        return True
    if harness == "antigravity-native":
        if is_custom:
            return False
        if entry_id == "full":
            return True
        return effective_mode in _AGY_LIVE_MODES
    if harness == "claude-native":
        return effective_mode in _CLAUDE_LIVE_MODES
    if harness == "codex-native":
        if is_custom:
            return False
        return entry_id in _CODEX_LIVE_MODES
    if harness == "devin-native":
        return effective_mode in _DEVIN_LIVE_MODES
    if harness in {"claude-sdk", "codex"}:
        return True
    return False


def _effective_tiers_from_parsed(parsed: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw_tiers = parsed.get("tiers")
    parsed_tiers: Mapping[str, Any] = raw_tiers if isinstance(raw_tiers, Mapping) else {}
    merged: dict[str, dict[str, Any]] = {}
    for tier_id, defaults in BUILTIN_COMPOSITE_TIERS.items():
        override = parsed_tiers.get(tier_id, {})
        if not isinstance(override, Mapping):
            override = {}
        merged[tier_id] = {
            "id": tier_id,
            "label": override.get("label", defaults["label"]),
            "answerer": override.get("answerer", defaults["answerer"]),
            "agents": override.get("agents", defaults["agents"]),
            "builtin": True,
        }
    for tier_id, spec in parsed_tiers.items():
        if tier_id in merged or not isinstance(spec, Mapping):
            continue
        merged[tier_id] = {
            "id": tier_id,
            "label": spec.get("label", tier_id),
            "answerer": spec.get("answerer", "rules"),
            "agents": spec.get("agents", "all"),
            "builtin": False,
        }
    return merged


def effective_tiers(document: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Return all active composite tier definitions (built-in ``omni-auto`` + user tiers)."""
    parsed, _ = parse_agent_controls_lenient(document)
    return _effective_tiers_from_parsed(parsed)


def _tier_includes_harness(tier: Mapping[str, Any], harness: str) -> bool:
    if harness not in COMPOSITE_SUPPORTED_HARNESSES:
        return False
    agents = tier.get("agents", "all")
    if agents == "all":
        return True
    if not isinstance(agents, list):
        return False
    if harness in agents:
        return True
    if harness == "pi" and "pi-native" in agents:
        return True
    if harness == "pi-native" and "pi" in agents:
        return True
    return False


def _effective_controls_from_parsed(
    harness: str,
    parsed: Mapping[str, Any],
    *,
    acp_options: Sequence[Mapping[str, str]] | None = None,
) -> EffectiveControls:
    tiers = _effective_tiers_from_parsed(parsed)
    agents_map = parsed.get("agents")
    agent_cfg, lookup_key = _agent_cfg_for_harness(agents_map, harness)
    agent_perm = agent_cfg.get("permission", {}) if isinstance(agent_cfg, Mapping) else {}
    overrides = agent_perm.get("entries", {}) if isinstance(agent_perm, Mapping) else {}
    hidden_set = set(agent_perm.get("hidden", ())) if isinstance(agent_perm, Mapping) else set()
    raw_model_cfg = agent_cfg.get("model") if isinstance(agent_cfg, Mapping) else None
    raw_model_map = raw_model_cfg.get("map") if isinstance(raw_model_cfg, Mapping) else None
    model_map = (
        {k: v for k, v in raw_model_map.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_model_map, Mapping)
        else {}
    )
    failures_map = parsed.get("failures")
    harness_failures = (
        failures_map.get(lookup_key, {}) if isinstance(failures_map, Mapping) else {}
    )

    builtin_rows = _builtin_rows_for_harness(harness, acp_options=acp_options)
    known_mode_concepts: dict[str, str] = {}
    known_modes: list[dict[str, str]] = []
    for row_id, row_label, row_concept, _ in builtin_rows:
        native_mode = _default_mode_for_builtin(harness, row_id)
        known_mode_concepts[native_mode] = row_concept
        known_mode_concepts[row_id] = row_concept
        known_modes.append({"value": native_mode, "label": row_label})

    entries: list[EffectiveEntry] = []
    by_id: dict[str, EffectiveEntry] = {}
    any_custom = bool(hidden_set)

    omni_tier = tiers["omni-auto"]

    for row_id, row_label, row_concept, row_contexts in builtin_rows:
        default_mode = _default_mode_for_builtin(harness, row_id)
        default_args = _default_args_for_builtin(harness, row_id)
        entry_override = overrides.get(row_id) if isinstance(overrides, Mapping) else None
        native_override = (
            entry_override.get("native") if isinstance(entry_override, Mapping) else None
        )
        custom_mode = (
            native_override.get("mode")
            if isinstance(native_override, Mapping)
            and isinstance(native_override.get("mode"), str)
            else None
        )
        custom_args_list = (
            native_override.get("launch_args")
            if isinstance(native_override, Mapping)
            and isinstance(native_override.get("launch_args"), list)
            else None
        )
        custom_args = tuple(custom_args_list) if custom_args_list is not None else None
        is_custom = (custom_mode is not None and custom_mode != default_mode) or (
            custom_args is not None
        )
        if is_custom:
            any_custom = True

        effective_mode = custom_mode if custom_mode is not None else default_mode
        if custom_args is not None:
            stance = _infer_stance_from_launch_args(custom_args, row_concept, harness=harness)
        elif custom_mode is not None:
            stance = known_mode_concepts.get(custom_mode, "unknown")
        else:
            stance = row_concept

        live_switch = _can_live_switch(
            harness, row_id, effective_mode, custom_args, is_custom=is_custom
        )

        # Pi D4: built-in "auto" entry is displayed as "Omni auto" with id unchanged.
        is_pi_omni = (
            harness in PI_COMPOSITE_ALIAS_HARNESSES
            and row_id == "auto"
            and _tier_includes_harness(omni_tier, harness)
        )
        label = omni_tier["label"] if is_pi_omni else row_label
        concept = "omni-automatic" if is_pi_omni else row_concept
        answerer: Literal["user", "rules"] = "rules" if is_pi_omni else "user"

        marks: list[str] = []
        if custom_mode is not None and custom_mode not in known_mode_concepts:
            marks.append("unverified")
        failure_info = harness_failures.get(row_id)
        if failure_info is not None:
            marks.append("failed")
        if not live_switch:
            marks.append("start_only")

        entry = EffectiveEntry(
            id=row_id,
            label=label,
            description=_builtin_description(harness, row_id),
            concept=concept,
            contexts=row_contexts,
            mode=effective_mode,
            launch_args=custom_args,
            base=None,
            answerer=answerer,
            live_switch=live_switch,
            source="custom" if is_custom else "builtin",
            hidden=row_id in hidden_set,
            stance=stance,
            marks=tuple(marks),
            default_mode=default_mode,
            default_launch_args=default_args,
            failure=failure_info,
        )
        entries.append(entry)
        by_id[row_id] = entry

    # Append composite tiers for supported harnesses (AG gets omni-auto; Pi aliases its auto).
    if harness in COMPOSITE_SUPPORTED_HARNESSES and harness not in PI_COMPOSITE_ALIAS_HARNESSES:
        for tier_id, tier in tiers.items():
            if not _tier_includes_harness(tier, harness):
                continue
            tier_override = overrides.get(tier_id) if isinstance(overrides, Mapping) else None
            default_base = DEFAULT_COMPOSITE_BASE.get(harness, "accept-edits")
            override_base = (
                tier_override.get("base")
                if isinstance(tier_override, Mapping)
                and isinstance(tier_override.get("base"), str)
                else None
            )
            base_id = override_base if override_base in by_id else default_base
            if override_base is not None and override_base != default_base:
                any_custom = True
            base_entry = by_id.get(base_id)
            if base_entry is None:
                continue
            answerer_val: Literal["user", "rules"] = "rules"
            digest = compute_recipe_digest(
                tier_id=tier_id,
                harness=harness,
                base_id=base_entry.id,
                answerer=answerer_val,
                base_mode=base_entry.mode,
                base_launch_args=base_entry.launch_args,
            )
            # Stance is omni-automatic unless the chosen base is wider or unproven.
            if base_entry.stance == "unknown":
                composite_stance = "unknown"
            elif CONCEPT_ORDER.get(base_entry.stance, 0) > CONCEPT_ORDER["omni-automatic"]:
                composite_stance = base_entry.stance
            else:
                composite_stance = "omni-automatic"
            composite_live = (
                base_entry.live_switch
                and base_entry.source != "custom"
                and base_entry.id != "full"
            )
            c_marks: list[str] = []
            failure_info = harness_failures.get(tier_id)
            if failure_info is not None:
                c_marks.append("failed")
            if not composite_live:
                c_marks.append("start_only")
            entries.append(
                EffectiveEntry(
                    id=tier_id,
                    label=tier["label"],
                    description=(
                        f"Uses {base_entry.label} with Omnigent severe-risk rules "
                        "answering prompts"
                    ),
                    concept="omni-automatic",
                    contexts=("create", "default"),
                    mode=base_entry.mode,
                    launch_args=base_entry.launch_args,
                    base=base_entry.id,
                    answerer=answerer_val,
                    live_switch=composite_live,
                    source="composite",
                    hidden=tier_id in hidden_set,
                    stance=composite_stance,
                    marks=tuple(c_marks),
                    default_mode=base_entry.default_mode,
                    default_launch_args=base_entry.default_launch_args,
                    recipe_digest=digest,
                    failure=failure_info,
                )
            )

    return EffectiveControls(
        harness=harness,
        entries=tuple(entries),
        customized=any_custom,
        known_modes=tuple(known_modes),
        model_map=MappingProxyType(model_map),
    )


def effective_controls(
    harness: str,
    document: Mapping[str, Any] | None = None,
    *,
    acp_options: Sequence[Mapping[str, str]] | None = None,
    builtin_only: bool = False,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> EffectiveControls:
    """Resolve effective permission entries for *harness* by overlaying *document* on built-ins."""
    if builtin_only:
        parsed: dict[str, Any] = {
            "version": AGENT_CONTROLS_VERSION,
            "tiers": {},
            "agents": {},
            "failures": {},
        }
    else:
        parsed, _ = parse_agent_controls_lenient(document, provider_groups=provider_groups)
    return _effective_controls_from_parsed(harness, parsed, acp_options=acp_options)


def agy_native_args_for_entry(
    entry: EffectiveEntry, *, supports_auto: bool | None = None
) -> list[str]:
    """Compute concrete agy CLI flags for an ``antigravity-native`` entry."""
    from omnigent.harnesses.antigravity_native.bridge import agy_tier_launch_args

    if entry.launch_args is not None:
        return list(entry.launch_args)
    target_tier = entry.base if entry.source == "composite" and entry.base else entry.id
    if entry.mode is not None and entry.mode != entry.default_mode:
        if entry.mode == "full":
            return ["--dangerously-skip-permissions"]
        if entry.mode in {"default", "ask"}:
            return []
        return ["--mode", entry.mode]
    return agy_tier_launch_args(target_tier, supports_auto=supports_auto)


def encode_agy_stamped_setting(
    entry: EffectiveEntry,
    *,
    base_tier: str,
    launch_args: Sequence[str] | None,
) -> str:
    """Serialize server-resolved AG native setting for both hosted runner and attached CLI."""
    payload: dict[str, Any] = {
        "entry": entry.id,
        "tier": base_tier,
        "mode": entry.mode,
        "customized": entry.source == "custom",
    }
    if entry.source == "custom" or entry.source == "composite":
        payload["launch_args"] = list(launch_args) if launch_args is not None else None
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def decode_agy_stamped_setting(labels: Mapping[str, object] | None) -> dict[str, Any] | None:
    """Read the server-stamped AG permission setting label, or ``None`` if absent/invalid."""
    if not labels:
        return None
    raw = labels.get(AGY_STAMPED_SETTING_LABEL_KEY)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def agy_launch_args_for_session(
    labels: Mapping[str, object] | None,
    launch_args: Sequence[str],
    *,
    supports_auto: bool | None = None,
) -> list[str]:
    """Resolve agy CLI flags, consuming the server-stamped setting once when present."""
    from omnigent.harnesses.antigravity_native.bridge import (
        agy_tier_launch_args,
        resolve_agy_permission_tier,
    )

    stamped = decode_agy_stamped_setting(labels)
    if stamped is not None:
        stamped_args = stamped.get("launch_args")
        if isinstance(stamped_args, list) and all(isinstance(a, str) for a in stamped_args):
            return list(stamped_args)
        mode = stamped.get("mode")
        if stamped.get("customized") is True and isinstance(mode, str) and mode:
            if mode == "full":
                return ["--dangerously-skip-permissions"]
            if mode in {"default", "ask"}:
                return []
            return ["--mode", mode]
        stamped_tier = stamped.get("tier")
        if isinstance(stamped_tier, str):
            return agy_tier_launch_args(stamped_tier, supports_auto=supports_auto)
    tier = resolve_agy_permission_tier(labels, launch_args)
    return agy_tier_launch_args(tier, supports_auto=supports_auto)


def build_launch_fallback_plan(harness: str, entry: EffectiveEntry) -> dict[str, Any] | None:
    """Build the single-retry fallback plan when a customised setting is in effect.

    Covers both directly customised entries and composites over a customised base.
    Retries with the built-in value only when the built-in stance is no wider
    than the custom row's proven stance; otherwise falls back to the agent's own
    default stance (no permission flags), which asks.
    """
    is_custom_composite = entry.source == "composite" and (
        entry.launch_args is not None
        or (entry.mode is not None and entry.mode != entry.default_mode)
    )
    if entry.source != "custom" and not is_custom_composite:
        return None
    lookup_id = entry.base if is_custom_composite and entry.base else entry.id
    builtin_entry = effective_controls(harness, None, builtin_only=True).entry_for(lookup_id)
    if builtin_entry is None:
        return {
            "harness": harness,
            "entry": entry.id,
            "strategy": "default_stance",
            "fallback_args": [],
            "fallback_tier": "ask" if harness == "antigravity-native" else None,
        }
    # For a composite with a customized base, compare against the actual native base stance
    # (never omni-automatic) so e.g. a customized Plan base never widens to built-in Accept edits.
    effective_native_stance = entry.stance
    if is_custom_composite:
        if entry.launch_args is not None:
            effective_native_stance = _infer_stance_from_launch_args(
                entry.launch_args, "unknown", harness=harness
            )
        elif entry.mode is not None:
            mode_entry = effective_controls(harness, None, builtin_only=True).entry_for(entry.mode)
            effective_native_stance = mode_entry.stance if mode_entry is not None else "unknown"
    if is_builtin_not_wider(builtin_entry.stance, effective_native_stance):
        fallback_args = list(builtin_entry.default_launch_args or ())
        return {
            "harness": harness,
            "entry": entry.id,
            "strategy": "builtin",
            "fallback_args": fallback_args,
            "fallback_tier": builtin_entry.id if harness == "antigravity-native" else None,
        }
    return {
        "harness": harness,
        "entry": entry.id,
        "strategy": "default_stance",
        "fallback_args": [],
        "fallback_tier": "ask" if harness == "antigravity-native" else None,
    }


def decode_launch_fallback_plan(labels: Mapping[str, object] | None) -> dict[str, Any] | None:
    if not labels:
        return None
    raw = labels.get(PERMISSION_FALLBACK_LABEL_KEY)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("entry"), str):
        return parsed
    return None


def replace_claude_permission_args(
    args: Sequence[str],
    replacement: Sequence[str],
) -> list[str]:
    """Strip Claude permission CLI flags from *args* and append *replacement*."""
    cleaned: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--dangerously-skip-permissions":
            idx += 1
            continue
        if token == "--permission-mode":
            idx += 2
            continue
        if token.startswith("--permission-mode="):
            idx += 1
            continue
        cleaned.append(token)
        idx += 1
    cleaned.extend(replacement)
    return cleaned


def replace_codex_permission_args(
    args: Sequence[str],
    replacement: Sequence[str],
) -> list[str]:
    """Strip Codex permission/sandbox CLI flags and config overrides, then append *replacement*."""
    perm_cfg_keys = {"approval_policy", "sandbox_mode", "approvals_reviewer"}
    cleaned: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token in {"--dangerously-bypass-approvals-and-sandbox", "--yolo", "--approve-for-me"}:
            idx += 1
            continue
        if token in {"--sandbox", "-s", "--ask-for-approval", "-a"}:
            idx += 2
            continue
        if token.startswith(("--sandbox=", "-s=", "--ask-for-approval=", "-a=")):
            idx += 1
            continue
        if token in {"--config", "-c"} and idx + 1 < len(args):
            key = args[idx + 1].partition("=")[0].strip()
            if key in perm_cfg_keys:
                idx += 2
                continue
        if token.startswith(("--config=", "-c=")):
            key = token.split("=", 1)[1].partition("=")[0].strip()
            if key in perm_cfg_keys:
                idx += 1
                continue
        cleaned.append(token)
        idx += 1
    cleaned.extend(replacement)
    return cleaned


@dataclass(frozen=True)
class SevereFloorAsk:
    """Typed severe-floor ASK emitted for an omni-automatic AG native prompt."""

    tier_id: str
    base_tier: str
    recipe_digest: str
    tier_revision: int
    concept: str
    command: str
    action_description: str | None = None


@dataclass(frozen=True)
class NativePermissionVerdict:
    """Typed outcome of :func:`answer_native_permission`."""

    decision: Literal["allow_once", "ask_severe_floor", "ask_user"]
    reason: str
    severe_floor_ask: SevereFloorAsk | None = None


def answer_native_permission(
    conversation: Any,
    owner_document: Mapping[str, Any] | None,
    params: Any,
) -> NativePermissionVerdict:
    """Decide whether a composite tier's ``rules`` answerer handles an AG prompt.

    Returns ``NativePermissionVerdict("allow_once", reason)`` only when EVERY
    condition holds:
    - session carries a valid ``omnigent.permission.entry`` composite label;
    - owner's current ``agent_controls`` has that composite with ``answerer == "rules"``,
      same ``base``, and matching ``recipe_digest``;
    - session has a confirmed ``ready`` native permission state matching ``base``
      (never answering before launch confirmation or during ``switching``/``blocked``);
    - the prompt matches AG native's strict positive list (form-mode, no url, no
      ``ask_user_question``, empty/absent ``requestedSchema``, ``agy_permission``
      command run with string target);
    - Omnigent's fixed risk rules with the narrow severe floor do not flag it
      (unclassifiable or errored commands fall back to ``ask_user``).

    When the severe floor matches on an ``omni-automatic`` composite entry, returns
    ``NativePermissionVerdict("ask_severe_floor", "severe_floor_match", SevereFloorAsk(...))``
    so the AG hook route can send it to the central reviewer when the bridge echoes
    the WAITING step id.
    """
    from omnigent.server.permission_tiers import (
        PERMISSION_STATE_LABEL_KEY,
        read_permission_state,
    )

    labels: Mapping[str, str] = getattr(conversation, "labels", None) or {}
    entry_binding = decode_permission_entry_label(labels.get(PERMISSION_ENTRY_LABEL_KEY))
    if entry_binding is None:
        return NativePermissionVerdict("ask_user", "no_composite_entry")

    tier_id = entry_binding["tier"]
    bound_base = entry_binding["base"]
    bound_digest = entry_binding["digest"]

    controls = effective_controls("antigravity-native", owner_document)
    entry = controls.entry_for(tier_id)
    if (
        entry is None
        or entry.source != "composite"
        or entry.answerer != "rules"
        or entry.base != bound_base
    ):
        return NativePermissionVerdict("ask_user", "composite_recipe_changed")
    if not bound_digest or entry.recipe_digest != bound_digest:
        return NativePermissionVerdict("ask_user", "recipe_digest_mismatch")

    raw_state_label = labels.get(PERMISSION_STATE_LABEL_KEY)
    if not isinstance(raw_state_label, str) or not raw_state_label:
        return NativePermissionVerdict("ask_user", "base_not_confirmed")
    try:
        parsed_state_obj = json.loads(raw_state_label)
    except ValueError:
        return NativePermissionVerdict("ask_user", "base_not_confirmed")
    if not isinstance(parsed_state_obj, dict) or parsed_state_obj.get("status") != "ready":
        return NativePermissionVerdict("ask_user", "base_not_confirmed")
    raw_revision = parsed_state_obj.get("revision")
    if type(raw_revision) is not int or raw_revision < 1:
        return NativePermissionVerdict("ask_user", "base_not_confirmed")
    confirmed_state = read_permission_state(labels, harness="antigravity-native")
    if confirmed_state.status != "ready" or confirmed_state.revision != raw_revision:
        return NativePermissionVerdict("ask_user", "base_not_confirmed")
    if confirmed_state.tier != bound_base:
        return NativePermissionVerdict("ask_user", "confirmed_base_mismatch")

    # Strict positive list: AG native form-mode command permission requests only.
    params_dict = params.model_dump() if hasattr(params, "model_dump") else dict(params)
    if params_dict.get("mode") != "form":
        return NativePermissionVerdict("ask_user", "non_form_elicitation")
    if params_dict.get("url"):
        return NativePermissionVerdict("ask_user", "url_elicitation")
    if params_dict.get("ask_user_question"):
        return NativePermissionVerdict("ask_user", "structured_question")
    schema = params_dict.get("requestedSchema")
    if schema is not None and (not isinstance(schema, Mapping) or len(schema) > 0):
        return NativePermissionVerdict("ask_user", "structured_schema")
    if (
        params_dict.get("phase") != "agy_permission"
        or params_dict.get("policy_name") != "agy_native_permission"
    ):
        return NativePermissionVerdict("ask_user", "not_agy_permission")

    spec = params_dict.get("permission_spec")
    if not isinstance(spec, Mapping):
        return NativePermissionVerdict("ask_user", "missing_permission_spec")
    resource = spec.get("resource")
    if not isinstance(resource, Mapping) or resource.get("action") != "command":
        return NativePermissionVerdict("ask_user", "non_command_permission")
    command = resource.get("target")
    if not isinstance(command, str):
        return NativePermissionVerdict("ask_user", "missing_command_target")
    if not command.strip():
        _logger.warning(
            "omni-auto decision=ask_user reason=unclassifiable_command session=%s tier=%s",
            getattr(conversation, "id", ""),
            tier_id,
        )
        return NativePermissionVerdict("ask_user", "unclassifiable_command")

    from omnigent.server.child_approvals import auto_floor_decision

    try:
        asks, relaxed = auto_floor_decision(command, raise_on_error=True)
    except Exception:
        _logger.warning(
            "omni-auto decision=ask_user reason=evaluator_error session=%s tier=%s",
            getattr(conversation, "id", ""),
            tier_id,
            exc_info=True,
        )
        return NativePermissionVerdict("ask_user", "evaluator_error")
    if asks:
        raw_description = spec.get("actionDescription")
        action_description = (
            raw_description if isinstance(raw_description, str) and raw_description else None
        )
        if entry.concept == "omni-automatic":
            _logger.info(
                "omni-auto decision=ask_severe_floor reason=severe_floor_match session=%s tier=%s",
                getattr(conversation, "id", ""),
                tier_id,
            )
            return NativePermissionVerdict(
                "ask_severe_floor",
                "severe_floor_match",
                SevereFloorAsk(
                    tier_id=tier_id,
                    base_tier=bound_base,
                    recipe_digest=bound_digest,
                    tier_revision=confirmed_state.revision,
                    concept=entry.concept,
                    command=command,
                    action_description=action_description,
                ),
            )
        _logger.info(
            "omni-auto decision=ask_user reason=severe_floor_match session=%s tier=%s",
            getattr(conversation, "id", ""),
            tier_id,
        )
        return NativePermissionVerdict("ask_user", "severe_floor_match")

    _logger.info(
        "omni-auto decision=allow_once reason=rules_allowed_once session=%s tier=%s relaxed=%r",
        getattr(conversation, "id", ""),
        tier_id,
        relaxed,
    )
    return NativePermissionVerdict("allow_once", "rules_allowed_once")


def _canonical_harness_key(harness: str | None) -> str | None:
    if not isinstance(harness, str) or not harness.strip():
        return None
    raw = harness.strip()
    if raw.startswith("acp:"):
        return raw
    from omnigent.harness_aliases import canonicalize_harness

    return canonicalize_harness(raw) or raw


def allow_terminals_for_agent(
    harness: str | None,
    document: Mapping[str, Any] | None,
) -> bool:
    """Return whether *harness* is allowed to use Omnigent terminal tools (default on)."""
    key = _canonical_harness_key(harness)
    if key is None or document is None:
        return True
    parsed, _ = parse_agent_controls_lenient(document)
    agents_map = parsed.get("agents")
    if not isinstance(agents_map, Mapping):
        return True
    entry = agents_map.get(key)
    if not isinstance(entry, Mapping) and isinstance(harness, str):
        entry = agents_map.get(harness)
    if not isinstance(entry, Mapping):
        return True
    return entry.get("allow_terminals") is not False


def terminal_tools_disabled_message(harness: str | None = None) -> str:
    """Return a clear refusal when terminal tools are disabled for an agent."""
    target = f" ({harness})" if isinstance(harness, str) and harness else ""
    return (
        f"Terminal tools are disabled for this agent{target}. "
        "Enable 'Allow terminal use' in Settings -> Agents to use them."
    )


def _official_rules_kind(harness: str) -> str | None:
    """Name the vendor rule text an agent passes through, or ``None``."""
    from omnigent.official_permission_rules import (
        CLAUDE_AUTO_MODE_HARNESSES,
        CODEX_AUTO_REVIEW_HARNESSES,
    )

    if harness in CLAUDE_AUTO_MODE_HARNESSES:
        return "claude_auto_mode"
    if harness in CODEX_AUTO_REVIEW_HARNESSES:
        return "codex_auto_review"
    return None


def agent_controls_snapshot(
    document: Mapping[str, Any] | None,
    *,
    unreadable: bool = False,
    provider_groups: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """Build the JSON response payload for ``GET /v1/agent-controls``."""
    parsed, warnings = parse_agent_controls_lenient(
        None if unreadable else document,
        provider_groups=provider_groups,
    )
    tiers = _effective_tiers_from_parsed(parsed)
    target_harnesses = [
        "antigravity-native",
        "pi-native",
        "pi",
        "claude-native",
        "claude-sdk",
        "codex-native",
        "codex",
        "cursor-native",
        "devin-native",
    ]
    for harness in parsed["agents"]:
        if harness not in target_harnesses:
            target_harnesses.append(harness)

    agents_payload: dict[str, Any] = {}
    failures_doc = parsed.get("failures")
    for harness in target_harnesses:
        eff = _effective_controls_from_parsed(harness, parsed)
        agent_cfg, lookup_key = _agent_cfg_for_harness(parsed["agents"], harness)
        allow_terminals = (
            agent_cfg.get("allow_terminals") is not False
            if isinstance(agent_cfg, Mapping)
            else True
        )
        harness_failures = (
            failures_doc.get(lookup_key, {}) if isinstance(failures_doc, Mapping) else {}
        )
        model_failures = {
            entry_id[len("model:") :]: dict(info)
            for entry_id, info in harness_failures.items()
            if isinstance(entry_id, str)
            and entry_id.startswith("model:")
            and entry_id[len("model:") :] in eff.model_map
            and isinstance(info, Mapping)
        }
        agents_payload[harness] = {
            "harness": harness,
            "customized": eff.customized,
            "allow_terminals": allow_terminals,
            "supports_composite": harness in COMPOSITE_SUPPORTED_HARNESSES,
            "composite_relabel_only": harness in PI_COMPOSITE_ALIAS_HARNESSES,
            "known_modes": list(eff.known_modes),
            "entries": [entry.as_dict() for entry in eff.entries],
            "model_map": dict(eff.model_map),
            "model_customized": bool(eff.model_map),
            "model_failures": model_failures,
            "official_rules": _official_rules_kind(harness),
        }

    tiers_payload = {
        tier_id: {
            **spec,
            "supported_agents": (
                sorted(COMPOSITE_SUPPORTED_HARNESSES)
                if tier_id == "omni-auto"
                else ["antigravity-native"]
            ),
        }
        for tier_id, spec in tiers.items()
    }
    payload: dict[str, Any] = {
        "version": AGENT_CONTROLS_VERSION,
        "unreadable": unreadable,
        "warnings": warnings,
        "document": {} if unreadable else parsed,
        "tiers": tiers_payload,
        "agents": agents_payload,
    }
    if provider_groups:
        payload["provider_aliases"] = {
            name: sorted(group) for name, group in sorted(provider_groups.items())
        }
    return payload


def effective_permission_concept(
    harness: str | None,
    tier: str,
    document: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the effective permission concept (e.g. ``omni-automatic``) for *harness* + *tier*."""
    if not harness or not tier:
        return None
    entry = effective_controls(harness, document).entry_for(tier)
    return entry.concept if entry is not None else None
