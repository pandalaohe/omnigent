"""Official auto-mode rule texts passed through to Claude Code and Codex.

The texts live in the owner's ``agent_controls`` document under
``agents.<harness>.official`` and reach the vendor's own configuration at launch:
Claude Code's ``autoMode`` lists in its settings, Codex's ``auto_review.policy``.
Omnigent never interprets them; it validates their shape and size only.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

_logger = logging.getLogger(__name__)

CLAUDE_AUTO_MODE_HARNESSES: frozenset[str] = frozenset({"claude-native", "claude-sdk"})
CODEX_AUTO_REVIEW_HARNESSES: frozenset[str] = frozenset({"codex-native"})
OFFICIAL_RULES_HARNESSES: frozenset[str] = CLAUDE_AUTO_MODE_HARNESSES | CODEX_AUTO_REVIEW_HARNESSES

CLAUDE_AUTO_MODE_LISTS: tuple[str, ...] = ("environment", "allow", "soft_deny", "hard_deny")
# Claude splices its built-in entries where this literal appears.
CLAUDE_DEFAULTS_ENTRY = "$defaults"
CODEX_AUTO_REVIEW_POLICY_KEY = "auto_review.policy"
# Spawn env carrying the Claude ``autoMode`` lists to a claude-sdk worker.
CLAUDE_SDK_AUTO_MODE_ENV = "HARNESS_CLAUDE_SDK_AUTO_MODE"

MAX_OFFICIAL_CHARS = 4000
MAX_CLAUDE_ENTRY_CHARS = 500
MAX_CLAUDE_LIST_ENTRIES = 50

# Claude refuses list entries holding control characters; a policy keeps line breaks and
# tabs. Lone surrogates cannot be encoded for either CLI.
_ENTRY_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
_POLICY_FORBIDDEN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _clean_entries(raw: object, path: str) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{path} must be a list of strings")
    entries: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{path} must be a list of strings")
        entry = item.strip()
        if not entry:
            continue
        if _ENTRY_FORBIDDEN.search(entry):
            raise ValueError(f"{path} entries must be single lines without control characters")
        if len(entry) > MAX_CLAUDE_ENTRY_CHARS:
            raise ValueError(f"{path} entries must be at most {MAX_CLAUDE_ENTRY_CHARS} characters")
        entries.append(entry)
    entries = list(dict.fromkeys(entries))
    if len(entries) > MAX_CLAUDE_LIST_ENTRIES:
        raise ValueError(f"{path} must have at most {MAX_CLAUDE_LIST_ENTRIES} entries")
    return entries


def validate_official_rules(harness: str, raw: object, path: str) -> dict[str, Any]:
    """Strictly validate one agent's ``official`` section; empty values are dropped.

    :param harness: Canonical agent key, e.g. ``"claude-native"``.
    :param raw: The submitted section.
    :param path: Document path used in error messages.
    :returns: The cleaned section, ``{}`` when nothing is set.
    :raises ValueError: On a shape, character or size violation.
    """
    if harness not in OFFICIAL_RULES_HARNESSES:
        raise ValueError(f"{path} is supported only for Claude Code and Codex")
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be an object")
    allowed = {"auto_mode"} if harness in CLAUDE_AUTO_MODE_HARNESSES else {"auto_review_policy"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{path} has unknown key {sorted(unknown)[0]!r}")
    clean: dict[str, Any] = {}
    if "auto_mode" in raw:
        auto_mode = raw["auto_mode"]
        if not isinstance(auto_mode, Mapping):
            raise ValueError(f"{path}.auto_mode must be an object")
        unknown_lists = set(auto_mode) - set(CLAUDE_AUTO_MODE_LISTS)
        if unknown_lists:
            raise ValueError(f"{path}.auto_mode has unknown key {sorted(unknown_lists)[0]!r}")
        lists = {
            name: _clean_entries(auto_mode[name], f"{path}.auto_mode.{name}")
            for name in CLAUDE_AUTO_MODE_LISTS
            if name in auto_mode
        }
        lists = {name: entries for name, entries in lists.items() if entries}
        if sum(len(entry) for entries in lists.values() for entry in entries) > MAX_OFFICIAL_CHARS:
            raise ValueError(
                f"{path}.auto_mode must total at most {MAX_OFFICIAL_CHARS} characters"
            )
        if lists:
            clean["auto_mode"] = lists
    if "auto_review_policy" in raw:
        policy = raw["auto_review_policy"]
        if not isinstance(policy, str):
            raise ValueError(f"{path}.auto_review_policy must be a string")
        policy = policy.strip()
        if _POLICY_FORBIDDEN.search(policy):
            raise ValueError(f"{path}.auto_review_policy must not contain control characters")
        if len(policy) > MAX_OFFICIAL_CHARS:
            raise ValueError(
                f"{path}.auto_review_policy must be at most {MAX_OFFICIAL_CHARS} characters"
            )
        if policy:
            clean["auto_review_policy"] = policy
    return clean


def parse_official_rules_lenient(harness: str, raw: object) -> dict[str, Any] | None:
    """Read a stored ``official`` section, dropping it whole when it no longer validates."""
    try:
        clean = validate_official_rules(harness, raw, "official")
    except ValueError:
        return None
    return clean or None


def official_rules_for_harness(
    document: Mapping[str, Any] | None, harness: str
) -> dict[str, Any] | None:
    """Return the parsed ``official`` section the owner saved for *harness*."""
    agents = document.get("agents") if isinstance(document, Mapping) else None
    agent = agents.get(harness) if isinstance(agents, Mapping) else None
    official = agent.get("official") if isinstance(agent, Mapping) else None
    return official if isinstance(official, dict) and official else None


def claude_auto_mode_settings(official: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """Build Claude Code's ``autoMode`` block, keeping the built-in entries in every list.

    :param official: The agent's parsed ``official`` section, or ``None``.
    :returns: ``{"environment": ["$defaults", ...], ...}``, or ``None`` when no list is set.
    """
    auto_mode = official.get("auto_mode") if isinstance(official, Mapping) else None
    if not isinstance(auto_mode, Mapping):
        return None
    block: dict[str, list[str]] = {}
    for name in CLAUDE_AUTO_MODE_LISTS:
        entries = auto_mode.get(name)
        if not isinstance(entries, list) or not entries:
            continue
        values = [entry for entry in entries if isinstance(entry, str) and entry]
        if CLAUDE_DEFAULTS_ENTRY not in values:
            values.insert(0, CLAUDE_DEFAULTS_ENTRY)
        block[name] = values
    return block or None


def merge_claude_auto_mode(
    settings: dict[str, Any], block: Mapping[str, list[str]] | None
) -> None:
    """Merge *block* into a Claude settings document's ``autoMode`` in place."""
    if not block:
        return
    existing = settings.get("autoMode")
    merged: dict[str, Any] = dict(existing) if isinstance(existing, Mapping) else {}
    for name, entries in block.items():
        current = merged.get(name)
        prior = (
            [item for item in current if isinstance(item, str)]
            if isinstance(current, list)
            else []
        )
        merged[name] = list(dict.fromkeys([*prior, *entries]))
    settings["autoMode"] = merged


def merge_claude_auto_mode_json(settings_json: str, block: Mapping[str, list[str]] | None) -> str:
    """Return *settings_json* with *block* merged into its ``autoMode``."""
    if not block:
        return settings_json
    settings = json.loads(settings_json)
    if not isinstance(settings, dict):
        return settings_json
    merge_claude_auto_mode(settings, block)
    # Unescaped text keeps the inline ``--settings`` argument within Windows' command-line limit.
    return json.dumps(settings, separators=(",", ":"), ensure_ascii=False)


def codex_auto_review_override(official: Mapping[str, Any] | None) -> str | None:
    """Return the Codex ``-c`` assignment for the saved review policy, or ``None``."""
    policy = official.get("auto_review_policy") if isinstance(official, Mapping) else None
    if not isinstance(policy, str) or not policy.strip():
        return None
    # A JSON string without ASCII escaping is a valid TOML basic string.
    return f"{CODEX_AUTO_REVIEW_POLICY_KEY}={json.dumps(policy, ensure_ascii=False)}"


async def fetch_official_rules(
    server_client: Any, session_id: str, harness: str
) -> dict[str, Any] | None:
    """Read the session owner's saved texts for *harness* from the server.

    A launch that cannot read them proceeds with the vendor defaults.

    :param server_client: The runner's ``httpx.AsyncClient`` for the server, or ``None``.
    :param session_id: Session being launched or resumed.
    :param harness: Canonical agent key, e.g. ``"codex-native"``.
    :returns: The agent's validated section, or ``None``.
    """
    if server_client is None or harness not in OFFICIAL_RULES_HARNESSES:
        return None
    from urllib.parse import quote

    try:
        response = await server_client.get(
            f"/v1/sessions/{quote(session_id, safe='')}/official-permission-rules",
            timeout=10.0,
        )
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        body = response.json()
    except Exception as exc:  # noqa: BLE001 — an unreadable answer launches with vendor defaults
        _logger.warning(
            "Official permission rules unavailable for session %s (%s); vendor defaults apply",
            session_id,
            type(exc).__name__ if not isinstance(exc, ValueError) else exc,
        )
        return None
    agents = body.get("agents") if isinstance(body, dict) else None
    raw = agents.get(harness) if isinstance(agents, dict) else None
    return parse_official_rules_lenient(harness, raw) if raw is not None else None
