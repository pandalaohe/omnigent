"""Schema and argument validation for the task-board and attention tools."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from omnigent.server.task_board.models import NATIVE_SOURCE, SOURCE_ID_RE
from omnigent.server.task_board.references import BareUid, ItemRef, SessionRef, parse_ref
from omnigent.tools.base import Tool

TASK_BOARD_TOOL_NAMES = frozenset({"sys_task", "sys_attention"})
TASK_READ_ACTIONS = frozenset({"get", "list"})
ATTENTION_READ_ACTIONS = frozenset({"list", "settings_get", "coordinator_get"})

_MAX_EPOCH = 253402300800
_OPEN_PROGRESS = frozenset({"needs-action", "in-process"})
_DISPOSITIONS = frozenset({"done", "cancelled", "duplicate"})
_LIST_STATES = frozenset({"open", "closed", "all"})
_WATCH_REASONS = frozenset({"created", "dispatched", "replied", "manual"})
_CHECK_OPS = frozenset({"add", "tick", "untick", "remove"})
_ATTENTION_FILTERS = frozenset(
    {"starred", "watched", "stalled", "overdue", "waiting_on_me", "closed_unticked", "stuck"}
)
_SETTINGS_SCOPES = frozenset({"personal", "project"})


def _require_nonblank_str(value: object, name: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError(f"{name} must be a non-empty string within {max_len} characters")
    return value


def _check_optional_str(
    value: object, name: str, max_len: int, *, allow_null: bool = False
) -> None:
    if value is None and allow_null:
        return
    if not isinstance(value, str) or len(value) > max_len:
        raise ValueError(f"{name} must be a string within {max_len} characters")


def _check_source(value: object) -> None:
    if not isinstance(value, str) or SOURCE_ID_RE.fullmatch(value) is None:
        raise ValueError("source must match the task-board source id pattern")


def _check_ref(value: object) -> ItemRef | SessionRef | BareUid:
    if not isinstance(value, str):
        raise ValueError("ref must be a string")
    return parse_ref(value)


def native_uid_from_ref(ref: str) -> str:
    """Extract the native task UID from ``native/<uid>`` or a bare UID."""
    parsed = parse_ref(ref)
    if isinstance(parsed, SessionRef):
        raise ValueError("Task actions require a task ref, not a session ref")
    if isinstance(parsed, ItemRef):
        if parsed.source_id != NATIVE_SOURCE:
            raise ValueError("Only native tasks can be modified; external items are read-only")
        return parsed.uid
    return parsed.uid


def _check_owner(value: object, *, allow_null: bool) -> None:
    if value is None and allow_null:
        return
    if not isinstance(value, str) or len(value) > 136:
        raise ValueError("owner must be 'user' or 'session:<id>'")
    if value != "user" and not (value.startswith("session:") and len(value) > len("session:")):
        raise ValueError("owner must be 'user' or 'session:<id>'")


def _check_epoch(value: object, name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be finite UTC epoch seconds or null")
    number = float(value)
    if not math.isfinite(number) or not 0 <= number < _MAX_EPOCH:
        raise ValueError(f"{name} must be finite UTC epoch seconds or null")


def _check_native_fields(arguments: Mapping[str, object], *, allow_null: bool) -> None:
    if "project" in arguments and "group" in arguments:
        raise ValueError("Specify either project or group, not both")
    if "series" in arguments and "group" in arguments:
        raise ValueError("Specify either series or group, not both")
    if "title" in arguments:
        _require_nonblank_str(arguments["title"], "title", 500)
    if "key" in arguments:
        key = arguments["key"]
        if not (key is None and allow_null):
            _require_nonblank_str(key, "key", 64)
    if "series" in arguments:
        series = arguments["series"]
        if not (series is None and allow_null):
            _require_nonblank_str(series, "series", 64)
    if "description" in arguments:
        _check_optional_str(arguments["description"], "description", 20000, allow_null=allow_null)
    if "progress" in arguments:
        if arguments["progress"] not in _OPEN_PROGRESS:
            raise ValueError("progress must be needs-action or in-process")
    if "keywords" in arguments:
        keywords = arguments["keywords"]
        if keywords is None and allow_null:
            pass
        elif not isinstance(keywords, dict) or any(
            not isinstance(k, str) or v is not True for k, v in keywords.items()
        ):
            raise ValueError("keywords must be an object mapping label names to true")
    for field_name in ("relatedTo", "links"):
        if field_name not in arguments:
            continue
        mapping = arguments[field_name]
        if mapping is None and allow_null:
            continue
        if not isinstance(mapping, dict) or any(not isinstance(k, str) for k in mapping):
            raise ValueError(f"{field_name} must be an object")
    if "project" in arguments:
        project = arguments["project"]
        if not (project is None and allow_null):
            _require_nonblank_str(project, "project", 64)
    if "group" in arguments:
        group = arguments["group"]
        if group is None and allow_null:
            pass
        elif not isinstance(group, dict) or not isinstance(group.get("id"), str):
            raise ValueError("group must be an object with a string id")
        else:
            _require_nonblank_str(group["id"], "group.id", 64)
            if "name" in group and group["name"] is not None:
                _require_nonblank_str(group["name"], "group.name", 64)
    if "owner" in arguments:
        _check_owner(arguments["owner"], allow_null=allow_null)
    if "ask_id" in arguments:
        ask_id = arguments["ask_id"]
        if not (ask_id is None and allow_null):
            _require_nonblank_str(ask_id, "ask_id", 128)


def validate_task_arguments(arguments: Mapping[str, object]) -> str:
    """Validate ``sys_task`` arguments before tier classification and dispatch."""
    action = arguments.get("action")
    allowed: dict[str, set[str]] = {
        "create": {
            "title",
            "description",
            "progress",
            "keywords",
            "relatedTo",
            "links",
            "project",
            "key",
            "series",
            "group",
            "owner",
            "ask_id",
        },
        "get": {"ref", "source"},
        "list": {"project", "source", "state", "label", "owner", "text", "limit"},
        "update": {
            "ref",
            "title",
            "description",
            "progress",
            "keywords",
            "relatedTo",
            "links",
            "project",
            "key",
            "series",
            "group",
            "owner",
            "expected_sequence",
            "ask_id",
        },
        "comment": {"ref", "text"},
        "close": {
            "ref",
            "disposition",
            "reason",
            "offer_acceptance",
            "delivery_summary",
            "delivery_ref",
        },
        "offer": {"ask_id", "ref", "delivery_summary", "delivery_ref"},
        "reopen": {"ref"},
    }
    if not isinstance(action, str) or action not in allowed:
        raise ValueError(
            "action must be create, get, list, update, comment, close, offer or reopen"
        )
    unexpected = set(arguments) - {"action"} - allowed[action]
    if unexpected:
        raise ValueError(f"Unexpected arguments for {action}: {', '.join(sorted(unexpected))}")

    if action == "create":
        if "title" not in arguments:
            raise ValueError("create requires title")
        _check_native_fields(arguments, allow_null=False)
    elif action == "get":
        if "ref" not in arguments:
            raise ValueError("get requires ref")
        parsed = _check_ref(arguments["ref"])
        if isinstance(parsed, SessionRef):
            raise ValueError("get requires a task ref, not a session ref")
        if "source" in arguments:
            _check_source(arguments["source"])
    elif action == "list":
        if "project" in arguments:
            _require_nonblank_str(arguments["project"], "project", 64)
        if "source" in arguments:
            _check_source(arguments["source"])
        if "state" in arguments and arguments["state"] not in _LIST_STATES:
            raise ValueError("state must be open, closed or all")
        if "label" in arguments:
            _require_nonblank_str(arguments["label"], "label", 128)
        if "owner" in arguments:
            _require_nonblank_str(arguments["owner"], "owner", 136)
        if "text" in arguments:
            _require_nonblank_str(arguments["text"], "text", 200)
        if "limit" in arguments:
            limit = arguments["limit"]
            if type(limit) is not int or not 1 <= limit <= 500:
                raise ValueError("limit must be an integer between 1 and 500")
    elif action == "update":
        if "ref" not in arguments or not isinstance(arguments["ref"], str):
            raise ValueError("update requires ref")
        native_uid_from_ref(arguments["ref"])
        if not (set(arguments) - {"action", "ref", "expected_sequence"}):
            raise ValueError("update requires at least one field to change")
        if "expected_sequence" in arguments:
            seq = arguments["expected_sequence"]
            if type(seq) is not int or seq < 0:
                raise ValueError("expected_sequence must be a non-negative integer")
        _check_native_fields(arguments, allow_null=True)
    elif action == "comment":
        if "ref" not in arguments or not isinstance(arguments["ref"], str):
            raise ValueError("comment requires ref")
        native_uid_from_ref(arguments["ref"])
        if "text" not in arguments:
            raise ValueError("comment requires text")
        _require_nonblank_str(arguments["text"], "text", 2000)
    elif action == "close":
        if "ref" not in arguments or not isinstance(arguments["ref"], str):
            raise ValueError("close requires ref")
        native_uid_from_ref(arguments["ref"])
        if arguments.get("disposition") not in _DISPOSITIONS:
            raise ValueError("close requires disposition: done, cancelled or duplicate")
        if "reason" in arguments:
            _check_optional_str(arguments["reason"], "reason", 2000, allow_null=False)
        if "offer_acceptance" in arguments:
            offer_flag = arguments["offer_acceptance"]
            if type(offer_flag) is not bool:
                raise ValueError("offer_acceptance must be a boolean")
            if offer_flag and arguments.get("disposition") != "done":
                raise ValueError("offer_acceptance requires disposition: done")
        if "delivery_summary" in arguments:
            _check_optional_str(
                arguments["delivery_summary"], "delivery_summary", 500, allow_null=True
            )
        if "delivery_ref" in arguments:
            _check_optional_str(arguments["delivery_ref"], "delivery_ref", 255, allow_null=True)
    elif action == "offer":
        if "ask_id" not in arguments and "ref" not in arguments:
            raise ValueError("offer requires ask_id or ref")
        if "ask_id" in arguments:
            _require_nonblank_str(arguments["ask_id"], "ask_id", 128)
        if "ref" in arguments:
            parsed = _check_ref(arguments["ref"])
            if isinstance(parsed, SessionRef):
                raise ValueError("offer requires a task ref, not a session ref")
        if "delivery_summary" in arguments:
            _check_optional_str(
                arguments["delivery_summary"], "delivery_summary", 500, allow_null=True
            )
        if "delivery_ref" in arguments:
            _check_optional_str(arguments["delivery_ref"], "delivery_ref", 255, allow_null=True)
    elif action == "reopen":
        if "ref" not in arguments or not isinstance(arguments["ref"], str):
            raise ValueError("reopen requires ref")
        native_uid_from_ref(arguments["ref"])
    return action


def validate_attention_arguments(arguments: Mapping[str, object]) -> str:
    """Validate ``sys_attention`` arguments before tier classification and dispatch."""
    action = arguments.get("action")
    allowed: dict[str, set[str]] = {
        "star": {"ref", "star", "reason"},
        "watch": {"ref", "watch", "watch_reason"},
        "expect": {"ref", "expected_by"},
        "snooze": {"ref", "snooze_until", "snooze_on_activity"},
        "pin": {"ref", "pinned_note"},
        "check": {"ref", "op", "text", "line", "evidence"},
        "list": {"ref", "filter", "project", "cursor", "limit"},
        "settings_get": {"project", "ref"},
        "settings_update": {"scope", "project", "settings", "reason"},
        "coordinator_get": {"project"},
        "coordinator_claim": {"project"},
        "coordinator_release": {"project"},
    }
    if not isinstance(action, str) or action not in allowed:
        raise ValueError(
            "action must be star, watch, expect, snooze, pin, check, list, "
            "settings_get, settings_update, coordinator_get, coordinator_claim or "
            "coordinator_release"
        )
    unexpected = set(arguments) - {"action"} - allowed[action]
    if unexpected:
        raise ValueError(f"Unexpected arguments for {action}: {', '.join(sorted(unexpected))}")

    if "ref" in arguments:
        _check_ref(arguments["ref"])

    if action == "star":
        if not {"ref", "star", "reason"} <= arguments.keys():
            raise ValueError("star requires ref, star and reason")
        star = arguments["star"]
        if type(star) is not int or star not in (-1, 0, 1):
            raise ValueError("star must be -1, 0 or 1")
        _require_nonblank_str(arguments["reason"], "reason", 500)
    elif action == "watch":
        if not {"ref", "watch"} <= arguments.keys():
            raise ValueError("watch requires ref and watch")
        if type(arguments["watch"]) is not bool:
            raise ValueError("watch must be a boolean")
        if "watch_reason" in arguments and arguments["watch_reason"] not in _WATCH_REASONS:
            raise ValueError("watch_reason must be created, dispatched, replied or manual")
    elif action == "expect":
        if not {"ref", "expected_by"} <= arguments.keys():
            raise ValueError("expect requires ref and expected_by")
        _check_epoch(arguments["expected_by"], "expected_by")
    elif action == "snooze":
        if "ref" not in arguments:
            raise ValueError("snooze requires ref")
        if not ({"snooze_until", "snooze_on_activity"} & arguments.keys()):
            raise ValueError("snooze requires snooze_until or snooze_on_activity")
        if "snooze_until" in arguments:
            _check_epoch(arguments["snooze_until"], "snooze_until")
        if "snooze_on_activity" in arguments and type(arguments["snooze_on_activity"]) is not bool:
            raise ValueError("snooze_on_activity must be a boolean")
    elif action == "pin":
        if not {"ref", "pinned_note"} <= arguments.keys():
            raise ValueError("pin requires ref and pinned_note")
        _check_optional_str(arguments["pinned_note"], "pinned_note", 2000, allow_null=True)
    elif action == "check":
        if not {"ref", "op"} <= arguments.keys():
            raise ValueError("check requires ref and op")
        op = arguments["op"]
        if not isinstance(op, str) or op not in _CHECK_OPS:
            raise ValueError("op must be add, tick, untick or remove")
        if op == "add":
            if "text" not in arguments:
                raise ValueError("check add requires text")
            if {"line", "evidence"} & arguments.keys():
                raise ValueError("check add does not accept line or evidence")
            _require_nonblank_str(arguments["text"], "text", 300)
        elif op == "tick":
            if "line" not in arguments:
                raise ValueError("check tick requires line")
            if "text" in arguments:
                raise ValueError("check tick does not accept text")
            _require_nonblank_str(arguments["line"], "line", 128)
            if "evidence" in arguments:
                _check_optional_str(arguments["evidence"], "evidence", 500, allow_null=True)
        else:
            if "line" not in arguments:
                raise ValueError(f"check {op} requires line")
            if {"text", "evidence"} & arguments.keys():
                raise ValueError(f"check {op} does not accept text or evidence")
            _require_nonblank_str(arguments["line"], "line", 128)
    elif action == "list":
        if "ref" in arguments and ({"filter", "project", "cursor", "limit"} & arguments.keys()):
            raise ValueError(
                "list with ref cannot be combined with filter, project, cursor or limit"
            )
        if "filter" in arguments and arguments["filter"] not in _ATTENTION_FILTERS:
            raise ValueError(f"filter must be one of: {', '.join(sorted(_ATTENTION_FILTERS))}")
        if "project" in arguments:
            _require_nonblank_str(arguments["project"], "project", 64)
        if "cursor" in arguments:
            _require_nonblank_str(arguments["cursor"], "cursor", 320)
        if "limit" in arguments:
            limit = arguments["limit"]
            if type(limit) is not int or not 1 <= limit <= 1000:
                raise ValueError("limit must be an integer between 1 and 1000")
    elif action == "settings_get":
        if "project" in arguments:
            _require_nonblank_str(arguments["project"], "project", 64)
    elif action == "settings_update":
        if not {"scope", "settings", "reason"} <= arguments.keys():
            raise ValueError("settings_update requires scope, settings and reason")
        scope = arguments["scope"]
        if scope not in _SETTINGS_SCOPES:
            raise ValueError("scope must be personal or project")
        settings = arguments["settings"]
        if (
            not isinstance(settings, dict)
            or not settings
            or any(not isinstance(k, str) for k in settings)
        ):
            raise ValueError("settings must be a non-empty object")
        _require_nonblank_str(arguments["reason"], "reason", 500)
        if scope == "project":
            if "project" not in arguments:
                raise ValueError("project settings_update requires project")
            _require_nonblank_str(arguments["project"], "project", 64)
            if "coordinator_session_id" in settings:
                raise ValueError("Use coordinator_claim or coordinator_release for coordinator")
        elif "project" in arguments:
            raise ValueError("personal settings_update does not accept project")
    elif action in ("coordinator_get", "coordinator_claim", "coordinator_release"):
        if "project" not in arguments:
            raise ValueError(f"{action} requires project")
        _require_nonblank_str(arguments["project"], "project", 64)
    return action


class SysTaskTool(Tool):
    """Runner-dispatched native task and board-query tool."""

    @classmethod
    def name(cls) -> str:
        return "sys_task"

    @classmethod
    def description(cls) -> str:
        return (
            "Create, get, list, update, comment, close, offer acceptance, or reopen task-board "
            "items. list reads native and external items; write actions target native tasks and "
            "acceptance offers."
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
                        "action": {
                            "type": "string",
                            "enum": [
                                "create",
                                "get",
                                "list",
                                "update",
                                "comment",
                                "close",
                                "offer",
                                "reopen",
                            ],
                        },
                        "ref": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 320,
                            "description": (
                                "Task reference: 'native/<uid>' (or bare '<uid>') for native "
                                "tasks on get/update/comment/close/reopen, or '<source_id>/<uid>' "
                                "for read-only external items on get."
                            ),
                        },
                        "title": {"type": "string", "minLength": 1, "maxLength": 500},
                        "description": {"type": ["string", "null"], "maxLength": 20000},
                        "progress": {"type": "string", "enum": ["needs-action", "in-process"]},
                        "keywords": {
                            "type": ["object", "null"],
                            "additionalProperties": {"type": "boolean"},
                        },
                        "relatedTo": {"type": ["object", "null"]},
                        "links": {"type": ["object", "null"]},
                        "project": {"type": ["string", "null"], "maxLength": 64},
                        "key": {
                            "type": ["string", "null"],
                            "maxLength": 64,
                            "description": (
                                "Optional short key shown as the task's badge. Any format, "
                                "at most 20 display columns (and at most 64 characters): "
                                "CJK, full-width, and emoji characters count 2, others 1 "
                                "(about 10 CJK characters or 20 ASCII). If the user has no "
                                "key in mind, ask them to pick one within this limit, or "
                                "leave it empty."
                            ),
                        },
                        "series": {
                            "type": ["string", "null"],
                            "maxLength": 64,
                            "description": (
                                "Optional series name inside the project (or null on update to "
                                "clear). Any format, at most 20 display columns (and at most "
                                "64 characters): CJK, full-width, and emoji characters count 2, "
                                "others 1 (about 10 CJK characters or 20 ASCII)."
                            ),
                        },
                        "group": {
                            "type": ["object", "null"],
                            "description": (
                                "Optional group/series object {id, name}. group.name follows the "
                                "same 20 display-column limit."
                            ),
                        },
                        "owner": {"type": ["string", "null"], "maxLength": 136},
                        "expected_sequence": {"type": "integer", "minimum": 0},
                        "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                        "disposition": {
                            "type": "string",
                            "enum": ["done", "cancelled", "duplicate"],
                        },
                        "reason": {"type": "string", "maxLength": 2000},
                        "ask_id": {"type": ["string", "null"], "minLength": 1, "maxLength": 128},
                        "offer_acceptance": {"type": "boolean"},
                        "delivery_summary": {"type": ["string", "null"], "maxLength": 500},
                        "delivery_ref": {"type": ["string", "null"], "maxLength": 255},
                        "source": {"type": "string", "maxLength": 64},
                        "state": {"type": "string", "enum": ["open", "closed", "all"]},
                        "label": {"type": "string", "minLength": 1, "maxLength": 128},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }


class SysAttentionTool(Tool):
    """Runner-dispatched task/session attention, checklist, settings, and coordinator tool."""

    @classmethod
    def name(cls) -> str:
        return "sys_attention"

    @classmethod
    def description(cls) -> str:
        return (
            "Manage task/session attention (star, watch, expect, snooze, pin, check), "
            "list items, read/update settings, or get/claim/release project coordinator. "
            "star and settings_update require reason; settings_update and coordinator_claim/"
            "release are root-session only."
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
                        "action": {
                            "type": "string",
                            "enum": [
                                "star",
                                "watch",
                                "expect",
                                "snooze",
                                "pin",
                                "check",
                                "list",
                                "settings_get",
                                "settings_update",
                                "coordinator_get",
                                "coordinator_claim",
                                "coordinator_release",
                            ],
                        },
                        "ref": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 320,
                            "description": (
                                "Task or session reference: 'native/<uid>', '<source_id>/<uid>', "
                                "bare '<uid>', or 'session:<id>'."
                            ),
                        },
                        "star": {"type": "integer", "enum": [-1, 0, 1]},
                        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
                        "watch": {"type": "boolean"},
                        "watch_reason": {
                            "type": "string",
                            "enum": ["created", "dispatched", "replied", "manual"],
                        },
                        "expected_by": {"type": ["number", "null"]},
                        "snooze_until": {"type": ["number", "null"]},
                        "snooze_on_activity": {"type": "boolean"},
                        "pinned_note": {"type": ["string", "null"], "maxLength": 2000},
                        "op": {"type": "string", "enum": ["add", "tick", "untick", "remove"]},
                        "text": {"type": "string", "minLength": 1, "maxLength": 300},
                        "line": {"type": "string", "minLength": 1, "maxLength": 128},
                        "evidence": {"type": ["string", "null"], "maxLength": 500},
                        "filter": {
                            "type": "string",
                            "enum": [
                                "starred",
                                "watched",
                                "stalled",
                                "overdue",
                                "waiting_on_me",
                                "closed_unticked",
                                "stuck",
                            ],
                        },
                        "project": {"type": "string", "minLength": 1, "maxLength": 64},
                        "cursor": {"type": "string", "minLength": 1, "maxLength": 320},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "scope": {"type": "string", "enum": ["personal", "project"]},
                        "settings": {"type": "object"},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
