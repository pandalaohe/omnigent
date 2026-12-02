"""Schema-only tools for reading and updating owner keep-warm preferences."""

from typing import Any

from omnigent.tools.base import Tool


class _KeepWarmTool(Tool):
    tool_name = ""
    tool_description = ""
    properties: dict[str, Any] = {}
    required: list[str] = []

    @classmethod
    def name(cls) -> str:
        return cls.tool_name

    @classmethod
    def description(cls) -> str:
        return cls.tool_description

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": self.properties,
                    "required": self.required,
                    "additionalProperties": False,
                },
            },
        }


class SysKeepWarmReadTool(_KeepWarmTool):
    tool_name = "sys_keep_warm_read"
    tool_description = (
        "Read your keep-warm preferences (layers: corner, hosts, agents, cells, hostWins; "
        "legacy rows; hostOfflineArchiveSeconds), stored document, revision, and bounds."
    )


class SysKeepWarmUpdateTool(_KeepWarmTool):
    tool_name = "sys_keep_warm_update"
    tool_description = (
        "Partially update keep-warm preferences (layers and/or hostOfflineArchiveSeconds) "
        "after sys_keep_warm_read. Untouched levels survive; null or {} clears a level. "
        "Optional expected_revision guards stale saves (409). Asks approval by default; "
        "returns the saved document and previous values."
    )
    properties = {
        "layers": {
            "type": "object",
            "additionalProperties": True,
            "description": (
                "Partial layers patch: corner, hosts[host], agents[row], cells[host][row] "
                "(main, child, intervalSeconds, maxSeconds, coldAfterSeconds; null clears a "
                "level or non-coldAfterSeconds field), and hostWins[host] booleans."
            ),
        },
        "hostOfflineArchiveSeconds": {
            "type": "integer",
            "description": "Offline-host auto-archive delay in seconds (0 disables).",
        },
        "expected_revision": {
            "type": "string",
            "description": "Optional revision from sys_keep_warm_read (409 if stale).",
        },
    }
    required = []
