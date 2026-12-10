"""Tests for ``sys_mcp_service_*`` agent tools, runner dispatch, and approval policy."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.types import Tool

from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.policies.builtins.safety import ask_on_mcp_service_sensitive_write
from omnigent.policies.types import Phase
from omnigent.runner.tool_dispatch import (
    _MCP_SERVICE_TOOLS,
    _execute_mcp_service_tool,
    _sanitized_mcp_admin_error,
)
from omnigent.runtime.policies.builder import any_policies_apply
from omnigent.server.auth import AuthProvider
from omnigent.server.child_approvals import USER_ONLY_TOOLS
from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.server.routes._sessions.orchestration import _redact_mcp_service_preview_arguments
from omnigent.server.routes.mcp_registry_admin import create_mcp_registry_admin_router
from omnigent.spec.types import AgentSpec
from omnigent.stores.credential_store.local_cipher import LocalSecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.mcp_service_store import McpServiceStore
from omnigent.tools.builtins import _BUILTIN_REGISTRY
from omnigent.tools.manager import ToolManager


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request):
        return request.headers.get("x-test-user")


def test_mcp_service_tools_registered_and_reserved() -> None:
    expected = {
        "sys_mcp_service_list",
        "sys_mcp_service_get",
        "sys_mcp_service_test",
        "sys_mcp_service_upsert",
        "sys_mcp_service_delete",
    }
    assert expected == _MCP_SERVICE_TOOLS
    for name in expected:
        assert name in _BUILTIN_REGISTRY
        assert _BUILTIN_REGISTRY[name] is None

    manager = ToolManager(AgentSpec(spec_version=1, name="demo", description="demo"))
    schemas = {schema["function"]["name"] for schema in manager.get_tool_schemas()}
    assert expected <= schemas

    # Sensitive mutations must stay user-only for child approval offers.
    assert "sys_mcp_service_upsert" in USER_ONLY_TOOLS
    assert "sys_mcp_service_delete" in USER_ONLY_TOOLS


def test_approval_policy_asks_only_for_secret_writes_and_deletes() -> None:
    secret_value = "tok-never-leak-into-approval-reason-999"
    spec = AgentSpec(spec_version=1, name="demo", description="demo")

    # Fast-path bypass must never skip upsert or delete.
    assert any_policies_apply(
        spec=spec,
        conversation_id="conv_1",
        default_policies=[],
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name="sys_mcp_service_upsert",
    )
    assert any_policies_apply(
        spec=spec,
        conversation_id="conv_1",
        default_policies=[],
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name="sys_mcp_service_delete",
    )

    # Approval preview redaction must strip plaintext secrets while keeping structure.
    redacted = _redact_mcp_service_preview_arguments(
        "sys_mcp_service_upsert",
        {
            "service_id": "docs",
            "secret": secret_value,
            "oauth": {"client_id": "cid", "client_secret": secret_value},
        },
    )
    assert secret_value not in json.dumps(redacted)
    assert redacted["secret"] == "[redacted]"
    assert redacted["oauth"]["client_secret"] == "[redacted]"

    # Delete always ASKs.
    res_del = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_delete",
            "data": {"name": "sys_mcp_service_delete", "arguments": {"service_id": "docs"}},
        }
    )
    assert res_del["result"] == "ASK"
    assert "docs" in res_del["reason"]

    # Upsert with secret ASKs and NEVER echoes the secret value.
    res_secret = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_upsert",
            "data": {
                "name": "sys_mcp_service_upsert",
                "arguments": {
                    "service_id": "docs",
                    "auth": "api_key",
                    "secret": secret_value,
                },
            },
        }
    )
    assert res_secret["result"] == "ASK"
    assert secret_value not in res_secret["reason"]

    # Upsert clearing secret ASKs.
    res_clear = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_upsert",
            "data": {
                "name": "sys_mcp_service_upsert",
                "arguments": {"service_id": "docs", "clear_secret": True},
            },
        }
    )
    assert res_clear["result"] == "ASK"

    # Upsert with oauth.client_secret ASKs and NEVER echoes secret.
    res_oauth = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_upsert",
            "data": {
                "name": "sys_mcp_service_upsert",
                "arguments": {
                    "service_id": "oauth_svc",
                    "auth": "oauth",
                    "oauth": {"client_secret": secret_value},
                },
            },
        }
    )
    assert res_oauth["result"] == "ASK"
    assert secret_value not in res_oauth["reason"]

    # Dynamic client registration also triggers ASK.
    res_dcr = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_upsert",
            "data": {
                "name": "sys_mcp_service_upsert",
                "arguments": {
                    "service_id": "oauth_svc",
                    "auth": "oauth",
                    "oauth": {"dynamic_registration": True},
                },
            },
        }
    )
    assert res_dcr["result"] == "ASK"

    # Coercible non-boolean or explicit null clear_secret is DENIED rather than bypassed.
    for bad_val in ("true", None):
        res_coerce = ask_on_mcp_service_sensitive_write(
            {
                "type": "tool_call",
                "target": "sys_mcp_service_upsert",
                "data": {
                    "name": "sys_mcp_service_upsert",
                    "arguments": {"service_id": "docs", "clear_secret": bad_val},
                },
            }
        )
        assert res_coerce["result"] == "DENY"

    # Admin error sanitizer never echoes free-form server detail or rejected secrets.
    fake_resp = httpx.Response(
        422,
        json={
            "detail": {
                "field_errors": {
                    "secret": f"Rejected {secret_value}",
                    "unknown_field": f"Leaked {secret_value}",
                }
            }
        },
    )
    sanitized = json.loads(_sanitized_mcp_admin_error(fake_resp))
    assert sanitized == {
        "error": "validation_failed",
        "status": 422,
        "invalid_fields": ["secret"],
    }
    assert secret_value not in json.dumps(sanitized)

    # Non-secret upsert (auth=none / env / tools edit) ALLOWs.
    res_non_secret = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_upsert",
            "data": {
                "name": "sys_mcp_service_upsert",
                "arguments": {
                    "service_id": "docs",
                    "title": "Docs",
                    "auth": "none",
                    "tools": ["search"],
                },
            },
        }
    )
    assert res_non_secret["result"] == "ALLOW"

    # Missing service_id is DENIED.
    res_bad = ask_on_mcp_service_sensitive_write(
        {
            "type": "tool_call",
            "target": "sys_mcp_service_delete",
            "data": {"name": "sys_mcp_service_delete", "arguments": {}},
        }
    )
    assert res_bad["result"] == "DENY"


@pytest.mark.asyncio
async def test_runner_dispatch_crud_test_and_zero_secret_leak(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import mcp_registry

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    monkeypatch.setenv("OMNIGENT_MCP_DOCS_TOKEN", "synthetic-env-token-for-tool-test")
    file_svc = McpService(
        id="seed",
        title="Seed service",
        url="https://seed.example.test/mcp",
        auth="none",
        tools=["ping"],
    )
    cipher = LocalSecretCipher(os.urandom(32))
    registry = McpRegistry(
        McpRegistryConfig(services=[file_svc]),
        CredentialStore(db_uri, cipher),
        service_store=McpServiceStore(db_uri),
    )
    registry.reload_from_store()
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_err(_req, exc: OmnigentError):
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.state.mcp_registry = registry
    shared_conv = Conversation(
        id="conv_shared",
        created_at=0,
        updated_at=0,
        root_conversation_id="conv_shared",
        labels={_TURN_ACTOR_LABEL: "member"},
    )
    fake_conv_store = SimpleNamespace(
        get_conversation=lambda cid: shared_conv if cid == "conv_shared" else None
    )
    app.include_router(
        create_mcp_registry_admin_router(
            registry,
            auth_provider=_HeaderAuth(),
            permission_store=SimpleNamespace(is_admin=lambda uid: uid == "admin"),
            conversation_store=fake_conv_store,
        ),
        prefix="/v1",
    )

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.initialize = AsyncMock()
    session.list_tools.return_value = SimpleNamespace(
        tools=[Tool(name="search_docs", inputSchema={})],
        nextCursor=None,
    )

    captured_auth_headers: list[str | None] = []

    @asynccontextmanager
    async def fake_stream(_url: str, *, http_client: httpx.AsyncClient):
        captured_auth_headers.append(http_client.headers.get("Authorization"))
        yield None, None, None

    monkeypatch.setattr(mcp_registry, "streamable_http_client", fake_stream)
    monkeypatch.setattr(mcp_registry, "ClientSession", Mock(return_value=session))

    secret_val = "tok-agent-secret-value-54321"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://omni.example.test",
        headers={"x-test-user": "admin"},
    ) as client:
        # Shared session initiated by a non-admin turn actor is rejected even when
        # the runner authenticates as an admin account.
        monkeypatch.setattr(
            "omnigent.server.mcp_identity.runner_authorized", lambda _req, _conv: True
        )
        denied_shared = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_list",
                "{}",
                server_client=client,
                conversation_id="conv_shared",
            )
        )
        assert denied_shared == {"error": "forbidden", "status": 403}
        # List with env names
        listed = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_list",
                json.dumps({"include_env_names": True}),
                server_client=client,
            )
        )
        assert [s["id"] for s in listed["services"]] == ["seed"]
        assert "OMNIGENT_MCP_DOCS_TOKEN" in listed["env_names"]

        # Test draft
        tested = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_test",
                json.dumps(
                    {
                        "url": "https://docs.example.test/mcp",
                        "auth": "api_key",
                        "secret": secret_val,
                    }
                ),
                server_client=client,
            )
        )
        assert tested == {"tools": ["search_docs"]}

        # Upsert with secret
        upserted_raw = await _execute_mcp_service_tool(
            "sys_mcp_service_upsert",
            json.dumps(
                {
                    "service_id": "docs",
                    "title": "Docs",
                    "url": "https://docs.example.test/mcp",
                    "auth": "api_key",
                    "secret": secret_val,
                    "tools": ["search_docs"],
                    "default": True,
                }
            ),
            server_client=client,
        )
        assert secret_val not in upserted_raw
        upserted = json.loads(upserted_raw)
        assert upserted["service"]["secret_set"] is True

        # Get never returns secret
        got_raw = await _execute_mcp_service_tool(
            "sys_mcp_service_get",
            json.dumps({"service_id": "docs"}),
            server_client=client,
        )
        assert secret_val not in got_raw
        assert json.loads(got_raw)["service"]["id"] == "docs"

        # ID-only test inherits saved auth & URL and sends the saved credential outbound.
        captured_auth_headers.clear()
        id_only_test = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_test",
                json.dumps({"service_id": "docs"}),
                server_client=client,
            )
        )
        assert id_only_test == {"tools": ["search_docs"]}
        assert captured_auth_headers == [f"Bearer {secret_val}"]

        # Takeover file service
        taken = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_upsert",
                json.dumps({"service_id": "seed", "takeover_file": True}),
                server_client=client,
            )
        )
        assert taken["service"]["source"] == "settings"
        assert taken["service"]["overrides_file"] is True

        # Delete
        deleted = json.loads(
            await _execute_mcp_service_tool(
                "sys_mcp_service_delete",
                json.dumps({"service_id": "docs"}),
                server_client=client,
            )
        )
        assert deleted == {"deleted": True, "reverted_to_file": False}
