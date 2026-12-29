"""Catalog execution behind the existing session MCP authorization and policy path."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.server.auth import RESERVED_USER_LOCAL, local_single_user_enabled
from omnigent.server.mcp_gateway import RegistryMcpBackend, gateway_backend
from omnigent.server.mcp_registry import McpRegistry, McpUpstreamError
from omnigent.server.routes.connections_base import ConnectionError
from omnigent.spec.types import AgentSpec, MCPServerConfig

_logger = logging.getLogger(__name__)


def registry_user(actor: dict[str, str] | None) -> str:
    user_id = (actor or {}).get("run_as")
    if user_id:
        return user_id
    if local_single_user_enabled():
        return RESERVED_USER_LOCAL
    raise ConnectionError("An authenticated user is required for registry MCP services")


def resolve_selected_registry_tool(
    request: Request | None, spec: AgentSpec | None, name: str
) -> tuple[MCPServerConfig, str] | None:
    """Resolve a flat name only when one approved registry pair matches it."""
    if "__" not in name or spec is None or request is None:
        return None
    registry: McpRegistry | None = getattr(request.app.state, "mcp_registry", None)
    if registry is None:
        return None
    match: tuple[MCPServerConfig, str] | None = None
    for config in spec.mcp_servers:
        if config.transport != "registry":
            continue
        service = registry.services.get(config.name)
        if service is None:
            continue
        prefix = config.name + "__"
        if not name.startswith(prefix):
            continue
        tool = name[len(prefix) :]
        if service.permits_tool(tool) and (config.tools is None or tool in config.tools):
            if match is not None and (match[0].name, match[1]) != (config.name, tool):
                return None
            match = config, tool
    return match


async def registry_tools(
    registry: McpRegistry,
    request: Request,
    spec: AgentSpec,
    user_id: str | None,
) -> list[dict[str, Any]]:
    tools = []
    await asyncio.to_thread(registry.sync_if_changed)
    user = registry_user({"run_as": user_id} if user_id else None)
    for config in spec.mcp_servers:
        if config.transport != "registry":
            continue
        try:
            service = registry.service(config.name, user)
            definitions = await gateway_backend(registry, request.app.state).list_tools(
                service, user
            )
            for tool in service.filter_tools(definitions, config.tools):
                tools.append(
                    {
                        **tool.model_dump(by_alias=True, exclude_none=True),
                        "name": f"{config.name}__{tool.name}",
                    }
                )
        except ConnectionError:
            continue
        except Exception:  # noqa: BLE001 — SDK errors may contain upstream credentials
            _logger.warning("Registry MCP discovery failed for service %s", config.name)
    return tools


async def execute_registry_tool(
    request: Request | None,
    conv: Conversation,
    config: MCPServerConfig,
    name: str,
    arguments: dict[str, Any],
    credential_user: str | None,
) -> dict[str, Any]:
    try:
        registry = getattr(request.app.state, "mcp_registry", None) if request else None
        if registry is None or request is None or conv.archived:
            raise ConnectionError("Registry MCP is unavailable for this session")
        if not name.startswith(config.name + "__"):
            raise ConnectionError("Tool namespace does not match the selected service")
        tool = name[len(config.name) + 2 :]
        if config.tools is not None and tool not in config.tools:
            raise ConnectionError("Tool is not enabled for this session")
        user = registry_user({"run_as": credential_user} if credential_user else None)
        await asyncio.to_thread(registry.sync_if_changed)
        service = registry.service(config.name, user)
        if not service.permits_tool(tool):
            raise ConnectionError("Tool is not allowed by the MCP registry")
        backend = gateway_backend(registry, request.app.state)
        if service.tool_mode == "automatic" and not isinstance(backend, RegistryMcpBackend):
            definitions = await backend.list_tools(service, user)
            await asyncio.to_thread(registry.sync_if_changed)
            if registry.service(config.name, user) != service or not any(
                entry.name == tool for entry in definitions
            ):
                raise ConnectionError("Tool is unavailable for this account")
        html = None
        if service.apps_enabled and isinstance(backend, RegistryMcpBackend):
            result, html = await backend.call_tool_with_app(service, user, tool, arguments)
        else:
            result = await backend.call_tool(service, user, tool, arguments)
        output = "\n".join(
            getattr(block, "text", None) or block.model_dump_json() for block in result.content
        )
        _logger.info(
            "Registry MCP call service=%s tool=%s session=%s error=%s",
            config.name,
            tool,
            conv.id,
            result.isError,
        )
        response = {"result": {"output": output}, "isError": result.isError}
        if html is not None:
            return {**response, "mcp_app_html": html}
        return response
    except McpUpstreamError as exc:
        _logger.warning(
            "Registry MCP call failed service=%s tool=%s session=%s failure=%s http_status=%s",
            config.name,
            name,
            conv.id,
            exc.kind,
            exc.status_code,
        )
        return {"error": {"code": -32000, "message": str(exc)}}
    except ConnectionError as exc:
        return {"error": {"code": -32000, "message": str(exc)}}
    except Exception:  # noqa: BLE001 — do not expose upstream exception details
        _logger.warning("Registry MCP call failed service=%s session=%s", config.name, conv.id)
        return {
            "error": {
                "code": -32000,
                "message": (
                    "MCP request failed. Check the connection in Settings > MCP; "
                    "the operation was not retried."
                ),
            }
        }
