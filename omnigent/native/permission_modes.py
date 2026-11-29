"""Native permission modes accepted by automations and their launch arguments."""

# Keep these mappings aligned with the web permission constants in
# claudePermissionMode.ts and nativeHarnessModes.ts.
PERMISSION_LAUNCH_ARGS: dict[str, dict[str, list[str]]] = {
    "claude-native": {
        "default": ["--permission-mode", "default"],
        "auto": ["--permission-mode", "auto"],
        "acceptEdits": ["--permission-mode", "acceptEdits"],
        "plan": ["--permission-mode", "plan"],
        "dontAsk": ["--permission-mode", "dontAsk"],
        "bypassPermissions": ["--permission-mode", "bypassPermissions"],
    },
    "codex-native": {
        "default": [],
        "ask-for-approval": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="user"',
        ],
        "approve-for-me": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ],
        "full-access": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
        "read-only": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
        "bypass": [],
    },
    "cursor-native": {
        "default": [],
        "auto-review": ["--auto-review"],
        "plan": ["--mode", "plan"],
        "ask": ["--mode", "ask"],
        "yolo": ["--yolo"],
    },
    "antigravity-native": {"default": [], "skip": ["--dangerously-skip-permissions"]},
    "devin-native": {
        "normal": [],
        "accept-edits": ["--permission-mode", "accept-edits"],
        "smart": ["--permission-mode", "smart"],
        "dangerous": ["--permission-mode", "dangerous"],
    },
}

# Saved automations retain every registered native and SDK permission choice.
UNATTENDED_DISALLOWED_PERMISSION_MODES: frozenset[str] = frozenset()
# Shared by every rejection of an automation's permission_mode.
AGENT_DEFAULT_PERMISSION_MODE_HINT = "JSON null (not the string 'null') for the agent default"

# Modes that skip the approval prompt (``dontAsk`` denies instead). Registered
# selections remain valid for task overrides, SDK defaults and continued sessions.
# Copied history receives fresh permission authority under the creation rules.
APPROVAL_SKIPPING_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "bypassPermissions",  # claude-native, claude-sdk, acp
        "dontAsk",  # claude-native
        "full-access",  # codex-native
        "bypass",  # codex-native
        "yolo",  # cursor-native
        "skip",  # antigravity-native
        "dangerous",  # devin-native
    }
)


def created_session_launch_args(
    harness: str | None,
    mode: str,
    *,
    controls_doc: dict[str, object] | None = None,
) -> list[str] | None:
    """
    Launch args for a session created with ``permission_mode``, e.g. by ``sys_session_create``.

    The creating agent chooses the mode, and what it reads (a ticket, a message)
    can try to steer that choice, so a mode whose resolved stance skips approval
    is refused: the new session keeps an approval prompt or the harness's own
    reviewer.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :param mode: A mode in that harness's vocabulary, e.g. ``"approve-for-me"``.
    :param controls_doc: Optional owner ``agent_controls`` override document.
    :returns: The CLI args, or ``None`` when the mode is the harness's own default.
    :raises ValueError: The mode skips approval, or the harness doesn't offer it.
    """
    from omnigent.agent_controls import (
        agy_native_args_for_entry,
        effective_controls,
        is_approval_skipping_entry,
    )

    if not harness or harness not in PERMISSION_LAUNCH_ARGS:
        if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
            raise ValueError(
                f"permission_mode {mode!r} skips approval, which a created session can't use; "
                "choose a mode that asks for approval or uses the harness's reviewer"
            )
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; omit it"
        )

    controls = effective_controls(harness, controls_doc)
    entry = controls.entry_for(mode)
    if entry is not None:
        if is_approval_skipping_entry(entry):
            raise ValueError(
                f"permission_mode {mode!r} skips approval, which a created session can't use; "
                "choose a mode that asks for approval or uses the harness's reviewer"
            )
        if entry.launch_args is not None:
            return list(entry.launch_args) or None
        if harness == "antigravity-native":
            if mode == "default" and entry.source == "builtin":
                return None
            return agy_native_args_for_entry(entry) or None
        resolved_mode = entry.mode or entry.id
        modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
        if resolved_mode in modes:
            return list(modes[resolved_mode]) or None
        if harness == "claude-native":
            return ["--permission-mode", resolved_mode]
        if harness == "devin-native":
            return [] if resolved_mode == "normal" else ["--permission-mode", resolved_mode]
        return None

    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise ValueError(
            f"permission_mode {mode!r} skips approval, which a created session can't use; "
            "choose a mode that asks for approval or uses the harness's reviewer"
        )
    modes = PERMISSION_LAUNCH_ARGS.get(harness or "", {})
    if mode not in modes:
        choices = [name for name in modes if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    return list(modes[mode]) or None


# The shared meaning of each mode across harness vocabularies. Keep aligned with
# ``PERMISSION_MODE_CONCEPTS`` in nativeHarnessModes.ts, which draws the mode icons.
PERMISSION_MODE_CONCEPTS: dict[str, dict[str, str]] = {
    "claude-native": {
        "default": "manual",
        "auto": "automatic",
        "acceptEdits": "edit-automatic",
        "plan": "read-only",
        "dontAsk": "deny",
        "bypassPermissions": "full-access",
    },
    "codex-native": {
        "default": "manual",
        "ask-for-approval": "manual",
        "approve-for-me": "automatic",
        "full-access": "full-access",
        "read-only": "read-only",
        "bypass": "full-access",
    },
    "cursor-native": {
        "default": "manual",
        "auto-review": "automatic",
        "plan": "read-only",
        "ask": "read-only",
        "yolo": "full-access",
    },
    "antigravity-native": {"default": "manual", "skip": "full-access"},
}

# A child spawned to do work inherits these. A planning or read-only parent's
# child would stop to ask before its first edit, so those modes stay with the parent.
_INHERITED_PERMISSION_CONCEPTS: frozenset[str] = frozenset(
    {"manual", "automatic", "omni-automatic", "edit-automatic"}
)


def inherited_permission_mode(
    parent_harness: str,
    parent_mode: str,
    child_harness: str | None,
    *,
    controls_doc: dict[str, object] | None = None,
) -> str | None:
    """
    The mode a sub-agent inherits from its parent's live permission mode.

    The same harness keeps the parent's mode. Another harness gets its one mode
    with the same concept, e.g. Claude Code ``auto`` becomes Codex ``approve-for-me``.
    Approval-skipping, planning and read-only modes, and a parent's harness
    default, aren't inherited.

    :param parent_harness: The parent's canonical harness, e.g. ``"claude-native"``.
    :param parent_mode: The parent's current mode in that harness, e.g. ``"auto"``.
    :param child_harness: The child's canonical harness, e.g. ``"codex-native"``.
    :param controls_doc: Optional owner ``agent_controls`` override document.
    :returns: A mode in the child's vocabulary, or ``None`` to keep its default.
    """
    from omnigent.agent_controls import effective_controls, is_approval_skipping_entry

    if parent_mode == "default" or parent_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return None
    parent_controls = effective_controls(parent_harness, controls_doc)
    parent_entry = parent_controls.entry_for(parent_mode)
    if parent_entry is not None:
        if is_approval_skipping_entry(parent_entry):
            return None
        concept = parent_entry.concept
    else:
        concept = PERMISSION_MODE_CONCEPTS.get(parent_harness, {}).get(parent_mode)
    if not isinstance(concept, str) or concept not in _INHERITED_PERMISSION_CONCEPTS:
        return None
    if child_harness == parent_harness:
        return parent_mode
    if not child_harness or (
        child_harness not in PERMISSION_MODE_CONCEPTS and child_harness not in {"pi", "pi-native"}
    ):
        return None
    child_controls = effective_controls(child_harness, controls_doc)
    if child_controls.entries:
        lookup_concept = "automatic" if concept == "omni-automatic" else concept
        matched = child_controls.mode_for_concept(lookup_concept)
        if matched and matched != "default":
            return matched
    matches = [
        mode
        for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(child_harness, {}).items()
        if mode_concept == concept and mode != "default"
    ]
    return matches[0] if len(matches) == 1 else None
