"""Built-in tools for bounded multi-session discussion turns (S1)."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool, ToolContext


class SysDiscussionContributeTool(Tool):
    """Submit a bounded contribution for the current discussion wake."""

    @classmethod
    def name(cls) -> str:
        return "sys_discussion_contribute"

    @classmethod
    def description(cls) -> str:
        return (
            "Submit this seat's structured contribution for the active discussion round. "
            "Must carry the active turn_token and optional evidence references (item_id + kind)."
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
                        "discussion_id": {"type": "string"},
                        "turn_token": {"type": "string"},
                        "stance": {
                            "type": "string",
                            "enum": ["propose", "agree", "object", "clarify", "interject_reply"],
                        },
                        "text": {"type": "string"},
                        "cites": {"type": "array", "items": {"type": "string"}},
                        "ops": {"type": "array", "items": {"type": "object"}},
                        "evidence": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_id": {"type": "string"},
                                    "kind": {
                                        "type": "string",
                                        "enum": ["search", "file", "check", "other"],
                                    },
                                },
                                "required": ["item_id", "kind"],
                            },
                        },
                    },
                    "required": ["discussion_id", "turn_token", "stance", "text"],
                    "additionalProperties": False,
                },
            },
        }

    async def execute(self, arguments: dict[str, Any], context: ToolContext) -> str:
        del arguments, context
        raise RuntimeError(
            "sys_discussion_contribute is dispatched by the runner with bound turn capability"
        )


class SysDiscussionModerateTool(Tool):
    """Submit a moderator synthesis or closing summary for the current discussion wake."""

    @classmethod
    def name(cls) -> str:
        return "sys_discussion_moderate"

    @classmethod
    def description(cls) -> str:
        return (
            "Submit moderator synthesis (phase='synthesis') or closing summary "
            "(phase='closing') with structured record ops and next-round owes."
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
                        "discussion_id": {"type": "string"},
                        "turn_token": {"type": "string"},
                        "phase": {"type": "string", "enum": ["synthesis", "closing"]},
                        "ops": {"type": "array", "items": {"type": "object"}},
                        "owes": {"type": "object"},
                        "closing_summary": {"type": "object"},
                    },
                    "required": ["discussion_id", "turn_token", "phase"],
                    "additionalProperties": False,
                },
            },
        }

    async def execute(self, arguments: dict[str, Any], context: ToolContext) -> str:
        del arguments, context
        raise RuntimeError(
            "sys_discussion_moderate is dispatched by the runner with bound turn capability"
        )
