"""Admin API routes for monthly cold-archive retention and restore."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes.sharing import _require_admin
from omnigent.server.server_config import (
    MAX_SESSION_AUTO_ARCHIVE_DAYS,
    MAX_SESSION_RETENTION_DAYS,
    session_archive_dir,
    session_retention_days,
    session_retention_days_config_default,
    session_retention_dry_run,
)
from omnigent.server.session_archive import (
    day_cutoff_epoch,
    validate_month_key,
)
from omnigent.server.session_auto_archive import (
    PREVIEW_LIMIT_DEFAULT,
    PREVIEW_LIMIT_MAX,
    SessionAutoArchive,
)
from omnigent.server.session_retention import SessionRetention
from omnigent.server.sharing_settings import (
    read_session_retention_days_override,
    write_session_auto_archive_child_days_override,
    write_session_auto_archive_days_override,
    write_session_retention_days_override,
)
from omnigent.stores.permission_store import PermissionStore


class SetSessionArchiveRequest(BaseModel):
    """Body for ``PUT /v1/session-archive``.

    Every field is optional so the admin page can save one control without
    resending the others; at least one must be present.
    """

    retention_days: StrictInt | None = Field(
        default=None,
        description=(
            "Rolling days to retain archived sessions in the live database before packing "
            "to cold storage (0 disables)."
        ),
    )
    auto_archive_days: StrictInt | None = Field(
        default=None,
        description=(
            "Idle days before a top-level session is archived automatically (0 disables)."
        ),
    )
    auto_archive_child_days: StrictInt | None = Field(
        default=None,
        description=("Idle days before a child session is archived automatically (0 disables)."),
    )


class PreviewSessionArchiveRequest(BaseModel):
    """Optional body for ``POST /v1/session-archive/preview``."""

    days: StrictInt | None = Field(
        default=None,
        description="Optional override rolling day window for a dry preview.",
    )


class PreviewAutoArchiveRequest(BaseModel):
    """Optional body for ``POST /v1/session-archive/auto-archive-preview``."""

    days: StrictInt | None = Field(
        default=None,
        description="Top-level idle window to preview, or the configured one.",
    )
    child_days: StrictInt | None = Field(
        default=None,
        description="Child idle window to preview, or the configured one.",
    )
    limit: StrictInt = Field(
        default=PREVIEW_LIMIT_DEFAULT,
        description="Most candidate sessions to list beside the counts.",
    )


class RunSessionArchiveRequest(BaseModel):
    """Optional body for ``POST /v1/session-archive/run``."""

    max_trees: StrictInt | None = Field(
        default=None,
        description=(
            "Maximum number of eligible trees to process. Setting max_trees=1 runs one "
            "real tree even when dry-run is active."
        ),
    )


class RestoreSessionArchiveRequest(BaseModel):
    """Body for ``POST /v1/session-archive/restore``."""

    root_id: str = Field(..., min_length=1, description="Root session id of the tree to restore.")


def _auto_archive_payload(
    auto_archive: SessionAutoArchive | None, workspace_id: int
) -> dict[str, Any]:
    """The ``auto_archive`` block: effective windows, dry-run state, last sweep.

    The sweep runs across workspaces, so its status file carries every
    workspace's sample sessions; an admin of one workspace gets the totals plus
    only its own samples, never another tenant's ids or titles.
    """
    if auto_archive is None:
        return {"state": "unavailable", "last_run": None}
    last_run = auto_archive.read_last_status()
    if last_run is not None:
        samples = last_run.get("samples")
        if isinstance(samples, list):
            last_run = {
                **last_run,
                "samples": [
                    sample
                    for sample in samples
                    if isinstance(sample, dict) and sample.get("workspace_id") == workspace_id
                ],
            }
    return {**auto_archive.settings_payload(), "last_run": last_run}


def _state_payload(
    retention: SessionRetention,
    workspace_id: int,
    auto_archive: SessionAutoArchive | None = None,
) -> dict[str, Any]:
    """Assemble the live status, settings, and month listing for *workspace_id*."""
    days = session_retention_days()
    config_default = session_retention_days_config_default()
    override = read_session_retention_days_override()
    dry_run = session_retention_dry_run()
    archive_dir = session_archive_dir()
    archive = retention.build_archive()
    archive_state = archive.state()

    cutoff: int | None = None
    cutoff_iso: str | None = None
    if days > 0:
        cutoff = day_cutoff_epoch(days)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=UTC).isoformat().replace("+00:00", "Z")

    if days <= 0:
        effective_state = "off"
    elif archive_state.status == "blocked":
        effective_state = "blocked"
    elif dry_run:
        effective_state = "dry-run"
    else:
        effective_state = "running"

    month_summaries = (
        [asdict(m) for m in archive.months(workspace_id)]
        if archive_dir is not None and archive.identity_matches_for_read()
        else []
    )
    unindexed_count = retention._store.search_index.count_unindexed(workspace_id)
    return {
        "object": "session_archive",
        "archive_dir": str(archive_dir) if archive_dir is not None else None,
        "retention_days": days,
        "retention_days_config_default": config_default,
        "retention_days_override": override,
        "retention_days_max": MAX_SESSION_RETENTION_DAYS,
        "dry_run": dry_run,
        "state": effective_state,
        "folder_ready": archive_state.status == "ready",
        "blocked_reason": archive_state.reason,
        "blocked_detail": archive_state.detail,
        "archive_id": archive_state.archive_id,
        "free_bytes": archive_state.free_bytes,
        "can_initialize": archive_state.can_initialize,
        "cutoff": cutoff,
        "cutoff_iso": cutoff_iso,
        "search_index_unindexed_count": unindexed_count,
        "last_run": retention.read_last_status(),
        "auto_archive": _auto_archive_payload(auto_archive, workspace_id),
        "months": month_summaries,
    }


def create_session_archive_router(
    retention: SessionRetention,
    *,
    auto_archive: SessionAutoArchive | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the admin cold-archive router (mounted under ``/v1``)."""
    router = APIRouter()

    def _payload(workspace_id: int) -> dict[str, Any]:
        return _state_payload(retention, workspace_id, auto_archive)

    @router.get("/session-archive")
    async def get_session_archive(request: Request) -> dict[str, Any]:
        """Return cold-archive configuration, folder readiness, last run, and months."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()
        return await asyncio.to_thread(_payload, workspace_id)

    @router.put("/session-archive")
    async def put_session_archive(
        request: Request,
        body: SetSessionArchiveRequest,
    ) -> dict[str, Any]:
        """Update admin overrides: rolling retention days and/or the idle auto-archive windows."""
        await _require_admin(request, auth_provider, permission_store)
        if (
            body.retention_days is None
            and body.auto_archive_days is None
            and body.auto_archive_child_days is None
        ):
            raise OmnigentError(
                "Send retention_days, auto_archive_days or auto_archive_child_days.",
                code=ErrorCode.INVALID_INPUT,
            )
        if body.retention_days is not None and (
            body.retention_days < 0 or body.retention_days > MAX_SESSION_RETENTION_DAYS
        ):
            raise OmnigentError(
                f"retention_days must be between 0 and {MAX_SESSION_RETENTION_DAYS}.",
                code=ErrorCode.INVALID_INPUT,
            )
        for field_name, value in (
            ("auto_archive_days", body.auto_archive_days),
            ("auto_archive_child_days", body.auto_archive_child_days),
        ):
            if value is not None and (value < 0 or value > MAX_SESSION_AUTO_ARCHIVE_DAYS):
                raise OmnigentError(
                    f"{field_name} must be between 0 and {MAX_SESSION_AUTO_ARCHIVE_DAYS}.",
                    code=ErrorCode.INVALID_INPUT,
                )
        if body.retention_days is not None:
            await asyncio.to_thread(write_session_retention_days_override, body.retention_days)
        if body.auto_archive_days is not None:
            await asyncio.to_thread(
                write_session_auto_archive_days_override, body.auto_archive_days
            )
        if body.auto_archive_child_days is not None:
            await asyncio.to_thread(
                write_session_auto_archive_child_days_override, body.auto_archive_child_days
            )
        workspace_id = current_workspace_id()
        return await asyncio.to_thread(_payload, workspace_id)

    @router.post("/session-archive/init")
    async def init_session_archive(request: Request) -> dict[str, Any]:
        """Write the cold-archive folder marker and pin its identity in the database."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()

        def _init() -> dict[str, Any]:
            archive = retention.build_archive()
            archive_id = archive.initialize()
            payload = _payload(workspace_id)
            payload["initialized"] = True
            payload["archive_id"] = archive_id
            return payload

        return await asyncio.to_thread(_init)

    @router.post("/session-archive/preview")
    async def preview_session_archive(
        request: Request,
        body: Annotated[PreviewSessionArchiveRequest | None, Body()] = None,
    ) -> dict[str, Any]:
        """Run the live eligibility query dry for the caller's workspace."""
        await _require_admin(request, auth_provider, permission_store)
        days = body.days if body is not None else None
        if days is not None and (days < 0 or days > MAX_SESSION_RETENTION_DAYS):
            raise OmnigentError(
                f"days must be between 0 and {MAX_SESSION_RETENTION_DAYS}.",
                code=ErrorCode.INVALID_INPUT,
            )
        workspace_id = current_workspace_id()
        preview = await retention.preview_workspace(workspace_id, days=days)
        return asdict(preview)

    @router.post("/session-archive/auto-archive-preview")
    async def preview_auto_archive(
        request: Request,
        body: Annotated[PreviewAutoArchiveRequest | None, Body()] = None,
    ) -> dict[str, Any]:
        """Classify the idle backlog the auto-archive sweep would act on.

        Read-only: nothing is archived, and the same exclusions the sweep
        rechecks under lock decide each row's verdict.
        """
        await _require_admin(request, auth_provider, permission_store)
        if auto_archive is None:
            raise OmnigentError(
                "Idle auto-archive is unavailable on this server.",
                code=ErrorCode.INVALID_INPUT,
            )
        days = body.days if body is not None else None
        child_days = body.child_days if body is not None else None
        limit = body.limit if body is not None else PREVIEW_LIMIT_DEFAULT
        for field_name, value in (("days", days), ("child_days", child_days)):
            if value is not None and (value < 0 or value > MAX_SESSION_AUTO_ARCHIVE_DAYS):
                raise OmnigentError(
                    f"{field_name} must be between 0 and {MAX_SESSION_AUTO_ARCHIVE_DAYS}.",
                    code=ErrorCode.INVALID_INPUT,
                )
        if limit < 1 or limit > PREVIEW_LIMIT_MAX:
            raise OmnigentError(
                f"limit must be between 1 and {PREVIEW_LIMIT_MAX}.",
                code=ErrorCode.INVALID_INPUT,
            )
        workspace_id = current_workspace_id()
        return await auto_archive.preview(
            workspace_id, days=days, child_days=child_days, limit=limit
        )

    @router.post("/session-archive/run")
    async def run_session_archive(
        request: Request,
        body: Annotated[RunSessionArchiveRequest | None, Body()] = None,
    ) -> dict[str, Any]:
        """Trigger one retention sweep now for the caller's workspace."""
        await _require_admin(request, auth_provider, permission_store)
        max_trees = body.max_trees if body is not None else None
        if max_trees is not None and max_trees < 1:
            raise OmnigentError(
                "max_trees must be at least 1.",
                code=ErrorCode.INVALID_INPUT,
            )
        workspace_id = current_workspace_id()
        summary = await retention.sweep_once(
            max_trees=max_trees,
            ignore_dry_run=(max_trees == 1),
            workspace_ids=[workspace_id],
        )
        return asdict(summary)

    @router.get("/session-archive/months/{month}")
    async def get_session_archive_month(request: Request, month: str) -> dict[str, Any]:
        """List cold-packed session trees for one ``YYYY-MM`` month in the caller's workspace."""
        await _require_admin(request, auth_provider, permission_store)
        validated = validate_month_key(month)
        workspace_id = current_workspace_id()

        def _list_month() -> dict[str, Any]:
            archive = retention.build_archive()
            trees = archive.month_trees(workspace_id, validated)
            return {
                "workspace_id": workspace_id,
                "month": validated,
                "trees": [asdict(t) for t in trees],
            }

        return await asyncio.to_thread(_list_month)

    @router.post("/session-archive/restore")
    async def restore_session_archive(
        request: Request,
        body: RestoreSessionArchiveRequest,
    ) -> dict[str, Any]:
        """Restore one cold-packed session tree into the caller's workspace."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()

        def _restore() -> dict[str, Any]:
            archive = retention.build_archive()
            result = archive.restore_tree(workspace_id, body.root_id)
            return asdict(result)

        return await asyncio.to_thread(_restore)

    @router.post("/session-archive/reconcile-index")
    async def reconcile_session_archive_index(request: Request) -> Any:
        """Retire cold search index rows whose pack folders no longer exist on disk."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()

        def _reconcile() -> dict[str, Any]:
            archive = retention.build_archive()
            return archive.reconcile_search_index(workspace_id)

        result = await asyncio.to_thread(_reconcile)
        if result.get("status") == "blocked":
            return JSONResponse(status_code=409, content=result)
        return result

    return router
