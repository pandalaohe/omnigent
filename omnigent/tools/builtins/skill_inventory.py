"""Read-only Agent access to the native skill inventory."""

from typing import Any

from omnigent.tools.base import Tool


class SysSkillInventoryListTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_skill_inventory_list"

    @classmethod
    def description(cls) -> str:
        return (
            "List native skill installations in the current session's workspace and "
            "owner's host account, including source, readers, version and link status. "
            "Requires an owned, connected host. Reads metadata only."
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
                        "harness": {"type": "string", "description": "Filter by native Agent."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                    },
                    "additionalProperties": False,
                },
            },
        }
