"""Session succession routes: handover recording and durable succession.

``POST /v1/sessions/{session_id}/handover`` records the calling session's
handover note (and optionally asks its runner to rotate it at turn end).
``POST /v1/sessions/{session_id}/succession`` is the single entry point the
rotation paths call after a successor exists. A fresh call moves the live
children in one store transaction and runs the phase engine inline; a call
on an existing receipt resumes it at whatever phase it stopped.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import replace
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.db.utils import generate_task_id
from omnigent.debug_logging import add_audit_attrs
from omnigent.entities import Conversation, ErrorData, MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.mcp_selection import MCP_SELECTION_PREFIX
from omnigent.member_snapshot import LIBRARY_AGENT_TEMPLATE_LABEL_KEY
from omnigent.permission_tiers import PermissionTier
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.routing import RunnerRouter
from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.auto_rotation import (
    ATTEMPT_COMPACTIONS_LABEL_KEY,
    ATTEMPT_ITEM_LABEL_KEY,
    ATTEMPT_LABEL_KEY,
    COMPACTIONS_AFTER_LABEL_KEY,
    DRAFT_LABEL_KEY,
    FAILED_ATTEMPT_LABEL_KEY,
    FRESH_ROUND_LABEL_KEY,
    INJECTED_AT_LABEL_KEY,
    INJECTED_ATTEMPT_LABEL_KEY,
    INJECTED_REVISION_LABEL_KEY,
    NOTICED_COUNT_LABEL_KEY,
    RECONCILED_CLEAR_LABEL_KEY,
    _label_int,
    attempt_failed,
    auto_rotation_for,
    rotation_attempt,
    rotation_injected,
)
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY
from omnigent.server.handover_notes import handover_stable_id
from omnigent.server.managed_hosts import managed_repo_labels, read_managed_repo_workspaces
from omnigent.server.permission_tiers import (
    AGY_PERMISSION_TIER_LABEL_KEY,
    TIER_HARNESSES,
    ConfirmedPermissionState,
    permission_tier_active,
    read_permission_state,
)
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access as _require_access,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY
from omnigent.server.routes._session_create_validation import (
    agent_default_model,
    load_effort_catalog,
    require_session_effort,
    session_acp_harness,
)
from omnigent.server.routes._sessions.common import _LAST_CONTEXT_TOKENS_LABEL_KEY
from omnigent.server.routes._sessions.helpers import (
    _native_coding_agent_for_session,
    _publish_external_conversation_item,
    _resolve_harness,
)
from omnigent.server.routes._sessions.orchestration import (
    _is_host_admission_lease_busy,
    _retry_host_admission_lease,
)
from omnigent.server.routes.sessions.routes_lineage import register_lineage_routes
from omnigent.server.schemas import (
    SessionCompactionCountChangedEvent,
    SessionHandoverRequest,
    SessionSuccessionRequest,
)
from omnigent.server.session_succession import (
    advance_succession,
    commit_succession_move,
    ensure_extractive_handover_item,
)
from omnigent.session_liveness import derive_liveness
from omnigent.stores import AgentStore
from omnigent.stores.conversation_store import (
    HANDOVER_ITEM_LABEL_KEY,
    PROJECT_LABEL_KEY,
    ROTATE_REQUESTED_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    ConversationStore,
    LabelGroupChange,
    SuccessionRefusedError,
)
from omnigent.stores.peer_message_store import PeerMessageStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.reasoning_effort import EFFORT_SOURCE_LABEL_KEY, EffortSource

_logger = logging.getLogger(__name__)

#: The only native harnesses whose rotation (a new session taking over the
#: old one's live children) this fork's runner implements.
_ROTATION_NATIVE_HARNESSES = frozenset(
    {"claude-native", "codex-native", "pi", "pi-native", "antigravity-native", "ag-acp"}
)

#: Visible notice persisted alongside ``omnigent.rotate_requested``.
_ROTATE_NOTICE = (
    "Rotation requested: this session moves to a new session once the current turn ends and "
    "the session is idle. If it cannot, a notice follows."
)


def _fresh_pi_launch_args(args: list[str] | None) -> list[str] | None:
    """Keep launch options while dropping native transcript/session selectors."""
    if args is None:
        return None
    with_value = {"--session-dir", "--session", "--session-id", "--fork"}
    standalone = {"--continue", "-c", "--resume", "-r", "--no-session"}
    kept: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
        elif arg in with_value:
            skip_value = True
        elif arg in standalone or any(
            arg.startswith(f"{flag}=") for flag in with_value | standalone
        ):
            continue
        else:
            kept.append(arg)
    return kept


def _successor_labels(
    source: Conversation,
    harness: str,
    tier: PermissionTier | None,
    *,
    effort_source: EffortSource | None = None,
) -> dict[str, str]:
    """Copy configuration labels only; mint fresh permission authority."""
    retained = {
        key: value
        for key, value in source.labels.items()
        if key
        in {
            WRAPPER_LABEL_KEY,
            UI_MODE_LABEL_KEY,
            WORKTREE_ROOT_LABEL_KEY,
            PROJECT_LABEL_KEY,
            CHILD_CAP_LABEL_KEY,
            "omnigent.auto_rotation",
            "omnigent.auto_rotation.compactions",
            "omnigent.auto_rotation.remaining_pct",
        }
        or key.startswith(MCP_SELECTION_PREFIX)
        or not key.startswith(("omnigent.", "omnigent:", "cost_control."))
    }
    if harness in {"codex-native", "claude-native", "antigravity-native"}:
        from omnigent.native._native_session_labels import replacement_session_labels

        retained = replacement_session_labels(source.labels)
        bridge_key = f"omnigent.{harness.replace('-', '_')}.bridge_id"
        retained[bridge_key] = source.labels.get(bridge_key, source.id)
    if effort_source is not None:
        retained[EFFORT_SOURCE_LABEL_KEY] = effort_source
    elif EFFORT_SOURCE_LABEL_KEY in source.labels and EFFORT_SOURCE_LABEL_KEY not in retained:
        retained[EFFORT_SOURCE_LABEL_KEY] = source.labels[EFFORT_SOURCE_LABEL_KEY]
    if LIBRARY_AGENT_TEMPLATE_LABEL_KEY in source.labels:
        retained[LIBRARY_AGENT_TEMPLATE_LABEL_KEY] = source.labels[
            LIBRARY_AGENT_TEMPLATE_LABEL_KEY
        ]
    if SCHEDULED_TASK_ORIGIN_LABEL_KEY in source.labels:
        # The prepared successor inherits the original host and worktree.
        for key in (
            SCHEDULED_TASK_ORIGIN_LABEL_KEY,
            SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
        ):
            if key in source.labels:
                retained[key] = source.labels[key]
        retained.update(managed_repo_labels(read_managed_repo_workspaces(source.labels)))
    if tier is not None:
        if harness in TIER_HARNESSES or harness == "ag-acp":
            retained.update(ConfirmedPermissionState(tier, 1, "ready").labels(harness))
        elif harness == "antigravity-native":
            retained[AGY_PERMISSION_TIER_LABEL_KEY] = tier
    return retained


def _rotate_notice_stable_id(handover_item_id: str) -> str:
    """Return the dedupe id for the rotation notice of one handover item."""
    return hashlib.sha256(f"session_rotate:{handover_item_id}".encode()).hexdigest()[:32]


def _successor_refused(session_id: str, reason: str, message: str) -> JSONResponse:
    error = OmnigentError(message, code=ErrorCode.CONFLICT)
    add_audit_attrs(
        code=error.code,
        http_status=error.http_status,
        error_category=error.category.value,
        error_impact=error.impact.value,
        error_phase=error.phase.value,
        successor_refusal_reason=reason,
    )
    _logger.warning(
        "Successor creation refused: session=%s reason=%s detail=%s", session_id, reason, message
    )
    return JSONResponse(
        status_code=error.http_status,
        content={"error": {"code": error.code, "reason": reason, "message": message}},
    )


def register_succession_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    peer_message_store: PeerMessageStore | None = None,
    agent_store: AgentStore | None = None,
) -> None:
    """Register the handover and succession routes on ``router``."""

    register_lineage_routes(
        router,
        conversation_store=conversation_store,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )

    def _handover_agent_name(conversation: Conversation) -> str:
        """Name the speaker of the server-authored handover item."""
        agent = (
            agent_store.get(conversation.agent_id)
            if agent_store is not None and conversation.agent_id
            else None
        )
        return agent.name if agent is not None else conversation.agent_id or "omnigent"

    @router.post("/sessions/{session_id}/handover/injection", response_model=None)
    async def claim_rotation_injection(
        request: Request, session_id: str, body: dict[str, str]
    ) -> dict[str, str]:
        """Durably consume one request before its runner can send a rotation command."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access_and_level(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        revision = _label_int(body.get("archive_revision"))
        if revision is None:
            raise OmnigentError("Invalid rotation revision", code=ErrorCode.INVALID_INPUT)
        outcome = "not_requested"
        changed_round = False
        binding_token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        bound_runner = token_bound_runner_id(binding_token) if binding_token else None

        def claim(labels: dict[str, str]) -> LabelGroupChange:
            nonlocal outcome, changed_round
            outcome = "not_requested"
            changed_round = False
            latest = conversation_store.get_conversation(session_id)
            if (
                latest is None
                or latest.archived
                or latest.parent_conversation_id is not None
                or latest.archive_revision != revision
                or labels.get(SUCCEEDED_BY_LABEL_KEY)
            ):
                return LabelGroupChange({}, set())
            observed_at_raw = body.get("clear_observed_at", "")
            observed_at = _label_int(observed_at_raw, 1) if len(observed_at_raw) <= 15 else None
            clear_receipt = f"{revision}:{body.get('attempt', '')}:{observed_at}"
            if "clear_observed_at" in body and (
                bound_runner is None or bound_runner != latest.runner_id
            ):
                raise OmnigentError(
                    "Clear confirmation requires the bound runner", code=ErrorCode.FORBIDDEN
                )
            if labels.get(ROTATE_REQUESTED_LABEL_KEY) != str(revision):
                if (
                    observed_at is not None
                    and labels.get(RECONCILED_CLEAR_LABEL_KEY) == clear_receipt
                ):
                    outcome = "reconciled"
                return LabelGroupChange({}, set())
            native = _native_coding_agent_for_session(latest)
            harness = (
                native.harness
                if native is not None
                else _resolve_harness(latest, agent_store=agent_store)
            )
            if harness not in _ROTATION_NATIVE_HARNESSES:
                return LabelGroupChange({}, set())
            if labels.get(ATTEMPT_LABEL_KEY, "") != body.get("attempt", ""):
                return LabelGroupChange({}, set())
            attempt = rotation_attempt(labels, revision)
            if "clear_observed_at" in body:
                if harness != "claude-native" or not rotation_injected(
                    replace(latest, labels=labels)
                ):
                    return LabelGroupChange({}, set())
                claimed_at = _label_int(labels.get(INJECTED_AT_LABEL_KEY), 1)
                if claimed_at is None:
                    # Older claims have a handover item but no claim timestamp.
                    item_id = labels.get(ATTEMPT_ITEM_LABEL_KEY) or labels.get(
                        HANDOVER_ITEM_LABEL_KEY
                    )
                    item = conversation_store.get_item(session_id, item_id) if item_id else None
                    claimed_at = item.created_at * 1_000 if item is not None else None
                if observed_at is None or claimed_at is None or observed_at < claimed_at:
                    return LabelGroupChange({}, set())
                compactions = conversation_store.list_items(
                    session_id, type="compaction", order="desc", limit=1
                ).data
                updates = {RECONCILED_CLEAR_LABEL_KEY: clear_receipt}
                if compactions:
                    updates[COMPACTIONS_AFTER_LABEL_KEY] = (
                        f"{int(time.time())}:{compactions[0].id}"
                    )
                outcome = "reconciled"
                changed_round = True
                return LabelGroupChange(
                    updates,
                    {
                        ROTATE_REQUESTED_LABEL_KEY,
                        ATTEMPT_LABEL_KEY,
                        ATTEMPT_ITEM_LABEL_KEY,
                        ATTEMPT_COMPACTIONS_LABEL_KEY,
                        DRAFT_LABEL_KEY,
                        FAILED_ATTEMPT_LABEL_KEY,
                        INJECTED_ATTEMPT_LABEL_KEY,
                        INJECTED_REVISION_LABEL_KEY,
                        INJECTED_AT_LABEL_KEY,
                        FRESH_ROUND_LABEL_KEY,
                        NOTICED_COUNT_LABEL_KEY,
                        COMPACTIONS_AFTER_LABEL_KEY,
                        _LAST_CONTEXT_TOKENS_LABEL_KEY,
                    }
                    - updates.keys(),
                )
            if body.get("released") == "true":
                if labels.get(INJECTED_ATTEMPT_LABEL_KEY) != attempt:
                    return LabelGroupChange({}, set())
                # Nothing was typed: undo this claim. Without an attempt id the claim
                # also fenced by revision, and any earlier revision mark was lower.
                outcome = "released"
                released = {INJECTED_ATTEMPT_LABEL_KEY, DRAFT_LABEL_KEY, INJECTED_AT_LABEL_KEY}
                if not labels.get(ATTEMPT_LABEL_KEY):
                    released.add(INJECTED_REVISION_LABEL_KEY)
                return LabelGroupChange({}, released)
            if body.get("input_cleared") == "true":
                if labels.get(INJECTED_ATTEMPT_LABEL_KEY) == attempt:
                    outcome = "unconfirmed"
                    return LabelGroupChange({}, {DRAFT_LABEL_KEY})
                return LabelGroupChange({}, set())
            if body.get("draft_may_remain") == "true":
                if labels.get(INJECTED_ATTEMPT_LABEL_KEY) == attempt:
                    outcome = "draft_may_remain"
                    return LabelGroupChange({DRAFT_LABEL_KEY: "true"}, set())
                return LabelGroupChange({}, set())
            if labels.get(INJECTED_ATTEMPT_LABEL_KEY) == attempt:
                outcome = "unconfirmed"
                return LabelGroupChange({}, set())
            if labels.get(DRAFT_LABEL_KEY):
                outcome = "draft_may_remain"
                return LabelGroupChange({}, set())
            if attempt_failed(replace(latest, labels=labels)):
                return LabelGroupChange({}, set())
            injected = _label_int(labels.get(INJECTED_REVISION_LABEL_KEY))
            if not labels.get(ATTEMPT_LABEL_KEY) and injected is not None and injected >= revision:
                outcome = "unconfirmed"
                return LabelGroupChange({}, set())
            outcome = "claimed"
            claimed_at_raw = body.get("injection_started_at", "")
            claimed_at = (
                _label_int(claimed_at_raw, 1)
                if len(claimed_at_raw) <= 15
                and bound_runner is not None
                and bound_runner == latest.runner_id
                else None
            )
            return LabelGroupChange(
                {
                    INJECTED_REVISION_LABEL_KEY: str(revision),
                    INJECTED_ATTEMPT_LABEL_KEY: attempt,
                    INJECTED_AT_LABEL_KEY: str(claimed_at or time.time_ns() // 1_000_000),
                    **({DRAFT_LABEL_KEY: "true"} if harness not in {"pi", "ag-acp"} else {}),
                },
                set(),
            )

        await asyncio.to_thread(
            conversation_store.mutate_label_group, session_id, "omnigent.", claim
        )
        if changed_round:
            session_stream.publish(
                session_id,
                SessionCompactionCountChangedEvent(
                    type="session.compaction_count.changed"
                ).model_dump(exclude_none=True),
            )
        return {"status": outcome}

    @router.post("/sessions/{session_id}/successor", status_code=200, response_model=None)
    async def create_session_successor(
        request: Request, session_id: str
    ) -> dict[str, str] | JSONResponse:
        """Create or recover a successor before its runner can initialize it."""
        user_id = _get_user_id(request, auth_provider)
        source = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if source is None:
            raise _session_not_found()

        async def require_edit() -> None:
            # An edit grant may be revoked on another replica while we wait.
            await _require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )

        await require_edit()
        if request.headers.get("X-Omnigent-If-Stopped") == "1" and (
            source.archived
            or source.live_status in ("running", "waiting")
            or source.task_board_liveness is None
            or derive_liveness(source.task_board_liveness, now=time.time(), online=True)
            not in ("stopped", "failed")
        ):
            return _successor_refused(session_id, "source_active", "Session is no longer stopped")
        if source.parent_conversation_id is not None:
            return _successor_refused(session_id, "not_top_level", "Child sessions cannot rotate")
        if not source.agent_id:
            return _successor_refused(session_id, "missing_agent", "Source session has no agent")
        if not source.runner_id:
            return _successor_refused(session_id, "missing_runner", "Source session has no runner")
        harness = await asyncio.to_thread(_resolve_harness, source, agent_store=agent_store)
        if harness is None or harness not in _ROTATION_NATIVE_HARNESSES:
            return _successor_refused(
                session_id, "unsupported_harness", "Harness does not support session succession"
            )
        tier = None
        if harness in {"pi", "pi-native", "antigravity-native"} or (
            harness == "ag-acp" and permission_tier_active(harness, source.labels)
        ):
            try:
                permission = read_permission_state(source.labels, harness=harness)
            except ValueError:
                return _successor_refused(
                    session_id,
                    "permission_state_invalid",
                    "Source permission state requires recovery",
                )
            if permission.status != "ready":
                return _successor_refused(
                    session_id,
                    "permission_state_not_ready",
                    "Source permission state is not ready",
                )
            tier = permission.tier
        await asyncio.to_thread(request.app.state.standing_approval_service.resolve, source)
        succ_agent_cache = getattr(request.app.state, "agent_cache", None)
        effort_harness = (
            await asyncio.to_thread(session_acp_harness, source, agent_store, succ_agent_cache)
            or harness
        )
        source_model = source.model_override
        if source_model is None:
            source_model = await asyncio.to_thread(
                agent_default_model,
                source.agent_id,
                agent_store=agent_store,
                agent_cache=succ_agent_cache,
            )
        effort_catalog = await load_effort_catalog(
            catalog_store=getattr(request.app.state, "host_model_catalog_cache_store", None),
            host_id=source.host_id,
            harness=effort_harness,
        )
        # Rotation replays the source session's existing settings rather than
        # choosing a new effort, so record effort_source without refusing.
        _, effort_source = require_session_effort(
            agent_label=source.agent_id,
            harness=effort_harness,
            model=source_model,
            reasoning_effort=source.reasoning_effort,
            effort_source="inherited" if source.reasoning_effort is not None else None,
            catalog_models=effort_catalog,
            enforce=False,
            allow_codex_persistent=True,
        )
        try:
            successor = await _retry_host_admission_lease(
                conversation_store.create_session_successor,
                source,
                before_retry=require_edit,
                initial_labels=_successor_labels(
                    source, harness, tier, effort_source=effort_source
                ),
                terminal_launch_args=(
                    _fresh_pi_launch_args(source.terminal_launch_args)
                    if harness in {"pi", "pi-native"}
                    else None
                ),
            )
        except SuccessionRefusedError as exc:
            return _successor_refused(session_id, exc.code, str(exc))
        except OmnigentError as exc:
            if not _is_host_admission_lease_busy(exc):
                raise
            return _successor_refused(session_id, "host_admission_busy", exc.message)
        return {"id": successor.id}

    @router.post(
        "/sessions/{session_id}/handover",
        status_code=200,
        # response_model=None: the body is a small status dict, not a
        # domain model.
        response_model=None,
    )
    async def record_session_handover(
        request: Request,
        session_id: str,
        body: SessionHandoverRequest,
    ) -> dict[str, Any]:
        """
        Record a handover note and optionally request a turn-end rotation.

        The note is a persisted assistant message whose id is stored in
        ``omnigent.handover_item``, so the succession engine can open the
        successor with it. With ``rotate``, ``omnigent.rotate_requested``
        carries the archive revision and the runner types ``/clear`` into
        the session's terminal when the current turn ends.

        Only a top-level session with a supported rotation harness may call
        this: other harnesses have no rotation this fork can complete.
        """
        user_id = _get_user_id(request, auth_provider)
        conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conversation is None:
            raise _session_not_found()
        await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )

        text = body.handover.strip()
        if body.auto and not body.rotate:
            raise OmnigentError("auto requires rotate=true", code=ErrorCode.INVALID_INPUT)
        if not text:
            raise OmnigentError(
                "handover must be a non-empty string",
                code=ErrorCode.INVALID_INPUT,
            )
        if conversation.parent_conversation_id is not None:
            raise OmnigentError(
                "not_top_level: a sub-agent session cannot record a handover",
                code=ErrorCode.INVALID_INPUT,
            )
        native_agent = await asyncio.to_thread(_native_coding_agent_for_session, conversation)
        harness = (
            native_agent.harness
            if native_agent is not None
            else await asyncio.to_thread(_resolve_harness, conversation, agent_store=agent_store)
        )
        if harness not in _ROTATION_NATIVE_HARNESSES:
            raise OmnigentError(
                "not_native: handover rotation supports claude-native, codex-native, pi, pi-native, antigravity-native and ag-acp sessions",
                code=ErrorCode.INVALID_INPUT,
            )

        agent_name = await asyncio.to_thread(_handover_agent_name, conversation)
        item = NewConversationItem(
            type="message",
            response_id=generate_task_id(),
            data=MessageData(
                role="assistant",
                agent=agent_name,
                is_handover_note=True,
                content=[{"type": "output_text", "text": text}],
            ),
            stable_id=handover_stable_id(
                session_id,
                text
                + "\0"
                + (
                    conversation.labels.get(FAILED_ATTEMPT_LABEL_KEY)
                    or conversation.labels.get(RECONCILED_CLEAR_LABEL_KEY)
                    or "initial"
                )
                if body.auto
                else text,
            ),
        )
        persisted = await asyncio.to_thread(conversation_store.append, session_id, [item])
        handover_item = persisted[0]
        if not handover_item.deduplicated:
            _publish_external_conversation_item(session_id, handover_item)

        label_updates = {HANDOVER_ITEM_LABEL_KEY: handover_item.id}
        rotate = body.rotate
        deferred = None
        status = None
        if body.auto:

            def auto_change(labels: dict[str, str]) -> LabelGroupChange:
                nonlocal rotate, deferred, status
                latest = conversation_store.get_conversation(session_id)
                if latest is None:
                    raise _session_not_found()
                status = auto_rotation_for(
                    replace(latest, labels=labels),
                    conversation_store,
                    permission_store,
                    getattr(request.app.state, "user_preferences_store", None),
                )
                marker = str(status.round_marker)
                if not status.enabled or not status.eligible:
                    deferred = "switch_off"
                elif (
                    status.compactions < status.compactions_setting
                    or labels.get(NOTICED_COUNT_LABEL_KEY) not in {None, marker}
                    or labels.get(FRESH_ROUND_LABEL_KEY) != marker
                ):
                    deferred = "compacted"
                elif (
                    status.remaining_pct is None
                    or status.remaining_pct > status.remaining_pct_setting
                ):
                    deferred = "above_threshold"
                failed = attempt_failed(replace(latest, labels=labels))
                if (
                    labels.get(DRAFT_LABEL_KEY)
                    or (failed and rotation_injected(replace(latest, labels=labels)))
                    or labels.get(SUCCEEDED_BY_LABEL_KEY)
                ):
                    deferred = "compacted"
                rotate = deferred is None
                updates = dict(label_updates)
                if rotate:
                    updates[ROTATE_REQUESTED_LABEL_KEY] = str(latest.archive_revision)
                    if not labels.get(ROTATE_REQUESTED_LABEL_KEY) or failed:
                        updates[ATTEMPT_LABEL_KEY] = generate_task_id()
                        # A deduplicated note may predate an earlier deferral.
                        cursor = conversation_store.list_items(session_id, order="desc", limit=1)
                        updates[ATTEMPT_ITEM_LABEL_KEY] = cursor.data[0].id
                        updates[ATTEMPT_COMPACTIONS_LABEL_KEY] = str(status.compactions)
                deletes = (
                    {NOTICED_COUNT_LABEL_KEY}
                    if deferred in {"switch_off", "above_threshold"}
                    else set()
                )
                return LabelGroupChange(updates, deletes)

            await asyncio.to_thread(
                conversation_store.mutate_label_group, session_id, "omnigent.", auto_change
            )
        elif rotate:

            def manual_change(labels: dict[str, str]) -> LabelGroupChange:
                # Decided on current labels, serialized with the runner's claim and receipts.
                nonlocal rotate, deferred
                latest = conversation_store.get_conversation(session_id)
                if latest is None:
                    raise _session_not_found()
                current = replace(latest, labels=labels)
                failed = attempt_failed(current)
                if labels.get(DRAFT_LABEL_KEY):
                    # An earlier command may remain in the terminal input; a person must check.
                    deferred = "draft_may_remain"
                elif rotation_injected(current) and not failed:
                    # An earlier command was typed and its new session is not confirmed yet.
                    deferred = "unconfirmed"
                rotate = deferred is None
                updates = dict(label_updates)
                if rotate:
                    updates[ROTATE_REQUESTED_LABEL_KEY] = str(latest.archive_revision)
                    if not labels.get(ROTATE_REQUESTED_LABEL_KEY) or failed:
                        # A new attempt only once the previous one is resolved.
                        updates[ATTEMPT_LABEL_KEY] = generate_task_id()
                return LabelGroupChange(updates, set())

            await asyncio.to_thread(
                conversation_store.mutate_label_group, session_id, "omnigent.", manual_change
            )
        else:
            await asyncio.to_thread(conversation_store.set_labels, session_id, label_updates)

        if rotate:
            notice = NewConversationItem(
                type="error",
                response_id=generate_task_id(),
                data=ErrorData(
                    source="harness",
                    code="session_rotation",
                    message=_ROTATE_NOTICE,
                    level="info",
                ),
                stable_id=_rotate_notice_stable_id(handover_item.id),
            )
            persisted_notice = await asyncio.to_thread(
                conversation_store.append,
                session_id,
                [notice],
            )
            if persisted_notice and not persisted_notice[0].deduplicated:
                _publish_external_conversation_item(session_id, persisted_notice[0])

            latest = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if latest is not None:
                current_status = await asyncio.to_thread(
                    auto_rotation_for,
                    latest,
                    conversation_store,
                    permission_store,
                    getattr(request.app.state, "user_preferences_store", None),
                )
                notices = getattr(request.app.state, "auto_rotation_notices", None)
                # With auto-rotation off the tracker only reports a request that did not run.
                if current_status.eligible and notices is not None:
                    notices.track(session_id, latest.labels[ROTATE_REQUESTED_LABEL_KEY])
        result = {"item_id": handover_item.id, "rotate": rotate, "deferred": deferred}
        if status is not None:
            result.update(
                compactions=status.compactions,
                remaining_pct=status.remaining_pct,
                remaining_pct_setting=status.remaining_pct_setting,
            )
        return result

    @router.post(
        "/sessions/{session_id}/succession",
        status_code=200,
        # response_model=None: the body is a small status dict, not a
        # domain model.
        response_model=None,
    )
    async def start_session_succession(
        request: Request,
        session_id: str,
        body: SessionSuccessionRequest,
    ) -> Any:
        """
        Hand a top-level session's live children to its successor.

        The caller must hold edit access on both sessions. A session without
        a parent and without live children is a ``noop``, unless ``allow_empty``
        requests retirement or the server already prepared this successor.
        Undo is the same call reversed: when the
        target still points back at the caller via ``omnigent.succeeded_by``,
        the move transaction clears the forward pair and writes the inverse.
        """
        user_id = _get_user_id(request, auth_provider)
        old_conversation = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if old_conversation is None:
            raise _session_not_found()
        target_id = body.target_session_id
        target_conversation = await asyncio.to_thread(
            conversation_store.get_conversation, target_id
        )
        if target_conversation is None:
            raise _session_not_found()
        await _require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        await _require_access_and_level(
            user_id,
            target_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )

        # Undo (D10): the target succeeded the caller, so this call reverses
        # that succession. The store swaps the link inside the move
        # transaction, so a refused move leaves the forward pointer intact.
        reverse_of = target_conversation.labels.get(SUCCEEDED_BY_LABEL_KEY) == session_id

        if old_conversation.parent_conversation_id is not None:
            return {"status": "noop"}

        receipt = await asyncio.to_thread(conversation_store.get_succession, session_id, target_id)
        if receipt is None:
            receipt_id = uuid4().hex
            try:
                await commit_succession_move(
                    conversation_store,
                    session_id,
                    target_id,
                    receipt_id,
                    reverse_of=reverse_of,
                    allow_empty=(
                        body.allow_empty
                        or target_conversation.labels.get(SUCCEEDS_LABEL_KEY) == session_id
                    ),
                    extractive_handover=body.extractive_handover,
                    require_stopped=request.headers.get("X-Omnigent-If-Stopped") == "1",
                )
            except SuccessionRefusedError as exc:
                if exc.code == "already_succeeded":
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": {
                                "code": "already_succeeded",
                                "message": f"succession refused: {exc.code}: {exc}",
                                "successor_id": exc.successor_id,
                            }
                        },
                    )
                raise OmnigentError(
                    f"succession refused: {exc.code}: {exc}",
                    code=ErrorCode.CONFLICT,
                ) from exc
            receipt = await asyncio.to_thread(
                conversation_store.get_succession, session_id, target_id
            )
            if receipt is None:
                return {"status": "noop"}
        receipt_id = receipt.id

        if body.extractive_handover and not reverse_of:
            await ensure_extractive_handover_item(conversation_store, old_conversation)

        receipt = await advance_succession(
            receipt_id,
            conversation_store=conversation_store,
            runner_router=runner_router,
            peer_message_store=peer_message_store,
            scheduled_task_store=getattr(request.app.state, "scheduled_task_store", None),
            archive_cleanup=getattr(request.app.state, "archive_close_coordinator", None),
        )
        if receipt.phase == "void":
            current = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            return {
                "status": "retired",
                "successor_id": (
                    current.labels.get(SUCCEEDED_BY_LABEL_KEY) if current is not None else None
                ),
            }
        return {
            "status": "done" if receipt.phase == "done" else "pending",
            "receipt_id": receipt.id,
            "phase": receipt.phase,
            "moved_ids": receipt.moved_ids,
            "dropped": receipt.dropped or [],
        }
