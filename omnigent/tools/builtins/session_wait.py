"""Schema and argument validation for the calling session's durable waits."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast

from omnigent.tools.base import Tool

_WAIT_KINDS = frozenset({"process", "file", "command", "manual"})
_COMMON_SET_FIELDS = frozenset({"kind", "summary", "result_hint", "deadline_minutes", "test_run"})
_KIND_FIELDS: dict[str, frozenset[str]] = {
    "process": frozenset({"pid", "exit_file", "fail_match"}),
    "file": frozenset({"path", "condition", "match", "fail_match"}),
    "command": frozenset(
        {
            "argv",
            "mode",
            "waiting_codes",
            "done_output",
            "waiting_output",
            "fail_output",
            "cwd",
        }
    ),
    "manual": frozenset(),
}
_CONDITIONS = frozenset({"exists", "absent", "contains"})
_MODES = frozenset({"exit_zero_done", "exit_nonzero_done"})


def _text(value: object, key: str, limit: int) -> str | None:
    """Return stripped-NUL text within ``limit``, rejecting blank/non-string values."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    text = value.replace("\0", "")
    if not text.strip():
        raise ValueError(f"{key} must not be blank")
    if len(text) > limit:
        raise ValueError(f"{key} must be at most {limit} characters")
    return text


def _path(value: object, key: str) -> str | None:
    """Return a non-blank path without NUL bytes, or ``None`` when absent."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    if "\0" in value:
        raise ValueError(f"{key} must not contain NUL bytes")
    if not value.strip():
        raise ValueError(f"{key} must not be blank")
    return value


def _bounded_integer(value: object, key: str, minimum: int, maximum: int) -> int:
    """Return an integer in range, rejecting booleans and non-integers."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{key} must be an integer between {minimum} and {maximum}")
    return value


def _validate_set(arguments: Mapping[str, object], kind: str) -> None:
    """Validate the kind-specific fields of a ``set`` action."""
    kind_fields = _KIND_FIELDS[kind]
    if set(arguments) - {"action"} - _COMMON_SET_FIELDS - kind_fields:
        raise ValueError(f"Unexpected arguments for a {kind} wait")
    if "deadline_minutes" in arguments:
        _bounded_integer(arguments["deadline_minutes"], "deadline_minutes", 1, 10080)
    elif kind == "manual":
        raise ValueError("manual waits require deadline_minutes")
    if kind == "manual":
        return
    if kind == "process":
        pid = arguments.get("pid")
        if type(pid) is not int or pid < 1:
            raise ValueError("pid must be a positive integer")
        _path(arguments.get("exit_file"), "exit_file")
        _text(arguments.get("fail_match"), "fail_match", 128)
        return
    if kind == "file":
        if _path(arguments.get("path"), "path") is None:
            raise ValueError("path is required for a file wait")
        condition = arguments.get("condition", "exists")
        if condition not in _CONDITIONS:
            raise ValueError("condition must be exists, absent or contains")
        match = _text(arguments.get("match"), "match", 128)
        if condition == "contains" and match is None:
            raise ValueError("match is required when condition is contains")
        if condition != "contains" and "match" in arguments:
            raise ValueError("match is only allowed when condition is contains")
        _text(arguments.get("fail_match"), "fail_match", 128)
        return
    argv = arguments.get("argv")
    if not isinstance(argv, list) or not 1 <= len(argv) <= 32:
        raise ValueError("argv must be a list of 1 to 32 arguments")
    for item in argv:
        if not isinstance(item, str) or "\0" in item or not item.strip():
            raise ValueError("argv entries must be non-empty strings without NUL bytes")
    if arguments.get("mode", "exit_zero_done") not in _MODES:
        raise ValueError("mode must be exit_zero_done or exit_nonzero_done")
    codes = arguments.get("waiting_codes")
    if codes is not None and (
        not isinstance(codes, list)
        or len(codes) > 16
        or any(type(code) is not int for code in codes)
    ):
        raise ValueError("waiting_codes must be a list of at most 16 integers")
    for key in ("done_output", "waiting_output", "fail_output"):
        _text(arguments.get(key), key, 128)
    _path(arguments.get("cwd"), "cwd")


def validate_session_wait_arguments(
    args: Mapping[str, object],
) -> Literal["set", "read", "clear"]:
    """Reject malformed actions before either tier classification or dispatch.

    Heavy-command rejection stays in :func:`omnigent.session_wait.parse_wait_spec`
    so the permission tiers classify the argv with their normal EXEC rules.
    """
    action = args.get("action")
    if not isinstance(action, str) or action not in ("set", "read", "clear"):
        raise ValueError("action must be set, read or clear")
    if action != "set":
        if set(args) - {"action"}:
            raise ValueError(f"Unexpected arguments for {action}")
        return cast(Literal["set", "read", "clear"], action)
    kind = args.get("kind")
    if not isinstance(kind, str) or kind not in _WAIT_KINDS:
        raise ValueError("kind must be process, file, command or manual")
    if _text(args.get("summary"), "summary", 160) is None:
        raise ValueError("summary is required")
    _text(args.get("result_hint"), "result_hint", 240)
    if "test_run" in args:
        from omnigent.session_wait import validate_test_run

        validate_test_run(args["test_run"])
    _validate_set(args, kind)
    return "set"


class SysSessionWaitTool(Tool):
    """Runner-dispatched durable wait controls, bound to the calling session."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_wait"

    @classmethod
    def description(cls) -> str:
        return (
            "Arm, read, or clear this session's durable wait "
            "(process, file, lightweight command, or manual deadline)."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["set", "read", "clear"]},
                        "kind": {
                            "type": "string",
                            "enum": ["process", "file", "command", "manual"],
                        },
                        "summary": {"type": "string"},
                        "result_hint": {"type": "string"},
                        "test_run": {
                            "type": "object",
                            "description": (
                                "Optional test environment and run IDs from the queue. "
                                "Used for display only. Does not change the wait condition."
                            ),
                            "properties": {
                                "environment": {"type": "string", "maxLength": 64},
                                "id": {"type": "string", "maxLength": 128},
                            },
                            "required": ["environment", "id"],
                            "additionalProperties": False,
                        },
                        "deadline_minutes": {"type": "integer"},
                        "pid": {"type": "integer"},
                        "exit_file": {"type": "string"},
                        "fail_match": {"type": "string"},
                        "path": {"type": "string"},
                        "condition": {
                            "type": "string",
                            "enum": ["exists", "absent", "contains"],
                        },
                        "match": {"type": "string"},
                        "argv": {"type": "array", "items": {"type": "string"}},
                        "mode": {
                            "type": "string",
                            "enum": ["exit_zero_done", "exit_nonzero_done"],
                        },
                        "waiting_codes": {"type": "array", "items": {"type": "integer"}},
                        "done_output": {"type": "string"},
                        "waiting_output": {"type": "string"},
                        "fail_output": {"type": "string"},
                        "cwd": {"type": "string"},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
