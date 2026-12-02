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


def _layer_record_schema(*, allow_interval: bool) -> dict[str, Any]:
    props: dict[str, Any] = {
        "main": {
            "type": ["boolean", "null"],
            "description": "Keep main sessions warm (null removes the override at this level).",
        },
        "child": {
            "type": ["boolean", "null"],
            "description": "Keep child sessions warm (null removes the override at this level).",
        },
        "maxSeconds": {
            "type": ["integer", "null"],
            "description": (
                "Maximum keep-warm run length in seconds (null removes the override)."
            ),
        },
        "coldAfterSeconds": {
            "type": ["integer", "null"],
            "description": (
                "Idle seconds before a session reads cold; 0 means never cold, "
                "null sets the per-family platform rule at this level."
            ),
        },
    }
    if allow_interval:
        props["intervalSeconds"] = {
            "type": ["integer", "null"],
            "description": (
                "Keep-warm ping interval in seconds within the harness family bounds "
                "(null removes the override at this level)."
            ),
        }
    return {
        "type": ["object", "null"],
        "properties": props,
        "additionalProperties": False,
    }


class SysKeepWarmReadTool(_KeepWarmTool):
    tool_name = "sys_keep_warm_read"
    tool_description = (
        "Read your resolved keep-warm preferences (layers: corner, hosts, agents, cells, "
        "hostWins; legacy default/agents/cells rows; hostOfflineArchiveSeconds), the stored "
        "keep_warm document, revision, and validation bounds."
    )


class SysKeepWarmUpdateTool(_KeepWarmTool):
    tool_name = "sys_keep_warm_update"
    tool_description = (
        "Apply a partial update to your keep-warm preferences (layers and/or "
        "hostOfflineArchiveSeconds) after reading them with sys_keep_warm_read. "
        "Untouched hosts, agent rows, cells, and fields are preserved. Pass null or {} for a "
        "level record to clear its overrides; pass expected_revision to guard against concurrent "
        "edits (stale writes return 409). Requires user approval by default. Returns the saved "
        "keep-warm document alongside the previous values."
    )
    properties = {
        "layers": {
            "type": "object",
            "additionalProperties": False,
            "description": "Partial layered keep-warm update merged into existing layers.",
            "properties": {
                "corner": _layer_record_schema(allow_interval=False),
                "hosts": {
                    "type": "object",
                    "additionalProperties": _layer_record_schema(allow_interval=False),
                    "description": "Host id to per-host column overrides (null clears the host).",
                },
                "agents": {
                    "type": "object",
                    "additionalProperties": _layer_record_schema(allow_interval=True),
                    "description": (
                        "Agent row key (template id, agent id, or harness:<name>) to overrides "
                        "(null clears the row)."
                    ),
                },
                "cells": {
                    "type": "object",
                    "additionalProperties": {
                        "type": ["object", "null"],
                        "additionalProperties": _layer_record_schema(allow_interval=True),
                    },
                    "description": ("Host id to row-key overrides (null clears a cell or host)."),
                },
                "hostWins": {
                    "type": "object",
                    "additionalProperties": {"type": "boolean"},
                    "description": (
                        "Host id to boolean: true marks the host column over agent rows; "
                        "false clears the mark."
                    ),
                },
            },
        },
        "hostOfflineArchiveSeconds": {
            "type": "integer",
            "description": (
                "Seconds an offline host waits before auto-archiving children; 0 disables it."
            ),
        },
        "expected_revision": {
            "type": "string",
            "description": (
                "Optional revision from sys_keep_warm_read; returns 409 if preferences changed."
            ),
        },
    }
    required = []
