"""Owner-scoped project check inbox and authenticated CI intake."""

from __future__ import annotations

import asyncio
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import BaseModel, ValidationError

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.check_handback import CheckHandbackService
from omnigent.server.check_handback_models import (
    Arrangement,
    ArrangementPatch,
    CheckObservation,
    DefaultPatch,
    Source,
    WakeRequest,
    WatchRequest,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._origin import require_trusted_origin

_Key = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]
_Write = [Depends(require_json_content_type), Depends(require_trusted_origin)]


class ProjectCheck(BaseModel):
    id: str
    version: int
    title: str
    source: Source
    url: str | None
    revision: str
    original_session_id: str
    status: str
    reason: str | None
    due_at: int | None
    target_session_id: str | None
    arrangement: Arrangement | None
    outcome: str
    excerpt: str


class ProjectCheckSession(BaseModel):
    id: str
    title: str | None
    is_parent: bool


class ProjectCheckWatch(BaseModel):
    id: str
    url: str
    original_session_id: str
    reason: str | None


class ProjectCheckInbox(BaseModel):
    checks: list[ProjectCheck]
    sessions: list[ProjectCheckSession]
    watches: list[ProjectCheckWatch]
    defaults: dict[Source, Arrangement]


def create_project_checks_router(
    service: CheckHandbackService,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    router = APIRouter(prefix="/projects/{project_id}/checks")

    async def owner(request: Request, project_id: _Key) -> str | None:
        if not service.enabled():
            raise OmnigentError("Project checks are unavailable", code=ErrorCode.NOT_FOUND)
        caller = require_user(request, auth_provider)
        await asyncio.to_thread(service.project, project_id, caller)
        return caller

    @router.get("")
    async def get_project_checks(
        project_id: _Key, user: str | None = Depends(owner)
    ) -> ProjectCheckInbox:
        return ProjectCheckInbox.model_validate(
            await asyncio.to_thread(service.inbox, project_id, user)
        )

    @router.get("/schedule-preview")
    async def preview_check_schedule(
        local_time: Annotated[str, Query(max_length=5)],
        timezone: Annotated[str, Query(max_length=80)],
        _user: str | None = Depends(owner),
    ) -> dict[str, int]:
        try:
            schedule = Arrangement(
                mode="daily", target="original", local_time=local_time, timezone=timezone
            )
        except ValidationError:
            raise OmnigentError(
                "Choose a valid time and time zone", code=ErrorCode.INVALID_INPUT
            ) from None
        return {"due_at": schedule.due_at(int(time.time()))}

    @router.post("/observations", dependencies=_Write)
    async def report_project_check(
        project_id: _Key,
        observation: CheckObservation,
        user: str | None = Depends(owner),
    ) -> ProjectCheck | None:
        result = await asyncio.to_thread(service.observe, project_id, user, observation)
        service.wake()
        return ProjectCheck.model_validate(result) if result is not None else None

    @router.put("/{case_id}/arrangement", dependencies=_Write)
    async def arrange_project_check(
        project_id: _Key,
        case_id: _Key,
        body: ArrangementPatch,
        user: str | None = Depends(owner),
    ) -> ProjectCheck:
        await asyncio.to_thread(service.check_arrangement, project_id, user, body.arrangement)
        result = await asyncio.to_thread(
            service.store.arrange,
            project_id,
            user,
            case_id,
            body.version,
            body.arrangement,
            body.save_default,
            int(time.time()),
        )
        service.wake()
        return ProjectCheck.model_validate(result)

    @router.post("/{case_id}/wake", dependencies=_Write)
    async def wake_check_session(
        project_id: _Key,
        case_id: _Key,
        body: WakeRequest,
        user: str | None = Depends(owner),
    ) -> ProjectCheck:
        result = await asyncio.to_thread(
            service.store.arrange,
            project_id,
            user,
            case_id,
            body.version,
            None,
            False,
            int(time.time()),
            wake=True,
        )
        service.wake()
        return ProjectCheck.model_validate(result)

    @router.put("/defaults/{source}", dependencies=_Write, status_code=204)
    async def set_check_default(
        project_id: _Key,
        source: Source,
        body: DefaultPatch,
        user: str | None = Depends(owner),
    ) -> Response:
        await asyncio.to_thread(service.check_arrangement, project_id, user, body.arrangement)
        await asyncio.to_thread(
            service.store.set_default, project_id, user, source, body.arrangement
        )
        return Response(status_code=204)

    @router.post("/watches", dependencies=_Write, status_code=201)
    async def watch_project_check(
        project_id: _Key,
        body: WatchRequest,
        user: str | None = Depends(owner),
    ) -> dict[str, str]:
        await asyncio.to_thread(
            service.linked_github_url, project_id, user, body.original_session_id, body.url
        )
        watch_id = await asyncio.to_thread(
            service.store.add_watch,
            project_id,
            user,
            body.original_session_id,
            body.url,
            int(time.time()),
        )
        service.wake()
        return {"id": watch_id}

    @router.delete(
        "/watches/{watch_id}", dependencies=[Depends(require_trusted_origin)], status_code=204
    )
    async def unwatch_project_check(
        project_id: _Key,
        watch_id: _Key,
        user: str | None = Depends(owner),
    ) -> Response:
        await asyncio.to_thread(
            service.store.remove_watch, project_id, user, watch_id, int(time.time())
        )
        return Response(status_code=204)

    return router
