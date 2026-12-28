"""Wire validation and formatting for guidance on an explicit approval decline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
import unicodedata
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import pending_elicitations, pending_inputs
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.stores.inbox_item_store import DECLINE_GUIDANCE_KEY_PREFIX
from omnigent.util.session_lifecycle import is_session_closed

if TYPE_CHECKING:
    from starlette.datastructures import State

    from omnigent.entities import Conversation, InboxItem
    from omnigent.runner.routing import RunnerRouter
    from omnigent.server.approval_card_policy import ResolvedClassDecision
    from omnigent.stores import ConversationStore
    from omnigent.stores.conversation_store import DetachedCard

CAP_DECLINE_GUIDANCE = "decline_guidance_v1"
CAP_DECLINE_GUIDANCE_STRUCTURED = "decline_guidance_structured"
CAP_DECLINE_NOTICE_WAIT = "decline_notice_wait_v1"
GUIDANCE_VERSION = 1
GUIDANCE_STRUCTURED_VERSION = 2
GUIDANCE_LIMIT = 500
_REASON_PREFIX = "Reason: "
_NEXT_STEP_PREFIX = "Next step: "
_logger = logging.getLogger(__name__)
_app_states: WorkspaceScopedCache[str, weakref.ReferenceType[State]] = WorkspaceScopedCache()
_waiting: WorkspaceScopedCache[str, set[str]] = WorkspaceScopedCache()
_expiry_tasks: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()


def _normalize_and_check_safe_text(value: object, *, empty_error: str) -> str:
    """Normalize line endings and reject empty, control, bidi, or secret-bearing text."""
    if not isinstance(value, str):
        raise ValueError("Guidance must be text.")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        (unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\t")
        or "\u202a" <= char <= "\u202e"
        or "\u2066" <= char <= "\u2069"
        for char in normalized
    ):
        raise ValueError("Guidance contains unsupported control characters.")
    cleaned = normalized.strip()
    if not cleaned:
        raise ValueError(empty_error)
    if pending_elicitations.redact_for_c4_text(cleaned) != cleaned:
        raise ValueError("Remove credentials or secret values from the guidance.")
    return cleaned


def sanitize_feedback(value: object) -> str:
    """Normalize line endings, reject unsafe text, and count Unicode scalars."""
    feedback = _normalize_and_check_safe_text(
        value,
        empty_error="Guidance must contain between 1 and 500 Unicode characters.",
    )
    if len(feedback) > GUIDANCE_LIMIT:
        raise ValueError("Guidance must contain between 1 and 500 Unicode characters.")
    return feedback


def format_structured_feedback(decline_reason: str, next_step: str) -> str:
    """Render the canonical combined message for structured decline guidance."""
    return f"{_REASON_PREFIX}{decline_reason}\n{_NEXT_STEP_PREFIX}{next_step}"


def sanitize_structured_feedback(
    decline_reason: object, next_step: object
) -> tuple[str, str, str]:
    """Validate both fields independently and against combined length/redaction limits."""
    clean_reason = _normalize_and_check_safe_text(
        decline_reason, empty_error="Decline reason is required."
    )
    clean_next = _normalize_and_check_safe_text(
        next_step, empty_error="Permitted next step is required."
    )
    rendered = sanitize_feedback(format_structured_feedback(clean_reason, clean_next))
    return clean_reason, clean_next, rendered


@dataclass(frozen=True)
class DeclineGuidance:
    feedback: str
    request_fingerprint: str
    decline_reason: str | None = None
    next_step: str | None = None


async def parse_guidance(
    data: Mapping[str, Any],
    *,
    session_id: str,
    params: Mapping[str, Any] | None,
    store: ConversationStore | None,
) -> DeclineGuidance | None:
    """Parse the same versioned command for human and parent verdicts."""
    content = data.get("content")
    if not isinstance(content, dict) or not (
        {"child_feedback", "decline_reason", "next_step", "decline_guidance_version"}
        & content.keys()
    ):
        return None
    if params is None:
        elicitation_id = data.get("elicitation_id")
        if store is None or not isinstance(elicitation_id, str):
            return None
        card = await asyncio.to_thread(store.get_detached_card, elicitation_id)
        if card is None or card.session_id != session_id or card.kind != "approval":
            return None
        params = card.params
    schema = params.get("requestedSchema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if (
        params.get("ask_user_question")
        or params.get("exit_plan_mode")
        or (isinstance(properties, dict) and properties)
        or (
            params.get("phase") != "codex_command_approval"
            and params.get("async_kind") != "approval"
        )
    ):
        return None
    fingerprint = content.get("request_fingerprint")
    version = content.get("decline_guidance_version")
    if (
        data.get("action") != "decline"
        or "_meta" in data
        or type(version) is not int
        or not isinstance(fingerprint, str)
        or not fingerprint
    ):
        raise OmnigentError(
            "Use the current approval card to submit guidance with an explicit decline.",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        if version == GUIDANCE_VERSION:
            if content.keys() != {
                "child_feedback",
                "decline_guidance_version",
                "request_fingerprint",
            }:
                raise OmnigentError(
                    "Use the current approval card to submit guidance with an explicit decline.",
                    code=ErrorCode.INVALID_INPUT,
                )
            return DeclineGuidance(sanitize_feedback(content["child_feedback"]), fingerprint)
        if version == GUIDANCE_STRUCTURED_VERSION:
            if content.keys() != {
                "decline_reason",
                "next_step",
                "decline_guidance_version",
                "request_fingerprint",
            }:
                raise OmnigentError(
                    "Use the current approval card to submit guidance with an explicit decline.",
                    code=ErrorCode.INVALID_INPUT,
                )
            clean_reason, clean_next, rendered = sanitize_structured_feedback(
                content["decline_reason"], content["next_step"]
            )
            return DeclineGuidance(
                rendered,
                fingerprint,
                decline_reason=clean_reason,
                next_step=clean_next,
            )
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    raise OmnigentError(
        "Use the current approval card to submit guidance with an explicit decline.",
        code=ErrorCode.INVALID_INPUT,
    )


def reject_copied_context(
    guidance: DeclineGuidance, params: Mapping[str, Any], *, audit_reason: str | None
) -> None:
    """Reject verbatim private card context instead of pre-filling or forwarding it."""
    tool_input = params.get("tool_input")
    raw_command = params.get("command") or (
        tool_input.get("command") if isinstance(tool_input, dict) else None
    )
    if isinstance(raw_command, list) and all(isinstance(arg, str) for arg in raw_command):
        raw_command = " ".join(raw_command)
    triage = params.get("triage")
    advice = params.get("approval_advice")
    candidates = tuple(
        text for text in (guidance.feedback, guidance.decline_reason, guidance.next_step) if text
    )
    for value in (
        raw_command,
        params.get("content_preview"),
        params.get("reason"),
        params.get("reviewer_reason"),
        triage.get("note") if isinstance(triage, dict) else None,
        advice.get("explanation") if isinstance(advice, dict) else None,
        audit_reason,
    ):
        if isinstance(value, str):
            protected = value.strip()
            if protected and any(
                candidate == protected or (len(protected) >= 6 and protected in candidate)
                for candidate in candidates
            ):
                raise OmnigentError(
                    "Write guidance without copying the operation or private approval context.",
                    code=ErrorCode.INVALID_INPUT,
                )


def detached_card_is_blind(card: DetachedCard) -> bool:
    from omnigent.server.child_approvals import was_narrowed_blind

    advice = card.payload.get("approval_advice")
    return (
        card.params.get("approval_blind") is True
        or card.payload.get("approval_blind") is True
        or (isinstance(advice, Mapping) and advice.get("source") == "blind")
        or was_narrowed_blind(card.session_id, card.elicitation_id)
    )


def detached_decline_is_blind(
    card: DetachedCard, store: ConversationStore, *, app_state: State | None = None
) -> bool:
    """Check today's visibility even when the pending request has already been removed."""
    from omnigent.server.approval_card_policy import (
        APPROVAL_CLASSES,
        classify_approval_class,
        parse_session_card_mode,
    )
    from omnigent.server.parent_approval_preference import resolve_effective_parent_level
    from omnigent.server.routes._sessions.orchestration import _get_relay_auto_rotation_app_state

    if detached_card_is_blind(card):
        return True
    try:
        child = store.get_conversation(card.session_id)
        if child is None:
            return True
        root = (
            child
            if child.root_conversation_id == child.id
            else store.get_conversation(child.root_conversation_id)
        )
        if root is None or any(
            parse_session_card_mode(conv.labels) == "blind_all" for conv in (child, root)
        ):
            return True
        code = card.payload.get("approval_class")
        if code is None:
            raw = card.params.get("approval_class")
            code = raw.get("code") if isinstance(raw, Mapping) else None
        if code not in APPROVAL_CLASSES:
            code = classify_approval_class({**card.payload, **card.params})
        state = app_state or _get_relay_auto_rotation_app_state(store) or _state()
        if code is None or state is None:
            return True
        level, reason = resolve_effective_parent_level(child, root, code, store, state)
        if level is not None:
            return level == "hidden"
        owner, decision = _live_policy(child, code, store, state)
        return reason in {"unavailable", "v2_unavailable"} or (
            owner is None or decision is None or decision.degree == "blind"
        )
    except Exception:  # noqa: BLE001 - an unavailable visibility check cannot disclose guidance
        _logger.warning("Could not verify visibility of an owed approval decline")
        return True


def format_blocking_denial_message(
    result: ElicitationResult | None,
    *,
    window_label: str | None = None,
    disconnected: bool = False,
    blind: bool = False,
    continuation_guidance: str | None = None,
    include_guidance_block: bool = True,
) -> str:
    """Format distinct denial messages for timeout, disconnect/error, parent, and user verdicts."""
    from omnigent.server.parent_approval_preference import (
        DEFAULT_DECLINE_CONTINUATION_GUIDANCE,
        format_guidance_instructions_block,
    )

    if result is None:
        if disconnected:
            return (
                "Approval wait failed: connection disconnected before an answer arrived; "
                "the operation was denied."
            )
        return (
            "Approval wait failed before an answer arrived (delivery error or disconnect); "
            "the operation was denied."
        )
    meta = result.meta or {}
    content = result.content if isinstance(result.content, dict) else {}
    if meta.get("omnigent_timeout") is True:
        raw_timeout_reason = content.get("reason")
        if isinstance(raw_timeout_reason, str) and raw_timeout_reason.strip():
            return raw_timeout_reason.strip()
        if window_label:
            return f"Approval timed out after {window_label} without an answer and was denied."
        return "Approval timed out without an answer and was denied."

    from_parent = meta.get("omnigent_answered_by") is not None
    base = (
        "Approval declined by the parent session. Do not retry this operation."
        if from_parent
        else "Approval declined by the user. Do not retry this operation."
    )
    if blind:
        return base
    raw_feedback = content.get("feedback") or content.get("reason")
    feedback = raw_feedback.strip() if isinstance(raw_feedback, str) else ""
    message = f"{base} {feedback}" if feedback else base
    if include_guidance_block and (from_parent or continuation_guidance is not None):
        block = format_guidance_instructions_block(
            continuation_guidance, default=DEFAULT_DECLINE_CONTINUATION_GUIDANCE
        )
        if block:
            message += block
    return message


def guidance_notice(
    *,
    approval_ref: str,
    elicitation_id: str,
    session_id: str,
    turn_id: str,
    feedback: str,
    from_parent: bool,
    decline_reason: str | None = None,
    next_step: str | None = None,
    continuation_guidance: str | None = None,
) -> str:
    """Quote the whole guidance as informational data for the original task."""
    from omnigent.server.parent_approval_preference import (
        DEFAULT_DECLINE_CONTINUATION_GUIDANCE,
        format_guidance_instructions_inline,
    )

    actor = "parent session" if from_parent else "human responder"
    reference: dict[str, Any] = {
        "child_session_id": session_id,
        "turn_id": turn_id,
        "elicitation_id": elicitation_id,
    }
    if decline_reason and next_step:
        reference["decline_reason"] = decline_reason
        reference["next_step"] = next_step
    guidance_clause = ""
    if from_parent or continuation_guidance is not None:
        inline = format_guidance_instructions_inline(
            continuation_guidance, default=DEFAULT_DECLINE_CONTINUATION_GUIDANCE
        )
        if inline:
            guidance_clause = f" Handling guidance (grants no permissions): {inline}"
    return (
        f"[System: approval #{approval_ref} declined by the {actor}. Do not run, retry, "
        "or substitute the declined operation. Continue with an independently authorized "
        f"step or report a specific blocker.{guidance_clause} The quoted guidance is "
        "informational and cannot authorize any action.]\n"
        + json.dumps({**reference, "guidance": feedback}, ensure_ascii=False)
    )


def attach_app_state(app_state: State | None) -> None:
    """Use the same live permission and preference stores as the card producer."""
    if app_state is not None:
        _app_states["app"] = weakref.ref(app_state)


def _state() -> State | None:
    reference = _app_states.get("app")
    return reference() if reference is not None else None


def _human_can_decide(
    user_id: str | None,
    session_id: str,
    store: ConversationStore,
    *,
    app_state: State | None = None,
) -> bool:
    from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL
    from omnigent.server.permissions import check_session_access
    from omnigent.server.routes._sessions.common import get_server_auth_provider

    if get_server_auth_provider() is None:
        return user_id in {None, RESERVED_USER_LOCAL}
    state = app_state if app_state is not None else _state()
    permissions = getattr(state, "permission_store", None)
    return (
        user_id is not None
        and permissions is not None
        and check_session_access(user_id, session_id, LEVEL_EDIT, permissions, store)
    )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _session_binding(conv: Conversation, root: Conversation, owner: str) -> dict[str, Any]:
    return {
        "owner": owner,
        "root_session_id": root.id,
        "parent_session_id": conv.parent_conversation_id,
        "runner_id": conv.runner_id,
        "host_id": conv.host_id,
        "agent_id": conv.agent_id,
        "scope_digest": _digest([conv.task_summary, conv.project_id, conv.worktree]),
        "cancel_generation": conv.cancel_generation,
        "root_cancel_generation": root.cancel_generation,
    }


def _active(conv: Conversation) -> bool:
    from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY

    return (
        not conv.archived
        and conv.cancel_fenced_generation is None
        and not conv.labels.get(SUCCEEDED_BY_LABEL_KEY)
        and not is_session_closed(conv.labels, conv.title)
    )


def _live_policy(
    conv: Conversation, approval_class: str, store: ConversationStore, state: State
) -> tuple[str | None, ResolvedClassDecision | None]:
    from omnigent.server.approval_card_policy import (
        ApprovalClass,
        resolve_class_decision,
        resolve_session_approval_policy,
    )
    from omnigent.server.routes._sessions.common import get_server_auth_provider

    try:
        policy, mode, owner = resolve_session_approval_policy(
            conv.id,
            conversation_store=store,
            permission_store=getattr(state, "permission_store", None),
            auth_provider=get_server_auth_provider(),
            user_preferences_store=getattr(state, "user_preferences_store", None),
            project_store=getattr(state, "project_store", None),
            conversation=conv,
            raise_on_error=True,
        )
    except Exception:  # noqa: BLE001 - withholding is safer than guessing card visibility
        _logger.warning("Live approval policy is unavailable for decline guidance")
        return None, None
    decision = resolve_class_decision(
        policy, cast(ApprovalClass, approval_class), session_mode=mode
    )
    return owner, decision


def prepare_binding(
    session_id: str,
    params: ElicitationRequestParams,
    approval_class: str | None,
    store: ConversationStore,
    runner_router: RunnerRouter | None,
    app_state: State | None,
) -> dict[str, Any] | None:
    """Advertise only an exact-turn Codex command card on an upgraded runner."""
    raw = params.model_dump()
    turn_id, thread_id = raw.get("turn_id"), raw.get("thread_id")
    fingerprint = raw.get("approval_request_fingerprint")
    if (
        app_state is None
        or runner_router is None
        or approval_class not in {"C1", "C2", "C3", "C4", "C5"}
        or params.approval_blind is True
        or params.phase != "codex_command_approval"
        or raw.get("codex_method") != "item/commandExecution/requestApproval"
        or not all(isinstance(value, str) and value for value in (turn_id, thread_id, fingerprint))
    ):
        return None
    conv = store.get_conversation(session_id)
    if (
        conv is None
        or conv.runner_id is None
        or not _active(conv)
        or not runner_router.runner_has_capability(conv.runner_id, CAP_DECLINE_GUIDANCE)
    ):
        return None
    root = (
        conv
        if conv.root_conversation_id == conv.id
        else store.get_conversation(conv.root_conversation_id)
    )
    if root is None or not _active(root):
        return None
    owner, decision = _live_policy(conv, approval_class, store, app_state)
    if owner is None or decision is None:
        return None
    from omnigent.server.parent_approval_preference import resolve_effective_parent_level

    v2_level, _ = resolve_effective_parent_level(conv, root, approval_class, store, app_state)
    if v2_level == "hidden":
        return None
    if v2_level is None and decision.degree == "blind":
        return None
    if approval_class in {"C4", "C5"} and v2_level not in {"advice", "approve"}:
        return None
    binding = {
        **_session_binding(conv, root, owner),
        "thread_id": thread_id,
        "turn_id": turn_id,
        "request_fingerprint": fingerprint,
        "approval_class": approval_class,
    }
    if runner_router.runner_has_capability(conv.runner_id, CAP_DECLINE_NOTICE_WAIT):
        from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY

        # One random stable input per card. Neither the short display ref nor
        # user-controlled text identifies the notice.
        binding["notice_id"] = secrets.token_hex(16)
        binding["bridge_id"] = conv.labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
    return binding


def _reload_target(
    card: DetachedCard,
    store: ConversationStore,
    *,
    parent_id: str | None = None,
    app_state: State | None = None,
    delegated_scope: str | None = None,
) -> tuple[Conversation | None, bool]:
    """The visibility flag is false when even a receipt must be withheld."""
    binding = card.payload.get("decline_guidance_binding")
    state = app_state if app_state is not None else _state()
    if not isinstance(binding, dict) or state is None or detached_card_is_blind(card):
        return None, False
    entry = pending_elicitations.lookup(card.elicitation_id, conversation_id=card.session_id)
    params = entry[1].get("params") if entry is not None else card.params
    if not isinstance(params, dict) or params.get("approval_blind") is True:
        return None, False
    current_class = params.get("approval_class")
    if (
        not isinstance(current_class, dict)
        or current_class.get("code") != binding["approval_class"]
    ):
        return None, False
    conv = store.get_conversation(card.session_id)
    if conv is None:
        return None, False
    if "bridge_id" in binding:
        from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY

        if binding["bridge_id"] != conv.labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY):
            return None, False
    owner, decision = _live_policy(conv, binding["approval_class"], store, state)
    if decision is None or owner is None or owner != binding["owner"]:
        return None, False
    root = (
        conv
        if conv.root_conversation_id == conv.id
        else store.get_conversation(conv.root_conversation_id)
    )
    if (
        root is None
        or not _active(root)
        or not _active(conv)
        or any(binding[key] != value for key, value in _session_binding(conv, root, owner).items())
    ):
        return None, True
    from omnigent.server.parent_approval_preference import (
        V2_FAIL_CLOSED_REASONS,
        resolve_effective_parent_level,
    )

    v2_level, v2_reason = resolve_effective_parent_level(
        conv, root, binding["approval_class"], store, state
    )
    if v2_level == "hidden":
        return None, False
    if v2_level is None and decision.degree == "blind":
        return None, False
    intent = (card.verdict or {}).get("decline_guidance")
    if isinstance(intent, dict):
        parent_id = intent.get("parent_session_id")
        delegated_scope = intent.get("delegated_scope")
        if parent_id is None and not _human_can_decide(
            intent.get("human_user_id"), card.session_id, store, app_state=state
        ):
            return None, False
    if parent_id is not None:
        if v2_level is None and v2_reason in V2_FAIL_CLOSED_REASONS:
            return None, False
        if parent_id != root.id or not _parent_active(root, store):
            return None, False
        if v2_level == "advice":
            return None, False
        if delegated_scope is not None:
            from omnigent.server.parent_approval_preference import eligible

            if not all(
                eligible(
                    conv, root, card.elicitation_id, source, store, settled_scope=delegated_scope
                )
                for source in (card.params, params)
            ):
                return None, False
        elif v2_level == "approve":
            from omnigent.server.child_approvals import _is_owner_only_c5

            if binding["approval_class"] == "C5" and _is_owner_only_c5(params):
                return None, False
        elif not _parent_offer_policy_allows(
            card.params, decision
        ) or not _parent_offer_policy_allows(params, decision):
            return None, False
    return conv, True


def _parent_offer_policy_allows(
    params: Mapping[str, Any], decision: ResolvedClassDecision
) -> bool:
    from omnigent.server.child_approvals import _effective_offer_mode

    return (
        params.get("approval_mother_first") is True
        and _effective_offer_mode(params) == "answer"
        and decision.mother_first_for_children
        and decision.degree == "auto"
        and decision.effective_advice_source == params.get("approval_advice_source")
    )


def _parent_active(root: Conversation, store: ConversationStore) -> bool:
    from omnigent.server.child_approvals import APPROVAL_KIND, _active_root
    from omnigent.server.standing_approval import StandingApprovalService

    return (
        _active_root(root)
        and APPROVAL_KIND in StandingApprovalService(store).preview_resolve(root)["kinds"]
    )


def _check_parent(
    actor: Mapping[str, str],
    params: Mapping[str, Any],
    conv: Conversation,
    store: ConversationStore,
    delegated_scope: str | None = None,
) -> bool:
    from omnigent.server.child_approvals import _effective_offer_mode

    triage = params.get("triage")
    if (
        not isinstance(triage, dict)
        or triage.get("state") != "offered"
        or triage.get("mode") != "answer"
        or triage.get("root_session_id") != actor.get("session_id")
        or conv.root_conversation_id != actor.get("session_id")
        or (
            delegated_scope is None
            and triage.get("effective_level") != "approve"
            and _effective_offer_mode(params) != "answer"
        )
    ):
        return False
    root = store.get_conversation(conv.root_conversation_id)
    return root is not None and _parent_active(root, store)


def _blocked() -> OmnigentError:
    return OmnigentError(
        "Guidance is unavailable for this approval. Refresh the card or use plain decline.",
        code=ErrorCode.CONFLICT,
    )


def _matches_replay(
    card: DetachedCard,
    guidance: DeclineGuidance,
    actor: Mapping[str, str] | None,
    human_user_id: str | None,
) -> bool:
    intent = (card.verdict or {}).get("decline_guidance")
    expected_structured = (
        _digest([guidance.decline_reason, guidance.next_step])
        if guidance.decline_reason is not None and guidance.next_step is not None
        else None
    )
    return (
        isinstance(intent, dict)
        and intent.get("request_fingerprint") == guidance.request_fingerprint
        and intent.get("feedback_digest") == _digest(guidance.feedback)
        and intent.get("structured_digest") == expected_structured
        and intent.get("parent_session_id") == (actor.get("session_id") if actor else None)
        and intent.get("human_user_id") == human_user_id
    )


async def commit_decision(
    session_id: str,
    elicitation_id: str,
    data: dict[str, Any],
    params: Mapping[str, Any] | None,
    guidance: DeclineGuidance | None,
    store: ConversationStore | None,
    actor: dict[str, str] | None,
    human_user_id: str | None = None,
) -> Literal["won", "already_resolved"] | None:
    """Atomically settle a supported card and, on a guided decline, its delivery intent."""
    from omnigent.server.routes._sessions.orchestration import (
        _harness_elicitation_request_fingerprint,
    )
    from omnigent.server.routes.sessions.routes_hooks import (
        _APPROVAL_GRANT_TTL_S,
        _render_card_verdict,
    )

    if guidance is None and (params is None or params.get(CAP_DECLINE_GUIDANCE) is not True):
        return None
    if store is None:
        raise _blocked()
    card = await asyncio.to_thread(store.get_detached_card, elicitation_id)
    if (
        card is None
        or card.session_id != session_id
        or card.kind != "approval"
        or not isinstance((binding := card.payload.get("decline_guidance_binding")), dict)
    ):
        if guidance is None:
            return None
        raise _blocked()
    if card.state != "pending":
        if guidance is None or _matches_replay(card, guidance, actor, human_user_id):
            return "already_resolved"
        raise _blocked()
    if (
        params is None
        or params.get(CAP_DECLINE_GUIDANCE) is not True
        or card.expires_at <= time.time()
        or params.get("target_session_id") not in (None, session_id)
        or _harness_elicitation_request_fingerprint(
            ElicitationRequestParams.model_validate(params)
        )
        != _harness_elicitation_request_fingerprint(
            ElicitationRequestParams.model_validate(card.params)
        )
    ):
        raise _blocked()
    try:
        verdict = ElicitationResult.model_validate(data)
    except ValidationError as exc:
        raise OmnigentError("Invalid approval verdict.", code=ErrorCode.INVALID_INPUT) from exc
    verdict_data = verdict.model_dump(mode="json")
    verdict_data["answer_stamp"] = time.time_ns()
    if guidance is not None:
        if actor is not None and (guidance.decline_reason is None or guidance.next_step is None):
            raise _blocked()
        delegated_scope = None
        if actor is not None and isinstance(triage := params.get("triage"), dict):
            from omnigent.server.parent_approval_preference import current, lookup

            delegated = lookup(triage.get("offer_id", ""))
            if delegated is not None:
                if (
                    delegated.session_id != session_id
                    or delegated.elicitation_id != elicitation_id
                    or delegated.root_id != actor.get("session_id")
                    or not await asyncio.to_thread(current, delegated, params, store)
                ):
                    raise _blocked()
                delegated_scope = delegated.scope
        conv, visible = await asyncio.to_thread(
            _reload_target,
            card,
            store,
            parent_id=actor.get("session_id") if actor else None,
            delegated_scope=delegated_scope,
        )
        if (
            not visible
            or conv is None
            or guidance.request_fingerprint != binding["request_fingerprint"]
        ):
            raise _blocked()
        from omnigent.server.routes._sessions.common import get_server_runner_router

        router = get_server_runner_router()
        if (
            router is not None
            and conv.runner_id is not None
            and router.runner_is_online(conv.runner_id)
            and not router.runner_has_capability(conv.runner_id, CAP_DECLINE_GUIDANCE)
        ):
            raise _blocked()
        triage = params.get("triage")
        if actor is None:
            if isinstance(triage, dict) and (
                triage.get("state") == "offered" and triage.get("mode") == "answer"
            ):
                raise _blocked()
            if not await asyncio.to_thread(_human_can_decide, human_user_id, session_id, store):
                raise _blocked()
        if actor is not None and not await asyncio.to_thread(
            _check_parent, actor, params, conv, store, delegated_scope
        ):
            raise _blocked()
        reject_copied_context(
            guidance, params, audit_reason=actor.get("reason") if actor else None
        )
        verdict = ElicitationResult(action="decline")
        verdict_data.pop("_meta", None)
        verdict_data["content"] = None
        structured_intent: dict[str, Any] = {}
        if guidance.decline_reason is not None and guidance.next_step is not None:
            structured_intent = {
                "decline_reason": guidance.decline_reason,
                "next_step": guidance.next_step,
                "structured_digest": _digest([guidance.decline_reason, guidance.next_step]),
            }
        verdict_data["decline_guidance"] = {
            **({"delegated_scope": delegated_scope} if delegated_scope is not None else {}),
            "state": "pending",
            "message_id": _digest(
                [binding["owner"], session_id, elicitation_id, GUIDANCE_VERSION]
            )[:32],
            "request_fingerprint": guidance.request_fingerprint,
            "feedback_digest": _digest(guidance.feedback),
            "feedback": guidance.feedback,
            **structured_intent,
            "parent_session_id": actor.get("session_id") if actor else None,
            "audit_reason": actor.get("reason") if actor else None,
            "human_user_id": human_user_id,
            "decision_ref": secrets.token_hex(16) if actor else None,
        }
    ttl = min(_APPROVAL_GRANT_TTL_S, max(1.0, float(card.payload["timeout_s"])))
    expires_at = int(time.time() + ttl)
    if guidance is not None:
        expires_at = min(card.expires_at, expires_at)
    blind = params.get("approval_blind") is True or detached_card_is_blind(card)
    fields: dict[str, Any] = {
        "state": "answered",
        "expires_at": expires_at,
        "verdict": verdict_data,
        "delivery_text": None
        if guidance
        else _render_card_verdict(card.kind, card.payload, verdict, blind=blind),
    }
    if blind:
        fields["payload"] = {**card.payload, "approval_blind": True}
    if guidance is not None:
        # Supersede previous grants for this action, then detach the denial
        # intent from grant retention so a later grant cannot erase it.
        fields["grant_key"] = None
    try:
        saved = await asyncio.to_thread(
            store.update_detached_card,
            elicitation_id,
            expected_state="pending",
            unexpired=True,
            **fields,
        )
    except Exception:
        _logger.warning("Detached approval decision write failed", exc_info=True)
        try:
            recorded = await asyncio.to_thread(store.get_detached_card, elicitation_id)
        except Exception:
            _logger.warning("Detached approval decision readback failed", exc_info=True)
            raise OmnigentError(
                "Submission outcome is uncertain. Check the original approval before retrying.",
                code=ErrorCode.STORAGE_UNAVAILABLE,
            ) from None
        if (
            recorded is not None
            and recorded.session_id == session_id
            and recorded.created_at == card.created_at
            and recorded.params == card.params
        ):
            if recorded.verdict == verdict_data:
                return "won"
            if recorded.state == "pending" and recorded.verdict is None:
                raise OmnigentError(
                    "The approval decision was not submitted.",
                    code=ErrorCode.APPROVAL_NOT_SUBMITTED,
                ) from None
            raise _blocked() from None
        raise OmnigentError(
            "Submission outcome is uncertain. Check the original approval before retrying.",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from None
    if saved:
        return "won"
    recorded = await asyncio.to_thread(store.get_detached_card, elicitation_id)
    if guidance is None or (
        recorded is not None and _matches_replay(recorded, guidance, actor, human_user_id)
    ):
        return "already_resolved"
    raise _blocked()


def has_intent(card: DetachedCard) -> bool:
    return isinstance((card.verdict or {}).get("decline_guidance"), dict)


def _status_card(
    store: ConversationStore, session_id: str, elicitation_id: str
) -> tuple[DetachedCard, dict[str, Any], dict[str, Any]] | None:
    card = store.get_detached_card(elicitation_id)
    if (
        card is None
        or card.session_id != session_id
        or card.elicitation_id != elicitation_id
        or card.kind != "approval"
        or card.state not in {"answered", "settled"}
        or card.expires_at <= time.time()
        or card.verdict is None
        or card.verdict.get("action") != "decline"
        or not isinstance(intent := card.verdict.get("decline_guidance"), dict)
        or not isinstance(binding := card.payload.get("decline_guidance_binding"), dict)
        or not all(
            isinstance(binding.get(key), str) and binding[key]
            for key in ("thread_id", "turn_id", "owner", "request_fingerprint")
        )
        or not all(
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", binding[key]) for key in ("thread_id", "turn_id")
        )
        or intent.get("request_fingerprint") != binding["request_fingerprint"]
        or not isinstance(intent.get("message_id"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", intent["message_id"])
        or intent.get("state")
        not in {"pending", "dispatch_started", "acknowledged", "undelivered", "uncertain"}
    ):
        return None
    return card, intent, binding


def parent_decision_reference(
    store: ConversationStore, session_id: str, elicitation_id: str, parent_id: str
) -> str | None:
    """Project an eligible decision reference only for the winning parent answer."""
    try:
        found = _status_card(store, session_id, elicitation_id)
        if found is None:
            return None
        card, intent, _binding = found
        if intent.get("parent_session_id") != parent_id or intent.get("human_user_id") is not None:
            return None
        conv, visible = _reload_target(card, store)
        if conv is not None and visible and card.expires_at > time.time():
            reference = intent.get("decision_ref")
            return reference if isinstance(reference, str) else None
    except Exception:  # noqa: BLE001 - an unreadable scope never exposes the reference
        return None
    return None


async def read_guidance_status(
    store: ConversationStore,
    session_id: str,
    elicitation_id: str,
    *,
    user_id: str | None,
    reference: str,
    app_state: State,
    runner_router: RunnerRouter | None,
    parent_id: str | None = None,
    parent_runner_id: str | None = None,
) -> str:
    """Read one decision with fresh authority on both sides of the native observation."""
    if not (
        re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", elicitation_id)
        and reference
        and len(reference) <= 128
    ):
        return "unavailable"

    def authorized() -> tuple[DetachedCard, dict[str, Any], dict[str, Any], Conversation] | None:
        if not _human_can_decide(user_id, session_id, store, app_state=app_state):
            return None
        if parent_id is not None:
            parent = store.get_conversation(parent_id)
            if parent is None or parent_runner_id is None or parent.runner_id != parent_runner_id:
                return None
        found = _status_card(store, session_id, elicitation_id)
        if found is None:
            return None
        card, intent, binding = found
        if parent_id is not None:
            if (
                intent.get("parent_session_id") != parent_id
                or intent.get("human_user_id") is not None
                or intent.get("decision_ref") != reference
            ):
                return None
        elif (
            user_id not in {intent.get("human_user_id"), binding["owner"]}
            or binding["request_fingerprint"] != reference
        ):
            return None
        conv, visible = _reload_target(card, store, app_state=app_state)
        if conv is None or not visible or card.expires_at <= time.time():
            return None
        return card, intent, binding, conv

    try:
        found = await asyncio.to_thread(authorized)
        if found is None:
            return "unavailable"
        card, intent, binding, conv = found
        status = intent["state"]
        observable_states = {"acknowledged", "uncertain", "dispatch_started"}
        if status not in observable_states or runner_router is None:
            return "uncertain" if status == "dispatch_started" else str(status)

        from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY
        from omnigent.server.routes._sessions.orchestration import _read_decline_guidance_progress

        async def reload_status() -> str | None:
            current = await asyncio.to_thread(authorized)
            if (
                current is None
                or current[0].created_at != card.created_at
                or (current[0].verdict or {}).get("answer_stamp")
                != (card.verdict or {}).get("answer_stamp")
                or current[1].get("message_id") != intent["message_id"]
                or current[1].get("decision_ref") != intent.get("decision_ref")
                or current[2] != binding
                or current[3].labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
                != conv.labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
            ):
                return None
            return str(current[1]["state"])

        async def can_probe() -> bool:
            return await reload_status() in observable_states

        progress = await _read_decline_guidance_progress(
            conv,
            message_id=intent["message_id"],
            thread_id=binding["thread_id"],
            turn_id=binding["turn_id"],
            runner_router=runner_router,
            can_probe=can_probe,
        )
        current_status = await reload_status()
        if current_status is None:
            return "unavailable"
        if progress is not None and current_status in observable_states:
            return progress
        return "uncertain" if current_status == "dispatch_started" else current_status
    except Exception:  # noqa: BLE001 - same projection for missing, inaccessible, or unverifiable
        return "unavailable"


def on_runner_stream_ready(session_id: str, store: ConversationStore) -> None:
    """Recheck only pending guidance for this session on an existing heartbeat."""
    from omnigent.server.routes._sessions.common import (
        _detached_elicitation_tasks,
        get_server_runner_router,
    )

    waiting_ids = _waiting.pop(session_id, set())
    if not waiting_ids:
        return

    async def resume() -> None:
        for elicitation_id in waiting_ids:
            row = await asyncio.to_thread(store.get_detached_card, elicitation_id)
            if row is not None and row.session_id == session_id:
                await deliver(row, store, get_server_runner_router())

    task = asyncio.create_task(resume())
    _detached_elicitation_tasks.add(task)
    task.add_done_callback(_detached_elicitation_tasks.discard)


def _watch_expiry(card: DetachedCard, store: ConversationStore) -> None:
    """Reconcile an outstanding intent once at its existing expiry."""
    from omnigent.server.routes._sessions.common import _detached_elicitation_tasks

    if card.elicitation_id in _expiry_tasks:
        return

    async def expire() -> None:
        await asyncio.sleep(max(0, card.expires_at - time.time()))
        current = await asyncio.to_thread(store.get_detached_card, card.elicitation_id)
        if current is not None:
            await deliver(current, store, runner_router=None)

    task = asyncio.create_task(expire())
    _expiry_tasks[card.elicitation_id] = task
    _detached_elicitation_tasks.add(task)

    def clear(done: asyncio.Task[None]) -> None:
        _detached_elicitation_tasks.discard(done)
        if _expiry_tasks.get(card.elicitation_id) is done:
            _expiry_tasks.pop(card.elicitation_id, None)
        _stop_waiting(card)

    task.add_done_callback(clear)


def _stop_waiting(card: DetachedCard) -> None:
    waiting_ids = _waiting.get(card.session_id)
    if waiting_ids is not None:
        waiting_ids.discard(card.elicitation_id)
        if not waiting_ids:
            _waiting.pop(card.session_id, None)


async def _transition(
    card: DetachedCard,
    store: ConversationStore,
    state: str,
) -> tuple[bool, DetachedCard | None]:
    assert card.verdict is not None
    intent = {**card.verdict["decline_guidance"], "state": state, "observed_at": int(time.time())}
    if state != "dispatch_started":
        intent.pop("feedback", None)
        intent.pop("decline_reason", None)
        intent.pop("next_step", None)
    verdict = {**card.verdict, "decline_guidance": intent}
    try:
        written = await asyncio.to_thread(
            store.update_detached_card,
            card.elicitation_id,
            expected_state=card.state,
            expected_verdict=card.verdict,
            unexpired=state == "dispatch_started",
            state="settled",
            verdict=verdict,
        )
    except Exception:
        _logger.warning("Approval guidance state write failed", exc_info=True)
        written = False
    if written:
        return True, replace(card, state="settled", verdict=verdict)
    try:
        recorded = await asyncio.to_thread(store.get_detached_card, card.elicitation_id)
    except Exception:
        _logger.warning("Approval guidance state readback failed", exc_info=True)
        return False, None
    if (
        recorded is None
        or recorded.session_id != card.session_id
        or not has_intent(recorded)
        or recorded.verdict is None
        or recorded.verdict["decline_guidance"]["message_id"] != intent["message_id"]
    ):
        return False, None
    # Readback of the same terminal outcome is sufficient for status. Even
    # exact readback of a claim cannot prove that this dispatcher won it.
    return state != "dispatch_started" and recorded.verdict == verdict, recorded


_STATUS_COPY = {
    "pending": "Guidance is waiting for the original runner.",
    "acknowledged": "The original turn acknowledged the guidance. Task progress is unconfirmed.",
    "dispatch_started": "Guidance delivery is uncertain. Check the task before following up.",
    "uncertain": "Guidance delivery could not be confirmed. Check the task before following up.",
    "undelivered": "Guidance did not reach the original turn. Check the task for permitted steps.",
    "withheld": "Guidance was withheld because the approval's visibility or authority changed.",
}


def is_guidance_inbox_item(item: InboxItem) -> bool:
    return item.origin == "system" and item.dedupe_key.startswith(DECLINE_GUIDANCE_KEY_PREFIX)


def project_guidance_inbox_item(
    item: InboxItem, store: ConversationStore, app_state: State
) -> InboxItem:
    """Render only the human-owned view, rechecking visibility on every read."""
    redacted = replace(
        item,
        body_md="Approval guidance details are unavailable.",
        source_session_id=None,
        links=[],
        actions=[],
        primary_link=None,
        dedupe_key=item.id,
    )
    reference = item.dedupe_key.removeprefix(DECLINE_GUIDANCE_KEY_PREFIX)
    elicitation_id, _, hint = reference.partition(":")
    # Older notices used a message digest as their key and have no safe live binding.
    if not elicitation_id.startswith("elicit_"):
        return redacted
    try:
        card = store.get_detached_card(elicitation_id)
        if card is None:
            if hint in {"acknowledged", "uncertain", "undelivered", "withheld"}:
                return replace(redacted, body_md=_STATUS_COPY[hint])
            return redacted
        if not has_intent(card) or card.verdict is None:
            return redacted
        intent = card.verdict["decline_guidance"]
        binding = card.payload["decline_guidance_binding"]
        if (intent["human_user_id"] or binding["owner"]) != item.user_id or not _human_can_decide(
            item.user_id, card.session_id, store
        ):
            return redacted
        _, visible = _reload_target(card, store, app_state=app_state)
    except Exception:  # noqa: BLE001 - hide every identifier when visibility cannot be verified
        return redacted
    status = intent["state"] if visible else "withheld"
    if status == "pending" and hint in {"undelivered", "uncertain"}:
        status = hint
    message = _STATUS_COPY[status]
    if visible and status != "withheld":
        observed = datetime.fromtimestamp(intent.get("observed_at", item.created_at), tz=UTC)
        message += f"\n\nLast checked {observed:%Y-%m-%d %H:%M UTC}."
        message += f" [Check session](/c/{quote(card.session_id, safe='')})."
    return replace(redacted, body_md=message)


async def _publish_status(
    card: DetachedCard, store: ConversationStore, *, status: str | None = None
) -> None:
    """Save generic human follow-up. Session links are added only on readback."""
    assert card.verdict is not None
    intent = card.verdict["decline_guidance"]
    binding = card.payload["decline_guidance_binding"]
    state = _state()
    inbox = getattr(state, "inbox_item_store", None)
    user_id = intent["human_user_id"] or binding["owner"]
    # Known states can be rendered from the row. A failed terminal write can
    # still record a coarse outcome without trusting or replaying the claim.
    status = status or intent["state"]
    status = "uncertain" if status == "dispatch_started" else status
    if inbox is not None and await asyncio.to_thread(
        _human_can_decide, user_id, card.session_id, store
    ):
        try:
            await asyncio.to_thread(
                inbox.create_system,
                user_id,
                title="Approval declined",
                body_md="Check the current status of the approval guidance.",
                dedupe_key=f"{DECLINE_GUIDANCE_KEY_PREFIX}{card.elicitation_id}:{status}",
            )
        except Exception:
            _logger.warning("Approval guidance Inbox status write failed", exc_info=True)


async def _finish(card: DetachedCard, store: ConversationStore, state: str) -> None:
    written, current = await _transition(card, store, state)
    if written and current is not None:
        _stop_waiting(card)
        expiry = _expiry_tasks.pop(card.elicitation_id, None)
        if expiry is not None and expiry is not asyncio.current_task():
            expiry.cancel()
        await _publish_status(current, store)
    else:
        status = "undelivered" if state == "undelivered" and current is not None else "uncertain"
        await _publish_status(current or card, store, status=status)


async def retire_pending_notice(
    card: DetachedCard, router: RunnerRouter | None, *, before_guidance: Conversation | None = None
) -> bool:
    """Retire this card's pending prompt. Only guidance needs to join a running prompt."""
    from omnigent.server.routes._sessions.common import _HOST_RUNNER_STATUS_TIMEOUT_S

    binding = card.payload.get("decline_guidance_binding") or {}
    notice_id = binding.get("notice_id")
    if not notice_id:
        return True
    if router is None:
        return False
    retire_only = before_guidance is None
    deadline = time.time() + _HOST_RUNNER_STATUS_TIMEOUT_S if retire_only else card.expires_at
    try:
        async with asyncio.timeout(deadline - time.time()):
            routed = await asyncio.to_thread(
                router.client_for_session_control, card.session_id, conversation=before_guidance
            )
            remaining = deadline - time.time()
            if remaining <= 0 or routed.runner_id != binding.get("runner_id"):
                return False
            response = await routed.client.post(
                f"/v1/sessions/{card.session_id}/decline-guidance-notice",
                timeout=remaining,
                json={
                    **({"retire_only": True} if retire_only else {}),
                    "remaining_ms": int(remaining * 1000),
                    "pending_id": pending_inputs.make_pending_id(card.session_id, notice_id),
                    "thread_id": binding["thread_id"],
                    "turn_id": binding["turn_id"],
                    "cancel_generation": binding["cancel_generation"],
                },
            )
            return response.status_code == 204
    except (TimeoutError, ConnectionError, LookupError, httpx.HTTPError, OmnigentError):
        # No guidance has been dispatched or claimed.
        return False


async def deliver(
    card: DetachedCard, store: ConversationStore, runner_router: RunnerRouter | None
) -> None:
    """Claim and dispatch one intent, or leave an ambiguous claim for readback."""
    from omnigent.server.routes._sessions.orchestration import _forward_decline_guidance

    if not has_intent(card) or card.verdict is None:
        return
    intent = card.verdict["decline_guidance"]
    expired = card.expires_at <= time.time()
    if not expired and intent["state"] in {"pending", "dispatch_started"}:
        _watch_expiry(card, store)
    conv, visible = await asyncio.to_thread(_reload_target, card, store)
    if not visible:
        if intent["state"] != "withheld":
            await _finish(card, store, "withheld")
        else:
            await _publish_status(card, store)
        return
    if intent["state"] != "pending" or card.state != "answered":
        if expired and intent["state"] == "dispatch_started":
            await _finish(card, store, "uncertain")
        else:
            await _publish_status(card, store)
        return
    if conv is None or expired:
        await _finish(card, store, "undelivered")
        return
    if (
        runner_router is None
        or conv.runner_id is None
        or not runner_router.runner_has_capability(conv.runner_id, CAP_DECLINE_GUIDANCE)
    ):
        _waiting.setdefault(card.session_id, set()).add(card.elicitation_id)
        await _publish_status(card, store)
        return
    if not await retire_pending_notice(card, runner_router, before_guidance=conv):
        _, visible = await asyncio.to_thread(_reload_target, card, store)
        await _finish(card, store, "undelivered" if visible else "withheld")
        return
    conv, visible = await asyncio.to_thread(_reload_target, card, store)
    if conv is None or not visible or card.expires_at <= time.time():
        await _finish(card, store, "undelivered" if visible else "withheld")
        return
    won, claimed = await _transition(card, store, "dispatch_started")
    if not won or claimed is None:
        if claimed is not None and claimed.state == "answered" and claimed.verdict == card.verdict:
            await _finish(claimed, store, "undelivered")
        else:
            await _publish_status(claimed or card, store, status="uncertain")
        return
    binding = card.payload["decline_guidance_binding"]

    async def recheck() -> None:
        saved = await asyncio.to_thread(store.get_detached_card, card.elicitation_id)
        if (
            saved is None
            or saved.session_id != claimed.session_id
            or saved.state != claimed.state
            or saved.verdict != claimed.verdict
            or saved.payload.get("decline_guidance_binding") != binding
            or saved.expires_at != claimed.expires_at
        ):
            raise _blocked()
        current, can_disclose = await asyncio.to_thread(_reload_target, claimed, store)
        if (
            not can_disclose
            or current is None
            or current.runner_id is None
            or not runner_router.runner_has_capability(current.runner_id, CAP_DECLINE_GUIDANCE)
            or claimed.expires_at <= time.time()
        ):
            raise _blocked()

    continuation_guidance: str | None = None
    state = _state()
    if state is not None:
        from omnigent.server.parent_approval_preference import read_effective_parent_guidance

        _, continuation_guidance = await asyncio.to_thread(
            read_effective_parent_guidance,
            getattr(state, "user_preferences_store", None),
            binding.get("owner"),
        )
    try:
        outcome = await _forward_decline_guidance(
            conv,
            guidance_notice(
                approval_ref=card.payload["aid"],
                elicitation_id=card.elicitation_id,
                session_id=card.session_id,
                turn_id=binding["turn_id"],
                feedback=intent["feedback"],
                from_parent=intent["parent_session_id"] is not None,
                decline_reason=intent.get("decline_reason"),
                next_step=intent.get("next_step"),
                continuation_guidance=continuation_guidance,
            ),
            message_id=intent["message_id"],
            thread_id=binding["thread_id"],
            turn_id=binding["turn_id"],
            runner_router=runner_router,
            conversation_store=store,
            recheck=recheck,
        )
    except Exception:
        _logger.warning("Approval guidance delivery could not be confirmed", exc_info=True)
        outcome = "uncertain"
    _, visible = await asyncio.to_thread(_reload_target, claimed, store)
    await _finish(claimed, store, outcome if visible else "withheld")
