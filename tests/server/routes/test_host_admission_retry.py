"""Session writes tolerate short admission contention without hiding other conflicts."""

import asyncio
from threading import Event, get_ident
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import user_preferences_store
from omnigent.server.auth import LEVEL_READ
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import ARCHIVE_DELETE_WORKTREE_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("run_in_thread", [False, True])
async def test_admission_retry_preserves_arguments_and_result(run_in_thread: bool) -> None:
    result = object()
    write = Mock(
        side_effect=[
            OmnigentError("Host admission lease is busy", code=ErrorCode.CONFLICT),
            result,
        ]
    )
    assert (
        await orchestration._retry_host_admission_lease(
            write, "session", archived=True, interval_s=0, run_in_thread=run_in_thread
        )
        is result
    )
    assert write.call_count == 2
    write.assert_called_with("session", archived=True)


@pytest.mark.parametrize("run_in_thread", [False, True])
async def test_admission_retry_preserves_callers_execution_boundary(run_in_thread: bool) -> None:
    thread_id = await orchestration._retry_host_admission_lease(
        get_ident, run_in_thread=run_in_thread
    )
    assert (thread_id == get_ident()) is (not run_in_thread)


@pytest.mark.parametrize(
    ("code", "message", "timeout_s", "attempts"),
    [
        (ErrorCode.CONFLICT, "Host admission lease is busy", 0, 1),
        (ErrorCode.CONFLICT, "Host admission lease is busy", 2, 2),
        (ErrorCode.CONFLICT, "Worktree was removed during admission", 5, 1),
        (ErrorCode.FORBIDDEN, "Host admission lease is busy", 5, 1),
    ],
)
async def test_admission_retry_surfaces_terminal_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: ErrorCode,
    message: str,
    timeout_s: float,
    attempts: int,
) -> None:
    clock = iter([0.0, 1.0, 2.0])
    # Patch the module reference, leaving asyncio's own clock untouched.
    monkeypatch.setattr(orchestration, "time", Mock(monotonic=lambda: next(clock)))
    error = OmnigentError(message, code=code)
    write = Mock(side_effect=error)
    with pytest.raises(OmnigentError) as caught:
        await orchestration._retry_host_admission_lease(write, timeout_s=timeout_s, interval_s=0)
    assert caught.value is error
    assert write.call_count == attempts


@pytest.mark.parametrize(
    "operation", ["archive", "unarchive", "policy_changed", "access_changed", "close"]
)
async def test_archive_patch_contends_with_another_archive_on_same_host(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    owner = "owner@example.test"
    auth_client.headers["X-Forwarded-Email"] = owner
    holder = await create_test_session(auth_client, name="admission-holder")
    target = await create_test_session(auth_client, name="admission-target")
    host_id = "a" * 32
    HostStore(db_uri).upsert_on_connect(host_id, "Test Host", owner)
    store = auth_app.state.conversation_store
    store.set_host_id(holder["id"], host_id, workspace="/opt/work/holder")
    store.set_host_id(target["id"], host_id, workspace="/opt/work/target")
    holder_path = f"/v1/sessions/{holder['id']}"
    target_path = f"/v1/sessions/{target['id']}"
    payload: dict[str, Any]
    if operation == "unarchive":
        response = await auth_client.patch(target_path, json={"archived": True})
        assert response.status_code == 200, response.text
        payload = {"archived": False}
    else:
        payload = {"archived": True}
        if operation == "close":
            payload.update(title="Closed session", labels={CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})

    held, release, contended = Event(), Event(), Event()
    acquire = HostStore.acquire_worktree_admission

    def archive_preference(*_args: Any) -> dict[str, Any]:
        mode = "never" if operation == "policy_changed" and contended.is_set() else "green_only"
        return {"mode": mode, "rebuildable_paths": []}

    def overlap(hosts: HostStore, lease_host_id: str, **kwargs: Any) -> str | None:
        if lease_host_id != host_id:
            return acquire(hosts, lease_host_id, **kwargs)
        try:
            token = acquire(hosts, lease_host_id, **kwargs)
        except OmnigentError as exc:
            assert exc.code == ErrorCode.CONFLICT and "Host admission lease is busy" in exc.message
            if operation == "access_changed":
                SqlAlchemyPermissionStore(db_uri).grant(owner, target["id"], LEVEL_READ)
            contended.set()
            release.set()
            raise
        if not held.is_set():
            assert token is not None
            held.set()
            if not release.wait(10):
                hosts.release_cli_retention(host_id, token)
                pytest.fail("concurrent session PATCH did not reach the host lease")
        return token

    monkeypatch.setattr(
        user_preferences_store, "read_worktree_archive_preference_for_cleanup", archive_preference
    )
    monkeypatch.setattr(HostStore, "acquire_worktree_admission", overlap)
    first = asyncio.create_task(
        auth_client.patch(holder_path, json={"archived": True, "keep_worktree": True})
    )
    try:
        assert await asyncio.to_thread(held.wait, 10)
        second = await auth_client.patch(target_path, json=payload)
    finally:
        release.set()
        holder_response = await first
    assert holder_response.status_code == 200, holder_response.text
    assert contended.is_set()
    saved = store.get_conversation(target["id"])
    if operation == "access_changed":
        assert second.status_code == 403, second.text
        assert not saved.archived
        return
    if operation == "close":
        assert second.status_code == 409, second.text
        assert "Host admission lease is busy" in second.json()["error"]["message"]
        assert not saved.archived and CLOSED_LABEL_KEY not in saved.labels
        return
    assert second.status_code == 200, second.text
    assert second.json()["archived"] is payload["archived"]
    if operation == "policy_changed":
        assert ARCHIVE_DELETE_WORKTREE_LABEL_KEY not in saved.labels


@pytest.mark.parametrize("archived", [True, False])
async def test_archive_route_surfaces_persistent_contention(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    archived: bool,
) -> None:
    session = await create_test_session(client, name="admission-archive")
    if not archived:
        response = await client.patch(f"/v1/sessions/{session['id']}", json={"archived": True})
        assert response.status_code == 200, response.text
    original = SqlAlchemyConversationStore.update_conversation_with_changes
    attempts = 0

    def update(store, conversation_id, **kwargs):
        nonlocal attempts
        if conversation_id == session["id"] and kwargs.get("archived") is archived:
            attempts += 1
            raise OmnigentError("Host admission lease is busy", code=ErrorCode.CONFLICT)
        return original(store, conversation_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "update_conversation_with_changes", update)
    clock = iter([0.0, 0.25, 5.0])
    monkeypatch.setattr(orchestration, "time", Mock(monotonic=lambda: next(clock)))
    response = await client.patch(f"/v1/sessions/{session['id']}", json={"archived": archived})
    assert response.status_code == 409, response.text
    assert "Host admission lease is busy" in response.text
    assert attempts == 2
