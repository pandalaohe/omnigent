"""Schema and argument validation for the attention digest tool (``sys_digest``)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from omnigent.server.task_board.settings import DigestSettings
from omnigent.tools.base import Tool

DIGEST_READ_ACTIONS = frozenset({"list", "preview"})


def validate_digest_arguments(arguments: Mapping[str, object]) -> str:
    """Validate ``sys_digest`` arguments before permission classification and dispatch."""
    action = arguments.get("action")
    allowed_fields = {
        "list": set(),
        "upsert": {"digest"},
        "delete": {"id"},
        "preview": {"id", "digest"},
    }
    if not isinstance(action, str) or action not in allowed_fields:
        raise ValueError("action must be list, upsert, delete or preview")
    extra = set(arguments) - {"action"} - allowed_fields[action]
    if extra:
        raise ValueError(f"Unexpected arguments for {action}: {', '.join(sorted(extra))}")

    if "id" in arguments:
        digest_id = arguments["id"]
        if not isinstance(digest_id, str) or not digest_id.strip() or len(digest_id) > 128:
            raise ValueError("id must be a non-empty string within 128 characters")

    if "digest" in arguments:
        raw_digest = arguments["digest"]
        if not isinstance(raw_digest, Mapping) or not raw_digest:
            raise ValueError("digest must be a non-empty object")
        candidate = dict(raw_digest)
        if action == "preview" and "id" in arguments and "id" not in candidate:
            candidate["id"] = arguments["id"]
        try:
            DigestSettings.model_validate(candidate)
        except ValidationError as exc:
            raise ValueError(f"Invalid digest: {exc}") from None

    if action == "upsert" and "digest" not in arguments:
        raise ValueError("upsert requires digest")
    if action == "delete" and "id" not in arguments:
        raise ValueError("delete requires id")
    if action == "preview" and not ({"id", "digest"} & arguments.keys()):
        raise ValueError("preview requires id or digest")

    return action


class SysDigestTool(Tool):
    """Runner-dispatched controls for attention digest settings and previews."""

    @classmethod
    def name(cls) -> str:
        return "sys_digest"

    @classmethod
    def description(cls) -> str:
        return (
            "List, upsert, delete, or preview attention digests stored in personal "
            "attention settings. upsert and delete are root-session only."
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
                            "enum": ["list", "upsert", "delete", "preview"],
                        },
                        "id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                            "description": "Digest id (required for delete; optional preview).",
                        },
                        "digest": {
                            "type": "object",
                            "description": (
                                "Digest definition for upsert or draft preview: id, name, "
                                "schedule {rrule, timezone?}, include, target "
                                "(user|coordinator:<project>|session:<id>), optional scope, "
                                "session_kind, unseen_only, skip_empty, max_items, paused."
                            ),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
