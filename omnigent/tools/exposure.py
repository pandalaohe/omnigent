"""Select the small eager tool catalog shared by deferred-exposure harnesses."""

from __future__ import annotations

from collections.abc import Sequence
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
