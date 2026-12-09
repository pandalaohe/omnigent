"""Schema and argument validation for the attention schedule hub tool (``sys_schedule``)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omnigent.tools.base import Tool

_REMINDER_ACTIONS = frozenset(
    {"review_close", "continue_next", "answer_question", "check_checklist", "custom"}
)
_REMINDER_CHANNELS = frozenset({"session_queue", "inbox", "daily_digest"})
_RECEIPT_STATUSES = frozenset({"seen", "done", "snoozed"})


def validate_schedule_arguments(arguments: Mapping[str, object]) -> str:
    """Validate ``sys_schedule`` arguments before permission classification or dispatch."""
    action = arguments.get("action")
    allowed_fields = {
        "list": {"target"},
        "add": {
            "target",
            "text",
            "when",
            "ref",
            "reminder_action",
            "channel",
            "confirm_after_minutes",
        },
        "update": {
            "id",
            "target",
            "text",
            "when",
            "ref",
            "active",
            "reminder_action",
            "channel",
            "confirm_after_minutes",
        },
        "cancel": {"id"},
        "suggest": {"target"},
        "merge": {"ids"},
        "receipt": {"delivery_id", "reminder_id", "status", "note", "snooze_minutes"},
    }
    if not isinstance(action, str) or action not in allowed_fields:
        raise ValueError("action must be list, add, update, cancel, suggest, merge or receipt")
    extra = set(arguments) - {"action"} - allowed_fields[action]
    if extra:
        raise ValueError(f"Unexpected arguments for {action}: {', '.join(sorted(extra))}")

    if "target" in arguments:
        target = arguments["target"]
        if not isinstance(target, str) or not target or len(target) > 160:
            raise ValueError(
                "target must be 'user', 'session:<id>', or 'coordinator:<project_id>'"
            )
        if target != "user" and not (
            (target.startswith("session:") and len(target.removeprefix("session:")) > 0)
            or (target.startswith("coordinator:") and len(target.removeprefix("coordinator:")) > 0)
        ):
            raise ValueError(
                "target must be 'user', 'session:<id>', or 'coordinator:<project_id>'"
            )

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

    if "reminder_action" in arguments:
        rem_action = arguments["reminder_action"]
        if not isinstance(rem_action, str) or rem_action not in _REMINDER_ACTIONS:
            raise ValueError("reminder_action must be a valid reminder action kind")

    if "channel" in arguments:
        channel = arguments["channel"]
        if not isinstance(channel, str) or channel not in _REMINDER_CHANNELS:
            raise ValueError("channel must be session_queue, inbox, or daily_digest")

    if "confirm_after_minutes" in arguments and arguments["confirm_after_minutes"] is not None:
        mins = arguments["confirm_after_minutes"]
        if type(mins) is not int or not 15 <= mins <= 10_080:
            raise ValueError("confirm_after_minutes must be an integer between 15 and 10080")

    if "delivery_id" in arguments:
        did = arguments["delivery_id"]
        if not isinstance(did, str) or not did.strip() or len(did) > 64:
            raise ValueError("delivery_id must be a non-empty string within 64 characters")

    if "reminder_id" in arguments:
        rid = arguments["reminder_id"]
        if not isinstance(rid, str) or not rid.strip() or len(rid) > 64:
            raise ValueError("reminder_id must be a non-empty string within 64 characters")

    if "status" in arguments:
        status = arguments["status"]
        if not isinstance(status, str) or status not in _RECEIPT_STATUSES:
            raise ValueError("status must be seen, done, or snoozed")

    if "note" in arguments and arguments["note"] is not None:
        note = arguments["note"]
        if not isinstance(note, str) or len(note) > 500:
            raise ValueError("note must be a string within 500 characters")

    if "snooze_minutes" in arguments:
        snooze = arguments["snooze_minutes"]
        if type(snooze) is not int or not 15 <= snooze <= 10_080:
            raise ValueError("snooze_minutes must be an integer between 15 and 10080")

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
        if not (
            set(arguments)
            & {
                "target",
                "text",
                "when",
                "ref",
                "active",
                "reminder_action",
                "channel",
                "confirm_after_minutes",
            }
        ):
            raise ValueError("update requires at least one field to change")
    if action == "cancel" and "id" not in arguments:
        raise ValueError("cancel requires id")
    if action == "merge" and "ids" not in arguments:
        raise ValueError("merge requires ids")
    if action == "receipt":
        if "status" not in arguments:
            raise ValueError("receipt requires status")
        if "delivery_id" not in arguments and "reminder_id" not in arguments:
            raise ValueError("receipt requires delivery_id or reminder_id")

    return action


class SysScheduleTool(Tool):
    """Runner-dispatched schedule hub controls (reminders and unified schedule view)."""

    @classmethod
    def name(cls) -> str:
        return "sys_schedule"

    @classmethod
    def description(cls) -> str:
        return (
            "List, add, update, cancel, suggest, merge, or acknowledge (receipt) attention "
            "schedule reminders. Wakes batch into 30-minute windows under per-session caps. "
            "Show merge_suggestions to the user before calling merge. Runner-memory flows "
            "are not listed."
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
                                "list",
                                "add",
                                "update",
                                "cancel",
                                "suggest",
                                "merge",
                                "receipt",
                            ],
                        },
                        "target": {
                            "type": "string",
                            "maxLength": 160,
                            "description": (
                                "'user', 'session:<id>', or 'coordinator:<project_id>' "
                                "(add defaults to session)."
                            ),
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
                        "reminder_action": {
                            "type": "string",
                            "enum": [
                                "review_close",
                                "continue_next",
                                "answer_question",
                                "check_checklist",
                                "custom",
                            ],
                            "description": "What the recipient should do when the reminder fires.",
                        },
                        "channel": {
                            "type": "string",
                            "enum": ["session_queue", "inbox", "daily_digest"],
                            "description": "How to deliver the reminder.",
                        },
                        "confirm_after_minutes": {
                            "type": ["integer", "null"],
                            "minimum": 15,
                            "maximum": 10080,
                            "description": (
                                "Optional confirmation deadline in minutes; unconfirmed "
                                "deliveries escalate to Waiting on me."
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
                        "delivery_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                            "description": "Delivery id to acknowledge (for action=receipt).",
                        },
                        "reminder_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                            "description": "Reminder id to acknowledge (for action=receipt).",
                        },
                        "status": {
                            "type": "string",
                            "enum": ["seen", "done", "snoozed"],
                            "description": "Receipt status returned to the sender.",
                        },
                        "note": {
                            "type": "string",
                            "maxLength": 500,
                            "description": "Optional short note included with the receipt.",
                        },
                        "snooze_minutes": {
                            "type": "integer",
                            "minimum": 15,
                            "maximum": 10080,
                            "description": (
                                "Minutes to snooze when status is snoozed (default 60)."
                            ),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
