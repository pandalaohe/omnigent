"""Schema and argument validation for the attention schedule hub tool (``sys_schedule``)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.tools.base import Tool


def validate_schedule_arguments(arguments: Mapping[str, object]) -> str:
    """Validate ``sys_schedule`` arguments before permission classification or dispatch."""
    action = arguments.get("action")
    allowed_fields = {
        "list": {"target"},
        "add": {"target", "text", "when", "ref"},
        "update": {"id", "target", "text", "when", "ref", "active"},
        "cancel": {"id"},
        "suggest": {"target"},
        "merge": {"ids"},
    }
    if not isinstance(action, str) or action not in allowed_fields:
        raise ValueError("action must be list, add, update, cancel, suggest or merge")
    extra = set(arguments) - {"action"} - allowed_fields[action]
    if extra:
        raise ValueError(f"Unexpected arguments for {action}: {', '.join(sorted(extra))}")

    if "target" in arguments:
        target = arguments["target"]
        if not isinstance(target, str) or not target or len(target) > 160:
            raise ValueError("target must be 'user' or 'session:<id>'")
        if target != "user" and not (
            target.startswith("session:") and len(target.removeprefix("session:")) > 0
        ):
            raise ValueError("target must be 'user' or 'session:<id>'")

    if "id" in arguments:
        rid = arguments["id"]
        if not isinstance(rid, str) or not rid.strip() or len(rid) > 64:
            raise ValueError("id must be a non-empty string within 64 characters")

    if "text" in arguments:
        text = arguments["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise ValueError("text must be a non-empty string within 1000 characters")

    if "ref" in arguments and arguments["ref"] is not None:
        ref = arguments["ref"]
        if not isinstance(ref, str) or not ref or len(ref) > 320:
            raise ValueError("ref must be a string within 320 characters")

    if "when" in arguments:
        when = arguments["when"]
        if not isinstance(when, Mapping) or not when:
            raise ValueError("when must be a non-empty schedule object")

    if "active" in arguments and type(arguments["active"]) is not bool:
        raise ValueError("active must be a boolean")

    if "ids" in arguments:
        raw_ids = arguments["ids"]
        if (
            not isinstance(raw_ids, list)
            or not 1 <= len(raw_ids) <= 50
            or any(
                not isinstance(entry, str) or not entry.strip() or len(entry) > 64
                for entry in raw_ids
            )
        ):
            raise ValueError("ids must be a list of 1–50 non-empty string ids")

    if action == "add" and not {"text", "when"} <= arguments.keys():
        raise ValueError("add requires text and when")
    if action == "update":
        if "id" not in arguments:
            raise ValueError("update requires id")
        if not (set(arguments) & {"target", "text", "when", "ref", "active"}):
            raise ValueError("update requires at least one field to change")
    if action == "cancel" and "id" not in arguments:
        raise ValueError("cancel requires id")
    if action == "merge" and "ids" not in arguments:
        raise ValueError("merge requires ids")

    return action


class SysScheduleTool(Tool):
    """Runner-dispatched schedule hub controls (reminders and unified schedule view)."""

    @classmethod
    def name(cls) -> str:
        return "sys_schedule"

    @classmethod
    def description(cls) -> str:
        return (
            "List, add, update, cancel, suggest, or merge attention schedule reminders. "
            "Wakes batch into 30-minute windows under per-session caps. Show merge_suggestions "
            "to the user before calling merge. Runner-memory flows are not listed."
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
                            "enum": ["list", "add", "update", "cancel", "suggest", "merge"],
                        },
                        "target": {
                            "type": "string",
                            "maxLength": 160,
                            "description": "'user' or 'session:<id>' (add defaults to session).",
                        },
                        "id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                            "description": "Reminder id (required for update and cancel).",
                        },
                        "text": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1000,
                            "description": "Reminder message text.",
                        },
                        "ref": {
                            "type": "string",
                            "maxLength": 320,
                            "description": "Optional item or session reference.",
                        },
                        "when": {
                            "type": "object",
                            "description": (
                                "Schedule: {at}, {every_minutes>=30}, {rrule, timezone?}, "
                                "{condition}, or {condition, every_minutes>=30}."
                            ),
                        },
                        "active": {
                            "type": "boolean",
                            "description": "Enable or pause a reminder on update.",
                        },
                        "ids": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 64},
                            "minItems": 1,
                            "maxItems": 50,
                            "description": "User-confirmed scheduled task ids for merge.",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
