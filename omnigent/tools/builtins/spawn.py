"""Spawn and check tools for sub-agent lifecycle management.

SpawnTool launches sub-agents as independent tasks via the
TaskStore interface. CheckSubAgentsTool returns their current
status without blocking. CancelSubAgentTool stops a running
sub-agent. See designs/STEERABLE_SUBAGENTS.md for the full design.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from omnigent.entities import (
    Conversation,
    ConversationItem,
)
from omnigent.errors import StaleCursorError
from omnigent.runtime.prompt import SUBAGENT_WAKE_NOTICE_SHAPE
from omnigent.spec import AgentSpec
from omnigent.stores import ConversationStore
from omnigent.tools.base import Tool, ToolContext
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.session_lifecycle import (
    CLOSED_LABEL_KEY,
    CLOSED_LABEL_VALUE,
    CLOSED_TITLE_INFIX,
    is_session_closed,
)

# Maximum number of recent conversation items to include in
# check_sub_agents activity for non-completed sub-agents.

# Maximum characters per content field in activity items.
# Longer content is truncated with a " [truncated]" suffix.
# Enough to capture a meaningful tool call or result (e.g. a
# code snippet, search output, or structured JSON arguments)
# without bloating the parent's prompt. At 5 items × 2000 chars
# the activity section is bounded to ~10k chars.
_ACTIVITY_MAX_CHARS = 2000

# sys_session_get_history bounds. ``tail_items`` defaults to 10 (more
# context than ``check_task``'s 5 because peek is invoked
# explicitly by the LLM rather than auto-injected on a poll).
# Whole-response size is capped in UTF-8 bytes (not characters) so
# CJK transcripts (~3 bytes, ~1 token/char) stay under caller MCP
# payload limits; callers page older items with ``before_item`` and
# long fields with ``content_offset_chars``.
_HISTORY_DEFAULT_TAIL = 10
_HISTORY_MAX_TAIL = 50
_HISTORY_MAX_TOTAL_BYTES = 30_000
_HISTORY_MAX_TOTAL_CHARS = _HISTORY_MAX_TOTAL_BYTES

_HistoryItemT = TypeVar("_HistoryItemT")

# sys_session_close still rewrites the stored title internally to free
# the DB's ``(parent_conversation_id, title)`` unique slot. API display
# paths strip this marker and expose ``omnigent.closed=true`` instead.
_CLOSED_TITLE_INFIX = CLOSED_TITLE_INFIX


class SysSessionSendTool(Tool):
    """
    Send a message to a named sub-agent — auto-create-or-continue.

    Sub-agent sessions are separate Omnigent agent sessions (own
    conversation, visible in the session tree) — distinct from any
    built-in subagent/Task tool the wrapping harness provides.

    Two addressing modes:

    - **Named** — pass ``(agent, title)``. The first call with a
      pair creates the child conversation and starts a turn;
      subsequent calls with the same pair continue it (the
      sub-agent sees its full prior history plus the new ``args``).
    - **By session id** — pass ``session_id`` to post to an
      **existing** child session (e.g. one returned by
      ``sys_session_create``). This is a child-only write: the
      target must be a direct child of the caller
      (``parent_session_id == caller``), so an orchestrator can
      only drive sessions inside its own subtree.

    Exactly one of ``(agent + title)`` or ``session_id`` must be
    given, always with ``args``.

    Returns a JSON handle in the same shape as
    :class:`omnigent.runtime.workflow._AsyncToolHandle`:
    ``{task_id, kind: "sub_agent", agent, title, conversation_id,
    status, message}``. The result auto-delivers via the unified
    ``async_work_complete`` topic; the LLM can abort with
    ``sys_cancel_task`` if it wants to stop early.

    Errors:

    - ``unknown sub-agent type`` — ``agent`` is not one of the
      declared sub-agent names.
    - a send to a child that is *still starting* its turn is refused
      with a transient "still starting … retry" message — retry once it
      is running. A send to a child whose turn is already running is not
      refused: it is delivered as a tracked continuation (see the
      concurrency note in :meth:`description`).
    - ``model`` / ``reasoning_effort`` rejections — these optional
      overrides are create-time-only and must be supported by the
      resolved child harness; invalid or continuation-time values fail loud.

    There is no ``name_already_exists`` error in this merged tool
    — a pre-existing ``(agent, title)`` is the expected case
    (continuation), not a conflict. To force a fresh child for
    the same logical title, call :class:`SysSessionCloseTool`
    first to tombstone the existing one.

    :param sub_specs: Name-to-AgentSpec mapping for available
        sub-agents, e.g. ``{"researcher": AgentSpec(...)}``.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_send"``."""
        return "sys_session_send"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Send a message to a sub-agent session. Sub-agent sessions "
            "are separate Omnigent agent sessions (own conversation, "
            "visible in the session tree) — distinct from any built-in "
            "subagent/Task tool your harness provides. Two modes: pass "
            "(agent, title) to spawn-or-continue a named sub-agent (the "
            "first call with a pair creates it, later calls continue "
            "it); or pass session_id to post to an existing child "
            "session you created (e.g. via sys_session_create) — this "
            "is confined to your direct children. Provide exactly one "
            "of (agent + title) or session_id, always with args. "
            "Returns the child's output when its turn completes. To run "
            "multiple sessions in parallel, emit multiple "
            "sys_session_send tool_calls in the same response with a "
            "distinct task-based title for each independent session — "
            "they dispatch concurrently. Reusing a title continues the "
            "same session rather than starting a second concurrent turn: if "
            "its turn is idle this starts a new turn; if a turn is still "
            "running the message is delivered into that turn and consumed at "
            "its next step boundary (so you can nudge a running sub-agent), "
            "but a turn wedged inside a single long-running step won't see it "
            "until it yields — cancel with sys_cancel_task if you need to "
            "stop such a turn. Pass delivery='queue' to always run as the "
            "next turn (never inject mid-turn), or delivery='steer' to inject "
            "only into an active running turn (refused with a reason when it "
            "cannot be honoured); omit delivery for default behaviour. "
            "Either way the reply arrives once via "
            "sys_read_inbox; don't resend to await it. "
            "To attach previously-uploaded files, "
            "pass their file ids via the object args form's 'file_ids' "
            "list on the first named (agent, title) send only; file_ids "
            "cannot be used with session_id or when continuing an existing "
            "named session. When a dispatched child finishes, the Omnigent "
            f"runtime posts `{SUBAGENT_WAKE_NOTICE_SHAPE}` into this session "
            "as a new message, starting a turn for you if you are idle. That "
            "notice comes from the runtime, not from a person; respond by "
            "calling sys_read_inbox to collect the result. "
            "By-session-id mode addresses an existing child, or — when peer "
            "messaging is enabled on this server — any session you own that "
            "appears in sys_session_list (peer message: the receiver sees it "
            "labelled as coming from your session, not from its user)."
        )

    def __init__(
        self,
        sub_specs: dict[str, AgentSpec],
        *,
        peer_enabled: bool = False,
    ) -> None:
        """
        Initialize with the agent's available sub-agent specs.

        :param sub_specs: Name-to-AgentSpec mapping, e.g.
            ``{"researcher": AgentSpec(...)}``.
        :param peer_enabled: Advertise peer sends in the by-id schema
            variant (empty ``sub_specs`` only).
        """
        self._sub_specs = sub_specs
        self._peer_enabled = peer_enabled

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema with dynamic ``agent`` enum.

        The ``agent`` enum is the list of sub-agent names the
        parent declares; the LLM can only dispatch declared
        types.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return _build_sys_session_send_schema(self._sub_specs, peer_enabled=self._peer_enabled)


def _spec_opts_into_harness_override(spec: Any) -> bool:
    """
    Return ``True`` if a sub-agent spec opts into the ``args.harness`` override.

    The override is allowlist-gated (design D.4): a sub-agent advertises it
    only when its ``executor.config.allowed_harnesses`` declares a non-empty
    allowlist. This mirrors the dispatch-side opt-in read in
    ``omnigent/runner/tool_dispatch.py`` (``_subagent_allowed_harnesses``) so
    the schema gate and the runtime guard agree on what "opted in" means.
    Specs without the opt-in keep the base ``{input, purpose, model}`` args
    contract.

    :param spec: A sub-agent :class:`AgentSpec` (or structural equivalent).
    :returns: ``True`` when the spec declares a non-empty allowlist.
    """
    executor = getattr(spec, "executor", None)
    config = getattr(executor, "config", None)
    if isinstance(config, dict):
        raw_allowed: Any = config.get("allowed_harnesses")
    elif config is not None:
        raw_allowed = getattr(config, "allowed_harnesses", None)
    else:
        raw_allowed = None
    if not isinstance(raw_allowed, (list, tuple, set, frozenset)):
        return False
    return any(isinstance(entry, str) and entry for entry in raw_allowed)


def _build_sys_session_send_schema(
    sub_specs: dict[str, AgentSpec],
    *,
    peer_enabled: bool = False,
) -> dict[str, Any]:
    """
    Build the OpenAI function schema for ``sys_session_send``.

    The ``agent`` parameter's enum is dynamic — derived from the
    keys of ``sub_specs`` so the LLM only sees the sub-agents
    the parent agent actually declares. When ``sub_specs`` is
    empty (the agent declares no sub-agents), the named-mode
    ``agent`` / ``title`` parameters are omitted entirely and the
    schema advertises the ``session_id`` mode only — an empty
    enum would be both unusable and invalid for some providers.

    :param sub_specs: Name-to-AgentSpec mapping; may be empty.
    :param peer_enabled: When ``True`` the by-id description advertises
        peer sends to any owned session, not just direct children.
    :returns: OpenAI function-format schema dict.
    """
    named_mode_properties: dict[str, Any] = {}
    if sub_specs:
        type_enum = sorted(sub_specs.keys())
        type_descriptions = {
            name: (spec.description or f"Sub-agent {name!r}.") for name, spec in sub_specs.items()
        }
        type_desc_text = "\n".join(f"  {name}: {desc}" for name, desc in type_descriptions.items())
        named_mode_properties = {
            "agent": {
                "type": "string",
                "enum": type_enum,
                "description": (
                    "Named mode: the sub-agent type to "
                    "spawn-or-continue. Must be one of the "
                    "declared sub-agent names. Pair with "
                    "'title'; omit when using 'session_id'. "
                    f"Available types:\n{type_desc_text}"
                ),
            },
            "title": {
                "type": "string",
                "description": (
                    "Named mode: optional task-based title for the "
                    "sub-agent session (e.g. 'auth' or 'payments'). "
                    "Reusing the same (agent, title) pair continues "
                    "the existing session. When omitted, a structured "
                    "name (e.g. 'researcher-1') is auto-assigned. "
                    "Pair with 'agent'; omit when using 'session_id'."
                ),
            },
        }
    description = (
        SysSessionSendTool.description()
        if sub_specs
        else (
            "Send a message to an existing session by session_id: a direct "
            "child session you created (e.g. via sys_session_create), or — "
            "when peer messaging is enabled on this server — any session "
            "you own that appears in sys_session_list (peer message: the "
            "receiver sees it labelled as coming from your session, not "
            "from its user). Child sessions are separate Omnigent agent "
            "sessions (own conversation, visible in the session tree) — not "
            "your harness's built-in subagent/Task tool, which remains the "
            "right choice for quick in-context delegation. "
            "Returns the child's output when its turn completes, or the peer "
            "disposition with an optional reply. To run multiple sessions "
            "in parallel, emit multiple sys_session_send tool_calls in "
            "the same response — they dispatch concurrently."
            if peer_enabled
            else (
                "Send a message to an existing child session you created "
                "(e.g. via sys_session_create), identified by session_id. "
                "Child sessions are separate Omnigent agent sessions (own "
                "conversation, visible in the session tree) — not your "
                "harness's built-in subagent/Task tool, which remains the "
                "right choice for quick in-context delegation. "
                "Confined to your direct children. Returns the child's "
                "output when its turn completes. To run multiple sessions "
                "in parallel, emit multiple sys_session_send tool_calls in "
                "the same response — they dispatch concurrently."
            )
        )
    )
    description += (
        " May be refused by the session restriction setting when the target is archived."
    )
    # ``args.harness`` is allowlist-gated (design D.4): advertise it only when
    # at least one declared sub-agent opts in via
    # ``executor.config.allowed_harnesses``. Specs without the opt-in keep the
    # base {input, purpose, model} args object, so the orchestrator never sees a
    # harness knob it can't use. The dispatch-side guard in tool_dispatch.py
    # re-enforces the opt-in per child (and the server create route does too).
    harness_opt_in = any(_spec_opts_into_harness_override(spec) for spec in sub_specs.values())
    harness_property: dict[str, Any] = (
        {
            "harness": {
                "type": "string",
                "description": (
                    "Optional harness override for "
                    "this sub-agent session, e.g. "
                    "'opencode-native'. Applies only "
                    "when this send CREATES the "
                    "session AND the sub-agent spec "
                    "allowlists it via "
                    "executor.config.allowed_harnesses; "
                    "otherwise rejected. Omitted = the "
                    "sub-agent's declared harness."
                ),
            }
        }
        if harness_opt_in
        else {}
    )
    args_description = (
        (
            "The user-input message to send to the sub-agent. The sub-agent "
            "treats this as the first user turn in its conversation. Pass a "
            "plain string for the normal contract, or pass "
            "{input, purpose, model, harness, cost_budget} when a spec-level "
            "policy requires explicit dispatch metadata, a per-dispatch model "
            "override, an allowlisted harness override, or a per-subagent "
            "cost budget."
        )
        if harness_opt_in
        else (
            "The user-input message to send to the sub-agent. The sub-agent "
            "treats this as the first user turn in its conversation. Pass a "
            "plain string for the normal contract, or pass "
            "{input, purpose, model, cost_budget} when a spec-level policy "
            "requires explicit dispatch metadata, a per-dispatch model "
            "override, or a per-subagent cost budget."
        )
    )
    return {
        "type": "function",
        "function": {
            "name": SysSessionSendTool.name(),
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    **named_mode_properties,
                    "session_id": {
                        "type": "string",
                        "description": (
                            "By-session-id mode: post to an existing "
                            "child session, or — when peer messaging is "
                            "enabled on this server — to any session you "
                            "own that appears in sys_session_list (peer "
                            "message: the receiver sees it labelled as "
                            "coming from your session, not from its user)."
                        ),
                    },
                    "correlation_id": {
                        "type": "string",
                        "maxLength": 64,
                        "description": (
                            "Optional id echoed in the peer envelope and "
                            "returned in the reply; use the same value "
                            "when replying."
                        ),
                    },
                    "wait_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": (
                            "Peer mode only: how long a message to an "
                            "offline / not-ready receiver may wait before "
                            "it fails; 0 = fail immediately; capped at your "
                            "undelivered-message lifetime setting (default 24 h)."
                        ),
                    },
                    "wait_for_reply_seconds": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 600,
                        "default": 0,
                        "description": (
                            "Peer mode only: block until the receiver "
                            "replies (matched by correlation_id / ref), "
                            "else return at once."
                        ),
                    },
                    "delivery": {
                        "type": "string",
                        "enum": ["queue", "steer"],
                        "description": (
                            "Optional delivery mode. 'queue': run as the next "
                            "turn (wait if a turn is running; never inject "
                            "mid-turn). 'steer': inject into the currently "
                            "running turn only — refused with a reason when "
                            "no turn is running, the harness cannot steer, or "
                            "input is blocked on a prompt/approval. Omit for "
                            "default behaviour."
                        ),
                    },
                    "args": {
                        "anyOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "input": {
                                        "type": "string",
                                        "description": (
                                            "The user-input message to send to the sub-agent."
                                        ),
                                    },
                                    "purpose": {
                                        "type": "string",
                                        "description": (
                                            "Optional dispatch metadata. "
                                            "Some agent specs use guardrails "
                                            "that require this field to "
                                            "classify headless helper work, "
                                            "e.g. 'implement', 'review', "
                                            "'explore', or 'search'."
                                        ),
                                    },
                                    "model": {
                                        "type": "string",
                                        "description": (
                                            "Optional model the sub-agent "
                                            "harness should run, e.g. a "
                                            "databricks-* endpoint name or "
                                            "a harness-native model id. "
                                            "Applies only when this send "
                                            "CREATES the sub-agent session; "
                                            "omitted = the harness default."
                                        ),
                                    },
                                    "reasoning_effort": {
                                        "type": "string",
                                        "enum": [
                                            "none",
                                            "minimal",
                                            "low",
                                            "medium",
                                            "high",
                                            "xhigh",
                                            "max",
                                            "ultra",
                                        ],
                                        "description": (
                                            "Optional reasoning level for the "
                                            "resolved sub-agent harness. Applies "
                                            "only when this send CREATES the "
                                            "session; unsupported harness/value "
                                            "combinations are rejected. Omitted = "
                                            "the harness or model default."
                                        ),
                                    },
                                    "file_ids": {
                                        "type": "array",
                                        "items": {"type": "string", "minLength": 1},
                                        "minItems": 1,
                                        "description": (
                                            "Optional list of file ids for "
                                            "files you previously uploaded. "
                                            "Accepted only on the first named "
                                            "(agent, title) send, when the "
                                            "sub-agent session is created. "
                                            "Cannot be used with session_id "
                                            "or when continuing an existing "
                                            "named session."
                                        ),
                                    },
                                    **harness_property,
                                    "cost_budget": {
                                        "type": "object",
                                        "properties": {
                                            "max_cost_usd": {
                                                "type": "number",
                                                "description": (
                                                    "Optional hard limit in USD. Once "
                                                    "subtree spend reaches it, the next "
                                                    "gate asks the user to approve "
                                                    "lifting the cap; work stays blocked "
                                                    "until they approve."
                                                ),
                                            },
                                            "ask_thresholds_usd": {
                                                "type": "array",
                                                "items": {"type": "number"},
                                                "description": (
                                                    "Optional soft warning checkpoints "
                                                    "in USD. The subagent asks for "
                                                    "approval the first time spend "
                                                    "crosses each threshold (each must "
                                                    "be < max_cost_usd if both are set)."
                                                ),
                                            },
                                        },
                                        "description": (
                                            "Optional per-subagent cost budget configuration "
                                            "with max_cost_usd (hard limit) and/or "
                                            "ask_thresholds_usd (soft checkpoints). At least "
                                            "one must be set. Applies only when this send "
                                            "creates the session; ignored on continuation sends."
                                        ),
                                    },
                                },
                                "required": ["input"],
                                "additionalProperties": False,
                            },
                        ],
                        "description": args_description,
                    },
                },
                # Only ``args`` is universally required; the
                # (agent + title) vs session_id mode split is
                # enforced in the runner handler (the schema can't
                # express "exactly one of two groups" portably across
                # providers).
                "required": ["args"],
                "additionalProperties": False,
            },
        },
    }


# ── Spawn implementation ──────────────────────────────


def _resolve_parent_conversation_id(ctx: ToolContext) -> str:
    """
    Return the conversation_id of the tool invocation's parent session.

    Phase 4: child sub-agent conversations point at their
    immediate parent (not the root). For nested sub-agents (a
    sub-agent calling sys_session_send), this returns the
    spawning sub-agent's own conversation, so
    ``sys_session_list`` from inside that sub-agent surfaces its
    own children rather than the root's.

    :param ctx: The tool execution context; ``ctx.conversation_id``
        is the canonical session identifier set by the workflow when
        dispatching tools.
    :returns: The conversation_id.
    :raises RuntimeError: If ``ctx.conversation_id`` is ``None`` —
        means the tool was invoked outside of an active workflow.
    """
    if ctx.conversation_id is None:
        raise RuntimeError(
            "spawn tools require a conversation_id in ToolContext — "
            "must run inside an active workflow"
        )
    return ctx.conversation_id


# ── Phase 4: continue helper (consumed by SysSessionSendTool) ──


# ── Phase 4: sys_session_list ──────────────────────────


class SysSessionListTool(Tool):
    """
    List sub-agents under this conversation, plus accessible sessions.

    Returns two views:

    - ``sub_agents`` — the named ``(agent, title)`` children (and, for
      a child caller, its parent/siblings) under this conversation. The
      LLM uses these to decide which pairs already exist (so a follow-up
      ``sys_session_send`` continues rather than spawns) and to grab each
      child's ``conversation_id`` for ``sys_session_get_history`` /
      ``sys_session_get_info`` / ``sys_session_close``.
    - ``sessions`` — a **global** view of the caller's own sessions
      (``visibility="mine"``, the UI sidebar's default), each with its
      status and runner connectivity. ``visibility="shared"`` lists
      sessions other users shared with the caller instead, and ``"all"``
      lists both; those rows carry ``owner``. An optional
      ``agent_name`` filter narrows this list. This powers
      orchestration: discovering sessions to inspect
      (``sys_agent_get`` / ``sys_session_get_info``) or drive
      (``sys_session_send`` by ``session_id``).

    Each global row carries project, workspace, last activity time and
    a last-message excerpt; ``sys_session_get_history`` reads a peer's
    full history.

    The global ``sessions`` view is populated only on the runner
    (REST) path, where the server enforces permissions; the in-process
    path returns ``sub_agents`` with an empty ``sessions`` list.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_list"``."""
        return "sys_session_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List sessions in two views. 'sub_agents': the named "
            "(agent, title) children under this conversation (and your "
            "parent/siblings) — use their conversation_id to read "
            "history, get info, or close. 'sessions': a global list of "
            "the sessions you own (visibility 'mine', the default), each with status, "
            "runner connectivity, creation-origin session id, project, workspace, "
            "last activity time and a last-message excerpt. Pass visibility 'shared' "
            "for sessions other users shared with you, or 'all' for both; those rows "
            "carry owner. Pass created_by_this_session=true to list the current session’s "
            "independent workers. Inspect via sys_agent_get / sys_session_get_info; read "
            "transcripts via sys_session_get_history or drive via sys_session_send "
            "by session_id. Pass agent_name to filter the global list, and "
            "archived='include' or 'only' to include or select archived sessions. "
            "include_archived remains an alias for archived='include'. The global list "
            "returns the newest 50 by default. When more remain, pass page.next_cursor "
            "as cursor. The sub_agents list stays complete."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict; an optional ``agent_name`` filter
            and pagination parameters.
        """
        return {
            "type": "function",
            "function": {
                "name": SysSessionListTool.name(),
                "description": SysSessionListTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project": {
                            "type": "string",
                            "description": (
                                'Filter global sessions by project name; "" lists unfiled '
                                "sessions. Sub_agents is unchanged."
                            ),
                        },
                        "agent_name": {
                            "type": "string",
                            "description": (
                                "Optional: filter the global 'sessions' "
                                "list to sessions whose bound agent has "
                                "this name, e.g. 'researcher'. Does not "
                                "affect the 'sub_agents' view."
                            ),
                        },
                        "visibility": {
                            "type": "string",
                            "enum": ["mine", "shared", "all"],
                            "description": (
                                "Optional: which sessions the global 'sessions' "
                                "view covers. 'mine' (default): sessions you own. "
                                "'shared': sessions other users shared with you. "
                                "'all': both. Does not affect 'sub_agents'."
                            ),
                        },
                        "include_archived": {
                            "type": "boolean",
                            "description": (
                                "Optional: also list archived sessions in the "
                                "global 'sessions' view; each row then carries "
                                "'archived'. Defaults to false."
                            ),
                        },
                        "created_by_this_session": {
                            "type": "boolean",
                            "description": (
                                "Optional: list only sessions this session started "
                                "(created_by_session_id is your session ID) in the "
                                "global 'sessions' view, in one call where possible; "
                                "sub_agents is then empty. Defaults to false."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "description": (
                                "Optional maximum rows returned from 'sessions'. Defaults to 50."
                            ),
                        },
                        "archived": {
                            "type": "string",
                            "enum": ["exclude", "include", "only"],
                            "description": (
                                "Optional: archived sessions in the global "
                                "'sessions' list — 'exclude' (default), "
                                "'include', or 'only'."
                            ),
                        },
                        "cursor": {
                            "type": "string",
                            "maxLength": 40000,
                            "description": (
                                "Opaque continuation cursor from a prior "
                                "sys_session_list result's page.next_cursor."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Return the named sub-agents under the caller's conversation.

        In-process path: returns the ``sub_agents`` children view with an
        empty ``sessions`` list — the global, permission-bounded session
        listing is only available on the runner (REST) path, which has
        the caller's identity and the server's permission checks (this
        path has neither). ``arguments`` is ignored here.

        :param arguments: Ignored on the in-process path (the global
            ``agent_name`` filter only applies to the REST ``sessions``
            view).
        :param ctx: Server-side execution context.
        :returns: JSON ``{"sub_agents": [{"agent": ..., "title": ...,
            "conversation_id": ...}, ...], "sessions": []}``.
        """
        del arguments
        from omnigent.runtime import get_conversation_store

        parent_conversation_id = _resolve_parent_conversation_id(ctx)
        conv_store = get_conversation_store()
        children = conv_store.list_conversations(
            kind="sub_agent",
            parent_conversation_id=parent_conversation_id,
            # 100 is a safe ceiling — agents that need more named
            # sub-agents than this are an antipattern; the LLM
            # would lose track regardless.
            limit=100,
        )
        result: list[dict[str, str]] = []
        for child in children.data:
            # Title is "<agent>:<title>" — split into the LLM-
            # friendly fields. Skip rows whose title doesn't
            # match the convention (defensive — Phase-3
            # anonymous spawns left None titles, but those have
            # NULL parent_conversation_id and won't appear in
            # this query at all). Also skip closed rows so they
            # never re-surface to the LLM.
            if child.title is None or ":" not in child.title:
                continue
            if is_session_closed(child.labels, child.title):
                continue
            sa_agent, _, sa_title = child.title.partition(":")
            result.append(
                {
                    "agent": sa_agent,
                    "title": sa_title,
                    "conversation_id": child.id,
                }
            )
        # ``sessions`` (the global, permission-bounded view) is empty on
        # the in-process path — it has no caller identity to scope by.
        # The runner (REST) path populates it via GET /v1/sessions.
        return json.dumps({"sub_agents": result, "sessions": []})


class SysSessionGetInfoTool(Tool):
    """
    Return one or many sessions' metadata snapshots (no transcript).

    A **global read**: resolves against any session the caller is
    permitted to access (bounded by the server's per-user permission
    model), not just the caller's spawn subtree. Reports lifecycle
    status, archived state, title, agent binding (id + name), runner binding and live
    connectivity, host and its reported harness readiness, reasoning effort,
    effective model, current permission mode, parent
    linkage, workspace / git branch, project, persisted last-activity time,
    outstanding approval prompts, cost, context usage, last error, archive
    state / reason, keep-warm state, and a last-message excerpt.

    Durations (``age_seconds``, ``idle_seconds``, ``running_seconds``) are
    computed on the server's clock, so a runner on another host can't skew
    them. ``running_since`` is the start of the current running period as
    the server observes status; for a claude-native session without its
    status file a quiet lull reads as idle and restarts it. Comparing
    ``running_since`` / ``last_activity_at`` across polls distinguishes a
    running session that is advancing from one that has stalled. With
    ``include_usage`` the metadata includes aggregate cost and tokens by
    model. For the conversation transcript, use
    ``sys_session_get_history`` instead. List rows carry project,
    workspace, last activity time and a last-message excerpt.

    ``session_id`` is optional — when omitted, the caller's own
    session is described. ``session_ids`` describes several sessions in one
    call (1..20, de-duplicated, input order kept) and returns
    ``{"sessions": [...]}`` with a per-item error for an unknown or
    inaccessible id.

    Runner-dispatched: the runner proxies ``GET /v1/sessions/{id}``
    (plus best-effort runner status, host readiness and project name lookups) and projects
    the result. Returns
    ``session_not_found`` when the id is unknown and ``access_denied``
    when the server refuses the read.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_get_info"``."""
        return "sys_session_get_info"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Return a session's metadata: lifecycle status, whether it is "
            "archived, title, "
            "agent binding (id/name), runner binding + connectivity, "
            "host + configured harness readiness, reasoning effort, model, "
            "permission_mode (the mode it is in now, named as "
            "sys_session_create's permission_mode names it; a mode that skips "
            "approval shows only if the session launched in it; null when its "
            "harness has no permission modes or the mode is unknown), "
            "parent session, workspace, project_id, project_name, "
            "persisted last-activity time, and outstanding approval "
            "prompts. Pass include_usage: true to add a usage object with "
            "cost so far (total_cost_usd) and token totals, overall and per "
            "model. Usage counts the session and the sub-agents it started; "
            "total_cost_usd is null when the session is unpriced or the "
            "server hides cost, and for some harnesses it is an estimate. "
            "Global read — any "
            "session you can access. Pass session_id to target another "
            "session; omit it to describe your own. Metadata only — "
            "use sys_session_get_history for the conversation transcript."
            " session_ids (up to 20) describes several sessions in one call "
            'as {"sessions": [...]} with per-item errors; input order is kept '
            "and configured_harnesses needs include_host_readiness=true. "
            "Model fields include requested, launched and running values when reliable. "
            "runner_state is online, relaunchable (the next message starts, "
            "reattaches or wakes it; keep_warm.blocked_by=runner_relaunchable) "
            "or offline, with runner_state_reason. A hostless child uses its "
            "nearest host-bound ancestor; reconnect or wake through that ancestor "
            "first. Each item ends with last_message_tail."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict; ``session_id`` / ``session_ids`` are
            optional and mutually exclusive, and ``include_host_readiness``
            opts the batch form into host readiness. ``include_usage`` requests usage totals.
        """
        return {
            "type": "function",
            "function": {
                "name": SysSessionGetInfoTool.name(),
                "description": SysSessionGetInfoTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "description": (
                                "The session (conversation_id) to "
                                "describe, e.g. 'conv_abc123'. Get this "
                                "from sys_session_list or a prior "
                                "sys_session_send handle. Omit to "
                                "describe the calling session itself. "
                                "Mutually exclusive with session_ids."
                            ),
                        },
                        "include_usage": {
                            "type": "boolean",
                            "description": (
                                "Also return the session's cost and token "
                                "usage so far. Off by default because it sums "
                                "usage over the session's sub-agents."
                            ),
                        },
                        "session_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 20,
                            "description": (
                                "Several sessions (conversation_ids) to "
                                "describe in one call, e.g. ['conv_a', "
                                "'conv_b']. De-duplicated; input order kept. "
                                'Returns {"sessions": [...]} with one item '
                                "per id — an unknown or inaccessible id "
                                "yields an error item instead of failing the "
                                "call. Mutually exclusive with session_id."
                            ),
                        },
                        "include_host_readiness": {
                            "type": "boolean",
                            "description": (
                                "Attach the bound host's harness readiness "
                                "map (configured_harnesses). Default: true "
                                "for a single session, false with session_ids."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionGetStartupObservationV1Tool(Tool):
    """Proposed owner-only observational v1 tool; runner-dispatched, no in-process fallback."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_get_startup_observation_v1"

    @classmethod
    def description(cls) -> str:
        return (
            "Read owner/admin-only permission startup comparands for the exact bound runner. "
            "Negotiates the registered observational protocol first. Missing/old support "
            "is unknown; never starts a turn, rebinds, recovers or grants authority."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Session to observe; omit for caller.",
                        }
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionShareTool(Tool):
    """
    Grant another user (or the public) access to a session.

    Enabled by the spec's top-level ``agent_session_sharing:`` flag
    (:class:`omnigent.spec.types.SharePolicy`), which is its sole gate:
    ``none`` leaves the tool unregistered, ``non-public`` allows
    granting named users, and ``public`` additionally allows the
    ``__public__`` sentinel (link access subject to server authentication).
    ``allow_public`` carries that last tier into the tool so it can
    both advertise and refuse public grants when the policy is
    ``non-public``.

    ``session_id`` is optional — when omitted, the caller's own session
    is shared, which is the common case ("share this session with X").
    ``user_id`` is the grantee's email, or (when ``allow_public``) the
    sentinel ``"__public__"`` for link access. ``level``
    is ``"read"`` (default), ``"edit"``, or ``"manage"``; the server
    caps public grants at its configured maximum (read by default, optionally edit).

    Runner-dispatched: the runner proxies ``PUT
    /v1/sessions/{id}/permissions`` using its authenticated server
    client, so the grant runs with the session user's own identity and
    is subject to the server's permission checks (the caller needs
    manage-level access — which the session owner has). Returns
    ``access_denied`` when the server refuses and ``session_not_found``
    for an unknown id.

    :param allow_public: Whether ``__public__`` grants are permitted —
        ``True`` only when the spec's ``agent_session_sharing:`` flag is
        ``public``. Reflected in the schema and hard-enforced by the runner.
    """

    def __init__(self, allow_public: bool) -> None:
        """
        :param allow_public: ``True`` when the spec's
            ``agent_session_sharing:`` policy is ``public`` — permits
            granting the ``__public__`` sentinel.
            ``False`` for ``non-public`` (named users only).
        """
        self._allow_public = allow_public

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_share"``."""
        return "sys_session_share"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Share a session with another user by granting them access "
            "(level 'read' default, 'edit', or 'manage'). Omit "
            "session_id to share the calling session itself, or pass it "
            "to share another session you manage. Requires manage-level "
            "access (the session owner has it)."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        The ``user_id`` description reflects ``allow_public``: it only
        advertises the ``__public__`` sentinel when public grants are
        permitted, so the model isn't told about an option the runner
        would reject.

        :returns: Dict with ``"type": "function"`` and a ``"function"``
            sub-dict; ``user_id`` is required, ``level`` and
            ``session_id`` optional.
        """
        if self._allow_public:
            user_id_desc = (
                "Grantee's email, e.g. 'alice@example.com', or the "
                "sentinel '__public__' for anyone with the link who can sign in. "
                "Public grants are capped at read unless the server permits edit."
            )
        else:
            user_id_desc = (
                "Grantee's email, e.g. 'alice@example.com'. "
                "Public link sharing is not enabled for this agent."
            )
        return {
            "type": "function",
            "function": {
                "name": SysSessionShareTool.name(),
                "description": SysSessionShareTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "user_id": {
                            "type": "string",
                            "description": user_id_desc,
                        },
                        "level": {
                            "type": "string",
                            "enum": ["read", "edit", "manage"],
                            "description": (
                                "Permission level to grant. Defaults to "
                                "'read'. Public grants are capped at "
                                "'read' regardless of this value."
                            ),
                        },
                        "session_id": {
                            "type": "string",
                            "description": (
                                "The session (conversation_id) to share, "
                                "e.g. 'conv_abc123'. Omit to share the "
                                "calling session itself."
                            ),
                        },
                    },
                    "required": ["user_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionCreateTool(Tool):
    """
    Create a session from an existing agent or a local bundle.

    The child is a separate Omnigent agent session — its own
    conversation, visible in the session tree, optionally a different
    registered agent — not the wrapping harness's built-in
    subagent/Task tool (which remains the right choice for quick
    in-context helpers).

    The default placement forces ``parent_session_id`` to the caller.
    A child inherits the caller's runner and starts when a message is queued.
    With ``agent_id``, independent placements use the server's orchestration
    gate and create private sibling sessions without completion forwarding.

    Two optional addressing modes — at most one of ``agent_id`` or
    ``config_path``; with neither the child launches the parent
    project's default agent for its host:

    - **By agent id** — an existing agent the caller can see (a
      built-in/template or session-bound entry from ``sys_agent_list``
      — both row kinds carry an ``agent_id`` — or the agent bound to
      an accessible session via ``sys_agent_get``). Proxies the JSON
      ``POST /v1/sessions`` create. The direct path for any
      already-registered agent: no bundle download or re-upload.
    - **By config path** — a NEW agent uploaded from local disk: an
      agent config YAML, agent directory, or pre-built ``.tar.gz``
      bundle inside the caller's working directory (e.g. one authored
      with ``sys_os_write``). The runner bundles the source and
      proxies the multipart ``POST /v1/sessions`` create, registering
      a fresh session-scoped agent.
    - **Neither** — the JSON create omits ``agent_id``, so the server
      fills the parent project's per-host default agent (and its model
      / effort). An error when the project has no default for the host.

    An optional ``message`` starts the session's first user turn;
    an optional ``title`` labels the session. With ``agent_id``, an optional
    ``workflow_id`` starts the session as a run of a saved workflow.

    Returns a handle ``{conversation_id, agent_id, title, status, project_id}``. Independent
    sessions also include ``project_name``. The session runs asynchronously — use
    ``sys_session_get_history`` or ``sys_session_get_info`` to monitor it.
    Use ``sys_session_send`` for child work or ``sys_session_message`` for independent sessions.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_create"``."""
        return "sys_session_create"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Create a session from an agent. This launches a "
            "separate Omnigent agent session — its own conversation, "
            "visible in the session tree, optionally a different "
            "registered agent. It is not your harness's built-in "
            "subagent/Task tool: for quick in-context helpers (parallel "
            "exploration, scoped reads) prefer your native subagent "
            "tool if you have one; use sys_session_create to launch "
            "another registered agent or a durable, independently "
            "visible session. Two optional modes — provide at most "
            "one: agent_id launches an existing agent (any "
            "agent_id from sys_agent_list's builtins or session_agents, "
            "or from sys_agent_get); config_path uploads a new agent "
            "from a local agent config YAML, agent directory, or "
            ".tar.gz bundle in your working directory (e.g. authored "
            "with sys_os_write) and launches it. Omit both to launch "
            "the parent project's default agent for the child's host. "
            "speed selects standard or fast, overriding calling defaults; "
            "unsupported harnesses are refused. "
            "Always use agent_id "
            "for an agent that already exists — never download and "
            "re-upload its bundle. Optionally queue an initial user "
            "message. By default the new session is a child of the caller. "
            "With agent_id, placement='same_host' creates a private independent session "
            "on the caller's host/workspace; placement='host' uses your chosen host_id "
            "and absolute workspace, optionally creating a git worktree. "
            "placement='managed' creates one on a new sandbox "
            "using the server's configured default provider. These sessions are grouped as "
            "nested agents when enabled on the server; otherwise they appear at the top level. "
            "Managed creation requires a "
            "configured sandbox provider; use same_host for an existing connected host. "
            "These placements require orchestration enabled "
            "and a sending session that is private or shared read-only, including its "
            "side-chat source chain. "
            "project_name files an independent session in your project with that name, "
            "or in a new one; the project's agent, workspace and git defaults don't apply. "
            "A project_name other than this session's project makes a standalone "
            "session there, not a nested agent. "
            "An independent worker's optional "
            f"first message must contain 1–{SESSION_MESSAGE_MAX_CHARS} characters. "
            "Independent sessions do not forward replies: "
            "read their status/history, and use sys_session_message for subsequent work. "
            "With the default child placement you can place the child anywhere: `host` picks a "
            "registered host (id or exact name); `workspace` is the absolute "
            "directory there; `project_id` overrides the parent's project; "
            "`worktree` {branch, base} cuts a NEW branch worktree (base "
            "defaults to the current HEAD of the workspace, so from inside a "
            "task worktree it branches off the task branch); {branch, "
            "existing: true} joins an existing worktree instead (several "
            "sessions may share one task worktree) and runs the child in it. "
            "Omit all of them to inherit your host, project and working tree "
            "(the result's `project_id` is null for No Project). Naming a "
            "different host requires a workspace or worktree there. A child's "
            "worktree is never removed automatically. "
            "Returns {conversation_id, agent_id, title, status, project_id, "
            "host_id, host_name, workspace, worktree, git_branch, harness} for children. "
            "Independent results include project_id and project_name. "
            "First-message delivery waits up to 90 seconds after creation; "
            "initial_message reports sent, failed, or pending separately. "
            "For pending, check sys_session_get_info with conversation_id; "
            "never re-create or resend while delivery is unsettled. "
            "For failed, use sys_session_send with that id to retry. "
            "Interrupting this call only stops your wait; creation and first-message "
            "delivery may continue. A child may already exist: check sys_session_list "
            "before creating again, and never resend a pending first message. "
            "The session runs asynchronously — monitor it with "
            "sys_session_get_history / sys_session_get_info or drive it "
            "with sys_session_send for children or sys_session_message for independent sessions."
            " May be refused by session restrictions; "
            "report the need to your parent in your final output."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict. ``agent_id`` / ``config_path``
            are optional and mutually exclusive; the mode split is
            enforced in the runner handler (the schema can't express
            "at most one of two fields" portably across providers).
        """
        from omnigent.tools.builtins.session_choice import choice_arguments

        return {
            "type": "function",
            "function": {
                "name": SysSessionCreateTool.name(),
                "description": SysSessionCreateTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "placement": {
                            "type": "string",
                            "enum": ["child", "same_host", "host", "managed"],
                            "description": (
                                "Default child; same_host, host or managed launches a private "
                                "independent session (agent_id only), grouped in this family "
                                "when nested agents are enabled, unless project_name names "
                                "another project."
                            ),
                        },
                        "permission_tier": {
                            "type": "string",
                            "enum": ["ask", "plan", "accept-edits", "auto"],
                            "description": (
                                "Host tier for a registered or default child agent. "
                                "Use a tier the user authorized for the target harness."
                            ),
                        },
                        "host_id": {
                            "type": "string",
                            "description": "Owned host ID; required for placement='host'.",
                        },
                        "git": {
                            "type": "object",
                            "description": (
                                "For placement='host', create a new worktree from workspace."
                            ),
                            "properties": {
                                "branch_name": {"type": "string", "minLength": 1},
                                "base_branch": {"type": "string", "minLength": 1},
                            },
                            "required": ["branch_name"],
                            "additionalProperties": False,
                        },
                        "sandbox_provider": {
                            "type": "string",
                            "description": "Optional provider for placement='managed'.",
                        },
                        "sandbox_profile_id": {
                            "type": "string",
                            "description": (
                                "Authorized profile ID for placement='managed', required by "
                                "providers that manage profiles. Use a selection supplied by "
                                "the user or discovered through GET /v1/sandbox-profiles."
                            ),
                        },
                        "sandbox_profile_revision": {
                            "type": "string",
                            "description": "Expected catalog revision of sandbox_profile_id.",
                        },
                        "agent_id": {
                            "type": "string",
                            "description": (
                                "Existing-agent mode: the agent to "
                                "launch, e.g. 'ag_abc123'. Get it from "
                                "sys_agent_list (both builtins and "
                                "session_agents rows carry it) or "
                                "sys_agent_get (a session's agent). "
                                "Mutually exclusive with config_path; "
                                "omit both to launch the parent "
                                "project's default agent for the "
                                "child's host."
                            ),
                        },
                        **choice_arguments(),
                        "require_work_type": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Require exact work_type admission on child dispatch; "
                                "refuses instead of falling back to defaults."
                            ),
                        },
                        "config_path": {
                            "type": "string",
                            "description": (
                                "New-agent mode: path to a local agent "
                                "config YAML, agent directory, or "
                                ".tar.gz bundle, relative to your "
                                "working directory, e.g. "
                                "'.omnigent/agent-configs/helper.yaml'. "
                                "Uploads it as a fresh agent and "
                                "launches the child from it. Use "
                                "instead of agent_id."
                            ),
                        },
                        "title": {
                            "type": "string",
                            "description": (
                                "Optional human-readable label for the "
                                "new session, e.g. 'auth refactor'. Child summaries "
                                "interpret a colon (including ': ') as "
                                "'agent:instance', or 'ui:agent:instance'; "
                                "avoid colons for an unsplit display label. "
                                "The stored session title remains verbatim."
                            ),
                        },
                        "project_name": {
                            "type": "string",
                            "description": (
                                "Optional project, by the name shown in the UI (not "
                                "the project id), to file an independent session "
                                "(same_host, host or managed) in: your existing project "
                                "with this name, or a new one if you have none. "
                                "A project other than this session's project gives a "
                                "standalone session, not a nested agent."
                            ),
                        },
                        "message": {
                            "type": "string",
                            "description": (
                                "Optional first user message to queue "
                                "for the child. Omit to create an idle "
                                "session and drive it later via "
                                "sys_session_send."
                            ),
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Optional provider-configured model id for "
                                "the child session, e.g. 'provider/model-id' "
                                "or 'provider-local-model-id'. Sets the harness "
                                "model at session creation; omit to use the "
                                "agent's default."
                            ),
                        },
                        "reasoning_effort": {
                            "type": "string",
                            "enum": [
                                "none",
                                "minimal",
                                "low",
                                "medium",
                                "high",
                                "xhigh",
                                "max",
                                "ultra",
                            ],
                            "description": (
                                "Optional reasoning level for the child "
                                "session, e.g. 'high'. Not valid with "
                                "'config_path', and only for harnesses "
                                "with effort plumbing; omit to use the "
                                "agent's default."
                            ),
                        },
                        "permission_mode": {
                            "type": "string",
                            "description": (
                                "Optional permission mode for the new session, in its "
                                "harness's vocabulary, e.g. Claude Code 'auto' or Codex "
                                "'approve-for-me' (agent_id only). Modes that skip "
                                "approval, such as 'bypassPermissions' or 'full-access', "
                                "are refused. Omit it and a child of a Claude Code "
                                "session starts in the closest match to that session's "
                                "current mode, if the agent sets none; another session "
                                "starts in your current mode when both run Claude Code or "
                                "Codex and its agent sets none (a mode that skips approval "
                                "only on your own host), else in "
                                "the agent's default."
                            ),
                        },
                        "speed": {
                            "type": "string",
                            "enum": ["standard", "fast"],
                            "description": (
                                "Explicit child speed, overriding calling defaults; "
                                "unsupported harnesses are refused. Not valid with config_path."
                            ),
                        },
                        "host": {
                            "type": "string",
                            "description": (
                                "Placement (agent_id mode): a registered "
                                "host id or its exact name, e.g. 'server' or "
                                "'host_a1b2c3'. Unknown names are refused "
                                "with the registered names. Naming another "
                                "host requires 'workspace' or 'worktree'. "
                                "Omit to stay on your own host."
                            ),
                        },
                        "workspace": {
                            "type": "string",
                            "description": (
                                "Placement (agent_id mode): absolute "
                                "directory the new session runs in on the target host, "
                                "e.g. '/srv/repos/app'. Required for placement='host'. "
                                "For a child on your own host, omit to keep your working "
                                "directory."
                            ),
                        },
                        "project_id": {
                            "type": "string",
                            "description": (
                                "Existing project ID, e.g. 'project_abc123'. For a child, "
                                "omit to inherit the parent's project. An independent session "
                                "accepts either project_id or project_name and skips "
                                "project defaults."
                            ),
                        },
                        "worktree": {
                            "type": "object",
                            "properties": {
                                "branch": {
                                    "type": "string",
                                    "description": (
                                        "Branch for the child's worktree: a "
                                        "new branch, or with existing=true "
                                        "the branch checked out in the "
                                        "worktree you join, e.g. 'fix-auth'."
                                    ),
                                },
                                "base": {
                                    "type": "string",
                                    "description": (
                                        "Commit-ish to cut the worktree "
                                        "from; defaults to the workspace's "
                                        "HEAD."
                                    ),
                                },
                                "existing": {
                                    "type": "boolean",
                                    "default": False,
                                    "description": (
                                        "Join the existing worktree at "
                                        "'workspace' (or your working "
                                        "directory) whose checked-out branch "
                                        "is 'branch' instead of cutting a new "
                                        "one; the branch is recorded. Not "
                                        "with 'base'."
                                    ),
                                },
                            },
                            "required": ["branch"],
                            "additionalProperties": False,
                            "description": (
                                "Placement (agent_id mode): {branch, base} "
                                "cuts a NEW branch worktree for the child and "
                                "runs it there; {branch, existing: true} joins "
                                "an existing worktree instead (several "
                                "sessions may share one task worktree). "
                                "Without 'workspace', the worktree is cut from "
                                "or joined at your working directory. The "
                                "worktree is never removed automatically."
                            ),
                        },
                        "workflow_id": {
                            "type": "string",
                            "description": (
                                "Optional ID of one of your saved workflows, from "
                                "sys_workflow_list or sys_workflow_load (agent_id only). "
                                "The session starts as a run of it, with the workflow's "
                                "steps as its plan, and the workflow's page lists the run. "
                                "Still give it a message asking it to run the workflow "
                                "with the workflow skill."
                            ),
                        },
                    },
                    # Only the always-optional fields are listed in
                    # ``required`` (none): the agent_id-vs-config_path
                    # mode split is enforced in the runner handler.
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


# ── Check / result helpers ────────────────────────────


@dataclass(frozen=True)
class _ProjectedHistoryItem:
    """One projected history item paired with its truncation metadata."""

    item: dict[str, Any]
    truncated: bool
    remaining_chars: int


def _project_activity_item(
    item: ConversationItem,
    *,
    max_chars: int = _ACTIVITY_MAX_CHARS,
    offset_chars: int = 0,
) -> _ProjectedHistoryItem:
    """
    Project a conversation item into a compact dict with truncation metadata.

    Handles three item types: messages (user/assistant text),
    function calls (tool name + args), and function call
    outputs (tool name + result). Every item carries its ``id``
    and ``created_at`` so callers can page with ``before_item``
    and correlate results; tool calls and results also carry
    their ``call_id``.
    """
    # Convert Pydantic model to dict so .get() works uniformly
    # across all data types (MessageData, FunctionCallData, etc.).
    data = item.data.model_dump()
    projected: dict[str, Any] = {
        "id": item.id,
        "created_at": item.created_at,
    }
    if item.type == "function_call":
        window, truncated, remaining = _slice_window(
            data.get("arguments", ""),
            max_chars=max_chars,
            offset_chars=offset_chars,
        )
        projected.update(
            {
                "role": "assistant",
                "type": "tool_call",
                "name": data.get("name"),
                "args": window,
            }
        )
        if data.get("call_id") is not None:
            projected["call_id"] = data["call_id"]
        return _ProjectedHistoryItem(
            item=projected, truncated=truncated, remaining_chars=remaining
        )
    if item.type == "function_call_output":
        window, truncated, remaining = _slice_window(
            data.get("output", ""),
            max_chars=max_chars,
            offset_chars=offset_chars,
        )
        projected.update(
            {
                "role": "tool",
                "type": "tool_result",
                "name": data.get("name"),
                "content": window,
            }
        )
        if data.get("call_id") is not None:
            projected["call_id"] = data["call_id"]
        return _ProjectedHistoryItem(
            item=projected, truncated=truncated, remaining_chars=remaining
        )
    # Message item — extract role and text content.
    role = data.get("role", "unknown")
    text_parts: list[str] = []
    for block in data.get("content", []):
        if isinstance(block, dict):
            text = block.get("text") or block.get("output_text")
            if text:
                text_parts.append(text)
        elif isinstance(block, str):
            text_parts.append(block)
    window, truncated, remaining = _slice_window(
        "\n".join(text_parts),
        max_chars=max_chars,
        offset_chars=offset_chars,
    )
    projected.update(
        {
            "role": role,
            "type": "text",
            "content": window,
        }
    )
    return _ProjectedHistoryItem(item=projected, truncated=truncated, remaining_chars=remaining)


def _slice_window(
    text: str,
    *,
    max_chars: int = _ACTIVITY_MAX_CHARS,
    offset_chars: int = 0,
) -> tuple[str, bool, int]:
    """Return ``(bounded_window, truncated, remaining_chars)`` for ``text``."""
    remaining = max(0, len(text) - offset_chars)
    window = text[offset_chars : offset_chars + max_chars]
    if offset_chars + max_chars >= len(text):
        return window, False, remaining
    return window + " [truncated]", True, remaining


# ── 13a: sys_session_get_history / sys_session_close ─────────


def _find_open_child_by_title(
    *,
    parent_conversation_id: str,
    sa_agent: str,
    sa_title: str,
    conv_store: ConversationStore,
) -> Conversation | None:
    """
    Look up an open named child conversation by ``(agent, title)``.

    Closed children are excluded by the bare ``"<agent>:<title>"``
    title match: ``sys_session_close`` rewrites the stored title to
    include the legacy closed suffix so the original composite title
    no longer matches. Returns ``None`` when no open child matches.

    :param parent_conversation_id: The parent's conversation id, e.g.
        ``"conv_abc123"``.
    :param sa_agent: The sub-agent type (e.g. ``"researcher"``) — the
        ``agent`` argument on the LLM-facing surface.
    :param sa_title: The session title (e.g. ``"auth-flow"``) — the
        ``title`` argument on the LLM-facing surface.
    :param conv_store: Conversation store the lookup runs against.
    :returns: The matching :class:`Conversation` or ``None``.
    """
    composite = f"{sa_agent}:{sa_title}"
    children = conv_store.list_conversations(
        kind="sub_agent",
        parent_conversation_id=parent_conversation_id,
        title=composite,
        limit=1,
    )
    return next(
        (c for c in children.data if not is_session_closed(c.labels, c.title)),
        None,
    )


@dataclass
class _SessionResolution:
    """
    Outcome of resolving a ``sys_session_*`` tool's arguments
    against the live store state.

    Bundles every value the call site needs after validation:
    parsed args (so optional fields like ``tail_items`` are
    available without re-parsing), the resolved conversation
    store handle (saves a duplicate ``get_conversation_store()``
    round-trip), the caller's tree-root id (used in error
    payloads), and the resolved target :class:`Conversation`.

    The target child's ``(agent, title)`` are derived on demand
    via :meth:`agent_title_from_title` so call sites that need
    them for error/result shaping don't carry a duplicate copy
    of state that lives on ``child``.

    :param args: Full parsed arguments dict — call sites read any
        optional fields (e.g. ``tail_items``) from here.
    :param conv_store: Conversation store the resolution ran
        against; reused by the caller for follow-up reads/writes.
    :param child: The matching :class:`Conversation` row.
    """

    args: dict[str, Any]
    conv_store: ConversationStore
    child: Conversation


@dataclass(frozen=True)
class _AgentTitle:
    """
    Decomposed sub-agent identity recovered from a conversation title.

    :param agent: Sub-agent name (the part before the first ``":"`` in
        the stored title), e.g. ``"researcher"``.
    :param title: LLM-facing session title with any tombstone marker
        stripped, e.g. ``"draft-1"``.
    """

    agent: str
    title: str


@dataclass(frozen=True)
class _CallerTree:
    """
    Caller location in the spawn tree.

    :param conversation_id: The caller's own conversation id.
    :param root_id: Id of the spawn tree's root conversation. Equals
        ``conversation_id`` for top-level callers; for sub-agents it
        points at the top-level ancestor.
    """

    conversation_id: str
    root_id: str


def _agent_title_from_conversation(child: Conversation) -> _AgentTitle:
    """
    Split a child conversation's stored title into agent + title.

    Named sub-agents persist ``"<agent>:<title>"`` in
    ``Conversation.title`` (and internally rewrite to
    ``"<agent>:<title>:closed:<conv_id>"`` when closed). Both forms
    split on the first ``":"`` to recover the LLM-facing components.

    :param child: The child :class:`Conversation`. Must have a
        non-empty title containing at least one ``":"``.
    :returns: An :class:`_AgentTitle` with the closed marker stripped
        from the title side when present.
    :raises RuntimeError: If the title is missing or doesn't contain
        a ``":"`` separator — both indicate a framework invariant
        broken upstream (sub-agent conversations are always created
        with ``"<agent>:<title>"``). Failing loud here surfaces the
        bug at its source instead of letting empty fields propagate
        into JSON results and rebuilt tombstone titles.
    """
    if not child.title or ":" not in child.title:
        raise RuntimeError(
            f"sub-agent conversation {child.id!r} has malformed title "
            f"{child.title!r} — expected '<agent>:<title>' format"
        )
    sa_agent, _, remainder = child.title.partition(":")
    sa_title, _, _closed_marker = remainder.partition(_CLOSED_TITLE_INFIX)
    return _AgentTitle(agent=sa_agent, title=sa_title)


def _resolve_caller_tree(ctx: ToolContext) -> _CallerTree:
    """
    Resolve the caller's conversation and its tree's root.

    :param ctx: Active tool execution context (carries the caller
        task id).
    :returns: A :class:`_CallerTree` describing the caller. For
        top-level callers ``root_id`` equals ``conversation_id``;
        for sub-agents it points at the spawn tree's root.
    :raises RuntimeError: If the caller task or its conversation
        row is missing — both are framework invariants.
    """
    from omnigent.runtime import get_conversation_store

    caller_conv_id = _resolve_parent_conversation_id(ctx)
    caller_conv = get_conversation_store().get_conversation(caller_conv_id)
    if caller_conv is None:
        raise RuntimeError(
            f"caller conversation {caller_conv_id!r} not found — "
            "framework invariant broken (a tool ran without a "
            "live conversation row)"
        )
    # ``root_conversation_id`` is NOT NULL post-migration
    # d8e2f3b4c910 — every row has a populated root.
    return _CallerTree(
        conversation_id=caller_conv_id,
        root_id=caller_conv.root_conversation_id,
    )


def _resolve_session_call(
    *,
    arguments: str,
    ctx: ToolContext,
    tool_name: str,
) -> _SessionResolution | str:
    """
    Validate ``sys_session_*`` arguments and look up the target child by id.

    Encapsulates the validation + lookup pipeline shared by
    :class:`SysSessionGetHistoryTool` and :class:`SysSessionCloseTool`:
    parse JSON arguments, validate ``conversation_id`` is a
    non-empty string, fetch the conversation, and verify it
    lives in the caller's spawn tree (matched by
    ``root_conversation_id``). On any failure, returns the
    JSON error string the LLM would receive from invoking the
    tool directly — call sites just propagate it.

    :param arguments: Raw JSON arguments string from the LLM.
    :param ctx: The tool's :class:`ToolContext`.
    :param tool_name: The calling tool's name (for error
        messages, e.g. ``"sys_session_get_history"``).
    :returns: A :class:`_SessionResolution` on success; a JSON
        error string when the call should fail.
    """
    from omnigent.runtime import get_conversation_store

    args = _parse_session_args(
        arguments,
        required=("conversation_id",),
        tool_name=tool_name,
    )
    if isinstance(args, str):
        return args
    target_id = args["conversation_id"]
    if not isinstance(target_id, str) or not target_id:
        return json.dumps({"error": f"{tool_name} requires a non-empty 'conversation_id' string"})

    caller = _resolve_caller_tree(ctx)
    conv_store = get_conversation_store()
    target = conv_store.get_conversation(target_id)
    if target is None:
        return json.dumps(
            {
                "error": "session_not_found",
                "conversation_id": target_id,
            }
        )
    if target.root_conversation_id != caller.root_id:
        # Tree-scoping is enforced here rather than at the route
        # layer because peek/close are LLM-facing tools, not HTTP
        # endpoints — the only authority the caller has is its
        # own spawn tree.
        return json.dumps(
            {
                "error": "session_out_of_tree",
                "conversation_id": target_id,
                "message": (
                    "target conversation is not part of the "
                    "caller's session tree; peek/close are scoped "
                    "to the caller's root."
                ),
            }
        )
    if target.parent_conversation_id is None:
        # Top-level conversations don't carry the
        # ``<agent>:<title>`` invariant on ``title`` that
        # downstream :func:`_agent_title_from_conversation`
        # depends on. Refuse here with a typed error rather
        # than letting the title parse blow up.
        return json.dumps(
            {
                "error": "session_not_a_sub_agent",
                "conversation_id": target_id,
                "message": (
                    "target conversation is a top-level "
                    "conversation, not a sub-agent session; "
                    "peek/close only operate on sub-agents."
                ),
            }
        )
    return _SessionResolution(
        args=args,
        conv_store=conv_store,
        child=target,
    )


def _busy_check_or_none(
    *,
    child_conv_id: str,
) -> str | None:
    """
    Return a busy-error JSON string if the child session is actively running.

    The tasks table has been removed. Busy state is now determined from
    the relay-fed ``_session_status_cache`` in the sessions route module.
    This helper always returns ``None`` (the session-level busy check now
    lives in the sessions route's ``_session_status_cache``); it is
    retained to preserve the call-site contract for tools that invoke it.

    :param child_conv_id: The child conversation id, e.g. ``"conv_abc123"``.
    :returns: Always ``None`` — busy detection based on the tasks table is
        no longer available at the tool layer.
    """
    return None


def _clamp_tail_items(raw: Any) -> int | str:
    """
    Validate + clamp the ``tail_items`` argument for peek.

    The schema's ``maximum`` keyword is advisory (LLM providers
    don't all enforce schema validation), so the handler does the
    clamp itself rather than trusting the input. Non-integer or
    sub-1 inputs return a JSON error string suitable for
    returning verbatim to the LLM.

    :param raw: The raw value from the parsed args dict; may be
        an int, a string the LLM sent, or anything else if the
        provider passed the JSON value through untyped.
    :returns: An int in ``[1, _HISTORY_MAX_TAIL]`` on success; a
        JSON error string on failure.
    """
    try:
        tail_items = int(raw)
    except (TypeError, ValueError):
        return json.dumps({"error": f"tail_items must be an integer, got {raw!r}"})
    if tail_items < 1:
        return json.dumps({"error": "tail_items must be >= 1"})
    return min(tail_items, _HISTORY_MAX_TAIL)


def _clamp_history_content_chars(raw: Any) -> int | str:
    """
    Validate and clamp the per-item history content limit.

    Accepts integers, integral floats, and other non-boolean values that
    ``int()`` converts to whole numbers, including numeric integer strings.
    Rejects booleans, fractional floats, values ``int()`` cannot convert, and
    values below 1.

    :param raw: Provider-supplied value that may not have passed JSON schema
        validation.
    :returns: An integer in ``[1, _HISTORY_MAX_TOTAL_CHARS]`` or a
        JSON error string suitable for returning to the model.
    """
    error = json.dumps({"error": f"content_max_chars must be a whole number, got {raw!r}"})
    if isinstance(raw, bool):
        return error
    if isinstance(raw, int):
        max_chars = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            return error
        max_chars = int(raw)
    else:
        try:
            max_chars = int(raw)
        except (TypeError, ValueError):
            return error
    if max_chars < 1:
        return json.dumps({"error": "content_max_chars must be >= 1"})
    return min(max_chars, _HISTORY_MAX_TOTAL_CHARS)


def _clamp_history_offset_chars(raw: Any) -> int | str:
    """
    Validate the per-item history content offset.

    Same coercion rules as :func:`_clamp_history_content_chars` with a
    floor of 0. No upper bound: an offset at or past the end of a
    content field simply yields an empty field.

    :param raw: Provider-supplied value that may not have passed JSON schema
        validation.
    :returns: A non-negative integer or a JSON error string suitable for
        returning to the model.
    """
    error = json.dumps({"error": f"content_offset_chars must be a whole number, got {raw!r}"})
    if isinstance(raw, bool):
        return error
    if isinstance(raw, int):
        offset = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            return error
        offset = int(raw)
    else:
        try:
            offset = int(raw)
        except (TypeError, ValueError):
            return error
    if offset < 0:
        return json.dumps({"error": "content_offset_chars must be >= 0"})
    return offset


def _json_utf8_bytes(value: Any) -> int:
    """Return the UTF-8 byte length of ``value`` serialized with ``ensure_ascii=False``."""
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _shrink_pending_items(
    pending_items: Sequence[dict[str, Any]],
    max_bytes: int,
) -> list[dict[str, Any]]:
    """Bound pending elicitation prompts so they cannot exceed ``max_bytes``."""
    pending_list = list(pending_items)
    if not pending_list or _json_utf8_bytes(pending_list) <= max_bytes:
        return pending_list
    per_item_budget = max(256, max_bytes // len(pending_list))
    bounded: list[dict[str, Any]] = []
    for entry in pending_list:
        prompt = entry.get("prompt")
        if _json_utf8_bytes(entry) <= per_item_budget or not isinstance(prompt, str) or not prompt:
            bounded.append(entry)
            continue
        low, high, best = 1, len(prompt) - 1, 0
        while low <= high:
            mid = (low + high) // 2
            candidate = {**entry, "prompt": prompt[:mid] + " [truncated]"}
            if _json_utf8_bytes(candidate) <= per_item_budget:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        bounded.append({**entry, "prompt": prompt[:best] + " [truncated]"})
    return bounded


def _budget_history_response(
    *,
    raw_items: Sequence[_HistoryItemT],
    project: Callable[[_HistoryItemT, int, int], _ProjectedHistoryItem],
    content_max_chars: int,
    content_offset_chars: int,
    envelope: dict[str, Any],
    pending_items: Sequence[dict[str, Any]],
    has_more: bool,
    max_bytes: int = _HISTORY_MAX_TOTAL_BYTES,
) -> str:
    """
    Serialize a history page bounded to ``max_bytes`` UTF-8 bytes.

    Walks ``raw_items`` newest-first so the most recent items always win
    the budget, shrinks a single oversized item by binary search instead
    of returning an empty page, sets ``has_more`` when older items were
    trimmed, and adds ``next_content_offset_chars`` when any kept item's
    content was truncated.
    """
    pending_list = _shrink_pending_items(pending_items, max_bytes // 2)
    worst_envelope: dict[str, Any] = {
        **envelope,
        "items": pending_list,
        "has_more": False,
        "next_content_offset_chars": content_offset_chars + content_max_chars,
    }
    pending_join_bytes = 2 if pending_list else 0
    item_budget = max(0, max_bytes - _json_utf8_bytes(worst_envelope) - pending_join_bytes)

    kept_reversed: list[dict[str, Any]] = []
    used_bytes = 0
    any_truncated = False
    effective_max_chars = content_max_chars
    dropped_older = False

    for raw_item in reversed(raw_items):
        projected = project(raw_item, content_max_chars, content_offset_chars)
        item_bytes = _json_utf8_bytes(projected.item)
        join_bytes = 2 if kept_reversed else 0
        if used_bytes + join_bytes + item_bytes <= item_budget:
            kept_reversed.append(projected.item)
            used_bytes += join_bytes + item_bytes
            if projected.truncated:
                any_truncated = True
            continue
        if kept_reversed:
            dropped_older = True
            break
        # Single newest item exceeds budget: binary-search its content length.
        high = min(content_max_chars, projected.remaining_chars) - 1
        if high >= 1:
            low = 1
            best = 1
            while low <= high:
                mid = (low + high) // 2
                candidate = project(raw_item, mid, content_offset_chars)
                if _json_utf8_bytes(candidate.item) <= item_budget:
                    best = mid
                    low = mid + 1
                else:
                    high = mid - 1
            projected = project(raw_item, best, content_offset_chars)
            effective_max_chars = best
        kept_reversed.append(projected.item)
        if projected.truncated:
            any_truncated = True
        if len(raw_items) > 1:
            dropped_older = True
        break

    kept_items = list(reversed(kept_reversed))
    kept_items.extend(pending_list)
    payload: dict[str, Any] = {
        **envelope,
        "items": kept_items,
        "has_more": has_more or dropped_older,
    }
    if any_truncated:
        payload["next_content_offset_chars"] = content_offset_chars + effective_max_chars
    return json.dumps(payload, ensure_ascii=False)


class SysSessionGetHistoryTool(Tool):
    """
    Return the recent conversation items (history) of a session.

    The LLM uses ``sys_session_get_history`` to inspect another
    session's recent activity without sending a new turn or waiting on
    a poll. The target is identified by ``conversation_id`` (obtained
    from ``sys_session_list``, ``sys_agent_list``, or a prior
    ``sys_session_send`` handle).

    A **global read**: on the runner (REST) path it reads any session
    the caller is permitted to access (bounded by the server's per-user
    permission model via the auth-gated ``GET /items`` endpoint). The
    in-process path is tree-scoped (it has no caller identity), reading
    only sessions sharing the caller's ``root_conversation_id``.

    Item content uses the same compact activity format as
    ``check_task``. It defaults to ``_ACTIVITY_MAX_CHARS`` per field;
    callers may request a larger bounded field through
    ``content_max_chars`` when they need a substantive response (with
    the whole response capped at ``_HISTORY_MAX_TOTAL_BYTES`` UTF-8
    bytes), and page through a field longer than one window with
    ``content_offset_chars`` using the returned
    ``next_content_offset_chars``, so long sub-agent handoffs stay
    fully reachable.

    Returns ``session_not_found`` when the conversation_id does
    not exist, ``session_out_of_tree`` when the server denies the read
    (in-process: a different spawn tree).
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_get_history"``."""
        return "sys_session_get_history"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Read the most recent items from a session's conversation "
            "without sending input. Global read — any session you can "
            "access (not just sub-agents in your spawn tree), bounded "
            "by the server's per-user permission model. Returns the "
            "tail of conversation items (assistant/user messages, tool "
            "calls, tool results) in chronological order; each item "
            "carries an id, and passing the oldest id you have as "
            "before_item pages to the older items before it. Returns "
            "session_not_found if conversation_id is unknown, or "
            "session_out_of_tree if the server denies read access."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": SysSessionGetHistoryTool.name(),
                "description": SysSessionGetHistoryTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {
                            "type": "string",
                            "description": (
                                "The target session's "
                                "conversation_id. Get this from "
                                "sys_session_list, sys_agent_list, "
                                "or a prior sys_session_send handle. "
                                "Any session you can access — need "
                                "not be in your spawn tree."
                            ),
                        },
                        "tail_items": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _HISTORY_MAX_TAIL,
                            "description": (
                                f"Number of recent items to return. "
                                f"Defaults to {_HISTORY_DEFAULT_TAIL}; "
                                f"clamped to {_HISTORY_MAX_TAIL} to keep "
                                "prompt size bounded."
                            ),
                        },
                        "content_max_chars": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _HISTORY_MAX_TOTAL_CHARS,
                            "description": (
                                f"Max characters per item (default {_ACTIVITY_MAX_CHARS}). "
                                f"Whole response is capped at ~{_HISTORY_MAX_TOTAL_BYTES} "
                                "UTF-8 bytes (use tail_items=1 to spend it on one item)."
                            ),
                        },
                        "content_offset_chars": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Characters to skip from each item's content (default 0). "
                                "To page one long item, use tail_items=1 (pass the next "
                                "newer item's id as before_item if not the latest) and "
                                "step by next_content_offset_chars."
                            ),
                        },
                        "before_item": {
                            "type": "string",
                            "description": (
                                "Pass the `id` of the oldest item you already "
                                "have to read the items before it (e.g. "
                                "`before_item=items[0].id` from a prior read). "
                                "The page keeps chronological order and "
                                "`has_more` says whether older items remain."
                            ),
                        },
                    },
                    "required": ["conversation_id"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Look up the target sub-agent and return its recent items.

        :param arguments: JSON-encoded arguments, such as
            ``{"conversation_id": "conv_abc123", "content_max_chars": 12000}``.
        :param ctx: Server-side execution context.
        :returns: JSON ``{"conversation_id": ..., "agent": ...,
            "title": ..., "items": [...], "has_more": ...}`` on success;
            ``{"error": "...", ...}`` on failure.
        """
        resolution = _resolve_session_call(
            arguments=arguments,
            ctx=ctx,
            tool_name=SysSessionGetHistoryTool.name(),
        )
        if isinstance(resolution, str):
            return resolution
        tail_items = _clamp_tail_items(
            resolution.args.get("tail_items", _HISTORY_DEFAULT_TAIL),
        )
        if isinstance(tail_items, str):
            return tail_items
        content_max_chars = _clamp_history_content_chars(
            resolution.args.get("content_max_chars", _ACTIVITY_MAX_CHARS),
        )
        if isinstance(content_max_chars, str):
            return content_max_chars
        content_offset_chars = _clamp_history_offset_chars(
            resolution.args.get("content_offset_chars", 0),
        )
        if isinstance(content_offset_chars, str):
            return content_offset_chars
        before_item = resolution.args.get("before_item")
        if "before_item" in resolution.args and (
            not isinstance(before_item, str) or not before_item
        ):
            return json.dumps({"error": "before_item must be a non-empty item id string"})
        from sqlalchemy.exc import StatementError

        try:
            page = resolution.conv_store.list_items(
                resolution.child.id,
                limit=tail_items,
                order="desc",
                after=before_item,
            )
        except (StaleCursorError, ValueError, StatementError):
            # InvalidUuidError is a ValueError; SQLAlchemy can also surface
            # the malformed id wrapped in a StatementError. Both mean the
            # cursor cannot name a stored item, same as a stale cursor.
            return json.dumps({"error": f"unknown before_item: {before_item}"})
        # ``list_items(order="desc")`` returns newest-first; reverse
        # to chronological order so the LLM reads top-to-bottom.
        chronological = list(reversed(page.data))
        # The server's pending index imports ORM models for workspace scoping.
        from omnigent.runtime import pending_elicitations

        # A parked elicitation never lands in the conversation store
        # (it lives only in the pending-elicitations index), so without
        # this a peek on a sub-agent blocked on AskUserQuestion would
        # show no sign it needs input. Append the index's outstanding
        # prompts after the stored tail — they are the most recent
        # thing the sub-agent did. Only on the first page: they trail
        # the tail, so a before_item page of older items must not
        # repeat them.
        pending_items = (
            [
                pending_elicitations.project_for_peek(event)
                for event in pending_elicitations.snapshot_for(resolution.child.id)
            ]
            if not before_item
            else []
        )
        labelled = _agent_title_from_conversation(resolution.child)
        return _budget_history_response(
            raw_items=chronological,
            project=lambda item, max_c, off_c: _project_activity_item(
                item,
                max_chars=max_c,
                offset_chars=off_c,
            ),
            content_max_chars=content_max_chars,
            content_offset_chars=content_offset_chars,
            envelope={
                "conversation_id": resolution.child.id,
                "agent": labelled.agent,
                "title": labelled.title,
            },
            pending_items=pending_items,
            has_more=page.has_more,
        )


class SysSessionCloseTool(Tool):
    """
    Tombstone any sibling sub-agent session in the same spawn tree.

    The LLM uses ``sys_session_close`` to declare that a
    sub-agent conversation is finished. The child's title is
    rewritten so future ``sys_session_send`` calls with the same
    ``(agent, title)`` no longer find it and create a fresh
    child instead. Tree-scoping is enforced by the tool on both
    dispatch paths — the in-process path here and the runner's
    REST path (``_session_close_via_rest``): callers can only
    close sub-agent conversations sharing their
    ``root_conversation_id``. Because close is a write, this gate
    is stricter than the bare per-user edit permission the
    underlying PATCH route enforces — edit access to a session in
    a *different* spawn tree is not enough to close it.

    The close marker is non-destructive: the child conversation's
    items remain in the store and can still be read by id (e.g. via
    the server REST API). User-input write paths reject closed
    children, and the ``(parent, title)`` lookup path is closed off.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_close"``."""
        return "sys_session_close"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Tombstone a sibling sub-agent session in the same "
            "spawn tree so future sys_session_send calls with the "
            "same (agent, title) create a fresh child rather than "
            "continuing this one. Returns session_not_found if "
            "conversation_id is unknown, or session_out_of_tree if it "
            "isn't part of the caller's tree."
        )

    def get_schema(self) -> dict[str, Any]:
        """
        Return the OpenAI-format tool schema.

        :returns: Dict with ``"type": "function"`` and a
            ``"function"`` sub-dict.
        """
        return {
            "type": "function",
            "function": {
                "name": SysSessionCloseTool.name(),
                "description": SysSessionCloseTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {
                            "type": "string",
                            "description": (
                                "The target sub-agent's "
                                "conversation_id. Get this from "
                                "sys_session_list or from a "
                                "prior sys_session_send handle. "
                                "Must be in the caller's spawn "
                                "tree."
                            ),
                        },
                    },
                    "required": ["conversation_id"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """
        Look up the target sub-agent and tombstone it.

        :param arguments: JSON-encoded arguments string, e.g.
            ``'{"conversation_id": "conv_abc123"}'``.
        :param ctx: Server-side execution context.
        :returns: JSON ``{"closed": true, "conversation_id": ...,
            "agent": ..., "title": ...}`` on success;
            ``{"error": "...", ...}`` on failure.
        """
        resolution = _resolve_session_call(
            arguments=arguments,
            ctx=ctx,
            tool_name=SysSessionCloseTool.name(),
        )
        if isinstance(resolution, str):
            return resolution
        busy_error = _busy_check_or_none(child_conv_id=resolution.child.id)
        if busy_error is not None:
            return busy_error
        labelled = _agent_title_from_conversation(resolution.child)
        # Re-build the tombstoned title from the parsed components so
        # the marker lands in the canonical position even if the
        # original title used uncommon characters around the colon.
        new_title = f"{labelled.agent}:{labelled.title}{_CLOSED_TITLE_INFIX}{resolution.child.id}"
        resolution.conv_store.update_conversation(resolution.child.id, title=new_title)
        resolution.conv_store.set_labels(
            resolution.child.id,
            {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE},
        )
        return json.dumps(
            {
                "closed": True,
                "conversation_id": resolution.child.id,
                "agent": labelled.agent,
                "title": labelled.title,
            }
        )


def _parse_session_args(
    arguments: str,
    *,
    required: tuple[str, ...],
    tool_name: str,
) -> dict[str, Any] | str:
    """
    Parse + validate the JSON arguments for a ``sys_session_*`` tool.

    Mirrors ``_parse_sys_session_send_args`` but is reusable
    across the new ``sys_session_*`` family with caller-supplied
    required-field lists. The error JSON it returns is the same
    shape the LLM sees on bad arguments today.

    :param arguments: Raw JSON string from the LLM, e.g.
        ``'{"agent": "researcher", "title": "auth", "args": "..."}'``.
    :param required: Required argument names (e.g.
        ``("agent", "title", "args")``); each must appear in the
        parsed object or the call returns an error.
    :param tool_name: The calling tool's name (e.g.
        ``"sys_session_get_history"``). Used only for richer error
        messages — the LLM otherwise can't tell which tool's
        validator complained when the same shape recurs.
    :returns: Parsed dict on success; JSON error string on
        failure (handed back verbatim to the LLM).
    """
    try:
        args = json.loads(arguments) if arguments else {}
    except (json.JSONDecodeError, TypeError) as exc:
        return json.dumps({"error": f"invalid arguments to {tool_name}: {exc}"})
    if not isinstance(args, dict):
        return json.dumps(
            {"error": f"{tool_name} arguments must be a JSON object"},
        )
    for field_name in required:
        if field_name not in args:
            return json.dumps(
                {"error": f"{tool_name} missing required field: {field_name}"},
            )
    return args


class SysSessionSearchTool(Tool):
    """
    Search sessions across active, archived, and cold-stored summaries.

    Runner-dispatched over ``GET /v1/sessions/search``; skips runner-online
    RPCs and caps formatted JSON output at 30,000 UTF-8 bytes.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_session_search"``."""
        return "sys_session_search"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Search sessions you own or have access to across active, archived, and "
            "cold-stored summaries before scanning sys_session_list. "
            "Defaults to scope='index' (title, project/branch/labels metadata, and "
            "bounded summary) and tier='all' (hot + cold). Use scope='title' for titles "
            "only, or scope='hot_content' for live message substring search bounded to the "
            "recent hot window. Read cold hit summaries/snippets before asking an admin to "
            "restore full history. Cite sessions by title and url (or full session_id)."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema for ``sys_session_search``."""
        return {
            "type": "function",
            "function": {
                "name": SysSessionSearchTool.name(),
                "description": SysSessionSearchTool.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "Search query (1-500 chars; Chinese or English).",
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["index", "title", "hot_content"],
                            "description": (
                                "'index' (default): search title, metadata, and digest "
                                "across hot and cold sessions. 'title': titles only. "
                                "'hot_content': substring search over live message bodies."
                            ),
                        },
                        "tier": {
                            "type": "string",
                            "enum": ["all", "hot", "cold"],
                            "description": (
                                "'all' (default), 'hot' (live DB only), or 'cold' "
                                "(cold-archived index rows only)."
                            ),
                        },
                        "include_archived": {
                            "type": "boolean",
                            "description": "Include archived sessions (default true).",
                        },
                        "visibility": {
                            "type": "string",
                            "enum": ["mine", "shared", "all"],
                            "description": (
                                "'mine' (default): owned hot + cold. 'shared': shared live "
                                "sessions. 'all': both."
                            ),
                        },
                        "project": {
                            "type": "string",
                            "description": "Optional project name filter ('' for unfiled).",
                        },
                        "agent_name": {
                            "type": "string",
                            "description": "Optional agent name filter.",
                        },
                        "host_id": {
                            "type": "string",
                            "description": "Optional host id filter.",
                        },
                        "after": {
                            "type": "string",
                            "description": (
                                "Optional lower bound on updated_at (Unix seconds or ISO date)."
                            ),
                        },
                        "before": {
                            "type": "string",
                            "description": (
                                "Optional exclusive upper bound on updated_at "
                                "(Unix seconds or ISO date)."
                            ),
                        },
                        "sort": {
                            "type": "string",
                            "enum": ["relevance", "recent"],
                            "description": "'relevance' (default) or 'recent'.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 50,
                            "description": "Max hits to return (1-50; default 10).",
                        },
                        "cursor": {
                            "type": "string",
                            "maxLength": 40000,
                            "description": "Continuation cursor from next_cursor.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        }

    def invoke(self, arguments: str, ctx: ToolContext) -> str:
        """In-process fallback returning search results from the workspace store."""
        del ctx
        parsed = _parse_session_args(
            arguments,
            required=("query",),
            tool_name=SysSessionSearchTool.name(),
        )
        if isinstance(parsed, str):
            return parsed
        from omnigent.db.db_models import current_workspace_id
        from omnigent.runtime import get_conversation_store

        conv_store = get_conversation_store()
        search_store = getattr(conv_store, "search_index", None)
        if search_store is None or not getattr(search_store, "enabled", False):
            return json.dumps(
                {
                    "error": "search_index_unavailable_split_db",
                    "results": [],
                    "total_returned": 0,
                    "has_more": False,
                }
            )
        page = search_store.search(
            current_workspace_id(),
            query=str(parsed["query"]),
            scope=parsed.get("scope", "index"),
            tier=parsed.get("tier", "all"),
            include_archived=parsed.get("include_archived", True),
            visibility=parsed.get("visibility", "mine"),
            project=parsed.get("project"),
            agent_name=parsed.get("agent_name"),
            host_id=parsed.get("host_id"),
            sort=parsed.get("sort", "relevance"),
            limit=int(parsed.get("limit", 10)),
            cursor=parsed.get("cursor"),
        )
        return json.dumps(
            {
                "results": [
                    {
                        "session_id": h.session_id,
                        "root_id": h.root_id,
                        "title": h.title,
                        "storage_tier": h.storage_tier,
                        "archived": h.archived,
                        "archive_month": h.archive_month,
                        "project": h.project,
                        "agent_name": h.agent_name,
                        "git_branch": h.git_branch,
                        "created_at": h.created_at,
                        "updated_at": h.updated_at,
                        "archived_at": h.archived_at,
                        "score": h.score,
                        "snippet": h.snippet,
                        "next_action": h.next_action,
                    }
                    for h in page.hits
                ],
                "total_returned": page.total_returned,
                "has_more": page.has_more,
                "next_cursor": page.next_cursor,
                "search_mode": page.search_mode,
                "cold_included": page.cold_included,
                "hot_content_bounded_after": page.hot_content_bounded_after,
                "timed_out": page.timed_out,
                "hint": page.hint,
            }
        )
