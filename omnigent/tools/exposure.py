"""Select and search the catalogs used by deferred-exposure harnesses."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypeAlias

ToolSchema: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

# These tools must be available on turn 1 without a lookup.  ``load_skill`` is
# deliberately absent: its description embeds an unbounded list of skill names.
CORE_TOOLS: frozenset[str] = frozenset(
    {
        "ask_user_async",
        "sys_approval_answer",
        "sys_read_inbox",
        "sys_session_rename",
    }
)
CORE_MAX_BYTES = 6_000

SEARCH_TOOL = "search_tools"
CALL_TOOL = "call_tool"
_META_TOOLS = frozenset({SEARCH_TOOL, CALL_TOOL})
_MAX_SEARCH_RESULTS = 20
_WORD = re.compile(r"[a-z0-9]+")


def split_catalog(
    schemas: Sequence[ToolSchema], core: frozenset[str]
) -> tuple[list[ToolSchema], list[ToolSchema]]:
    """Return ``(core, deferred)`` tool schemas, preserving order in each list."""
    eager: list[ToolSchema] = []
    deferred: list[ToolSchema] = []
    for schema in schemas:
        if schema.get("name") in core:
            eager.append(schema)
        else:
            deferred.append(schema)
    return eager, deferred


def _tool_group(schema: ToolSchema) -> str:
    name = schema.get("name")
    if not isinstance(name, str) or not name:
        return "other"
    if "__" in name:
        return name.split("__", 1)[0]
    parts = name.split("_")
    return "_".join(parts[:2]) if parts[0] == "sys" and len(parts) > 1 else parts[0]


def _group_index(deferred: Sequence[ToolSchema]) -> str:
    groups: dict[str, list[str]] = {}
    for schema in deferred:
        name = schema.get("name")
        if isinstance(name, str) and name:
            groups.setdefault(_tool_group(schema), []).append(name)
    return "; ".join(f"{group}: {', '.join(groups[group])}" for group in sorted(groups))


def meta_tool_schemas(deferred: Sequence[ToolSchema]) -> list[ToolSchema]:
    """Build the search/call pair, indexing only the current deferred catalog."""
    index = _group_index(deferred) or "(none)"
    return [
        {
            "name": SEARCH_TOOL,
            "description": (
                "Find deferred Omnigent tools by name, parameter, description, or server group. "
                "Returns full descriptions and input schemas. Use call_tool to execute a match; "
                "when you already know a tool's name, call it directly without searching. "
                f"Available groups (group: tools): {index}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Words from the tool name, parameter, description, or group."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum matches to return (1-20).",
                        "default": 8,
                        "minimum": 1,
                        "maximum": _MAX_SEARCH_RESULTS,
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": CALL_TOOL,
            "description": (
                "Execute any tool in the live allowed Omnigent catalog by name, whether core or "
                "deferred. Use search_tools first when the name or schema is unknown; "
                "no search is "
                "needed for a known name. Meta tool names cannot be nested."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Exact inner tool name.",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "Arguments for the inner tool.",
                    },
                },
                "required": ["name"],
            },
        },
    ]


def _words(value: object) -> set[str]:
    return set(_WORD.findall(value.lower())) if isinstance(value, str) else set()


def _parameter_words(schema: object) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    words: set[str] = set()
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, child in properties.items():
            words.update(_words(name))
            words.update(_parameter_words(child))
    for keyword in ("items", "additionalProperties"):
        words.update(_parameter_words(schema.get(keyword)))
    for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
        children = schema.get(keyword)
        if isinstance(children, list):
            for child in children:
                words.update(_parameter_words(child))
    return words


def search_catalog(deferred: Sequence[ToolSchema], query: str, limit: int = 8) -> list[ToolSchema]:
    """Rank deferred tools lexically, retaining catalog order for equal scores."""
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= _MAX_SEARCH_RESULTS
    ):
        raise ValueError(f"limit must be an integer from 1 to {_MAX_SEARCH_RESULTS}")
    if not isinstance(query, str) or not query.strip():
        return []

    trimmed_query = query.strip().lower()
    normalized_query = "_".join(_WORD.findall(trimmed_query))
    query_words = _words(query)
    ranked: list[tuple[int, int, ToolSchema]] = []
    for position, schema in enumerate(deferred):
        name = schema.get("name")
        if not isinstance(name, str) or not name:
            continue
        if trimmed_query == name.lower():
            score = 101_000
        elif normalized_query == name.lower():
            score = 100_000
        elif (
            not query_words
            and trimmed_query
            in (
                f"{name} {schema.get('description', '')} {_tool_group(schema)} "
                f"{schema.get('parameters', '')}"
            ).lower()
        ):
            score = 25
        else:
            name_words = _words(name)
            parameter_words = _parameter_words(schema.get("parameters"))
            description_words = _words(schema.get("description"))
            group_words = _words(_tool_group(schema))
            score = (
                100 * len(query_words & name_words)
                + 40 * len(query_words & parameter_words)
                + 20 * len(query_words & group_words)
                + 10 * len(query_words & description_words)
            )
            if query_words and query_words <= (name_words | description_words):
                score += 50
        if score:
            ranked.append((score, position, schema))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [schema for _, _, schema in ranked[:limit]]


def unwrap_meta_call(
    name: str, arguments: Mapping[str, object]
) -> tuple[str, Mapping[str, object]]:
    """Unwrap ``call_tool``; pass every other tool call through unchanged."""
    if name != CALL_TOOL:
        return name, arguments
    if not isinstance(arguments, Mapping):
        raise ValueError("call_tool arguments must be an object")
    inner_name = arguments.get("name")
    if not isinstance(inner_name, str) or not inner_name:
        raise ValueError("call_tool requires a non-empty inner tool name")
    if inner_name in _META_TOOLS:
        raise ValueError(f"meta tool {inner_name!r} cannot be nested")
    inner_arguments = arguments.get("arguments", {})
    if not isinstance(inner_arguments, Mapping):
        raise ValueError("call_tool inner arguments must be an object")
    return inner_name, inner_arguments
