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
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeToolRelay, ToolExecutor

from omnigent.tools.exposure import CORE_TOOLS, meta_tool_schemas, split_catalog

logger = logging.getLogger(__name__)

# Global kill switch (any of "0"/"false"/"no" disables). Per-executor config may
# also disable it (the generic ``acp`` harness exposes a per-agent knob).
_ENV_KILL_SWITCH = "OMNIGENT_ACP_MCP"
_ENV_TOOL_EXPOSURE = "OMNIGENT_TOOL_EXPOSURE"

# agy 1.5.20 dropped a synthetic tool between 56,225 and 56,250 description
# bytes. Leave room for agy's conversion and tool namespacing.
_AGY_MCP_CATALOG_BUDGET_BYTES = 52_000
_MCP_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
_REQUIRED_CONDITION = re.compile(r"[.;]\s+(required for [^.\n]+\.)", re.IGNORECASE)
# Descriptions carrying enumerated catalogs (e.g. load_skill's skill list) cut
# only at complete comma-separated name boundaries when fallback-trimmed.
_LIST_BOUNDARY_TOOL_DESCRIPTIONS = frozenset({"load_skill"})
# Trim verbose non-required parameter prose down to this floor before shortening
# tool-level descriptions and required-input clauses within a tier.
_LOW_PRIORITY_PARAM_FLOOR = 48
# Soft floors preserve concise descriptions on external MCP tools and required
# sys_* tools before dropping non-core tiers under the 52 KB budget.
_EXTERNAL_DESCRIPTION_FLOOR = 120
_REQUIRED_DESCRIPTION_FLOOR = 240


class _CatalogTier(NamedTuple):
    patterns: tuple[str, ...]
    core: bool = False
    optional: bool = False


# Ordered highest-to-lowest priority for agy's 52 KB MCP catalog budget.
# Each entry lists exact tool names or ``prefix*`` globs; ``"*__*"`` marks the
# non-core tier for external namespaced MCP servers (``service__tool``) and
# ``"*"`` marks the default tier for other unlisted tools.
# Tools required by Omnigent server instructions and runtime notices stay in
# ``core=True`` tiers so external MCP prose trims before any required tool drops.
_AGY_TOOL_PRIORITY_TIERS: tuple[_CatalogTier, ...] = (
    _CatalogTier(("load_skill", "read_skill_file"), core=True),
    _CatalogTier(
        (
            "sys_session_send",
            "sys_session_list",
            "sys_session_search",
            "sys_session_get_info",
            "sys_session_get_history",
            "sys_session_create",
            "sys_session_close",
            "sys_session_handover",
            "sys_session_rename",
            "sys_session_update",
            "sys_session_archive",
            "sys_session_unarchive",
            "sys_session_message",
            "sys_session_link_pr",
        ),
        core=True,
    ),
    _CatalogTier(("sys_terminal_*",), core=True),
    _CatalogTier(
        (
            "sys_read_inbox",
            "sys_call_async",
            "sys_cancel_async",
            "sys_cancel_task",
            "sys_timer_set",
            "sys_timer_cancel",
        ),
        core=True,
    ),
    _CatalogTier(
        (
            "ask_user_async",
            "open_in_panel",
            "ui_open_file",
            "list_comments",
            "update_comment",
        ),
        core=True,
    ),
    _CatalogTier(
        (
            "sys_standing_approval",
            "sys_standing_approval_read",
            "sys_standing_pass",
            "sys_approval_answer",
            "sys_host_load",
            "sys_list_models",
            "sys_advise_models",
            "sys_child_cap",
            "sys_child_checkin",
            "sys_session_wait",
        ),
        core=True,
    ),
    _CatalogTier(
        (
            "browser_navigate",
            "browser_snapshot",
            "browser_click",
            "browser_type",
            "browser_screenshot",
        ),
        core=True,
    ),
    _CatalogTier(("sys_session_open", "sys_session_share")),
    _CatalogTier(("sys_agent_list", "sys_agent_get", "sys_agent_download")),
    _CatalogTier(("*__*",)),
    _CatalogTier(("sys_task", "sys_attention", "*")),
    _CatalogTier(("sys_flow_*",)),
    _CatalogTier(("browser_*",)),
    _CatalogTier(
        (
            "sys_project_list",
            "sys_project_update",
            "sys_files_*",
            "web_search",
            "web_read",
            "web_fetch",
            "search_conversations",
            "export_agent",
        )
    ),
    _CatalogTier(
        (
            "sys_add_policy",
            "sys_policy_registry",
            "sys_quota_floor",
            "sys_host_restart",
            "sys_instruction_layer*",
            "sys_session_get_startup_observation_v1",
        )
    ),
    _CatalogTier(("sys_scheduled_task_*", "sys_reminder_set")),
    _CatalogTier(
        (
            "sys_journal_*",
            "sys_workflow_*",
            "sys_user_inbox_*",
            "sys_space_*",
            "memory_*",
            "hindsight_*",
            "nimble_*",
        )
    ),
    _CatalogTier(("sys_os_*",)),
    # Optional settings tools sit below every tool the server instructions or a
    # runtime notice requires, so adding one can never evict a required tool or
    # re-inflate a surviving description: the budget is already saturated by
    # required prose (667b9d901b), and any byte a new tool adds comes out of a
    # survivor rather than out of an optional tool.
    _CatalogTier(
        (
            "sys_project_settings_*",
            "sys_session_choice_*",
            "sys_keep_warm_*",
            "sys_mcp_service_*",
            "sys_calling_defaults_*",
            "sys_model_overrides_*",
            "sys_schedule",
            "sys_digest",
        ),
        optional=True,
    ),
)
_REGISTRY_MCP_TIER_INDEX = next(
    index for index, tier in enumerate(_AGY_TOOL_PRIORITY_TIERS) if "*__*" in tier.patterns
)
_DEFAULT_AGY_TIER_INDEX = next(
    index for index, tier in enumerate(_AGY_TOOL_PRIORITY_TIERS) if "*" in tier.patterns
)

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


_AVAILABLE_SKILLS_MARKER = "Available skills: "


def _trim_description(text: str, limit: int, *, list_boundary: bool = False) -> str:
    """Return the emitted prefix of *text* within *limit* chars.

    When *list_boundary* is set and *text* carries an ``Available skills: ``
    list, cut only at a complete comma-separated name boundary so the fallback
    never advertises a truncated, non-existent skill name.
    """
    if len(text) <= limit:
        return text
    clipped = text[:limit]
    if list_boundary:
        marker_idx = text.find(_AVAILABLE_SKILLS_MARKER)
        if marker_idx != -1 and limit > marker_idx + len(_AVAILABLE_SKILLS_MARKER):
            list_start = marker_idx + len(_AVAILABLE_SKILLS_MARKER)
            if not text[limit:].startswith(", "):
                sep = text.rfind(", ", list_start, limit + 1)
                clipped = text[:sep] if sep != -1 else text[:list_start]
    return clipped.rstrip()


def _trim_descriptions_to_budget(
    entries: list[tuple[_JsonObject, str]],
    current_size: int,
    *,
    floor: int = 0,
    list_boundary: bool = False,
) -> int:
    """Shorten the longest descriptions in *entries* down to *floor* to fit the budget."""
    if current_size <= _AGY_MCP_CATALOG_BUDGET_BYTES or not entries:
        return current_size
    group_size = sum(_json_size(node["description"]) for node, _ in entries)
    other_size = current_size - group_size
    longest = max(len(text) for _, text in entries)
    if longest <= floor:
        return current_size

    def size_at_limit(limit: int) -> int:
        return other_size + sum(
            _json_size(
                _trim_description(text, limit, list_boundary=list_boundary)
                if len(text) > limit
                else node["description"]
            )
            for node, text in entries
        )

    idx = (
        bisect_right(range(floor, longest + 1), _AGY_MCP_CATALOG_BUDGET_BYTES, key=size_at_limit)
        - 1
    )
    limit = floor if idx < 0 else floor + idx
    new_group_size = 0
    for i, (node, text) in enumerate(entries):
        if len(text) > limit:
            trimmed = _trim_description(text, limit, list_boundary=list_boundary)
            node["description"] = trimmed
            entries[i] = (node, trimmed)
        new_group_size += _json_size(node["description"])
    return other_size + new_group_size


def _classify_agy_tool(name: object) -> tuple[int, int]:
    """Return ``(tier_index, pattern_index)`` from :data:`_AGY_TOOL_PRIORITY_TIERS`."""
    if not isinstance(name, str):
        return (_DEFAULT_AGY_TIER_INDEX, 0)
    # External namespaced MCP tools (``service__tool``) always take their own
    # non-core tier so a server named after a builtin prefix cannot claim core.
    if "__" in name:
        return (_REGISTRY_MCP_TIER_INDEX, 0)
    for tier_index, tier in enumerate(_AGY_TOOL_PRIORITY_TIERS):
        for pattern_index, pattern in enumerate(tier.patterns):
            if pattern in ("*", "*__*"):
                continue
            if pattern.endswith("*"):
                if name.startswith(pattern[:-1]):
                    return (tier_index, pattern_index)
            elif name == pattern:
                return (tier_index, pattern_index)
    return (_DEFAULT_AGY_TIER_INDEX, 0)


def _partition_description_entries(
    tier_tools: list[_JsonObject],
) -> tuple[
    list[tuple[_JsonObject, str]],
    list[tuple[_JsonObject, str]],
    list[tuple[_JsonObject, str]],
]:
    """Split tool/schema description nodes into low params, regular docs, and list-boundary."""
    low_params: list[tuple[_JsonObject, str]] = []
    regular: list[tuple[_JsonObject, str]] = []
    list_boundary: list[tuple[_JsonObject, str]] = []
    for tool in tier_tools:
        desc = tool.get("description")
        if isinstance(desc, str):
            entry = (tool, _required_condition_first(desc))
            if tool.get("name") in _LIST_BOUNDARY_TOOL_DESCRIPTIONS:
                list_boundary.append(entry)
            else:
                regular.append(entry)
        for node in _schema_description_nodes(tool.get("parameters")):
            text = _required_condition_first(node["description"])
            if text.lower().startswith("required for "):
                regular.append((node, text))
            else:
                low_params.append((node, text))
    return low_params, regular, list_boundary


def _trim_tier_descriptions(
    tier_tools: list[_JsonObject],
    current_size: int,
    *,
    regular_floor: int = 0,
    param_floor: int = _LOW_PRIORITY_PARAM_FLOOR,
    include_list_boundary: bool = True,
) -> int:
    """Trim one priority tier's parameter and tool descriptions down toward the budget."""
    low_params, regular, list_boundary = _partition_description_entries(tier_tools)
    size = _trim_descriptions_to_budget(low_params, current_size, floor=param_floor)
    size = _trim_descriptions_to_budget(regular + low_params, size, floor=regular_floor)
    if include_list_boundary:
        size = _trim_descriptions_to_budget(
            list_boundary, size, floor=regular_floor, list_boundary=True
        )
    return size


def _fit_descriptions_for_retained(
    compacted: list[_JsonObject],
    ranked: list[tuple[int, int, int]],
    dropped: set[int],
    current_size: int,
    *,
    originals: list[_JsonObject] | None = None,
    allow_deep_trim: bool = False,
    trim_required_regular: bool = True,
) -> int:
    """Trim retained descriptions in priority order toward the 52 KB budget.

    Soft passes trim external ``*__*`` prose, then non-required builtins, then
    finish external ``*__*`` prose before trimming verbose required descriptions
    or evicting tools.
    """
    ext_tools = [
        compacted[idx]
        for idx, t_idx, _ in ranked
        if t_idx == _REGISTRY_MCP_TIER_INDEX and idx not in dropped
    ]
    if ext_tools and current_size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        current_size = _trim_tier_descriptions(
            ext_tools,
            current_size,
            regular_floor=_EXTERNAL_DESCRIPTION_FLOOR,
            param_floor=_LOW_PRIORITY_PARAM_FLOOR,
        )

    for tier_index in range(len(_AGY_TOOL_PRIORITY_TIERS) - 1, -1, -1):
        if current_size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
            return current_size
        if _AGY_TOOL_PRIORITY_TIERS[tier_index].core or tier_index == _REGISTRY_MCP_TIER_INDEX:
            continue
        tier_tools = [
            compacted[idx]
            for idx, t_idx, _ in ranked
            if t_idx == tier_index and idx not in dropped
        ]
        if tier_tools:
            current_size = _trim_tier_descriptions(
                tier_tools, current_size, regular_floor=0, param_floor=0
            )

    # Finish trimming external *__* down to 0 before touching required docs or evicting tools.
    if ext_tools and current_size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        current_size = _trim_tier_descriptions(
            ext_tools, current_size, regular_floor=0, param_floor=0
        )

    # Reclaim empty parameter annotations before clipping required tool help.
    if trim_required_regular and current_size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        for idx, tier, _ in ranked:
            if (
                idx in dropped
                or _AGY_TOOL_PRIORITY_TIERS[tier].core
                or tier == _REGISTRY_MCP_TIER_INDEX
            ):
                continue
            schema = compacted[idx].get("parameters")
            before = _json_size(schema)
            for node in _schema_description_nodes(schema):
                if node["description"] == "":
                    del node["description"]
            current_size += _json_size(schema) - before
            if current_size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
                break

    if current_size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        # Equalize bloated parameter and tool prose across all required tools together
        # so short required tool docs stay intact while verbose tools trim first.
        required_tools = [
            compacted[idx]
            for idx, t_idx, _ in ranked
            if _AGY_TOOL_PRIORITY_TIERS[t_idx].core and idx not in dropped
        ]
        if required_tools:
            low_params, regular, _ = _partition_description_entries(required_tools)
            current_size = _trim_descriptions_to_budget(
                low_params, current_size, floor=_LOW_PRIORITY_PARAM_FLOOR
            )
            if trim_required_regular:
                current_size = _trim_descriptions_to_budget(
                    regular + low_params, current_size, floor=_REQUIRED_DESCRIPTION_FLOOR
                )

    if not allow_deep_trim or current_size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
        return current_size

    for tier_index in range(len(_AGY_TOOL_PRIORITY_TIERS) - 1, -1, -1):
        if current_size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
            break
        if not _AGY_TOOL_PRIORITY_TIERS[tier_index].core:
            continue
        tier_tools = [
            compacted[idx]
            for idx, t_idx, _ in ranked
            if t_idx == tier_index and idx not in dropped
        ]
        if tier_tools:
            current_size = _trim_tier_descriptions(tier_tools, current_size, param_floor=0)

    # Restore short required descriptions if comma-boundary trimming left spare bytes.
    if originals is not None and current_size < _AGY_MCP_CATALOG_BUDGET_BYTES:
        from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

        for idx, t_idx, _ in sorted(ranked, key=lambda item: (item[1], item[0])):
            if idx in dropped or not _AGY_TOOL_PRIORITY_TIERS[t_idx].core:
                continue
            if compacted[idx] == originals[idx]:
                continue
            old_bytes = _json_size(_mcp_tool_schema_from_spec(compacted[idx]))
            candidate = copy.deepcopy(originals[idx])
            new_bytes = _json_size(_mcp_tool_schema_from_spec(candidate))
            if current_size + (new_bytes - old_bytes) <= _AGY_MCP_CATALOG_BUDGET_BYTES:
                compacted[idx] = candidate
                current_size += new_bytes - old_bytes
    return current_size


def _compact_tier(
    compacted: list[_JsonObject],
    tier_items: list[tuple[int, int]],
    *,
    current_size: int,
    dropped: set[int],
    remaining: int,
) -> tuple[int, int]:
    """Trim one tier's descriptions; drop back-to-front if still over budget.

    If eviction frees room for surviving tools in the same tier, restore their
    original descriptions and refit only the survivors so usable docs aren't
    discarded unnecessarily.
    """
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

    originals = {idx: copy.deepcopy(compacted[idx]) for idx, _ in tier_items}
    size = _trim_tier_descriptions([compacted[idx] for idx, _ in tier_items], current_size)
    if size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
        return size, remaining

    for idx, _ in sorted(tier_items, key=lambda item: (item[1], item[0]), reverse=True):
        if size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
            break
        tool_bytes = _json_size(_mcp_tool_schema_from_spec(compacted[idx]))
        dropped.add(idx)
        size -= tool_bytes + (1 if remaining > 1 else 0)
        remaining -= 1

    survivors = [idx for idx, _ in tier_items if idx not in dropped]
    if survivors and size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
        for idx in survivors:
            old_bytes = _json_size(_mcp_tool_schema_from_spec(compacted[idx]))
            compacted[idx] = originals[idx]
            new_bytes = _json_size(_mcp_tool_schema_from_spec(compacted[idx]))
            size += new_bytes - old_bytes
        if size > _AGY_MCP_CATALOG_BUDGET_BYTES:
            size = _trim_tier_descriptions([compacted[idx] for idx in survivors], size)
    return size, remaining


def _description_free_size(tool: _JsonObject) -> int:
    """Return compact JSON byte length of *tool* with all schema/tool descriptions emptied."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

    stripped = copy.deepcopy(tool)
    if isinstance(stripped.get("description"), str):
        stripped["description"] = ""
    for node in _schema_description_nodes(stripped.get("parameters")):
        node["description"] = ""
    return _json_size(_mcp_tool_schema_from_spec(stripped))


def _drop_individually_unfit(
    compacted: list[_JsonObject],
    *,
    current_size: int,
    dropped: set[int],
    remaining: int,
) -> tuple[int, int]:
    """Drop tools whose stripped schema alone exceeds the catalog budget."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

    # Wrapper overhead for a single-element tools array is ``{"tools":[...]}`` (12 bytes).
    max_tool_bytes = _AGY_MCP_CATALOG_BUDGET_BYTES - _json_size({"tools": []})
    for idx, tool in enumerate(compacted):
        if idx in dropped:
            continue
        if _description_free_size(tool) > max_tool_bytes:
            tool_bytes = _json_size(_mcp_tool_schema_from_spec(tool))
            dropped.add(idx)
            current_size -= tool_bytes + (1 if remaining > 1 else 0)
            remaining -= 1
    return current_size, remaining


def _fit_agy_mcp_catalog(tools: list[_JsonObject]) -> list[_JsonObject]:
    """Fit the advertisement to agy's budget, preserving required sys_* tools."""
    from omnigent.harnesses.claude_native.bridge import _mcp_tool_schema_from_spec

    size = _json_size({"tools": [_mcp_tool_schema_from_spec(tool) for tool in tools]})
    if size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
        return tools

    compacted = copy.deepcopy(tools)
    ranked = [(idx, *_classify_agy_tool(tool.get("name"))) for idx, tool in enumerate(compacted)]
    dropped: set[int] = set()
    remaining = len(compacted)

    # First drop tools that cannot fit even alone with empty descriptions, so one
    # irreducible schema never forces eviction of smaller usable tools.
    size, remaining = _drop_individually_unfit(
        compacted,
        current_size=size,
        dropped=dropped,
        remaining=remaining,
    )

    # Next trim external MCP, non-required prose, and low-priority required parameter
    # prose, then drop optional settings tiers before trimming required tool descriptions.
    size = _fit_descriptions_for_retained(
        compacted, ranked, dropped, size, originals=tools, trim_required_regular=False
    )
    for tier_index in range(len(_AGY_TOOL_PRIORITY_TIERS) - 1, -1, -1):
        tier = _AGY_TOOL_PRIORITY_TIERS[tier_index]
        if not tier.optional or size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
            continue
        tier_items = [
            (idx, pat_idx)
            for idx, t_idx, pat_idx in ranked
            if t_idx == tier_index and idx not in dropped
        ]
        if tier_items:
            size, remaining = _compact_tier(
                compacted,
                tier_items,
                current_size=size,
                dropped=dropped,
                remaining=remaining,
            )

    if size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        size = _fit_descriptions_for_retained(compacted, ranked, dropped, size, originals=tools)

    # If still over budget, drop remaining non-core tiers lowest-priority first.
    for tier_index in range(len(_AGY_TOOL_PRIORITY_TIERS) - 1, -1, -1):
        tier = _AGY_TOOL_PRIORITY_TIERS[tier_index]
        if tier.core or tier.optional or size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
            continue
        tier_items = [
            (idx, pat_idx)
            for idx, t_idx, pat_idx in ranked
            if t_idx == tier_index and idx not in dropped
        ]
        if not tier_items:
            continue
        size, remaining = _compact_tier(
            compacted,
            tier_items,
            current_size=size,
            dropped=dropped,
            remaining=remaining,
        )

    # Core overflow: deep-trim required tiers, then drop lowest required tiers back-to-front.
    if size > _AGY_MCP_CATALOG_BUDGET_BYTES:
        size = _fit_descriptions_for_retained(
            compacted, ranked, dropped, size, originals=tools, allow_deep_trim=True
        )
        if size > _AGY_MCP_CATALOG_BUDGET_BYTES:
            core_drop_order = sorted(
                (
                    (t_idx, pat_idx, idx)
                    for idx, t_idx, pat_idx in ranked
                    if _AGY_TOOL_PRIORITY_TIERS[t_idx].core and idx not in dropped
                ),
                reverse=True,
            )
            for _, _, idx in core_drop_order:
                if size <= _AGY_MCP_CATALOG_BUDGET_BYTES:
                    break
                tool_bytes = _json_size(_mcp_tool_schema_from_spec(compacted[idx]))
                dropped.add(idx)
                size -= tool_bytes + (1 if remaining > 1 else 0)
                remaining -= 1

    # Whenever eviction freed space, restore original descriptions on all survivors
    # and refit only the surviving set so required tools get first use of freed bytes.
    if dropped:
        retained_indices = [idx for idx in range(len(tools)) if idx not in dropped]
        if retained_indices:
            for idx in retained_indices:
                compacted[idx] = copy.deepcopy(tools[idx])
            size = _json_size(
                {"tools": [_mcp_tool_schema_from_spec(compacted[idx]) for idx in retained_indices]}
            )
            if size > _AGY_MCP_CATALOG_BUDGET_BYTES:
                size = _fit_descriptions_for_retained(
                    compacted, ranked, dropped, size, originals=tools, allow_deep_trim=True
                )

    kept_indexed = [(idx, tool) for idx, tool in enumerate(compacted) if idx not in dropped]
    kept = [tool for _, tool in kept_indexed]
    trimmed_names = [str(tool.get("name", "")) for idx, tool in kept_indexed if tool != tools[idx]]
    dropped_names = [str(tools[idx].get("name", "")) for idx in sorted(dropped)]
    if trimmed_names or dropped_names:
        logger.info(
            "agy MCP catalog compacted to %d bytes (kept %d/%d; trimmed %d: %s; dropped %d: %s)",
            size,
            len(kept),
            len(tools),
            len(trimmed_names),
            ", ".join(trimmed_names) if trimmed_names else "none",
            len(dropped_names),
            ", ".join(dropped_names) if dropped_names else "none",
        )
    dropped_required_names = [
        str(tools[idx].get("name", ""))
        for idx, t_idx, _ in ranked
        if idx in dropped and _AGY_TOOL_PRIORITY_TIERS[t_idx].core
    ]
    if dropped_required_names:
        logger.warning(
            "agy MCP catalog dropped %d required tool(s) over budget (%d bytes): %s",
            len(dropped_required_names),
            _AGY_MCP_CATALOG_BUDGET_BYTES,
            ", ".join(dropped_required_names),
        )
    if not kept and tools:
        logger.warning(
            "agy MCP catalog dropped all %d tool(s); no single tool fits the %d-byte budget",
            len(tools),
            _AGY_MCP_CATALOG_BUDGET_BYTES,
        )
    return kept


# Bound the per-turn control-socket POST so an unresponsive serve-mcp process
# cannot stall the turn for bridge.py's full 10-second socket timeout.
_TOOLS_CHANGED_AWAIT_TIMEOUT_S = 2.0


def _meta_exposure_enabled(compact_for_agy: bool) -> bool:
    return compact_for_agy and os.environ.get(_ENV_TOOL_EXPOSURE, "").strip().lower() != "legacy"


def _prepare_tools(tools: list[_JsonObject], *, compact_for_agy: bool) -> list[_JsonObject]:
    if _meta_exposure_enabled(compact_for_agy):
        return list(tools)
    return _fit_agy_mcp_catalog(tools) if compact_for_agy else list(tools)


def _advertised_tools(tools: list[_JsonObject], *, compact_for_agy: bool) -> list[_JsonObject]:
    """Return the session's fixed advertisement from the prepared allowed catalog."""
    if not _meta_exposure_enabled(compact_for_agy):
        return tools
    core, deferred = split_catalog(tools, CORE_TOOLS)
    return [*core, *meta_tool_schemas(deferred)]


def _tools_fingerprint(tools: list[_JsonObject]) -> str:
    from omnigent.harnesses.claude_native.bridge import _normalize_relay_tool_specs

    return json.dumps(
        _normalize_relay_tool_specs(tools),
        sort_keys=True,
        separators=(",", ":"),
    )


def _mcp_enabled() -> bool:
    return os.environ.get(_ENV_KILL_SWITCH, "1").strip().lower() not in ("0", "false", "no")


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
        self._published_tools_json: str | None = None
        self._published_allowed_tools_json: str | None = None
        self._published_tool_names: frozenset[str] | None = None
        self._published_allowed_tool_names: frozenset[str] | None = None
        self._meta_exposure: bool = False
        self._notification_pending: bool = False
        self._notification_seq: int = 0

    @property
    def advertised_tool_names(self) -> frozenset[str] | None:
        """Tool names currently published in the live relay, or ``None`` if inactive."""
        return self._published_tool_names

    @property
    def allowed_tool_names(self) -> frozenset[str] | None:
        """Full live dispatch catalog used to validate an inner call."""
        return self._published_allowed_tool_names

    @property
    def meta_exposure_enabled(self) -> bool:
        """Whether this relay was started with the meta pair, not a same-named real tool."""
        return self._meta_exposure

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

        Starts the relay once (cached thereafter) — even when the initial tool
        list is empty, so later turns can populate it — and refreshes its
        advertised tools whenever called again for a replacement session.
        Returns ``[]`` without caching when ``tool_executor`` is not wired yet,
        so a later turn can retry; caches ``[]`` when disabled or on failure so
        it isn't retried every turn.

        :param tools: Omnigent tool schemas to advertise (each ``{"name", …}``).
        :param tool_executor: The adapter-injected ``_tool_executor`` bridge, or
            ``None`` (standalone / unit tests) → no relay.
        :param loop: The running event loop (owns ``tool_executor``).
        :param enabled: Per-executor enable (ANDed with the global kill switch).
        :param compact_for_agy: Fit tool descriptions to agy's MCP catalog budget.
        """
        if self._acp_servers is not None:
            if self._relay is not None and tool_executor is not None:
                try:
                    self._update_relay_tools(
                        tools=tools,
                        tool_executor=tool_executor,
                        compact_for_agy=compact_for_agy,
                    )
                    # A new session/new spawns a fresh serve-mcp that reads tool_relay.json.
                    self._notification_pending = False
                except Exception as exc:  # noqa: BLE001 — MCP refresh is additive; never break a turn
                    logger.warning(
                        "acp[%s] Omnigent MCP relay refresh before session/new failed: %s",
                        self._label,
                        exc,
                    )
            return self._acp_servers
        if not enabled or not _mcp_enabled():
            self._acp_servers = []
            return []
        if tool_executor is None:
            return []  # not ready — retry on a later turn, don't cache
        try:
            from omnigent.harnesses.claude_native.bridge import (
                build_mcp_config,
                prepare_acp_mcp_bridge_dir,
                start_tool_relay,
            )

            prepared = _prepare_tools(tools, compact_for_agy=compact_for_agy)
            advertised = _advertised_tools(prepared, compact_for_agy=compact_for_agy)
            # Secure per-relay bridge dir under the allow-listed ACP-MCP root,
            # carrying a token-only bridge.json → serve-mcp serves ONLY the relay
            # tools (no raw sys_os_* fs tools; the ACP agent owns those).
            self._bridge_dir = prepare_acp_mcp_bridge_dir()
            self._relay = start_tool_relay(
                bridge_dir=self._bridge_dir,
                tools=prepared,
                tool_executor=tool_executor,
                loop=loop,
                meta_exposure=_meta_exposure_enabled(compact_for_agy),
            )
            self._published_tools_json = _tools_fingerprint(advertised)
            self._published_allowed_tools_json = _tools_fingerprint(prepared)
            self._published_tool_names = frozenset(
                name for spec in advertised if isinstance((name := spec.get("name")), str) and name
            )
            self._published_allowed_tool_names = frozenset(
                name for spec in prepared if isinstance((name := spec.get("name")), str) and name
            )
            self._meta_exposure = _meta_exposure_enabled(compact_for_agy)
            self._notification_pending = False
            self._notification_seq += 1
            self._acp_servers = _to_acp_mcp_servers(build_mcp_config(self._bridge_dir))
            logger.info(
                "acp[%s] Omnigent MCP relay ready (%d builtin tools bridged)",
                self._label,
                len(advertised),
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

    def _update_relay_tools(
        self,
        *,
        tools: list[_JsonObject],
        tool_executor: ToolExecutor,
        compact_for_agy: bool = False,
    ) -> bool:
        """Update the live relay if schemas changed; return True if schemas changed."""
        if self._relay is None:
            return False
        prepared = _prepare_tools(tools, compact_for_agy=compact_for_agy)
        allowed_fingerprint = _tools_fingerprint(prepared)
        if allowed_fingerprint == self._published_allowed_tools_json:
            return False
        meta_exposure = _meta_exposure_enabled(compact_for_agy)
        advertised: list[_JsonObject] = []
        if meta_exposure:
            advertised_fingerprint = self._published_tools_json
            advertised_changed = False
        else:
            advertised = _advertised_tools(prepared, compact_for_agy=compact_for_agy)
            advertised_fingerprint = _tools_fingerprint(advertised)
            advertised_changed = advertised_fingerprint != self._published_tools_json
        self._relay.update_tools(
            prepared,
            tool_executor,
            meta_exposure=meta_exposure,
        )
        self._published_tools_json = advertised_fingerprint
        self._published_allowed_tools_json = allowed_fingerprint
        self._published_allowed_tool_names = frozenset(
            name for spec in prepared if isinstance((name := spec.get("name")), str) and name
        )
        if not meta_exposure:
            self._published_tool_names = frozenset(
                name for spec in advertised if isinstance((name := spec.get("name")), str) and name
            )
        self._meta_exposure = meta_exposure
        return advertised_changed

    def _notify_tools_changed(self, bridge_dir: Path) -> bool:
        from omnigent.harnesses.claude_native.bridge import post_tools_changed

        try:
            post_tools_changed(bridge_dir, timeout_s=0.0)
        except (RuntimeError, OSError) as exc:
            logger.debug(
                "acp[%s] tools-changed notification skipped (bridge server not ready): %s",
                self._label,
                exc,
            )
            return False
        return True

    async def sync_tools(
        self,
        *,
        tools: list[_JsonObject],
        tool_executor: ToolExecutor | None,
        compact_for_agy: bool = False,
    ) -> None:
        """Sync the running relay to this turn's tool list and notify ``serve-mcp`` on change.

        Retries a previously missed notification on subsequent turns even when
        the tool list is unchanged. Never raises: refresh failures are logged
        and leave the turn unaffected.
        """
        if self._relay is None or self._bridge_dir is None or tool_executor is None:
            return
        try:
            tools_changed = self._update_relay_tools(
                tools=tools,
                tool_executor=tool_executor,
                compact_for_agy=compact_for_agy,
            )
            if tools_changed and not _meta_exposure_enabled(compact_for_agy):
                self._notification_pending = True
            if not self._notification_pending:
                return
            self._notification_seq += 1
            notify_seq = self._notification_seq
            bridge_dir = self._bridge_dir
            try:
                delivered = await asyncio.wait_for(
                    asyncio.to_thread(self._notify_tools_changed, bridge_dir),
                    timeout=_TOOLS_CHANGED_AWAIT_TIMEOUT_S,
                )
            except TimeoutError:
                logger.debug(
                    "acp[%s] tools-changed notification timed out after %.1fs; will retry",
                    self._label,
                    _TOOLS_CHANGED_AWAIT_TIMEOUT_S,
                )
                delivered = False
            if delivered and self._notification_seq == notify_seq:
                self._notification_pending = False
            if tools_changed:
                logger.info(
                    "acp[%s] Omnigent MCP relay refreshed (%d builtin tools bridged)",
                    self._label,
                    len(self._published_tool_names or ()),
                )
        except Exception as exc:  # noqa: BLE001 — MCP refresh is additive; never break a turn
            self._notification_pending = not _meta_exposure_enabled(compact_for_agy)
            self._notification_seq += 1
            logger.warning(
                "acp[%s] Omnigent MCP relay refresh failed: %s",
                self._label,
                exc,
            )

    def close(self) -> None:
        """Tear down the relay HTTP server and remove the bridge dir."""
        self._cleanup()
        self._acp_servers = None

    def _cleanup(self) -> None:
        if self._relay is not None:
            with contextlib.suppress(Exception):
                self._relay.close()
            self._relay = None
        if self._bridge_dir is not None:
            shutil.rmtree(self._bridge_dir, ignore_errors=True)
            self._bridge_dir = None
        self._published_tools_json = None
        self._published_allowed_tools_json = None
        self._published_tool_names = None
        self._published_allowed_tool_names = None
        self._meta_exposure = False
        self._notification_pending = False
        self._notification_seq += 1
