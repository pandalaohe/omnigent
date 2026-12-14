"""Unified hot + cold session search routes (``GET /v1/sessions/search`` & cold detail)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from omnigent.conversation_browser import (
    cold_archive_url,
    conversation_url,
    is_absolute_http_url,
)
from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider, effective_admin
from omnigent.server.routes._auth_helpers import require_user as _require_user
from omnigent.server.server_config import session_retention_days
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store.search_index import (
    SessionSearchCursorError,
    SplitDbSearchUnavailableError,
)
from omnigent.stores.permission_store import PermissionStore


class SessionSearchHitModel(BaseModel):
    """Single hit in ``GET /v1/sessions/search``."""

    session_id: str
    root_id: str
    url: str | None = None
    title: str
    storage_tier: Literal["hot", "cold"]
    archived: bool
    archive_month: str | None = None
    project: str | None = None
    agent_name: str | None = None
    host_id: str | None = None
    git_branch: str | None = None
    created_at: int
    updated_at: int
    archived_at: int | None = None
    score: float
    snippet: str
    digest_text: str = ""
    next_action: Literal["open_or_history", "read_digest_or_restore_cold"]


class SessionSearchResponse(BaseModel):
    """Paginated response returned by ``GET /v1/sessions/search``."""

    object: Literal["list"] = "list"
    results: list[SessionSearchHitModel]
    total_returned: int
    has_more: bool
    next_cursor: str | None = None
    search_mode: Literal["native_fts", "index_like_fallback", "hot_content"]
    cold_included: bool
    hot_content_bounded_after: int | None = None
    timed_out: bool = False
    hint: str | None = None


class ColdSessionDetailResponse(BaseModel):
    """Preserved cold-archive index summary returned by ``GET /v1/sessions/cold/{root_id}``."""

    object: Literal["cold_session_detail"] = "cold_session_detail"
    session_id: str
    root_id: str
    title: str
    archive_month: str | None = None
    project: str | None = None
    agent_name: str | None = None
    host_id: str | None = None
    git_branch: str | None = None
    labels_text: str = ""
    digest_text: str = ""
    created_at: int
    updated_at: int
    archived_at: int | None = None
    packed_at: int | None = None
    member_count: int = 1


_MIN_DB_EPOCH = -2_147_483_648
_MAX_DB_EPOCH = 2_147_483_647


def _parse_epoch_param(raw: str | None, *, name: str) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if (stripped.startswith(("+", "-")) and stripped[1:].isdigit()) or stripped.isdigit():
        try:
            val = int(stripped)
        except ValueError as exc:
            raise OmnigentError(
                f"Invalid {name} timestamp: {raw!r}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
    else:
        iso = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError as exc:
            raise OmnigentError(
                f"Invalid {name} timestamp or ISO date: {raw!r}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        val = int(dt.timestamp())
    if val < _MIN_DB_EPOCH or val > _MAX_DB_EPOCH:
        raise OmnigentError(
            f"Out-of-range {name} timestamp: {raw!r}",
            code=ErrorCode.INVALID_INPUT,
        )
    return val


def _split_db_response() -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={
            "error": {
                "code": "search_index_unavailable_split_db",
                "message": (
                    "Session search index is disabled when conversation_database_uri is set; "
                    "use scope='hot_content' or GET /v1/sessions."
                ),
            }
        },
    )


def register_search_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> None:
    """Register ``GET /sessions/search`` and ``GET /sessions/cold/{root_id}``."""

    @router.get("/sessions/search", response_model=SessionSearchResponse)
    async def search_sessions(
        request: Request,
        query: str = Query(..., min_length=1, max_length=500),
        scope: Literal["index", "hot_content", "title"] = Query(default="index"),
        tier: Literal["all", "hot", "cold"] = Query(default="all"),
        include_archived: bool = Query(default=True),
        archived_only: bool = Query(default=False),
        visibility: Literal["mine", "shared", "all"] = Query(default="mine"),
        project: str | None = Query(default=None),
        agent_name: str | None = Query(default=None),
        host_id: str | None = Query(default=None),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        date_field: Literal["updated_at", "created_at", "archived_at"] = Query(
            default="updated_at"
        ),
        sort: Literal["relevance", "recent"] = Query(default="relevance"),
        sort_field: (
            Literal["relevance", "updated_at", "created_at", "archived_at", "active_at", "title"]
            | None
        ) = Query(default=None),
        sort_order: Literal["asc", "desc"] = Query(default="desc"),
        limit: int = Query(default=10, ge=1, le=50),
        cursor: str | None = Query(default=None),
    ) -> Any:
        user_id = _require_user(request, auth_provider)
        search_store = getattr(conversation_store, "search_index", None)
        if search_store is None:
            return _split_db_response()

        after_epoch = _parse_epoch_param(after, name="after")
        before_epoch = _parse_epoch_param(before, name="before")
        workspace_id = current_workspace_id()
        retention_days = session_retention_days()

        try:
            page = await asyncio.to_thread(
                search_store.search,
                workspace_id,
                query=query,
                scope=scope,
                tier=tier,
                include_archived=include_archived,
                archived_only=archived_only,
                visibility=visibility,
                caller=user_id,
                project=project,
                agent_name=agent_name,
                host_id=host_id,
                after=after_epoch,
                before=before_epoch,
                date_field=date_field,
                sort=sort,
                sort_field=sort_field,
                sort_order=sort_order,
                limit=limit,
                cursor=cursor,
                retention_days=retention_days,
            )
        except SplitDbSearchUnavailableError:
            return _split_db_response()
        except SessionSearchCursorError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        base_url = str(request.base_url).rstrip("/")
        include_url = is_absolute_http_url(base_url)

        results_payload: list[dict[str, Any]] = []
        for hit in page.hits:
            item: dict[str, Any] = {
                "session_id": hit.session_id,
                "root_id": hit.root_id,
                "title": hit.title,
                "storage_tier": hit.storage_tier,
                "archived": hit.archived,
                "archive_month": hit.archive_month,
                "project": hit.project,
                "agent_name": hit.agent_name,
                "host_id": hit.host_id,
                "git_branch": hit.git_branch,
                "created_at": hit.created_at,
                "updated_at": hit.updated_at,
                "archived_at": hit.archived_at,
                "score": hit.score,
                "snippet": hit.snippet,
                "digest_text": hit.digest_text,
                "next_action": hit.next_action,
            }
            if include_url:
                item["url"] = (
                    cold_archive_url(base_url, hit.archive_month, hit.root_id)
                    if hit.storage_tier == "cold"
                    else conversation_url(base_url, hit.session_id)
                )
            results_payload.append(item)

        return {
            "object": "list",
            "results": results_payload,
            "total_returned": page.total_returned,
            "has_more": page.has_more,
            "next_cursor": page.next_cursor,
            "search_mode": page.search_mode,
            "cold_included": page.cold_included,
            "hot_content_bounded_after": page.hot_content_bounded_after,
            "timed_out": page.timed_out,
            "hint": page.hint,
        }

    @router.get("/sessions/cold/{root_id}", response_model=ColdSessionDetailResponse)
    async def get_cold_session_detail(request: Request, root_id: str) -> Any:
        user_id = _require_user(request, auth_provider)
        search_store = getattr(conversation_store, "search_index", None)
        if search_store is None:
            return _split_db_response()

        if auth_provider is None or permission_store is None:
            is_admin = True
        elif user_id is None:
            is_admin = False
        else:
            eligible = await asyncio.to_thread(permission_store.is_admin, user_id)
            is_admin = effective_admin(eligible)
        workspace_id = current_workspace_id()
        try:
            detail = await asyncio.to_thread(
                search_store.get_cold_session_detail,
                workspace_id,
                root_id,
                owner_id=user_id,
                is_admin=is_admin,
            )
        except SplitDbSearchUnavailableError:
            return _split_db_response()
        if detail is None:
            raise OmnigentError("Cold session not found", code=ErrorCode.NOT_FOUND)
        return {
            "object": "cold_session_detail",
            "session_id": detail.session_id,
            "root_id": detail.root_id,
            "title": detail.title,
            "archive_month": detail.archive_month,
            "project": detail.project,
            "agent_name": detail.agent_name,
            "host_id": detail.host_id,
            "git_branch": detail.git_branch,
            "labels_text": detail.labels_text,
            "digest_text": detail.digest_text,
            "created_at": detail.created_at,
            "updated_at": detail.updated_at,
            "archived_at": detail.archived_at,
            "packed_at": detail.packed_at,
            "member_count": detail.member_count,
        }
