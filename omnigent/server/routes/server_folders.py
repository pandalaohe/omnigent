"""Admin-gated REST routes for allow-listed server shared folders (``/v1/server-folders``)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.responses import RangeNotSatisfiable

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.native_attachments import (
    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
    CAP_FILESYSTEM_ATTACHMENTS,
)
from omnigent.runner.resource_routes import _download_byte_range
from omnigent.runtime.content_resolver import (
    IMAGE_UNCOMPRESSED_UPLOAD_BYTES,
    ImageCompressionError,
    _resolve_content_type,
    attachment_delivery,
    attachment_text_type_for_extension,
    attachment_upload_limit,
    compress_image_attachment,
    image_filename_for_content_type,
    image_needs_compression,
)
from omnigent.server.admin_list import AdminList
from omnigent.server.auth import LEVEL_EDIT, AuthProvider, effective_admin
from omnigent.server.routes._auth_helpers import get_user_id, require_access_and_level
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._sessions.helpers import (
    _attachment_disposition,
    _enforce_filesystem_attachment_policy,
    _filesystem_attachment_policy,
    _publish_and_persist_resource_event,
    _stored_file_to_resource,
    require_filesystem_attachment_runtime,
)
from omnigent.server.routes.sessions.routes_resources import (
    _FILE_STREAM_CHUNK_BYTES,
    _attachment_upload_lock,
    _delete_failed_upload,
    _UploadBodyLimitRoute,
)
from omnigent.server.server_config import (
    attachment_limits,
    filesystem_attachment_upload_limit,
)
from omnigent.server.shared_folders import SharedFoldersService
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.http_etag import if_none_match_matches

_logger = logging.getLogger(__name__)


class _MkdirRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    parents: bool = False


class _MoveOrCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    destination: str
    on_conflict: Literal["fail", "replace"] = "fail"


class _UpdateSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str | None = None
    hosts: dict[str, str]
    other_hosts: str
    revision: int


class _ImportAttachmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    session_id: str


def _configured_limit_for_type(
    content_type: str,
    limits: dict[str, int | None],
    fallback: int | None,
) -> int | None:
    if content_type.startswith("image/"):
        key = "image_bytes"
    elif content_type == "application/pdf":
        key = "pdf_bytes"
    elif content_type.startswith("text/") or fallback is not None:
        key = "text_bytes"
    else:
        return fallback
    return limits.get(key, fallback)


def _format_byte_limit(limit: int) -> str:
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB"
    if limit >= 1024 and limit % 1024 == 0:
        return f"{limit // 1024} KiB"
    return f"{limit} B"


def _download_etag(fobj: BinaryIO) -> str | None:
    try:
        st = os.fstat(fobj.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    return f'"{st.st_dev:x}-{st.st_ino:x}-{st.st_size:x}-{st.st_mtime_ns:x}-{st.st_ctime_ns:x}"'


async def _stream_upload_to_temp(
    file: UploadFile,
    temp_path: Path,
    per_file_limit: int | None,
) -> int:
    """Stream an uploaded multipart file to *temp_path* while enforcing *per_file_limit*."""
    bytes_written = 0
    fh = temp_path.open("wb")
    try:
        while True:
            chunk = await file.read(_FILE_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            bytes_written += len(chunk)
            if per_file_limit is not None and bytes_written > per_file_limit:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"File exceeds the maximum upload size of "
                        f"{_format_byte_limit(per_file_limit)}"
                    ),
                )
            await asyncio.to_thread(fh.write, chunk)
        await asyncio.to_thread(fh.flush)
    except BaseException:
        try:
            fh.close()
        finally:
            with contextlib.suppress(OSError):
                temp_path.unlink(missing_ok=True)
        raise
    else:
        fh.close()
    return bytes_written


async def _build_download_response(
    *,
    fobj: BinaryIO,
    resolved: Path,
    st: os.stat_result,
    weak_etag: str | None,
    strong_etag: str | None,
    range_header: str | None,
    if_range_header: str | None,
    if_none_match: str | None,
) -> Response:
    media_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    size = st.st_size
    is_ranged = range_header is not None or if_range_header is not None
    response_etag = strong_etag if is_ranged else weak_etag

    if response_etag is not None and if_none_match_matches(if_none_match, response_etag):
        fobj.close()
        return Response(
            status_code=304,
            headers={"ETag": response_etag, "Cache-Control": "no-store"},
        )

    headers: dict[str, str] = {"Accept-Ranges": "bytes"}
    if response_etag is not None:
        headers["ETag"] = response_etag

    effective_range_header = range_header
    if if_range_header is not None and (
        strong_etag is None or if_range_header.strip() != strong_etag
    ):
        effective_range_header = None

    try:
        byte_range = (
            _download_byte_range(effective_range_header, size) if effective_range_header else None
        )
    except RangeNotSatisfiable:
        fobj.close()
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status_code=416, headers=headers, media_type=media_type)

    start, end = byte_range if byte_range is not None else (0, size)
    length = end - start
    if byte_range is not None:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"

    async def _chunks() -> AsyncIterator[bytes]:
        remaining = length
        try:
            if start:
                await asyncio.to_thread(fobj.seek, start)
            while remaining > 0:
                chunk = await asyncio.to_thread(
                    fobj.read, min(_FILE_STREAM_CHUNK_BYTES, remaining)
                )
                if not chunk:
                    _logger.warning(
                        "Shared folder download of %s aborted: file shrank while streaming",
                        resolved.name,
                    )
                    raise RuntimeError(f"{resolved.name} shrank during download")
                if byte_range is not None and strong_etag is not None:
                    current_etag = await asyncio.to_thread(_download_etag, fobj)
                    if current_etag != strong_etag:
                        _logger.warning(
                            "Shared folder range download of %s aborted: file changed",
                            resolved.name,
                        )
                        raise RuntimeError(f"{resolved.name} changed during range download")
                remaining -= len(chunk)
                yield chunk
        finally:
            fobj.close()

    headers.update(
        {
            "Content-Length": str(length),
            "Content-Disposition": _attachment_disposition(resolved.name),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
    )
    return StreamingResponse(
        _chunks(),
        status_code=206 if byte_range is not None else 200,
        media_type=media_type,
        headers=headers,
    )


async def _store_imported_file(
    *,
    request: Request,
    conv: Conversation,
    session_id: str,
    fobj: BinaryIO,
    resolved: Path,
    st: os.stat_result,
    file_store: FileStore,
    artifact_store: ArtifactStore,
    conversation_store: ConversationStore,
) -> dict[str, Any]:
    """Validate and copy an opened shared file into *session_id*'s attachments."""
    filename = resolved.name
    size = st.st_size
    policy = _filesystem_attachment_policy(request.app.state)
    guessed_type, _ = mimetypes.guess_type(filename)
    content_type = _resolve_content_type(guessed_type, filename)
    delivery = attachment_delivery(filename, guessed_type, policy)
    if delivery is None:
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported file type {content_type!r}; "
                "enable filesystem attachments or upload a supported image, PDF, or text file."
            ),
        )

    limits = attachment_limits()
    filesystem_required = delivery == "filesystem"
    base_type_limit = None if filesystem_required else attachment_upload_limit(content_type)
    type_limit = (
        None
        if filesystem_required
        else _configured_limit_for_type(content_type, limits, base_type_limit)
    )
    if type_limit is None and not filesystem_required:
        text_fallback = attachment_text_type_for_extension(filename)
        if text_fallback is not None:
            content_type = text_fallback
            type_limit = _configured_limit_for_type(
                content_type, limits, attachment_upload_limit(content_type)
            )
        elif policy.all_types:
            filesystem_required = True
        else:
            raise HTTPException(
                status_code=415,
                detail=f"Unsupported file type {content_type!r}",
            )

    use_filesystem = type_limit is None
    if not use_filesystem and type_limit is not None and size > type_limit:
        if policy.all_types or policy.matches(filename):
            use_filesystem = True
        else:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"File exceeds the maximum attachment size of {_format_byte_limit(type_limit)}"
                ),
            )

    if use_filesystem:
        require_filesystem_attachment_runtime(
            host_id=conv.host_id,
            runner_id=conv.runner_id,
            host_registry=getattr(request.app.state, "host_registry", None),
            tunnel_registry=getattr(request.app.state, "tunnel_registry", None),
            runner_router=getattr(request.app.state, "runner_router", None),
            capability=(
                CAP_FILESYSTEM_ATTACHMENTS
                if filesystem_required
                else CAP_FILESYSTEM_ATTACHMENT_DELIVERY
            ),
        )
        per_file_limit = filesystem_attachment_upload_limit()
        if per_file_limit is not None and size > per_file_limit:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"File exceeds the maximum upload size of {_format_byte_limit(per_file_limit)}"
                ),
            )
        async with _attachment_upload_lock(session_id):
            await asyncio.to_thread(
                _enforce_filesystem_attachment_policy,
                [filename],
                session_id=session_id,
                file_store=file_store,
                sizes=[size],
            )
            stored = await asyncio.to_thread(
                file_store.create,
                filename,
                size,
                content_type,
                session_id,
                None,
                None,
                {"delivery": "filesystem"},
            )
            try:
                await asyncio.to_thread(
                    artifact_store.put_stream,
                    stored.id,
                    fobj,
                    max_bytes=per_file_limit,
                )
            except ValueError as exc:
                await asyncio.to_thread(
                    _delete_failed_upload,
                    file_store,
                    artifact_store,
                    session_id=session_id,
                    file_id=stored.id,
                )
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except Exception as exc:
                await asyncio.to_thread(
                    _delete_failed_upload,
                    file_store,
                    artifact_store,
                    session_id=session_id,
                    file_id=stored.id,
                )
                raise OmnigentError(
                    "Failed to import file. Please try again.",
                    code=ErrorCode.INTERNAL_ERROR,
                ) from exc
    else:
        raw = await asyncio.to_thread(fobj.read)
        final_filename = filename
        final_content = raw
        final_content_type = content_type
        if image_needs_compression(len(raw), content_type):
            try:
                compressed, compressed_type, _ = await asyncio.to_thread(
                    compress_image_attachment, raw, content_type
                )
            except ImageCompressionError as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            final_content = compressed
            final_content_type = compressed_type
            final_filename = image_filename_for_content_type(filename, compressed_type)
        elif content_type.startswith("image/") and len(raw) > (
            limits.get("image_bytes") or IMAGE_UNCOMPRESSED_UPLOAD_BYTES
        ):
            raise HTTPException(status_code=413, detail="Image exceeds maximum upload size")

        stored = await asyncio.to_thread(
            file_store.create,
            final_filename,
            len(final_content),
            final_content_type,
            session_id,
        )
        try:
            await asyncio.to_thread(artifact_store.put, stored.id, final_content)
        except Exception as exc:
            await asyncio.to_thread(
                _delete_failed_upload,
                file_store,
                artifact_store,
                session_id=session_id,
                file_id=stored.id,
            )
            raise OmnigentError(
                "Failed to import file. Please try again.",
                code=ErrorCode.INTERNAL_ERROR,
            ) from exc

    resource = _stored_file_to_resource(session_id, stored)
    _publish_and_persist_resource_event(
        session_id,
        "session.resource.created",
        stored.id,
        "file",
        conversation_store,
        resource,
    )
    return resource


def create_server_folders_router(
    shared_folders: SharedFoldersService,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    admin_list: AdminList | None = None,
    conversation_store: ConversationStore | None = None,
    file_store: FileStore | None = None,
    artifact_store: ArtifactStore | None = None,
) -> APIRouter:
    """Build the ``/v1/server-folders`` router (mounted only when configured)."""
    router = APIRouter()
    upload_router = APIRouter(route_class=_UploadBodyLimitRoute)

    def _require_configured() -> None:
        if not shared_folders.is_configured:
            raise OmnigentError("Not found", code=ErrorCode.NOT_FOUND)

    async def _require_admin(request: Request) -> str | None:
        _require_configured()
        user_id = get_user_id(request, auth_provider)
        if permission_store is None:
            if auth_provider is not None:
                if user_id is None:
                    raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
                if admin_list is not None and effective_admin(admin_list.is_admin(user_id)):
                    return user_id
                raise OmnigentError("Admin privileges required", code=ErrorCode.FORBIDDEN)
            return user_id
        if user_id is None:
            raise OmnigentError("Authentication required", code=ErrorCode.UNAUTHORIZED)
        is_admin = await asyncio.to_thread(permission_store.is_admin, user_id)
        if not is_admin and admin_list is not None:
            is_admin = admin_list.is_admin(user_id)
        if not effective_admin(is_admin):
            raise OmnigentError("Admin privileges required", code=ErrorCode.FORBIDDEN)
        return user_id

    @router.get("/server-folders")
    async def list_server_folders(
        request: Request,
        host_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        await _require_admin(request)
        data = await asyncio.to_thread(shared_folders.list_folders, host_id=host_id)
        return {"object": "list", "data": data}

    @router.get("/server-folders/{folder_id}/settings")
    async def get_server_folder_settings(
        request: Request,
        folder_id: str,
    ) -> dict[str, Any]:
        await _require_admin(request)
        settings = await asyncio.to_thread(shared_folders.get_settings, folder_id)
        return settings.to_dict(folder_id)

    @router.put("/server-folders/{folder_id}/settings")
    async def update_server_folder_settings(
        request: Request,
        folder_id: str,
        body: _UpdateSettingsRequest,
    ) -> dict[str, Any]:
        user_id = await _require_admin(request)
        updated = await asyncio.to_thread(
            shared_folders.update_settings,
            folder_id,
            alias=body.alias,
            hosts=body.hosts,
            other_hosts=body.other_hosts,
            expected_revision=body.revision,
            updated_by=user_id,
        )
        return updated.to_dict(folder_id)

    @router.get("/server-folders/{folder_id}/entries")
    @router.get("/server-folders/{folder_id}/entries/{relative_path:path}")
    async def list_server_folder_entries(
        request: Request,
        folder_id: str,
        relative_path: str = "",
        limit: int = Query(default=200, ge=1, le=1000),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
        order: Literal["asc", "desc"] = Query(default="asc"),
    ) -> dict[str, Any]:
        await _require_admin(request)
        page = await asyncio.to_thread(
            shared_folders.list_entries,
            folder_id,
            relative_path,
            limit=limit,
            after=after,
            before=before,
            order=order,
        )
        return {
            "object": "list",
            "folder_id": page.folder_id,
            "path": page.path,
            "data": [entry.to_dict() for entry in page.data],
            "first_id": page.first_id,
            "last_id": page.last_id,
            "has_more": page.has_more,
        }

    @router.get("/server-folders/{folder_id}/content", response_model=None)
    @router.get("/server-folders/{folder_id}/content/{relative_path:path}", response_model=None)
    async def read_or_download_server_folder_content(
        request: Request,
        folder_id: str,
        relative_path: str = "",
        download: bool = Query(default=False),
    ) -> Response:
        await _require_admin(request)
        if_none_match = request.headers.get("if-none-match")
        if download:
            fobj, resolved, st, weak_etag, strong_etag = await asyncio.to_thread(
                shared_folders.open_download, folder_id, relative_path
            )
            return await _build_download_response(
                fobj=fobj,
                resolved=resolved,
                st=st,
                weak_etag=weak_etag,
                strong_etag=strong_etag,
                range_header=request.headers.get("range"),
                if_range_header=request.headers.get("if-range"),
                if_none_match=if_none_match,
            )

        content = await asyncio.to_thread(
            shared_folders.read_content,
            folder_id,
            relative_path,
            if_none_match=if_none_match,
        )
        headers = {"Cache-Control": "private, no-cache"}
        if content.etag is not None:
            headers["ETag"] = content.etag
        if content.not_modified:
            return Response(status_code=304, headers=headers)
        return JSONResponse(
            status_code=200,
            headers=headers,
            content={
                "object": "server_folder.file_content",
                "folder_id": content.folder_id,
                "path": content.path,
                "content_type": content.content_type,
                "bytes": content.bytes,
                "encoding": content.encoding,
                "content": content.content,
                "truncated": content.truncated,
                "etag": content.etag,
            },
        )

    @upload_router.post(
        "/server-folders/{folder_id}/upload",
        status_code=201,
        dependencies=[Depends(require_trusted_origin), Depends(_require_admin)],
    )
    @upload_router.post(
        "/server-folders/{folder_id}/upload/{relative_path:path}",
        status_code=201,
        dependencies=[Depends(require_trusted_origin), Depends(_require_admin)],
    )
    async def upload_to_server_folder(
        folder_id: str,
        file: Annotated[UploadFile, File()],
        relative_path: str = "",
        overwrite: Annotated[bool, Query()] = True,
    ) -> JSONResponse:
        try:
            folder, rel_dest, temp_path, dest_path, created = await asyncio.to_thread(
                shared_folders.prepare_upload_target,
                folder_id,
                relative_path,
                file.filename,
                overwrite=overwrite,
            )
            per_file_limit = filesystem_attachment_upload_limit()
            bytes_written = await _stream_upload_to_temp(file, temp_path, per_file_limit)
            entry = await asyncio.to_thread(
                shared_folders.finalize_upload, folder, rel_dest, temp_path, dest_path
            )
            return JSONResponse(
                status_code=201,
                content={
                    "object": "server_folder.upload_result",
                    "folder_id": folder_id,
                    "path": rel_dest,
                    "created": created,
                    "bytes_written": bytes_written,
                    "entry": entry.to_dict(),
                },
            )
        finally:
            await file.close()

    router.include_router(upload_router)

    @router.post("/server-folders/{folder_id}/mkdir", status_code=201)
    async def mkdir_in_server_folder(
        request: Request,
        folder_id: str,
        body: _MkdirRequest,
    ) -> JSONResponse:
        await _require_admin(request)
        rel_path, entry = await asyncio.to_thread(
            shared_folders.mkdir, folder_id, body.path, parents=body.parents
        )
        return JSONResponse(
            status_code=201,
            content={
                "object": "server_folder.mkdir_result",
                "folder_id": folder_id,
                "path": rel_path,
                "entry": entry.to_dict(),
            },
        )

    @router.post("/server-folders/{folder_id}/move")
    async def move_in_server_folder(
        request: Request,
        folder_id: str,
        body: _MoveOrCopyRequest,
    ) -> dict[str, Any]:
        await _require_admin(request)
        src_rel, dst_rel, entry = await asyncio.to_thread(
            shared_folders.move,
            folder_id,
            body.source,
            body.destination,
            on_conflict=body.on_conflict,
        )
        return {
            "object": "server_folder.move_result",
            "folder_id": folder_id,
            "source": src_rel,
            "destination": dst_rel,
            "entry": entry.to_dict(),
        }

    @router.post("/server-folders/{folder_id}/copy")
    async def copy_in_server_folder(
        request: Request,
        folder_id: str,
        body: _MoveOrCopyRequest,
    ) -> dict[str, Any]:
        await _require_admin(request)
        src_rel, dst_rel, entry = await asyncio.to_thread(
            shared_folders.copy,
            folder_id,
            body.source,
            body.destination,
            on_conflict=body.on_conflict,
        )
        return {
            "object": "server_folder.copy_result",
            "folder_id": folder_id,
            "source": src_rel,
            "destination": dst_rel,
            "entry": entry.to_dict(),
        }

    @router.delete("/server-folders/{folder_id}/entries")
    @router.delete("/server-folders/{folder_id}/entries/{relative_path:path}")
    async def delete_in_server_folder(
        request: Request,
        folder_id: str,
        relative_path: str = "",
        recursive: bool = Query(default=False),
    ) -> dict[str, Any]:
        await _require_admin(request)
        result = await asyncio.to_thread(
            shared_folders.delete_entry,
            folder_id,
            relative_path,
            recursive=recursive,
        )
        return result.to_dict()

    @router.get("/server-folders/{folder_id}/search")
    @router.get("/server-folders/{folder_id}/search/{relative_path:path}")
    async def search_in_server_folder(
        request: Request,
        folder_id: str,
        q: Annotated[str, Query()],
        relative_path: str = "",
        include: Annotated[list[str] | None, Query()] = None,
        exclude: Annotated[list[str] | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 500,
    ) -> dict[str, Any]:
        await _require_admin(request)
        result = await asyncio.to_thread(
            shared_folders.search_entries,
            folder_id,
            relative_path,
            query=q,
            include=include,
            exclude=exclude,
            limit=limit,
        )
        return {
            "object": "list",
            "folder_id": result.folder_id,
            "base": result.base,
            "data": [entry.to_dict() for entry in result.data],
            "has_more": result.has_more,
            "truncated": result.truncated,
        }

    @router.post("/server-folders/{folder_id}/import-attachment", status_code=201)
    async def import_server_folder_attachment(
        request: Request,
        folder_id: str,
        body: _ImportAttachmentRequest,
    ) -> JSONResponse:
        user_id = await _require_admin(request)
        if conversation_store is None or file_store is None or artifact_store is None:
            raise HTTPException(
                status_code=503,
                detail="Session attachment stores are unavailable",
            )
        access = await require_access_and_level(
            user_id,
            body.session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, body.session_id
        )
        if conv is None:
            raise OmnigentError("Conversation not found", code=ErrorCode.NOT_FOUND)

        fobj, resolved, st, _, _ = await asyncio.to_thread(
            shared_folders.open_download, folder_id, body.path
        )
        try:
            resource = await _store_imported_file(
                request=request,
                conv=conv,
                session_id=body.session_id,
                fobj=fobj,
                resolved=resolved,
                st=st,
                file_store=file_store,
                artifact_store=artifact_store,
                conversation_store=conversation_store,
            )
        finally:
            with contextlib.suppress(OSError):
                fobj.close()
        return JSONResponse(status_code=201, content=resource)

    return router
