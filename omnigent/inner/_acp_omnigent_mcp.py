"""Expose Omnigent's builtin tools to an ACP agent via ``session/new.mcpServers``.

Shared by the ACP executors (``acp`` generic, ``goose``, ``qwen``). Reuses the
*same* stdio ``serve-mcp`` relay the native harnesses use
(:mod:`omnigent.harnesses.claude_native.bridge`): the ACP agent spawns
``python -Im omnigent.harnesses.claude_native.bridge serve-mcp --bridge-dir <dir>`` as an
MCP server, which proxies each Omnigent tool call back through ``tool_executor``
(→ :meth:`TurnContext.dispatch_tool` → the Omnigent server, where TOOL_CALL /
TOOL_RESULT policy is enforced). The agent keeps its own filesystem/shell tools;
this only *adds* Omnigent's builtin tools (``sys_session_*``, ``sys_agent_*``,
``load_skill``, ``web_fetch``, policy tools, …).

The relay is a localhost HTTP server started inside the harness subprocess and
lives for the session (the agent connects to ``serve-mcp`` once at
``session/new``); tool calls only fire during an active turn, when
``_stable_tool_executor`` has a live ``TurnContext`` to dispatch into.

Never fatal: any setup failure (missing bridge helper, no tool executor, the
``OMNIGENT_ACP_MCP=0`` kill switch) yields an empty ``mcpServers`` — the agent
just runs without Omnigent tools, exactly as before this feature.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import shutil
from bisect import bisect_right
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay, ToolExecutor

logger = logging.getLogger(__name__)

# Global kill switch (any of "0"/"false"/"no" disables). Per-executor config may
# also disable it (the generic ``acp`` harness exposes a per-agent knob).
_ENV_KILL_SWITCH = "OMNIGENT_ACP_MCP"

# agy 1.5.20 dropped a synthetic tool between 56,225 and 56,250 description
# bytes. Leave room for agy's conversion and tool namespacing.
_AGY_MCP_CATALOG_BUDGET_BYTES = 52_000
_MCP_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_REQUIRED_CONDITION = re.compile(r"[.;]\s+(required for [^.\n]+\.)", re.IGNORECASE)

# ACP and MCP payloads are agent-owned JSON; consumers narrow fields before use.
_JsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]


def _json_size(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def _schema_description_nodes(schema: object) -> Iterator[_JsonObject]:
    """Visit descriptions in MCP's default dialect, leaving other dialects intact."""
    if not isinstance(schema, dict):
        return
    if schema.get("$schema", _MCP_SCHEMA_DIALECT) not in (
        _MCP_SCHEMA_DIALECT,
        _MCP_SCHEMA_DIALECT + "#",
    ):
        return
    if isinstance(schema.get("description"), str):
        yield schema
    for keyword in (
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    ):
        children = schema.get(keyword)
        if isinstance(children, dict):
            for child in children.values():
                yield from _schema_description_nodes(child)
    for keyword in (
        "items",
        "contains",
        "additionalProperties",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
        "not",
        "if",
        "then",
        "else",
        "contentSchema",
    ):
        yield from _schema_description_nodes(schema.get(keyword))
    for keyword in ("prefixItems", "allOf", "anyOf", "oneOf"):
        children = schema.get(keyword)
        if isinstance(children, list):
            for child in children:
                yield from _schema_description_nodes(child)


def _required_condition_first(description: str) -> str:
    """Move a required-input condition before prose that might be clipped."""
    match = _REQUIRED_CONDITION.search(description)
    if match is None or description.lower().startswith("required for "):
        return description
    start = match.start(1)
    opening, separator = description[: start - 1], description[start - 1]
    return f"{match[1]}{separator}{opening}{description[match.end() :]}"


def _fit_agy_mcp_catalog(tools: list[_JsonObject]) -> list[_JsonObject]:
    """Fit the advertisement by shortening the longest descriptions first."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

    size = _json_size({"tools": [_mcp_tool_schema_from_spec(tool) for tool in tools]})
    if size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
        return tools

    compacted = copy.deepcopy(tools)
    nodes: list[_JsonObject] = []
    for tool in compacted:
        if isinstance(tool.get("description"), str):
            nodes.append(tool)
        nodes.extend(_schema_description_nodes(tool.get("parameters")))

    descriptions = [(node, _required_condition_first(node["description"])) for node in nodes]
    fixed_size = size - sum(_json_size(description) for _, description in descriptions)

    def size_at_limit(limit: int) -> int:
        return fixed_size + sum(_json_size(description[:limit]) for _, description in descriptions)

    # Find the largest prefix length that fits. Shorter descriptions stay intact.
    longest = max((len(description) for _, description in descriptions), default=0)
    limit = bisect_right(range(longest + 1), _AGY_MCP_CATALOG_BUDGET_BYTES, key=size_at_limit) - 1
    if limit < 0:
        logger.warning(
            "agy MCP catalog exceeds the %d-byte budget even with empty descriptions (%d bytes)",
            _AGY_MCP_CATALOG_BUDGET_BYTES,
            size_at_limit(0),
        )
    for node, prefix in descriptions:
        if len(prefix) > limit:
            node["description"] = prefix[: max(0, limit)].rstrip()
    return compacted


def _mcp_enabled() -> bool:
    return os.environ.get(_ENV_KILL_SWITCH, "1").strip().lower() not in ("0", "false", "no")


def _notify_acp_tools_changed(bridge_dir: Path) -> bool:
    """Best-effort notify a live stdio serve-mcp process that tools changed."""
    try:
        from omnigent.harnesses.claude_native.bridge import post_tools_changed

        post_tools_changed(bridge_dir)
        return True
    except Exception:
        logger.debug("acp tools_changed notify skipped for %s", bridge_dir, exc_info=True)
        return False


def _to_acp_mcp_servers(config: _JsonObject) -> list[_JsonObject]:
    """Convert :func:`claude_native_bridge.build_mcp_config` → ACP ``mcpServers``.

    ``build_mcp_config`` returns ``{"mcpServers": {"<name>": {command, args,
    env(dict)}}}`` (the Claude/native shape). ACP's ``session/new.mcpServers`` is
    an array of stdio entries ``{name, command, args, env:[{name,value}]}`` (no
    ``type`` discriminator for stdio) — so the env dict is flattened to the
    ``[{name, value}]`` list ACP requires.
    """
    servers = config.get("mcpServers", {})
    out: list[_JsonObject] = []
    for name, spec in servers.items():
        if not isinstance(spec, dict):
            continue
        env_dict = spec.get("env") or {}
        out.append(
            {
                "name": name,
                "command": spec["command"],
                "args": list(spec.get("args", [])),
                "env": [{"name": str(k), "value": str(v)} for k, v in env_dict.items()],
            }
        )
    return out


class OmnigentAcpMcp:
    """Lazily-started Omnigent-tool relay + its ACP ``mcpServers`` entry.

    One instance per ACP executor. Call :meth:`session_new_servers` when building
    ``session/new`` params, and :meth:`close` on executor teardown.
    """

    def __init__(self, label: str = "acp") -> None:
        self._label = label
        self._relay: ClaudeNativeToolRelay | None = None
        self._bridge_dir: Path | None = None
        # ``None`` = not yet resolved; a list (possibly empty) = resolved+cached.
        self._acp_servers: list[_JsonObject] | None = None
        self._advertised_tool_names: tuple[str, ...] = ()
        self._tools_changed_pending: bool = False
        self._tools_changed_seq: int = 0

    def session_new_servers(
        self,
        *,
        tools: list[_JsonObject],
        tool_executor: ToolExecutor | None,
        loop: asyncio.AbstractEventLoop,
        enabled: bool = True,
        compact_for_agy: bool = False,
    ) -> list[_JsonObject]:
        """Return the ACP ``mcpServers`` array for ``session/new`` (may be empty).

        Starts the relay once (cached thereafter). Returns ``[]`` — without
        caching — when the inputs aren't ready yet (no ``tool_executor`` / no
        ``tools``), so a later turn can retry; caches ``[]`` when disabled or on
        failure so it isn't retried every turn.

        :param tools: Omnigent tool schemas to advertise (each ``{"name", …}``).
        :param tool_executor: The adapter-injected ``_tool_executor`` bridge, or
            ``None`` (standalone / unit tests) → no relay.
        :param loop: The running event loop (owns ``tool_executor``).
        :param enabled: Per-executor enable (ANDed with the global kill switch).
        :param compact_for_agy: Fit tool descriptions to agy's MCP catalog budget.
        """
        if self._acp_servers is not None:
            return self._acp_servers
        if not enabled or not _mcp_enabled():
            self._acp_servers = []
            return []
        if tool_executor is None or not tools:
            return []  # not ready — retry on a later turn, don't cache
        try:
            from omnigent.harnesses.claude_native.bridge import (
                build_mcp_config,
                prepare_acp_mcp_bridge_dir,
                start_tool_relay,
            )

            # Secure per-relay bridge dir under the allow-listed ACP-MCP root,
            # carrying a token-only bridge.json → serve-mcp serves ONLY the relay
            # tools (no raw sys_os_* fs tools; the ACP agent owns those).
            self._bridge_dir = prepare_acp_mcp_bridge_dir()
            relay_tools = _fit_agy_mcp_catalog(tools) if compact_for_agy else list(tools)
            self._relay = start_tool_relay(
                bridge_dir=self._bridge_dir,
                tools=relay_tools,
                tool_executor=tool_executor,
                loop=loop,
            )
            self._advertised_tool_names = tuple(
                name
                for spec in relay_tools
                if isinstance(spec, dict) and isinstance((name := spec.get("name")), str) and name
            )
            self._acp_servers = _to_acp_mcp_servers(build_mcp_config(self._bridge_dir))
            logger.info(
                "acp[%s] Omnigent MCP relay ready (%d builtin tools bridged)",
                self._label,
                len(tools),
            )
            return self._acp_servers
        except Exception as exc:  # noqa: BLE001 — MCP is additive; never break a turn
            logger.warning(
                "acp[%s] Omnigent MCP bridge setup failed; agent runs without Omnigent tools: %s",
                self._label,
                exc,
            )
            self._acp_servers = []
            self._cleanup()
            return []

    def sync_tools(
        self,
        *,
        tools: list[_JsonObject],
        tool_executor: ToolExecutor | None,
        compact_for_agy: bool = False,
    ) -> None:
        """Refresh a live ACP relay when the advertised tool surface changes."""
        if self._relay is None or self._bridge_dir is None or tool_executor is None:
            return
        relay_tools = _fit_agy_mcp_catalog(tools) if compact_for_agy else list(tools)
        next_names = tuple(
            name
            for spec in relay_tools
            if isinstance(spec, dict) and isinstance((name := spec.get("name")), str) and name
        )
        if next_names == self._advertised_tool_names and not self._tools_changed_pending:
            return
        if next_names != self._advertised_tool_names:
            try:
                self._relay.update_tools(relay_tools, tool_executor)
            except Exception:
                logger.warning(
                    "acp[%s] Omnigent MCP relay tool update failed; will retry on next turn",
                    self._label,
                    exc_info=True,
                )
                self._tools_changed_pending = True
                return
            self._advertised_tool_names = next_names
        self._tools_changed_pending = True
        self._tools_changed_seq += 1
        notify_seq = self._tools_changed_seq
        bridge_dir = self._bridge_dir

        def _on_notify_done(fut: asyncio.Future[bool]) -> None:
            if (
                not fut.cancelled()
                and fut.exception() is None
                and fut.result() is True
                and self._tools_changed_seq == notify_seq
            ):
                self._tools_changed_pending = False

        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, _notify_acp_tools_changed, bridge_dir
            )
            future.add_done_callback(_on_notify_done)
        except RuntimeError:
            if _notify_acp_tools_changed(bridge_dir) and self._tools_changed_seq == notify_seq:
                self._tools_changed_pending = False

    def close(self) -> None:
        """Tear down the relay HTTP server and remove the bridge dir."""
        self._cleanup()

    def _cleanup(self) -> None:
        if self._relay is not None:
            with contextlib.suppress(Exception):
                self._relay.close()
            self._relay = None
        if self._bridge_dir is not None:
            shutil.rmtree(self._bridge_dir, ignore_errors=True)
            self._bridge_dir = None
