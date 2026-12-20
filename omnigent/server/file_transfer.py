"""Coordinate staged transfers across session workspaces and server folders."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any, Literal

from fastapi import HTTPException, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.async_utils import run_sync_cleanup
from omnigent.inner.file_mutations import ConflictChoice, invalid, mutation_error
from omnigent.inner.file_transfer import MutationCall
from omnigent.server.admin_list import AdminList
from omnigent.server.auth import (
    ADMIN_VIEW_COOKIE,
    AuthProvider,
    authentication_requires_identity,
    effective_admin,
)
from omnigent.server.routes._auth_helpers import get_user_id
from omnigent.server.shared_folders import SharedFoldersService
from omnigent.stores.permission_store import PermissionStore


async def require_server_folder_admin(
    request: Request,
    folders: SharedFoldersService | None,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
    admin_list: AdminList | None,
) -> str | None:
    """Enforce the same server-folder boundary for standalone and transfer routes."""
    if folders is None or not folders.is_configured:
        raise OmnigentError("Not found", code=ErrorCode.NOT_FOUND)
    user_id = get_user_id(request, auth_provider)
    requires_identity = authentication_requires_identity(auth_provider)
    if requires_identity and request.cookies.get(ADMIN_VIEW_COOKIE) == "off":
        raise OmnigentError("Admin privileges required", code=ErrorCode.FORBIDDEN)
    if permission_store is None and not requires_identity:
        return user_id
    if user_id is None:
        raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
    is_admin = permission_store is not None and await asyncio.to_thread(
        permission_store.is_admin, user_id
    )
    if not is_admin and admin_list is not None:
        is_admin = admin_list.is_admin(user_id)
    if not effective_admin(is_admin):
        raise OmnigentError("Admin privileges required", code=ErrorCode.FORBIDDEN)
    return user_id


async def server_folder_endpoint(folders: SharedFoldersService, folder_id: str) -> MutationCall:
    session = await asyncio.to_thread(folders.transfer_session, folder_id)

    async def call(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await run_sync_cleanup(
                session.execute, payload, component="server_file_transfer"
            )
        except OSError as exc:
            raise mutation_error(exc) from exc

    return call


def _error_message(error: OmnigentError | HTTPException) -> str:
    return error.message if isinstance(error, OmnigentError) else str(error.detail)


def failed_transfer(error: OmnigentError | HTTPException, side: str) -> dict[str, str]:
    code = error.http_status if isinstance(error, OmnigentError) else error.status_code
    status = "conflict" if code == 409 and side == "destination" else "failed"
    return {"status": status, "side": side, "error": _error_message(error)}


async def transfer_files(
    source: MutationCall,
    destination: MutationCall,
    source_path: str,
    destination_path: str,
    *,
    operation: Literal["copy", "move"],
    on_conflict: ConflictChoice,
) -> dict[str, str]:
    """Relay a tree and remove its source only after a confirmed publication."""
    src_handle, dst_handle = uuid.uuid4().hex, uuid.uuid4().hex
    side = "source"
    version: str | None = None
    published = False
    destination_started = False
    try:
        info = await source({"action": "begin_read", "handle": src_handle, "path": source_path})
        side = "destination"
        destination_started = True
        await destination(
            {
                "action": "begin_write",
                "handle": dst_handle,
                "path": destination_path,
                "kind": info.get("kind"),
                "identity": info.get("identity"),
                "identity_domain": info.get("identity_domain"),
                "on_conflict": on_conflict,
            }
        )
        while True:
            side = "source"
            frame = await source({"action": "read", "handle": src_handle})
            if not frame:
                raise invalid("Source stream closed before completion")
            if isinstance(frame.get("version"), str):
                version = frame["version"]
                break
            side = "destination"
            await destination({"action": "write", "handle": dst_handle, "frame": frame})
        side = "destination"
        result = await destination({"action": "publish", "handle": dst_handle})
        path = result.get("path")
        if result.get("status") != "done" or not isinstance(path, str):
            raise HTTPException(
                status_code=502, detail="Destination publication could not be confirmed"
            )
        published = True
    except (OmnigentError, HTTPException) as exc:
        return failed_transfer(exc, side)
    finally:
        with contextlib.suppress(Exception):
            await source({"action": "end_read", "handle": src_handle})
        if destination_started and not published:
            with contextlib.suppress(Exception):
                await destination({"action": "abort_write", "handle": dst_handle})

    if operation == "move":
        try:
            result = await source(
                {"action": "remove_copied", "path": source_path, "version": version}
            )
        except (OmnigentError, HTTPException) as exc:
            return {
                "status": "failed",
                "path": path,
                "side": "source",
                "error": f"Source removal outcome is unknown. {_error_message(exc)}",
            }
        if result.get("removed") is not True:
            answered = result.get("removed") is False
            message = result.get("message") if answered else None
            return {
                "status": "copied_source_kept"
                if answered and result.get("source_kept") is True
                else "failed",
                "path": path,
                "side": "source",
                "error": message
                if isinstance(message, str)
                else "Source removal outcome is unknown",
            }
    return {"status": "done", "path": path}
