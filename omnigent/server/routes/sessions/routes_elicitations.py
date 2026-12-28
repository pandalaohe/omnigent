"""Elicitation routes: resolve and get elicitations."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import (
    pending_elicitations,
)
from omnigent.runtime.policies.approval import _ELICITATION_MODE
from omnigent.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from omnigent.server.approval_advice import (
    is_agent_http_request,
    project_elicitation_for_caller,
)
from omnigent.server.approval_card_policy import (
    APPROVAL_CARD_MODE_LABEL_KEY,
    SessionCardMode,
)
from omnigent.server.auth import (
    LEVEL_EDIT,
    AuthProvider,
)
from omnigent.server.child_approvals import ApprovalAnswer, answer
from omnigent.server.decline_guidance import read_guidance_status
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._sessions.common import (
    _logger,
    _mcp_policy_refusals,
    _pending_policy_ask_writes,
    get_server_runner_router,
    set_server_runner_router,
)
from omnigent.server.routes._sessions.helpers import (
    _apply_pending_policy_ask_writes,
    _has_runner_tunnel_authority,
    _write_touched_label,
)
from omnigent.server.routes._sessions.orchestration import (
    _elicitation_resolve_scope,
    _resolve_elicitation,
    _resolve_harness,
)
from omnigent.server.schemas import (
    ElicitationResult,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import SUCCEEDED_BY_LABEL_KEY
from omnigent.stores.file_store import FileStore
from omnigent.stores.permission_store import PermissionStore

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT


class _ApprovalCardModePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: SessionCardMode


def _bound_runner_id(request: Request) -> str | None:
    token = request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER)
    try:
        return token_bound_runner_id(token) if token else None
    except RuntimeError:
        return None


class _ElicitationResolution(ElicitationResult):
    revision: int | None = Field(default=None, strict=True, ge=0, le=2**53 - 1)


def register_elicitations_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    file_store: FileStore | None = None,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    runner_tunnel_tokens: frozenset[str] | None = None,
) -> None:
    """Register the elicitations routes on router."""

    @router.post(
        "/sessions/{caller_id}/child-approvals/{target_id}/{elicitation_id}",
        include_in_schema=False,
        response_model=None,
    )
    async def answer_child_approval(
        request: Request,
        caller_id: str,
        target_id: str,
        elicitation_id: str,
        body: ApprovalAnswer,
    ) -> dict[str, str]:
        caller = await asyncio.to_thread(conversation_store.get_conversation, caller_id)
        if caller is None or not caller.runner_id or _bound_runner_id(request) != caller.runner_id:
            raise OmnigentError("The caller's bound runner is required", code=ErrorCode.FORBIDDEN)
        await _require_access_and_level(
            _get_user_id(request, auth_provider),
            target_id,
            ELICITATION_RESOLVE_LEVEL,
            permission_store,
            conversation_store,
        )
        return await answer(
            caller, target_id, elicitation_id, body, conversation_store, runner_router, file_store
        )

    @router.get(
        "/sessions/{caller_id}/child-approvals/{target_id}/{elicitation_id}",
        include_in_schema=False,
    )
    async def get_child_approval_status(
        request: Request, response: Response, caller_id: str, target_id: str, elicitation_id: str
    ) -> dict[str, str]:
        response.headers["Cache-Control"] = "no-store"
        runner_id = _bound_runner_id(request)
        reference = request.query_params.get("decision_ref", "")
        if runner_id is None or re.fullmatch(r"[0-9a-f]{32}", reference) is None:
            return {"status": "unavailable"}
        status = await read_guidance_status(
            conversation_store,
            target_id,
            elicitation_id,
            user_id=_get_user_id(request, auth_provider),
            reference=reference,
            app_state=request.app.state,
            runner_router=runner_router,
            parent_id=caller_id,
            parent_runner_id=runner_id,
        )
        if status == "blocked":
            return {"status": "blocked", "reason": "turn_failed"}
        return {"status": status}

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}/guidance-status",
        include_in_schema=False,
    )
    async def get_human_guidance_status(
        request: Request, response: Response, session_id: str, elicitation_id: str
    ) -> dict[str, str]:
        response.headers["Cache-Control"] = "no-store"
        if is_agent_http_request(request):
            return {"status": "unavailable"}
        return {
            "status": await read_guidance_status(
                conversation_store,
                session_id,
                elicitation_id,
                user_id=_get_user_id(request, auth_provider),
                reference=request.query_params.get("request_fingerprint", ""),
                app_state=request.app.state,
                runner_router=runner_router,
            )
        }

    @router.post(
        "/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def resolve_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: _ElicitationResolution,
    ) -> dict[str, bool | int | str]:
        """
        Resolve an outstanding elicitation by its URL (URL-based
        elicitation).

        The dedicated, RESTful counterpart to delivering a verdict
        via the ``type == "approval"`` event on
        ``POST /v1/sessions/{id}/events``. An elicitation request
        published in ``mode == "url"`` carries this endpoint's path
        as its ``params.url``; the client hits it directly with the
        MCP :class:`ElicitationResult` body instead of POSTing a
        generic approval event. The verdict routes through the
        shared :func:`_resolve_elicitation`, so resolution semantics
        are identical to the event path.

        The ``elicitation_id`` is taken from the URL rather than the
        body, so the unguessable id (``secrets.token_hex(16)``) is
        the capability scoping the resolution — combined with the
        :data:`ELICITATION_RESOLVE_LEVEL` gate below (edit, not owner:
        any collaborator who can drive the agent may answer it) and
        the server-side ownership check inside
        :func:`_resolve_elicitation`.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``. Taken from the URL
            path, not the body.
        :param body: The MCP-shaped verdict — ``action``
            (``"accept"`` / ``"decline"`` / ``"cancel"``) plus
            optional form ``content``.
        :returns: ``{"queued": False}`` after resolution; submitted form
            answers are saved as user conversation items.
        :raises OmnigentError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        from omnigent.server.permission_tiers import require_permission_protocol

        require_permission_protocol(
            request,
            harness=await asyncio.to_thread(
                _resolve_harness, conv, agent_store=agent_store, agent_cache=None
            ),
        )
        if _has_runner_tunnel_authority(
            request, conv, runner_tunnel_tokens
        ) or is_agent_http_request(request):
            raise OmnigentError(
                "Only a human user may resolve this approval card.",
                code=ErrorCode.FORBIDDEN,
            )
        _resolve_data = {
            "elicitation_id": elicitation_id,
            **body.model_dump(exclude={"revision"}, exclude_none=True),
        }
        from omnigent.server.host_restart_approval import authorize_restart_resolution

        authorize_restart_resolution(
            session_id,
            elicitation_id,
            user_id,
            body.action,
            request=request,
            auth_provider=auth_provider,
        )
        from omnigent.server.terminal_agent_access import authorize_terminal_access_resolution

        await authorize_terminal_access_resolution(
            session_id,
            elicitation_id,
            user_id,
            body.action,
            request=request,
            auth_provider=auth_provider,
            store=conversation_store,
        )
        question_ack: dict[str, str] | None = {} if body.revision is not None else None
        with _elicitation_resolve_scope(app_state=request.app.state, actor_user_id=user_id):
            resolve_args = (
                session_id,
                _resolve_data,
                runner_router,
                conversation_store,
                file_store,
            )
            if question_ack is None:
                await _resolve_elicitation(*resolve_args, human_user_id=user_id)
            else:
                await _resolve_elicitation(
                    *resolve_args, human_user_id=user_id, question_ack=question_ack
                )
        # A human answer counts as the caller's last interaction; a runner's
        # own resolve does not.
        if not _has_runner_tunnel_authority(request, conv, runner_tunnel_tokens):
            await _write_touched_label(conversation_store, conv, user_id)
        # Apply any policy writes deferred by the relay tool-call ASK gate
        # (e.g. a cost-budget checkpoint) now that the verdict is in.
        await _apply_pending_policy_ask_writes(
            session_id, conv, conversation_store, agent_store, _resolve_data
        )
        if question_ack is not None and body.revision is not None:
            return {"queued": False, **question_ack, "revision": body.revision}
        return {"queued": False}

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def get_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
    ) -> dict[str, Any]:
        """
        Return the state of a pending elicitation as JSON.

        Used by the frontend's standalone approval page
        (``/approve/:sessionId/:elicitationId``) to fetch the
        elicitation prompt and render approve/reject controls.
        The payload is read from the in-memory
        :mod:`omnigent.runtime.pending_elicitations` index — no
        database persistence required.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation,
            e.g. ``"elicit_abc123"``.
        :returns: JSON with ``status`` (``"pending"`` or
            ``"resolved"``), and when pending: ``message``,
            ``phase``, ``policy_name``, ``content_preview``. Native requests
            may include ``resolution`` (``"unanswered"`` or ``"confirmed"``)
            after clearing; absence alone does not prove native confirmation.
        :raises OmnigentError: 404 if the session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()

        policy = _pending_policy_ask_writes.get(elicitation_id) or _mcp_policy_refusals.get(
            elicitation_id
        )
        if (
            policy is not None
            and policy.mcp_approval is not None
            and policy.mcp_call_identity is not None
            and policy.mcp_call_identity[0] == session_id
            and policy.mcp_approval.verdict is not None
        ):
            return {"status": "resolved", "approval_action": policy.mcp_approval.verdict.action}

        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            resolution = pending_elicitations.native_resolution_for(session_id, elicitation_id)
            final = pending_elicitations.resolution_for(session_id, elicitation_id) or {}
            if not final:
                from omnigent.server.session_succession import question_was_carried

                if await asyncio.to_thread(
                    question_was_carried, conversation_store, conv, elicitation_id
                ):
                    final = {"reason": "carried"}
            return {
                "status": "resolved",
                **({"resolution": resolution} if resolution else {}),
                **({"approval_action": final["action"]} if "action" in final else {}),
                **{key: final[key] for key in ("reason", "answered_by") if key in final},
            }

        _conv_id, event = found
        params_value = event.get("params")
        params = params_value if isinstance(params_value, dict) else {}
        if params.get("target_session_id") not in (None, session_id):
            return {"status": "resolved"}
        if params.get("async_kind") == "question" and conv.labels.get(SUCCEEDED_BY_LABEL_KEY):
            from omnigent.server.session_succession import question_was_carried

            if await asyncio.to_thread(
                question_was_carried, conversation_store, conv, elicitation_id
            ):
                return {"status": "resolved", "reason": "carried"}

        if is_agent_http_request(request):
            projected_event = project_elicitation_for_caller(event, is_agent=True)
            projected_params_raw = projected_event.get("params")
            projected_params = (
                projected_params_raw if isinstance(projected_params_raw, dict) else {}
            )
            if pending_elicitations.is_blind_params(params):
                return {
                    "status": "pending",
                    "message": projected_params.get("message", "Approval pending (user-only)."),
                    "phase": params.get("phase", ""),
                    "policy_name": "",
                    "content_preview": "",
                    "approval_blind": True,
                    **{
                        key: params[key]
                        for key in ("approval_class", "approval_expiry")
                        if key in params
                    },
                }
            params = projected_params
        return {
            "status": "pending",
            "created_at": event.get("created_at"),
            "message": params.get("message", "Approval required"),
            "phase": params.get("phase", ""),
            "policy_name": params.get("policy_name", ""),
            "content_preview": params.get("content_preview", ""),
            **(
                {
                    key: params[key]
                    for key in ("interaction_id", "async_kind", "ask_user_question", "context")
                    if key in params
                }
                if params.get("async_kind") == "question" and not is_agent_http_request(request)
                else {}
            ),
            **{
                key: params[key]
                for key in (
                    "tool_name",
                    "cwd",
                    "command",
                    "full_command",
                    "command_sha256",
                    "command_incomplete",
                    "tool_input",
                    "native_delivery",
                    "approval_request_fingerprint",
                    "file_edit",
                    "permission_directories",
                    "terminal_access_owner",
                    "terminal_access_terminal_id",
                    "terminal_access_instance_id",
                    "terminal_access_host_id",
                    "terminal_access_tier",
                    "approval_class",
                    "approval_advice",
                    "approval_expiry",
                    "approval_blind",
                )
                if key in params
            },
        }

    @router.patch(
        "/sessions/{session_id}/approval-card-mode",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def set_session_approval_card_mode(
        request: Request,
        session_id: str,
        body: _ApprovalCardModePatch,
    ) -> dict[str, Any]:
        """Set or clear a human-only tighten-only approval card override for one session."""
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id
        )
        if conv is None:
            raise _session_not_found()
        if _has_runner_tunnel_authority(request, conv, runner_tunnel_tokens) or (
            is_agent_http_request(request)
        ):
            raise OmnigentError(
                "Only a human user may change session approval card mode.",
                code=ErrorCode.FORBIDDEN,
            )
        label_val = "" if body.mode == "inherit" else body.mode
        await asyncio.to_thread(
            conversation_store.set_labels,
            session_id,
            {APPROVAL_CARD_MODE_LABEL_KEY: label_val},
        )
        return {"session_id": session_id, "mode": body.mode}
