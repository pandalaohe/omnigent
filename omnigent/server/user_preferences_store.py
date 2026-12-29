"""Persistence for versioned, user-scoped web preferences.

Each namespace lives in one row of the shared ``preferences`` table under the
``settings.<namespace>`` key, next to a ``settings.version`` marker row that
records the envelope version and marks the envelope initialized. Reads assemble
those rows back into the version-1 envelope. Namespace updates run in a single
database transaction, so concurrent clients cannot observe a partially-written
preference set. The store owns structural and size validation as a
defence-in-depth boundary for non-HTTP callers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Annotated, Any, Literal, TypeAlias

import zstandard
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    with_config,
)
from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert
from typing_extensions import TypedDict

from omnigent.db.account_authority import account_generation, lock_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, SqlUser, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    rollback_shared_reads,
    run_write_transaction,
)
from omnigent.host.git_worktree import WorktreeError, validate_worktree_path_template
from omnigent.models.model_reference import (
    ALIASES_NAMESPACE,
    ProviderGroups,
    alias_pairs,
    canonical_model,
    provider_groups,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.peer_reach import PeerReach
from omnigent.server.session_choice import (
    SESSION_CHOICE_MAX_BYTES,
    DrainLock,
    DrainLockKey,
    SessionChoice,
    choice_revision,
    parse_session_choice,
    revalidate_drain_locks,
    validate_session_choice_size,
)
from omnigent.server.session_quota_reads import quota_reads, without_quota_reads
from omnigent.server.task_board.settings import (
    DigestSettings,
    PersonalAttentionSettings,
    StoredPersonalAttentionSettings,
    _validate_partial_cutoffs,
    canonicalize_digest_target,
    digest_config_snapshot,
    merge_and_validate_organizer_settings,
    normalize_stored_attention,
    parse_organizer_settings,
    parse_runnable_attention,
    parse_stored_attention,
    personal_delivery_snapshot,
    preserve_digest_run_state,
    preserve_one_digest_run_state,
)

logger = logging.getLogger(__name__)

USER_PREFERENCE_VERSION = 1
USER_PREFERENCES_MAX_BYTES = 256 * 1024
_SESSION_COLLAB_MAX_DECODED_BYTES = USER_PREFERENCES_MAX_BYTES + SESSION_CHOICE_MAX_BYTES
CHECKIN_INSTRUCTIONS_MAX_CHARS = 16_000
_TERMINAL_KEYBOARD_PLATFORMS = ("macos", "windows", "linux")
_TERMINAL_KEYBOARD_BINDINGS = {
    "lineStart": ("Move to start of line", "meta", ("ArrowLeft",)),
    "lineEnd": ("Move to end of line", "meta", ("ArrowRight",)),
    "killLine": ("Delete to start of line", "meta", ("Backspace",)),
    "newline": ("Send Shift+Enter", "shift", ("Enter", "NumpadEnter")),
}
_SHORTCUT_MODIFIERS = ("primary", "control", "meta", "alt", "shift")
TASK_BOARD_NAMESPACE = "task_board"
TASK_BOARD_ORGANIZER_NAMESPACE = "task_board_organizer"
PROMPT_SNIPPETS_NAMESPACE = "prompt_snippets"
USER_PREFERENCE_NAMESPACES = frozenset(
    {
        "keyboard_shortcuts",
        "mobile_assistant",
        "session_navigation",
        "context_indicator",
        "usage_context",
        "agent_badges",
        "approval_timeout",
        "agent_pins",
        "calling_defaults",
        "project_host_agents",
        "calling_last",
        "session_collab",
        "host_colors",
        "host_badges",
        "file_browser",
        TASK_BOARD_NAMESPACE,
        "attention",
        "instruction_grid",
        "keep_warm",
        "child_idle",
        "worktree_location",
        "worktree_archive",
        "runner_log_warnings",
        "sidebar_layout",
        "sound_alerts",
        "worktree_defaults",
        "builtin_agent_prompts",
        "voice_input",
        "mobile_menu_pins",
        "agent_controls",
        PROMPT_SNIPPETS_NAMESPACE,
        TASK_BOARD_ORGANIZER_NAMESPACE,
        ALIASES_NAMESPACE,
    }
)

# This store shares the ``preferences`` table with unrelated keys (project
# ordering), so its rows carry the ``settings.`` prefix. The version row is not
# a namespace: its presence marks an initialized envelope, distinguishing
# "never initialized" from an explicit all-defaults envelope.
_SETTINGS_KEY_PREFIX = "settings."
_ENVELOPE_VERSION_KEY = f"{_SETTINGS_KEY_PREFIX}version"
_DRAIN_LOCKS_KEY = "session_choice.drain_locks"
_DRAIN_LOCKS_MAX_BYTES = 2 * 1024 * 1024
# Stored outside the ``settings.`` prefix so older server revisions that
# allowlist ``settings.*`` namespaces stay rollback-compatible (design §2.7).
_PERMISSION_REVIEWER_KEY = "permission_reviewer"
_PARENT_APPROVAL_PREFERENCE_KEY = "parent_approval_preference"
_PARENT_APPROVAL_DEFAULT_REVISION = "initial"
PARENT_APPROVAL_CLASSES: tuple[str, ...] = ("C1", "C2", "C3", "C4", "C5")
PARENT_APPROVAL_LEVELS: tuple[str, ...] = ("hidden", "advice", "approve")
PARENT_HIGH_RISK_CATEGORIES: tuple[str, ...] = (
    "destructive_ops",
    "external_actions",
    "secrets_credentials",
    "governance_controls",
)
_PARENT_HIGH_RISK_UNSET: Any = object()
PARENT_APPROVAL_GUIDANCE_MAX_CHARS = 2000
DEFAULT_PARENT_OFFER_GUIDANCE = (
    "Within the authorized goal, proactively approve recoverable or low-risk actions. "
    "When declining, provide a safe, concrete decline_reason and an independently "
    "permitted next_step so the child keeps advancing remaining authorized work "
    "without retrying the declined action."
)
DEFAULT_DECLINE_CONTINUATION_GUIDANCE = (
    "Stop the declined method immediately; do not retry, rephrase, or disguise it. "
    "Follow the safe alternative to continue remaining authorized work, or isolate "
    "any genuine blocker and state the exact missing condition."
)
_PARENT_GUIDANCE_UNSET: Any = object()
_TEST_NOTICES_KEY = "test_notices"

PreferencesEnvelope: TypeAlias = dict[str, Any]


def _valid_terminal_binding(value: Any) -> bool:
    if not isinstance(value, list) or not 1 <= len(value) <= 4:
        return False
    for chord in value:
        if not isinstance(chord, dict):
            return False
        code, modifiers = chord.get("code"), chord.get("modifiers")
        if (
            not isinstance(code, str)
            or not 1 <= len(code.encode("utf-16-le", errors="surrogatepass")) // 2 <= 64
            or not isinstance(modifiers, list)
            or any(modifier not in _SHORTCUT_MODIFIERS for modifier in modifiers)
        ):
            return False
    return True


def _terminal_binding_chords(
    keyboard: Any, field: str, platform: str
) -> set[tuple[str, frozenset[str]]]:
    bindings = (
        keyboard.get("bindings") if isinstance(keyboard, dict) and keyboard.get("v") == 1 else None
    )
    binding = bindings.get(field) if isinstance(bindings, dict) else None
    if isinstance(binding, dict):
        overrides = binding.get("platformOverrides", {})
        common = binding.get("common")
        if (
            isinstance(overrides, dict)
            and ("enabled" not in binding or isinstance(binding["enabled"], bool))
            and ("common" not in binding or _valid_terminal_binding(common))
            and all(
                key not in overrides or _valid_terminal_binding(overrides[key])
                for key in _TERMINAL_KEYBOARD_PLATFORMS
            )
        ):
            chords = overrides.get(platform, common)
            if chords is not None:
                primary = "meta" if platform == "macos" else "control"
                return {
                    (
                        code,
                        frozenset(
                            primary if modifier == "primary" else modifier
                            for modifier in chord["modifiers"]
                        ),
                    )
                    for chord in chords
                    for code in (
                        (f"Digit{digit}" for digit in range(10))
                        if chord["code"] == "Digit*"
                        else (chord["code"],)
                    )
                }
    _, modifier, codes = _TERMINAL_KEYBOARD_BINDINGS[field]
    return {(code, frozenset((modifier,))) for code in codes}


def _check_terminal_binding_conflicts(
    previous: Any, keyboard: dict[str, Any], edited: dict[str, dict[str, int]]
) -> None:
    for platform, actions in edited.items():
        chords = {
            action: _terminal_binding_chords(keyboard, action, platform)
            for action in _TERMINAL_KEYBOARD_BINDINGS
        }
        for action in sorted(actions, key=actions.__getitem__, reverse=True):
            added = chords[action] - _terminal_binding_chords(previous, action, platform)
            for other, other_chords in chords.items():
                if other != action and added & other_chords:
                    label = _TERMINAL_KEYBOARD_BINDINGS[other][0]
                    raise TerminalKeyboardConflictError(
                        actions[action], f"That shortcut is already used by {label}."
                    )


def _terminal_keyboard_patch(existing: Any, patch: dict[str, Any]) -> dict[str, Any]:
    defaults = patch.get("defaults")
    changes = patch.get("changes")
    if (
        not isinstance(defaults, dict)
        or defaults.get("version") != 2
        or not isinstance(defaults.get("enabled"), bool)
        or not isinstance(defaults.get("buttons"), list)
        or not isinstance(changes, list)
        or not changes
    ):
        raise UserPreferencesValidationError("Invalid terminal keyboard update")
    mobile = dict(existing) if isinstance(existing, dict) else {}
    if (
        mobile.get("version") != 2
        or not isinstance(mobile.get("enabled"), bool)
        or not isinstance(mobile.get("buttons"), list)
    ):
        mobile = {
            **mobile,
            **{
                key: defaults[key]
                for key in ("version", "enabled", "buttons", "chatActionsRevision")
                if key in defaults
            },
        }
    stored = mobile.get("terminalKeyboard")
    keyboard: dict[str, Any] = (
        deepcopy(stored) if isinstance(stored, dict) and stored.get("v") == 1 else {"v": 1}
    )
    edited_bindings: dict[str, dict[str, int]] = {}
    for index, change in enumerate(changes):
        if not isinstance(change, dict) or "value" not in change:
            raise UserPreferencesValidationError("Invalid terminal keyboard change")
        platform, field, value = change.get("platform"), change.get("field"), change["value"]
        if platform not in _TERMINAL_KEYBOARD_PLATFORMS:
            raise UserPreferencesValidationError("Invalid terminal keyboard platform")
        if field in ("modifierMap", "pasteBoxMode"):
            if field == "modifierMap" and (
                not isinstance(value, dict)
                or any(
                    value.get(key) not in ("ctrl", "alt", "cmd") for key in ("ctrl", "alt", "meta")
                )
            ):
                raise UserPreferencesValidationError("Invalid terminal keyboard modifier map")
            if field == "pasteBoxMode" and value not in ("always", "whenBlocked", "never"):
                raise UserPreferencesValidationError("Invalid terminal paste box mode")
            platform_map = keyboard.get(field)
            keyboard[field] = {
                **(platform_map if isinstance(platform_map, dict) else {}),
                platform: value,
            }
        elif isinstance(field, str) and field in _TERMINAL_KEYBOARD_BINDINGS:
            if value is not None and not _valid_terminal_binding(value):
                raise UserPreferencesValidationError("Invalid terminal shortcut binding")
            bindings = keyboard.get("bindings")
            if not isinstance(bindings, dict):
                bindings = keyboard["bindings"] = {}
            binding = bindings.get(field)
            if not isinstance(binding, dict):
                binding = bindings[field] = {}
            overrides = binding.get("platformOverrides")
            if not isinstance(overrides, dict):
                overrides = binding["platformOverrides"] = {}
            if value is None:
                overrides.pop(platform, None)
            else:
                overrides[platform] = value
            edited_bindings.setdefault(platform, {})[field] = index
        else:
            raise UserPreferencesValidationError("Invalid terminal keyboard field")
    _check_terminal_binding_conflicts(stored, keyboard, edited_bindings)
    mobile["terminalKeyboard"] = keyboard
    return mobile


WORKTREE_ARCHIVE_NAMESPACE = "worktree_archive"


def _validate_worktree_archive(value: Any) -> None:
    from omnigent.worktree_archive import normalize_archive_preference

    if value is None:
        raise UserPreferencesValidationError("worktree_archive must be an object")
    try:
        normalize_archive_preference(value)
    except ValueError as exc:
        raise UserPreferencesValidationError(str(exc)) from exc


def _read_worktree_archive_preference(
    store: SqlAlchemyUserPreferencesStore | None, owner: str | None
) -> dict[str, Any]:
    from omnigent.worktree_archive import normalize_archive_preference

    if store is None:
        raise ValueError("worktree archive preferences unavailable")
    envelope = store.get(owner or RESERVED_USER_LOCAL)
    if envelope is None:
        return normalize_archive_preference(None)
    if not isinstance(envelope, dict) or not isinstance(envelope.get("settings"), dict):
        raise ValueError("malformed worktree archive preferences")
    settings = envelope["settings"]
    if WORKTREE_ARCHIVE_NAMESPACE not in settings:
        return normalize_archive_preference(None)
    value = settings[WORKTREE_ARCHIVE_NAMESPACE]
    _validate_worktree_archive(value)
    return normalize_archive_preference(value)


def read_worktree_archive_preference_for_cleanup(
    store: SqlAlchemyUserPreferencesStore | None, owner: str | None
) -> dict[str, Any] | None:
    try:
        return _read_worktree_archive_preference(store, owner)
    except (ValueError, SQLAlchemyError, AttributeError, TypeError, KeyError):
        return None


def read_worktree_archive_preference(
    store: SqlAlchemyUserPreferencesStore | None, owner: str | None
) -> dict[str, Any]:
    from omnigent.worktree_archive import normalize_archive_preference

    preference = read_worktree_archive_preference_for_cleanup(store, owner)
    if preference is None:
        return normalize_archive_preference(None)
    return preference


def read_worktree_archive_mode(
    store: SqlAlchemyUserPreferencesStore | None, owner: str | None
) -> str:
    return read_worktree_archive_preference(store, owner)["mode"]


class UserPreferencesValidationError(ValueError):
    """A preferences payload violates the persisted envelope contract."""


class ParentApprovalPreferenceConflict(Exception):
    """The caller's revision no longer matches their parent-approval preference."""


class AttentionDigestNotFoundError(UserPreferencesValidationError):
    """A targeted single-digest deletion referenced a digest id that does not exist."""


class TerminalKeyboardConflictError(UserPreferencesValidationError):
    def __init__(self, change_index: int, message: str) -> None:
        super().__init__(message)
        self.change_index = change_index


class UsageBoardBandsConflictError(UserPreferencesValidationError):
    def __init__(self, bands: list[Any]) -> None:
        super().__init__("Usage pool groups changed before the edit was saved")
        self.bands = bands


def _usage_board_state(value: object) -> dict[str, Any]:
    board = value.get("board") if isinstance(value, dict) else None
    return board if isinstance(board, dict) else {}


def _merge_usage_context(
    existing: object,
    value: dict[str, Any],
    arrangement: dict[str, Any] | None,
    live_usage_pools: set[str] | None,
) -> dict[str, Any]:
    current = existing if isinstance(existing, dict) else {}
    merged = {**current, **value}
    previous_board = _usage_board_state(existing)
    board_patch = value.get("board")
    if not isinstance(board_patch, dict) and arrangement is None:
        if "board" in value:
            protected = {
                key: previous_board[key] for key in ("bands", "hidden") if key in previous_board
            }
            if protected:
                merged["board"] = protected
        return merged
    board = dict(previous_board)
    for key, patch in (board_patch if isinstance(board_patch, dict) else {}).items():
        if key == "bands":
            continue  # Groups are replaced only by a checked arrangement write.
        if key == "hidden":
            if not isinstance(patch, dict):
                continue  # Older tabs send a stale replacement array.
            if len(patch) > 64 or any(
                not pool or len(pool) > 128 or not isinstance(shown, bool)
                for pool, shown in patch.items()
            ):
                raise UserPreferencesValidationError("Invalid usage pool visibility edit")
            stored = board.get("hidden")
            hidden = (
                dict.fromkeys(pool for pool in stored if isinstance(pool, str))
                if isinstance(stored, list)
                else {}
            )
            for pool, shown in patch.items():
                if shown:
                    hidden.pop(pool, None)
                else:
                    hidden[pool] = None
            board["hidden"] = list(hidden)
        elif isinstance(patch, dict) and key in {"windows", "renewals", "fees"}:
            current_fields = board.get(key)
            fields = {**(current_fields if isinstance(current_fields, dict) else {}), **patch}
            board[key] = {name: item for name, item in fields.items() if item is not None}
        elif patch is None:
            board.pop(key, None)
        else:
            board[key] = patch
    if arrangement is not None:
        stored = board.get("bands", [])
        if not isinstance(stored, list):
            stored = []
        if stored != arrangement["expected"]:
            raise UsageBoardBandsConflictError(stored)
        bands = arrangement["next"]
        if live_usage_pools is not None:
            bands = [
                {
                    **band,
                    "accounts": [pool for pool in band["accounts"] if pool in live_usage_pools],
                }
                for band in bands
            ]
        board["bands"] = bands
    merged["board"] = board
    return merged


class UserPreferencesUserNotFoundError(LookupError):
    """The authenticated account no longer has a backing user row."""


class KeepWarmRevisionConflict(Exception):
    """The keep-warm document changed since the caller read it."""


CHILD_IDLE_NAMESPACE = "child_idle"


@dataclass(frozen=True)
class ChildFreezeSettings:
    enabled: bool = False
    check_interval_s: int = 3600
    freeze_threshold_s: int = 3600
    resume_once: bool = False


@dataclass(frozen=True)
class ChildIdleSettings:
    """Owner-wide idle-child reminders, independent of provider cache warming."""

    enabled: bool = False
    idle_threshold_s: int = 3600
    merge_window_s: int = 1800
    repeat_s: int = 0
    agents: dict[str, ChildFreezeSettings] = field(default_factory=dict)
    freeze_default: ChildFreezeSettings = field(default_factory=ChildFreezeSettings)
    min_gap_s: int = 3600
    coverage: Literal["changed", "summary"] = "summary"
    checkin_instructions: str | None = None
    checkin_configured_fields: frozenset[str] = field(default_factory=frozenset, compare=False)
    quota_report_to_mother: bool = True
    quota_max_wait_hours: int = 12
    drift_stale_hours: int = 4
    normal_batch_window_s: int = 0
    wait_owner_resume_enabled: bool = True
    wait_probe_interval_s: int = 120
    wait_ended_grace_s: int = 180
    wait_failed_grace_s: int = 60


def normalize_checkin_instructions(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserPreferencesValidationError(
            "child_idle.checkinInstructions must be a string or null"
        )
    value = value.replace("\x00", "")
    if len(value) > CHECKIN_INSTRUCTIONS_MAX_CHARS:
        raise UserPreferencesValidationError(
            f"child_idle.checkinInstructions must be at most {CHECKIN_INSTRUCTIONS_MAX_CHARS} "
            "characters"
        )
    if value and not value.strip():
        raise UserPreferencesValidationError(
            "child_idle.checkinInstructions cannot contain only whitespace"
        )
    return value


def _parse_child_freeze_row(value: Any, path: str) -> ChildFreezeSettings:
    if not isinstance(value, dict):
        raise UserPreferencesValidationError(f"{path} must be an object")
    enabled = value.get("enabled", False)
    resume_once = value.get("resumeOnce", False)
    if type(enabled) is not bool or type(resume_once) is not bool:
        raise UserPreferencesValidationError(f"{path} switches must be booleans")
    check_interval = value.get("checkIntervalSeconds", 3600)
    freeze_threshold = value.get("freezeThresholdSeconds", 3600)
    if any(
        type(duration) is not int or not 60 <= duration <= 604800
        for duration in (check_interval, freeze_threshold)
    ):
        raise UserPreferencesValidationError(f"{path} durations must be 60..604800")
    return ChildFreezeSettings(enabled, check_interval, freeze_threshold, resume_once)


def parse_child_idle_settings(value: Any) -> ChildIdleSettings:
    """Validate a partial namespace and apply the reminder defaults."""
    if not isinstance(value, dict):
        raise UserPreferencesValidationError("child_idle must be an object")
    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise UserPreferencesValidationError("child_idle.enabled must be a boolean")
    quota_report = value.get("quotaReportToMother", True)
    quota_hours = value.get("quotaMaxWaitHours", 12)
    drift_stale_hours = value.get("driftStaleHours", 4)
    if type(quota_report) is not bool:
        raise UserPreferencesValidationError("child_idle.quotaReportToMother must be a boolean")
    if type(quota_hours) is not int or not 1 <= quota_hours <= 168:
        raise UserPreferencesValidationError("child_idle.quotaMaxWaitHours must be 1..168")
    if type(drift_stale_hours) is not int or not 1 <= drift_stale_hours <= 72:
        raise UserPreferencesValidationError("child_idle.driftStaleHours must be 1..72")
    numbers: list[int] = []
    for key, default, minimum, maximum in (
        ("idleThresholdSeconds", 3600, 60, 604800),
        ("mergeWindowSeconds", 1800, 0, 86400),
        ("repeatSeconds", 0, 0, 604800),
        ("minGapSeconds", 3600, 0, 86400),
    ):
        number = value.get(key, default)
        if type(number) is not int or not minimum <= number <= maximum:
            raise UserPreferencesValidationError(
                f"child_idle.{key} must be an integer between {minimum} and {maximum}"
            )
        if key == "repeatSeconds" and 0 < number < 60:
            raise UserPreferencesValidationError(
                "child_idle.repeatSeconds must be 0 or at least 60"
            )
        numbers.append(number)
    coverage = value.get("coverage", "summary")
    if coverage not in ("changed", "summary"):
        raise UserPreferencesValidationError("child_idle.coverage must be changed or summary")
    raw_agents = value.get("agents", {})
    if not isinstance(raw_agents, dict):
        raise UserPreferencesValidationError("child_idle.agents must be an object")
    agents: dict[str, ChildFreezeSettings] = {}
    for agent_id, row in raw_agents.items():
        if not isinstance(agent_id, str) or not agent_id or not isinstance(row, dict):
            raise UserPreferencesValidationError("child_idle.agents requires agent objects")
        agents[agent_id] = _parse_child_freeze_row(row, "child_idle agent")
    freeze_default = _parse_child_freeze_row(
        value.get("freezeDefault", {}), "child_idle.freezeDefault"
    )
    wait_owner_resume = value.get("waitOwnerResumeEnabled", True)
    if type(wait_owner_resume) is not bool:
        raise UserPreferencesValidationError("child_idle.waitOwnerResumeEnabled must be a boolean")
    wait_numbers: list[int] = []
    for key, default, minimum, maximum in (
        ("normalBatchWindowSeconds", 0, 0, 3600),
        ("waitProbeIntervalSeconds", 120, 15, 600),
        ("waitEndedGraceSeconds", 180, 0, 600),
        ("waitFailedGraceSeconds", 60, 0, 600),
    ):
        number = value.get(key, default)
        if type(number) is not int or not minimum <= number <= maximum:
            raise UserPreferencesValidationError(
                f"child_idle.{key} must be an integer between {minimum} and {maximum}"
            )
        wait_numbers.append(number)
    return ChildIdleSettings(
        enabled,
        numbers[0],
        numbers[1],
        numbers[2],
        agents,
        freeze_default,
        numbers[3],
        coverage,
        normalize_checkin_instructions(value.get("checkinInstructions")),
        frozenset(value.keys() & {"minGapSeconds", "coverage"}),
        quota_report_to_mother=quota_report,
        quota_max_wait_hours=quota_hours,
        drift_stale_hours=drift_stale_hours,
        normal_batch_window_s=wait_numbers[0],
        wait_owner_resume_enabled=wait_owner_resume,
        wait_probe_interval_s=wait_numbers[1],
        wait_ended_grace_s=wait_numbers[2],
        wait_failed_grace_s=wait_numbers[3],
    )


def read_child_idle_settings(
    store: SqlAlchemyUserPreferencesStore | None, owner: str
) -> ChildIdleSettings:
    """Disable reminders when preferences are missing, malformed or unreadable."""
    if store is None:
        return ChildIdleSettings()
    try:
        envelope = store.get(owner)
        settings = envelope.get("settings", {}) if isinstance(envelope, dict) else {}
        return parse_child_idle_settings(settings.get(CHILD_IDLE_NAMESPACE, {}))
    except (SQLAlchemyError, ValueError, AttributeError, TypeError):
        logger.warning("Could not read child-idle preferences", exc_info=True)
        return ChildIdleSettings()


def child_idle_scan_schedule(store: Any) -> tuple[bool, int | None]:
    """Return ``(full_scan_needed, shortest_enabled_interval_s)`` across stored owners."""
    if store is None or not hasattr(store, "list_namespace_documents"):
        return True, None
    try:
        docs = store.list_namespace_documents(CHILD_IDLE_NAMESPACE)
    except (SQLAlchemyError, ValueError, AttributeError, TypeError):
        logger.warning("Could not read child-idle schedule", exc_info=True)
        return True, None
    if not docs:
        return False, None
    needed = False
    shortest_s: int | None = None
    for doc in docs:
        try:
            settings = parse_child_idle_settings(doc)
        except (ValueError, TypeError):
            continue
        candidates: list[int] = []
        if settings.enabled:
            candidates.append(
                min(
                    settings.idle_threshold_s,
                    settings.min_gap_s or settings.idle_threshold_s,
                    settings.merge_window_s or settings.idle_threshold_s,
                    settings.repeat_s or settings.idle_threshold_s,
                )
            )
        if settings.freeze_default.enabled:
            candidates.append(settings.freeze_default.check_interval_s)
        for row in settings.agents.values():
            if row.enabled:
                candidates.append(row.check_interval_s)
        if candidates:
            needed = True
            owner_min = min(candidates)
            shortest_s = owner_min if shortest_s is None else min(shortest_s, owner_min)
    return needed, shortest_s


APPROVAL_TIMEOUT_NAMESPACE = "approval_timeout"
APPROVAL_TIMEOUT_MIN_MINUTES = 30
APPROVAL_TIMEOUT_DEFAULT_MINUTES = 60
APPROVAL_TIMEOUT_MAX_MINUTES = 1440

RUNNER_LOG_WARNINGS_NAMESPACE = "runner_log_warnings"
# The server re-touches a dismissal daily while the host still confirms its
# detection, so an entry is dropped only once its detection stopped being
# confirmed for this long.
_RUNNER_LOG_WARNINGS_RETENTION_S = 30 * 24 * 60 * 60

# How stale a still-confirmed dismissal must be before the server refreshes it.
_RUNNER_LOG_WARNINGS_TOUCH_INTERVAL_MS = 24 * 60 * 60 * 1000

_MAX_PROMPT_SNIPPETS = 200
_MAX_PROMPT_SNIPPET_ID_LEN = 64
_MAX_PROMPT_SNIPPET_ABBR_LEN = 32
_MAX_PROMPT_SNIPPET_TITLE_LEN = 80
_MAX_PROMPT_SNIPPET_CONTENT_LEN = 8000
_MAX_PROMPT_SNIPPETS_BYTES = 128 * 1024
_ALLOWED_SHORTCUT_MODIFIERS = frozenset({"primary", "meta", "control", "alt", "shift"})
_REQUIRED_SNIPPET_MODIFIERS = frozenset({"primary", "meta", "control", "alt"})
_PROMPT_SNIPPET_KEYS = frozenset(
    {"id", "abbreviation", "title", "content", "shortcut", "updatedAt"}
)


def _validate_prompt_snippet_entry(raw: Any) -> dict[str, Any]:
    """Validate and normalize one saved prompt snippet entry."""
    if not isinstance(raw, dict):
        raise UserPreferencesValidationError("prompt snippet must be an object")
    extra = set(raw) - _PROMPT_SNIPPET_KEYS
    if extra:
        raise UserPreferencesValidationError(
            f"unsupported prompt snippet field: {sorted(extra)[0]}"
        )
    snippet_id = raw.get("id")
    if (
        not isinstance(snippet_id, str)
        or not snippet_id.strip()
        or len(snippet_id.strip()) > _MAX_PROMPT_SNIPPET_ID_LEN
    ):
        raise UserPreferencesValidationError("prompt snippet id must be a non-empty string")
    snippet_id = snippet_id.strip()

    content = raw.get("content")
    if (
        not isinstance(content, str)
        or not content.strip()
        or len(content) > _MAX_PROMPT_SNIPPET_CONTENT_LEN
    ):
        raise UserPreferencesValidationError("prompt snippet content is invalid")

    updated_at = raw.get("updatedAt")
    if type(updated_at) is not int or updated_at < 0:
        raise UserPreferencesValidationError(
            "prompt snippet updatedAt must be a non-negative integer"
        )

    entry: dict[str, Any] = {
        "id": snippet_id,
        "content": content,
        "updatedAt": updated_at,
    }

    abbreviation = raw.get("abbreviation")
    if abbreviation is not None:
        if (
            not isinstance(abbreviation, str)
            or not abbreviation
            or abbreviation != abbreviation.strip()
            or re.search(r"\s", abbreviation)
            or len(abbreviation) > _MAX_PROMPT_SNIPPET_ABBR_LEN
        ):
            raise UserPreferencesValidationError("prompt snippet abbreviation is invalid")
        entry["abbreviation"] = abbreviation

    title = raw.get("title")
    if title is not None:
        if (
            not isinstance(title, str)
            or not title.strip()
            or "\r" in title
            or "\n" in title
            or len(title.strip()) > _MAX_PROMPT_SNIPPET_TITLE_LEN
        ):
            raise UserPreferencesValidationError("prompt snippet title is invalid")
        entry["title"] = title.strip()

    shortcut = raw.get("shortcut")
    if shortcut is not None:
        if not isinstance(shortcut, dict) or set(shortcut) != {"code", "modifiers"}:
            raise UserPreferencesValidationError("prompt snippet shortcut is invalid")
        code = shortcut.get("code")
        modifiers = shortcut.get("modifiers")
        if (
            not isinstance(code, str)
            or not code.strip()
            or len(code.strip()) > 32
            or not isinstance(modifiers, list)
            or not all(
                isinstance(mod, str) and mod in _ALLOWED_SHORTCUT_MODIFIERS for mod in modifiers
            )
            or len(set(modifiers)) != len(modifiers)
            or not any(mod in _REQUIRED_SNIPPET_MODIFIERS for mod in modifiers)
        ):
            raise UserPreferencesValidationError("prompt snippet shortcut chord is invalid")
        entry["shortcut"] = {"code": code.strip(), "modifiers": list(modifiers)}

    return entry


def _validate_prompt_snippets_stored(value: Any) -> dict[str, Any]:
    """Validate a full stored ``prompt_snippets`` payload."""
    if not isinstance(value, dict) or set(value) != {"version", "snippets"}:
        raise UserPreferencesValidationError(
            "prompt_snippets must contain 'version' and 'snippets'"
        )
    if type(value.get("version")) is not int or value["version"] != 1:
        raise UserPreferencesValidationError("prompt_snippets version must be 1")
    raw_snippets = value.get("snippets")
    if not isinstance(raw_snippets, list) or len(raw_snippets) > _MAX_PROMPT_SNIPPETS:
        raise UserPreferencesValidationError("prompt_snippets snippets list is invalid")
    seen_ids: set[str] = set()
    seen_abbrs: set[str] = set()
    snippets: list[dict[str, Any]] = []
    for item in raw_snippets:
        entry = _validate_prompt_snippet_entry(item)
        if entry["id"] in seen_ids:
            raise UserPreferencesValidationError(f"duplicate prompt snippet id: {entry['id']}")
        seen_ids.add(entry["id"])
        abbr = entry.get("abbreviation")
        if abbr is not None:
            folded_abbr = abbr.casefold()
            if folded_abbr in seen_abbrs:
                raise UserPreferencesValidationError(
                    f"duplicate prompt snippet abbreviation: {abbr}"
                )
            seen_abbrs.add(folded_abbr)
        snippets.append(entry)
    normalized = {"version": 1, "snippets": snippets}
    encoded = json.dumps(
        normalized, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    if len(encoded) > _MAX_PROMPT_SNIPPETS_BYTES:
        raise UserPreferencesValidationError("prompt_snippets exceed size limit")
    return normalized


def _validate_prompt_snippets_patch(value: Any) -> tuple[str, dict[str, Any]]:
    """Validate a full replacement or per-ID delta patch for ``prompt_snippets``."""
    if isinstance(value, dict) and ("upserts" in value or "deletes" in value):
        allowed = {"version", "upserts", "deletes"}
        extra = set(value) - allowed
        if extra:
            raise UserPreferencesValidationError(
                f"unsupported prompt_snippets patch field: {sorted(extra)[0]}"
            )
        if type(value.get("version")) is not int or value["version"] != 1:
            raise UserPreferencesValidationError("prompt_snippets version must be 1")
        raw_upserts = value.get("upserts", [])
        raw_deletes = value.get("deletes", [])
        if (
            not isinstance(raw_upserts, list)
            or not isinstance(raw_deletes, list)
            or len(raw_upserts) > _MAX_PROMPT_SNIPPETS
            or len(raw_deletes) > _MAX_PROMPT_SNIPPETS
        ):
            raise UserPreferencesValidationError("invalid prompt_snippets delta")
        seen_upsert_ids: set[str] = set()
        upserts: list[dict[str, Any]] = []
        for item in raw_upserts:
            entry = _validate_prompt_snippet_entry(item)
            if entry["id"] in seen_upsert_ids:
                raise UserPreferencesValidationError(f"duplicate prompt snippet id: {entry['id']}")
            seen_upsert_ids.add(entry["id"])
            upserts.append(entry)
        deletes: list[str] = []
        for item_id in raw_deletes:
            if (
                not isinstance(item_id, str)
                or not item_id.strip()
                or len(item_id.strip()) > _MAX_PROMPT_SNIPPET_ID_LEN
            ):
                raise UserPreferencesValidationError("invalid deleted prompt snippet id")
            deletes.append(item_id.strip())
        return ("delta", {"version": 1, "upserts": upserts, "deletes": deletes})
    return ("full", _validate_prompt_snippets_stored(value))


def _merge_prompt_snippets(existing: Any, incoming: dict[str, Any]) -> dict[str, Any]:
    """Apply a validated full snapshot or per-ID delta inside the store lock."""
    mode, validated = _validate_prompt_snippets_patch(incoming)
    if mode == "full":
        return validated
    delete_ids = set(validated["deletes"])
    upserts_by_id = {entry["id"]: entry for entry in validated["upserts"]}
    base_items: list[dict[str, Any]] = []
    if isinstance(existing, dict) and isinstance(existing.get("snippets"), list):
        for item in existing["snippets"]:
            try:
                base_items.append(_validate_prompt_snippet_entry(item))
            except UserPreferencesValidationError:
                continue
    seen_existing: set[str] = set()
    kept: list[dict[str, Any]] = []
    for item in base_items:
        item_id = item["id"]
        if item_id in delete_ids:
            continue
        seen_existing.add(item_id)
        kept.append(upserts_by_id.get(item_id, item))
    created = [
        entry
        for entry in validated["upserts"]
        if entry["id"] not in seen_existing and entry["id"] not in delete_ids
    ]
    return _validate_prompt_snippets_stored({"version": 1, "snippets": created + kept})


def _merge_runner_log_warnings(
    existing: dict[str, Any], incoming: dict[str, Any]
) -> dict[str, Any]:
    """Merge one device's dismissals, never moving a key's touch backwards.

    A device holding a stale snapshot can carry an older dismissed-at for a
    key another device already re-touched, so the larger numeric value wins.
    Entries whose incoming value is not a number are dropped, which is what
    pruning would do to them anyway.

    :param existing: Stored ``runner_log_warnings`` map.
    :param incoming: Incoming map for the same namespace.
    :returns: A new merged map, ready for :func:`_prune_runner_log_warnings`.
    """
    merged: dict[str, Any] = dict(existing)
    for flag, incoming_at in incoming.items():
        if not isinstance(incoming_at, (int, float)) or isinstance(incoming_at, bool):
            merged.pop(flag, None)
            continue
        stored_at = merged.get(flag)
        if (
            not isinstance(stored_at, (int, float))
            or isinstance(stored_at, bool)
            or incoming_at > stored_at
        ):
            merged[flag] = incoming_at
    return merged


def _prune_runner_log_warnings(value: dict[str, Any]) -> dict[str, Any]:
    """Keep only dismissal entries from the last retention window.

    Each entry maps a detection instant to the epoch-ms time it was
    dismissed; a value that is not a non-bool number, or is older than
    ``_RUNNER_LOG_WARNINGS_RETENTION_S`` before now (``time.time()``), is
    dropped.

    :param value: Merged ``runner_log_warnings`` namespace value.
    :returns: A new map holding the retained entries.
    """
    cutoff_ms = (time.time() - _RUNNER_LOG_WARNINGS_RETENTION_S) * 1000.0
    return {
        flag: dismissed_at
        for flag, dismissed_at in value.items()
        if isinstance(dismissed_at, (int, float))
        and not isinstance(dismissed_at, bool)
        and dismissed_at >= cutoff_ms
    }


def touch_runner_log_warning_dismissals(
    store: SqlAlchemyUserPreferencesStore,
    flag: str,
    *,
    create_if_missing: bool,
    now_ms: float | None = None,
) -> int:
    """Refresh every user's dismissal of *flag* that is older than a day.

    A dismissal holds until a new detection. The host re-confirms a live
    detection every few minutes, so touching it here at most daily keeps it
    out of the 30-day prune for exactly as long as the detection is
    confirmed. Any user who dismissed it is refreshed, including viewers of
    a shared session; a flag no user dismissed is never added.

    :param store: Preferences store holding the dismissals.
    :param flag: Detection instant whose dismissal is refreshed.
    :param create_if_missing: The preferences routes' account-row policy:
        ``False`` in accounts mode skips users without a live account.
    :param now_ms: Touch instant in epoch ms; defaults to now.
    :returns: How many users were touched.
    """
    if now_ms is None:
        now_ms = time.time() * 1000.0
    touched = 0
    for user_id, value in store.namespace_values(RUNNER_LOG_WARNINGS_NAMESPACE):
        if not isinstance(value, dict):
            continue
        dismissed_at = value.get(flag)
        if (
            not isinstance(dismissed_at, (int, float))
            or isinstance(dismissed_at, bool)
            or dismissed_at >= now_ms - _RUNNER_LOG_WARNINGS_TOUCH_INTERVAL_MS
        ):
            continue
        try:
            store.patch_namespace(
                user_id,
                RUNNER_LOG_WARNINGS_NAMESPACE,
                {flag: now_ms},
                create_if_missing=create_if_missing,
            )
        except (UserPreferencesValidationError, UserPreferencesUserNotFoundError):
            continue
        touched += 1
    return touched


@dataclass(frozen=True)
class ApprovalTimeout:
    """
    Resolved approval / question wait setting for one session owner.

    :param timeout_s: Wait budget in seconds, e.g. ``3000.0``.
    :param stop_turn: Whether the deadline stops the turn instead of
        falling back to the harness's native timeout behaviour.
    :param async_approvals: Whether an eligible approval is deferred
        ("deny now, approve later") instead of parking the turn. The
        timeout fields above do not apply while it is on.
    """

    timeout_s: float
    stop_turn: bool
    async_approvals: bool = True


def read_approval_timeout(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
) -> ApprovalTimeout:
    """
    Read one owner's approval-timeout preference, defaulting on any gap.

    The hook path must never fail on a malformed preference row: a
    missing store / owner / namespace, a non-object value, an invalid
    field, or a row that fails store validation all resolve to the
    default. ``timeoutMinutes`` is clamped to 1..1380 so the server
    always answers before the host-side client budgets give up;
    ``asyncApprovals`` takes any non-bool (including absence) as the
    default, which is on.

    :param store: Preferences store, or ``None`` when the server has no
        synced preferences.
    :param owner: Session owner whose setting applies, or ``None`` when
        the session has no resolvable owner.
    :returns: The owner's :class:`ApprovalTimeout`, or the default.
    """
    default = ApprovalTimeout(
        timeout_s=float(APPROVAL_TIMEOUT_DEFAULT_MINUTES) * 60.0,
        stop_turn=True,
    )
    if store is None or owner is None:
        return default
    try:
        envelope = store.get(owner)
    except UserPreferencesValidationError:
        return default
    if not isinstance(envelope, dict):
        return default
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return default
    value = settings.get(APPROVAL_TIMEOUT_NAMESPACE)
    if not isinstance(value, dict):
        return default
    raw_minutes = value.get("timeoutMinutes")
    if isinstance(raw_minutes, int) and not isinstance(raw_minutes, bool):
        minutes = min(max(raw_minutes, APPROVAL_TIMEOUT_MIN_MINUTES), APPROVAL_TIMEOUT_MAX_MINUTES)
        timeout_s = float(minutes) * 60.0
    else:
        timeout_s = default.timeout_s
    raw_stop = value.get("stopTurn")
    stop_turn = raw_stop if isinstance(raw_stop, bool) else True
    raw_async = value.get("asyncApprovals")
    async_approvals = raw_async if isinstance(raw_async, bool) else True
    return ApprovalTimeout(
        timeout_s=timeout_s,
        stop_turn=stop_turn,
        async_approvals=async_approvals,
    )


SESSION_COLLAB_NAMESPACE = "session_collab"


class ChoiceConversionProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_revision: StrictStr
    mapping_fingerprint: Annotated[StrictStr, Field(min_length=1)]
    replaced_paths: Annotated[tuple[tuple[StrictStr | StrictInt, ...], ...], Field(min_length=1)]
    new_rule_ids: Annotated[tuple[StrictStr, ...], Field(min_length=1)]


@dataclass(frozen=True)
class LegacyChoiceConversionPlan:
    """A freshly verified server plan; never reconstructed from the client proof."""

    mapping_fingerprint: str
    target: SessionChoice
    replaced_paths: tuple[tuple[str | int, ...], ...]
    new_rule_ids: tuple[str, ...]


ChoiceConversionPlanner = Callable[[str, SessionChoice], LegacyChoiceConversionPlan]


def _legacy_choice_values(document: dict[str, Any]) -> dict[tuple[str | int, ...], Any]:
    values: dict[tuple[str | int, ...], Any] = {
        ("limits", pool): value for pool, value in document.get("limits", {}).items()
    }
    links: list[tuple[tuple[str | int, ...], dict[str, Any]]] = [
        (("presets", index, "links", position), link)
        for index, preset in enumerate(document.get("presets", []))
        for position, link in enumerate(preset["links"])
    ]
    links.extend(
        (("hosts", host, work, tier_index, row_index, "links", position), link)
        for host, types in document.get("hosts", {}).items()
        for work, tiers in types.items()
        for tier_index, tier in enumerate(tiers)
        for row_index, row in enumerate(tier)
        for position, link in enumerate(row["links"])
    )
    for path, link in links:
        if link.get("maxRunning") is not None:
            cap_path: tuple[str | int, ...] = (*path, "maxRunning")
            values[cap_path] = link["maxRunning"]
    return values


def validate_legacy_conversion(
    stored: SessionChoice,
    incoming: SessionChoice,
    proof: ChoiceConversionProof,
    plan: LegacyChoiceConversionPlan,
    source_revision: str,
) -> None:
    """Bind a conversion to current mapping, exact target and unchanged legacy leftovers."""
    from omnigent.server.session_choice import (
        ChoiceRevisionConflict,
        choice_document,
        normalize_rows,
    )

    if (
        proof.source_revision != source_revision
        or proof.mapping_fingerprint != plan.mapping_fingerprint
        or proof.replaced_paths != plan.replaced_paths
        or proof.new_rule_ids != plan.new_rule_ids
        or len(set(proof.replaced_paths)) != len(proof.replaced_paths)
        or len(set(proof.new_rule_ids)) != len(proof.new_rule_ids)
        or incoming.schema_version != 2
        or plan.target.schema_version != 2
    ):
        raise ChoiceRevisionConflict(
            "Conversion changed. Read and preview it again before saving."
        )
    before: dict[str, Any] = choice_document(stored)
    after: dict[str, Any] = choice_document(incoming)
    expected = choice_document(normalize_rows(plan.target, stored)[0])
    legacy = _legacy_choice_values(before)
    if (
        any(path not in legacy for path in proof.replaced_paths)
        or _legacy_choice_values(after)
        != {path: value for path, value in legacy.items() if path not in proof.replaced_paths}
        or after != expected
    ):
        raise ChoiceRevisionConflict(
            "Conversion target changed or removes unmapped legacy limits."
        )
    old_rules = before.get("limitRules", [])
    new_ids = set(proof.new_rule_ids)
    target_rules = after["limitRules"]
    if (
        any(rule["id"] in new_ids for rule in old_rules)
        or [rule for rule in target_rules if rule["id"] not in new_ids] != old_rules
        or {rule["id"] for rule in target_rules if rule["id"] in new_ids} != new_ids
    ):
        raise ChoiceRevisionConflict(
            "Conversion must preserve existing rules and add its planned IDs."
        )


def _choice_configuration_error(value: Any) -> dict[str, Any] | None:
    from omnigent.server.session_choice import parse_session_choice

    if value is None:
        return None
    version = value.get("schemaVersion", 1) if isinstance(value, dict) else None
    try:
        validate_session_choice_size(value)
        parse_session_choice(value)
    except ValidationError as exc:
        return {
            "state": "unsupported"
            if type(version) is int and version not in (1, 2)
            else "invalid",
            "schemaVersion": version,
            "issues": [
                {"path": list(error["loc"]), "reason": error["msg"]} for error in exc.errors()
            ],
        }
    except ValueError as exc:
        return {
            "state": "invalid",
            "schemaVersion": version,
            "issues": [{"path": [], "reason": str(exc)}],
        }
    return None


def _approval_preference(value: Any, *, persisted: bool = False) -> Any:
    if not isinstance(value, dict) or not {
        "standingPassDefault",
        "standingApprovalDefault",
    }.intersection(value):
        return value
    result = {
        key: item
        for key, item in value.items()
        if key not in {"standingPassDefault", "standingApprovalDefault"}
    }
    result["standingPassDefault" if persisted else "standingApprovalDefault"] = value.get(
        "standingPassDefault", value.get("standingApprovalDefault")
    )
    return result


@dataclass(frozen=True)
class CollabSettings:
    """
    Resolved session-collaboration settings for one session owner.

    :param enabled: Whether session collaboration features are on.
    :param session_restrictions: Which agent sessions may open or unarchive sessions.
    :param open_rate_count: Sessions one owner may open (open + child create) per window.
    :param open_rate_window_s: Open-rate window in seconds.
    :param relay_depth_max: Maximum relay hops before a message is parked.
    :param pair_rate_count: Messages allowed between one sender/receiver session pair per window.
    :param pair_rate_window_s: Pair-rate window in seconds.
    :param sender_rate_count: Messages one sender session may send per window.
    :param sender_rate_window_s: Sender-rate window in seconds.
    :param duplicate_window_s: Window for suppressing an identical retry
        on the same thread; past it, a resend still drops while the
        earlier copy is undelivered.
    :param undelivered_ttl_s: Lifetime of undelivered messages in seconds.
    :param flow_timer_enabled: Whether collaboration flow timers are on.
    :param keep_warm_enabled: Whether idle active-zone children are kept
        warm. Off by default.
    :param keep_warm_claude_interval_s: Keep-warm interval for Claude Code
        children, in seconds.
    :param keep_warm_codex_interval_s: Keep-warm interval for Codex children,
        in seconds.
    :param keep_warm_max_s: Longest keep-warm run per child, in seconds.
    """

    enabled: bool = True
    reach: PeerReach | None = field(default_factory=PeerReach)
    session_restrictions: Literal["off", "subagents", "all"] = "subagents"
    open_rate_count: int = 10
    open_rate_window_s: int = 60
    relay_depth_max: int = 30
    pair_rate_count: int = 6
    pair_rate_window_s: int = 60
    sender_rate_count: int = 60
    sender_rate_window_s: int = 600
    duplicate_window_s: int = 60
    undelivered_ttl_s: int = 86400
    flow_timer_enabled: bool = True
    keep_warm_enabled: bool = False
    keep_warm_claude_interval_s: int = 3300
    keep_warm_codex_interval_s: int = 1500
    keep_warm_max_s: int = 28800
    child_cap: int | None = None
    auto_rotation_enabled: bool = False
    auto_rotation_compactions: int = 4
    auto_rotation_remaining_pct: int = 25
    standing_approval_default: list[str] = field(default_factory=list)
    quota_tight_below_pct: float = 50
    quota_low_below_pct: float = 20
    quota_floor_pct: float | None = None
    quota_period_default: str | None = None
    quota_periods: dict[str, str] = field(default_factory=dict)
    quota_period_rules: list[dict[str, str]] = field(default_factory=list)
    session_choice: SessionChoice = field(default_factory=SessionChoice)
    session_choice_error: dict[str, Any] | None = None

    def quota_period(
        self,
        product: str | None,
        agent: str | None = None,
        model: str | None = None,
        *,
        groups: ProviderGroups | None = None,
    ) -> str | None:
        matches = [
            row
            for row in self.quota_period_rules
            if row["agent"] == agent
            and (
                "model" not in row
                or (
                    model is not None
                    and canonical_model(row["model"], groups or {})
                    == canonical_model(model, groups or {})
                )
            )
        ]
        if matches:
            return max(matches, key=lambda row: "model" in row)["period"]
        return self.quota_periods.get(product or "") or self.quota_period_default


_CollabFieldKind: TypeAlias = Literal["bool", "positive_int"]

# Stored JSON keys are camelCase because the web client writes them. The third
# entry names how the stored value is read: ``bool`` takes a JSON boolean and
# ``positive_int`` an int of at least 1 (never a bool). One table keeps all
# simple field mappings in a single place.
_COLLAB_SETTING_FIELDS: tuple[tuple[str, str, _CollabFieldKind], ...] = (
    ("enabled", "enabled", "bool"),
    ("openRateCount", "open_rate_count", "positive_int"),
    ("openRateWindowSeconds", "open_rate_window_s", "positive_int"),
    ("relayDepthMax", "relay_depth_max", "positive_int"),
    ("pairRateCount", "pair_rate_count", "positive_int"),
    ("pairRateWindowSeconds", "pair_rate_window_s", "positive_int"),
    ("senderRateCount", "sender_rate_count", "positive_int"),
    ("senderRateWindowSeconds", "sender_rate_window_s", "positive_int"),
    ("duplicateWindowSeconds", "duplicate_window_s", "positive_int"),
    ("undeliveredTtlSeconds", "undelivered_ttl_s", "positive_int"),
    ("flowTimerEnabled", "flow_timer_enabled", "bool"),
    ("childKeepWarmEnabled", "keep_warm_enabled", "bool"),
    ("autoRotationEnabled", "auto_rotation_enabled", "bool"),
    ("childKeepWarmClaudeIntervalSeconds", "keep_warm_claude_interval_s", "positive_int"),
    ("childKeepWarmCodexIntervalSeconds", "keep_warm_codex_interval_s", "positive_int"),
    ("childKeepWarmMaxSeconds", "keep_warm_max_s", "positive_int"),
)

# Keep-warm windows as stored (seconds). The web enforces the same ranges, but
# the reader takes any positive int, so the sweeper works on clamped values.
KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S = (300, 3540)
KEEP_WARM_CODEX_INTERVAL_BOUNDS_S = (300, 1740)
KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S = (300, 3540)
KEEP_WARM_MAX_BOUNDS_S = (3600, 172800)
KEEP_WARM_COLD_AFTER_BOUNDS_S = (60, 172800)


def clamp_keep_warm(settings: CollabSettings) -> tuple[int, int, int]:
    """
    Clamp the keep-warm windows to their supported bounds, in seconds.

    :param settings: Resolved collaboration settings.
    :returns: ``(claude_interval_s, codex_interval_s, max_s)``.
    """

    def _clamped(value: int, bounds: tuple[int, int]) -> int:
        low, high = bounds
        return min(max(value, low), high)

    return (
        _clamped(settings.keep_warm_claude_interval_s, KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S),
        _clamped(settings.keep_warm_codex_interval_s, KEEP_WARM_CODEX_INTERVAL_BOUNDS_S),
        _clamped(settings.keep_warm_max_s, KEEP_WARM_MAX_BOUNDS_S),
    )


def _parse_collab_value(kind: _CollabFieldKind, raw: Any) -> Any | None:
    """Return *raw* when it matches the field's kind, else ``None``."""
    match kind:
        case "bool":
            return raw if isinstance(raw, bool) else None
        case "positive_int":
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
            return None


_QUOTA_PERIOD_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")


def _collab_percentage(raw: Any, minimum: float, maximum: float) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        number = float(raw)
    except OverflowError:
        return None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return number


def _parse_collab_settings(value: Any, *, strict_standing: bool = False) -> CollabSettings:
    """Resolve one stored ``session_collab`` namespace value, defaulting per field."""
    if not isinstance(value, dict):
        return CollabSettings()
    resolved: dict[str, Any] = {}
    try:
        resolved["reach"] = PeerReach.parse(value)
    except ValueError:
        resolved["reach"] = None
    from omnigent.server.session_choice import parse_session_choice

    if "sessionChoice" in value:
        raw_choice = value["sessionChoice"]
        error = _choice_configuration_error(raw_choice)
        if error is not None:
            resolved["session_choice_error"] = error
        elif raw_choice is not None:
            resolved["session_choice"] = parse_session_choice(raw_choice)
    from omnigent.server.standing_approval import approval_strings

    try:
        # The expand release still writes the old key, including explicit revocations.
        resolved["standing_approval_default"] = approval_strings(
            value.get("standingPassDefault", value.get("standingApprovalDefault", []))
        )
    except ValueError:
        if strict_standing:
            raise UserPreferencesValidationError("Invalid standing approval defaults") from None
        resolved["standing_approval_default"] = []
    mode = value.get("sessionRestrictions")
    if isinstance(mode, str) and mode in {"off", "subagents", "all"}:
        resolved["session_restrictions"] = mode
    for json_key, field_name, kind in _COLLAB_SETTING_FIELDS:
        parsed = _parse_collab_value(kind, value.get(json_key))
        if parsed is not None:
            resolved[field_name] = parsed
    child_cap = _parse_collab_value("positive_int", value.get("childCap"))
    if child_cap is not None:
        resolved["child_cap"] = child_cap
    for key, name, upper in (
        ("autoRotationCompactions", "auto_rotation_compactions", 20),
        ("autoRotationRemainingPct", "auto_rotation_remaining_pct", 90),
    ):
        raw = value.get(key)
        if type(raw) is int and 1 <= raw <= upper:
            resolved[name] = raw
    low = _collab_percentage(value.get("quotaLowBelowPct"), 0, 100)
    tight = _collab_percentage(value.get("quotaTightBelowPct"), 0, 100)
    if low is not None and tight is not None and 0 < low < tight:
        resolved["quota_low_below_pct"] = low
        resolved["quota_tight_below_pct"] = tight
    floor = _collab_percentage(value.get("quotaFloorPct"), 0, 100)
    if floor is not None:
        resolved["quota_floor_pct"] = floor
    period_default = value.get("quotaPeriodDefault")
    if isinstance(period_default, str) and _QUOTA_PERIOD_PATTERN.fullmatch(period_default):
        resolved["quota_period_default"] = period_default
    periods = value.get("quotaPeriods")
    if isinstance(periods, dict):
        from omnigent.harness_plugins import native_agents

        products = {agent.key for agent in native_agents()}
        resolved["quota_periods"] = {
            product: period
            for product, period in periods.items()
            if product in products
            and isinstance(period, str)
            and _QUOTA_PERIOD_PATTERN.fullmatch(period)
        }
    rules = value.get("quotaPeriodRules")
    if isinstance(rules, list):
        resolved["quota_period_rules"] = [
            {key: row[key] for key in ("agent", "model", "period") if key in row}
            for row in rules
            if isinstance(row, dict)
            and isinstance(row.get("agent"), str)
            and bool(row["agent"].strip())
            and (
                "model" not in row
                or (isinstance(row["model"], str) and bool(row["model"].strip()))
            )
            and isinstance(row.get("period"), str)
            and _QUOTA_PERIOD_PATTERN.fullmatch(row["period"])
        ]
    return CollabSettings(**resolved)


def _validate_collab_reach(value: Any) -> None:
    """Reject invalid explicitly supplied policy fields without changing defaults."""
    if not isinstance(value, dict):
        raise UserPreferencesValidationError("session_collab preferences must be an object")
    if "enabled" in value and not isinstance(value["enabled"], bool):
        raise UserPreferencesValidationError("session_collab.enabled must be a boolean")
    try:
        PeerReach.parse(value)
    except ValueError as exc:
        raise UserPreferencesValidationError(str(exc)) from exc


def _legacy_collab_reset(existing: dict[str, Any]) -> dict[str, Any]:
    protected = {
        key: existing[key]
        for key in ("sessionChoice", "childPeerReach", "crossTreeInitiator")
        if key in existing
    }
    if existing.get("enabled") is False:
        protected["enabled"] = False
    return protected


def read_collab_settings(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
    *,
    strict: bool = False,
    strict_standing: bool = False,
) -> CollabSettings:
    """
    Read one owner's session-collaboration settings, defaulting on any gap.

    The collaboration path must never fail on a malformed preference row: a
    missing store / owner / namespace, a non-object value, an invalid field,
    a row that fails store validation, or a database error all resolve to the
    fail-safe defaults unless ``strict=True`` is requested by a fail-closed
    recovery caller. A boolean field accepts only a JSON boolean; an integer
    field accepts only an integer (not a bool) of at least 1. Unknown keys are
    ignored.

    :param store: Preferences store, or ``None`` when the server has no
        synced preferences.
    :param owner: Session owner whose settings apply, or ``None`` when the
        session has no resolvable owner.
    :param strict: When ``True``, propagate read/validation failures while
        still returning defaults for genuinely missing preferences.
    :returns: The owner's :class:`CollabSettings`, or the defaults.
    """
    if store is None or owner is None:
        return CollabSettings()
    reads = quota_reads() if not (strict or strict_standing) else None
    key = (id(store), owner)
    if reads is not None and key in reads.settings:
        return reads.settings[key]
    try:
        if strict or strict_standing:
            with without_quota_reads():
                envelope = store.get(owner)
        else:
            envelope = store.get(owner)
    except UserPreferencesValidationError:
        if strict:
            raise
        return CollabSettings()
    except SQLAlchemyError:
        if strict:
            raise
        logger.warning(
            "Failed to read session collaboration preferences for %s", owner, exc_info=True
        )
        return CollabSettings()
    if envelope is None:
        return CollabSettings()
    if not isinstance(envelope, dict):
        if strict:
            raise UserPreferencesValidationError("Preferences envelope must be an object")
        return CollabSettings()
    settings = envelope.get("settings")
    if settings is None:
        return CollabSettings()
    if not isinstance(settings, dict):
        if strict:
            raise UserPreferencesValidationError("Preferences settings must be an object")
        return CollabSettings()
    raw_collab = settings.get(SESSION_COLLAB_NAMESPACE)
    if raw_collab is None:
        return CollabSettings()
    if not isinstance(raw_collab, dict):
        if strict:
            raise UserPreferencesValidationError("session_collab preferences must be an object")
        return CollabSettings()
    parsed = _parse_collab_settings(raw_collab, strict_standing=strict_standing)
    if reads is not None and key in reads.preferences:
        reads.settings[key] = parsed
    if strict:
        _validate_collab_reach(raw_collab)
        if parsed.session_choice_error is not None:
            raise UserPreferencesValidationError("sessionChoice preferences are invalid")
        rules = raw_collab.get("quotaPeriodRules")
        if rules is not None and not isinstance(rules, list):
            raise UserPreferencesValidationError("quotaPeriodRules must be a list")
    return parsed


def read_authoritative_collab_policy(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
) -> tuple[CollabSettings, ProviderGroups]:
    """Read collab settings and provider aliases from one strict envelope snapshot."""
    if store is None or owner is None:
        return CollabSettings(), {}
    with without_quota_reads():
        envelope = store.get(owner)
    if envelope is None:
        return CollabSettings(), {}
    if not isinstance(envelope, dict):
        raise UserPreferencesValidationError("Preferences envelope must be an object")
    settings = envelope.get("settings")
    if settings is None:
        return CollabSettings(), {}
    if not isinstance(settings, dict):
        raise UserPreferencesValidationError("Preferences settings must be an object")
    raw_collab = settings.get(SESSION_COLLAB_NAMESPACE)
    if raw_collab is None:
        collab = CollabSettings()
    elif not isinstance(raw_collab, dict):
        raise UserPreferencesValidationError("session_collab preferences must be an object")
    else:
        collab = _parse_collab_settings(raw_collab)
        _validate_collab_reach(raw_collab)
        if collab.session_choice_error is not None:
            raise UserPreferencesValidationError("sessionChoice preferences are invalid")
        rules = raw_collab.get("quotaPeriodRules")
        if rules is not None and not isinstance(rules, list):
            raise UserPreferencesValidationError("quotaPeriodRules must be a list")
    raw_aliases = settings.get(ALIASES_NAMESPACE)
    if raw_aliases is None:
        groups: ProviderGroups = {}
    else:
        if not isinstance(raw_aliases, dict):
            raise UserPreferencesValidationError("Provider aliases preferences must be an object")
        groups = provider_groups(alias_pairs(raw_aliases))
    return collab, groups


KEEP_WARM_NAMESPACE = "keep_warm"
KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S = 3300
KEEP_WARM_CODEX_DEFAULT_INTERVAL_S = 1500
KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S = 1500
KEEP_WARM_DEFAULT_MAX_S = 14400
KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S = 0
_KEEP_WARM_FAMILIES = ("claude", "codex", "pi", "antigravity")
_SERVER_KEEP_WARM_FAMILIES = ("claude", "codex", "antigravity")


@dataclass(frozen=True)
class AgentKeepWarm:
    """
    Stored keep-warm row for one agent.

    :param main: Whether this agent's main sessions are kept warm.
    :param child: Whether this agent's active children are kept warm.
    :param interval_s: Stored ping interval in seconds, or ``None`` when the
        row takes the family default.
    :param max_s: Longest keep-warm run per session, in seconds.
    :param cold_after_s: Idle seconds after which the agent's sessions read
        cold, ``0`` when they never do, or ``None`` for the per-family rule.
    """

    main: bool
    child: bool
    interval_s: int | None
    max_s: int
    cold_after_s: int | None = None


def _default_keep_warm_row() -> AgentKeepWarm:
    return AgentKeepWarm(False, False, None, KEEP_WARM_DEFAULT_MAX_S)


_LAYER_FIELDS = ("main", "child", "intervalSeconds", "maxSeconds", "coldAfterSeconds")
_LAYER_COLUMN_FIELDS = frozenset({"main", "child", "maxSeconds", "coldAfterSeconds"})
_MISSING = object()


@dataclass(frozen=True)
class KeepWarmLayers:
    """
    Layered keep-warm records; each mapping holds only fields set at that level.

    :param corner: Fields set for every agent on every host.
    :param hosts: Host id to the fields set in that host's column; never holds
        ``intervalSeconds`` because the range depends on the agent.
    :param agents: Row key (template, agent or ``harness:x``) to its fields.
    :param cells: Host id, then row key, to the fields set in that cell.
    :param host_wins: Hosts whose column beats agent rows.
    """

    corner: Mapping[str, Any]
    hosts: Mapping[str, Mapping[str, Any]]
    agents: Mapping[str, Mapping[str, Any]]
    cells: Mapping[str, Mapping[str, Mapping[str, Any]]]
    host_wins: frozenset[str]


@dataclass(frozen=True)
class KeepWarmSettings:
    """
    Resolved ``keep_warm`` namespace for one session owner.

    :param agents: Exception rows keyed by template, agent, or harness id.
    :param default: Fallback row for sessions without an exception.
    :param host_offline_archive_s: Seconds a host stays offline before its
        children auto-archive; ``0`` disables auto-archive.
    :param migrated_from_legacy_at: Unix time of the one-time legacy
        migration, or ``None`` when it never ran.
    :param present: Whether the ``keep_warm`` namespace exists in the stored
        envelope; the legacy migration runs only when it does not.
    :param cells: Host-keyed whitelist, or ``None`` to use legacy rows.
        An empty dictionary disables warming everywhere.
    :param migrated_to_cells_at: Unix time when the whitelist was persisted.
    :param layers: Layered records, or ``None`` for the legacy/cells shapes.
    :param migrated_to_layers_at: Unix time when layered records were persisted.
    """

    agents: dict[str, AgentKeepWarm]
    host_offline_archive_s: int
    migrated_from_legacy_at: int | None
    present: bool
    default: AgentKeepWarm = field(default_factory=_default_keep_warm_row)
    cells: dict[str, dict[str, AgentKeepWarm]] | None = None
    migrated_to_cells_at: int | None = None
    layers: KeepWarmLayers | None = None
    migrated_to_layers_at: int | None = None


@dataclass(frozen=True)
class KeepWarmIdentity:
    """One authoritative agent route included in the conversion snapshot."""

    agent_id: str | None
    harness: str | None
    template_id: str | None = None


@dataclass(frozen=True)
class ResolvedAgentKeepWarm:
    """
    One agent's keep-warm row resolved for a family: defaults applied, clamped.

    :param main: Whether this agent's main sessions are kept warm.
    :param child: Whether this agent's active children are kept warm.
    :param interval_s: Effective ping interval in seconds, clamped to the
        family bounds.
    :param max_s: Effective run cap in seconds, clamped to the shared bounds.
    """

    main: bool
    child: bool
    interval_s: int
    max_s: int


def _default_keep_warm_settings(*, present: bool = False) -> KeepWarmSettings:
    return KeepWarmSettings(
        agents={},
        host_offline_archive_s=KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
        migrated_from_legacy_at=None,
        present=present,
    )


def _parse_keep_warm_row(value: dict[str, Any], *, default: bool = False) -> AgentKeepWarm:
    raw_cold = value.get("coldAfterSeconds")
    interval_s = (
        None if default else _parse_collab_value("positive_int", value.get("intervalSeconds"))
    )
    max_s = _parse_collab_value("positive_int", value.get("maxSeconds"))
    if isinstance(raw_cold, int) and not isinstance(raw_cold, bool) and raw_cold >= 0:
        low, high = KEEP_WARM_COLD_AFTER_BOUNDS_S
        cold_after_s = 0 if raw_cold == 0 else min(max(raw_cold, low), high)
    else:
        cold_after_s = None
    return AgentKeepWarm(
        main=value.get("main") is True,
        child=value.get("child") is True,
        interval_s=interval_s,
        max_s=max_s if max_s is not None else KEEP_WARM_DEFAULT_MAX_S,
        cold_after_s=cold_after_s,
    )


def read_keep_warm_settings(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
) -> KeepWarmSettings:
    """
    Read one owner's keep-warm settings, defaulting on any gap.

    The keep-warm path must never fail on a malformed preference row: a
    missing store / owner / namespace, a non-object namespace value, an
    invalid field, a row that fails store validation, or a database error all
    resolve to the fail-safe defaults. Per agent row, ``main`` / ``child``
    accept only a JSON boolean (anything else reads ``False``),
    ``intervalSeconds`` accepts only a positive int (anything else reads
    ``None`` = the family default) and ``maxSeconds`` a positive int (else the
    default); ``coldAfterSeconds`` accepts a non-negative int and clamps to
    the cold-after bounds (``0`` stays ``0`` = never cold, anything else
    invalid reads ``None`` = the per-family rule); a row that is not an
    object is skipped. The sibling ``default`` row uses the same fields, but
    its interval always uses the harness family's default.
    ``hostOfflineArchiveSeconds`` accepts a non-negative int and clamps to the
    shared keep-warm bounds (``0`` stays ``0`` = disabled). A namespace that
    exists but holds garbage still reports ``present=True``, so the legacy
    migration stays a no-op for it. Unknown keys are ignored.

    :param store: Preferences store, or ``None`` when the server has no
        synced preferences.
    :param owner: Session owner whose settings apply, or ``None`` when the
        session has no resolvable owner.
    :returns: The owner's :class:`KeepWarmSettings`, or the defaults.
    """
    if store is None or owner is None:
        return _default_keep_warm_settings()
    try:
        envelope = store.get(owner)
    except UserPreferencesValidationError:
        return _default_keep_warm_settings()
    except SQLAlchemyError:
        rollback_shared_reads()
        logger.warning("Failed to read keep-warm preferences for %s", owner, exc_info=True)
        return _default_keep_warm_settings()
    if not isinstance(envelope, dict):
        return _default_keep_warm_settings()
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return _default_keep_warm_settings()
    if KEEP_WARM_NAMESPACE not in settings:
        return _default_keep_warm_settings()
    value = settings[KEEP_WARM_NAMESPACE]
    return _parse_keep_warm_settings(value)


def _parse_keep_warm_layer_record(value: Any, *, allow_interval: bool) -> dict[str, Any]:
    """Keep only the fields a level sets, with the stored types the reader uses."""
    if not isinstance(value, dict):
        return {}
    record: dict[str, Any] = {}
    if isinstance(value.get("main"), bool):
        record["main"] = value["main"]
    if isinstance(value.get("child"), bool):
        record["child"] = value["child"]
    if allow_interval:
        interval = _parse_collab_value("positive_int", value.get("intervalSeconds"))
        if interval is not None:
            record["intervalSeconds"] = interval
    max_s = _parse_collab_value("positive_int", value.get("maxSeconds"))
    if max_s is not None:
        record["maxSeconds"] = max_s
    if "coldAfterSeconds" in value:
        raw_cold = value["coldAfterSeconds"]
        if raw_cold is None:
            record["coldAfterSeconds"] = None
        elif isinstance(raw_cold, int) and not isinstance(raw_cold, bool) and raw_cold >= 0:
            low, high = KEEP_WARM_COLD_AFTER_BOUNDS_S
            record["coldAfterSeconds"] = 0 if raw_cold == 0 else min(max(raw_cold, low), high)
    return record


def _parse_keep_warm_layers(value: Any) -> KeepWarmLayers | None:
    """Parse layered records; ``None`` marks an unusable value for the fail-safe."""
    if not isinstance(value, dict):
        return None
    corner = _parse_keep_warm_layer_record(value.get("corner"), allow_interval=False)
    hosts: dict[str, dict[str, Any]] = {}
    raw_hosts = value.get("hosts")
    if isinstance(raw_hosts, dict):
        for host_id, record in raw_hosts.items():
            hosts[host_id] = _parse_keep_warm_layer_record(record, allow_interval=False)
    agents: dict[str, dict[str, Any]] = {}
    raw_agents = value.get("agents")
    if isinstance(raw_agents, dict):
        for key, record in raw_agents.items():
            agents[key] = _parse_keep_warm_layer_record(record, allow_interval=True)
    cells: dict[str, dict[str, dict[str, Any]]] = {}
    raw_cells = value.get("cells")
    if isinstance(raw_cells, dict):
        for host_id, rows in raw_cells.items():
            if not isinstance(rows, dict):
                continue
            cells[host_id] = {
                key: _parse_keep_warm_layer_record(record, allow_interval=True)
                for key, record in rows.items()
            }
    raw_wins = value.get("hostWins")
    if isinstance(raw_wins, dict):
        host_wins = frozenset(host for host, marked in raw_wins.items() if marked)
    elif isinstance(raw_wins, list):
        host_wins = frozenset(host for host in raw_wins if isinstance(host, str))
    else:
        host_wins = frozenset()
    return KeepWarmLayers(
        corner=corner, hosts=hosts, agents=agents, cells=cells, host_wins=host_wins
    )


def _parse_keep_warm_settings(value: Any) -> KeepWarmSettings:
    """Parse one namespace, including an explicitly empty whitelist."""
    if not isinstance(value, dict):
        return _default_keep_warm_settings(present=True)
    agents: dict[str, AgentKeepWarm] = {}
    raw_agents = value.get("agents")
    if isinstance(raw_agents, dict):
        for agent_id, row in raw_agents.items():
            if not isinstance(row, dict):
                continue
            agents[agent_id] = _parse_keep_warm_row(row)
    raw_default = value.get("default")
    default = (
        _parse_keep_warm_row(raw_default, default=True)
        if isinstance(raw_default, dict)
        else _default_keep_warm_row()
    )
    raw_host = value.get("hostOfflineArchiveSeconds")
    if isinstance(raw_host, int) and not isinstance(raw_host, bool) and raw_host >= 0:
        host_offline_archive_s = clamp_host_offline_archive_s(raw_host)
    else:
        host_offline_archive_s = KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S
    raw_migrated = value.get("migratedFromLegacyAt")
    migrated_from_legacy_at = (
        raw_migrated
        if isinstance(raw_migrated, int) and not isinstance(raw_migrated, bool)
        else None
    )
    raw_cells = value.get("cells")
    cells = None
    if isinstance(raw_cells, dict):
        cells = {
            host_id: {
                key: _parse_keep_warm_row(row)
                for key, row in rows.items()
                if isinstance(row, dict)
            }
            for host_id, rows in raw_cells.items()
            if isinstance(rows, dict)
        }
    raw_cells_at = value.get("migratedToCellsAt")
    layers = None
    if "layers" in value and value["layers"] is not None:
        layers = _parse_keep_warm_layers(value["layers"])
        if layers is None:
            logger.warning(
                "Ignoring an unparsable keep-warm layers value; using the earlier shape"
            )
    raw_layers_at = value.get("migratedToLayersAt")
    return KeepWarmSettings(
        agents=agents,
        host_offline_archive_s=host_offline_archive_s,
        migrated_from_legacy_at=migrated_from_legacy_at,
        present=True,
        default=default,
        cells=cells,
        migrated_to_cells_at=raw_cells_at if type(raw_cells_at) is int else None,
        layers=layers,
        migrated_to_layers_at=raw_layers_at if type(raw_layers_at) is int else None,
    )


@lru_cache(maxsize=64)
def _keep_warm_family(harness: str | None) -> str | None:
    """Read one harness's keep-warm family; ``None`` when it has no channel."""
    if harness is None:
        return None
    from omnigent.harness_plugins import capability_for_harness

    capability = capability_for_harness(harness)
    family = capability.keep_warm_family if capability is not None else None
    return family if family in _KEEP_WARM_FAMILIES else None


def _keep_warm_layer_row(
    layers: KeepWarmLayers,
    *,
    template_id: str | None,
    agent_id: str | None,
    harness: str | None,
) -> Mapping[str, Any] | None:
    """First agent-level key the stored rows hold, as ``resolve_override`` picks."""
    for key in (template_id, agent_id, f"harness:{harness}" if harness else None):
        if key is not None and key in layers.agents:
            return layers.agents[key]
    return None


def resolve_keep_warm_layers(
    layers: KeepWarmLayers,
    *,
    host_id: str | None = None,
    template_id: str | None = None,
    agent_id: str | None = None,
    harness: str | None = None,
) -> AgentKeepWarm:
    """
    Apply the layered order per field: cell, marked column, row, column, corner.

    A column or the corner never holds ``intervalSeconds``. A field the
    harness cannot use is skipped at every level, the cell included: Pi keeps
    its fixed 30-minute run and ignores cold-after, and a harness with no
    keep-warm family uses nothing. Absent fields keep the built-in defaults
    the runtime applied before layered records existed.

    :param layers: Parsed layered records.
    :param host_id: Session host, or ``None`` for the no-host column.
    :param template_id: Agent template id, when the session carries one.
    :param agent_id: Bound agent id, when the session has one.
    :param harness: Effective harness id.
    :returns: The selected row, clamped later by the runtime functions.
    """
    column_id = host_id or ""
    row = _keep_warm_layer_row(layers, template_id=template_id, agent_id=agent_id, harness=harness)
    cell = None
    cell_rows = layers.cells.get(column_id, {})
    for key in (template_id, agent_id, f"harness:{harness}" if harness else None):
        if key is not None and key in cell_rows:
            cell = cell_rows[key]
            break
    column = layers.hosts.get(column_id)
    marked = column_id in layers.host_wins
    family = _keep_warm_family(harness)

    def usable(field: str) -> bool:
        if family is None:
            return False
        return family != "pi" or field not in ("intervalSeconds", "coldAfterSeconds")

    def pick(field: str) -> Any:
        if not usable(field):
            return _MISSING
        column_ok = field in _LAYER_COLUMN_FIELDS
        candidates = [cell]
        if marked:
            candidates.append(column if column_ok else None)
        candidates.append(row)
        if not marked:
            candidates.append(column if column_ok else None)
        candidates.append(layers.corner if column_ok else None)
        for record in candidates:
            if record is not None and field in record:
                return record[field]
        return _MISSING

    main = pick("main")
    child = pick("child")
    interval = pick("intervalSeconds")
    max_s = pick("maxSeconds")
    cold = pick("coldAfterSeconds")
    return AgentKeepWarm(
        main=main if isinstance(main, bool) else False,
        child=child if isinstance(child, bool) else False,
        interval_s=(
            interval
            if isinstance(interval, int) and not isinstance(interval, bool) and interval > 0
            else None
        ),
        max_s=(
            max_s
            if isinstance(max_s, int) and not isinstance(max_s, bool) and max_s > 0
            else KEEP_WARM_DEFAULT_MAX_S
        ),
        cold_after_s=(
            cold if isinstance(cold, int) and not isinstance(cold, bool) and cold >= 0 else None
        ),
    )


def keep_warm_row(
    settings: KeepWarmSettings,
    *,
    host_id: str | None = None,
    template_id: str | None = None,
    agent_id: str | None = None,
    harness: str | None = None,
) -> AgentKeepWarm:
    """Select the layered cell, the host's whitelist cell, or the legacy override."""
    from omnigent.server.session_overrides import resolve_override

    if settings.layers is not None:
        return resolve_keep_warm_layers(
            settings.layers,
            host_id=host_id,
            template_id=template_id,
            agent_id=agent_id,
            harness=harness,
        )
    rows = settings.agents if settings.cells is None else settings.cells.get(host_id or "", {})
    default = settings.default if settings.cells is None else _default_keep_warm_row()
    return resolve_override(
        rows, default, template_id=template_id, agent_id=agent_id, harness=harness
    )


def keep_warm_for_agent(
    settings: KeepWarmSettings,
    agent_id: str | None,
    family: Literal["claude", "codex", "antigravity"],
    *,
    template_id: str | None = None,
    harness: str | None = None,
    host_id: str | None = None,
) -> ResolvedAgentKeepWarm:
    """
    Resolve one session's selected whitelist cell or legacy owner row.

    A missing whitelist cell is off. A stored interval of ``None``
    takes the family default; the interval clamps to the
    family bounds and the cap to the shared keep-warm bounds.

    :param settings: The owner's resolved keep-warm settings.
    :param agent_id: Agent whose row applies, or ``None``.
    :param family: Model family, selecting the default and interval bounds.
    :returns: The resolved row; its main/child switch may be off.
    """
    row = keep_warm_row(
        settings,
        host_id=host_id,
        template_id=template_id,
        agent_id=agent_id,
        harness=harness,
    )
    if family == "claude":
        default_interval = KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S
        bounds = KEEP_WARM_CLAUDE_INTERVAL_BOUNDS_S
    elif family == "antigravity":
        default_interval = KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S
        bounds = KEEP_WARM_ANTIGRAVITY_INTERVAL_BOUNDS_S
    else:
        default_interval = KEEP_WARM_CODEX_DEFAULT_INTERVAL_S
        bounds = KEEP_WARM_CODEX_INTERVAL_BOUNDS_S
    interval = row.interval_s if row.interval_s is not None else default_interval
    low, high = bounds
    interval_s = min(max(interval, low), high)
    max_low, max_high = KEEP_WARM_MAX_BOUNDS_S
    max_s = min(max(row.max_s, max_low), max_high)
    return ResolvedAgentKeepWarm(
        main=row.main, child=row.child, interval_s=interval_s, max_s=max_s
    )


def clamp_host_offline_archive_s(value: int) -> int:
    """
    Clamp the host-offline auto-archive delay to the keep-warm bounds.

    ``0`` disables auto-archive and stays ``0``.

    :param value: Stored delay in seconds.
    :returns: The clamped delay in seconds.
    """
    if value == 0:
        return 0
    low, high = KEEP_WARM_MAX_BOUNDS_S
    return min(max(value, low), high)


def migrate_legacy_keep_warm(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
    native_agents: Iterable[tuple[str, str]],
    now: int,
) -> bool:
    """
    Run the one-time migration of the legacy child keep-warm switch.

    Runs only when the owner's ``keep_warm`` namespace is absent and the
    legacy switch was effectively on — the legacy sweeper required both
    ``session_collab.enabled`` and ``session_collab.childKeepWarmEnabled``.
    It then writes one ``{main: false, child: true}`` row per currently
    existing native agent with the legacy interval of that agent's family,
    plus the default host-offline delay and the migration timestamp. An agent
    created afterwards stays absent, hence off. The legacy keys are never
    changed or deleted. One ``store.get`` decides both the namespace's
    presence and the legacy flags: a store error logs a warning and returns
    ``False`` without writing, so a failed read cannot pass for an absent
    namespace and clobber an explicit setting on a later retry; this never
    raises.

    :param store: Preferences store, or ``None`` when the server has no
        synced preferences.
    :param owner: Owner to migrate, or ``None``.
    :param native_agents: ``(agent_id, family)`` pairs of the claude-native /
        codex-native agents existing now.
    :param now: Unix time recorded as ``migratedFromLegacyAt``.
    :returns: ``True`` when the namespace was written.
    """
    if store is None or owner is None:
        return False
    try:
        envelope = store.get(owner)
        if not isinstance(envelope, dict):
            return False
        settings = envelope.get("settings")
        if not isinstance(settings, dict):
            return False
        if KEEP_WARM_NAMESPACE in settings:
            return False
        collab = _parse_collab_settings(settings.get(SESSION_COLLAB_NAMESPACE))
        if not (collab.enabled and collab.keep_warm_enabled):
            return False
        store.patch_namespace(
            owner,
            KEEP_WARM_NAMESPACE,
            _legacy_keep_warm_namespace(collab, native_agents, now),
        )
    except (
        SQLAlchemyError,
        UserPreferencesValidationError,
        UserPreferencesUserNotFoundError,
    ):
        logger.warning("Failed to migrate legacy keep-warm settings for %s", owner, exc_info=True)
        return False
    return True


def _legacy_keep_warm_namespace(
    collab: CollabSettings, native_agents: Iterable[tuple[str, str]], now: int
) -> dict[str, Any]:
    return {
        "agents": {
            agent_id: {
                "main": False,
                "child": True,
                "intervalSeconds": (
                    collab.keep_warm_claude_interval_s
                    if family == "claude"
                    else collab.keep_warm_codex_interval_s
                ),
                "maxSeconds": KEEP_WARM_DEFAULT_MAX_S,
            }
            for agent_id, family in native_agents
        },
        "hostOfflineArchiveSeconds": KEEP_WARM_DEFAULT_HOST_OFFLINE_ARCHIVE_S,
        "migratedFromLegacyAt": now,
    }


def _effective_keep_warm(row: AgentKeepWarm, family: str | None) -> tuple[Any, ...]:
    """Compare meaningful switches and clamped runtime durations."""
    resolved_family: Literal["claude", "codex", "antigravity"] = (
        "claude" if family == "claude" else "antigravity" if family == "antigravity" else "codex"
    )
    resolved = keep_warm_for_agent(
        KeepWarmSettings({}, 0, None, True, default=row),
        None,
        resolved_family,
    )
    return (
        row.main if family else False,
        row.child if family else False,
        resolved.interval_s if family in _SERVER_KEEP_WARM_FAMILIES else None,
        min(resolved.max_s, 1800) if family == "pi" else resolved.max_s,
        row.cold_after_s,
    )


def _encode_keep_warm_cell(row: AgentKeepWarm, family: str | None) -> dict[str, Any]:
    """Omit built-ins; the caller retains off masks needed by a fallback."""
    value: dict[str, Any] = {}
    if family:
        if row.main:
            value["main"] = True
        if row.child:
            value["child"] = True
        default_interval = (
            KEEP_WARM_CLAUDE_DEFAULT_INTERVAL_S
            if family == "claude"
            else KEEP_WARM_ANTIGRAVITY_DEFAULT_INTERVAL_S
            if family == "antigravity"
            else KEEP_WARM_CODEX_DEFAULT_INTERVAL_S
        )
        if family != "pi" and row.interval_s is not None and row.interval_s != default_interval:
            value["intervalSeconds"] = row.interval_s
    if family != "pi" and row.max_s != KEEP_WARM_DEFAULT_MAX_S:
        value["maxSeconds"] = row.max_s
    if row.cold_after_s is not None:
        value["coldAfterSeconds"] = row.cold_after_s
    return value


def _materialize_keep_warm_layer(
    row: AgentKeepWarm, *, allow_interval: bool = True
) -> dict[str, Any]:
    """Write every field the stored row applies, so no level starts inheriting."""
    value: dict[str, Any] = {
        "main": row.main,
        "child": row.child,
        "maxSeconds": row.max_s,
        "coldAfterSeconds": row.cold_after_s,
    }
    if allow_interval and row.interval_s is not None:
        value["intervalSeconds"] = row.interval_s
    return value


def _keep_warm_layers_to_dict(layers: KeepWarmLayers) -> dict[str, Any]:
    """Serialize parsed layered records back to the namespace shape."""
    return {
        "corner": dict(layers.corner),
        "hosts": {host: dict(record) for host, record in layers.hosts.items()},
        "agents": {key: dict(record) for key, record in layers.agents.items()},
        "cells": {
            host: {key: dict(record) for key, record in rows.items()}
            for host, rows in layers.cells.items()
        },
        "hostWins": dict.fromkeys(sorted(layers.host_wins), True),
    }


def _convert_keep_warm_layers(
    settings: KeepWarmSettings, identities: Iterable[KeepWarmIdentity], hosts: Iterable[str]
) -> dict[str, Any]:
    """
    Materialize the legacy or cells shape into layered records without losing a route.

    Every stored row is written whole because a stored row applies whole. On
    the legacy shape a product row folds to its ``harness:x`` row under
    ``_convert_keep_warm_cells``'s rule; any snapshot identity whose result the
    fold would change keeps a row of its own, and an identity with no key to
    hold one keeps that harness from folding.
    """
    if settings.layers is not None:
        return _keep_warm_layers_to_dict(settings.layers)
    if settings.cells is not None:
        return {
            "corner": {
                "main": False,
                "child": False,
                "maxSeconds": KEEP_WARM_DEFAULT_MAX_S,
                "coldAfterSeconds": None,
            },
            "hosts": {},
            "agents": {},
            "cells": {
                host: {key: _materialize_keep_warm_layer(row) for key, row in rows.items()}
                for host, rows in settings.cells.items()
            },
            "hostWins": {},
        }

    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import harness_capabilities, product_agent_harnesses

    families = {
        harness: caps.keep_warm_family
        for harness, caps in harness_capabilities().items()
        if caps.keep_warm_family in _KEEP_WARM_FAMILIES
    }
    products = {
        harness: builtin_agent_id(name) for name, harness in product_agent_harnesses().items()
    }
    corner = _materialize_keep_warm_layer(settings.default, allow_interval=False)
    rows = {key: _materialize_keep_warm_layer(row) for key, row in settings.agents.items()}
    identities = sorted(
        set(identities),
        key=lambda item: (
            bool(item.template_id),
            item.template_id or "",
            item.agent_id or "",
            item.harness or "",
        ),
    )
    host_ids = sorted(set(hosts) | {""})

    def changed_routes(row_map: dict[str, dict[str, Any]]) -> list[KeepWarmIdentity]:
        layers = KeepWarmLayers(
            corner=corner, hosts={}, agents=row_map, cells={}, host_wins=frozenset()
        )
        changed: list[KeepWarmIdentity] = []
        for identity in identities:
            family = families.get(identity.harness or "")
            if family is None:
                continue
            for host in host_ids:
                before = keep_warm_row(
                    settings,
                    host_id=host,
                    template_id=identity.template_id,
                    agent_id=identity.agent_id,
                    harness=identity.harness,
                )
                after = resolve_keep_warm_layers(
                    layers,
                    host_id=host,
                    template_id=identity.template_id,
                    agent_id=identity.agent_id,
                    harness=identity.harness,
                )
                if _effective_keep_warm(before, family) != _effective_keep_warm(after, family):
                    changed.append(identity)
                    break
        return changed

    folded = dict(rows)
    fold_map: dict[str, str] = {}
    for harness, product in products.items():
        if harness not in families or product not in rows:
            continue
        harness_key = f"harness:{harness}"
        if harness_key in rows:
            continue
        folded.pop(product)
        folded[harness_key] = rows[product]
        fold_map[harness] = product

    for identity in changed_routes(folded):
        key = (
            identity.template_id
            if identity.template_id in settings.agents
            else (identity.agent_id or identity.template_id)
        )
        if key is None and identity.harness in fold_map:
            product = fold_map.pop(identity.harness)
            folded.pop(f"harness:{identity.harness}", None)
            folded[product] = rows[product]

    for identity in changed_routes(folded):
        key = (
            identity.template_id
            if identity.template_id in settings.agents
            else (identity.agent_id or identity.template_id)
        )
        if key is None:
            continue
        before = keep_warm_row(
            settings,
            template_id=identity.template_id,
            agent_id=identity.agent_id,
            harness=identity.harness,
        )
        folded[key] = _materialize_keep_warm_layer(before)

    # A correction can mask a route under any harness, not only a folded one.
    if changed_routes(folded):
        folded = rows

    return {
        "corner": corner,
        "hosts": {},
        "agents": folded,
        "cells": {},
        "hostWins": {},
    }


def _convert_keep_warm_cells(
    settings: KeepWarmSettings, identities: Iterable[KeepWarmIdentity], hosts: Iterable[str]
) -> dict[str, dict[str, dict[str, Any]]]:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_plugins import harness_capabilities, product_agent_harnesses

    families = {
        harness: caps.keep_warm_family
        for harness, caps in harness_capabilities().items()
        if caps.keep_warm_family in _KEEP_WARM_FAMILIES
    }
    identities = sorted(
        set(identities),
        key=lambda item: (
            bool(item.template_id),
            item.template_id or "",
            item.agent_id or "",
            item.harness or "",
        ),
    )
    cells: dict[str, dict[str, dict[str, Any]]] = {}
    products = {
        harness: builtin_agent_id(name) for name, harness in product_agent_harnesses().items()
    }
    host_ids = sorted(set(hosts) | {""})
    for host in host_ids:
        rows: dict[str, AgentKeepWarm] = {}
        encoded: dict[str, dict[str, Any]] = {}
        for harness, family in sorted(families.items()):
            row = keep_warm_row(settings, harness=harness)
            # Fold a direct product row only when no explicit harness row exists.
            if f"harness:{harness}" not in settings.agents:
                row = settings.agents.get(products.get(harness, ""), row)
            if _effective_keep_warm(row, family) != _effective_keep_warm(
                _default_keep_warm_row(), family
            ):
                key = f"harness:{harness}"
                rows[key] = row
                encoded[key] = _encode_keep_warm_cell(row, family)
        cell_settings = KeepWarmSettings({}, 0, None, True, cells={host: rows})
        for identity in identities:
            family = families.get(identity.harness or "")
            today = keep_warm_row(
                settings,
                template_id=identity.template_id,
                agent_id=identity.agent_id,
                harness=identity.harness,
            )
            after = keep_warm_row(
                cell_settings,
                host_id=host,
                template_id=identity.template_id,
                agent_id=identity.agent_id,
                harness=identity.harness,
            )
            if _effective_keep_warm(today, family) == _effective_keep_warm(after, family):
                continue
            key = (
                identity.template_id
                if identity.template_id in settings.agents
                else identity.agent_id or identity.template_id
            )
            if key is None:
                continue
            rows[key] = today
            encoded[key] = _encode_keep_warm_cell(today, family) or {"main": False, "child": False}
        converted = _parse_keep_warm_settings({"cells": {host: encoded}})
        for identity in identities:
            family = families.get(identity.harness or "")
            route = {
                "host_id": host,
                "template_id": identity.template_id,
                "agent_id": identity.agent_id,
                "harness": identity.harness,
            }
            if _effective_keep_warm(keep_warm_row(settings, **route), family) != (
                _effective_keep_warm(keep_warm_row(converted, **route), family)
            ):
                key = identity.template_id or identity.agent_id or identity.harness
                raise UserPreferencesValidationError(
                    f"Keep-warm conversion cannot preserve conflicting routes for {key!r}: "
                    f"{len(host_ids)} hosts, {len(identities)} identities"
                )
        if encoded:
            cells[host] = encoded
    return cells


WORKTREE_LOCATION_NAMESPACE = "worktree_location"


def keep_warm_revision(document: Any) -> str:
    """Return a stable content-hash revision for the stored keep_warm namespace."""
    if document is None:
        return "empty"
    encoded = json.dumps(
        document, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _check_keep_warm_stale_shape(existing: Any, value: Any) -> None:
    if (
        isinstance(existing, dict)
        and "layers" in existing
        and (
            value is None
            or not isinstance(value, dict)
            or (
                "layers" not in value
                and any(key in value for key in ("agents", "default", "cells"))
            )
        )
    ):
        raise UserPreferencesValidationError(
            "This page is out of date. Reload it to change keep-warm settings."
        )


def _validate_keep_warm_partial_layers(layers: Any) -> None:
    """Validate map positions in a partial ``layers`` patch, preserving explicit null clears."""
    if not isinstance(layers, Mapping):
        raise UserPreferencesValidationError("keep_warm.layers must be an object")
    if "corner" in layers:
        corner = layers["corner"]
        if corner is not None and not isinstance(corner, Mapping):
            raise UserPreferencesValidationError(
                "keep_warm.layers.corner must be an object or null"
            )
    for section in ("hosts", "agents"):
        if section not in layers:
            continue
        entries = layers[section]
        if not isinstance(entries, Mapping):
            raise UserPreferencesValidationError(f"keep_warm.layers.{section} must be an object")
        for key, record in entries.items():
            if record is not None and not isinstance(record, Mapping):
                raise UserPreferencesValidationError(
                    f"keep_warm.layers.{section}.{key} must be an object or null"
                )
    if "cells" in layers:
        cells = layers["cells"]
        if not isinstance(cells, Mapping):
            raise UserPreferencesValidationError("keep_warm.layers.cells must be an object")
        for host_id, rows in cells.items():
            if rows is None:
                continue
            if not isinstance(rows, Mapping):
                raise UserPreferencesValidationError(
                    f"keep_warm.layers.cells.{host_id} must be an object or null"
                )
            for row_key, record in rows.items():
                if record is not None and not isinstance(record, Mapping):
                    raise UserPreferencesValidationError(
                        f"keep_warm.layers.cells.{host_id}.{row_key} must be an object or null"
                    )
    if "hostWins" in layers and not isinstance(layers["hostWins"], Mapping):
        raise UserPreferencesValidationError("keep_warm.layers.hostWins must be an object")


def validate_keep_warm_patch(value: Any, *, existing: Any = None, partial: bool = False) -> None:
    """Validate one keep_warm patch payload using the shared preferences rules."""
    if existing is not None:
        _check_keep_warm_stale_shape(existing, value)
    if value is None:
        if partial:
            raise UserPreferencesValidationError("keep_warm patch must be an object")
        return
    if partial:
        if not isinstance(value, Mapping):
            raise UserPreferencesValidationError("keep_warm patch must be an object")
        if "layers" in value:
            _validate_keep_warm_partial_layers(value["layers"])
    _validate_json(value)
    try:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise UserPreferencesValidationError("preferences strings must be valid UTF-8") from exc
    if len(serialized) > USER_PREFERENCES_MAX_BYTES:
        raise UserPreferencesValidationError(
            f"preferences exceed the {USER_PREFERENCES_MAX_BYTES // 1024} KiB limit"
        )


def _validate_worktree_location(value: Any) -> None:
    """Validate one incoming ``worktree_location`` namespace value.

    Runs on writes only (``patch_namespace`` and ``initialize``), never in
    :func:`validate_preferences_envelope`, so a value stored under an older
    template rule still reads back and the host's refusal names the rule.
    The value is an object whose only key is ``pathTemplate`` — a template
    string passing :func:`validate_worktree_path_template`, or ``null``.

    :param value: The namespace value being written.
    :raises UserPreferencesValidationError: Naming the broken rule; the
        template validator's message is surfaced unchanged.
    """
    if not isinstance(value, dict):
        raise UserPreferencesValidationError("worktree_location must be an object")
    unknown = set(value) - {"pathTemplate"}
    if unknown:
        raise UserPreferencesValidationError(
            f"unsupported worktree_location key: {sorted(unknown)[0]}"
        )
    template = value.get("pathTemplate")
    if template is None:
        return
    if not isinstance(template, str):
        raise UserPreferencesValidationError(
            "worktree_location.pathTemplate must be a string or null"
        )
    try:
        validate_worktree_path_template(template)
    except WorktreeError as exc:
        raise UserPreferencesValidationError(exc.message) from exc


def read_worktree_path_template(
    store: SqlAlchemyUserPreferencesStore | None,
    owner: str | None,
) -> str | None:
    """Read one owner's worktree location template, ``None`` on any gap.

    The worktree-create path must never fail on a malformed preference
    row: a missing store / owner / namespace, a non-object value, a
    missing or non-string ``pathTemplate``, a row that cannot be decoded
    or fails store validation, or a database error (all logged) resolve
    to ``None`` — the upstream sibling layout. A stored string is
    returned as is; the host re-validates it before rendering.

    :param store: Preferences store, or ``None`` when the server has no
        synced preferences.
    :param owner: Creating request's owner whose setting applies, or
        ``None`` when it has no resolvable owner.
    :returns: The stored template, e.g.
        ``"{entry}/.worktrees/{repo}/{branch}"``, or ``None``.
    """
    if store is None or owner is None:
        return None
    try:
        envelope = store.get(owner)
    except (UserPreferencesValidationError, ValueError, SQLAlchemyError):
        logger.warning(
            "Failed to read the worktree location preference for %s", owner, exc_info=True
        )
        return None
    if not isinstance(envelope, dict):
        return None
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return None
    value = settings.get(WORKTREE_LOCATION_NAMESPACE)
    if not isinstance(value, dict):
        return None
    template = value.get("pathTemplate")
    if not isinstance(template, str) or not template:
        return None
    return template


def _validate_json(value: Any, *, depth: int = 0) -> None:
    """Reject non-JSON values and pathological nesting before serialization."""
    if depth > 32:
        raise UserPreferencesValidationError("preferences nesting exceeds 32 levels")
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int) and not isinstance(value, bool):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise UserPreferencesValidationError("preferences numbers must be finite")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise UserPreferencesValidationError("preferences object keys must be strings")
            _validate_json(item, depth=depth + 1)
        return
    raise UserPreferencesValidationError(
        f"preferences values must be JSON-compatible, got {type(value).__name__}"
    )


_BoardRouteMode = Literal["group", "project", "host", "time", "order"]
_BoardFilterField = Literal["project", "group", "state", "host", "agent", "window", "sort"]


class _BoardSavedFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    name: str
    filters: dict[_BoardFilterField, str]


class _BoardSavedView(_BoardSavedFilter):
    mode: _BoardRouteMode
    foldShelved: bool = False
    foldedLanes: list[str] = Field(default_factory=list)


class _BoardDocFilter(BaseModel):
    """A saved documents filter: name text, suffixes, file kind and time range."""

    model_config = ConfigDict(extra="forbid", strict=True)

    id: Annotated[str, Field(min_length=1, max_length=64)]
    name: Annotated[str, Field(min_length=1, max_length=40)]
    q: Annotated[str, Field(max_length=200)] = ""
    suffix: Annotated[str, Field(max_length=200)] = ""
    kind: Literal["all", "html", "md", "image", "pdf", "other"] = "all"
    time: Literal["today", "7d", "all"] = "7d"


@with_config(ConfigDict(extra="forbid", strict=True))
class _BoardPreferences(TypedDict, total=False):
    defaultView: Literal[
        "overview", "sessions", "routes", "timeline", "documents", "history", "log", "today"
    ]
    defaultMode: _BoardRouteMode
    theme: Literal["system", "light", "dark"]
    palette: Literal["omni", "dracula", "github", "catppuccin", "gruvbox", "solarized", "nord"]
    refresh: int
    lodStation: int
    lodPhase: int
    boardHours: int
    watch: int
    focus: list[str]
    aliases: dict[str, str]
    hiddenSources: list[str]
    pinnedQuota: list[str]
    quotaOrder: Annotated[list[str], Field(max_length=64)]
    askPrefixes: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=80)]], Field(max_length=10)
    ]
    hostAliases: dict[str, str]
    pins: dict[Literal["groups", "tasks"], list[str]]
    laneOrder: list[str]
    savedViews: list[_BoardSavedView]
    savedFilters: list[_BoardSavedFilter]
    docFilters: Annotated[list[_BoardDocFilter], Field(max_length=20)]
    doneDays: Annotated[int, Field(ge=0, le=90)]
    doneMin: Annotated[int, Field(ge=0, le=50)]
    maxUnits: Annotated[int, Field(ge=1, le=50)]
    replyTier: bool
    routeScope: Literal["unfinished", "all"]
    routeRows: Literal["compact", "final"]


_BOARD_PREFERENCES_ADAPTER = TypeAdapter(_BoardPreferences)


def _validate_task_board(value: Any) -> None:
    try:
        _BOARD_PREFERENCES_ADAPTER.validate_python(value)
    except ValidationError as exc:
        field = ".".join(str(part) for part in exc.errors(include_input=False)[0]["loc"])
        raise UserPreferencesValidationError(
            f"Invalid task board preference: {field or 'task_board'}"
        ) from exc
    for key, choices in (
        ("refresh", (0, 30, 60, 300)),
        ("lodStation", (1, 2, 3)),
        ("lodPhase", (7, 14, 30)),
        ("boardHours", (12, 24, 48, 72)),
        ("watch", (60, 70, 75, 80, 85, 90)),
    ):
        if key in value and value[key] not in choices:
            raise UserPreferencesValidationError(f"Invalid task board preference: {key}")


def _normalize_legacy_task_board(value: Any) -> dict[str, Any]:
    """Salvage valid fields from the earlier permissive preference format."""
    if not isinstance(value, dict):
        return {}
    try:
        _validate_task_board(value)
    except UserPreferencesValidationError:
        normalized = {}
        for key, field in value.items():
            try:
                _validate_task_board({key: field})
            except UserPreferencesValidationError:
                continue
            normalized[key] = field
        return normalized
    return value


def _merge_task_board(
    existing: Any,
    value: dict[str, Any],
    legacy: dict[str, Any],
    alias_changes: dict[str, str | None] | None,
) -> dict[str, Any]:
    merged = {**legacy, **(existing if isinstance(existing, dict) else {}), **value}
    if alias_changes:
        aliases = {**merged.get("hostAliases", {}), **alias_changes}
        merged["hostAliases"] = {key: alias for key, alias in aliases.items() if alias is not None}
    return merged


def read_approval_timeout_raw(
    store: SqlAlchemyUserPreferencesStore | None,
    user_id: str | None,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Read the raw ``approval_timeout`` dict from ``store``, or ``{}`` on any gap."""
    if store is None or not user_id:
        return {}
    try:
        envelope = store.get(user_id)
    except Exception:
        if raise_on_error:
            raise
        logger.warning(
            "Could not read approval_timeout preferences for %s; using defaults",
            user_id,
            exc_info=True,
        )
        return {}
    if not isinstance(envelope, dict):
        return {}
    settings = envelope.get("settings")
    if not isinstance(settings, dict):
        return {}
    value = settings.get(APPROVAL_TIMEOUT_NAMESPACE)
    return dict(value) if isinstance(value, dict) else {}


def read_approval_card_policy(
    store: SqlAlchemyUserPreferencesStore | None,
    user_id: str | None,
) -> Any:
    """Resolve the owner's hardened :class:`ApprovalCardPolicy` from preferences."""
    from omnigent.server.approval_card_policy import _parse_policy_lenient

    return _parse_policy_lenient(read_approval_timeout_raw(store, user_id))


def _validate_approval_timeout_namespace(value: Any) -> None:
    if not isinstance(value, dict):
        return
    if "policy" in value and value["policy"] is not None:
        from omnigent.server.approval_card_policy import validate_approval_policy_write

        try:
            validate_approval_policy_write(value["policy"])
        except ValueError as exc:
            raise UserPreferencesValidationError(str(exc)) from exc


def validate_preferences_envelope(
    envelope: Any, *, validate_choice_size: bool = True
) -> PreferencesEnvelope:
    """Validate and copy a version-1 preferences envelope.

    ``settings`` is deliberately namespaced and allowlisted. Namespace values
    remain client-versioned JSON (for example, ``context_indicator`` is a
    string while shortcut settings are objects); the server still guarantees
    JSON-only content, bounded nesting, and a 256 KiB serialized cap.
    """
    if not isinstance(envelope, dict) or set(envelope) != {"version", "settings"}:
        raise UserPreferencesValidationError(
            "preferences must contain exactly 'version' and 'settings'"
        )
    if type(envelope["version"]) is not int or envelope["version"] != USER_PREFERENCE_VERSION:
        raise UserPreferencesValidationError("preferences version must be 1")
    settings = envelope["settings"]
    if not isinstance(settings, dict):
        raise UserPreferencesValidationError("preferences settings must be an object")
    unknown = set(settings) - USER_PREFERENCE_NAMESPACES
    if unknown:
        raise UserPreferencesValidationError(
            f"unsupported preferences namespace: {sorted(unknown)[0]}"
        )
    for value in settings.values():
        _validate_json(value)
    if TASK_BOARD_NAMESPACE in settings:
        _validate_task_board(settings[TASK_BOARD_NAMESPACE])
    if "attention" in settings:
        try:
            parse_stored_attention(settings["attention"])
        except ValueError as exc:
            raise UserPreferencesValidationError("Invalid attention settings") from exc
    if ALIASES_NAMESPACE in settings:
        try:
            alias_pairs(settings[ALIASES_NAMESPACE])
        except ValueError as exc:
            raise UserPreferencesValidationError(str(exc)) from exc
    if WORKTREE_ARCHIVE_NAMESPACE in settings:
        _validate_worktree_archive(settings[WORKTREE_ARCHIVE_NAMESPACE])
    if CHILD_IDLE_NAMESPACE in settings:
        parse_child_idle_settings(settings[CHILD_IDLE_NAMESPACE])
    if "voice_input" in settings:
        from omnigent.server.voice_input import VoiceInputSettings

        try:
            VoiceInputSettings.model_validate(settings["voice_input"])
        except ValueError as exc:
            raise UserPreferencesValidationError("Invalid voice input settings") from exc
    if TASK_BOARD_ORGANIZER_NAMESPACE in settings:
        try:
            parse_organizer_settings(settings[TASK_BOARD_ORGANIZER_NAMESPACE])
        except ValidationError as exc:
            raise UserPreferencesValidationError("Invalid task board organizer settings") from exc
    from omnigent.agent_controls import AGENT_CONTROLS_NAMESPACE
    from omnigent.server.builtin_agent_prompts import NAMESPACE, validate_prompt_preferences

    if NAMESPACE in settings:
        try:
            validate_prompt_preferences(settings[NAMESPACE])
        except ValueError as exc:
            raise UserPreferencesValidationError(str(exc)) from exc
    if APPROVAL_TIMEOUT_NAMESPACE in settings and settings[APPROVAL_TIMEOUT_NAMESPACE] is not None:
        _validate_approval_timeout_namespace(settings[APPROVAL_TIMEOUT_NAMESPACE])
    if PROMPT_SNIPPETS_NAMESPACE in settings:
        settings[PROMPT_SNIPPETS_NAMESPACE] = _validate_prompt_snippets_stored(
            settings[PROMPT_SNIPPETS_NAMESPACE]
        )

    copied: PreferencesEnvelope = {
        "version": USER_PREFERENCE_VERSION,
        "settings": deepcopy(settings),
    }
    if SESSION_COLLAB_NAMESPACE in copied["settings"]:
        copied["settings"][SESSION_COLLAB_NAMESPACE] = _approval_preference(
            copied["settings"][SESSION_COLLAB_NAMESPACE]
        )
    child_idle = copied["settings"].get(CHILD_IDLE_NAMESPACE)
    if isinstance(child_idle, dict) and "checkinInstructions" in child_idle:
        child_idle["checkinInstructions"] = normalize_checkin_instructions(
            child_idle["checkinInstructions"]
        )
    collab = copied["settings"].get(SESSION_COLLAB_NAMESPACE)
    if validate_choice_size and isinstance(collab, dict) and "sessionChoice" in collab:
        try:
            validate_session_choice_size(collab["sessionChoice"])
        except ValueError as exc:
            raise UserPreferencesValidationError(str(exc)) from exc
    shared_settings: dict[str, Any] = {}
    for key, value in copied["settings"].items():
        if key in {NAMESPACE, AGENT_CONTROLS_NAMESPACE}:
            continue
        if (
            key == SESSION_COLLAB_NAMESPACE
            and isinstance(value, dict)
            and "sessionChoice" in value
        ):
            stripped = {k: v for k, v in value.items() if k != "sessionChoice"}
            if stripped:
                shared_settings[key] = stripped
        else:
            shared_settings[key] = value
    try:
        serialized = json.dumps(
            {
                **copied,
                "settings": shared_settings,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise UserPreferencesValidationError("preferences strings must be valid UTF-8") from exc
    if len(serialized) > USER_PREFERENCES_MAX_BYTES:
        raise UserPreferencesValidationError(
            f"preferences exceed the {USER_PREFERENCES_MAX_BYTES // 1024} KiB limit"
        )
    return copied


def _settings_key(namespace: str) -> str:
    return f"{_SETTINGS_KEY_PREFIX}{namespace}"


def _encode_value(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _encode_namespace(namespace: str, value: Any) -> str:
    if namespace == SESSION_COLLAB_NAMESPACE:
        value = _approval_preference(value, persisted=True)
    return _encode_value(value)


def _namespace_max_decoded_bytes(namespace: str) -> int:
    from omnigent.agent_controls import AGENT_CONTROLS_MAX_BYTES, AGENT_CONTROLS_NAMESPACE
    from omnigent.server.builtin_agent_prompts import NAMESPACE, PROMPTS_MAX_BYTES

    if namespace == NAMESPACE:
        return PROMPTS_MAX_BYTES
    if namespace == AGENT_CONTROLS_NAMESPACE:
        return AGENT_CONTROLS_MAX_BYTES
    if namespace == SESSION_COLLAB_NAMESPACE:
        return _SESSION_COLLAB_MAX_DECODED_BYTES
    return USER_PREFERENCES_MAX_BYTES


_SettingsRows: TypeAlias = tuple[tuple[str, bytes | str], ...]


def _read_settings_rows(session: Session, user_id: str) -> _SettingsRows:
    rows = session.execute(
        select(
            SqlPreference.key,
            type_coerce(SqlPreference.value, LargeBinary),
        ).where(
            SqlPreference.workspace_id == current_workspace_id(),
            SqlPreference.user_id == user_id,
            SqlPreference.key.startswith(_SETTINGS_KEY_PREFIX),
        )
    )
    # Keep SQLite legacy text distinct from a framed binary value.
    return tuple((key, raw.tobytes() if isinstance(raw, memoryview) else raw) for key, raw in rows)


def _decode_settings_rows(
    rows: _SettingsRows,
    user_id: str,
    *,
    unreadable_namespaces: set[str] | None = None,
    skip_namespaces: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], int]:
    """Decode namespaces and bound their UTF-8 size without re-encoding large prompts."""
    from omnigent.agent_controls import AGENT_CONTROLS_NAMESPACE

    decoded_bound = 0
    settings: dict[str, Any] = {}
    for key, raw in rows:
        namespace = key[len(_SETTINGS_KEY_PREFIX) :]
        if namespace in skip_namespaces:
            continue
        try:
            text = decode(
                raw,
                max_decoded_bytes=_namespace_max_decoded_bytes(namespace),
            )
        except (ValueError, zstandard.ZstdError) as exc:
            if namespace == AGENT_CONTROLS_NAMESPACE:
                logger.warning("Ignoring unreadable agent_controls row for user %s", user_id)
                if unreadable_namespaces is not None:
                    unreadable_namespaces.add(namespace)
                continue
            raise UserPreferencesValidationError("stored preferences are invalid JSON") from exc
        if key == _ENVELOPE_VERSION_KEY:
            continue
        if text:
            decoded_bound += len(text) * (1 if text.isascii() else 4)
        try:
            value = json.loads(text or "")
            if namespace == AGENT_CONTROLS_NAMESPACE and not isinstance(value, dict):
                raise ValueError("agent_controls must be a JSON object")
            if namespace == SESSION_COLLAB_NAMESPACE:
                value = _approval_preference(value)
            if namespace == TASK_BOARD_NAMESPACE:
                value = _normalize_legacy_task_board(value)
            if namespace == "attention":
                value = normalize_stored_attention(value)
            settings[namespace] = value
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            if namespace == AGENT_CONTROLS_NAMESPACE:
                logger.warning("Ignoring corrupt JSON in agent_controls row for user %s", user_id)
                if unreadable_namespaces is not None:
                    unreadable_namespaces.add(namespace)
                continue
            raise UserPreferencesValidationError("stored preferences are invalid JSON") from exc
    return settings, decoded_bound


def _read_settings(
    session: Session,
    user_id: str,
    *,
    unreadable_namespaces: set[str] | None = None,
    skip_namespaces: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], bool]:
    """Read the user's namespace rows and whether an envelope was initialized.

    Values are decoded from raw bytes so a corrupt compression frame raises the
    store's own validation error instead of failing inside the ORM result
    processor. Decode errors on ``agent_controls`` are isolated so other
    preferences remain readable and Reset can delete the corrupt row without
    decoding it.
    """
    rows = _read_settings_rows(session, user_id)
    settings, _ = _decode_settings_rows(
        rows,
        user_id,
        unreadable_namespaces=unreadable_namespaces,
        skip_namespaces=skip_namespaces,
    )
    return settings, bool(rows)


def _assemble_envelope(
    settings: dict[str, Any], *, validate_choice_size: bool = True
) -> PreferencesEnvelope:
    """Rebuild and validate the whole envelope from decoded namespace values."""
    return validate_preferences_envelope(
        {"version": USER_PREFERENCE_VERSION, "settings": settings},
        validate_choice_size=validate_choice_size,
    )


def _require_user_row(session: Session, user_id: str, create_if_missing: bool) -> SqlUser | None:
    """Fail closed when an accounts-mode caller outlived its user row.

    The locking read of the account is the write transaction's first statement,
    ordered before any ``preferences`` row: a concurrent ``delete_user`` either
    tombstones the account first (this rejects it) or waits for this
    transaction and deletes the rows it wrote. A missing row is still never
    created here: header/OIDC identities can sync preferences without one,
    matching upstream's project-order rows.
    """
    if create_if_missing:
        return None
    row = lock_account(session, user_id)
    if row is None or row.deleted_at is not None:
        raise UserPreferencesUserNotFoundError(user_id)
    return row


def _validate_parent_approval_levels(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise UserPreferencesValidationError("Parent-approval levels must be an object")
    if set(value.keys()) != set(PARENT_APPROVAL_CLASSES):
        raise UserPreferencesValidationError("Parent-approval levels must include C1..C5")
    normalized: dict[str, str] = {}
    for cls in PARENT_APPROVAL_CLASSES:
        level = value[cls]
        if not isinstance(level, str) or level not in PARENT_APPROVAL_LEVELS:
            raise UserPreferencesValidationError("Invalid parent-approval level")
        normalized[cls] = level
    return normalized


def _validate_parent_high_risk_categories(value: object) -> list[str]:
    if not isinstance(value, list):
        raise UserPreferencesValidationError("high_risk_categories must be a list")
    selected: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item not in PARENT_HIGH_RISK_CATEGORIES:
            raise UserPreferencesValidationError("Invalid high-risk category")
        selected.add(item)
    return [cat for cat in PARENT_HIGH_RISK_CATEGORIES if cat in selected]


def normalize_parent_approval_guidance(value: object, *, field_name: str) -> str | None:
    """Validate optional parent-approval guidance text (None=default, ''=none)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserPreferencesValidationError(f"{field_name} must be text or null")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        char in {"\x00", "\ufeff"}
        or (unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\t")
        or "\u202a" <= char <= "\u202e"
        or "\u2066" <= char <= "\u2069"
        for char in normalized
    ):
        raise UserPreferencesValidationError(
            f"{field_name} contains unsupported control characters"
        )
    if normalized == "":
        return ""
    cleaned = normalized.strip()
    if not cleaned:
        raise UserPreferencesValidationError(f"{field_name} cannot contain only whitespace")
    if len(cleaned) > PARENT_APPROVAL_GUIDANCE_MAX_CHARS:
        raise UserPreferencesValidationError(
            f"{field_name} must be at most {PARENT_APPROVAL_GUIDANCE_MAX_CHARS} characters"
        )
    from omnigent.runtime import pending_elicitations

    if pending_elicitations.redact_for_c4_text(cleaned) != cleaned:
        raise UserPreferencesValidationError(
            f"Remove credentials or secret values from {field_name}"
        )
    return cleaned


def _read_parent_approval_preference(session: Session, user_id: str) -> dict[str, Any]:
    raw = session.scalar(
        select(type_coerce(SqlPreference.value, LargeBinary)).where(
            SqlPreference.workspace_id == current_workspace_id(),
            SqlPreference.user_id == user_id,
            SqlPreference.key == _PARENT_APPROVAL_PREFERENCE_KEY,
        )
    )
    if raw is None:
        return {
            "enabled": False,
            "revision": _PARENT_APPROVAL_DEFAULT_REVISION,
            "version": 1,
            "levels": None,
            "high_risk_categories": None,
            "offer_guidance": None,
            "decline_guidance": None,
        }

    try:
        value = json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "")
    except (ValueError, zstandard.ZstdError) as exc:
        raise UserPreferencesValidationError(
            "Stored parent-approval preference is invalid"
        ) from exc
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("enabled"), bool)
        or not isinstance(value.get("revision"), str)
        or not value["revision"]
        or (
            "authorization_revision" in value
            and (
                not isinstance(value["authorization_revision"], str)
                or not value["authorization_revision"]
            )
        )
    ):
        raise UserPreferencesValidationError("Stored parent-approval preference is invalid")
    if "levels" in value and value["levels"] is not None:
        value = {**value, "levels": _validate_parent_approval_levels(value["levels"])}
    high_risk_categories = (
        _validate_parent_high_risk_categories(value["high_risk_categories"])
        if "high_risk_categories" in value and value["high_risk_categories"] is not None
        else None
    )
    offer_guidance = (
        normalize_parent_approval_guidance(
            value.get("offer_guidance"), field_name="offer_guidance"
        )
        if "offer_guidance" in value
        else None
    )
    decline_guidance = (
        normalize_parent_approval_guidance(
            value.get("decline_guidance"), field_name="decline_guidance"
        )
        if "decline_guidance" in value
        else None
    )
    return {
        **value,
        "high_risk_categories": high_risk_categories,
        "offer_guidance": offer_guidance,
        "decline_guidance": decline_guidance,
    }


@dataclass(frozen=True)
class SessionChoiceSnapshot:
    document: Any = None
    generation: int = 0
    locks: Mapping[DrainLockKey, DrainLock] = field(default_factory=dict)

    @property
    def revision(self) -> str:
        return choice_revision(self.document)

    @property
    def configuration_error(self) -> dict[str, Any] | None:
        return _choice_configuration_error(self.document)

    def payload(self) -> dict[str, Any]:
        return {
            "settingsRevision": self.revision,
            "drainLocks": [lock.payload() for _, lock in sorted(self.locks.items())],
        }


def _drain_lock_state(raw: bytes | None) -> tuple[int, dict[DrainLockKey, DrainLock]]:
    if raw is None:
        return 0, {}
    document = json.loads(decode(raw, max_decoded_bytes=_DRAIN_LOCKS_MAX_BYTES) or "{}")
    locks = [DrainLock.model_validate(value) for value in document["locks"]]
    return document["generation"], {lock.key: lock for lock in locks}


def _read_choice_snapshot(session: Session, user_id: str) -> SessionChoiceSnapshot:
    collab_key = _settings_key(SESSION_COLLAB_NAMESPACE)
    # One SELECT gives a consistent snapshot even at READ COMMITTED.
    rows = dict(
        session.execute(
            select(SqlPreference.key, type_coerce(SqlPreference.value, LargeBinary)).where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id == user_id,
                SqlPreference.key.in_((collab_key, _DRAIN_LOCKS_KEY)),
            )
        )
        .tuples()
        .all()
    )
    collab = (
        json.loads(
            decode(rows[collab_key], max_decoded_bytes=_SESSION_COLLAB_MAX_DECODED_BYTES) or "{}"
        )
        if collab_key in rows
        else {}
    )
    document = collab.get("sessionChoice") if isinstance(collab, dict) else None
    generation, locks = _drain_lock_state(rows.get(_DRAIN_LOCKS_KEY))
    revision = choice_revision(document)
    active = {key: lock for key, lock in locks.items() if lock.settings_revision == revision}
    return SessionChoiceSnapshot(document, generation, active)


def _provider_groups_from_aliases(raw_aliases: object) -> ProviderGroups:
    if raw_aliases is None:
        return {}
    try:
        return provider_groups(alias_pairs(raw_aliases))
    except ValueError:
        return {}


def _prune_stale_model_failures(
    doc: dict[str, Any],
    *,
    old_agents: Mapping[str, Any] | None = None,
) -> None:
    """Drop stale ``model:<key>`` failure marks whose rule was deleted or retargeted."""
    raw_failures = doc.get("failures")
    if not isinstance(raw_failures, dict):
        return
    new_agents = doc.get("agents") if isinstance(doc.get("agents"), Mapping) else {}
    for harness in list(raw_failures):
        entry_map = raw_failures.get(harness)
        if not isinstance(entry_map, dict):
            continue
        new_agent = new_agents.get(harness)
        new_model = new_agent.get("model") if isinstance(new_agent, Mapping) else None
        new_map = new_model.get("map") if isinstance(new_model, Mapping) else None
        active_map = new_map if isinstance(new_map, Mapping) else {}

        prior_map: Mapping[str, Any] | None = None
        if old_agents is not None:
            old_agent = old_agents.get(harness)
            old_model = old_agent.get("model") if isinstance(old_agent, Mapping) else None
            raw_old_map = old_model.get("map") if isinstance(old_model, Mapping) else None
            prior_map = raw_old_map if isinstance(raw_old_map, Mapping) else {}

        for entry_id in list(entry_map):
            if not isinstance(entry_id, str) or not entry_id.startswith("model:"):
                continue
            model_key = entry_id[len("model:") :]
            if model_key not in active_map or (
                prior_map is not None
                and model_key in prior_map
                and active_map.get(model_key) != prior_map.get(model_key)
            ):
                entry_map.pop(entry_id, None)
        if not entry_map:
            raw_failures.pop(harness, None)
    if not raw_failures:
        doc.pop("failures", None)


def _strip_inbound_model_failures(doc: dict[str, Any]) -> None:
    failures = doc.get("failures")
    if not isinstance(failures, dict):
        return
    for harness, entries in list(failures.items()):
        if not isinstance(entries, dict):
            continue
        for entry in list(entries):
            if isinstance(entry, str) and entry.startswith("model:"):
                entries.pop(entry)
        if not entries:
            failures.pop(harness)
    if not failures:
        doc.pop("failures", None)


class SqlAlchemyUserPreferencesStore:
    """SQLAlchemy repository for current-user preferences.

    Lock order: an accounts-mode write locks the caller's account row first,
    then a write upserts the ``settings.version`` row before reading any
    ``settings.*`` row, so the per-user row lock is held across read and write.
    """

    def __init__(self, storage_location: str) -> None:
        self._engine = get_or_create_engine(storage_location)
        self._dialect = self._engine.dialect.name
        # BEGIN IMMEDIATE closes SQLite's read-then-write race. Other dialects
        # pair the transaction with the per-user version-row upsert in writes.
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.user_preferences_store",
        )
        self._write_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.user_preferences_store",
            immediate=True,
        )
        self._memo_lock = threading.Lock()
        self._last_read: tuple[int, str, _SettingsRows, bytes] | None = None

    def _upsert_row(
        self,
        session: Session,
        *,
        user_id: str,
        key: str,
        value: str,
        preserve_existing: bool = False,
    ) -> None:
        """Write one row with the backend's native upsert."""
        values = {
            "workspace_id": current_workspace_id(),
            "user_id": user_id,
            "key": key,
            "value": value,
        }
        update_value = SqlPreference.__table__.c.value if preserve_existing else value
        stmt: Insert
        if self._dialect == "mysql":
            stmt = (
                mysql_insert(SqlPreference)
                .values(**values)
                .on_duplicate_key_update(value=update_value)
            )
        elif self._dialect == "sqlite":
            stmt = (
                sqlite_insert(SqlPreference)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["workspace_id", "user_id", "key"],
                    set_={"value": update_value},
                )
            )
        else:
            stmt = (
                pg_insert(SqlPreference)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["workspace_id", "user_id", "key"],
                    set_={"value": update_value},
                )
            )
        session.execute(stmt)

    def get(self, user_id: str) -> PreferencesEnvelope | None:
        """Read current rows, reusing validation only for a byte-identical snapshot."""
        reads = quota_reads()
        key = (id(self), user_id)
        if reads is not None and key in reads.preferences:
            return json.loads(reads.preferences[key])
        with self._session("read_user_preferences") as session:
            rows = _read_settings_rows(session, user_id)
        if not rows:
            return None

        # settings.version is a schema version, not a revision. Compare the actual
        # rows even after another process writes. A different row order is a safe miss.
        workspace = current_workspace_id()
        with self._memo_lock:
            last = self._last_read
        if last is not None and last[:3] == (workspace, user_id, rows):
            if reads is not None:
                reads.preferences[key] = last[3]
            return json.loads(last[3])

        unreadable: set[str] = set()
        settings, decoded_bound = _decode_settings_rows(
            rows, user_id, unreadable_namespaces=unreadable
        )
        envelope = _assemble_envelope(settings, validate_choice_size=False)
        if (
            not unreadable
            and decoded_bound <= USER_PREFERENCES_MAX_BYTES
            and sum(len(raw) for _, raw in rows) <= USER_PREFERENCES_MAX_BYTES
        ):
            # Never share mutable settings with callers or retain large, separately
            # budgeted namespaces. Validation already ensured JSON-compatible values.
            encoded = json.dumps(envelope, separators=(",", ":")).encode("ascii")
            if len(encoded) <= USER_PREFERENCES_MAX_BYTES:
                with self._memo_lock:
                    self._last_read = (workspace, user_id, rows, encoded)
                if reads is not None:
                    reads.preferences[key] = encoded
        return envelope

    def list_namespace_documents(self, namespace: str) -> list[dict[str, Any]]:
        """Return decoded dict documents stored under ``namespace`` in the active workspace."""
        key = _settings_key(namespace)
        with self._session("list_namespace_documents") as session:
            rows = session.scalars(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.key == key,
                )
            ).all()
        documents: list[dict[str, Any]] = []
        for raw in rows:
            if raw is None:
                continue
            try:
                value = json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "")
            except (ValueError, zstandard.ZstdError):
                continue
            if isinstance(value, dict):
                documents.append(value)
        return documents

    def get_parent_approval_preference(self, user_id: str) -> dict[str, Any]:
        """Read the explicit opt-in, levels, guidance, and revision."""
        with self._session("read_parent_approval_preference") as session:
            document = _read_parent_approval_preference(session, user_id)
            raw_levels = document.get("levels")
            has_levels = isinstance(raw_levels, dict)
            raw_high_risk = document.get("high_risk_categories")
            return {
                "enabled": bool(document["enabled"]),
                "revision": document["revision"],
                "authorization_revision": document.get(
                    "authorization_revision", document["revision"]
                ),
                "version": 2 if has_levels else 1,
                "levels": dict(raw_levels) if has_levels else None,
                "high_risk_categories": (
                    list(raw_high_risk) if isinstance(raw_high_risk, list) else None
                ),
                "offer_guidance": document.get("offer_guidance"),
                "decline_guidance": document.get("decline_guidance"),
            }

    def update_parent_approval_preference(
        self,
        user_id: str,
        *,
        expected_revision: str,
        enabled: bool | None = None,
        levels: Mapping[str, str] | None = None,
        high_risk_categories: Any = _PARENT_HIGH_RISK_UNSET,
        offer_guidance: Any = _PARENT_GUIDANCE_UNSET,
        decline_guidance: Any = _PARENT_GUIDANCE_UNSET,
        create_if_missing: bool = True,
    ) -> dict[str, Any]:
        """Compare and update the dedicated row within the preference writer."""
        has_high_risk = high_risk_categories is not _PARENT_HIGH_RISK_UNSET
        has_offer = offer_guidance is not _PARENT_GUIDANCE_UNSET
        has_decline = decline_guidance is not _PARENT_GUIDANCE_UNSET
        if (
            not isinstance(expected_revision, str)
            or not expected_revision
            or (enabled is not None and levels is not None)
            or (
                enabled is None
                and levels is None
                and not has_high_risk
                and not has_offer
                and not has_decline
            )
            or (enabled is not None and not isinstance(enabled, bool))
        ):
            raise UserPreferencesValidationError("Invalid parent-approval preference update")
        normalized_levels = (
            _validate_parent_approval_levels(levels) if levels is not None else None
        )
        normalized_high_risk: Any = (
            _validate_parent_high_risk_categories(high_risk_categories)
            if has_high_risk
            else _PARENT_HIGH_RISK_UNSET
        )
        normalized_offer = (
            normalize_parent_approval_guidance(offer_guidance, field_name="offer_guidance")
            if has_offer
            else _PARENT_GUIDANCE_UNSET
        )
        normalized_decline = (
            normalize_parent_approval_guidance(decline_guidance, field_name="decline_guidance")
            if has_decline
            else _PARENT_GUIDANCE_UNSET
        )

        def write(session: Session) -> dict[str, Any]:
            row = _require_user_row(session, user_id, create_if_missing)
            generation = account_generation(user_id)
            if row is not None and generation is not None and row.account_generation != generation:
                raise UserPreferencesUserNotFoundError(user_id)
            # Use the dedicated row as the write lock, leaving settings.version
            # alone so upgrading cannot preempt a device's first envelope import.
            self._upsert_row(
                session,
                user_id=user_id,
                key=_PARENT_APPROVAL_PREFERENCE_KEY,
                value=_encode_value(
                    {"enabled": False, "revision": _PARENT_APPROVAL_DEFAULT_REVISION}
                ),
                preserve_existing=True,
            )
            document = _read_parent_approval_preference(session, user_id)
            if document["revision"] != expected_revision:
                raise ParentApprovalPreferenceConflict(
                    "Parent-approval preference changed. Read it again before saving."
                )
            authorization_revision = document.get("authorization_revision", expected_revision)
            existing_levels = document.get("levels")
            existing_high_risk = document.get("high_risk_categories")
            existing_offer = document.get("offer_guidance")
            existing_decline = document.get("decline_guidance")
            next_high_risk: list[str] | None = (
                list(normalized_high_risk) if has_high_risk else existing_high_risk
            )
            high_risk_changed = has_high_risk and next_high_risk != existing_high_risk
            next_offer = normalized_offer if has_offer else existing_offer
            next_decline = normalized_decline if has_decline else existing_decline
            guidance_changed = next_offer != existing_offer or next_decline != existing_decline

            if normalized_levels is not None:
                next_enabled = any(
                    normalized_levels[cls] == "approve" for cls in ("C2", "C3", "C4", "C5")
                )
                if (
                    existing_levels == normalized_levels
                    and document.get("version") == 2
                    and document["enabled"] is next_enabled
                    and not high_risk_changed
                    and not guidance_changed
                ):
                    return {
                        "enabled": next_enabled,
                        "revision": expected_revision,
                        "authorization_revision": authorization_revision,
                        "version": 2,
                        "levels": dict(normalized_levels),
                        "high_risk_categories": (
                            list(next_high_risk) if next_high_risk is not None else None
                        ),
                        "offer_guidance": next_offer,
                        "decline_guidance": next_decline,
                    }
                updated: dict[str, Any] = {
                    "version": 2,
                    "enabled": next_enabled,
                    "levels": dict(normalized_levels),
                    "offer_guidance": next_offer,
                    "decline_guidance": next_decline,
                    "revision": uuid.uuid4().hex,
                }
            elif enabled is not None:
                if isinstance(existing_levels, dict):
                    next_levels = dict(existing_levels)
                    if not enabled:
                        for cls in ("C2", "C3", "C4", "C5"):
                            if next_levels[cls] == "approve":
                                next_levels[cls] = "advice"
                    if (
                        document["enabled"] is enabled
                        and next_levels == existing_levels
                        and not high_risk_changed
                        and not guidance_changed
                    ):
                        return {
                            "enabled": enabled,
                            "revision": expected_revision,
                            "authorization_revision": authorization_revision,
                            "version": 2,
                            "levels": dict(existing_levels),
                            "high_risk_categories": (
                                list(next_high_risk) if next_high_risk is not None else None
                            ),
                            "offer_guidance": next_offer,
                            "decline_guidance": next_decline,
                        }
                    updated = {
                        "version": 2,
                        "enabled": enabled,
                        "levels": next_levels,
                        "offer_guidance": next_offer,
                        "decline_guidance": next_decline,
                        "revision": uuid.uuid4().hex,
                    }
                else:
                    if (
                        document["enabled"] is enabled
                        and not high_risk_changed
                        and not guidance_changed
                    ):
                        return {
                            "enabled": enabled,
                            "revision": expected_revision,
                            "authorization_revision": authorization_revision,
                            "version": 1,
                            "levels": None,
                            "high_risk_categories": (
                                list(next_high_risk) if next_high_risk is not None else None
                            ),
                            "offer_guidance": next_offer,
                            "decline_guidance": next_decline,
                        }
                    updated = {
                        "enabled": enabled,
                        "offer_guidance": next_offer,
                        "decline_guidance": next_decline,
                        "revision": uuid.uuid4().hex,
                    }
            else:
                has_existing_levels = isinstance(existing_levels, dict)
                if not high_risk_changed and not guidance_changed:
                    return {
                        "enabled": bool(document["enabled"]),
                        "revision": expected_revision,
                        "authorization_revision": authorization_revision,
                        "version": 2 if has_existing_levels else 1,
                        "levels": dict(existing_levels) if has_existing_levels else None,
                        "high_risk_categories": (
                            list(next_high_risk) if next_high_risk is not None else None
                        ),
                        "offer_guidance": next_offer,
                        "decline_guidance": next_decline,
                    }
                updated = {
                    "enabled": bool(document["enabled"]),
                    "offer_guidance": next_offer,
                    "decline_guidance": next_decline,
                    "revision": uuid.uuid4().hex,
                }
                if has_existing_levels:
                    updated["version"] = 2
                    updated["levels"] = dict(existing_levels)

            if next_high_risk is not None:
                updated["high_risk_categories"] = list(next_high_risk)

            base_doc = {
                k: v
                for k, v in document.items()
                if k
                not in {
                    "version",
                    "levels",
                    "high_risk_categories",
                    "offer_guidance",
                    "decline_guidance",
                    "authorization_revision",
                }
            }
            to_store = {**base_doc, **updated}
            if (
                updated["enabled"] != document["enabled"]
                or updated.get("levels") != existing_levels
                or next_high_risk != existing_high_risk
            ):
                authorization_revision = updated["revision"]
            else:
                # Text edits still participate in compare-and-save, but leave
                # the authorization of already-issued offers intact.
                to_store["authorization_revision"] = authorization_revision
            if to_store.get("offer_guidance") is None:
                to_store.pop("offer_guidance", None)
            if to_store.get("decline_guidance") is None:
                to_store.pop("decline_guidance", None)
            encoded = _encode_value(to_store)
            if len(encoded.encode("utf-8")) > USER_PREFERENCES_MAX_BYTES:
                raise UserPreferencesValidationError(
                    "Stored parent-approval preference is too large"
                )
            self._upsert_row(
                session, user_id=user_id, key=_PARENT_APPROVAL_PREFERENCE_KEY, value=encoded
            )
            return {
                "enabled": updated["enabled"],
                "revision": updated["revision"],
                "authorization_revision": authorization_revision,
                "version": 2 if "levels" in updated else 1,
                "levels": dict(updated["levels"]) if "levels" in updated else None,
                "high_risk_categories": (
                    list(next_high_risk) if next_high_risk is not None else None
                ),
                "offer_guidance": next_offer,
                "decline_guidance": next_decline,
            }

        return run_write_transaction(
            self._write_session, "update_parent_approval_preference", write
        )

    def reply_tier_enabled(self, user_id: str) -> bool:
        """Read only the owner's opt-in task-board preference."""
        with self._session("read_reply_tier") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == _settings_key(TASK_BOARD_NAMESPACE),
                )
            )
        if raw is None:
            return False
        try:
            value = json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "")
        except (ValueError, zstandard.ZstdError):
            return False
        return isinstance(value, dict) and value.get("replyTier") is True

    def read_agent_controls(self, user_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(document, unreadable)`` for ``agent_controls`` with decode isolation."""
        from omnigent.agent_controls import AGENT_CONTROLS_NAMESPACE

        with self._session("read_agent_controls") as session:
            unreadable: set[str] = set()
            settings, _initialized = _read_settings(
                session, user_id, unreadable_namespaces=unreadable
            )
            if AGENT_CONTROLS_NAMESPACE in unreadable:
                return None, True
            doc = settings.get(AGENT_CONTROLS_NAMESPACE)
            return (doc if isinstance(doc, dict) else None), False

    def read_permission_reviewer(self, user_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(document, unreadable)`` for ``permission_reviewer`` with decode isolation."""
        with self._session("read_permission_reviewer") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == _PERMISSION_REVIEWER_KEY,
                )
            )
        if raw is None:
            return None, False
        try:
            text = decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES)
            value = json.loads(text or "")
            if not isinstance(value, dict):
                raise ValueError("permission_reviewer must be a JSON object")
            return value, False
        except (TypeError, ValueError, json.JSONDecodeError, zstandard.ZstdError):
            logger.warning("Ignoring unreadable permission_reviewer row for user %s", user_id)
            return None, True

    def write_permission_reviewer(
        self,
        user_id: str,
        value: dict[str, Any],
        *,
        create_if_missing: bool = True,
    ) -> dict[str, Any]:
        """Persist validated ``permission_reviewer`` settings outside ``settings.*``."""
        from omnigent.server.permission_reviewer import ReviewerSettings

        try:
            validated = ReviewerSettings.model_validate(value).model_dump(mode="json")
        except ValueError as exc:
            raise UserPreferencesValidationError("Invalid permission reviewer settings") from exc
        _validate_json(validated)
        encoded = _encode_value(validated)
        if len(encoded.encode("utf-8")) > USER_PREFERENCES_MAX_BYTES:
            raise UserPreferencesValidationError(
                f"permission_reviewer exceeds the {USER_PREFERENCES_MAX_BYTES // 1024} KiB limit"
            )

        def write(session: Session) -> dict[str, Any]:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_PERMISSION_REVIEWER_KEY,
                value=encoded,
            )
            return validated

        return run_write_transaction(self._write_session, "write_permission_reviewer", write)

    def read_test_notices(self, user_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Return ``(document, unreadable)`` for ``test_notices`` with decode isolation."""
        with self._session("read_test_notices") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == _TEST_NOTICES_KEY,
                )
            )
        if raw is None:
            return None, False
        try:
            text = decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES)
            value = json.loads(text or "")
            if not isinstance(value, dict):
                raise ValueError("test_notices must be a JSON object")
            return value, False
        except (TypeError, ValueError, json.JSONDecodeError, zstandard.ZstdError):
            logger.warning("Ignoring unreadable test_notices row for user %s", user_id)
            return None, True

    def write_test_notices(
        self,
        user_id: str,
        value: dict[str, Any],
        *,
        create_if_missing: bool = True,
    ) -> dict[str, Any]:
        """Persist validated ``test_notices`` settings outside ``settings.*``."""
        from omnigent.server.test_run_notices import TestNoticesSettings

        try:
            validated = TestNoticesSettings.model_validate(value).model_dump(mode="json")
        except ValueError as exc:
            raise UserPreferencesValidationError("Invalid test notice settings") from exc
        _validate_json(validated)
        encoded = _encode_value(validated)
        if len(encoded.encode("utf-8")) > USER_PREFERENCES_MAX_BYTES:
            raise UserPreferencesValidationError(
                f"test_notices exceeds the {USER_PREFERENCES_MAX_BYTES // 1024} KiB limit"
            )

        def write(session: Session) -> dict[str, Any]:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_TEST_NOTICES_KEY,
                value=encoded,
            )
            return validated

        return run_write_transaction(self._write_session, "write_test_notices", write)

    def record_agent_control_failure(
        self,
        user_id: str,
        *,
        harness: str,
        entry_id: str,
        host: str,
        message: str,
        date_str: str | None = None,
        expected_model_target: str | None = None,
    ) -> None:
        """Record a launch/switch failure mark for a customised agent-control row."""
        from datetime import UTC, datetime

        from omnigent.agent_controls import (
            AGENT_CONTROLS_NAMESPACE,
            AGENT_CONTROLS_VERSION,
            parse_agent_controls_lenient,
        )

        day = date_str or datetime.now(tz=UTC).strftime("%Y-%m-%d")

        def write(session: Session) -> None:
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            unreadable: set[str] = set()
            settings, _ = _read_settings(session, user_id, unreadable_namespaces=unreadable)
            if AGENT_CONTROLS_NAMESPACE in unreadable:
                return
            current, _ = parse_agent_controls_lenient(settings.get(AGENT_CONTROLS_NAMESPACE))
            if entry_id.startswith("model:"):
                raw = settings.get(AGENT_CONTROLS_NAMESPACE)
                agents = raw.get("agents") if isinstance(raw, Mapping) else None
                agent = agents.get(harness) if isinstance(agents, Mapping) else None
                model = agent.get("model") if isinstance(agent, Mapping) else None
                model_map = model.get("map") if isinstance(model, Mapping) else None
                if (
                    expected_model_target is None
                    or not isinstance(model_map, Mapping)
                    or model_map.get(entry_id[6:]) != expected_model_target
                ):
                    return
            failures = dict(current.get("failures", {}))
            harness_failures = dict(failures.get(harness, {}))
            harness_failures[entry_id] = {
                "host": host[:128] or "host",
                "date": day,
                "message": message[:512],
            }
            failures[harness] = harness_failures
            updated = {
                "version": AGENT_CONTROLS_VERSION,
                **({"tiers": current["tiers"]} if current.get("tiers") else {}),
                **({"agents": current["agents"]} if current.get("agents") else {}),
                "failures": failures,
            }
            from omnigent.agent_controls import AGENT_CONTROLS_MAX_BYTES

            encoded_len = len(
                json.dumps(
                    updated,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            )
            if encoded_len > AGENT_CONTROLS_MAX_BYTES:
                # Stay within the 16 KiB read cap by retaining only this newest failure.
                updated["failures"] = {harness: {entry_id: harness_failures[entry_id]}}
                encoded_len = len(
                    json.dumps(
                        updated,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                        sort_keys=True,
                    ).encode("utf-8")
                )
                if encoded_len > AGENT_CONTROLS_MAX_BYTES:
                    logger.warning(
                        "Skipping agent_controls failure mark for %s/%s: document at 16 KiB cap",
                        harness,
                        entry_id,
                    )
                    return
            settings[AGENT_CONTROLS_NAMESPACE] = updated
            merged = _assemble_envelope(settings, validate_choice_size=False)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key(AGENT_CONTROLS_NAMESPACE),
                value=_encode_namespace(
                    AGENT_CONTROLS_NAMESPACE, merged["settings"][AGENT_CONTROLS_NAMESPACE]
                ),
            )

        run_write_transaction(self._write_session, "record_agent_control_failure", write)

    def stop_line_owners(self) -> list[tuple[int, str, SessionChoice]]:
        """Find persisted stop lines across workspaces, including after a restart."""
        with self._session("find_quota_stop_owners") as session:
            rows = session.execute(
                select(
                    SqlPreference.workspace_id,
                    SqlPreference.user_id,
                    type_coerce(SqlPreference.value, LargeBinary),
                ).where(SqlPreference.key == _settings_key(SESSION_COLLAB_NAMESPACE))
            ).all()
        result = []
        for workspace, owner, raw in rows:
            try:
                value = json.loads(
                    decode(raw, max_decoded_bytes=_SESSION_COLLAB_MAX_DECODED_BYTES) or ""
                )
                settings = _parse_collab_settings(value).session_choice
                if any(
                    cap.reserve and cap.reserve.stop_pct is not None
                    for cap in settings.limits.values()
                ) or any(
                    rule.reserve and rule.reserve.stop_pct is not None
                    for rule in settings.limit_rules
                ):
                    result.append((workspace, owner, settings))
            except (ValueError, zstandard.ZstdError):
                continue
        return result

    def attention_digest_owners(
        self, *, all_workspaces: bool = True
    ) -> list[tuple[int, str, PersonalAttentionSettings]]:
        """Find owners with configured attention digests across workspaces."""
        with self._session("find_attention_digest_owners") as session:
            stmt = select(
                SqlPreference.workspace_id,
                SqlPreference.user_id,
                type_coerce(SqlPreference.value, LargeBinary),
            ).where(SqlPreference.key == _settings_key("attention"))
            if not all_workspaces:
                stmt = stmt.where(SqlPreference.workspace_id == current_workspace_id())
            rows = session.execute(stmt).all()
        result: list[tuple[int, str, PersonalAttentionSettings]] = []
        for workspace, owner, raw in rows:
            try:
                value = json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "")
                parsed = parse_runnable_attention(value or {})
            except (ValueError, ValidationError, zstandard.ZstdError):
                continue
            if parsed.digests:
                result.append((workspace, owner, parsed))
        return result

    def update_digest_runtime(
        self,
        user_id: str,
        digest_id: str,
        *,
        expected_last_run_at: Any = ...,
        expected_next_run_at: Any = ...,
        expected_schedule_anchor_at: Any = ...,
        expected_schedule_cursor_at: Any = ...,
        expected_schedule_count_consumed: Any = ...,
        expected_target: Any = ...,
        expected_paused: Any = ...,
        expected_digest_config: dict[str, Any] | None = None,
        expected_personal_delivery: dict[str, Any] | None = None,
        last_run_at: Any = ...,
        next_run_at: Any = ...,
        schedule_anchor_at: Any = ...,
        schedule_cursor_at: Any = ...,
        schedule_count_consumed: Any = ...,
        partial_cutoffs: Any = ...,
        target: Any = ...,
        paused: Any = ...,
        on_change: Callable[[Session], None] | None = None,
    ) -> bool:
        """Atomically update one digest's server-owned runtime state with optional CAS."""

        def write(session: Session) -> bool:
            # Lock the account before the preferences version row so runtime updates
            # match patch_namespace and delete_user lock order in accounts mode.
            account = lock_account(session, user_id)
            if account is not None and account.deleted_at is not None:
                return False
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            settings, _ = _read_settings(session, user_id)
            raw_attention = settings.get("attention")
            if not isinstance(raw_attention, dict):
                return False
            try:
                parsed = parse_stored_attention(raw_attention)
            except ValidationError:
                return False
            matched = next((d for d in parsed.digests if d.id == digest_id), None)
            if matched is None:
                return False
            if expected_last_run_at is not ... and matched.last_run_at != expected_last_run_at:
                return False
            if expected_next_run_at is not ... and matched.next_run_at != expected_next_run_at:
                return False
            if (
                expected_schedule_anchor_at is not ...
                and matched.schedule_anchor_at != expected_schedule_anchor_at
            ):
                return False
            if (
                expected_schedule_cursor_at is not ...
                and matched.schedule_cursor_at != expected_schedule_cursor_at
            ):
                return False
            if (
                expected_schedule_count_consumed is not ...
                and matched.schedule_count_consumed != expected_schedule_count_consumed
            ):
                return False
            if expected_target is not ... and (
                canonicalize_digest_target(matched.target)
                != canonicalize_digest_target(expected_target)
            ):
                return False
            if expected_paused is not ... and matched.paused != expected_paused:
                return False
            if (
                expected_digest_config is not None
                and digest_config_snapshot(matched) != expected_digest_config
            ):
                return False
            if (
                expected_personal_delivery is not None
                and personal_delivery_snapshot(parsed) != expected_personal_delivery
            ):
                return False
            if last_run_at is not ...:
                matched.last_run_at = last_run_at
            if next_run_at is not ...:
                matched.next_run_at = next_run_at
            if schedule_anchor_at is not ...:
                matched.schedule_anchor_at = schedule_anchor_at
            if schedule_cursor_at is not ...:
                matched.schedule_cursor_at = schedule_cursor_at
            if schedule_count_consumed is not ...:
                matched.schedule_count_consumed = schedule_count_consumed
            if partial_cutoffs is not ...:
                try:
                    matched.partial_cutoffs = _validate_partial_cutoffs(dict(partial_cutoffs))
                except (TypeError, ValueError):
                    return False
            if target is not ...:
                matched.target = target
            if paused is not ...:
                matched.paused = paused
            updated_attention = {
                **raw_attention,
                "digests": [digest.model_dump() for digest in parsed.digests],
            }
            # Validate before side-effect callback/write so runtime updates never corrupt storage.
            try:
                StoredPersonalAttentionSettings.model_validate(updated_attention)
            except ValidationError:
                return False
            if on_change is not None:
                on_change(session)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key("attention"),
                value=_encode_namespace("attention", updated_attention),
            )
            return True

        return run_write_transaction(self._write_session, "update_attention_digest_runtime", write)

    def namespace_values(self, namespace: str) -> list[tuple[str, Any]]:
        """Return ``(user_id, value)`` for every user storing *namespace* here.

        Scoped to the current workspace. A row that does not decode is
        skipped, so one corrupt user never hides the others.
        """
        target_key = (
            _PERMISSION_REVIEWER_KEY
            if namespace == "permission_reviewer"
            else _settings_key(namespace)
        )
        with self._session("read_namespace_of_all_users") as session:
            rows = session.execute(
                select(
                    SqlPreference.user_id,
                    type_coerce(SqlPreference.value, LargeBinary),
                ).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.key == target_key,
                )
            ).all()
        values: list[tuple[str, Any]] = []
        max_bytes = (
            _SESSION_COLLAB_MAX_DECODED_BYTES
            if namespace == SESSION_COLLAB_NAMESPACE
            else USER_PREFERENCES_MAX_BYTES
        )
        for user_id, raw in rows:
            try:
                text = decode(raw, max_decoded_bytes=max_bytes)
                values.append((user_id, json.loads(text or "")))
            except (ValueError, zstandard.ZstdError):
                continue
        return values

    def initialize(
        self,
        user_id: str,
        envelope: PreferencesEnvelope,
        *,
        create_if_missing: bool = True,
        attention_actor: str | None = None,
    ) -> PreferencesEnvelope:
        """Set the full envelope only when this user is still uninitialized.

        Repeated/racing first-device migrations are idempotent: once any client
        wins, later calls receive the already-persisted value instead of
        overwriting it with stale localStorage. The version row is the
        first-write lock: only one concurrent writer can insert it, and the
        loser retries into the winner's envelope.
        """
        validated = validate_preferences_envelope(envelope)
        collab_value = validated["settings"].get(SESSION_COLLAB_NAMESPACE)
        if isinstance(collab_value, dict):
            _validate_collab_reach(collab_value)
        if "attention" in validated["settings"]:
            attention = PersonalAttentionSettings.model_validate(
                validated["settings"]["attention"]
            )
            preserve_digest_run_state(
                attention, PersonalAttentionSettings(), attention_actor or f"user:{user_id}"
            )
            validated["settings"]["attention"] = attention.model_dump()
        collab = validated["settings"].get(SESSION_COLLAB_NAMESPACE)
        if isinstance(collab, dict):
            collab.pop("sessionChoice", None)
        worktree_location = validated["settings"].get(WORKTREE_LOCATION_NAMESPACE)
        if worktree_location is not None:
            _validate_worktree_location(worktree_location)
        if "agent_controls" in validated["settings"]:
            from omnigent.agent_controls import validate_agent_controls

            groups = _provider_groups_from_aliases(validated["settings"].get(ALIASES_NAMESPACE))
            try:
                controls_value = validate_agent_controls(
                    validated["settings"]["agent_controls"],
                    provider_groups=groups,
                )
            except ValueError as exc:
                raise UserPreferencesValidationError(str(exc)) from exc
            _strip_inbound_model_failures(controls_value)
            validated["settings"]["agent_controls"] = controls_value

        def write(session: Session) -> PreferencesEnvelope:
            _require_user_row(session, user_id, create_if_missing)
            settings, initialized = _read_settings(session, user_id)
            if initialized:
                return _assemble_envelope(settings, validate_choice_size=False)
            workspace_id = current_workspace_id()
            session.add(
                SqlPreference(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    key=_ENVELOPE_VERSION_KEY,
                    value=_encode_value(USER_PREFERENCE_VERSION),
                )
            )
            session.add_all(
                SqlPreference(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    key=_settings_key(namespace),
                    value=_encode_namespace(namespace, value),
                )
                for namespace, value in validated["settings"].items()
            )
            return validated

        for attempt in range(2):
            try:
                return run_write_transaction(
                    self._write_session, "initialize_user_preferences", write
                )
            except IntegrityError:
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def patch_namespace(
        self,
        user_id: str,
        namespace: str,
        value: Any | None,
        *,
        terminal_keyboard: dict[str, Any] | None = None,
        usage_board_bands: dict[str, Any] | None = None,
        task_board_import: dict[str, Any] | None = None,
        task_board_host_aliases: dict[str, str | None] | None = None,
        live_usage_pools: set[str] | None = None,
        create_if_missing: bool = True,
        attention_actor: str | None = None,
        attention_digest_upsert: dict[str, Any] | None = None,
        attention_digest_delete: str | None = None,
        on_attention_change: Callable[[Session, dict[str, Any], dict[str, Any]], None]
        | None = None,
    ) -> PreferencesEnvelope:
        """Atomically update one namespace, or delete it with NULL."""
        if namespace not in USER_PREFERENCE_NAMESPACES:
            raise UserPreferencesValidationError(f"unsupported preferences namespace: {namespace}")
        if attention_digest_upsert is not None and attention_digest_delete is not None:
            raise UserPreferencesValidationError(
                "Cannot combine attention_digest_upsert and attention_digest_delete"
            )
        if attention_digest_upsert is not None or attention_digest_delete is not None:
            if namespace != "attention" or not isinstance(value, dict) or "digests" in value:
                raise UserPreferencesValidationError(
                    "Single-digest edits require an attention object patch without digests"
                )
        if attention_digest_upsert is not None:
            _validate_json(attention_digest_upsert)
            try:
                DigestSettings.model_validate(attention_digest_upsert)
            except ValidationError as exc:
                raise UserPreferencesValidationError("Invalid attention digest") from exc
        if attention_digest_delete is not None:
            if (
                not isinstance(attention_digest_delete, str)
                or not attention_digest_delete.strip()
                or len(attention_digest_delete) > 128
            ):
                raise UserPreferencesValidationError("Invalid attention digest id")
        if task_board_import is not None or task_board_host_aliases is not None:
            if namespace != TASK_BOARD_NAMESPACE or not isinstance(value, dict):
                raise UserPreferencesValidationError(
                    "Board import and alias changes require a task_board object patch"
                )
        if task_board_import is not None:
            _validate_json(task_board_import)
            task_board_import = _normalize_legacy_task_board(task_board_import)
        if task_board_host_aliases is not None:
            _validate_json(task_board_host_aliases)
            if not isinstance(task_board_host_aliases, dict) or any(
                alias is not None and not isinstance(alias, str)
                for alias in task_board_host_aliases.values()
            ):
                raise UserPreferencesValidationError("Invalid task board alias changes")
        if namespace == TASK_BOARD_NAMESPACE and value is not None:
            _validate_task_board(value)
        if terminal_keyboard is not None:
            if namespace != "mobile_assistant" or not isinstance(value, dict):
                raise UserPreferencesValidationError(
                    "Terminal keyboard updates require mobile_assistant"
                )
            _validate_json(terminal_keyboard)
        if usage_board_bands is not None:
            _validate_json(usage_board_bands)
            expected, bands = usage_board_bands.get("expected"), usage_board_bands.get("next")
            if (
                namespace != "usage_context"
                or not isinstance(value, dict)
                or not isinstance(expected, list)
                or not isinstance(bands, list)
                or len(bands) > 24
                or any(
                    not isinstance(band, dict)
                    or not isinstance(band.get("id"), str)
                    or not 0 < len(band["id"]) <= 32
                    or not isinstance(band.get("name"), str)
                    or len(band["name"]) > 40
                    or not isinstance(band.get("open"), bool)
                    or not isinstance(band.get("accounts"), list)
                    or len(band["accounts"]) > 64
                    or not all(isinstance(account, str) for account in band["accounts"])
                    for band in bands
                )
                or len({band["id"] for band in bands}) != len(bands)
            ):
                raise UserPreferencesValidationError("Invalid usage pool group edit")
        if namespace == SESSION_COLLAB_NAMESPACE:
            value = _approval_preference(value)
            if isinstance(value, dict):
                _validate_collab_reach(value)
            if isinstance(value, dict):
                value = {key: item for key, item in value.items() if key != "sessionChoice"}
        if value is not None:
            _validate_json(value)
            if namespace == APPROVAL_TIMEOUT_NAMESPACE:
                _validate_approval_timeout_namespace(value)
            if namespace == WORKTREE_LOCATION_NAMESPACE:
                _validate_worktree_location(value)
            if namespace == WORKTREE_ARCHIVE_NAMESPACE:
                _validate_worktree_archive(value)
            if namespace == "agent_controls":
                from omnigent.agent_controls import validate_agent_controls

                try:
                    value = validate_agent_controls(value)
                except ValueError as exc:
                    raise UserPreferencesValidationError(str(exc)) from exc
            if namespace == PROMPT_SNIPPETS_NAMESPACE:
                _validate_prompt_snippets_patch(value)
            if namespace == TASK_BOARD_ORGANIZER_NAMESPACE:
                try:
                    merge_and_validate_organizer_settings({}, value)
                except (ValueError, ValidationError) as exc:
                    raise UserPreferencesValidationError(str(exc)) from exc

        def write(session: Session) -> PreferencesEnvelope:
            _require_user_row(session, user_id, create_if_missing)
            # Lock before reading: accounts mode already holds the account row;
            # the version-row upsert then blocks a concurrent patch of this
            # user until this transaction commits, so the read below sees
            # every committed sibling row.
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            skip = (
                frozenset({"agent_controls"})
                if namespace == "agent_controls" and value is None
                else frozenset()
            )
            settings, _initialized = _read_settings(session, user_id, skip_namespaces=skip)
            validated_value = value
            if namespace == "agent_controls" and validated_value is not None:
                from omnigent.agent_controls import validate_agent_controls

                groups = _provider_groups_from_aliases(settings.get(ALIASES_NAMESPACE))
                try:
                    validated_value = validate_agent_controls(
                        validated_value,
                        provider_groups=groups,
                    )
                except ValueError as exc:
                    raise UserPreferencesValidationError(str(exc)) from exc
            existing = settings.get(namespace)
            if namespace == KEEP_WARM_NAMESPACE:
                validate_keep_warm_patch(value, existing=existing)
            if value is None:
                if namespace == "usage_context":
                    board = _usage_board_state(existing)
                    protected = {key: board[key] for key in ("bands", "hidden") if key in board}
                    if protected:
                        settings[namespace] = {"board": protected}
                    else:
                        settings.pop(namespace, None)
                elif namespace == SESSION_COLLAB_NAMESPACE and isinstance(existing, dict):
                    protected = _legacy_collab_reset(existing)
                    if protected:
                        settings[namespace] = protected
                    else:
                        settings.pop(namespace, None)
                elif (
                    namespace == KEEP_WARM_NAMESPACE
                    and isinstance(existing, dict)
                    and isinstance(existing.get("cells"), dict)
                ):
                    settings[namespace] = {
                        key: item
                        for key, item in existing.items()
                        if key not in ("default", "agents")
                    }
                else:
                    settings.pop(namespace, None)
            elif namespace == "usage_context" and isinstance(value, dict):
                settings[namespace] = _merge_usage_context(
                    existing, value, usage_board_bands, live_usage_pools
                )
            elif namespace == TASK_BOARD_NAMESPACE and isinstance(value, dict):
                settings[namespace] = _merge_task_board(
                    existing, value, task_board_import or {}, task_board_host_aliases
                )
            elif namespace == TASK_BOARD_ORGANIZER_NAMESPACE and isinstance(value, dict):
                try:
                    settings[namespace] = merge_and_validate_organizer_settings(existing, value)
                except (ValueError, ValidationError) as exc:
                    raise UserPreferencesValidationError(str(exc)) from exc
            elif namespace == PROMPT_SNIPPETS_NAMESPACE and isinstance(value, dict):
                settings[namespace] = _merge_prompt_snippets(existing, value)
            elif namespace == "attention" and isinstance(value, dict):
                prior = existing if isinstance(existing, dict) else {}
                next_attention = {**prior, **deepcopy(value)}
                for key in ("auto_watch", "quiet_hours"):
                    if isinstance(value.get(key), dict) and isinstance(prior.get(key), dict):
                        next_attention[key] = {**prior[key], **value[key]}
                actor_id = attention_actor or f"user:{user_id}"
                try:
                    prior_stored = parse_stored_attention(prior)
                    if attention_digest_upsert is not None:
                        incoming = DigestSettings.model_validate(deepcopy(attention_digest_upsert))
                        prior_match = next(
                            (d for d in prior_stored.digests if d.id == incoming.id), None
                        )
                        preserve_one_digest_run_state(
                            incoming, prior_match, actor_id, now=time.time()
                        )
                        updated_list: list[dict[str, Any]] = []
                        replaced = False
                        for entry in prior_stored.digests:
                            if entry.id == incoming.id:
                                updated_list.append(incoming.model_dump())
                                replaced = True
                            else:
                                updated_list.append(entry.model_dump())
                        if not replaced:
                            updated_list.append(incoming.model_dump())
                        next_attention["digests"] = updated_list
                        StoredPersonalAttentionSettings.model_validate(next_attention)
                    elif attention_digest_delete is not None:
                        remaining = [
                            entry.model_dump()
                            for entry in prior_stored.digests
                            if entry.id != attention_digest_delete
                        ]
                        if len(remaining) == len(prior_stored.digests):
                            raise AttentionDigestNotFoundError(attention_digest_delete)
                        next_attention["digests"] = remaining
                        StoredPersonalAttentionSettings.model_validate(next_attention)
                    elif "digests" in value:
                        attention = PersonalAttentionSettings.model_validate(next_attention)
                        preserve_digest_run_state(attention, prior_stored, actor_id)
                        next_attention["digests"] = [
                            digest.model_dump() for digest in attention.digests
                        ]
                    else:
                        StoredPersonalAttentionSettings.model_validate(next_attention)
                except ValidationError as exc:
                    raise UserPreferencesValidationError("Invalid attention settings") from exc
                settings[namespace] = next_attention
            else:
                if (
                    namespace not in {WORKTREE_ARCHIVE_NAMESPACE, "agent_controls"}
                    and isinstance(existing, dict)
                    and isinstance(value, dict)
                ):
                    if namespace == RUNNER_LOG_WARNINGS_NAMESPACE:
                        settings[namespace] = _merge_runner_log_warnings(existing, value)
                    else:
                        settings[namespace] = {**existing, **deepcopy(value)}
                else:
                    merged_value = deepcopy(validated_value)
                    if namespace == "agent_controls" and isinstance(merged_value, dict):
                        _strip_inbound_model_failures(merged_value)
                    if (
                        namespace == "agent_controls"
                        and isinstance(existing, dict)
                        and isinstance(merged_value, dict)
                    ):
                        # Preserve server failures for entries whose config did not change.
                        preserved_failures: dict[str, dict[str, Any]] = {}
                        existing_agents = (
                            existing.get("agents")
                            if isinstance(existing.get("agents"), dict)
                            else {}
                        )
                        new_agents = (
                            merged_value.get("agents")
                            if isinstance(merged_value.get("agents"), dict)
                            else {}
                        )
                        explicit_failures = (
                            merged_value.get("failures")
                            if isinstance(merged_value.get("failures"), dict)
                            else {}
                        )
                        locked_failures = (
                            existing.get("failures")
                            if isinstance(existing.get("failures"), dict)
                            else {}
                        )
                        for f_harness, f_map in locked_failures.items():
                            if not isinstance(f_map, dict):
                                continue
                            old_agent = existing_agents.get(f_harness, {})
                            new_agent = new_agents.get(f_harness, {})
                            old_entries = (
                                old_agent.get("permission", {}).get("entries", {})
                                if isinstance(old_agent, dict)
                                and isinstance(old_agent.get("permission"), dict)
                                else {}
                            )
                            new_entries = (
                                new_agent.get("permission", {}).get("entries", {})
                                if isinstance(new_agent, dict)
                                and isinstance(new_agent.get("permission"), dict)
                                else {}
                            )
                            old_model_map = (
                                old_agent.get("model", {}).get("map", {})
                                if isinstance(old_agent, dict)
                                and isinstance(old_agent.get("model"), dict)
                                else {}
                            )
                            new_model_map = (
                                new_agent.get("model", {}).get("map", {})
                                if isinstance(new_agent, dict)
                                and isinstance(new_agent.get("model"), dict)
                                else {}
                            )
                            for f_entry, f_info in f_map.items():
                                if isinstance(f_entry, str) and f_entry.startswith("model:"):
                                    # A carried ``model:<A>`` marker survives only
                                    # while A's rule is untouched. Comparing the
                                    # incoming document to itself would restore a
                                    # marker two stale clients each round-trip, so
                                    # the LOCKED row's rule is the reference: a
                                    # retargeted or deleted rule drops the marker
                                    # even when a client carries it back.
                                    #
                                    # An unchanged rule keeps the LOCKED marker
                                    # (its date, host and message), so a client
                                    # carrying the entry cannot rewrite what the
                                    # server observed.
                                    model_key = f_entry[len("model:") :]
                                    unchanged = (
                                        isinstance(old_model_map, dict)
                                        and model_key in old_model_map
                                        and (
                                            not isinstance(new_model_map, dict)
                                            or new_model_map.get(model_key)
                                            == old_model_map.get(model_key)
                                        )
                                    )
                                    if unchanged:
                                        preserved_failures.setdefault(f_harness, {})[f_entry] = (
                                            deepcopy(f_info)
                                        )
                                    continue
                                if f_entry in explicit_failures.get(f_harness, {}):
                                    continue
                                if (
                                    isinstance(old_entries, dict)
                                    and isinstance(new_entries, dict)
                                    and f_entry in old_entries
                                    and new_entries.get(f_entry) == old_entries.get(f_entry)
                                ):
                                    preserved_failures.setdefault(f_harness, {})[f_entry] = f_info
                        if preserved_failures:
                            combined_failures = deepcopy(explicit_failures)
                            for f_harness, f_map in preserved_failures.items():
                                combined_failures.setdefault(f_harness, {}).update(f_map)
                            merged_value["failures"] = combined_failures
                    if namespace == "agent_controls" and isinstance(merged_value, dict):
                        _prune_stale_model_failures(
                            merged_value,
                            old_agents=(
                                existing.get("agents")
                                if isinstance(existing, dict)
                                and isinstance(existing.get("agents"), dict)
                                else None
                            ),
                        )
                    settings[namespace] = merged_value
                    if namespace == SESSION_COLLAB_NAMESPACE and isinstance(existing, dict):
                        settings[namespace] = _legacy_collab_reset(existing)
            if terminal_keyboard is not None:
                settings[namespace] = _terminal_keyboard_patch(
                    settings.get(namespace), terminal_keyboard
                )
            if namespace == RUNNER_LOG_WARNINGS_NAMESPACE:
                stored = settings.get(namespace)
                if isinstance(stored, dict):
                    settings[namespace] = _prune_runner_log_warnings(stored)
            if namespace == "builtin_agent_prompts" and isinstance(settings.get(namespace), dict):
                settings[namespace] = {
                    key: row for key, row in settings[namespace].items() if row is not None
                }
            merged = _assemble_envelope(settings, validate_choice_size=False)
            if namespace == "attention" and on_attention_change is not None:
                on_attention_change(
                    session,
                    parse_stored_attention(existing or {}).model_dump(),
                    parse_stored_attention(merged["settings"].get(namespace, {})).model_dump(),
                )
            if namespace in merged["settings"]:
                self._upsert_row(
                    session,
                    user_id=user_id,
                    key=_settings_key(namespace),
                    value=_encode_namespace(namespace, merged["settings"][namespace]),
                )
            else:
                session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == user_id,
                        SqlPreference.key == _settings_key(namespace),
                    )
                )
            return merged

        return run_write_transaction(
            self._write_session, "patch_user_preferences_namespace", write
        )

    def transform_namespace(
        self,
        user_id: str,
        namespace: str,
        transform: Callable[[Any], Any],
        *,
        create_if_missing: bool = True,
    ) -> PreferencesEnvelope:
        """Transform one namespace under the same owner lock as ordinary patches."""
        if namespace not in {"calling_defaults", "session_collab", ALIASES_NAMESPACE}:
            raise UserPreferencesValidationError("Namespace does not support transforms")

        def write(session: Session) -> PreferencesEnvelope:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            settings, _ = _read_settings(session, user_id)
            settings[namespace] = transform(deepcopy(settings.get(namespace)))
            envelope = _assemble_envelope(settings, validate_choice_size=False)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key(namespace),
                value=_encode_namespace(namespace, envelope["settings"][namespace]),
            )
            return envelope

        return run_write_transaction(
            self._write_session, "transform_user_preferences_namespace", write
        )

    def session_choice_snapshot(self, user_id: str) -> SessionChoiceSnapshot:
        with self._session("read_session_choice") as session:
            return _read_choice_snapshot(session, user_id)

    def session_choice(self, user_id: str, *, include_runtime: bool = False) -> dict[str, Any]:
        snapshot = self.session_choice_snapshot(user_id)
        result = {"settings": snapshot.document, "revision": snapshot.revision}
        error = snapshot.configuration_error
        if error is not None:
            result["configurationError"] = error
        if include_runtime:
            result["runtime"] = snapshot.payload()
        return result

    def _write_drain_locks(self, session, user_id, generation, locks):
        self._upsert_row(
            session,
            user_id=user_id,
            key=_DRAIN_LOCKS_KEY,
            value=_encode_value(
                {
                    "generation": generation,
                    "locks": [
                        lock.model_dump(mode="json", by_alias=True, exclude_none=True)
                        for lock in locks.values()
                    ],
                }
            ),
        )

    def _merge_drain_locks(self, user_id, transform) -> bool:
        def write(session: Session) -> bool:
            account = lock_account(session, user_id)
            if account is not None and account.deleted_at is not None:
                return False
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            snapshot = _read_choice_snapshot(session, user_id)
            changed = transform(snapshot)
            if changed != snapshot.locks:
                self._write_drain_locks(session, user_id, snapshot.generation, changed)
                return True
            return False

        return run_write_transaction(
            self._write_session, "merge_session_choice_drain_locks", write
        )

    def apply_drain_lock_delta(
        self,
        user_id: str,
        read: SessionChoiceSnapshot,
        *,
        drops: tuple[DrainLock, ...] = (),
        admitted: DrainLock | None = None,
        replace: DrainLock | None = None,
    ) -> bool:
        def merge(current: SessionChoiceSnapshot) -> Mapping[DrainLockKey, DrainLock]:
            if current.generation != read.generation or current.revision != read.revision:
                return current.locks
            locks = dict(current.locks)
            for lock in drops:
                if locks.get(lock.key) == lock:
                    del locks[lock.key]
            if admitted is not None:
                if replace is not None:
                    existing = locks.get(admitted.key)
                    if existing is not None and (
                        existing.model_copy(update={"settings_revision": ""})
                        == replace.model_copy(update={"settings_revision": ""})
                    ):
                        locks[admitted.key] = admitted
                elif admitted.key not in locks:
                    locks[admitted.key] = admitted
            return locks

        return self._merge_drain_locks(user_id, merge)

    def close_choice_drain_locks(self, user_id: str, matches: Callable[[DrainLock], bool]) -> None:
        # A no-op needs no write transaction. Recheck under the version-row lock before deleting.
        if not any(matches(lock) for lock in self.session_choice_snapshot(user_id).locks.values()):
            return
        self._merge_drain_locks(
            user_id,
            lambda snapshot: {
                key: lock for key, lock in snapshot.locks.items() if not matches(lock)
            },
        )

    def choice_floor_off(self, user_id: str) -> dict[str, Any]:
        from omnigent.server.session_choice import FloorOff

        with self._session("read_session_choice_floor_off") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == "session_choice.floor_off",
                )
            )
        if raw is None:
            return {}
        document = json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "{}")
        return {
            pool: FloorOff(until=value["until"], windows=value.get("windows", {}))
            for pool, value in document.items()
        }

    def set_choice_floor_off(
        self,
        user_id: str,
        pool: str,
        entry: Any | None,
        *,
        create_if_missing: bool = True,
    ) -> None:
        from dataclasses import asdict

        def write(session: Session) -> None:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key == "session_choice.floor_off",
                )
            )
            document = (
                json.loads(decode(raw, max_decoded_bytes=USER_PREFERENCES_MAX_BYTES) or "{}")
                if raw
                else {}
            )
            if entry is None:
                document.pop(pool, None)
            else:
                document[pool] = asdict(entry)
            self._upsert_row(
                session,
                user_id=user_id,
                key="session_choice.floor_off",
                value=_encode_value(document),
            )

        run_write_transaction(self._write_session, "change_session_choice_floor_off", write)

    def replace_session_choice(
        self,
        user_id: str,
        value: Any,
        expected_revision: str,
        *,
        create_if_missing: bool = True,
        conversion_proof: ChoiceConversionProof | None = None,
        conversion_plan: ChoiceConversionPlanner | None = None,
    ) -> dict[str, Any]:
        """Compare and replace only the choice document under the preference lock."""
        from omnigent.server.session_choice import (
            ChoiceRevisionConflict,
            choice_document,
            normalize_rows,
        )

        incoming = parse_session_choice(value) if value is not None else None
        if incoming is not None:
            try:
                validate_session_choice_size(choice_document(incoming))
            except ValueError as exc:
                raise UserPreferencesValidationError(str(exc)) from exc

        def write(session: Session) -> dict[str, Any]:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            settings, _ = _read_settings(session, user_id)
            collab = settings.get(SESSION_COLLAB_NAMESPACE)
            collab = dict(collab) if isinstance(collab, dict) else {}
            previous = collab.get("sessionChoice")
            if choice_revision(previous) != expected_revision:
                raise ChoiceRevisionConflict(
                    "Session routing changed. Read it again before saving."
                )
            previous_version = (
                previous.get("schemaVersion", 1) if isinstance(previous, dict) else 1
            )
            if incoming is not None and (
                (type(previous_version) is int and previous_version not in (1, 2))
                or (previous_version != 1 and incoming.schema_version == 1)
            ):
                raise ChoiceRevisionConflict(
                    "Session routing version conflict. Reload a compatible settings editor."
                )
            stored = None
            if previous is not None:
                with suppress(ValidationError):
                    stored = parse_session_choice(previous)
            corrected: list[str] = []
            document = None
            normalized = SessionChoice()
            if incoming is not None:
                normalized, corrected = normalize_rows(incoming, stored)
                if conversion_proof is not None:
                    if stored is None or conversion_plan is None:
                        raise ChoiceRevisionConflict("Fresh conversion mapping is unavailable.")
                    validate_legacy_conversion(
                        stored,
                        normalized,
                        conversion_proof,
                        conversion_plan(user_id, stored),
                        expected_revision,
                    )
                document = choice_document(normalized)
                collab["sessionChoice"] = document
            else:
                if conversion_proof is not None:
                    raise ChoiceRevisionConflict("A conversion cannot clear the choice document.")
                collab.pop("sessionChoice", None)
            settings[SESSION_COLLAB_NAMESPACE] = collab
            validated = _assemble_envelope(settings)
            revision = choice_revision(document)
            if revision != expected_revision:
                runtime = _read_choice_snapshot(session, user_id)
                locks = revalidate_drain_locks(
                    normalized,
                    runtime.locks.values(),
                    revision,
                )
                # A content hash can return to its previous value after two saves.
                self._write_drain_locks(session, user_id, runtime.generation + 1, locks)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key(SESSION_COLLAB_NAMESPACE),
                value=_encode_namespace(
                    SESSION_COLLAB_NAMESPACE, validated["settings"][SESSION_COLLAB_NAMESPACE]
                ),
            )
            return {
                "settings": document,
                "revision": revision,
                "corrected": corrected,
            }

        return run_write_transaction(self._write_session, "replace_session_choice", write)

    def update_keep_warm(
        self,
        user_id: str,
        patch: Mapping[str, Any],
        *,
        merge_fn: Callable[[Any, Mapping[str, Any], dict[str, Any] | None], dict[str, Any]],
        expected_revision: str | None = None,
        create_if_missing: bool = True,
        identities: Iterable[KeepWarmIdentity] = (),
        hosts: Iterable[str] = (),
        legacy_native_agents: Iterable[tuple[str, str]] = (),
    ) -> tuple[Any, Any]:
        """Atomically validate, losslessly convert if needed, merge, and persist keep_warm."""
        identities = tuple(identities)
        hosts = tuple(hosts)
        legacy_native_agents = tuple(legacy_native_agents)

        def write(session: Session) -> tuple[Any, Any]:
            _require_user_row(session, user_id, create_if_missing)
            namespaces, _ = _read_settings(session, user_id)
            previous = deepcopy(namespaces.get(KEEP_WARM_NAMESPACE))
            if expected_revision is not None and keep_warm_revision(previous) != expected_revision:
                raise KeepWarmRevisionConflict(
                    "Keep-warm preferences changed. Read them again before saving."
                )
            validate_keep_warm_patch(patch, existing=previous, partial=True)
            if not patch:
                return previous, deepcopy(previous)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            base_namespace: Any = deepcopy(previous)
            if not isinstance(base_namespace, dict):
                base_namespace = {}
            had_prior = bool(base_namespace)
            if KEEP_WARM_NAMESPACE not in namespaces:
                collab = _parse_collab_settings(namespaces.get(SESSION_COLLAB_NAMESPACE))
                if collab.enabled and collab.keep_warm_enabled:
                    base_namespace = _legacy_keep_warm_namespace(
                        collab, legacy_native_agents, int(time.time())
                    )
                    had_prior = True
            converted_layers: dict[str, Any] | None = None
            if (
                "layers" in patch
                and isinstance(patch["layers"], Mapping)
                and not isinstance(base_namespace.get("layers"), dict)
            ):
                parsed = _parse_keep_warm_settings(base_namespace)
                converted_layers = _convert_keep_warm_layers(parsed, identities, hosts)
                if had_prior:
                    base_namespace.setdefault("migratedToLayersAt", int(time.time()))
            updated = merge_fn(base_namespace, patch, converted_layers)
            validate_keep_warm_patch(updated, existing=previous)
            namespaces[KEEP_WARM_NAMESPACE] = updated
            merged = _assemble_envelope(namespaces, validate_choice_size=False)
            saved = merged["settings"][KEEP_WARM_NAMESPACE]
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key(KEEP_WARM_NAMESPACE),
                value=_encode_namespace(KEEP_WARM_NAMESPACE, saved),
            )
            return previous, saved

        return run_write_transaction(self._write_session, "update_keep_warm", write)

    def convert_keep_warm(
        self,
        user_id: str,
        identities: Iterable[KeepWarmIdentity],
        hosts: Iterable[str],
        *,
        dry_run: bool,
        create_if_missing: bool = True,
        legacy_native_agents: Iterable[tuple[str, str]] = (),
        target: Literal["cells", "layers"] = "cells",
    ) -> dict[str, Any]:
        """Convert one snapshot under the preference lock without losing legacy values."""
        if type(dry_run) is not bool:
            raise UserPreferencesValidationError("dry_run must be a boolean")
        if target not in ("cells", "layers"):
            raise UserPreferencesValidationError("target must be 'cells' or 'layers'")
        identities = tuple(identities)
        hosts = tuple(hosts)
        legacy_native_agents = tuple(legacy_native_agents)

        def write(session: Session) -> dict[str, Any]:
            _require_user_row(session, user_id, create_if_missing)
            if not dry_run:
                self._upsert_row(
                    session,
                    user_id=user_id,
                    key=_ENVELOPE_VERSION_KEY,
                    value=_encode_value(USER_PREFERENCE_VERSION),
                )
            namespaces, _ = _read_settings(session, user_id)
            _assemble_envelope(namespaces, validate_choice_size=False)
            namespace = namespaces.get(KEEP_WARM_NAMESPACE)
            if not isinstance(namespace, dict):
                namespace = {}
            if KEEP_WARM_NAMESPACE not in namespaces:
                collab = _parse_collab_settings(namespaces.get(SESSION_COLLAB_NAMESPACE))
                if collab.enabled and collab.keep_warm_enabled:
                    namespace = _legacy_keep_warm_namespace(
                        collab, legacy_native_agents, int(time.time())
                    )
            settings = _parse_keep_warm_settings(namespace)
            if target == "layers":
                if settings.layers is not None:
                    already = True
                    layers = _keep_warm_layers_to_dict(settings.layers)
                else:
                    already = False
                    layers = _convert_keep_warm_layers(settings, identities, hosts)
                    namespace = {
                        **namespace,
                        "layers": layers,
                        "migratedToLayersAt": int(time.time()),
                    }
                namespaces[KEEP_WARM_NAMESPACE] = namespace
                try:
                    _assemble_envelope(namespaces)
                except UserPreferencesValidationError as exc:
                    raise UserPreferencesValidationError(
                        f"Keep-warm conversion exceeds the "
                        f"{USER_PREFERENCES_MAX_BYTES // 1024} KiB envelope: "
                        f"{len(set(hosts) | {''})} hosts, "
                        f"{sum(len(rows) for rows in layers['cells'].values())} cells; {exc}"
                    ) from exc
                if not dry_run and not already:
                    self._upsert_row(
                        session,
                        user_id=user_id,
                        key=_settings_key(KEEP_WARM_NAMESPACE),
                        value=_encode_value(namespace),
                    )
                return {
                    "layers": layers,
                    "already": already,
                    "banner": (
                        "Converted from your previous settings · saved when you first edit."
                    ),
                    "bytes": len(_encode_value(namespace).encode("utf-8")),
                    "migratedToLayersAt": namespace.get("migratedToLayersAt"),
                }
            already = settings.cells is not None
            if already:
                cells = namespace["cells"]
            else:
                cells = _convert_keep_warm_cells(settings, identities, hosts)
                namespace = {**namespace, "cells": cells, "migratedToCellsAt": int(time.time())}
            namespaces[KEEP_WARM_NAMESPACE] = namespace
            column_keys = {
                key for rows in cells.values() if isinstance(rows, dict) for key in rows
            }
            if not already:
                from omnigent.db.utils import builtin_agent_id
                from omnigent.harness_plugins import product_agent_harnesses

                products = {
                    builtin_agent_id(name): harness
                    for name, harness in product_agent_harnesses().items()
                }
                column_keys.update(
                    f"harness:{products[key]}" if key in products else key
                    for key in settings.agents
                )
            columns = sorted(column_keys)
            cell_count = sum(len(rows) for rows in cells.values() if isinstance(rows, dict))
            try:
                _assemble_envelope(namespaces)
            except UserPreferencesValidationError as exc:
                raise UserPreferencesValidationError(
                    f"Keep-warm conversion exceeds the "
                    f"{USER_PREFERENCES_MAX_BYTES // 1024} KiB envelope: "
                    f"{len(set(hosts) | {''})} hosts, {len(columns)} columns, "
                    f"{cell_count} cells; {exc}"
                ) from exc
            if not dry_run and not already:
                self._upsert_row(
                    session,
                    user_id=user_id,
                    key=_settings_key(KEEP_WARM_NAMESPACE),
                    value=_encode_value(namespace),
                )
            return {
                "cells": cells,
                "columns": columns,
                "already": already,
                "banner": (
                    "Converted from your previous settings · saved when you first edit. "
                    "New hosts start off; new agents start off unless their harness has a column."
                ),
                "bytes": len(_encode_value(namespace).encode("utf-8")),
                "migratedToCellsAt": namespace.get("migratedToCellsAt"),
            }

        return run_write_transaction(self._write_session, "convert_keep_warm", write)

    def migrate_worktree_archive(
        self, user_id: str, delete_safe: bool, *, create_if_missing: bool = True
    ) -> dict[str, Any]:
        """Initialize the archive namespace once under the preference write lock."""
        if type(delete_safe) is not bool:
            raise UserPreferencesValidationError("delete_safe must be a boolean")

        from omnigent.worktree_archive import normalize_archive_preference

        def write(session: Session) -> dict[str, Any]:
            _require_user_row(session, user_id, create_if_missing)
            self._upsert_row(
                session,
                user_id=user_id,
                key=_ENVELOPE_VERSION_KEY,
                value=_encode_value(USER_PREFERENCE_VERSION),
            )
            settings, _ = _read_settings(session, user_id)
            if WORKTREE_ARCHIVE_NAMESPACE in settings:
                existing = settings[WORKTREE_ARCHIVE_NAMESPACE]
                _validate_worktree_archive(existing)
                return normalize_archive_preference(existing)
            value = normalize_archive_preference(
                {"mode": "delete_safe" if delete_safe else "never"}
            )
            self._upsert_row(
                session,
                user_id=user_id,
                key=_settings_key(WORKTREE_ARCHIVE_NAMESPACE),
                value=_encode_value(value),
            )
            return value

        return run_write_transaction(self._write_session, "migrate_worktree_archive", write)
