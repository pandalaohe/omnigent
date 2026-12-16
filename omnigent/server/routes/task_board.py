"""Read-only task board and source reports; every operation is scoped to its caller."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response

from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.task_board.files import read_docs_today
from omnigent.server.task_board.follows import (
    delete_task_board_follow,
    dismiss_task_board_follow_notice,
    read_task_board_follows,
    upsert_task_board_follow,
)
from omnigent.server.task_board.models import (
    SOURCE_ID_RE,
    ReportError,
    normalize_worked_by_session,
    parse_report,
    reject_reserved_source,
    utc_text,
    utc_timestamp,
)
from omnigent.server.task_board.overview import read_task_board_overview
from omnigent.server.task_board.progress_projection import (
    OverviewFilterMode,
    read_overview_progress,
    read_project_digest,
)
from omnigent.server.task_board.recovery import load_recovery_signals, window_cursor
from omnigent.server.task_board.settings import read_user_organizer_settings
from omnigent.server.task_board.tree import read_task_board_tree
from omnigent.stores.task_board_store import (
    SEARCH_TEXT_LIMIT,
    HistoryQuery,
    ItemQuery,
    SearchQuery,
    SessionTaskQuery,
    TaskBoardStore,
)
from omnigent.stores.usage_project_rollup_store import UsageProjectRollupStore


def _query_day(value: str | None, path: str) -> str | None:
    if value is None:
        return None
    if len(value) != 10 or not value.isascii():
        raise ReportError("bad_value", path, "Invalid date; expected YYYY-MM-DD")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        raise ReportError("bad_value", path, "Invalid date; expected YYYY-MM-DD") from None
    if parsed.date().isoformat() != value:
        raise ReportError("bad_value", path, "Invalid date; expected YYYY-MM-DD")
    return value


def _query_time(value: str | None, path: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        if value.endswith("Z"):
            text = value[:-1]
            value = (text.rstrip("0").rstrip(".") if "." in text else text) + "Z"
        else:
            value = utc_text(parsed.timestamp())
        utc_timestamp(value)
        return value
    except ValueError:
        raise ReportError("bad_value", path, "Invalid query time") from None


class _SourceProjectPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    project_id: str | None = Field(min_length=1, max_length=64)


class _TaskRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(min_length=1, max_length=64)
    uid: str = Field(min_length=1, max_length=255)


class _TaskLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    refs: list[_TaskRef] = Field(max_length=50)


class _FollowUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope_kind: Literal["project", "series"]
    scope_id: str = Field(max_length=160)
    keep_until_new: bool = False


class _TaskBoardRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def report_validation_error(request: Request) -> Response:
            try:
                return await handler(request)
            except ReportError as error:
                return JSONResponse(
                    error.payload(),
                    status_code=error.status,
                    headers={"Cache-Control": "no-store"},
                )
            except RequestValidationError as error:
                first = error.errors()[0]
                path = ".".join(str(part) for part in first["loc"][1:])
                kind = first["type"]
                code = (
                    "too_long"
                    if kind.endswith("_too_long")
                    else "bad_type"
                    if kind.endswith(("_type", "_parsing"))
                    else "bad_value"
                )
                return JSONResponse(
                    ReportError(
                        code, path, "Invalid request parameter", params={"path": path}
                    ).payload(),
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                )

        return report_validation_error


def create_task_board_router(
    store: TaskBoardStore,
    *,
    auth_provider: AuthProvider | None,
    native_attention: bool = True,
    project_usage_store: UsageProjectRollupStore | None = None,
    conversation_store: Any | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/me/tasks", route_class=_TaskBoardRoute)

    @router.put("/sources/{source_id}")
    async def report_tasks(source_id: str, request: Request) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        reject_reserved_source(source_id)
        if SOURCE_ID_RE.fullmatch(source_id) is None:
            return JSONResponse(
                ReportError("bad_value", "source_id", "Invalid source id").payload(),
                status_code=422,
            )
        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > store.limits.max_body_bytes:
                    raise ReportError(
                        "body_too_large", "", "Report exceeds the body limit", status=413
                    )
                body.extend(chunk)
            report = parse_report(
                bytes(body), request.headers.get("content-type", ""), store.limits
            )
            auto_accept_days = 3
            display = (report.group or {}).get("omnigent.ai:sourceDisplay") or {}
            snapshot_op = (display.get("snapshot") or {}).get("operation")
            needs_auto_accept = (
                snapshot_op == "publish"
                or (
                    isinstance(report.group, dict)
                    and report.group.get("omnigent.ai:shadow") is False
                )
                or any("omnigent.ai:acceptance" in task for task in report.tasks)
            )
            if needs_auto_accept:
                organizer_settings = await asyncio.to_thread(
                    read_user_organizer_settings,
                    getattr(request.app.state, "user_preferences_store", None),
                    owner,
                )
                auto_accept_days = organizer_settings.auto_accept_days
            before_write_ts = datetime.now(UTC).timestamp()
            outcome = await asyncio.to_thread(
                store.write,
                owner,
                source_id,
                report,
                project_owner=project_owner,
                auto_accept_days=auto_accept_days,
            )
        except ReportError as error:
            if error.status in {413, 422}:
                try:
                    await asyncio.to_thread(
                        store.record_issue, owner, source_id, error, datetime.now(UTC)
                    )
                except ReportError as issue_error:
                    if issue_error.code != "source_limit":
                        raise
            return JSONResponse(
                error.payload(), status_code=error.status, headers={"Cache-Control": "no-store"}
            )
        if (
            getattr(request.app.state, "attention_hub", None) is not None
            and getattr(request.app.state, "attention_reminders", None) is not None
            and getattr(request.app.state, "conversation_store", None) is not None
        ):
            from omnigent.db.db_models import current_workspace_id
            from omnigent.server.attention.stall import SourceReportAttentionEvaluator

            evaluator = getattr(request.app.state, "task_board_report_evaluator", None)
            if evaluator is None:
                evaluator = SourceReportAttentionEvaluator()
                request.app.state.task_board_report_evaluator = evaluator
            evaluator.record_report_outcome(
                workspace_id=current_workspace_id(),
                owner=owner,
                source_id=source_id,
                report=report,
                outcome=outcome,
                write_timestamp=before_write_ts,
                task_board_store=store,
                hub=request.app.state.attention_hub,
                reminders=request.app.state.attention_reminders,
                conversation_store=request.app.state.conversation_store,
                permission_store=getattr(request.app.state, "permission_store", None),
                project_store=getattr(request.app.state, "project_store", None),
                inbox_item_store=getattr(request.app.state, "inbox_item_store", None),
                user_preferences_store=getattr(request.app.state, "user_preferences_store", None),
            )
        return JSONResponse(asdict(outcome), headers={"Cache-Control": "no-store"})

    @router.get("")
    async def read_tasks(
        request: Request,
        source: str | None = None,
        group: str | None = None,
        project: str | None = Query(default=None, max_length=72),
        order: Literal["default", "closed", "scope"] = "default",
        state: Literal["open", "closed", "all"] = "all",
        closed_after: str | None = None,
        closed_before: str | None = None,
        planned_before: str | None = None,
        changed_after: str | None = None,
        snapshot: str | None = None,
        source_generation: str | None = None,
        include_gone: Literal["0", "1"] = "0",
        include_history: Literal["0", "1"] = "0",
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=1000, ge=1, le=5000),
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        started = datetime.now(UTC).timestamp()
        query = ItemQuery(
            source=source,
            group=group,
            project=project,
            order=order,
            state=state,
            closed_after=_query_time(closed_after, "closed_after"),
            closed_before=_query_time(closed_before, "closed_before"),
            planned_before=_query_time(planned_before, "planned_before"),
            changed_after=_query_time(changed_after, "changed_after"),
            read_at=started,
            snapshot=snapshot,
            source_generation=source_generation,
            include_gone=include_gone == "1",
            include_history=include_history == "1",
            cursor=cursor,
            limit=limit,
        )
        entries, next_cursor = await asyncio.to_thread(store.list_items, owner, query)
        payload = {
            "@type": "Group",
            "uid": "omnigent:tasks",
            "updated": utc_text(datetime.now(UTC).timestamp()),
            "entries": entries,
        }
        if next_cursor is not None:
            payload["omnigent.ai:cursor"] = next_cursor
        if cursor is None:
            payload["omnigent.ai:changedThrough"] = utc_text(started)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/item")
    async def read_item(
        request: Request,
        source: str,
        uid: str,
        snapshot: str | None = None,
        source_generation: str | None = None,
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        item = await asyncio.to_thread(
            store.get_item,
            owner,
            source,
            uid,
            snapshot=snapshot,
            source_generation=source_generation,
        )
        if item is None:
            raise ReportError("not_found", "uid", "Task not found", status=404)
        return JSONResponse(item, headers={"Cache-Control": "no-store"})

    @router.get("/by-session")
    async def read_tasks_by_session(
        request: Request,
        session: str = Query(min_length=1, max_length=128),
        include_gone: Literal["0", "1"] = "0",
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        normalized = normalize_worked_by_session(session)
        if not normalized:
            raise ReportError("bad_value", "session", "Invalid session id")
        entries, next_cursor = await asyncio.to_thread(
            store.list_tasks_by_session,
            owner,
            SessionTaskQuery(
                session=normalized,
                include_gone=include_gone == "1",
                cursor=cursor,
                limit=limit,
            ),
        )
        payload: dict[str, Any] = {"session": normalized, "entries": entries}
        if next_cursor is not None:
            payload["cursor"] = next_cursor
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/lookup")
    async def lookup_tasks(request: Request, body: _TaskLookup) -> JSONResponse:
        """Summaries of up to 50 tasks a card shows as relations, read by primary key."""
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        entries = await asyncio.to_thread(
            store.lookup_items, owner, [(ref.source, ref.uid) for ref in body.refs]
        )
        return JSONResponse({"entries": entries}, headers={"Cache-Control": "no-store"})

    @router.get("/history")
    async def read_history(
        request: Request,
        snapshot: str | None = None,
        source_generation: str | None = None,
        after: str | None = None,
        before: str | None = None,
        source: str | None = None,
        uid: str | None = None,
        changed_after: str | None = None,
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=500, ge=1, le=5000),
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        after = _query_time(after, "after")
        before = _query_time(before, "before")
        changed_after = _query_time(changed_after, "changed_after")
        started = utc_text(datetime.now(UTC).timestamp())
        entries, next_cursor = await asyncio.to_thread(
            store.list_history,
            owner,
            HistoryQuery(
                source=source,
                uid=uid,
                changed_after=changed_after,
                snapshot=snapshot,
                source_generation=source_generation,
                after=after,
                before=before,
                cursor=cursor,
                limit=limit,
            ),
        )
        payload: dict[str, Any] = {"entries": entries, "changedThrough": started}
        if next_cursor is not None:
            payload["cursor"] = next_cursor
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/counts")
    async def read_counts(
        request: Request,
        project: str | None = Query(default=None, max_length=72),
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        bucket: Literal["hour", "day"] = "hour",
        tz_offset_minutes: int = Query(default=0, ge=-1439, le=1439),
        include_groups: Literal["0", "1"] = "0",
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(
            store.read_counts,
            owner,
            project=project,
            after=_query_time(from_, "from"),
            before=_query_time(to, "to"),
            bucket=bucket,
            tz_offset_minutes=tz_offset_minutes,
            include_groups=include_groups == "1",
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/overview")
    async def read_overview(
        request: Request,
        project: str | None = Query(default=None, max_length=72),
        group: str | None = Query(default=None, max_length=64),
        now_limit: int = Query(default=50, ge=1, le=200),
        since: str | None = None,
    ) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        since_text = _query_time(since, "since")
        from omnigent.server import session_live_state

        liveness_store = getattr(request.app.state, "session_liveness_store", None)
        now = time.time()

        def read() -> dict[str, Any]:
            online_hosts = (
                session_live_state.online_liveness_hosts(
                    getattr(request.app.state, "host_store", None)
                )
                if liveness_store is not None
                else set()
            )
            payload = read_task_board_overview(
                store,
                owner,
                project=project,
                group=group if project is not None else None,
                project_owner=project_owner,
                include_unowned_projects=(owner == RESERVED_USER_LOCAL),
                now=now,
                now_limit=now_limit,
                liveness_store=liveness_store,
                online_hosts=online_hosts,
            )
            if liveness_store is not None:
                payload["sessions"] = liveness_store.overview(owner, online_hosts, now=now)
            return payload

        payload = await asyncio.to_thread(read)
        if since_text is not None:
            # Files changed since the caller's local midnight, for the Overview block.
            payload["docs_today"] = await asyncio.to_thread(
                read_docs_today, store, owner, utc_timestamp(since_text)
            )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/progress/overview")
    async def get_progress_overview(
        request: Request,
        filter_mode: Annotated[OverviewFilterMode, Query(alias="filter")] = "all",
        cursor: Annotated[str | None, Query(max_length=4096)] = None,
        page_size: Annotated[int, Query(ge=1, le=50)] = 4,
        backfill_days: Annotated[int | None, Query(ge=0, le=30)] = None,
        project: Annotated[str | None, Query(max_length=72)] = None,
        tz_offset_minutes: Annotated[int, Query(ge=-1439, le=1439)] = 0,
    ) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        from omnigent.server import session_live_state

        liveness_store = getattr(request.app.state, "session_liveness_store", None)
        host_store = getattr(request.app.state, "host_store", None)
        prefs_store = getattr(request.app.state, "user_preferences_store", None)

        now = time.time()
        online_hosts = (
            await asyncio.to_thread(session_live_state.online_liveness_hosts, host_store)
            if liveness_store is not None
            else set()
        )
        after, _ = window_cursor(cursor) if filter_mode == "stopped" else (None, None)
        signals, next_root = (
            await load_recovery_signals(
                liveness_store,
                owner,
                online_hosts,
                now,
                request.app.state,
                after,
                show_stopped=filter_mode == "stopped",
            )
            if liveness_store is not None
            else ({}, None)
        )

        def read() -> dict[str, Any]:
            return read_overview_progress(
                store,
                owner,
                now=now,
                recovery_signals=signals,
                next_root=next_root,
                filter_mode=filter_mode,
                cursor=cursor,
                page_size=page_size,
                backfill_days=backfill_days,
                project=project,
                project_owner=project_owner,
                include_unowned_projects=(owner == RESERVED_USER_LOCAL),
                tz_offset_minutes=tz_offset_minutes,
                settle_expired=True,
                liveness_store=liveness_store,
                online_hosts=online_hosts,
                user_preferences_store=prefs_store,
            )

        payload = await asyncio.to_thread(read)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/progress/project")
    async def get_progress_project(
        request: Request,
        project: Annotated[str, Query(max_length=72)],
        day: Annotated[str | None, Query(max_length=16)] = None,
        tz_offset_minutes: Annotated[int, Query(ge=-1439, le=1439)] = 0,
        wait_cursor: Annotated[str | None, Query(max_length=4096)] = None,
        day_cursor: Annotated[str | None, Query(max_length=4096)] = None,
        open_cursor: Annotated[str | None, Query(max_length=4096)] = None,
        done_cursor: Annotated[str | None, Query(max_length=4096)] = None,
        shelved_open: Annotated[bool, Query()] = False,
        in_progress_limit: Annotated[int, Query(ge=1, le=50)] = 5,
        page_size: Annotated[int, Query(ge=1, le=50)] = 14,
    ) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        from omnigent.server import session_live_state

        liveness_store = getattr(request.app.state, "session_liveness_store", None)
        host_store = getattr(request.app.state, "host_store", None)

        def read() -> dict[str, Any]:
            online_hosts = (
                session_live_state.online_liveness_hosts(host_store)
                if liveness_store is not None
                else set()
            )
            return read_project_digest(
                store,
                owner,
                project=project,
                day=day,
                tz_offset_minutes=tz_offset_minutes,
                wait_cursor=wait_cursor,
                day_cursor=day_cursor,
                open_cursor=open_cursor,
                done_cursor=done_cursor,
                shelved_open=shelved_open,
                in_progress_limit=in_progress_limit,
                page_size=page_size,
                settle_expired=True,
                project_owner=project_owner,
                include_unowned_projects=(owner == RESERVED_USER_LOCAL),
                liveness_store=liveness_store,
                online_hosts=online_hosts,
            )

        payload = await asyncio.to_thread(read)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/tree")
    async def read_tree(
        request: Request,
        project: str | None = Query(default=None, max_length=72),
        group: str | None = Query(default=None, max_length=64),
    ) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        from omnigent.server import session_live_state

        liveness_store = getattr(request.app.state, "session_liveness_store", None)
        payload = await asyncio.to_thread(
            read_task_board_tree,
            store,
            owner,
            project=project,
            group=group,
            project_owner=project_owner,
            include_unowned_projects=(owner == RESERVED_USER_LOCAL),
            liveness_store=liveness_store,
            online_hosts=(
                await asyncio.to_thread(
                    session_live_state.online_liveness_hosts,
                    getattr(request.app.state, "host_store", None),
                )
                if liveness_store is not None
                else ()
            ),
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/follows")
    async def read_follows(request: Request) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(
            read_task_board_follows,
            store,
            owner,
            project_owner=project_owner,
            include_unowned_projects=(owner == RESERVED_USER_LOCAL),
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.put("/follows")
    async def put_follow(request: Request, body: _FollowUpsert) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        payload = await asyncio.to_thread(
            upsert_task_board_follow,
            store,
            owner,
            body.scope_kind,
            body.scope_id,
            keep_until_new=body.keep_until_new,
            project_owner=project_owner,
            include_unowned_projects=(owner == RESERVED_USER_LOCAL),
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.delete("/follows", status_code=204)
    async def delete_follow(
        request: Request,
        scope_kind: Literal["project", "series"] | None = None,
        scope_id: str | None = Query(default=None, max_length=160),
        notice_id: str | None = Query(default=None, max_length=128),
    ) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        has_scope = scope_kind is not None or scope_id is not None
        has_notice = notice_id is not None
        if has_notice == has_scope:
            raise ReportError(
                "bad_value",
                "scope_id",
                "Supply either (scope_kind, scope_id) or notice_id",
            )
        if has_notice:
            assert notice_id is not None
            await asyncio.to_thread(dismiss_task_board_follow_notice, store, owner, notice_id)
        else:
            if scope_kind is None or scope_id is None:
                raise ReportError(
                    "bad_value",
                    "scope_id",
                    "Both scope_kind and scope_id are required",
                )
            await asyncio.to_thread(delete_task_board_follow, store, owner, scope_kind, scope_id)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/search")
    async def search_tasks(
        request: Request,
        q: str | None = Query(default=None, max_length=SEARCH_TEXT_LIMIT),
        project: str | None = Query(default=None, max_length=72),
        series: str | None = Query(default=None, max_length=64),
        state: Literal["closed", "done", "cancelled", "open"] = "closed",
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        host: str | None = Query(default=None, max_length=128),
        agent: str | None = Query(default=None, max_length=128),
        sort: Literal["relevance", "end", "key", "project"] | None = None,
        dir: Literal["asc", "desc"] | None = None,
        cursor: str | None = Query(default=None, max_length=4096),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        entries, next_cursor = await asyncio.to_thread(
            store.search_items,
            owner,
            SearchQuery(
                text=q,
                project=project,
                series=series,
                state=state,
                after=_query_time(from_, "from"),
                before=_query_time(to, "to"),
                host=host,
                agent=agent,
                sort=sort,
                direction=dir,
                cursor=cursor,
                limit=limit,
            ),
        )
        payload: dict[str, Any] = {"entries": entries, "more": next_cursor is not None}
        if next_cursor is not None:
            payload["cursor"] = next_cursor
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/search/options")
    async def read_search_options(request: Request) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        options = await asyncio.to_thread(store.read_search_options, owner)
        return JSONResponse(options, headers={"Cache-Control": "no-store"})

    @router.get("/summary")
    async def read_summary(request: Request) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        summary = await asyncio.to_thread(store.read_project_summary, owner)
        return JSONResponse(summary, headers={"Cache-Control": "no-store"})

    @router.get("/summary/groups")
    async def read_summary_groups(
        request: Request,
        project: str = Query(max_length=72),
        from_: str = Query(alias="from"),
        to: str = Query(...),
        tz_offset_minutes: int = Query(default=0, ge=-1439, le=1439),
    ) -> JSONResponse:
        """One project's series breakdown, read when the summary expands it.

        The window is required: an unbounded read would materialize every item.
        An empty project key is the native board's unassigned bucket.
        """
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        after = _query_time(from_, "from")
        before = _query_time(to, "to")
        assert after is not None and before is not None
        payload = await asyncio.to_thread(
            store.read_project_groups,
            owner,
            project,
            after=after,
            before=before,
            tz_offset_minutes=tz_offset_minutes,
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/item/sessions")
    async def read_item_sessions(
        request: Request,
        source: str = Query(min_length=1, max_length=64),
        uid: str = Query(min_length=1, max_length=255),
    ) -> JSONResponse:
        """The sessions that worked one task, read when a summary task expands."""
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        payload = await asyncio.to_thread(store.read_item_sessions, owner, source, uid)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/sources/{source_id}/display")
    async def read_display(
        source_id: str,
        request: Request,
        snapshot: str | None = None,
        source_generation: str | None = None,
        part: Literal[
            "identity", "future", "closedDays", "accountDays", "releases", "repositoryDailyCommits"
        ] = "identity",
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=1000, ge=1, le=1000),
    ) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if cursor and (not snapshot or not source_generation):
            raise ReportError(
                "bad_value", "cursor", "Paged display reads require source and snapshot pins"
            )
        if cursor is not None and len(cursor) > 4096:
            raise ReportError("too_long", "cursor", "Display cursor exceeds limit")
        payload = await asyncio.to_thread(
            store.read_display,
            owner,
            source_id,
            snapshot=snapshot,
            source_generation=source_generation,
            part=part,
            after=from_,
            before=to,
            cursor=cursor,
            limit=limit,
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.patch("/sources/{source_id}")
    async def patch_source(
        source_id: str, request: Request, body: _SourceProjectPatch
    ) -> JSONResponse:
        project_owner = require_user(request, auth_provider)
        owner = project_owner or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        reject_reserved_source(source_id)
        if SOURCE_ID_RE.fullmatch(source_id) is None:
            raise ReportError("bad_value", "source_id", "Invalid source id")
        project_id = body.project_id
        if project_id is not None:
            project_store = getattr(request.app.state, "project_store", None)
            if project_store is None:
                raise ReportError("not_found", "project_id", "Project not found", status=404)
            project = await asyncio.to_thread(project_store.get, project_id, user_id=project_owner)
            if project is None:
                raise ReportError("not_found", "project_id", "Project not found", status=404)
            project_id = project.id
        updated = await asyncio.to_thread(
            store.assign_source_project, owner, source_id, project_id
        )
        if updated is None:
            raise ReportError("not_found", "source_id", "Source not found", status=404)
        return JSONResponse(updated, headers={"Cache-Control": "no-store"})

    @router.delete("/sources/{source_id}", status_code=204)
    async def delete_source(source_id: str, request: Request) -> Response:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        require_trusted_origin(request)
        reject_reserved_source(source_id)
        if not await asyncio.to_thread(store.delete_source, owner, source_id):
            raise ReportError("not_found", "source_id", "Source not found", status=404)
        evaluator = getattr(request.app.state, "task_board_report_evaluator", None)
        if evaluator is not None:
            from omnigent.db.db_models import current_workspace_id

            evaluator.clear_source(current_workspace_id(), owner, source_id)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/sources")
    async def read_sources(request: Request, source: str | None = None) -> JSONResponse:
        owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        sources = await asyncio.to_thread(store.list_sources, owner, source=source)
        return JSONResponse({"sources": sources}, headers={"Cache-Control": "no-store"})

    if conversation_store is not None:

        @router.get("/account-spend")
        async def read_account_spend(
            request: Request,
            from_: str = Query(alias="from"),
            to: str | None = None,
        ) -> JSONResponse:
            """The caller's whole-account spend over the period's UTC days."""
            from_day = _query_day(from_, "from")
            to_day = _query_day(to, "to") if to is not None else None
            assert from_day is not None
            if to_day is not None and to_day < from_day:
                raise ReportError("bad_value", "to", "to must be on or after from")
            owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL

            def read() -> dict[str, Any]:
                rows = conversation_store.list_daily_costs(owner, from_day, to_day)
                priced = [(day, float(cost)) for day, cost in rows if cost is not None]
                return {
                    "cost_usd": sum(cost for _, cost in priced),
                    "priced_days": len(priced),
                }

            payload = await asyncio.to_thread(read)
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    if project_usage_store is not None:

        @router.get("/project-usage")
        async def read_project_usage(
            request: Request,
            project: str | None = Query(default=None, max_length=64),
            from_: str | None = Query(default=None, alias="from"),
            to: str | None = None,
            limit: int = Query(default=1000, ge=1, le=5000),
        ) -> JSONResponse:
            owner = require_user(request, auth_provider) or RESERVED_USER_LOCAL
            from_day = _query_day(from_, "from")
            to_day = _query_day(to, "to")
            summaries, truncated = await asyncio.to_thread(
                project_usage_store.summarize_by_project,
                owner,
                project_id=project,
                from_day=from_day,
                to_day=to_day,
                limit=limit,
            )
            return JSONResponse(
                {
                    "projects": [asdict(summary) for summary in summaries],
                    "truncated": truncated,
                },
                headers={"Cache-Control": "no-store"},
            )

    from omnigent.server.routes.task_attention import add_task_digest_routes

    add_task_digest_routes(router, store, auth_provider)
    if native_attention:
        from omnigent.server.routes.task_attention import add_task_attention_routes
        from omnigent.stores.task_board_attention_store import AttentionStore

        add_task_attention_routes(router, store, AttentionStore("", board=store), auth_provider)
    return router
