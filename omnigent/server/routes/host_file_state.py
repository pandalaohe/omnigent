"""``GET /v1/hosts/{host_id}/file-state``: one file's state on its host, read on demand.

The host stats the path and, only when it is missing, looks it up in the Git
history of its nearest existing folder (:mod:`omnigent.host.file_state`). One
request is one ``host.fs_request`` round trip; nothing is checked in advance.
Owner-scoped like the host filesystem browse routes.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from omnigent.host.file_state import FILE_STATE_OP
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._host_filesystem import (
    HostFsError,
    HostFsUnavailableError,
    read_workspace_from_host,
)
from omnigent.server.routes._host_launch import host_absent_error
from omnigent.stores.host_store import HostStore

# An older host answers an op it doesn't know with this code.
_UNKNOWN_OP_CODE = "invalid_request"


def create_host_file_state_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    *,
    auth_provider: AuthProvider | None = None,
) -> APIRouter:
    """Build the router; mounted with ``prefix="/v1"``.

    :param host_registry: Live host connections on this replica.
    :param host_store: Host records, for the owner check.
    :param auth_provider: Resolves the caller; ``None`` in single-user mode.
    :returns: The router.
    """
    router = APIRouter()

    async def read_on_host(
        request: Request,
        host_id: str,
        *,
        op: str,
        workspace: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")
        if "\x00" in params.get("path", workspace):
            raise HTTPException(status_code=400, detail="path must not contain NUL bytes")
        conn = host_registry.get(host.host_id)
        if conn is None:
            raise host_absent_error(host)
        try:
            return await read_workspace_from_host(
                host_registry=host_registry,
                host_conn=conn,
                op=op,
                workspace=workspace,
                session_id="",
                params=params,
            )
        except HostFsUnavailableError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except HostFsError as exc:
            if exc.status == 400 and exc.code == _UNKNOWN_OP_CODE:
                raise HTTPException(
                    status_code=409,
                    detail="host_update_required: this host's omnigent cannot check files yet",
                ) from exc
            status = exc.status if exc.status in {400, 404} else 502
            raise HTTPException(status_code=status, detail=exc.message) from exc

    @router.get("/hosts/{host_id}/file-state")
    async def get_host_file_state(
        request: Request,
        host_id: str,
        path: str = Query(min_length=1),
        content: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Say whether a file is there, removed but in Git, or gone.

        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4"``.
        :param path: Absolute (or ``~``-prefixed) path on the host, e.g.
            ``"/opt/work/notes/plan.md"``.
        :param content: Also return the file's (or last committed version's) content.
        :returns: The host's answer with ``object: "host.file_state"``.
        :raises HTTPException: 404 host missing, 403 not the owner, 400 bad path,
            409 host offline or too old to answer, 504 no answer in time.
        """
        payload = await read_on_host(
            request,
            host_id,
            op=FILE_STATE_OP,
            workspace="~",
            params={"path": path, "content": content},
        )
        return {"object": "host.file_state", **payload}

    @router.get("/hosts/{host_id}/worktree-markers")
    async def get_worktree_markers(
        request: Request,
        host_id: str,
        worktree: Annotated[str, Query(min_length=1)],
        marker: Annotated[list[str], Query(min_length=1)],
    ) -> dict[str, Any]:
        """Check relative dependency markers on the owning host in one read."""
        return await read_on_host(
            request,
            host_id,
            op="worktree_markers",
            workspace=worktree,
            params={"markers": marker},
        )

    return router
