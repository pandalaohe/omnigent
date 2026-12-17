"""Runner-dispatched blind entry of a key into an Omnigent credential field."""

from typing import Any

from omnigent.tools.base import Tool


class RequestSecretTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "request_secret"

    @classmethod
    def description(cls) -> str:
        return (
            "Open a blind card for an Omnigent MCP service API key. The user can paste "
            "a key or select a title from a configured source. Returns only the outcome. "
            "Pass only non-secret configuration. For an existing service pass only its ID. "
            "For a new service also pass its name, HTTPS URL and selected tool names."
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
                        "service_id": {"type": "string"},
                        "title": {"type": "string"},
                        "url": {"type": "string"},
                        "tools": {"type": "array", "items": {"type": "string"}},
                        "timeout_seconds": {
                            "type": "integer",
                            "minimum": 60,
                            "maximum": 3600,
                            "default": 600,
                        },
                    },
                    "required": ["service_id"],
                    "additionalProperties": False,
                },
            },
        }
