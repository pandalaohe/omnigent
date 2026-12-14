"""Documents index reads: projects and series, a scope's tasks with files, one task's files."""

from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, Query, Request
from starlette.responses import JSONResponse

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.task_board import _query_time, _TaskBoardRoute
from omnigent.server.task_board.files import (
    TASK_PAGE,
    FileListQuery,
    FileTaskQuery,
    read_file_tasks,
    read_files_tree,
    read_task_files,
)
from omnigent.server.task_board.models import utc_timestamp
from omnigent.stores.task_board_store import TaskBoardStore

_Kind = Literal["all", "html", "md", "image", "pdf", "other"]
_NO_STORE = {"Cache-Control": "no-store"}


def _since(value: str | None) -> float | None:
    text = _query_time(value, "since")
    return utc_timestamp(text) if text is not None else None


def create_task_board_files_router(
    store: TaskBoardStore, *, auth_provider: AuthProvider | None
) -> APIRouter:
    """Build the router; mounted with ``prefix="/v1"`` beside the task board router."""
    router = APIRouter(prefix="/me/tasks/files", route_class=_TaskBoardRoute)

    @router.get("/tree")
    async def read_tree(
        request: Request,
        project: str | None = Query(default=None, max_length=72),
    ) -> JSONResponse:
        """Projects with file counts per host, or (``project``) that project's series."""
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(
            read_files_tree,
            store,
            owner,
            project=project,
            project_owner=project_owner,
            include_unowned_projects=(owner == RESERVED_USER_LOCAL),
        )
        return JSONResponse(payload, headers=_NO_STORE)

    @router.get("/tasks")
    async def read_tasks(
        request: Request,
        scope: Literal["all", "project", "series"] = "all",
        project: str | None = Query(default=None, max_length=72),
        group: str | None = Query(default=None, max_length=64),
        closed: bool = False,
        q: str | None = Query(default=None, max_length=200),
        suffix: str | None = Query(default=None, max_length=200),
        kind: _Kind | None = None,
        since: str | None = None,
        focus_source: str | None = Query(default=None, max_length=64),
        focus_uid: str | None = Query(default=None, max_length=255),
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=TASK_PAGE, ge=1, le=TASK_PAGE),
    ) -> JSONResponse:
        """Tasks of the scope with matching files (newest 2,000 files searched), one branch."""
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(
            read_file_tasks,
            store,
            owner,
            FileTaskQuery(
                scope=scope,
                project=project,
                group=group,
                closed=closed,
                text=q,
                suffix=suffix,
                kind=kind,
                since=_since(since),
                focus_source=focus_source,
                focus_uid=focus_uid,
                cursor=cursor,
                limit=limit,
            ),
        )
        return JSONResponse(payload, headers=_NO_STORE)

    @router.get("")
    async def read_files(
        request: Request,
        source_id: str = Query(min_length=1, max_length=64),
        uid: str = Query(min_length=1, max_length=255),
        within: Literal["all", "project", "series"] | None = None,
        project: str | None = Query(default=None, max_length=72),
        group: str | None = Query(default=None, max_length=64),
        q: str | None = Query(default=None, max_length=200),
        suffix: str | None = Query(default=None, max_length=200),
        kind: _Kind | None = None,
        since: str | None = None,
        order: Literal["modified", "name"] = "modified",
    ) -> JSONResponse:
        """One task's files (≤ 200); ``within`` keeps those inside that scope's search window."""
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(
            read_task_files,
            store,
            owner,
            FileListQuery(
                source_id=source_id,
                uid=uid,
                within=within,
                project=project,
                group=group,
                text=q,
                suffix=suffix,
                kind=kind,
                since=_since(since),
                order=order,
            ),
            project_owner=project_owner,
            include_unowned_projects=(owner == RESERVED_USER_LOCAL),
        )
        return JSONResponse(payload, headers=_NO_STORE)

    return router
