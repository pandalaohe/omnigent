"""Tests for the bounded eager tool catalog."""

from __future__ import annotations

import json

import pytest

from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.spec.types import AgentSpec, SkillSpec
from omnigent.tools import ToolManager
from omnigent.tools.exposure import (
    CORE_MAX_BYTES,
    CORE_TOOLS,
    ToolSchema,
    meta_tool_schemas,
    search_catalog,
    split_catalog,
    unwrap_meta_call,
)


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


def _tool(
    name: str,
    description: str,
    parameters: dict[str, object] | None = None,
) -> ToolSchema:
    return {
        "name": name,
        "description": description,
        "parameters": parameters or {"type": "object", "properties": {}},
    }


def test_meta_tool_schemas_embed_the_live_group_index() -> None:
    deferred = [
        _tool("sys_session_create", "Create a child session"),
        _tool("imagegen__generate_image", "Generate an image"),
    ]

    schemas = meta_tool_schemas(deferred)

    assert [schema["name"] for schema in schemas] == ["search_tools", "call_tool"]
    search_description = schemas[0]["description"]
    assert "sys_session: sys_session_create" in search_description
    assert "imagegen: imagegen__generate_image" in search_description
    empty_pair = meta_tool_schemas([])
    assert [schema["name"] for schema in empty_pair] == ["search_tools", "call_tool"]
    assert "(none)" in empty_pair[0]["description"]


def test_search_catalog_ranks_exact_name_words_parameters_and_group() -> None:
    deferred = [
        _tool("sys_session_get_info", "Read session metadata"),
        _tool(
            "sys_session_create",
            "Create a child session",
            {
                "type": "object",
                "properties": {"branch_name": {"type": "string"}},
            },
        ),
        _tool("sys_session_send", "Send a message to a session"),
        _tool("imagegen__generate_image", "Generate an image"),
    ]

    assert search_catalog(deferred, "sys_session_send")[0]["name"] == "sys_session_send"
    assert search_catalog(deferred, " imagegen__generate_image ")[0]["name"] == (
        "imagegen__generate_image"
    )
    assert search_catalog(deferred, "create child session")[0]["name"] == "sys_session_create"
    assert search_catalog(deferred, "branch_name")[0]["name"] == "sys_session_create"
    assert search_catalog(deferred, "imagegen")[0]["name"] == "imagegen__generate_image"
    assert len(search_catalog(deferred, "session", limit=2)) == 2


def test_search_catalog_validates_limit_before_blank_and_matches_cjk_substrings() -> None:
    deferred = [_tool("sys_host_load", "查询主机负载和调度建议")]

    with pytest.raises(ValueError, match="limit"):
        search_catalog(deferred, "", limit=0)
    assert search_catalog(deferred, "主机负载")[0]["name"] == "sys_host_load"


def test_search_catalog_literal_name_outranks_normalized_name() -> None:
    deferred = [
        _tool("custom_tool", "Normalized spelling"),
        _tool("custom tool", "Literal spelling"),
    ]

    assert search_catalog(deferred, "custom tool")[0]["name"] == "custom tool"


def test_unwrap_meta_call_passes_direct_calls_and_rejects_nested_meta() -> None:
    direct_arguments = {"verbose": True}
    assert unwrap_meta_call("sys_host_load", direct_arguments) == (
        "sys_host_load",
        direct_arguments,
    )
    assert unwrap_meta_call(
        "call_tool",
        {"name": "sys_host_load", "arguments": {"verbose": True}},
    ) == ("sys_host_load", {"verbose": True})

    for nested_name in ("call_tool", "search_tools"):
        with pytest.raises(ValueError, match="meta tool"):
            unwrap_meta_call("call_tool", {"name": nested_name, "arguments": {}})
    with pytest.raises(ValueError, match="name"):
        unwrap_meta_call("call_tool", {"arguments": {}})
    with pytest.raises(ValueError, match="arguments"):
        unwrap_meta_call("call_tool", {"name": "sys_host_load", "arguments": []})
