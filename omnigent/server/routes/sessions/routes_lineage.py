"""Read-only session lineage: walk the succession chain around one session.

``GET /v1/sessions/{session_id}/lineage`` returns readable sessions linked by
completed successions, newest first in either direction. Each hop requires
matching succession labels and a completed receipt for the pair.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any, Literal

from fastapi import APIRouter, Query, Request

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.agent_session_scope import agent_scope_enabled
from omnigent.server.auth import LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from omnigent.server.routes._auth_helpers import (
    require_access_and_level_sync as _require_access_and_level_sync,
)
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.stores.conversation_store import (
    HANDOVER_ITEM_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    ConversationStore,
    SessionSuccession,
    pinned_label_key,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

_Boundary = Literal["unavailable", "truncated"]
_Direction = Literal["older", "newer"]


@dataclasses.dataclass(frozen=True)
class _Hop:
    """A readable peer and receipt, or a reason why the walk stopped."""

    peer: Conversation | None = None
    receipt: SessionSuccession | None = None
    boundary: _Boundary | None = None


def register_lineage_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the session lineage route on ``router``."""

    def _authorize(session_id: str, user_id: str | None) -> Conversation | None:
        """Authorize a read and return the conversation row.

        Admins (and auth-disabled callers) get ``SessionAccess.conversation``
        as ``None`` because the helper skips the row read for them, so fall
        back to one direct lookup.
        """
        access = _require_access_and_level_sync(
            user_id,
            session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
        )
        if access.conversation is not None:
            return access.conversation
        return conversation_store.get_conversation(session_id)

    def _segment(
        conversation: Conversation, user_id: str | None, receipt: SessionSuccession | None = None
    ) -> dict[str, Any]:
        """Attach the divider to the old segment of a confirmed edge."""
        handover = None
        if receipt is not None:
            pointer = conversation.labels.get(HANDOVER_ITEM_LABEL_KEY)
            if (
                pointer
                and parse_uuid(pointer) is not None
                and conversation_store.get_item(conversation.id, pointer) is not None
            ):
                handover = {"item_id": pointer}
        return {
            "id": conversation.id,
            "created_at": conversation.created_at,
            "updated_at": conversation.updated_at,
            "pinned": pinned_label_key(user_id) in conversation.labels,
            "edge_committed_at": receipt.updated_at if receipt is not None else None,
            "tier": "archived_hot" if conversation.archived else "hot",
            "handover": handover,
        }

    def _missing_boundary(peer_id: str, old_id: str, new_id: str, app_state: Any) -> _Boundary:
        """Check for a cold pack only after confirming the live row is absent."""
        receipt = conversation_store.get_succession(old_id, new_id)
        if receipt is None or receipt.phase != "done":
            return "unavailable"
        retention = getattr(app_state, "session_retention", None)
        if retention is None:
            return "unavailable"
        try:
            generations = retention.build_archive().generations(current_workspace_id(), peer_id)
        except (OSError, ValueError, RuntimeError, OmnigentError):
            # A broken archive read is still just an unavailable tail.
            return "unavailable"
        return "truncated" if generations else "unavailable"

    def _hop(
        current: Conversation,
        direction: _Direction,
        user_id: str | None,
        request: Request,
    ) -> _Hop:
        """Resolve the adjacent succession in ``direction`` from ``current``."""
        older = direction == "older"
        current_label, peer_label = (
            (SUCCEEDS_LABEL_KEY, SUCCEEDED_BY_LABEL_KEY)
            if older
            else (SUCCEEDED_BY_LABEL_KEY, SUCCEEDS_LABEL_KEY)
        )
        peer_id = current.labels.get(current_label)
        if not peer_id:
            return _Hop()
        if parse_uuid(peer_id) is None:
            return _Hop(boundary="unavailable")
        old_id, new_id = (peer_id, current.id) if older else (current.id, peer_id)
        if agent_scope_enabled(request):
            try:
                request.app.state.agent_session_scope.require(request, peer_id, "read")
            except OmnigentError as error:
                if error.code in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
                    return _Hop(boundary="unavailable")
                raise
        try:
            peer = _authorize(peer_id, user_id)
        except OmnigentError as error:
            if error.code == ErrorCode.FORBIDDEN:
                return _Hop(boundary="unavailable")
            if error.code != ErrorCode.NOT_FOUND:
                raise
            # The access helper also returns 404 for a live, unreadable session.
            if conversation_store.get_conversation(peer_id) is not None:
                return _Hop(boundary="unavailable")
            peer = None
        if peer is None:
            return _Hop(boundary=_missing_boundary(peer_id, old_id, new_id, request.app.state))
        if peer.id != peer_id or peer.labels.get(peer_label) != current.id:
            # Preparation writes the reverse label before publishing a forward link.
            return _Hop(boundary=None if older else "unavailable")
        receipt = conversation_store.get_succession(old_id, new_id)
        if receipt is None or receipt.phase != "done":
            return _Hop(boundary="unavailable")
        return _Hop(peer=peer, receipt=receipt)

    def _page(
        session_id: str,
        direction: _Direction,
        limit: int,
        cursor: str | None,
        user_id: str | None,
        request: Request,
    ) -> dict[str, Any]:
        start = _authorize(session_id, user_id)
        if start is None:
            raise _session_not_found()
        if cursor is not None and cursor != session_id:
            raise OmnigentError(
                "Lineage cursor does not match the session", code=ErrorCode.INVALID_INPUT
            )

        older = direction == "older"
        include_current = cursor is None
        segments = [_segment(start, user_id)] if older and include_current else []
        current = start
        seen = {start.id}
        continuation = None
        boundary: _Boundary | None = None

        while True:
            hop = _hop(current, direction, user_id, request)
            peer = hop.peer
            cycle = peer is not None and peer.id in seen
            if not older and include_current:
                segments.append(_segment(current, user_id, None if cycle else hop.receipt))
            if peer is None or cycle:
                boundary = hop.boundary
                break
            seen.add(peer.id)
            if len(segments) == limit:
                # An authorized lookahead confirms the cursor and the divider
                # on the newest segment when walking forward.
                continuation = current.id
                break
            if older:
                segments.append(_segment(peer, user_id, hop.receipt))
            current = peer
            include_current = True

        older_cursor = continuation if older else None
        newer_cursor = None if older else continuation
        older_boundary: _Boundary | None = None
        if not older:
            segments.reverse()
            if not cycle:
                previous = _hop(start, "older", user_id, request)
                older_boundary = previous.boundary
                if previous.peer is not None:
                    cycle = previous.peer.id in seen
                    older_cursor = start.id

        if cycle:
            _logger.warning("Session lineage cycle detected")
            boundary = "truncated"
            older_cursor = newer_cursor = None

        return {
            "segments": segments,
            "older_cursor": older_cursor,
            "newer_cursor": newer_cursor,
            "boundary": boundary,
            "older_boundary": older_boundary,
        }

    @router.get(
        "/sessions/{session_id}/lineage",
        response_model=None,
    )
    async def get_session_lineage(
        request: Request,
        session_id: str,
        direction: _Direction = "older",
        limit: int = Query(20, ge=1, le=50),
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return the readable succession chain around one session.

        The cursor is exclusive. Pass the returned cursor as both the path
        session ID and the ``cursor`` query value for a continuation.
        """
        user_id = _get_user_id(request, auth_provider)
        return await asyncio.to_thread(
            _page, session_id, direction, limit, cursor, user_id, request
        )
