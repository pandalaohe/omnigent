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
from omnigent.server.session_retention import SessionRetention
from omnigent.server.sharing_settings import (
    read_session_retention_days_override,
    write_session_retention_days_override,
)
from omnigent.stores.permission_store import PermissionStore


class SetSessionArchiveRequest(BaseModel):
    """Body for ``PUT /v1/session-archive``."""

    retention_days: StrictInt = Field(
        ...,
        description=(
            "Rolling days to retain archived sessions in the live database before packing "
            "to cold storage (0 disables)."
        ),
    )


class PreviewSessionArchiveRequest(BaseModel):
    """Optional body for ``POST /v1/session-archive/preview``."""

    days: StrictInt | None = Field(
        default=None,
        description="Optional override rolling day window for a dry preview.",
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


def _state_payload(retention: SessionRetention, workspace_id: int) -> dict[str, Any]:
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
        "months": month_summaries,
    }


def create_session_archive_router(
    retention: SessionRetention,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the admin cold-archive router (mounted under ``/v1``)."""
    router = APIRouter()

    @router.get("/session-archive")
    async def get_session_archive(request: Request) -> dict[str, Any]:
        """Return cold-archive configuration, folder readiness, last run, and months."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()
        return await asyncio.to_thread(_state_payload, retention, workspace_id)

    @router.put("/session-archive")
    async def put_session_archive(
        request: Request,
        body: SetSessionArchiveRequest,
    ) -> dict[str, Any]:
        """Update the admin override for rolling retention days (0 = off)."""
        await _require_admin(request, auth_provider, permission_store)
        if body.retention_days < 0 or body.retention_days > MAX_SESSION_RETENTION_DAYS:
            raise OmnigentError(
                f"retention_days must be between 0 and {MAX_SESSION_RETENTION_DAYS}.",
                code=ErrorCode.INVALID_INPUT,
            )
        await asyncio.to_thread(write_session_retention_days_override, body.retention_days)
        workspace_id = current_workspace_id()
        return await asyncio.to_thread(_state_payload, retention, workspace_id)

    @router.post("/session-archive/init")
    async def init_session_archive(request: Request) -> dict[str, Any]:
        """Write the cold-archive folder marker and pin its identity in the database."""
        await _require_admin(request, auth_provider, permission_store)
        workspace_id = current_workspace_id()

        def _init() -> dict[str, Any]:
            archive = retention.build_archive()
            archive_id = archive.initialize()
            payload = _state_payload(retention, workspace_id)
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
