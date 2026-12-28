"""Shared helpers for verifying complete shell commands on approval cards."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from omnigent.policies.builtins._shell import SHELL_TOOLS, shell_command

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WRAPPED_JSON_PREVIEW_RE = re.compile(r"^[A-Za-z_][\w.-]*\(([\s\S]*)$")


def _strip_mcp_tool(tool_name: str) -> str:
    return tool_name.split("__", 2)[-1] if tool_name.startswith("mcp__") else tool_name


def extract_gate_shell_command(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
) -> str | None:
    """Return the full shell command for a gated shell tool call, or ``None``."""
    if not tool_name or not isinstance(arguments, Mapping):
        return None
    base_tool = _strip_mcp_tool(tool_name)
    if base_tool not in SHELL_TOOLS:
        return None
    raw_args = arguments if isinstance(arguments, dict) else dict(arguments)
    cmd = shell_command(base_tool, raw_args)
    if isinstance(cmd, str) and cmd.strip():
        return cmd
    return None


def command_sha256(command: str) -> str:
    """Return the lowercase SHA-256 hex digest of a UTF-8 command string."""
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


def is_valid_sha256(value: object) -> bool:
    """Return whether *value* is a 64-character lowercase hex SHA-256 digest."""
    return isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None


def verified_full_command(params: Mapping[str, Any]) -> str | None:
    """Return ``full_command`` only when it matches its recorded ``command_sha256``."""
    full_cmd = params.get("full_command")
    expected_sha = params.get("command_sha256")
    if not isinstance(full_cmd, str) or not full_cmd:
        return None
    if not is_valid_sha256(expected_sha):
        return None
    if command_sha256(full_cmd) != expected_sha:
        return None
    return full_cmd


def is_bounded_truncated_mapping(value: object) -> bool:
    """Return whether *value* is the truncated sentinel emitted by ``_bounded_approval_value``."""
    return (
        isinstance(value, Mapping)
        and value.get("truncated") is True
        and isinstance(value.get("preview"), str)
    )


def is_truncated_json_preview(preview: object) -> bool:
    """Return whether a JSON-shaped preview string fails to parse because it was cut."""
    if not isinstance(preview, str):
        return False
    trimmed = preview.strip()
    if not trimmed:
        return False
    if trimmed[0] in "{[":
        body = trimmed
    else:
        match = _WRAPPED_JSON_PREVIEW_RE.match(trimmed)
        if match is None:
            return False
        body = match.group(1)
        if body.endswith(")"):
            body = body[:-1]
        if not body or body[0] not in "{[":
            return False
    try:
        json.loads(body)
    except ValueError:
        return True
    return False


def resolve_permission_tier_shell_command(
    params: Mapping[str, Any],
    tool_name: str,
) -> tuple[str | None, bool]:
    """Resolve ``(command, incomplete)`` for a ``permission_tier`` shell approval card."""
    if params.get("command_incomplete") is True:
        return None, True
    raw_sha = params.get("command_sha256")
    expected_sha = raw_sha if is_valid_sha256(raw_sha) else None
    if "full_command" in params:
        verified = verified_full_command(params)
        return (verified, False) if verified is not None else (None, True)
    cmd = params.get("command")
    if isinstance(cmd, str) and cmd.strip():
        if expected_sha is not None and command_sha256(cmd) != expected_sha:
            return None, True
        return cmd, False
    tool_input = params.get("tool_input")
    if is_bounded_truncated_mapping(tool_input):
        return None, True
    if isinstance(tool_input, Mapping):
        extracted = extract_gate_shell_command(tool_name, tool_input)
        if extracted is not None:
            if expected_sha is not None and command_sha256(extracted) != expected_sha:
                return None, True
            return extracted, False
    preview = params.get("content_preview")
    if not isinstance(preview, str) or not preview.strip():
        return None, expected_sha is not None
    if len(preview) >= 4096:
        return None, True
    try:
        parsed = json.loads(preview)
    except ValueError:
        return None, True
    if isinstance(parsed, dict):
        extracted = extract_gate_shell_command(tool_name, parsed)
        if extracted is not None:
            if expected_sha is not None and command_sha256(extracted) != expected_sha:
                return None, True
            return extracted, False
    return None, expected_sha is not None


def rehydrate_restored_safe_command(params: dict[str, Any]) -> dict[str, Any]:
    """Recover RAM-only ``full_command`` from verified stored ``tool_input`` on restart."""
    if params.get("phase") != "permission_tier" or params.get("approval_blind") is True:
        return params
    cls = params.get("approval_class")
    if isinstance(cls, Mapping) and cls.get("code") == "C4":
        return params
    if is_valid_sha256(params.get("command_sha256")):
        expected_sha = str(params["command_sha256"])
        tool_input = params.get("tool_input")
        if isinstance(tool_input, Mapping) and not is_bounded_truncated_mapping(tool_input):
            cmd = extract_gate_shell_command(str(params.get("tool_name") or ""), tool_input)
            if cmd is not None and command_sha256(cmd) == expected_sha:
                return {**params, "full_command": cmd}
        return {**params, "command_incomplete": True}
    if is_bounded_truncated_mapping(params.get("tool_input")):
        return {**params, "command_incomplete": True}
    return params
