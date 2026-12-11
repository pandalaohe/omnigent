"""Durable CLI release intent expansion, leasing, and retry tests."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event
from sqlalchemy import update as sql_update
from sqlalchemy.exc import OperationalError

from omnigent.cli_retention import CliRetentionPolicy
from omnigent.db.db_models import SqlConversation, current_workspace_id
from omnigent.errors import OmnigentError
from omnigent.server.archive_close import ArchiveCloseCoordinator
from omnigent.server.cli_release_store import CliReleaseIntentStore
from omnigent.server.cli_retention import (
    CliRetentionCoordinator,
    CliRetentionHostLeaseBusy,
    CliRetentionHostLeaseLost,
)
from omnigent.stores.conversation_store import (
    ARCHIVE_DELETE_WORKTREE_LABEL_KEY,
    ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY,
    ConversationArchiveClosingError,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore


@pytest.fixture(autouse=True)
def _no_archive_undo_grace() -> Iterator[None]:
    """Expand archive roots at once; the Undo grace has its own tests."""
    from omnigent.server.routes import sessions as _sessions_facade

    with (
        patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0),
        patch.object(_sessions_facade, "_ARCHIVE_IDLE_SETTLE_S", 0.0),
        patch.object(_sessions_facade, "_ARCHIVE_IDLE_POLL_S", 0.01),
    ):
        yield


class _Registry:
    def get(self, _host_id: str):
        return None


class _LiveRegistry:
    def __init__(self, host_id: str) -> None:
        self._host_id = host_id
        self.connection = object()

    def get(self, host_id: str):
        return self.connection if host_id == self._host_id else None


class _Response:
    def __init__(self, payload: dict[str, object] | None = None) -> None:
        self.status_code = 200
        self.text = ""
        self._payload = payload or {"status": "released"}

    def json(self):
        return self._payload


class _RunnerClient:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, object]]] = []

    async def post(self, url: str, *, json: dict[str, object], timeout: float):
        del timeout
        self.posts.append((url, json))
        return _Response()


class _RunnerRouter:
    def __init__(self, client: _RunnerClient, *, online: bool) -> None:
        self.client = client
        self.online = online

    def runner_is_online(self, _runner_id: str) -> bool:
        return self.online

    def client_for_session_resources(self, _session_id: str, *, conversation=None):
        if not self.online:
            raise RuntimeError("runner offline")
        return SimpleNamespace(runner_id=conversation.runner_id, client=self.client)

    # Archive teardown routes control traffic (stop/release) through the
    # control lookup; the fake serves both from the same client.
    def client_for_session_control(self, _session_id: str, *, conversation=None):
        return self.client_for_session_resources(_session_id, conversation=conversation)


class _GatedRunnerClient(_RunnerClient):
    """Runner client whose one gated session release parks until released."""

    def __init__(self, gate_url: str) -> None:
        super().__init__()
        self._gate_url = gate_url
        self.entered = asyncio.Event()
        self.released = asyncio.Event()

    async def post(self, url: str, *, json: dict[str, object], timeout: float):
        if url == self._gate_url:
            self.entered.set()
            await self.released.wait()
        return await super().post(url, json=json, timeout=timeout)


class _UnconnectedRunnerRouter:
    """Router with no reachable runner: lookups fail like a gone runner."""

    def runner_is_online(self, _runner_id: str) -> bool:
        return False

    def client_for_session_resources(self, _session_id: str, *, conversation=None):
        raise LookupError("no runner connected")

    def client_for_session_control(self, _session_id: str, *, conversation=None):
        raise LookupError("no runner connected")


def test_archive_transition_and_close_request_are_atomic(
    db_uri: str,
) -> None:
    conversation_store = SqlAlchemyConversationStore(db_uri)
    conversation = conversation_store.create_conversation()

    archived = conversation_store.update_conversation(
        conversation.id,
        archived=True,
        close_cli_on_archive=True,
    )
    assert archived is not None
    assert archived.archived is True
    assert archived.archive_revision == 1
    assert archived.archive_close_requested_revision == 1
    assert [row.id for row in conversation_store.list_pending_archive_closes()] == [
        conversation.id
    ]

    unarchived = conversation_store.update_conversation(conversation.id, archived=False)
    assert unarchived is not None
    assert unarchived.archive_revision == 2
    assert unarchived.archive_close_requested_revision is None
    assert conversation_store.list_pending_archive_closes() == []


def test_archived_root_atomically_rejects_new_child(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)

    with pytest.raises(ConversationArchiveClosingError):
        conversations.create_conversation(parent_conversation_id=root.id)


def test_completed_archive_still_rejects_new_child(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    assert (
        conversations.claim_archive_close(
            root.id,
            archived.archive_revision,
            "worker",
            claimed_at=100,
            stale_before=0,
        )
        == "claimed"
    )
    assert conversations.complete_archive_close(
        root.id,
        archived.archive_revision,
        "worker",
    )

    with pytest.raises(ConversationArchiveClosingError):
        conversations.create_conversation(parent_conversation_id=root.id)


def test_archived_intermediate_session_rejects_new_descendant(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    conversations.update_conversation(
        child.id,
        archived=True,
        close_cli_on_archive=True,
    )

    with pytest.raises(ConversationArchiveClosingError):
        conversations.create_conversation(parent_conversation_id=child.id)


@pytest.mark.databricks
def test_postgres_child_create_waits_for_archived_ancestor_lock(db_uri: str) -> None:
    """A child INSERT waits for an ancestor archive commit, then rejects it."""
    archive_store = SqlAlchemyConversationStore(db_uri)
    if archive_store._conv_engine.dialect.name != "postgresql":
        pytest.skip("row-lock ordering requires PostgreSQL")

    create_store = SqlAlchemyConversationStore(db_uri)
    root = archive_store.create_conversation()
    middle = archive_store.create_conversation(parent_conversation_id=root.id)
    archive_locked = threading.Event()
    allow_archive_commit = threading.Event()
    root_lock_attempted = threading.Event()
    attempts_lock = threading.Lock()
    for_update_attempts = 0

    def _observe_for_update(
        _conn, _cursor, statement, _parameters, _context, _executemany
    ) -> None:
        nonlocal for_update_attempts
        if "FOR UPDATE" not in statement.upper():
            return
        with attempts_lock:
            for_update_attempts += 1
            # Ancestor locks are acquired from the root down.
            if for_update_attempts >= 1:
                root_lock_attempted.set()

    def _hold_archived_root_until_released() -> None:
        with archive_store._conv_session_immediate("test_postgres_archive_lock") as session:
            row = session.get(
                SqlConversation,
                (current_workspace_id(), root.id),
            )
            assert row is not None
            row.archived = True
            row.archive_revision += 1
            row.archive_close_requested_revision = row.archive_revision
            session.flush()
            archive_locked.set()
            assert allow_archive_commit.wait(5), "archive commit was never released"

    event.listen(create_store._conv_engine, "before_cursor_execute", _observe_for_update)
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        archive_future = pool.submit(_hold_archived_root_until_released)
        assert archive_locked.wait(5), "archive transaction did not acquire its row lock"

        create_future = pool.submit(
            create_store.create_conversation,
            parent_conversation_id=middle.id,
        )
        assert root_lock_attempted.wait(5), "child create never reached the root row lock"
        assert not create_future.done(), "child create bypassed the uncommitted archive lock"

        allow_archive_commit.set()
        archive_future.result(timeout=5)
        with pytest.raises(ConversationArchiveClosingError):
            create_future.result(timeout=5)
    finally:
        allow_archive_commit.set()
        pool.shutdown(wait=True, cancel_futures=True)
        event.remove(
            create_store._conv_engine,
            "before_cursor_execute",
            _observe_for_update,
        )


@pytest.mark.parametrize("operation", ["create", "archive"])
def test_parent_move_during_lock_rejects_stale_create_and_archive(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    old_root = store.create_conversation()
    new_root = store.create_conversation()
    child = store.create_conversation(parent_conversation_id=old_root.id)
    original_lock = store._lock_conversation
    moved = False

    def lock(session, conversation_id):
        nonlocal moved
        if not moved:
            moved = True
            # Inject the result of a succession between ancestry read and lock.
            session.execute(
                sql_update(SqlConversation)
                .where(SqlConversation.id == child.id)
                .values(parent_conversation_id=new_root.id, root_conversation_id=new_root.id)
            )
        original_lock(session, conversation_id)

    monkeypatch.setattr(store, "_lock_conversation", lock)
    monkeypatch.setattr(store, "_supports_for_update", True)
    error = ConversationArchiveClosingError if operation == "create" else OmnigentError
    with pytest.raises(error, match="ancestry changed"):
        if operation == "create":
            store.create_conversation(parent_conversation_id=child.id)
        else:
            store.update_conversation(child.id, archived=True, close_cli_on_archive=True)
    assert moved
    assert not store.get_conversation(child.id).archived


def test_archive_without_close_allows_inflight_child_creation(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.update_conversation(
        root.id,
        archived=True,
        close_cli_on_archive=False,
    )

    child = conversations.create_conversation(parent_conversation_id=root.id)

    assert child.parent_conversation_id == root.id


def test_unarchive_keeps_inflight_close_lease_until_worker_releases(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    assert (
        conversations.claim_archive_close(
            root.id,
            archived.archive_revision,
            "worker",
            claimed_at=100,
            stale_before=0,
        )
        == "claimed"
    )

    unarchived = conversations.update_conversation(root.id, archived=False)
    assert unarchived is not None
    assert unarchived.archive_close_claimed is True
    assert conversations.release_archive_close_claim(root.id, archived.archive_revision, "worker")
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_claimed is False


def test_target_intent_claim_is_single_owner_and_stale_reclaimable(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    target = conversations.create_conversation()
    store_a = CliReleaseIntentStore(db_uri)
    store_b = CliReleaseIntentStore(db_uri)
    intent = store_a.ensure_archive_targets(target.id, 1, [target])[0]

    assert store_a.claim(intent.id, "owner-a", claimed_at=100, stale_before=0)
    assert not store_b.claim(intent.id, "owner-b", claimed_at=101, stale_before=99)
    assert store_b.claim(intent.id, "owner-b", claimed_at=1000, stale_before=500)
    assert not store_a.complete(intent.id, "owner-a")
    assert store_b.complete(intent.id, "owner-b")


def test_archive_root_claim_renewal_prevents_stale_takeover(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    assert (
        conversations.claim_archive_close(
            root.id,
            archived.archive_revision,
            "owner-a",
            claimed_at=100,
            stale_before=0,
        )
        == "claimed"
    )

    assert conversations.renew_archive_close_claim(
        root.id,
        "owner-a",
        claimed_at=900,
    )
    assert (
        conversations.claim_archive_close(
            root.id,
            archived.archive_revision,
            "owner-b",
            claimed_at=1000,
            stale_before=500,
        )
        == "busy"
    )


def test_only_last_archive_target_on_shared_runner_is_ready_to_stop_it(
    db_uri: str,
) -> None:
    host_id = "a1b2c3d4e5f61234567890abcdef0123"
    runner_id = "b1b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    conversations.set_host_id(root.id, host_id, workspace="C:\\root")
    conversations.set_runner_id(root.id, runner_id)
    conversations.set_host_id(child.id, host_id, workspace="C:\\child")
    conversations.set_runner_id(child.id, runner_id)
    bound_root = conversations.get_conversation(root.id)
    bound_child = conversations.get_conversation(child.id)
    assert bound_root is not None and bound_child is not None
    intents = CliReleaseIntentStore(db_uri)
    first, second = intents.ensure_archive_targets(root.id, 1, [bound_root, bound_child])
    assert not intents.archive_binding_ready_to_stop(
        root_session_id=root.id,
        revision=1,
        current_intent_id=first.id,
        host_id=host_id,
        runner_id=runner_id,
    )
    assert intents.claim(first.id, "first", claimed_at=100, stale_before=0)
    assert intents.complete(first.id, "first")
    assert intents.archive_binding_ready_to_stop(
        root_session_id=root.id,
        revision=1,
        current_intent_id=second.id,
        host_id=host_id,
        runner_id=runner_id,
    )


@pytest.mark.asyncio
async def test_shared_runner_stops_only_after_every_target_cli_released(
    db_uri: str,
) -> None:
    host_id = "c1b2c3d4e5f61234567890abcdef0123"
    runner_id = "d1b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    for conversation, workspace in ((root, "C:\\root"), (child, "C:\\child")):
        conversations.set_host_id(conversation.id, host_id, workspace=workspace)
        conversations.set_runner_id(conversation.id, runner_id)
    bound_root = conversations.get_conversation(root.id)
    bound_child = conversations.get_conversation(child.id)
    assert bound_root is not None and bound_child is not None
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None

    intents = CliReleaseIntentStore(db_uri)
    first, second = intents.ensure_archive_targets(
        root.id, archived.archive_revision, [bound_root, bound_child]
    )
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    stop_runner = AsyncMock(return_value="acked")

    from omnigent.server.routes import sessions as sessions_facade

    with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_runner):
        assert await coordinator._execute_intent(first) == "completed"
        stop_runner.assert_not_awaited()
        assert intents.claim(first.id, "first", claimed_at=100, stale_before=0)
        assert intents.complete(first.id, "first")

        assert await coordinator._execute_intent(second) == "completed"

    stop_runner.assert_awaited_once()
    assert [url for url, _payload in client.posts] == [
        f"/v1/sessions/{root.id}/cli-retention/release",
        f"/v1/sessions/{child.id}/cli-retention/release",
    ]


@pytest.mark.asyncio
async def test_child_archive_keeps_runner_shared_with_live_parent_and_sibling(
    db_uri: str,
) -> None:
    from omnigent.server.routes._sessions import common as _sessions_common

    host_id = "a3b2c3d4e5f61234567890abcdef0123"
    runner_id = "b3b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation()
    child_a = conversations.create_conversation(parent_conversation_id=parent.id)
    child_b = conversations.create_conversation(parent_conversation_id=parent.id)
    for conversation, name in (
        (parent, "parent"),
        (child_a, "child_a"),
        (child_b, "child_b"),
    ):
        conversations.set_host_id(
            conversation.id, host_id, workspace=f"/opt/work/omnigent/fork/{name}"
        )
        conversations.set_runner_id(conversation.id, runner_id)
    archived_child = conversations.update_conversation(
        child_a.id, archived=True, close_cli_on_archive=True
    )
    assert archived_child is not None
    intents = CliReleaseIntentStore(db_uri)
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_runner = AsyncMock(return_value="acked")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_runner):
            coordinator.trigger(child_a.id)
            await coordinator.wait_for_idle()

            stop_runner.assert_not_awaited()
            assert [url for url, _payload in client.posts] == [
                f"/v1/sessions/{child_a.id}/cli-retention/release",
            ]
            assert intents.archive_targets_complete(child_a.id, archived_child.archive_revision)
            live_parent = conversations.get_conversation(parent.id)
            live_sibling = conversations.get_conversation(child_b.id)
            assert live_parent is not None and live_sibling is not None
            assert live_parent.runner_id == runner_id and live_parent.archived is False
            assert live_sibling.runner_id == runner_id and live_sibling.archived is False

            archived_parent = conversations.update_conversation(
                parent.id, archived=True, close_cli_on_archive=True
            )
            assert archived_parent is not None
            coordinator.trigger(parent.id)
            await coordinator.wait_for_idle()
    finally:
        _sessions_common._intentional_stop_sessions.pop(parent.id, None)
        _sessions_common._intentional_stop_sessions.pop(child_a.id, None)
        _sessions_common._intentional_stop_sessions.pop(child_b.id, None)

    stop_runner.assert_awaited_once()


@pytest.mark.asyncio
async def test_hostless_child_archive_never_stops_parent_runner(
    db_uri: str,
) -> None:
    host_id = "c3b2c3d4e5f61234567890abcdef0123"
    runner_id = "d3b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    conversations.set_host_id(parent.id, host_id, workspace="/opt/work/omnigent/fork/parent")
    conversations.set_runner_id(parent.id, runner_id)
    conversations.set_runner_id(child.id, runner_id)
    archived_child = conversations.update_conversation(
        child.id, archived=True, close_cli_on_archive=True
    )
    assert archived_child is not None
    intents = CliReleaseIntentStore(db_uri)
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_runner = AsyncMock(return_value="acked")
    with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_runner):
        coordinator.trigger(child.id)
        await coordinator.wait_for_idle()

    stop_runner.assert_not_awaited()
    assert client.posts == [
        (
            f"/v1/sessions/{child.id}/cli-retention/release",
            {
                "reason": "archive",
                "archive_scope_id": child.id,
                "archive_revision": archived_child.archive_revision,
            },
        )
    ]
    assert intents.archive_targets_complete(child.id, archived_child.archive_revision)


@pytest.mark.asyncio
async def test_fallback_archive_stop_keeps_runner_shared_with_live_parent(
    db_uri: str,
) -> None:
    host_id = "e3b2c3d4e5f61234567890abcdef0123"
    runner_id = "f3b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    for conversation, name in ((parent, "parent"), (child, "child")):
        conversations.set_host_id(
            conversation.id, host_id, workspace=f"/opt/work/omnigent/fork/{name}"
        )
        conversations.set_runner_id(conversation.id, runner_id)
    conversations.update_conversation(child.id, archived=True, close_cli_on_archive=True)

    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import orchestration

    stop_host_runner = AsyncMock(return_value=True)
    best_effort = AsyncMock()
    with (
        patch.object(sessions_facade, "_stop_session_host_runner", stop_host_runner),
        patch.object(sessions_facade, "_best_effort_stop", best_effort),
    ):
        await orchestration._archive_stop(
            child.id,
            conversations,
            _RunnerRouter(_RunnerClient(), online=True),
            _Registry(),
        )

    stop_host_runner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_mode", ["delete_safe", "never", None, "one_time"])
async def test_coordinator_deletes_worktree_once_after_every_target_completes(
    db_uri: str,
    archive_mode: str | None,
) -> None:
    """Safe cleanup waits for the whole tree; only never retains the worktree."""
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import common as _sessions_common
    from omnigent.server.session_collab import collab_owner_for
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    host_id = "a4b2c3d4e5f61234567890abcdef0123"
    runner_id = "b4b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    conversations.set_host_id(
        root.id,
        host_id,
        workspace="/opt/work/omnigent/fork/root",
        git_branch="feature/root",
    )
    conversations.set_runner_id(root.id, runner_id)
    conversations.set_host_id(
        child.id, host_id, workspace="/opt/work/omnigent/fork/child", git_branch="feature/child"
    )
    conversations.set_runner_id(child.id, runner_id)
    archived = conversations.update_conversation(
        root.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
        worktree_archive_mode="yellow_too" if archive_mode == "one_time" else None,
    )
    assert archived is not None
    assert archived.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == str(archived.archive_revision)
    intents = CliReleaseIntentStore(db_uri)
    client = _GatedRunnerClient(f"/v1/sessions/{child.id}/cli-retention/release")
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    if archive_mode is not None:
        preferences.patch_namespace(
            collab_owner_for(archived, conversations, None),
            "worktree_archive",
            {"mode": "never" if archive_mode == "one_time" else archive_mode},
        )
    coordinator.set_archive_preferences(preferences, None)
    remove = AsyncMock(return_value=True)
    stop_runner = AsyncMock(return_value="acked")
    for conversation in (root, child):
        _sessions_common._session_status_cache[conversation.id] = "idle"
    try:
        with (
            patch.object(sessions_facade, "_remove_session_worktree_best_effort", remove),
            patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_runner),
        ):
            coordinator.trigger(root.id)
            await asyncio.wait_for(client.entered.wait(), timeout=5.0)
            # Another target on the shared runner is still mid-teardown.
            remove.assert_not_awaited()

            client.released.set()
            await coordinator.wait_for_idle()
            # A later scan of the completed root must not repeat the delete.
            coordinator.trigger(root.id)
            await coordinator.wait_for_idle()
    finally:
        for conversation in (root, child):
            _sessions_common._intentional_stop_sessions.pop(conversation.id, None)
            _sessions_common._session_status_cache.pop(conversation.id, None)

    if archive_mode not in ("never", None):
        assert remove.await_count == 2
        assert {call.kwargs["exclude_conversation_id"] for call in remove.await_args_list} == {
            root.id,
            child.id,
        }
        kwargs = remove.await_args_list[0].kwargs
        assert kwargs["worktree_path"] == "/opt/work/omnigent/fork/root"
        assert kwargs["branch"] == "feature/root"
        assert kwargs["delete_branch"] is False
        assert kwargs["exclude_conversation_id"] == root.id
        assert kwargs["safe_only"] is True
        assert kwargs["archive_mode"] == (
            "yellow_too" if archive_mode == "one_time" else "green_only"
        )
        assert kwargs["expected_archive_revision"] == archived.archive_revision
    else:
        remove.assert_not_awaited()
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision
    settled_child = conversations.get_conversation(child.id)
    assert settled_child.archived
    assert settled_child.archive_close_completed_revision == settled_child.archive_revision


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["database", "malformed"])
async def test_recorded_archive_tier_does_not_cleanup_without_valid_saved_paths(
    db_uri: str, failure: str
) -> None:
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore

    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation(
        host_id="a4b2c3d4e5f61234567890abcdef0123",
        workspace="/opt/work/sample-app/recovery",
        git_branch="feature/recovery",
    )
    archived = conversations.update_conversation(
        root.id,
        archived=True,
        close_cli_on_archive=True,
        delete_worktree=True,
        worktree_archive_mode="yellow_too",
    )
    assert archived is not None
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.patch_namespace(
        RESERVED_USER_LOCAL,
        "worktree_archive",
        {"mode": "yellow_too", "ask_before_archive": True, "rebuildable_paths": []},
    )
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=None,
        intent_store=CliReleaseIntentStore(db_uri),
    )
    coordinator.set_archive_preferences(preferences, None)
    broken = (
        OperationalError("read", {}, Exception("database unavailable"))
        if failure == "database"
        else {"settings": {"worktree_archive": {"mode": "yellow_too"}}}
    )
    removal = AsyncMock(return_value=True)
    read_patch = (
        patch.object(preferences, "get", side_effect=broken)
        if isinstance(broken, Exception)
        else patch.object(preferences, "get", return_value=broken)
    )
    with (
        read_patch,
        patch(
            "omnigent.server.routes._sessions.helpers.remove_archived_worktree_best_effort",
            removal,
        ),
    ):
        await coordinator._remove_archived_worktree(root.id, archived.archive_revision)
    removal.assert_not_awaited()


def test_host_pool_selection_lease_is_single_owner_without_touching_liveness(
    db_uri: str,
) -> None:
    host_id = "d1b2c3d4e5f61234567890abcdef0123"
    first = HostStore(db_uri)
    second = HostStore(db_uri)
    host = first.upsert_on_connect(host_id, "host", "local")

    assert first.claim_cli_retention(host_id, "owner-a", claimed_at=100, stale_before=0)
    assert not second.claim_cli_retention(host_id, "owner-b", claimed_at=101, stale_before=99)
    assert first.get_host(host_id).updated_at == host.updated_at  # type: ignore[union-attr]
    assert not second.release_cli_retention(host_id, "owner-b")
    assert first.release_cli_retention(host_id, "owner-a")
    assert second.claim_cli_retention(host_id, "owner-b", claimed_at=102, stale_before=0)


@pytest.mark.asyncio
async def test_coordinator_host_lease_serializes_across_server_replicas(
    db_uri: str,
) -> None:
    host_id = "e1b2c3d4e5f61234567890abcdef0123"
    first_store = HostStore(db_uri)
    second_store = HostStore(db_uri)
    first_store.upsert_on_connect(host_id, "host", "local")
    first = CliRetentionCoordinator(
        host_store=first_store,
        conversation_store=SimpleNamespace(),
        runner_router=SimpleNamespace(),
    )
    second = CliRetentionCoordinator(
        host_store=second_store,
        conversation_store=SimpleNamespace(),
        runner_router=SimpleNamespace(),
    )

    async with first.lease_for_host(host_id, wait_timeout_s=0):
        with pytest.raises(CliRetentionHostLeaseBusy):
            async with second.lease_for_host(host_id, wait_timeout_s=0):
                raise AssertionError("second replica unexpectedly acquired the Host lease")

    async with second.lease_for_host(host_id, wait_timeout_s=0):
        pass


@pytest.mark.asyncio
async def test_host_lease_heartbeat_cancels_owner_when_renewal_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import cli_retention as retention_module

    real_sleep = asyncio.sleep

    async def _yield_once(_seconds: float) -> None:
        await real_sleep(0)

    class _HostStore:
        released = False

        def claim_cli_retention(self, *_args, **_kwargs):
            return True

        def renew_cli_retention(self, *_args, **_kwargs):
            return False

        def release_cli_retention(self, *_args, **_kwargs):
            self.released = True
            return False

    hosts = _HostStore()
    coordinator = CliRetentionCoordinator(
        host_store=hosts,
        conversation_store=SimpleNamespace(),
        runner_router=SimpleNamespace(),
    )
    monkeypatch.setattr(retention_module.asyncio, "sleep", _yield_once)

    async def _own_lease() -> None:
        async with coordinator.lease_for_host("host-a", wait_timeout_s=0):
            await asyncio.Event().wait()

    owner = asyncio.create_task(_own_lease())
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert hosts.released is True


@pytest.mark.asyncio
async def test_lost_host_lease_blocks_idle_release_command() -> None:
    class _HostStore:
        def get_host(self, host_id):
            assert host_id == "host-a"
            return SimpleNamespace(
                cli_retention_policy=CliRetentionPolicy(),
                cli_retention_revision=4,
            )

    class _Lease:
        async def ensure_owned(self):
            raise CliRetentionHostLeaseLost("host-a")

    class _NeverRouter:
        def client_for_session_resources(self, *_args, **_kwargs):
            raise AssertionError("lost lease must not issue a Runner release")

    coordinator = ArchiveCloseCoordinator(
        conversation_store=SimpleNamespace(),
        host_store=_HostStore(),
        host_registry=_Registry(),
        runner_router=_NeverRouter(),
        intent_store=SimpleNamespace(),  # type: ignore[arg-type]
    )
    intent = SimpleNamespace(
        host_id="host-a",
        policy_revision=4,
        target_session_id="session-a",
        idle_threshold_seconds=60,
        activity_token="activity",
        runtime_generation="boot:1",
    )

    with pytest.raises(CliRetentionHostLeaseLost):
        await coordinator._execute_idle_intent_locked(
            intent,
            SimpleNamespace(id="session-a", runner_id="runner-a"),
            lease=_Lease(),
        )


@pytest.mark.asyncio
async def test_lost_intent_lease_blocks_archive_release_command() -> None:
    root = SimpleNamespace(
        id="root",
        archived=True,
        archive_revision=2,
        archive_close_requested_revision=2,
    )

    class _ConversationStore:
        def get_conversation(self, conversation_id):
            assert conversation_id == "root"
            return root

        def claim_archive_close(self, *_args, **_kwargs):
            return "claimed"

        def renew_archive_close_claim(self, *_args, **_kwargs):
            return True

        def release_archive_close_claim(self, *_args, **_kwargs):
            return True

    class _IntentStore:
        def claim(self, *_args, **_kwargs):
            return True

        def renew(self, *_args, **_kwargs):
            return False

        def retry(self, *_args, **_kwargs):
            return False

    class _NeverRouter:
        def client_for_session_resources(self, *_args, **_kwargs):
            raise AssertionError("lost intent lease must not issue an archive release")

    coordinator = ArchiveCloseCoordinator(
        conversation_store=_ConversationStore(),
        host_store=None,
        host_registry=_Registry(),
        runner_router=_NeverRouter(),
        intent_store=_IntentStore(),  # type: ignore[arg-type]
    )
    intent = SimpleNamespace(
        id="intent-a",
        reason="archive",
        root_session_id="root",
        target_session_id="root",
        host_id=None,
        runner_id="runner-a",
        archive_revision=2,
    )

    with pytest.raises(asyncio.CancelledError):
        await coordinator._process_intent((0, "intent-a"), intent)


@pytest.mark.asyncio
async def test_reconnect_reset_rechecks_policy_after_acquiring_host_lease(
    db_uri: str,
) -> None:
    host_id = "f1b2c3d4e5f61234567890abcdef0123"
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host", "local")
    hosts.replace_cli_retention_policy(
        host_id,
        CliRetentionPolicy(
            idle_threshold_minutes=30,
            max_idle_clis=5,
            close_on_archive=True,
        ),
        expected_revision=0,
    )

    class _NeverRouter:
        def client_for_session_resources(self, *_args, **_kwargs):
            raise AssertionError("stale reset must not reach a Runner")

    coordinator = CliRetentionCoordinator(
        host_store=hosts,
        conversation_store=SimpleNamespace(),
        runner_router=_NeverRouter(),
    )

    assert await coordinator.reset_host(host_id, policy_revision=0) is None


@pytest.mark.asyncio
async def test_archive_intent_survives_failed_worker_and_new_coordinator(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import archive_close as archive_module

    monkeypatch.setattr(archive_module, "_RETRY_DELAY_S", 0)
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation(runner_id="b1b2c3d4e5f61234567890abcdef0123")
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    client = _RunnerClient()

    first = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=False),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    first.trigger(root.id)
    await first.wait_for_idle()
    still_pending = conversations.get_conversation(root.id)
    assert still_pending is not None
    assert still_pending.archive_close_completed_revision is None

    recovered_router = _RunnerRouter(client, online=True)
    monkeypatch.setattr(
        recovered_router,
        "client_for_session_control",
        recovered_router.client_for_session_resources,
        raising=False,
    )
    second = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=recovered_router,
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    await second.trigger_pending()
    await second.wait_for_idle()

    completed = conversations.get_conversation(root.id)
    assert completed is not None
    assert completed.archive_close_completed_revision == completed.archive_revision == 1
    assert client.posts == [
        (
            f"/v1/sessions/{root.id}/cli-retention/release",
            {
                "reason": "archive",
                "archive_scope_id": root.id,
                "archive_revision": 1,
            },
        )
    ]


@pytest.mark.asyncio
async def test_parent_archive_uses_parent_scope_after_child_revision_advanced(
    db_uri: str,
) -> None:
    runner_id = "e2b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation(runner_id=runner_id)
    child = conversations.create_conversation(
        parent_conversation_id=root.id,
        runner_id=runner_id,
    )
    conversations.update_conversation(child.id, archived=True, close_cli_on_archive=True)
    advanced_child = conversations.update_conversation(child.id, archived=False)
    assert advanced_child is not None and advanced_child.archive_revision == 2
    archived_root = conversations.update_conversation(
        root.id, archived=True, close_cli_on_archive=True
    )
    assert archived_root is not None and archived_root.archive_revision == 1

    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=CliReleaseIntentStore(db_uri),
        scan_interval_seconds=3600,
    )
    coordinator.trigger(root.id)
    await coordinator.wait_for_idle()

    assert {url for url, _payload in client.posts} == {
        f"/v1/sessions/{root.id}/cli-retention/release",
        f"/v1/sessions/{child.id}/cli-retention/release",
    }
    assert all(
        payload
        == {
            "reason": "archive",
            "archive_scope_id": root.id,
            "archive_revision": 1,
        }
        for _url, payload in client.posts
    )


@pytest.mark.asyncio
async def test_periodic_release_scan_survives_transient_database_failure() -> None:
    coordinator = ArchiveCloseCoordinator(
        conversation_store=SimpleNamespace(),
        host_store=None,
        host_registry=_Registry(),
        runner_router=SimpleNamespace(),
        intent_store=SimpleNamespace(),  # type: ignore[arg-type]
        scan_interval_seconds=0.01,
    )
    calls = 0
    recovered = asyncio.Event()

    def _scan() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary database outage")
        recovered.set()

    coordinator._trigger_all_workspaces = _scan  # type: ignore[method-assign]
    task = asyncio.create_task(coordinator._scan_loop())
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_idle_pool_reserves_and_executes_only_oldest_excess_intent(
    db_uri: str,
) -> None:
    host_id = "a1b2c3d4e5f61234567890abcdef0123"
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host", "local")
    hosts.replace_cli_retention_policy(
        host_id,
        CliRetentionPolicy(
            idle_threshold_minutes=1,
            max_idle_clis=1,
            close_on_archive=True,
        ),
        expected_revision=0,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    old = conversations.create_conversation(
        host_id=host_id,
        runner_id="b1b2c3d4e5f61234567890abcdef0123",
        workspace="C:\\workspace-old",
    )
    new = conversations.create_conversation(
        host_id=host_id,
        runner_id="c1b2c3d4e5f61234567890abcdef0123",
        workspace="C:\\workspace-new",
    )
    posts: list[str] = []

    class _Client:
        def __init__(self, session_id: str) -> None:
            self.session_id = session_id

        async def get(self, _url: str, *, params, timeout: float):
            del timeout
            idle = 300.0 if self.session_id == old.id else 120.0
            return _Response(
                {
                    "session_id": self.session_id,
                    "present": True,
                    "supported": True,
                    "busy": False,
                    "eligible": True,
                    "family": "claude",
                    "idle_seconds": idle,
                    "activity_token": f"activity:{self.session_id}",
                    "runtime_generation": f"boot:{self.session_id}",
                    "host_id": params["host_id"],
                    "policy_revision": params["policy_revision"],
                }
            )

        async def post(self, url: str, *, json, timeout: float):
            del json, timeout
            posts.append(url)
            return _Response()

    clients = {old.id: _Client(old.id), new.id: _Client(new.id)}

    class _Router:
        def runner_is_online(self, _runner_id: str) -> bool:
            return True

        def client_for_session_resources(self, session_id: str, *, conversation=None):
            return SimpleNamespace(
                runner_id=conversation.runner_id,
                client=clients[session_id],
            )

    class _HostRegistry:
        connection = object()

        def get(self, _host_id: str):
            return self.connection

    registry = _HostRegistry()
    intents = CliReleaseIntentStore(db_uri)
    releases = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=hosts,
        host_registry=registry,
        runner_router=_Router(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    pools = CliRetentionCoordinator(
        host_store=hosts,
        conversation_store=conversations,
        runner_router=_Router(),
        intent_store=intents,
        release_coordinator=releases,
        host_registry=registry,
        scan_interval_seconds=3600,
    )

    result = await pools.reconcile_host_once(host_id)
    await releases.wait_for_idle()

    assert result["scheduled"] == [old.id]
    assert posts == [f"/v1/sessions/{old.id}/cli-retention/release"]
    assert intents.list_due(now=2_147_483_647) == []


@pytest.mark.asyncio
async def test_conversation_delete_removes_release_intents_for_its_subtree(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    intents = CliReleaseIntentStore(db_uri)
    intents.ensure_archive_targets(root.id, 1, [root, child])

    assert len(intents.list_due(now=2_147_483_647)) == 2
    assert await conversations.delete_conversation(root.id)
    assert intents.list_due(now=2_147_483_647) == []


@pytest.mark.asyncio
async def test_archive_intent_completes_when_host_binding_is_none_and_runner_disconnected(
    db_uri: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation(runner_id="b1b2c3d4e5f61234567890abcdef0123")
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_UnconnectedRunnerRouter(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    coordinator.trigger(root.id)
    await coordinator.wait_for_idle()

    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision == 1
    assert intents.list_due(now=2_147_483_647) == []


@pytest.mark.asyncio
async def test_archive_intent_completes_when_host_reports_unknown_runner(
    db_uri: str,
) -> None:
    from omnigent.server.routes._sessions import common as _sessions_common

    host_id = "c2b2c3d4e5f61234567890abcdef0123"
    runner_id = "d2b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.set_host_id(root.id, host_id, workspace="C:\\root")
    conversations.set_runner_id(root.id, runner_id)
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_outcome = AsyncMock(return_value="unknown_runner")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_outcome):
            coordinator.trigger(root.id)
            await coordinator.wait_for_idle()
    finally:
        _sessions_common._intentional_stop_sessions.pop(root.id, None)

    stop_outcome.assert_awaited_once()
    assert root.id not in _sessions_common._intentional_stop_sessions
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision == 1
    assert intents.list_due(now=2_147_483_647) == []


@pytest.mark.asyncio
async def test_archive_execute_intent_completes_when_host_row_deleted(
    db_uri: str,
) -> None:
    host_id = "e2b2c3d4e5f61234567890abcdef0123"
    runner_id = "f2b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.set_host_id(root.id, host_id, workspace="C:\\root")
    conversations.set_runner_id(root.id, runner_id)
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    bound = conversations.get_conversation(root.id)
    assert bound is not None
    intents = CliReleaseIntentStore(db_uri)
    (intent,) = intents.ensure_archive_targets(root.id, archived.archive_revision, [bound])
    assert intent.host_id == host_id
    hosts = HostStore(db_uri)
    client = _RunnerClient()
    router = _RunnerRouter(client, online=True)
    coordinator_no_tunnel = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=hosts,
        host_registry=_Registry(),
        runner_router=router,
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    coordinator_live = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=hosts,
        host_registry=_LiveRegistry(host_id),
        runner_router=router,
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import common as _sessions_common

    stop_unavailable = AsyncMock(return_value="unavailable")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_unavailable):
            assert await coordinator_no_tunnel._execute_intent(intent) == "completed"
    finally:
        _sessions_common._intentional_stop_sessions.pop(intent.target_session_id, None)
    stop_unavailable.assert_awaited_once()
    assert len(client.posts) == 1

    # A live tunnel may still deliver the stop, so an ack timeout (or any
    # other non-unknown failure) must be retried, not completed.
    stop_unavailable_live = AsyncMock(return_value="unavailable")
    try:
        with patch.object(
            sessions_facade, "_stop_session_host_runner_outcome", stop_unavailable_live
        ):
            assert await coordinator_live._execute_intent(intent) == "runner_or_host_unavailable"
    finally:
        _sessions_common._intentional_stop_sessions.pop(intent.target_session_id, None)
    stop_unavailable_live.assert_awaited_once()
    assert len(client.posts) == 2

    # A live tunnel is still used when the host row is gone: an ack completes.
    stop_acked = AsyncMock(return_value="acked")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_acked):
            assert await coordinator_live._execute_intent(intent) == "completed"
    finally:
        _sessions_common._intentional_stop_sessions.pop(intent.target_session_id, None)
    stop_acked.assert_awaited_once()
    assert len(client.posts) == 3


@pytest.mark.asyncio
async def test_shared_gone_runner_completes_non_owner_without_host_stop(
    db_uri: str,
) -> None:
    from omnigent.server.routes._sessions import common as _sessions_common

    host_id = "a4b2c3d4e5f61234567890abcdef0123"
    runner_id = "b4b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=root.id)
    for conversation, workspace in ((root, "C:\\root"), (child, "C:\\child")):
        conversations.set_host_id(conversation.id, host_id, workspace=workspace)
        conversations.set_runner_id(conversation.id, runner_id)
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_UnconnectedRunnerRouter(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_outcome = AsyncMock(return_value="unknown_runner")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_outcome):
            coordinator.trigger(root.id)
            await coordinator.wait_for_idle()
    finally:
        _sessions_common._intentional_stop_sessions.pop(root.id, None)
        _sessions_common._intentional_stop_sessions.pop(child.id, None)

    stop_outcome.assert_awaited_once()
    assert intents.archive_targets_complete(root.id, archived.archive_revision)
    assert intents.list_due(now=2_147_483_647) == []
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision == 1


@pytest.mark.asyncio
async def test_child_archive_on_disconnected_shared_runner_waits_for_its_release(
    db_uri: str,
) -> None:
    host_id = "a5b2c3d4e5f61234567890abcdef0123"
    runner_id = "b5b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = conversations.create_conversation()
    child = conversations.create_conversation(parent_conversation_id=parent.id)
    for conversation, name in ((parent, "parent"), (child, "child")):
        conversations.set_host_id(
            conversation.id, host_id, workspace=f"/opt/work/omnigent/fork/{name}"
        )
        conversations.set_runner_id(conversation.id, runner_id)
    archived = conversations.update_conversation(
        child.id, archived=True, close_cli_on_archive=True
    )
    assert archived is not None
    bound_child = conversations.get_conversation(child.id)
    assert bound_child is not None
    intents = CliReleaseIntentStore(db_uri)
    (intent,) = intents.ensure_archive_targets(child.id, archived.archive_revision, [bound_child])
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_UnconnectedRunnerRouter(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_runner = AsyncMock(return_value="acked")
    with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_runner):
        assert await coordinator._execute_intent(intent) != "completed"

    stop_runner.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_intent_backs_off_while_host_offline(db_uri: str) -> None:
    from sqlalchemy import update as sa_update

    from omnigent.db.db_models import SqlCliReleaseIntent
    from omnigent.db.utils import get_or_create_conversation_engine

    host_id = "a2b2c3d4e5f61234567890abcdef0123"
    runner_id = "b2b2c3d4e5f61234567890abcdef0123"
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host", "local")
    hosts.set_offline(host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.set_host_id(root.id, host_id, workspace="C:\\root")
    conversations.set_runner_id(root.id, runner_id)
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=hosts,
        host_registry=_Registry(),
        runner_router=_UnconnectedRunnerRouter(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    coordinator.trigger(root.id)
    await coordinator.wait_for_idle()

    pending = intents.list_due(now=2_147_483_647)
    assert len(pending) == 1
    first = pending[0]
    assert first.status == "pending"
    assert first.last_error == "runner_or_host_unavailable"
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision is None

    engine = get_or_create_conversation_engine(db_uri)
    with engine.begin() as conn:
        conn.execute(
            sa_update(SqlCliReleaseIntent)
            .where(
                SqlCliReleaseIntent.workspace_id == current_workspace_id(),
                SqlCliReleaseIntent.id == first.id,
            )
            .values(created_at=first.created_at - 3600)
        )
    aged = intents.list_due(now=2_147_483_647)[0]
    await coordinator._process_intent((current_workspace_id(), aged.id), aged)
    await coordinator.wait_for_idle()

    later = intents.list_due(now=2_147_483_647)
    assert len(later) == 1
    assert later[0].status == "pending"
    assert later[0].next_attempt_at > first.next_attempt_at


@pytest.mark.asyncio
async def test_process_intent_advances_root_without_global_pending_sweep(
    db_uri: str,
) -> None:
    runner_id = "c3b2c3d4e5f61234567890abcdef0123"
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation(runner_id=runner_id)
    child = conversations.create_conversation(
        parent_conversation_id=root.id,
        runner_id=runner_id,
    )
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    bound_root = conversations.get_conversation(root.id)
    bound_child = conversations.get_conversation(child.id)
    assert bound_root is not None and bound_child is not None
    intents = CliReleaseIntentStore(db_uri)
    made = intents.ensure_archive_targets(
        root.id, archived.archive_revision, [bound_root, bound_child]
    )
    assert len(made) == 2
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    pending_sweeps = 0
    list_pending = conversations.list_pending_archive_closes

    def _counting_pending(**kwargs):
        nonlocal pending_sweeps
        pending_sweeps += 1
        return list_pending(**kwargs)

    conversations.list_pending_archive_closes = _counting_pending  # type: ignore[method-assign]
    scoped_triggers: list[str] = []
    trigger_next = coordinator._trigger_next_root_target

    def _counting_scoped(root_session_id: str) -> None:
        scoped_triggers.append(root_session_id)
        trigger_next(root_session_id)

    coordinator._trigger_next_root_target = _counting_scoped  # type: ignore[method-assign]
    try:
        await coordinator._process_intent((current_workspace_id(), made[0].id), made[0])
        await coordinator.wait_for_idle()
    finally:
        conversations.list_pending_archive_closes = list_pending  # type: ignore[method-assign]

    assert pending_sweeps == 0
    assert scoped_triggers == [root.id, root.id]
    assert intents.list_due(now=2_147_483_647) == []
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision == 1


@pytest.mark.asyncio
async def test_archive_intent_completes_when_runner_acks_stop(db_uri: str) -> None:
    from omnigent.server.routes._sessions import common as _sessions_common

    host_id = "d3b2c3d4e5f61234567890abcdef0123"
    runner_id = "e3b2c3d4e5f61234567890abcdef0123"
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "host", "local")
    hosts.set_offline(host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    root = conversations.create_conversation()
    conversations.set_host_id(root.id, host_id, workspace="C:\\root")
    conversations.set_runner_id(root.id, runner_id)
    archived = conversations.update_conversation(root.id, archived=True, close_cli_on_archive=True)
    assert archived is not None
    intents = CliReleaseIntentStore(db_uri)
    client = _RunnerClient()
    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=hosts,
        host_registry=_Registry(),
        runner_router=_RunnerRouter(client, online=True),
        intent_store=intents,
        scan_interval_seconds=3600,
    )

    from omnigent.server.routes import sessions as sessions_facade

    stop_outcome = AsyncMock(return_value="acked")
    try:
        with patch.object(sessions_facade, "_stop_session_host_runner_outcome", stop_outcome):
            coordinator.trigger(root.id)
            await coordinator.wait_for_idle()
    finally:
        _sessions_common._intentional_stop_sessions.pop(root.id, None)

    stop_outcome.assert_awaited_once()
    settled = conversations.get_conversation(root.id)
    assert settled is not None
    assert settled.archive_close_completed_revision == settled.archive_revision == 1
    assert client.posts == [
        (
            f"/v1/sessions/{root.id}/cli-retention/release",
            {
                "reason": "archive",
                "archive_scope_id": root.id,
                "archive_revision": 1,
            },
        )
    ]


@pytest.mark.asyncio
async def test_expand_archive_root_honours_the_idle_deferral_label(db_uri: str) -> None:
    """A matching deferral label makes expansion await the idle wait once."""
    conversations = SqlAlchemyConversationStore(db_uri)
    intents = CliReleaseIntentStore(db_uri)
    deferred = conversations.create_conversation()
    deferred_archived = conversations.update_conversation(
        deferred.id,
        archived=True,
        close_cli_on_archive=True,
        archive_stop_when_idle=True,
    )
    assert deferred_archived is not None
    assert deferred_archived.labels[ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY] == str(
        deferred_archived.archive_revision
    )
    plain = conversations.create_conversation()
    plain_archived = conversations.update_conversation(
        plain.id, archived=True, close_cli_on_archive=True
    )
    assert plain_archived is not None
    conversations.set_labels(plain.id, {ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY: "999"})

    from omnigent.server.routes import sessions as sessions_facade

    waited: list[tuple[str, int, object]] = []

    async def _recording_wait(session_id: str, revision: int, store: object) -> None:
        waited.append((session_id, revision, store))

    coordinator = ArchiveCloseCoordinator(
        conversation_store=conversations,
        host_store=None,
        host_registry=_Registry(),
        runner_router=_UnconnectedRunnerRouter(),
        intent_store=intents,
        scan_interval_seconds=3600,
    )
    with patch.object(sessions_facade, "_wait_for_archive_idle", _recording_wait):
        await coordinator._expand_archive_root((current_workspace_id(), deferred.id))
        await coordinator._expand_archive_root((current_workspace_id(), plain.id))

    # Only the root whose label names its own current revision waited, and the
    # wait is bound to that exact revision.
    assert waited == [(deferred.id, deferred_archived.archive_revision, conversations)]
    for root in (deferred, plain):
        settled = conversations.get_conversation(root.id)
        assert settled is not None
        assert settled.archive_close_completed_revision == settled.archive_revision


class _RowsStore:
    """Root-row store whose reads can be scripted to fail from a call number."""

    def __init__(self, row: object | None) -> None:
        self._row = row
        self.calls = 0
        self.fail_from: int | None = None
        self.failed = asyncio.Event()

    def get_conversation(self, _session_id: str) -> object | None:
        self.calls += 1
        if self.fail_from is not None and self.calls >= self.fail_from:
            self.failed.set()
            raise RuntimeError("transient row read failure")
        return self._row


def _deferred_row(revision: int) -> SimpleNamespace:
    """A row that is archived and whose label names ``revision``."""
    return SimpleNamespace(
        archived=True,
        archive_revision=revision,
        archived_at=time.time(),
        labels={ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY: str(revision)},
    )


@pytest.mark.asyncio
async def test_wait_for_archive_idle_root_read_failure_is_never_idle() -> None:
    """A failed root read counts as busy and restarts the settle window."""
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import orchestration as _orchestration_mod

    session_id = "conv_root_read_failure"
    store = _RowsStore(_deferred_row(1))
    store.fail_from = 2  # every poll after the first fails

    async def _no_descendants(_store: object, _root: str) -> list[str]:
        return []

    _orchestration_mod._session_status_cache[session_id] = "idle"
    try:
        with (
            patch.object(sessions_facade, "_ARCHIVE_IDLE_SETTLE_S", 0.15),
            patch.object(sessions_facade, "_ARCHIVE_IDLE_POLL_S", 0.02),
            patch.object(sessions_facade, "_ARCHIVE_IDLE_MAX_WAIT_S", 30.0),
            patch.object(
                _orchestration_mod,
                "_collect_descendant_conversation_ids",
                _no_descendants,
            ),
        ):
            task = asyncio.create_task(
                _orchestration_mod._wait_for_archive_idle(session_id, 1, store)
            )
            await asyncio.wait_for(store.failed.wait(), timeout=5.0)
            # Idle status is not evidence while the row cannot be read: the
            # wait must still be pending well past the settle window.
            await asyncio.sleep(0.3)
            assert not task.done()
            # ...and it keeps polling rather than parking on the failure.
            calls_before = store.calls
            await asyncio.sleep(0.05)
            assert store.calls > calls_before
            store.fail_from = None
            await asyncio.wait_for(task, timeout=5.0)
    finally:
        _orchestration_mod._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_wait_for_archive_idle_descendant_lookup_failure_keeps_tree_busy() -> None:
    """A failed descendant lookup keeps the tree busy until it succeeds."""
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import orchestration as _orchestration_mod

    session_id = "conv_root_lookup_failure"
    child_id = "conv_child"
    store = _RowsStore(_deferred_row(1))
    lookup_state = {"fail": True, "calls": 0}

    async def _flaky_descendants(_store: object, _root: str) -> list[str]:
        lookup_state["calls"] += 1
        if lookup_state["fail"]:
            raise RuntimeError("transient descendant lookup failure")
        return [child_id]

    _orchestration_mod._session_status_cache[session_id] = "idle"
    _orchestration_mod._session_status_cache[child_id] = "running"
    try:
        with (
            patch.object(sessions_facade, "_ARCHIVE_IDLE_SETTLE_S", 0.15),
            patch.object(sessions_facade, "_ARCHIVE_IDLE_POLL_S", 0.02),
            patch.object(sessions_facade, "_ARCHIVE_IDLE_MAX_WAIT_S", 30.0),
            patch.object(
                _orchestration_mod,
                "_collect_descendant_conversation_ids",
                _flaky_descendants,
            ),
        ):
            task = asyncio.create_task(
                _orchestration_mod._wait_for_archive_idle(session_id, 1, store)
            )
            # The idle root alone cannot release while the tree is unknown.
            await asyncio.sleep(0.3)
            assert not task.done()
            assert lookup_state["calls"] > 1  # retried every poll

            # A successful lookup finds a running child: still busy.
            lookup_state["fail"] = False
            await asyncio.sleep(0.3)
            assert not task.done()

            # Only the whole tree going idle releases it.
            _orchestration_mod._session_status_cache[child_id] = "idle"
            await asyncio.wait_for(task, timeout=5.0)
    finally:
        _orchestration_mod._session_status_cache.pop(session_id, None)
        _orchestration_mod._session_status_cache.pop(child_id, None)


@pytest.mark.asyncio
async def test_stop_after_grace_sustained_read_failure_never_stops() -> None:
    """The coordinator-less fallback never stops on an unreadable row."""
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import orchestration as _orchestration_mod

    session_id = "conv_unreadable"
    store = _RowsStore(None)
    store.fail_from = 1  # every read fails
    attempted: list[str] = []

    async def _recording_archive_stop(*_args: object, **_kwargs: object) -> bool:
        attempted.append(session_id)
        return True

    with (
        patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0),
        patch.object(_orchestration_mod, "_ARCHIVE_STOP_LOOKUP_ATTEMPTS", 2),
        patch.object(_orchestration_mod, "_ARCHIVE_STOP_LOOKUP_RETRY_S", 0.0),
        patch.object(_orchestration_mod, "_archive_stop", _recording_archive_stop),
    ):
        _orchestration_mod._spawn_archive_stop(session_id, store, None, None)
        task = _orchestration_mod._pending_archive_stops[session_id]
        await asyncio.wait_for(task, timeout=5.0)

    # The row read was retried, and a sustained failure skipped the stop.
    assert store.calls == 2
    assert attempted == []


@pytest.mark.asyncio
async def test_stop_after_grace_rewaits_a_mid_wait_rearchive() -> None:
    """A re-archive during a wait gets its own idle wait before the stop."""
    from omnigent.server.routes._sessions import orchestration as _orchestration_mod

    session_id = "conv_rearchive_mid_wait"
    row = _deferred_row(1)
    store = _RowsStore(row)
    events: list[tuple[str, int | None]] = []

    async def _rearchiving_wait(_session_id: str, revision: int, _store: object) -> None:
        events.append(("wait", revision))
        if revision == 1:
            # A cross-replica unarchive + re-archive: new revision, new label.
            row.archive_revision = 3
            row.labels[ARCHIVE_STOP_WHEN_IDLE_LABEL_KEY] = "3"

    async def _recording_archive_stop(*_args: object, **_kwargs: object) -> bool:
        events.append(("stop", None))
        return True

    with (
        patch.object(_orchestration_mod, "_wait_for_archive_idle", _rearchiving_wait),
        patch.object(_orchestration_mod, "_archive_stop", _recording_archive_stop),
    ):
        _orchestration_mod._spawn_archive_stop(session_id, store, None, None)
        task = _orchestration_mod._pending_archive_stops[session_id]
        await asyncio.wait_for(task, timeout=5.0)

    # Revision 3's idle wait ran before the single teardown.
    assert events == [("wait", 1), ("wait", 3), ("stop", None)]


@pytest.mark.asyncio
async def test_stop_after_grace_skips_when_unarchived_during_wait() -> None:
    """An unarchive during the wait is honoured by the re-read, never stopped."""
    from omnigent.server.routes._sessions import orchestration as _orchestration_mod

    session_id = "conv_unarchived_mid_wait"
    row = _deferred_row(1)
    store = _RowsStore(row)
    waited: list[int] = []
    stopped: list[str] = []

    async def _unarchiving_wait(_session_id: str, revision: int, _store: object) -> None:
        waited.append(revision)
        row.archived = False

    async def _recording_archive_stop(*_args: object, **_kwargs: object) -> bool:
        stopped.append(session_id)
        return True

    with (
        patch.object(_orchestration_mod, "_wait_for_archive_idle", _unarchiving_wait),
        patch.object(_orchestration_mod, "_archive_stop", _recording_archive_stop),
    ):
        _orchestration_mod._spawn_archive_stop(session_id, store, None, None)
        task = _orchestration_mod._pending_archive_stops[session_id]
        await asyncio.wait_for(task, timeout=5.0)

    assert waited == [1]
    assert stopped == []
