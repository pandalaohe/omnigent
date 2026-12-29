"""Schema-only MCP service management tools; the runner proxies the admin REST API."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

_AUTH_ENUM = ["none", "api_key", "oauth", "env"]


class SysMcpServiceListTool(Tool):
    """List server-wide MCP services and optionally available ``OMNIGENT_MCP_*`` env names."""

    @classmethod
    def name(cls) -> str:
        return "sys_mcp_service_list"

    @classmethod
    def description(cls) -> str:
        return (
            "List all server-wide MCP services (both server file seeds and Settings-managed "
            "services), their status, source, tools, and server encryption capabilities. "
            "Never returns secret values. Set include_env_names=true to also list available "
            "OMNIGENT_MCP_* environment variable names. Requires deployment admin access."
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
                        "include_env_names": {
                            "type": "boolean",
                            "description": "Also return available OMNIGENT_MCP_* env var names.",
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysMcpServiceGetTool(Tool):
    """Read one server-wide MCP service definition (never includes secret values)."""

    @classmethod
    def name(cls) -> str:
        return "sys_mcp_service_get"

    @classmethod
    def description(cls) -> str:
        return (
            "Read one server-wide MCP service by service_id, including its URL, auth mode, "
            "whether a secret is saved (never the secret value), tools, and source. "
            "Requires deployment admin access."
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
                        "service_id": {
                            "type": "string",
                            "description": "MCP service ID (e.g. 'docs').",
                        },
                    },
                    "required": ["service_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysMcpServiceTestTool(Tool):
    """Test an MCP service or unsaved draft via ``tools/list``."""

    @classmethod
    def name(cls) -> str:
        return "sys_mcp_service_test"

    @classmethod
    def description(cls) -> str:
        return (
            "Test an MCP service or unsaved draft by running tools/list and returning the "
            "discovered tool names. Pass service_id to reuse a saved service's URL or stored "
            "secret without supplying raw credentials. Agent tools never accept raw secrets: "
            "use auth='env' with token_env, or ask the user to save the secret in "
            "Settings -> MCP first. Requires deployment admin access."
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
                        "include_policy": {
                            "type": "boolean",
                            "description": "Return catalog revision and visible exclusions.",
                        },
                        "url": {"type": "string"},
                        "auth": {
                            "type": "string",
                            "enum": [
                                "none",
                                "api_key",
                                "oauth",
                                "env",
                                "bearer",
                                "github",
                                "databricks",
                            ],
                        },
                        "header": {"type": "string"},
                        "header_format": {"type": "string", "enum": ["bearer", "raw"]},
                        "token_env": {"type": "string"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 300},
                        "allow_http": {"type": "boolean"},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysMcpServiceUpsertTool(Tool):
    """Create, update, or take over a server-wide MCP service live."""

    @classmethod
    def name(cls) -> str:
        return "sys_mcp_service_upsert"

    @classmethod
    def description(cls) -> str:
        return (
            "Create or update a server-wide MCP service live in Settings (applies immediately "
            "without restart), or set takeover_file=true to copy a file-defined service into "
            "Settings. New services without tools default to automatic discovery. For updates "
            "use the revision from get and keep the current tool_mode. To change exclusions or "
            "modes first test with include_policy=true. Fixed to automatic leaves unchecked names "
            "off but enables future tools within each account's grants. Raw secret values "
            "(API keys or OAuth client secrets) are never accepted "
            "by agent tools so secrets stay out of model context and session history: use "
            "token_env or oauth.client_secret_env for server env vars, or ask the user to enter "
            "the secret directly in Settings -> MCP. Clearing a saved secret (clear_secret or "
            "oauth.clear_client_secret) or dynamic OAuth registration requires user approval. "
            "Never returns secret values. Requires admin access."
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
                        "service_id": {
                            "type": "string",
                            "description": "Service ID (a-z, 0-9, -, _; max 40 chars).",
                        },
                        "takeover_file": {
                            "type": "boolean",
                            "description": "Copy an existing file-defined service into Settings.",
                        },
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "url": {"type": "string"},
                        "auth": {"type": "string", "enum": _AUTH_ENUM},
                        "header": {"type": "string"},
                        "header_format": {"type": "string", "enum": ["bearer", "raw"]},
                        "clear_secret": {"type": "boolean"},
                        "token_env": {"type": "string"},
                        "oauth": {
                            "type": "object",
                            "properties": {
                                "authorize_url": {"type": "string"},
                                "token_url": {"type": "string"},
                                "client_id": {"type": "string"},
                                "clear_client_secret": {"type": "boolean"},
                                "client_secret_env": {"type": "string"},
                                "scopes": {"type": "array", "items": {"type": "string"}},
                                "resource": {"type": "string"},
                                "registration_url": {"type": "string"},
                                "dynamic_registration": {"type": "boolean"},
                            },
                            "additionalProperties": False,
                        },
                        "tools": {"type": "array", "items": {"type": "string"}},
                        "tool_mode": {"type": "string", "enum": ["automatic", "fixed"]},
                        "revision": {"type": "string"},
                        "catalog_revision": {"type": "string"},
                        "exclude_tools": {"type": "array", "items": {"type": "string"}},
                        "restore_tools": {"type": "array", "items": {"type": "string"}},
                        "confirm_destination": {"type": "boolean"},
                        "disable_all": {
                            "type": "boolean",
                            "description": "Disable all tools with an empty fixed list.",
                        },
                        "default": {"type": "boolean"},
                        "timeout": {"type": "integer", "minimum": 1, "maximum": 300},
                        "allow_http": {"type": "boolean"},
                        "if_absent": {"type": "boolean"},
                    },
                    "required": ["service_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysMcpServiceDeleteTool(Tool):
    """Delete a Settings-managed server-wide MCP service."""

    @classmethod
    def name(cls) -> str:
        return "sys_mcp_service_delete"

    @classmethod
    def description(cls) -> str:
        return (
            "Remove a Settings-managed MCP service (and its stored admin credentials). "
            "If the server file also defines this ID, the service reverts to the file seed. "
            "Always requires user approval and deployment admin access."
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
                        "service_id": {
                            "type": "string",
                            "description": "ID of the Settings-managed MCP service to remove.",
                        },
                    },
                    "required": ["service_id"],
                    "additionalProperties": False,
                },
            },
        }
