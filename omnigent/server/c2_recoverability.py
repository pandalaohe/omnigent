"""Server-side host probe and bounded execution-time binding state for C2 removals."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import OmnigentError
from omnigent.runtime.c2_recoverability import (
    CAP_C2_EXECUTION_BINDING,
    CAP_C2_RECOVERABILITY,
    VALID_C2_EVIDENCE_CATEGORIES,
    VALID_C2_MISMATCH_REASONS,
    VALID_C2_UNVERIFIED_REASONS,
    C2ExecutionBinding,
    extract_removal_command,
    is_file_removal_approval,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.runner.routing import RunnerRouter
    from omnigent.stores import ConversationStore

logger = logging.getLogger(__name__)
_PROBE_TIMEOUT_S = 8.0
MAX_BINDINGS = 1024
DEFAULT_BINDING_TTL_S = 3600.0
MAX_BINDING_TTL_S = 86400.0
MAX_INVALIDATED_GRANTS = 1024
INVALIDATED_GRANT_TTL_S = 86400.0

_PLAIN_ACCEPT_PHASES = frozenset(
    {
        "codex_command_approval",
        "acp_permission",
        "claude_permission",
        "opencode_permission",
        "pi_extension_ui",
        "agy_permission",
    }
)
_BINDABLE_OS_SHELL_PHASES = frozenset({"tool_call", "permission_tier"})


@dataclass(frozen=True)
class _BindingEntry:
    binding: C2ExecutionBinding
    expires_at: float


_clock: Callable[[], float] = time.monotonic
_bindings: WorkspaceScopedCache[tuple[str, str], _BindingEntry] = WorkspaceScopedCache()
_invalidated_grants: WorkspaceScopedCache[tuple[str, str], float] = WorkspaceScopedCache()


def _prune_bindings(now: float) -> None:
    expired = [key for key, entry in _bindings.items() if entry.expires_at <= now]
    for key in expired:
        _bindings.pop(key, None)


def _prune_invalidated(now: float) -> None:
    expired = [key for key, exp in _invalidated_grants.items() if exp <= now]
    for key in expired:
        _invalidated_grants.pop(key, None)


def _unverified_summary(
    reason: str, *, target_count: int = 0, inspected_entries: int = 0
) -> dict[str, Any]:
    safe_reason = (
        reason if reason in VALID_C2_UNVERIFIED_REASONS else "host_inspection_unavailable"
    )
    return {
        "verdict": "unverified",
        "evidence_categories": [],
        "unverified_reasons": [safe_reason],
        "target_count": target_count,
        "inspected_entries": inspected_entries,
        "has_execution_binding": False,
    }


def bind_card(
    session_id: str,
    elicitation_id: str,
    binding: C2ExecutionBinding,
    *,
    ttl_s: float = DEFAULT_BINDING_TTL_S,
) -> None:
    now = _clock()
    _prune_bindings(now)
    bounded_ttl = min(max(float(ttl_s), 1.0), MAX_BINDING_TTL_S)
    key = (session_id, elicitation_id)
    _bindings.pop(key, None)
    while len(_bindings) >= MAX_BINDINGS:
        oldest_key = next(iter(_bindings))
        _bindings.pop(oldest_key, None)
    _bindings[key] = _BindingEntry(binding=binding, expires_at=now + bounded_ttl)


def lookup_binding(session_id: str, elicitation_id: str) -> C2ExecutionBinding | None:
    now = _clock()
    _prune_bindings(now)
    entry = _bindings.get((session_id, elicitation_id))
    if entry is None:
        return None
    if entry.expires_at <= now:
        _bindings.pop((session_id, elicitation_id), None)
        return None
    return entry.binding


def forget_binding(session_id: str, elicitation_id: str) -> None:
    _bindings.pop((session_id, elicitation_id), None)


def mark_grant_invalidated(
    session_id: str, source_id: str, *, ttl_s: float = INVALIDATED_GRANT_TTL_S
) -> None:
    now = _clock()
    _prune_invalidated(now)
    key = (session_id, source_id)
    _invalidated_grants.pop(key, None)
    while len(_invalidated_grants) >= MAX_INVALIDATED_GRANTS:
        oldest_key = next(iter(_invalidated_grants))
        _invalidated_grants.pop(oldest_key, None)
    _invalidated_grants[key] = now + max(float(ttl_s), 1.0)


def is_grant_invalidated(session_id: str, source_id: str) -> bool:
    now = _clock()
    _prune_invalidated(now)
    exp = _invalidated_grants.get((session_id, source_id))
    if exp is None:
        return False
    if exp <= now:
        _invalidated_grants.pop((session_id, source_id), None)
        return False
    return True


def clear_invalidated_grants() -> None:
    _invalidated_grants.clear()


def lookup_detached_binding(
    store: ConversationStore, session_id: str, elicitation_id: str
) -> C2ExecutionBinding | None:
    card = store.get_detached_card(elicitation_id)
    if card is None or card.session_id != session_id:
        return None
    return C2ExecutionBinding.from_dict(card.payload.get("c2_recoverability_binding"))


def resolve_card_binding(
    store: ConversationStore, session_id: str, elicitation_id: str
) -> C2ExecutionBinding | None:
    """Resolve the server-owned binding from memory or the detached card payload."""
    binding = lookup_binding(session_id, elicitation_id)
    if binding is not None:
        return binding
    return lookup_detached_binding(store, session_id, elicitation_id)


def adapter_supports_execution_binding(
    conv: Conversation | None,
    params: Mapping[str, Any],
    runner_router: RunnerRouter | None,
) -> bool:
    """Return True only for runner-owned sys_os_shell cards on capable runners."""
    if (
        conv is None
        or conv.archived
        or conv.runner_id is None
        or runner_router is None
        or not runner_router.runner_has_capability(conv.runner_id, CAP_C2_EXECUTION_BINDING)
    ):
        return False
    if params.get("phase") in _PLAIN_ACCEPT_PHASES:
        return False
    if params.get("origin") == "codex-command-approval":
        return False
    if params.get("phase") not in _BINDABLE_OS_SHELL_PHASES:
        return False
    tool_name = params.get("tool_name")
    if not isinstance(tool_name, str):
        return False
    return tool_name.removeprefix("mcp__omnigent__") == "sys_os_shell"


def adapter_supports_execution_binding_for_session(
    store: ConversationStore,
    session_id: str,
    params: Mapping[str, Any],
    runner_router: RunnerRouter | None,
) -> bool:
    conv = store.get_conversation(session_id)
    return adapter_supports_execution_binding(conv, params, runner_router)


def _sanitized_summary_from_payload(
    payload: Mapping[str, Any], *, binding: C2ExecutionBinding | None
) -> dict[str, Any] | None:
    verdict = payload.get("verdict")
    raw_cats = payload.get("evidence_categories")
    raw_reasons = payload.get("unverified_reasons")
    target_count = payload.get("target_count")
    inspected_entries = payload.get("inspected_entries")
    if (
        verdict not in {"recoverable", "unverified"}
        or not isinstance(raw_cats, list)
        or not all(isinstance(c, str) and c in VALID_C2_EVIDENCE_CATEGORIES for c in raw_cats)
        or not isinstance(raw_reasons, list)
        or not all(isinstance(r, str) and r in VALID_C2_UNVERIFIED_REASONS for r in raw_reasons)
        or isinstance(target_count, bool)
        or not isinstance(target_count, int)
        or target_count < 0
        or isinstance(inspected_entries, bool)
        or not isinstance(inspected_entries, int)
        or inspected_entries < 0
    ):
        return None
    if verdict == "recoverable" and binding is None:
        return None
    return {
        "verdict": verdict,
        "evidence_categories": sorted(set(raw_cats)) if verdict == "recoverable" else [],
        "unverified_reasons": [] if verdict == "recoverable" else sorted(set(raw_reasons)),
        "target_count": target_count,
        "inspected_entries": inspected_entries,
        "has_execution_binding": verdict == "recoverable" and binding is not None,
    }


def sanitize_public_summary(
    raw: object, *, parent_approve_allowed: bool | None = None
) -> dict[str, Any] | None:
    """Copy only value-free allowlisted summary fields into parent offer text."""
    if not isinstance(raw, Mapping):
        return None
    verdict = raw.get("verdict")
    raw_cats = raw.get("evidence_categories")
    raw_reasons = raw.get("unverified_reasons")
    target_count = raw.get("target_count")
    inspected_entries = raw.get("inspected_entries")
    has_binding = raw.get("has_execution_binding")
    if (
        verdict not in {"recoverable", "unverified"}
        or not isinstance(raw_cats, list)
        or not all(isinstance(c, str) and c in VALID_C2_EVIDENCE_CATEGORIES for c in raw_cats)
        or not isinstance(raw_reasons, list)
        or not all(isinstance(r, str) and r in VALID_C2_UNVERIFIED_REASONS for r in raw_reasons)
        or isinstance(target_count, bool)
        or not isinstance(target_count, int)
        or target_count < 0
        or isinstance(inspected_entries, bool)
        or not isinstance(inspected_entries, int)
        or inspected_entries < 0
        or not isinstance(has_binding, bool)
    ):
        return None
    result: dict[str, Any] = {
        "verdict": verdict,
        "evidence_categories": sorted(set(raw_cats)) if verdict == "recoverable" else [],
        "unverified_reasons": [] if verdict == "recoverable" else sorted(set(raw_reasons)),
        "target_count": target_count,
        "inspected_entries": inspected_entries,
        "has_execution_binding": verdict == "recoverable" and has_binding,
    }
    if parent_approve_allowed is not None:
        result["parent_approve_allowed"] = parent_approve_allowed
    return result


async def _probe_runner(
    session_id: str,
    params: Mapping[str, Any],
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    conv: Conversation | None = None,
    expected_binding: C2ExecutionBinding | None = None,
) -> dict[str, Any] | None:
    if conv is None:
        conv = await asyncio.to_thread(store.get_conversation, session_id)
    if conv is None or conv.archived:
        return None
    workspace_root = conv.worktree or conv.workspace
    cwd = params.get("cwd")
    if (
        not isinstance(workspace_root, str)
        or not workspace_root
        or not isinstance(cwd, str)
        or not cwd
        or conv.runner_id is None
        or runner_router is None
        or not runner_router.runner_has_capability(conv.runner_id, CAP_C2_RECOVERABILITY)
    ):
        return None
    command, command_argv = extract_removal_command(params)
    body: dict[str, Any] = {
        "workspace_root": workspace_root,
        "cwd": cwd,
        "command": command,
        "command_argv": command_argv,
        "disposable_roots": [],
        "verified_backups": [],
    }
    if expected_binding is not None:
        body["expected_binding"] = expected_binding.to_dict()
    try:
        routed = await asyncio.to_thread(
            runner_router.client_for_session_control, conv.id, conversation=conv
        )
        response = await routed.client.post(
            f"/v1/sessions/{conv.id}/c2-recoverability-check",
            json=body,
            timeout=_PROBE_TIMEOUT_S,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (
        TimeoutError,
        ConnectionError,
        LookupError,
        ValueError,
        httpx.HTTPError,
        OmnigentError,
    ):
        logger.warning("C2 recoverability probe failed for %s", session_id)
        return None
    return payload if isinstance(payload, dict) else None


async def evaluate_card(
    session_id: str,
    params: Mapping[str, Any],
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    *,
    elicitation_id: str | None = None,
    ttl_s: float = DEFAULT_BINDING_TTL_S,
) -> tuple[dict[str, Any], C2ExecutionBinding | None]:
    """Probe host recoverability for one non-blind C2 file-removal card."""
    if not is_file_removal_approval(params):
        return _unverified_summary("unsupported_action"), None
    if params.get("approval_blind") is True or params.get("approval_policy_degree") == "blind":
        return _unverified_summary("blind"), None
    conv = await asyncio.to_thread(store.get_conversation, session_id)
    payload = await _probe_runner(session_id, params, store, runner_router, conv=conv)
    if payload is None:
        return _unverified_summary("host_inspection_unavailable"), None
    binding = (
        C2ExecutionBinding.from_dict(payload.get("binding"))
        if payload.get("verdict") == "recoverable"
        else None
    )
    summary = _sanitized_summary_from_payload(payload, binding=binding)
    if summary is None:
        return _unverified_summary("host_inspection_unavailable"), None
    if not adapter_supports_execution_binding(conv, params, runner_router):
        if elicitation_id is not None:
            forget_binding(session_id, elicitation_id)
        reasons = sorted(set(summary["unverified_reasons"]) | {"execution_binding_unavailable"})
        return {
            "verdict": "unverified",
            "evidence_categories": [],
            "unverified_reasons": reasons,
            "target_count": summary["target_count"],
            "inspected_entries": summary["inspected_entries"],
            "has_execution_binding": False,
        }, None
    if elicitation_id is not None and binding is not None:
        bind_card(session_id, elicitation_id, binding, ttl_s=ttl_s)
    return summary, binding


async def revalidate_binding(
    session_id: str,
    params: Mapping[str, Any],
    expected_binding: C2ExecutionBinding,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
) -> tuple[bool, str | None]:
    """Re-verify live host state and exact binding parity before approving or executing."""
    payload = await _probe_runner(
        session_id, params, store, runner_router, expected_binding=expected_binding
    )
    if payload is None:
        return False, "host_inspection_unavailable"
    matched = payload.get("binding_matched")
    verdict = payload.get("verdict")
    mismatch = payload.get("mismatch_reason")
    if verdict == "recoverable" and matched is True:
        return True, None
    return (
        False,
        mismatch
        if isinstance(mismatch, str) and mismatch in VALID_C2_MISMATCH_REASONS
        else "binding_mismatch",
    )


__all__ = [
    "DEFAULT_BINDING_TTL_S",
    "INVALIDATED_GRANT_TTL_S",
    "MAX_BINDINGS",
    "MAX_BINDING_TTL_S",
    "MAX_INVALIDATED_GRANTS",
    "adapter_supports_execution_binding",
    "adapter_supports_execution_binding_for_session",
    "bind_card",
    "clear_invalidated_grants",
    "evaluate_card",
    "forget_binding",
    "is_grant_invalidated",
    "lookup_binding",
    "lookup_detached_binding",
    "mark_grant_invalidated",
    "resolve_card_binding",
    "revalidate_binding",
    "sanitize_public_summary",
]
