"""Approval advice generation, self-explanation wiring, C4 redaction, and blind enforcement."""

from __future__ import annotations

import asyncio
import copy
import logging
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Request

from omnigent.entities import MessageData
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.pending_elicitations import redact_for_c4_text, redact_value_for_c4
from omnigent.server.approval_card_policy import (
    ResolvedClassDecision,
    approval_class_metadata,
    format_expiry_window,
)
from omnigent.server.session_collab import AGENT_SESSION_HEADER

if TYPE_CHECKING:
    from omnigent.server.routes._sessions.orchestration import ElicitationRequestParams
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
    from omnigent.stores import ConversationStore

logger = logging.getLogger(__name__)

SELF_ADVICE_FALLBACK_DELAY_S = 20.0
AGENT_CONVERSATION_HEADER = "X-Omnigent-Conversation-Id"

_BLIND_GENERIC_MESSAGE = "Approval pending (user-only; details hidden from agents)."
_ADVICE_TASK_REF_ATTR = "approval_advice"
_FALLBACK_MAX_CHARS = 400

# custom-lint: disable-next=workspace-scoped-cache -- keyed by (session_id, elicitation_id)
_advice_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}


@dataclass(frozen=True)
class AdvicePlan:
    """Follow-up advice actions derived when stamping one approval card."""

    append_self_prompt: bool
    start_bg_mode: Literal["none", "self_fallback_timer", "model"]
    c4_redacted: bool


redact_for_c4_advice = redact_for_c4_text


def _same_detached_session(stored_session_id: str, session_id: str) -> bool:
    if stored_session_id == session_id:
        return True
    s1 = stored_session_id.removeprefix("conv_")
    s2 = session_id.removeprefix("conv_")
    if s1 == s2:
        return True
    try:
        return uuid.UUID(s1).bytes == uuid.UUID(s2).bytes
    except (ValueError, TypeError):
        return False


def _extract_tool_justification(
    params: Mapping[str, Any],
    tool_input: Mapping[str, Any] | None,
) -> str | None:
    sources: list[Mapping[str, Any]] = []
    if isinstance(tool_input, Mapping):
        sources.append(tool_input)
    raw_param_input = params.get("tool_input")
    if isinstance(raw_param_input, Mapping):
        sources.append(raw_param_input)
    for src in sources:
        for key in ("description", "justification", "reason", "explanation", "purpose"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())
    return None


def _extract_last_assistant_snippet(
    conversation_store: ConversationStore | None,
    session_id: str,
) -> str | None:
    if conversation_store is None:
        return None
    try:
        page = conversation_store.list_items(
            session_id,
            type="message",
            order="desc",
            limit=10,
        )
    except Exception:
        logger.debug("Assistant message fallback lookup failed for %s", session_id, exc_info=True)
        return None
    items = getattr(page, "data", None)
    if items is None:
        items = getattr(page, "items", ())
    for item in items or ():
        if not isinstance(item.data, MessageData) or item.data.is_meta:
            continue
        if item.data.role != "assistant":
            continue
        parts: list[str] = []
        for block in item.data.content:
            btype = block.get("type")
            text = block.get("text")
            if btype in {"output_text", "text"} and isinstance(text, str) and text.strip():
                parts.append(text.strip())
        combined = " ".join("\n".join(parts).split()).strip()
        if not combined:
            continue
        return combined
    return None


def extract_call_fallback_explanation(
    params: Mapping[str, Any],
    conversation_store: ConversationStore | None,
    session_id: str,
    *,
    tool_input: Mapping[str, Any] | None = None,
    redact: bool = False,
) -> str | None:
    """Build a zero-LLM explanation from tool call description/justification and last message."""

    def snippet(text: str, limit: int) -> str:
        if redact:
            # Never scan unbounded sources or clip a credential before scrubbing it.
            if len(text) > _FALLBACK_MAX_CHARS:
                return "[REDACTED]"
            text = redact_for_c4_advice(text)
        return text[:limit]

    parts: list[str] = []
    tool_reason = _extract_tool_justification(params, tool_input)
    if tool_reason:
        parts.append(f"Request reason: {snippet(tool_reason, 200)}")
    assistant_tail = _extract_last_assistant_snippet(conversation_store, session_id)
    if assistant_tail:
        parts.append(f"Session context: {snippet(assistant_tail, 240)}")
    if not parts:
        return None
    explanation = " | ".join(parts).strip()
    if redact:
        explanation = redact_for_c4_advice(explanation)
    return explanation[:_FALLBACK_MAX_CHARS] or None


def build_self_advice_prompt(
    session_id: str,
    elicitation_id: str,
    *,
    approval_class: str | None = None,
) -> str:
    """Return the concise async instruction telling the session to self-explain its own card."""
    extra = (
        " Never include secret values or credentials in your note."
        if approval_class == "C4"
        else ""
    )
    return (
        " Before re-trying or moving on, briefly explain to the user why you need this "
        f"operation by calling sys_approval_answer(session_id={session_id!r}, "
        f"elicitation_id={elicitation_id!r}, decision='pass_to_user', "
        "reason='self-explanation', note='<1-2 plain sentences>', "
        "recommend='approve' or 'decline')."
        " You cannot approve or decline your own card." + extra
    )


def build_advice_unavailable(
    source: Literal["self", "mother", "model"],
    reason: str,
    *,
    c4_redacted: bool = False,
) -> dict[str, Any]:
    """Return an explicit unavailable advice payload for UI rendering."""
    return {
        "source": source,
        "status": "unavailable",
        "reason": reason,
        "c4_redacted": c4_redacted,
        "updated_at": int(time.time()),
    }


def stamp_approval_card_metadata(
    params: ElicitationRequestParams,
    *,
    session_id: str,
    decision: ResolvedClassDecision,
    conversation_store: ConversationStore | None,
    is_async: bool,
    mother_offer_mode: Literal["answer", "note_only"] | None,
    tool_input: Mapping[str, Any] | None = None,
) -> AdvicePlan:
    """Stamp K1 class/expiry/blind/advice metadata onto params before card publication."""
    params.approval_class = approval_class_metadata(decision.approval_class)
    params.approval_expiry = {
        "expires_at": int(time.time() + decision.timeout_s),
        "timeout_s": max(1, round(decision.timeout_s)),
        "timeout_action": decision.timeout_action,
        "window_label": format_expiry_window(decision.timeout_s),
    }
    params.approval_blind = decision.degree == "blind"
    params.approval_mother_first = decision.mother_first_for_children  # type: ignore[attr-defined]
    params.approval_policy_degree = decision.degree  # type: ignore[attr-defined]
    params.approval_advice_source = decision.effective_advice_source  # type: ignore[attr-defined]

    c4_redacted = bool(decision.c4_redacted and decision.degree != "blind")
    if decision.degree == "blind":
        params.approval_advice = {"source": "blind", "status": "blind"}
        return AdvicePlan(append_self_prompt=False, start_bg_mode="none", c4_redacted=False)

    if mother_offer_mode is not None:
        params.approval_advice = {
            "source": "mother",
            "status": "loading",
            "c4_redacted": c4_redacted,
        }
        return AdvicePlan(
            append_self_prompt=False,
            start_bg_mode="none",
            c4_redacted=c4_redacted,
        )

    if decision.effective_advice_source == "off":
        params.approval_advice = {"source": "off", "status": "off"}
        return AdvicePlan(append_self_prompt=False, start_bg_mode="none", c4_redacted=False)

    if decision.effective_advice_source == "model":
        params.approval_advice = {
            "source": "model",
            "status": "loading",
            "c4_redacted": c4_redacted,
        }
        return AdvicePlan(
            append_self_prompt=False,
            start_bg_mode="model",
            c4_redacted=c4_redacted,
        )

    # Default: session_explanation ("自问自答" on async; call fallback on blocking)
    if is_async:
        params.approval_advice = {
            "source": "self",
            "status": "awaiting_self",
            "c4_redacted": c4_redacted,
        }
        return AdvicePlan(
            append_self_prompt=True,
            start_bg_mode="self_fallback_timer",
            c4_redacted=c4_redacted,
        )

    raw_params = params.model_dump(mode="json")
    fallback_text = extract_call_fallback_explanation(
        raw_params,
        conversation_store,
        session_id,
        tool_input=tool_input,
        redact=c4_redacted,
    )
    if fallback_text:
        params.approval_advice = {
            "source": "self",
            "status": "fallback",
            "explanation": fallback_text,
            "c4_redacted": c4_redacted,
            "updated_at": int(time.time()),
        }
    else:
        params.approval_advice = build_advice_unavailable(
            "self",
            "This path pauses the session turn and no tool description or context was attached.",
            c4_redacted=c4_redacted,
        )
    return AdvicePlan(
        append_self_prompt=False,
        start_bg_mode="none",
        c4_redacted=c4_redacted,
    )


def prepare_card_advice_for_decision(
    params: ElicitationRequestParams,
    *,
    session_id: str,
    decision: ResolvedClassDecision,
    conversation_store: ConversationStore | None,
    is_async: bool,
    tool_input: Mapping[str, Any] | None = None,
) -> AdvicePlan:
    """Resolve mother-offer eligibility (sync) and stamp K1 + advice metadata onto params."""
    mother_mode: Literal["answer", "note_only"] | None = None
    effective_decision = decision
    if conversation_store is not None:
        from omnigent.server.child_approvals import will_offer_to_mother
        from omnigent.server.parent_approval_preference import (
            V2_FAIL_CLOSED_REASONS,
            resolve_effective_parent_level,
        )
        from omnigent.server.routes._sessions.orchestration import (
            _get_relay_auto_rotation_app_state,
        )

        app_state = _get_relay_auto_rotation_app_state(conversation_store)
        child_conv = conversation_store.get_conversation(session_id)
        if (
            app_state is not None
            and child_conv is not None
            and child_conv.parent_conversation_id is not None
            and child_conv.root_conversation_id
        ):
            root_conv = conversation_store.get_conversation(child_conv.root_conversation_id)
            if root_conv is not None:
                v2_level, v2_reason = resolve_effective_parent_level(
                    child_conv,
                    root_conv,
                    decision.approval_class,
                    conversation_store,
                    app_state,
                )
                if v2_level == "hidden":
                    from dataclasses import replace as _dc_replace

                    effective_decision = _dc_replace(
                        decision,
                        degree="blind",
                        effective_advice_source="off",
                        mother_first_for_children=False,
                        c4_redacted=False,
                    )
                elif v2_level is None and v2_reason in V2_FAIL_CLOSED_REASONS:
                    from dataclasses import replace as _dc_replace

                    effective_decision = _dc_replace(
                        decision,
                        mother_first_for_children=False,
                    )
                elif v2_level in {"advice", "approve"} and effective_decision.degree == "blind":
                    from dataclasses import replace as _dc_replace

                    next_advice = (
                        effective_decision.effective_advice_source
                        if effective_decision.effective_advice_source != "off"
                        else "session_explanation"
                    )
                    effective_decision = _dc_replace(
                        decision,
                        degree="advise",
                        effective_advice_source=next_advice,
                        mother_first_for_children=True,
                        c4_redacted=(decision.approval_class == "C4"),
                    )
        if effective_decision.degree != "blind" and effective_decision.mother_first_for_children:
            mother_mode = will_offer_to_mother(
                session_id,
                {
                    **params.model_dump(mode="json"),
                    "approval_class": {"code": effective_decision.approval_class},
                    "approval_policy_degree": effective_decision.degree,
                    "approval_advice_source": effective_decision.effective_advice_source,
                    "approval_mother_first": effective_decision.mother_first_for_children,
                    "approval_blind": effective_decision.degree == "blind",
                },
                conversation_store,
            )
    return stamp_approval_card_metadata(
        params,
        session_id=session_id,
        decision=effective_decision,
        conversation_store=conversation_store,
        is_async=is_async,
        mother_offer_mode=mother_mode,
        tool_input=tool_input,
    )


async def persist_advice_to_detached_card(
    conversation_store: ConversationStore | None,
    session_id: str,
    elicitation_id: str,
    advice: Mapping[str, Any],
) -> None:
    """Persist updated advice inside the matching detached card payload, if one exists."""
    if conversation_store is None:
        return

    def _patch() -> None:
        try:
            records = conversation_store.list_detached_cards()
        except Exception:  # noqa: BLE001
            return
        card = next(
            (
                c
                for c in records
                if c.elicitation_id == elicitation_id
                and _same_detached_session(c.session_id, session_id)
            ),
            None,
        )
        if card is None:
            return
        new_payload = {**card.payload, "approval_advice": dict(advice)}
        try:
            conversation_store.update_detached_card(elicitation_id, payload=new_payload)
        except Exception:
            logger.debug(
                "Detached card advice persist failed for %s/%s",
                session_id,
                elicitation_id,
                exc_info=True,
            )

    await asyncio.to_thread(_patch)


async def publish_advice_update(
    session_id: str,
    elicitation_id: str,
    advice: Mapping[str, Any],
    conversation_store: ConversationStore | None,
    *,
    only_if_status_in: set[str] | None = None,
) -> bool:
    """Update a live pending card's advice in place and broadcast an advice_update event."""
    from omnigent.server.child_approvals import (
        _mirror_to_ancestors_best_effort,
        card_lock,
    )

    advice_copy = dict(advice)
    updated_event: dict[str, Any] | None = None
    async with card_lock(session_id, elicitation_id):
        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            return False
        event = found[1]
        params = event.get("params")
        if not isinstance(params, dict):
            return False
        if pending_elicitations.is_blind_params(params):
            return False
        if only_if_status_in is not None:
            existing = params.get("approval_advice")
            cur_status = existing.get("status") if isinstance(existing, Mapping) else None
            if cur_status not in only_if_status_in:
                return False
        params["approval_advice"] = advice_copy
        updated_event = {**copy.deepcopy(event), "advice_update": True}
        session_stream.publish(session_id, updated_event)

    await persist_advice_to_detached_card(
        conversation_store, session_id, elicitation_id, advice_copy
    )
    if conversation_store is not None and updated_event is not None:
        await _mirror_to_ancestors_best_effort(conversation_store, session_id, updated_event)
    return True


def cancel_advice_task(
    session_id: str,
    elicitation_id: str,
    *,
    expected_task: asyncio.Task[None] | None = None,
) -> None:
    """Cancel any pending background advice/fallback task for one elicitation."""
    key = (session_id, elicitation_id)
    if expected_task is not None and _advice_tasks.get(key) is not expected_task:
        return
    task = _advice_tasks.pop(key, None)
    if task is not None and not task.done():
        task.cancel()


async def cancel_all_advice_tasks() -> None:
    """Cancel and drain all active advice background tasks (lifespan / test teardown)."""
    tasks = list(_advice_tasks.values())
    _advice_tasks.clear()
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def start_advice_background_task(
    *,
    session_id: str,
    elicitation_id: str,
    mode: Literal["self_fallback_timer", "model"],
    params: Mapping[str, Any],
    conversation_store: ConversationStore | None,
    prefs_store: SqlAlchemyUserPreferencesStore | None = None,
    owner_id: str | None = None,
    approval_class: str | None = None,
    c4_redacted: bool = False,
    published: asyncio.Event | None = None,
) -> asyncio.Task[None]:
    """Launch background self-fallback timer or configured-model advisor after publish."""
    key = (session_id, elicitation_id)
    cancel_advice_task(session_id, elicitation_id)
    params_snapshot = dict(params)

    async def _run() -> None:
        try:
            if published is not None:
                try:
                    await asyncio.wait_for(published.wait(), timeout=2.0)
                except TimeoutError:
                    return
            if mode == "self_fallback_timer":
                delay_s = max(0.0, float(SELF_ADVICE_FALLBACK_DELAY_S))
                await asyncio.sleep(delay_s)
                found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
                live_params = (
                    found[1].get("params")
                    if found is not None and isinstance(found[1].get("params"), Mapping)
                    else params_snapshot
                )
                fallback = await asyncio.to_thread(
                    extract_call_fallback_explanation,
                    live_params,
                    conversation_store,
                    session_id,
                    redact=c4_redacted,
                )
                if fallback:
                    advice_payload: dict[str, Any] = {
                        "source": "self",
                        "status": "fallback",
                        "explanation": fallback,
                        "c4_redacted": c4_redacted,
                        "updated_at": int(time.time()),
                    }
                else:
                    msg = (
                        "Session did not attach an explanation and no call "
                        "description was present."
                    )
                    advice_payload = build_advice_unavailable(
                        "self",
                        msg,
                        c4_redacted=c4_redacted,
                    )
                await publish_advice_update(
                    session_id,
                    elicitation_id,
                    advice_payload,
                    conversation_store,
                    only_if_status_in={"awaiting_self"},
                )
                return

            # mode == "model"
            from omnigent.server.permission_reviewer import advise_with_model

            advice_payload = await advise_with_model(
                prefs_store=prefs_store,
                owner_id=owner_id or "local",
                params=params_snapshot,
                approval_class=approval_class,
                c4_redacted=c4_redacted,
            )
            await publish_advice_update(
                session_id,
                elicitation_id,
                advice_payload,
                conversation_store,
                only_if_status_in={"loading"},
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "Background advice task failed for %s/%s (%s)",
                session_id,
                elicitation_id,
                mode,
                exc_info=True,
            )

    task = asyncio.create_task(_run())
    _advice_tasks[key] = task

    def _cleanup(done: asyncio.Task[None]) -> None:
        if _advice_tasks.get(key) is done:
            _advice_tasks.pop(key, None)

    task.add_done_callback(_cleanup)
    return task


def is_agent_http_request(request: Request | None) -> bool:
    """Return whether an HTTP request comes from a runner/agent caller rather than human UI."""
    if request is None:
        return False
    if getattr(getattr(request, "state", None), "auth_purpose", None) == "runner":
        return True
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    if (headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip():
        return True
    if ORCHESTRATION_SOURCE_HEADER in headers or AGENT_SESSION_HEADER in headers:
        return True
    return bool((headers.get(AGENT_CONVERSATION_HEADER) or "").strip())


def redact_blind_elicitation_event(event: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive tool/prompt details from blind approval cards returned to agent callers."""
    params = event.get("params")
    if not isinstance(params, Mapping) or not pending_elicitations.is_blind_params(params):
        return event
    redacted_params: dict[str, Any] = {
        "mode": params.get("mode", "form"),
        "message": _BLIND_GENERIC_MESSAGE,
        "approval_blind": True,
    }
    for key in ("phase", "approval_class", "approval_expiry", "async_kind"):
        if key in params:
            redacted_params[key] = copy.deepcopy(params[key])
    if "approval_advice" in params:
        redacted_params["approval_advice"] = {"source": "blind", "status": "blind"}
    redacted_event: dict[str, Any] = {
        key: copy.deepcopy(event[key])
        for key in ("type", "elicitation_id", "method", "sequence_number")
        if key in event
    }
    redacted_event["params"] = redacted_params
    return redacted_event


def _is_c4_event_params(params: Mapping[str, Any]) -> bool:
    cls_meta = params.get("approval_class")
    if isinstance(cls_meta, Mapping) and cls_meta.get("code") == "C4":
        return True
    advice = params.get("approval_advice")
    return isinstance(advice, Mapping) and advice.get("c4_redacted") is True


_C4_ALLOWLISTED_META_KEYS = (
    "mode",
    "url",
    "phase",
    "policy_name",
    "tool_name",
    "approval_class",
    "approval_expiry",
    "approval_advice",
    "approval_blind",
    "approval_mother_first",
    "approval_policy_degree",
    "approval_advice_source",
    "async_kind",
    "approval_ref",
    "triage",
)
_C4_ALLOWLISTED_SCRUB_KEYS = (
    "message",
    "content_preview",
    "command",
    "file_edit",
    "tool_input",
    "requestedSchema",
    "ask_user_question",
)


def redact_c4_elicitation_event(event: dict[str, Any]) -> dict[str, Any]:
    """Allowlist and recursively scrub C4 approval params before returning to agents."""
    params = event.get("params")
    if not isinstance(params, Mapping) or not _is_c4_event_params(params):
        return event
    scrubbed_params: dict[str, Any] = {}
    for key in _C4_ALLOWLISTED_META_KEYS:
        if key in params:
            val = copy.deepcopy(params[key])
            scrubbed_params[key] = (
                redact_value_for_c4(val) if key in {"approval_advice", "triage"} else val
            )
    for key in _C4_ALLOWLISTED_SCRUB_KEYS:
        if key in params:
            scrubbed_params[key] = redact_value_for_c4(copy.deepcopy(params[key]))
    if "cwd" in params:
        scrubbed_params["cwd"] = "[redacted-path]"
    cloned = copy.deepcopy(event)
    cloned["params"] = scrubbed_params
    return cloned


def project_elicitation_for_caller(event: dict[str, Any], *, is_agent: bool) -> dict[str, Any]:
    """Apply blind isolation and C4 secret redaction for agent/runner HTTP/SSE callers."""
    if not is_agent:
        return event
    params = event.get("params")
    if not isinstance(params, Mapping):
        return event
    if pending_elicitations.is_blind_params(params):
        return redact_blind_elicitation_event(event)
    if _is_c4_event_params(params):
        return redact_c4_elicitation_event(event)
    return event
