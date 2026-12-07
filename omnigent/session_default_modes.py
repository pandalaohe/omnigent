"""Declared session modes and their launch-time application."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from omnigent.agent_controls import (
    AGY_STAMPED_SETTING_LABEL_KEY,
    PERMISSION_ENTRY_LABEL_KEY,
    PERMISSION_FALLBACK_LABEL_KEY,
    EffectiveEntry,
    agy_native_args_for_entry,
    build_launch_fallback_plan,
    effective_controls,
    encode_agy_stamped_setting,
    encode_permission_entry_label,
)
from omnigent.codex_approval_modes import CODEX_NATIVE_PERMISSION_PRESETS
from omnigent.harness_capabilities import ModeContext, ModeOption, ModeSet, SessionModes
from omnigent.permission_tiers import (
    NON_FULL_TIERS,
    PERMISSION_TIERS,
    PI_PERMISSION_MODES,
    PermissionTier,
    normalize_pi_mode,
)
from omnigent.sdk_permission_modes import (
    ACP_SESSION_MODE_LABEL_KEY,
    ACP_SESSION_MODE_SELECTION_LABEL_KEY,
    CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY,
    CODEX_SDK_APPROVAL_MODE_LABEL_KEY,
)

SPEED_TIER_LABEL_KEY = "omnigent.speed_tier"
SPEED_TIER_REQUESTED_LABEL_KEY = "omnigent.speed_tier_requested"
SPEED_TIER_VALUES = frozenset({"standard", "fast"})
ACP_HOST_TIER_PREFIX = "host-tier:"
ACP_HOST_TIER_VALUES = frozenset(f"{ACP_HOST_TIER_PREFIX}{tier}" for tier in PERMISSION_TIERS)
_SERVICE_TIER_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_BOTH: frozenset[ModeContext] = frozenset({"default", "create"})
_CREATE: frozenset[ModeContext] = frozenset({"create"})


def parse_acp_host_tier(value: object) -> PermissionTier | None:
    """Extract an ACP host permission tier from a ``host-tier:<tier>`` default value."""
    if isinstance(value, str) and value in ACP_HOST_TIER_VALUES:
        return cast("PermissionTier", value.removeprefix(ACP_HOST_TIER_PREFIX))
    return None


@dataclass(frozen=True)
class ModeApplication:
    args: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)
    tier: str | None = None


ModeHandler = Callable[[str, str], ModeApplication]


def _claude_permission(harness: str, value: str) -> ModeApplication:
    if harness == "claude-sdk":
        return ModeApplication(labels={CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY: value})
    return ModeApplication(args=("--permission-mode", value))


def _codex_native_permission(_harness: str, value: str) -> ModeApplication:
    return ModeApplication(args=tuple(CODEX_NATIVE_PERMISSION_DEFAULT_ARGS[value]))


def _codex_sdk_permission(_harness: str, value: str) -> ModeApplication:
    return ModeApplication(labels={CODEX_SDK_APPROVAL_MODE_LABEL_KEY: value})


def _agy_tier(harness: str, value: str) -> ModeApplication:
    from omnigent.permission_tiers import AGY_PERMISSION_TIER_LABEL_KEY, normalize_permission_tier
    from omnigent.server.permission_tiers import ConfirmedPermissionState

    tier = normalize_permission_tier(value, harness=harness, legacy=False)
    if harness == "antigravity-native":
        from omnigent.harnesses.antigravity_native.bridge import agy_tier_launch_args

        return ModeApplication(
            args=tuple(agy_tier_launch_args(tier)),
            labels={AGY_PERMISSION_TIER_LABEL_KEY: tier},
            tier=tier,
        )
    labels = ConfirmedPermissionState(tier, 1, "ready").labels(harness)
    return ModeApplication(args=(), labels=labels, tier=tier)


def _speed(_harness: str, value: str) -> ModeApplication:
    return ModeApplication(labels={SPEED_TIER_LABEL_KEY: value})


BUILTIN_MODE_HANDLERS: dict[str, ModeHandler] = {
    "claude-permission-mode": _claude_permission,
    "codex-approval-preset": _codex_native_permission,
    "codex-sdk-approval": _codex_sdk_permission,
    "agy-tier": _agy_tier,
    "claude-fast-mode": _speed,
    "codex-service-tier": _speed,
}

CODEX_NATIVE_PERMISSION_DEFAULT_ARGS: dict[str, list[str]] = {
    "ask-for-approval": [
        "--ask-for-approval",
        "on-request",
        "--sandbox",
        "workspace-write",
        "-c",
        'approvals_reviewer="user"',
    ],
    "approve-for-me": ["--approve-for-me"],
    "full-access": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
    "read-only": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
}
CLAUDE_FAST_MODE_SETTINGS: dict[str, bool] = {"fast": True, "standard": False}


def _options(
    rows: tuple[tuple[str, str, str], ...], *, create_only: frozenset[str] = frozenset()
) -> tuple[ModeOption, ...]:
    return tuple(
        ModeOption(value, label, concept, _CREATE if value in create_only else _BOTH)
        for value, label, concept in rows
    )


CLAUDE_PERMISSION_OPTIONS = _options(
    (
        ("default", "Manual", "manual"),
        ("auto", "Auto", "automatic"),
        ("acceptEdits", "Accept edits", "edit-automatic"),
        ("plan", "Plan", "read-only"),
        ("dontAsk", "Don't ask", "deny"),
        ("bypassPermissions", "Bypass permissions", "full-access"),
    ),
)
CODEX_PERMISSION_OPTIONS = _options(
    tuple(
        (
            preset.value,
            preset.label,
            {
                "full-access": "full-access",
                "read-only": "read-only",
                "ask-for-approval": "manual",
            }.get(preset.value, "automatic"),
        )
        for preset in CODEX_NATIVE_PERMISSION_PRESETS
    )
)
_TIER_LABELS = {
    "ask": "Ask every time",
    "plan": "Plan",
    "accept-edits": "Accept edits",
    "auto": "Auto",
    "full": "Full access",
}
_TIER_CONCEPTS = {
    "ask": "manual",
    "plan": "read-only",
    "accept-edits": "edit-automatic",
    "auto": "automatic",
    "full": "full-access",
}
TIER_OPTIONS = _options(
    tuple((tier, _TIER_LABELS[tier], _TIER_CONCEPTS[tier]) for tier in (*NON_FULL_TIERS, "full")),
)
PI_TIER_OPTIONS = _options(
    tuple(
        (
            tier,
            "Omni auto" if tier == "auto" else _TIER_LABELS[tier],
            "omni-automatic" if tier == "auto" else _TIER_CONCEPTS[tier],
        )
        for tier in PI_PERMISSION_MODES
    ),
)
SPEED_OPTIONS = _options((("standard", "Standard", "default"), ("fast", "Fast", "automatic")))

BUILTIN_SESSION_MODES: dict[str, SessionModes] = {
    "claude-native": SessionModes(
        ModeSet("claude-permission-mode", CLAUDE_PERMISSION_OPTIONS),
        ModeSet("claude-fast-mode", SPEED_OPTIONS),
    ),
    "claude-sdk": SessionModes(
        ModeSet("claude-permission-mode", CLAUDE_PERMISSION_OPTIONS),
        ModeSet("claude-fast-mode", SPEED_OPTIONS),
    ),
    "codex-native": SessionModes(
        ModeSet("codex-approval-preset", CODEX_PERMISSION_OPTIONS),
        ModeSet("codex-service-tier", "per-model"),
    ),
    "codex": SessionModes(
        ModeSet("codex-sdk-approval", CODEX_PERMISSION_OPTIONS),
        ModeSet("codex-service-tier", "per-model"),
    ),
    "pi-native": SessionModes(ModeSet("agy-tier", PI_TIER_OPTIONS)),
    "pi": SessionModes(ModeSet("agy-tier", PI_TIER_OPTIONS)),
    "antigravity-native": SessionModes(ModeSet("agy-tier", TIER_OPTIONS)),
}

# Compatibility for callers that inspect the built-in vocabulary directly.
# Runtime validation below always reads the merged contribution registry.
PERMISSION_DEFAULT_VALUES: dict[str, frozenset[str]] = {
    harness: frozenset(
        option.value for option in modes.permission.options if "default" in option.contexts
    )
    for harness, modes in BUILTIN_SESSION_MODES.items()
    if modes.permission is not None and modes.permission.options != "per-model"
}


def mode_set(harness: str | None, field: str) -> ModeSet | None:
    from omnigent.harness_plugins import capability_for_harness

    capability = capability_for_harness(harness)
    if capability is None or capability.session_modes is None:
        return None
    return getattr(capability.session_modes, field, None)


def mode_values(
    harness: str | None,
    field: str,
    context: ModeContext,
    acp_options: Sequence[Mapping[str, str]] | None = None,
    *,
    controls_doc: Mapping[str, Any] | None = None,
) -> frozenset[str]:
    from omnigent.acp_cli_harnesses import is_acp_harness

    if context not in {"default", "create"}:
        raise ValueError(f"unknown mode context: {context!r}")
    if field == "permission" and is_acp_harness(harness):
        reported = frozenset(row["value"] for row in (acp_options or []) if row.get("value"))
        if controls_doc is not None and harness is not None:
            controls = effective_controls(harness, controls_doc, acp_options=acp_options)
            reported = frozenset(
                entry.id for entry in controls.entries if context in entry.contexts
            )
        return reported | ACP_HOST_TIER_VALUES if context == "default" else reported
    if field == "permission" and harness is not None:
        controls = effective_controls(harness, controls_doc)
        if controls.entries:
            return frozenset(entry.id for entry in controls.entries if context in entry.contexts)
    declared = mode_set(harness, field)
    if declared is None or declared.options == "per-model":
        return frozenset()
    return frozenset(option.value for option in declared.options if context in option.contexts)


def mode_for_concept(
    harness: str,
    concept: str,
    acp_options: Sequence[Mapping[str, str]] | None = None,
    *,
    controls_doc: Mapping[str, Any] | None = None,
) -> str | None:
    """Find the first declared permission mode with this meaning."""
    from omnigent.acp_cli_harnesses import is_acp_harness

    if acp_options is not None and is_acp_harness(harness):
        return next(
            (
                row["value"]
                for row in acp_options
                if row.get("concept") == concept and row.get("value")
            ),
            None,
        )
    controls = effective_controls(harness, controls_doc)
    if controls.entries:
        return controls.mode_for_concept(concept)
    declared = mode_set(harness, "permission")
    if declared is None or declared.options == "per-model":
        return None
    return next((row.value for row in declared.options if row.concept == concept), None)


def valid_mode(
    value: object,
    harness: str | None,
    field: str,
    context: ModeContext,
    acp_options: Sequence[Mapping[str, str]] | None = None,
    *,
    controls_doc: Mapping[str, Any] | None = None,
) -> bool:
    from omnigent.acp_cli_harnesses import is_acp_harness

    if context not in {"default", "create"}:
        raise ValueError(f"unknown mode context: {context!r}")
    if not isinstance(value, str):
        return False
    value = _normalized_mode(value, harness, field)
    if field == "permission" and is_acp_harness(harness):
        return value in mode_values(
            harness, field, context, acp_options, controls_doc=controls_doc
        )
    if field == "permission" and harness is not None:
        allowed = mode_values(harness, field, context, acp_options, controls_doc=controls_doc)
        if allowed:
            return value in allowed
    declared = mode_set(harness, field)
    if declared is None:
        return False
    if declared.options == "per-model":
        return field == "speed" and bool(_SERVICE_TIER_ID.fullmatch(value))
    return value in mode_values(harness, field, context, controls_doc=controls_doc)


def _normalized_mode(value: str, harness: str | None, field: str) -> str:
    if field == "permission" and harness in {"pi", "pi-native"}:
        try:
            return normalize_pi_mode(value)
        except ValueError:
            return value
    # Older Codex SDK tasks stored the restrictive approval preset as "default".
    return (
        "ask-for-approval"
        if (harness, field, value) == ("codex", "permission", "default")
        else value
    )


def valid_speed_tier(value: object, harness: str | None) -> bool:
    return valid_mode(value, harness, "speed", "default")


def codex_service_tier(value: str) -> str:
    if not valid_speed_tier(value, "codex"):
        raise ValueError("invalid Codex service tier")
    return {"standard": "default", "fast": "priority"}.get(value, value)


def apply_mode(
    harness: str | None,
    field: str,
    value: str,
    *,
    context: ModeContext = "create",
    acp_options: Sequence[Mapping[str, str]] | None = None,
    controls_doc: Mapping[str, Any] | None = None,
) -> ModeApplication:
    """Validate a declared value, then dispatch only its registered handler."""
    from omnigent.acp_cli_harnesses import is_acp_harness

    if not valid_mode(value, harness, field, context, acp_options, controls_doc=controls_doc):
        raise ValueError(f"unsupported {field} mode {value!r} for {harness!r}")
    if field == "permission" and is_acp_harness(harness):
        host_tier = parse_acp_host_tier(value)
        if host_tier is not None:
            return ModeApplication(tier=host_tier)
        resolved_mode = value
        extra_args: tuple[str, ...] = ()
        extra_labels: dict[str, str] = {}
        if controls_doc is not None and harness is not None:
            acp_entry = effective_controls(
                harness, controls_doc, acp_options=acp_options
            ).entry_for(value)
            if acp_entry is not None:
                if acp_entry.mode:
                    resolved_mode = acp_entry.mode
                if acp_entry.launch_args is not None:
                    extra_args = tuple(acp_entry.launch_args)
                fallback_plan = build_launch_fallback_plan(harness, acp_entry)
                if fallback_plan is not None:
                    extra_labels[PERMISSION_FALLBACK_LABEL_KEY] = json.dumps(
                        fallback_plan, sort_keys=True, separators=(",", ":")
                    )
        return ModeApplication(
            args=extra_args,
            labels={
                ACP_SESSION_MODE_LABEL_KEY: resolved_mode,
                ACP_SESSION_MODE_SELECTION_LABEL_KEY: secrets.token_hex(16),
                **extra_labels,
            },
        )
    normalized = _normalized_mode(value, harness, field)
    declared = mode_set(harness, field)
    if field == "permission" and harness is not None:
        controls = effective_controls(harness, controls_doc)
        entry = controls.entry_for(normalized)
        if entry is not None:
            if (
                entry.source == "builtin"
                and declared is not None
                and harness not in {"antigravity-native", "pi", "pi-native"}
                and not (harness == "codex-native" and entry.id == "bypass")
            ):
                from omnigent.harness_plugins import mode_handlers

                return mode_handlers()[declared.handler](harness, normalized)
            return _apply_permission_entry(harness, entry)
    assert declared is not None and harness is not None
    from omnigent.harness_plugins import mode_handlers

    return mode_handlers()[declared.handler](harness, normalized)


def _apply_permission_entry(harness: str, entry: EffectiveEntry) -> ModeApplication:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.permission_tiers import AGY_PERMISSION_TIER_LABEL_KEY, normalize_permission_tier
    from omnigent.server.permission_tiers import ConfirmedPermissionState
    from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

    labels: dict[str, str] = {}
    fallback_plan = build_launch_fallback_plan(harness, entry)
    if fallback_plan is not None:
        labels[PERMISSION_FALLBACK_LABEL_KEY] = json.dumps(
            fallback_plan, sort_keys=True, separators=(",", ":")
        )

    if harness == "antigravity-native":
        base_tier_raw = entry.base if entry.source == "composite" and entry.base else entry.id
        tier = normalize_permission_tier(base_tier_raw, harness=harness, legacy=False)
        args = tuple(agy_native_args_for_entry(entry))
        labels[AGY_PERMISSION_TIER_LABEL_KEY] = tier
        if entry.source == "composite":
            labels[PERMISSION_ENTRY_LABEL_KEY] = encode_permission_entry_label(entry)
        if entry.source in {"custom", "composite"}:
            labels[AGY_STAMPED_SETTING_LABEL_KEY] = encode_agy_stamped_setting(
                entry, base_tier=tier, launch_args=args
            )
        return ModeApplication(args=args, labels=labels, tier=tier)

    if harness in {"pi", "pi-native"}:
        tier = normalize_permission_tier(entry.id, harness=harness, legacy=False)
        labels.update(ConfirmedPermissionState(tier, 1, "ready").labels(harness))
        args = tuple(entry.launch_args) if entry.launch_args is not None else ()
        return ModeApplication(args=args, labels=labels, tier=tier)

    if harness == "claude-native":
        mode_val = entry.mode or entry.id
        args = (
            tuple(entry.launch_args)
            if entry.launch_args is not None
            else ("--permission-mode", mode_val)
        )
        return ModeApplication(args=args, labels=labels)

    if harness == "claude-sdk":
        mode_val = entry.mode or entry.id
        labels[CLAUDE_SDK_PERMISSION_MODE_LABEL_KEY] = mode_val
        return ModeApplication(labels=labels)

    if harness == "codex-native":
        if entry.launch_args is not None:
            return ModeApplication(args=tuple(entry.launch_args), labels=labels)
        mode_val = entry.mode or entry.id
        if mode_val == "bypass":
            labels[CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY] = "1"
            return ModeApplication(args=(), labels=labels)
        if mode_val in CODEX_NATIVE_PERMISSION_DEFAULT_ARGS:
            return ModeApplication(
                args=tuple(CODEX_NATIVE_PERMISSION_DEFAULT_ARGS[mode_val]), labels=labels
            )
        return ModeApplication(
            args=tuple(PERMISSION_LAUNCH_ARGS.get("codex-native", {}).get(mode_val, ())),
            labels=labels,
        )

    if harness == "codex":
        mode_val = entry.mode or entry.id
        labels[CODEX_SDK_APPROVAL_MODE_LABEL_KEY] = mode_val
        return ModeApplication(labels=labels)

    if harness in {"cursor-native", "devin-native"}:
        if entry.launch_args is not None:
            return ModeApplication(args=tuple(entry.launch_args), labels=labels)
        mode_val = entry.mode or entry.id
        args = tuple(PERMISSION_LAUNCH_ARGS.get(harness, {}).get(mode_val, ()))
        if not args and harness == "devin-native" and mode_val != "normal":
            args = ("--permission-mode", mode_val)
        elif not args and harness == "cursor-native" and mode_val != "default":
            args = ("--mode", mode_val)
        return ModeApplication(args=args, labels=labels)

    declared = mode_set(harness, "permission")
    assert declared is not None
    from omnigent.harness_plugins import mode_handlers

    base_app = mode_handlers()[declared.handler](harness, entry.mode or entry.id)
    merged_labels = {**base_app.labels, **labels}
    final_args = tuple(entry.launch_args) if entry.launch_args is not None else base_app.args
    return ModeApplication(args=final_args, labels=merged_labels, tier=base_app.tier)
