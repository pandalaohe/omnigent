"""Tests for the bounded eager tool catalog."""

from __future__ import annotations

import json

from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.spec.types import AgentSpec, SkillSpec
from omnigent.tools import ToolManager
from omnigent.tools.exposure import CORE_MAX_BYTES, CORE_TOOLS, split_catalog


def test_agy_mother_core_catalog_fits_byte_ceiling() -> None:
    """The realistic ag-acp mother core stays within its eager wire budget."""
    skills = [
        SkillSpec(
            name=f"example-skill-{index:02d}",
            description=f"Skill {index:02d}",
            content="body",
        )
        for index in range(48)
    ]
    manager = ToolManager(
        AgentSpec(spec_version=1, spawn=True, timers=True, os_env=OSEnvSpec()),
        peer_messaging_enabled=True,
        os_env_schema_only=True,
        skill_registry=skills,
        terminal_access_requests_enabled=True,
    )
    try:
        tools = [schema["function"] for schema in manager.get_tool_schemas()]
    finally:
        manager.shutdown()

    core, deferred = split_catalog(tools, CORE_TOOLS)

    assert {tool["name"] for tool in core} == CORE_TOOLS
    assert "load_skill" in {tool["name"] for tool in deferred}
    payload = {"tools": [_mcp_tool_schema_from_spec(tool) for tool in core]}
    wire_bytes = len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    assert wire_bytes <= CORE_MAX_BYTES
