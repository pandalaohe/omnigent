"""Schema-only tools for one project's future-session defaults."""

from typing import Any

from omnigent.server.standing_approval import (
    STANDING_APPROVAL_ITEM_MAX_CHARS,
    STANDING_APPROVAL_MAX_EXCEPTIONS,
    STANDING_APPROVAL_MAX_KINDS,
)
from omnigent.tools.base import Tool


class SysCallingDefaultsReadTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_calling_defaults_read"

    @classmethod
    def description(cls) -> str:
        return "Read your account-level calling defaults, revision and cached host model choices."

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            },
        }


class SysCallingDefaultsUpdateTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_calling_defaults_update"

    @classmethod
    def description(cls) -> str:
        return (
            "Edit your account-level calling defaults for future sessions. Read first with "
            "sys_calling_defaults_read, use its revision and a canonical host/harness pair, "
            "and set or clear named fields (null clears). '*' means all hosts or all harnesses. "
            "The all-harnesses column supports permission concepts and per-host host_wins. "
            "Choose model IDs from the cached catalog. Requires user approval by default."
        )

    def get_schema(self) -> dict[str, Any]:
        fields = {
            key: {"type": ["string", "null"]} for key in ("model", "effort", "speed", "permission")
        }
        fields["host_wins"] = {"type": ["boolean", "null"]}
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expected_revision": {"type": "string"},
                        "host_id": {"type": "string"},
                        "harness": {"type": "string"},
                        "fields": {
                            "type": "object",
                            "properties": fields,
                            "additionalProperties": False,
                        },
                    },
                    "required": ["expected_revision", "host_id", "harness", "fields"],
                    "additionalProperties": False,
                },
            },
        }


_MODEL_OVERRIDE_TARGET_SCHEMA = {
    "type": "object",
    "properties": {
        "project_id": {"type": "string"},
        "host_id": {"type": ["string", "null"]},
        "harness": {"type": ["string", "null"]},
    },
    "required": ["project_id"],
    "additionalProperties": False,
}
_MODEL_OVERRIDE_TARGETS_SCHEMA = {
    "type": "array",
    "items": _MODEL_OVERRIDE_TARGET_SCHEMA,
    "minItems": 1,
    "maxItems": 200,
}


class SysModelOverridesReadTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_model_overrides_read"

    @classmethod
    def description(cls) -> str:
        return (
            "List saved account and project model defaults, their catalog status, and the "
            "model inherited after removing a project override. Follow next_after for more "
            "projects. To preview an exact selected set together, pass targets instead; "
            "the result includes per-project revisions and confirmation text for clearing them."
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
                        "after": {"type": "string"},
                        "targets": _MODEL_OVERRIDE_TARGETS_SCHEMA,
                    },
                    "additionalProperties": False,
                },
            },
        }


class SysModelOverridesClearTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_model_overrides_clear"

    @classmethod
    def description(cls) -> str:
        return (
            "Clear selected project model overrides so future sessions inherit their default. "
            "First call sys_model_overrides_read with the exact selected targets, show the "
            "inherited models to the user, and pass the returned revisions and confirmation. "
            "Model leaves alone "
            "are removed; incompatible or unverified inherited settings block that project. "
            "Requires user approval by default."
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
                        "targets": _MODEL_OVERRIDE_TARGETS_SCHEMA,
                        "expected_revisions": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                        "confirmation": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "required": ["targets", "expected_revisions", "confirmation"],
                    "additionalProperties": False,
                },
            },
        }


class SysProjectSettingsReadTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_project_settings_read"

    @classmethod
    def description(cls) -> str:
        return (
            "Read one project's saved and effective session defaults, their sources, revision, "
            "available host/harness/model/mode choices, and catalog freshness. Use this before "
            "setting up project defaults. Reads do not run entry templates or setup hooks. "
            "Calling defaults apply to future sessions. The config also includes saved project "
            "orchestration (child cap and standing-approval removals and exceptions) and "
            "per-host blocked_agents."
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
                        "project_id": {"type": "string"},
                        "host_id": {"type": "string"},
                        "harness": {"type": "string"},
                    },
                    "required": ["project_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysProjectSettingsUpdateTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_project_settings_update"

    @classmethod
    def description(cls) -> str:
        return (
            "Set one project's future-session defaults after sys_project_settings_read. Pass its "
            "revision as expected_revision. Name leaves to change: project host_id, agent_id, "
            "model; or a host's workspace, agent_id and harness model, effort, speed, permission "
            "(host.harnesses accepts each supported canonical harness on that host). "
            "Orchestration leaves: child_cap (positive integer or 'none'), "
            "standing_approval.remove (up to 32 kinds) and standing_approval.exceptions "
            "(up to five exceptions), each a nonblank string of at most 120 characters. "
            "Child caps are read on subsequent child creates. "
            "Null removes only that override. A new entry may initialize its Agent from the "
            "owner's template; an online entry change runs the setup hook after saving. Hook "
            "failure is a persisted-settings warning; unchanged entries do not rerun hooks. "
            "Requires owner or admin access and user approval by default. Calling defaults "
            "leave existing sessions unchanged; they cannot change this call's approval."
        )

    def get_schema(self) -> dict[str, Any]:
        nullable = {"type": ["string", "null"]}
        harness_patch = {
            "type": "object",
            "properties": dict.fromkeys(("model", "effort", "speed", "permission"), nullable),
            "additionalProperties": False,
        }
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "expected_revision": {"type": "string"},
                        "orchestration": {
                            "type": "object",
                            "properties": {
                                "child_cap": {
                                    "anyOf": [
                                        {"type": "integer", "minimum": 1},
                                        {"type": "string", "enum": ["none"]},
                                        {"type": "null"},
                                    ]
                                },
                                "session_choice": {
                                    "anyOf": [
                                        {"type": "string", "enum": ["off"]},
                                        {
                                            "type": "object",
                                            "properties": {
                                                "pin": {
                                                    "type": "string",
                                                    "minLength": 1,
                                                    "maxLength": 32,
                                                }
                                            },
                                            "required": ["pin"],
                                            "additionalProperties": False,
                                        },
                                        {"type": "null"},
                                    ]
                                },
                                "standing_approval": {
                                    "type": "object",
                                    "properties": {
                                        "remove": {
                                            "type": ["array", "null"],
                                            "maxItems": STANDING_APPROVAL_MAX_KINDS,
                                            "items": {
                                                "type": "string",
                                                "minLength": 1,
                                                "maxLength": STANDING_APPROVAL_ITEM_MAX_CHARS,
                                                "pattern": r"\S",
                                            },
                                        },
                                        "exceptions": {
                                            "type": ["array", "null"],
                                            "maxItems": STANDING_APPROVAL_MAX_EXCEPTIONS,
                                            "items": {
                                                "type": "string",
                                                "minLength": 1,
                                                "maxLength": STANDING_APPROVAL_ITEM_MAX_CHARS,
                                                "pattern": r"\S",
                                            },
                                        },
                                    },
                                    "additionalProperties": False,
                                },
                            },
                            "additionalProperties": False,
                        },
                        "project": {
                            "type": "object",
                            "properties": {
                                "host_id": nullable,
                                "agent_id": nullable,
                                "model": nullable,
                            },
                            "additionalProperties": False,
                        },
                        "host": {
                            "type": "object",
                            "properties": {
                                "host_id": {"type": "string"},
                                "workspace": nullable,
                                "agent_id": nullable,
                                "harnesses": {
                                    "type": "object",
                                    "additionalProperties": harness_patch,
                                },
                            },
                            "required": ["host_id"],
                            "additionalProperties": False,
                        },
                    },
                    "required": ["project_id", "expected_revision"],
                    "additionalProperties": False,
                },
            },
        }
