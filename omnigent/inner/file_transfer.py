"""Request models and bounded upload relay shared by the server and runner."""

from __future__ import annotations

import base64
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeVar

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, model_validator

from omnigent.inner.file_mutations import CHUNK_BYTES, ConflictChoice, file_parts, invalid

MutationCall = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class MkdirRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    parents: bool = False


class MoveCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    destination: str
    on_conflict: ConflictChoice = "skip"


class TransferLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    environment_id: str | None = None
    folder_id: str | None = None

    @model_validator(mode="after")
    def validate_location(self) -> TransferLocation:
        if self.environment_id is None and self.folder_id:
            return self
        if (
            self.folder_id is None
            and self.environment_id
            and self.environment_id not in (".", "..")
        ):
            return self
        raise ValueError("Specify exactly one environment_id or folder_id")


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: TransferLocation
    destination: TransferLocation
    operation: Literal["copy", "move"]
    on_conflict: ConflictChoice = "skip"


_Model = TypeVar("_Model", bound=BaseModel)


async def mutation_body(request: Request, model: type[_Model]) -> _Model:
    try:
        return model.model_validate(await request.json())
    except ValueError as exc:
        raise invalid("Invalid filesystem request parameters") from exc


def upload_size(request: Request, limit: int | None) -> int | None:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/octet-stream":
        raise invalid("Expected an application/octet-stream body")
    raw_size = request.headers.get("content-length")
    if raw_size is None:
        return None
    try:
        size = int(raw_size)
    except ValueError as exc:
        raise invalid("Invalid Content-Length") from exc
    if size < 0:
        raise invalid("Invalid Content-Length")
    _check_limit(size, limit)
    return size


def _check_limit(size: int, limit: int | None) -> None:
    if limit is not None and size > limit:
        raise HTTPException(status_code=413, detail=f"File exceeds the {limit}-byte upload limit")


async def stream_upload(
    request: Request,
    endpoint: MutationCall,
    path: str,
    *,
    on_conflict: ConflictChoice,
    limit: int | None,
    expected_size: int | None,
) -> dict[str, Any]:
    """Relay raw bytes in bounded messages through request-buffering runner tunnels."""
    file_parts(path)
    handle = uuid.uuid4().hex
    published = False
    try:
        await endpoint(
            {
                "action": "begin_write",
                "handle": handle,
                "path": path,
                "kind": "file",
                "on_conflict": on_conflict,
            }
        )
        await endpoint(
            {
                "action": "write",
                "handle": handle,
                "frame": {"entry": "", "kind": "file", "size": expected_size},
            }
        )
        received = 0
        async for data in request.stream():
            received += len(data)
            _check_limit(received, limit)
            if expected_size is not None and received > expected_size:
                raise invalid("Upload exceeded its declared length")
            chunk = memoryview(data)
            for offset in range(0, len(chunk), CHUNK_BYTES):
                encoded = base64.b64encode(chunk[offset : offset + CHUNK_BYTES]).decode("ascii")
                await endpoint({"action": "write", "handle": handle, "frame": {"chunk": encoded}})
        if expected_size is not None and received != expected_size:
            raise invalid("Upload ended before its declared length")
        result = await endpoint({"action": "publish", "handle": handle})
        published = True
        return result
    finally:
        if not published:
            # A lost publish reply has an unknown outcome. Abort only frees
            # the staging handle and cannot touch a published destination.
            with contextlib.suppress(Exception):
                await endpoint({"action": "abort_write", "handle": handle})
