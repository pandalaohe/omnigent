"""Project settings tools are registered and use authenticated server transport."""

import json

import httpx
import pytest
from jsonschema import validate

from omnigent.harnesses.cursor_native.bridge import build_mcp_config
from omnigent.runner.tool_dispatch import (
    _ALL_LOCAL_TOOLS,
    _NATIVE_RELAY_BUILTIN_TOOLS,
    execute_tool,
)
from omnigent.spec import AgentSpec
from omnigent.tools.manager import ToolManager


def test_registered_and_native_relay(tmp_path):
    names = {
        "sys_project_settings_read",
        "sys_project_settings_update",
        "sys_calling_defaults_read",
        "sys_calling_defaults_update",
        "sys_model_overrides_read",
        "sys_model_overrides_clear",
    }
    schemas = {
        schema["function"]["name"]: schema["function"]
        for schema in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    assert names <= _ALL_LOCAL_TOOLS & _NATIVE_RELAY_BUILTIN_TOOLS
    assert names <= set(build_mcp_config(tmp_path)["mcpServers"]["omnigent"]["autoApprove"])
    validate({"project_id": "project-a"}, schemas["sys_project_settings_read"]["parameters"])
    validate(
        {
            "project_id": "project-a",
            "expected_revision": "revision-a",
            "host": {"host_id": "host-a", "harnesses": {"codex": {"model": None}}},
        },
        schemas["sys_project_settings_update"]["parameters"],
    )


@pytest.mark.asyncio
async def test_update_rejects_identity_and_missing_guard_before_server():
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={"revision": "next"})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        for args in (
            {"project_id": "project-a", "project": {"host_id": "host-a"}},
            {
                "project_id": "project-a",
                "expected_revision": "current",
                "user_id": "admin",
                "project": {"host_id": "host-a"},
            },
        ):
            result = await execute_tool(
                tool_name="sys_project_settings_update",
                arguments=json.dumps(args),
                server_client=client,
            )
            assert "error" in json.loads(result)
        assert requests == []
        result = await execute_tool(
            tool_name="sys_project_settings_update",
            arguments=json.dumps(
                {
                    "project_id": "project-a",
                    "expected_revision": "current",
                    "project": {"host_id": "host-a"},
                }
            ),
            server_client=client,
        )
    assert json.loads(result) == {"revision": "next"}
    assert requests[0].url.path == "/v1/projects/project-a/settings"
    assert "user_id" not in json.loads(requests[0].content)


@pytest.mark.asyncio
async def test_account_and_bulk_clear_tools_forward_only_revisioned_operations():
    requests = []

    def receive(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "saved"})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        account = {
            "host_id": "host-a",
            "harness": "codex",
            "expected_revision": "revision-a",
            "fields": {"model": None},
        }
        clear = {
            "targets": [{"project_id": "project-a"}],
            "expected_revisions": {"project-a": "revision-b"},
            "confirmation": {"project-a": "Old → new"},
        }
        for tool, args in (
            ("sys_calling_defaults_update", account),
            ("sys_model_overrides_clear", clear),
        ):
            rejected = json.loads(
                await execute_tool(
                    tool_name=tool,
                    arguments=json.dumps({**args, "user_id": "other"}),
                    server_client=client,
                )
            )
            assert "error" in rejected
            result = json.loads(
                await execute_tool(
                    tool_name=tool,
                    arguments=json.dumps(args),
                    server_client=client,
                )
            )
            assert result == {"status": "saved"}
    assert [request.url.path for request in requests] == [
        "/v1/me/calling-defaults",
        "/v1/calling-defaults/model-overrides/clear",
    ]


@pytest.mark.asyncio
async def test_session_choice_update_rejects_invalid_and_oversized_before_server():
    seen = []

    def receive(request):
        seen.append(request)
        return httpx.Response(200, json={"revision": "next"})

    filler = "a" * 4096
    oversized = {
        "schemaVersion": 2,
        "workTypes": [{"id": "work", "label": "Work"}],
        "presets": [
            {
                "id": f"p{index}",
                "name": f"Preset {index} {filler}",
                "links": [{"agent": "agent-a"}],
            }
            for index in range(66)
        ],
        "limitRules": [],
    }
    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        for args, fragment in (
            (
                {
                    "settings": {
                        "workTypes": [{"id": "work", "label": "Work", "definition": "x" * 501}]
                    },
                    "expected_revision": "current",
                },
                "500",
            ),
            ({"settings": oversized, "expected_revision": "current"}, "256 KiB"),
            ({"settings": {"schemaVersion": 2, "limitRules": []}}, "expected_revision"),
        ):
            result = await execute_tool(
                tool_name="sys_session_choice_update",
                arguments=json.dumps(args),
                server_client=client,
            )
            payload = json.loads(result)
            assert "error" in payload
            assert fragment in payload["error"]
    assert seen == []


def test_peer_and_session_open_message_caps_match_session_message_max():
    import random

    from pydantic import ValidationError

    from omnigent.server.routes.sessions.routes_open import SessionOpenRequest
    from omnigent.server.routes.sessions.routes_peer import PeerSendRequest
    from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS

    assert PeerSendRequest(sender_session_id="s1", text="x" * SESSION_MESSAGE_MAX_CHARS).text
    assert SessionOpenRequest(project="p1", host="h1", message="x" * SESSION_MESSAGE_MAX_CHARS)
    with pytest.raises(ValidationError):
        PeerSendRequest(sender_session_id="s1", text="x" * (SESSION_MESSAGE_MAX_CHARS + 1))
    with pytest.raises(ValidationError):
        SessionOpenRequest(project="p1", host="h1", message="x" * (SESSION_MESSAGE_MAX_CHARS + 1))

    # Incompressible 4-byte Unicode text over MySQL BLOB (65,535 B compressed) fails early.
    rng = random.Random(7)
    incompressible = "".join(chr(rng.randint(0x10000, 0x10FFFF)) for _ in range(32_000))
    with pytest.raises(ValidationError, match="compressed storage limit"):
        PeerSendRequest(sender_session_id="s1", text=incompressible)
    with pytest.raises(ValidationError, match="compressed storage limit"):
        SessionOpenRequest(project="p1", host="h1", message=incompressible)


@pytest.mark.asyncio
async def test_session_choice_tools_registered_on_native_and_dispatch_routes(tmp_path):
    names = {"sys_session_choice_read", "sys_session_choice_update", "sys_quota_floor"}
    manager = ToolManager(AgentSpec(spec_version=1))
    try:
        schemas = {
            schema["function"]["name"]: schema["function"] for schema in manager.get_tool_schemas()
        }
    finally:
        manager.shutdown()
    assert names <= _ALL_LOCAL_TOOLS & _NATIVE_RELAY_BUILTIN_TOOLS
    assert names <= set(build_mcp_config(tmp_path)["mcpServers"]["omnigent"]["autoApprove"])
    seen = []
    proof = {
        "source_revision": "current",
        "mapping_fingerprint": "mapping",
        "replaced_paths": [["limits", "shared"]],
        "new_rule_ids": ["converted"],
    }
    runtime = {"settingsRevision": "next", "drainLocks": []}

    def receive(request):
        seen.append(
            (
                request.method,
                request.url.path,
                json.loads(request.content) if request.content else None,
            )
        )
        payload = {"revision": "next", **({"runtime": runtime} if request.method == "GET" else {})}
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        for name, args in (
            ("sys_session_choice_read", {}),
            (
                "sys_session_choice_update",
                {
                    "settings": {"schemaVersion": 2, "limitRules": []},
                    "expected_revision": "current",
                    "conversion_proof": proof,
                },
            ),
            ("sys_quota_floor", {"tile": "account-a", "off": True, "keep": True}),
        ):
            validate(args, schemas[name]["parameters"])
            result = await execute_tool(
                tool_name=name, arguments=json.dumps(args), server_client=client
            )
            expected = {
                "revision": "next",
                **({"runtime": runtime} if name == "sys_session_choice_read" else {}),
            }
            assert json.loads(result) == expected
    assert seen == [
        ("GET", "/v1/me/session-choice", None),
        (
            "PUT",
            "/v1/me/session-choice",
            {
                "settings": {"schemaVersion": 2, "limitRules": []},
                "expected_revision": "current",
                "conversion_proof": proof,
            },
        ),
        ("POST", "/v1/me/session-choice/floor", {"tile": "account-a", "off": True, "keep": True}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["child", "same_host"])
async def test_session_create_surfaces_agent_blocked_409_without_ambiguous_warning(placement: str):
    """Scenario 29: blocked 409 returns agent_blocked_for_project for every placement."""
    blocked_msg = (
        "Antigravity is blocked for project Alpha on host HOST_A. "
        "Pick another agent or remove it from the project's blocked agents."
    )

    def receive(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/v1/sessions", "/v1/sessions/orchestrated"):
            return httpx.Response(
                409,
                json={"error": {"code": "agent_blocked_for_project", "message": blocked_msg}},
            )
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        raw = await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": "ag_antigravity",
                    "placement": placement,
                    "message": "Run task",
                }
            ),
            server_client=client,
            conversation_id="conv_parent",
        )
    parsed = json.loads(raw)
    assert parsed["error"] == "agent_blocked_for_project"
    assert parsed["message"] == blocked_msg
    assert "could not be confirmed" not in raw


@pytest.mark.asyncio
async def test_f2_session_choice_read_scoped_query_and_validation() -> None:
    """Bare sys_session_choice_read omits query params; scoped filters forward cleanly."""
    requests: list[tuple[str, dict[str, str]]] = []

    def receive(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url.path), dict(request.url.params)))
        return httpx.Response(200, json={"mode": "scoped", "revision": "r2", "available": True})

    schemas = {
        schema["function"]["name"]: schema["function"]
        for schema in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    scoped_args = {"target_host": "host-one", "project": "Target", "profile": "review"}
    validate(scoped_args, schemas["sys_session_choice_read"]["parameters"])

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(receive)
    ) as client:
        scoped_out = json.loads(
            await execute_tool(
                tool_name="sys_session_choice_read",
                arguments=json.dumps(scoped_args),
                conversation_id="conv_caller",
                server_client=client,
            )
        )
        invalid_out = json.loads(
            await execute_tool(
                tool_name="sys_session_choice_read",
                arguments=json.dumps({"target_host": "   "}),
                conversation_id="conv_caller",
                server_client=client,
            )
        )
        extra_out = json.loads(
            await execute_tool(
                tool_name="sys_session_choice_read",
                arguments=json.dumps({"unknown_arg": "x"}),
                conversation_id="conv_caller",
                server_client=client,
            )
        )
    assert scoped_out["mode"] == "scoped"
    assert len(requests) == 1
    assert requests[0] == (
        "/v1/me/session-choice",
        {
            "target_host": "host-one",
            "project": "Target",
            "profile": "review",
            "caller_id": "conv_caller",
        },
    )
    assert "error" in invalid_out
    assert "error" in extra_out
