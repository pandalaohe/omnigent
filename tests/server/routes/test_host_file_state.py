"""``GET /v1/hosts/{id}/file-state`` through a fake tunnel to the real host handler."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    HostFsRequestFrame,
    HostFsResultFrame,
    HostHelloFrame,
    decode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.server.auth import AuthProvider
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.host_file_state import create_host_file_state_router
from omnigent.stores.host_store import HostStore

pytestmark = pytest.mark.asyncio

_HOST = "5f0c2a1e9b7d4c3a8e6f1d2b3c4a5e6f"
_ASLEEP = "6a1b2c3d4e5f60718293a4b5c6d7e8f9"
_MISSING = "7b2c3d4e5f60718293a4b5c6d7e8f9a0"
_OWNER = "owner@example.com"


class _HeaderAuth(AuthProvider):
    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("x-test-user")


class _FakeWebSocket:
    async def send_text(self, data: str) -> None:
        del data


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


Answer = Callable[[HostFsRequestFrame], HostFsResultFrame]


@pytest.fixture
async def client(
    db_uri: str,
) -> AsyncIterator[tuple[AsyncClient, HostStore, list[Any], dict[str, Answer]]]:
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(_HOST, "workstation", _OWNER)
    conn = registry.register(
        host_id=_HOST,
        ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
        hello=HostHelloFrame(version="0.1.0-test", frame_protocol_version=1, name="workstation"),
        owner=_OWNER,
    )
    process = HostProcess(
        identity=HostIdentity(host_id=_HOST, name="workstation"),
        server_url="http://localhost:8000",
    )
    answer: dict[str, Answer] = {"host": process._handle_fs_request}
    sent: list[Any] = []

    async def drain() -> None:
        while (queued := await conn.outbound_queue.get()) is not None:
            frame = decode_host_frame(queued.data)
            sent.append(frame)
            if isinstance(frame, HostFsRequestFrame):
                result = await asyncio.to_thread(answer["host"], frame)
                future = conn.pending_fs_requests.pop(frame.request_id, None)
                if future is not None and not future.done():
                    future.set_result(
                        {
                            "status": result.status,
                            "payload": result.payload,
                            "error_status": result.error_status,
                            "error_code": result.error_code,
                            "error": result.error,
                        }
                    )

    task = asyncio.create_task(drain())
    app = FastAPI()
    app.include_router(
        create_host_file_state_router(registry, host_store, auth_provider=_HeaderAuth()),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": {"code": exc.code}})

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"x-test-user": _OWNER},
        ) as http:
            yield http, host_store, sent, answer
    finally:
        conn.outbound_queue.put_nowait(None)
        await asyncio.wait_for(task, timeout=2)


async def test_states_for_present_removed_and_gone(client: Any, tmp_path: Path) -> None:
    http, _store, sent, _answer = client
    root = tmp_path / "work"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "kept.md").write_text("kept\n")
    (root / "plan.md").write_text("# plan\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "add files")
    _git(root, "rm", "-q", "plan.md")
    _git(root, "commit", "-q", "-m", "clean up")
    url = f"/v1/hosts/{_HOST}/file-state"

    present = await http.get(url, params={"path": str(root / "kept.md")})
    removed = await http.get(url, params={"path": str(root / "plan.md"), "content": "true"})
    gone = await http.get(url, params={"path": str(root / "never.md")})

    assert present.status_code == 200
    assert present.json() == {
        "object": "host.file_state",
        "state": "present",
        "path": str(root / "kept.md"),
        "type": "file",
        "bytes": 5,
    }
    body = removed.json()
    assert (body["state"], body["content"]) == ("removed", "# plan\n")
    assert body["removed_by"]["subject"] == "clean up"
    assert gone.json()["state"] == "gone"
    # One host round trip per request, addressed by path rather than a workspace.
    assert [(frame.op, frame.workspace, frame.params["path"]) for frame in sent] == [
        ("file_state", "~", str(root / "kept.md")),
        ("file_state", "~", str(root / "plan.md")),
        ("file_state", "~", str(root / "never.md")),
    ]


async def test_refuses_other_users_unknown_hosts_and_bad_paths(client: Any) -> None:
    http, _store, sent, _answer = client
    url = f"/v1/hosts/{_HOST}/file-state"

    stranger = await http.get(
        url, params={"path": "/opt/a"}, headers={"x-test-user": "x@example.com"}
    )
    unknown = await http.get(f"/v1/hosts/{_MISSING}/file-state", params={"path": "/opt/a"})
    relative = await http.get(url, params={"path": "notes/a.md"})
    empty = await http.get(url, params={"path": ""})

    assert stranger.status_code == 403
    assert unknown.status_code == 404
    assert relative.status_code == 400
    assert empty.status_code == 422
    assert len(sent) == 1


async def test_checks_only_relative_worktree_markers_in_one_host_read(
    client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http, _store, sent, _answer = client
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "node_modules").mkdir()
    url = f"/v1/hosts/{_HOST}/worktree-markers"
    params = {
        "worktree": str(worktree),
        "marker": [".venv/pyvenv.cfg", "node_modules", "../other"],
    }
    monkeypatch.setattr(
        HostProcess, "_workspace_reader", lambda *_: pytest.fail("opened the Git-aware reader")
    )
    stranger = await http.get(url, params=params, headers={"x-test-user": "other@example.com"})
    assert stranger.status_code == 403
    checked = await http.get(url, params=params)
    assert checked.status_code == 200
    assert checked.json() == {"missing": [".venv/pyvenv.cfg"], "unconfirmed": True}
    assert len(sent) == 1
    assert sent[0].op == "worktree_markers"

    (worktree / ".venv").mkdir()
    (worktree / ".venv" / "pyvenv.cfg").write_text("test marker")
    assert (await http.get(url, params=params)).json() == {"missing": [], "unconfirmed": True}
    assert len(sent) == 2


async def test_worktree_marker_does_not_follow_a_link_outside_the_root(
    client: Any, tmp_path: Path
) -> None:
    http, _store, _sent, _answer = client
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (worktree / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable on this host")
    response = await http.get(
        f"/v1/hosts/{_HOST}/worktree-markers",
        params={"worktree": str(worktree), "marker": "link/missing"},
    )
    assert response.status_code == 200
    assert response.json() == {"missing": [], "unconfirmed": True}


async def test_offline_and_older_hosts_say_so(client: Any, db_uri: str) -> None:
    http, store, _sent, answer = client
    store.upsert_on_connect(_ASLEEP, "laptop", _OWNER)
    store.set_offline(_ASLEEP)

    def older_host(frame: HostFsRequestFrame) -> HostFsResultFrame:
        return HostFsResultFrame(
            request_id=frame.request_id,
            status="error",
            error_status=400,
            error_code="invalid_request",
            error=f"unknown fs op: {frame.op!r}",
        )

    offline = await http.get(f"/v1/hosts/{_ASLEEP}/file-state", params={"path": "/opt/a"})
    answer["host"] = older_host
    older = await http.get(f"/v1/hosts/{_HOST}/file-state", params={"path": "/opt/a"})
    older_markers = await http.get(
        f"/v1/hosts/{_HOST}/worktree-markers",
        params={"worktree": "/opt/work", "marker": "node_modules"},
    )

    assert offline.status_code == 409
    assert older.status_code == 409
    assert older.json()["detail"].startswith("host_update_required")
    assert older_markers.status_code == 409
