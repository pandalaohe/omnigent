"""Server succession endpoint and phase-engine tests.

The route moves a mother's live children in one store transaction and runs
the receipt through ``rekeyed → opened → released → cards_closed → archived
→ done`` inline. The runner is faked: the tests assert the runner calls
(succession body, archive lineage, release) and the server-side effects
(receipt phases, notice, wake, publishes, archive without teardown).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.child_checkin import FOLLOWUP_PREFIX, FollowUp, decode_followup, encode_followup
from omnigent.db.utils import generate_task_id
from omnigent.entities import MessageData, NewConversationItem, SessionPeerMessage
from omnigent.errors import OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.runner.session_init_protocol import parse_runner_session_init_envelope
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server import session_succession as succession_module
from omnigent.server.app import create_app
from omnigent.server.archive_close import ArchiveCloseCoordinator
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.auto_rotation import INJECTED_REVISION_LABEL_KEY
from omnigent.server.child_cap import CHILD_CAP_LABEL_KEY
from omnigent.server.permission_tiers import (
    PERMISSION_CAPABILITY_LABEL_KEY,
    PERMISSION_CAPABILITY_VALUE,
    PERMISSION_PROTOCOL_HEADER,
    PERMISSION_PROTOCOL_VERSION,
    PERMISSION_STATE_LABEL_KEY,
    ConfirmedPermissionState,
)
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.helpers import _publish_elicitation_request_to_ancestors
from omnigent.server.routes.sessions import routes_hooks
from omnigent.server.schemas import ElicitationRequestParams, ElicitationResult
from omnigent.server.standing_approval import StandingApprovalService
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import (
    ARCHIVE_DELETE_WORKTREE_LABEL_KEY,
    ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
    EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY,
    HANDOVER_ITEM_LABEL_KEY,
    ROTATE_REQUESTED_LABEL_KEY,
    ROTATION_SUCCESSOR_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
    SUCCEEDED_BY_LABEL_KEY,
    SUCCEEDS_LABEL_KEY,
    DetachedCard,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.peer_message_store.sqlalchemy_store import (
    SqlAlchemyPeerMessageStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("shared", "runner_bound"), [(True, True), (False, True), (False, False)])
async def test_succession_archive_preserves_rekeyed_runner_and_shared_tree(
    store: SqlAlchemyConversationStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    shared: bool,
    runner_bound: bool,
) -> None:
    host_id = "0123456789abcdef0123456789abcdef"
    HostStore(db_uri).upsert_on_connect(host_id, "test-host", RESERVED_USER_LOCAL)
    path = "/opt/work/sample-app/tree"
    old = store.create_conversation(
        title="old",
        host_id=host_id,
        runner_id=RUNNER_ID if runner_bound else None,
        workspace=path,
        git_branch="feature/work",
    )
    successor = store.create_conversation(
        title="successor",
        host_id=host_id,
        runner_id=RUNNER_ID,
        workspace=path if shared else "/opt/work/sample-app/other",
        git_branch="feature/work",
    )
    preferences = SqlAlchemyUserPreferencesStore(db_uri)
    preferences.patch_namespace(RESERVED_USER_LOCAL, "worktree_archive", {"mode": "delete_safe"})
    host = SimpleNamespace()
    registry = SimpleNamespace(get=lambda _host_id: host)
    coordinator = ArchiveCloseCoordinator(
        conversation_store=store,
        host_store=None,
        host_registry=registry,
        runner_router=None,
        intent_store=None,
    )
    coordinator.set_archive_preferences(preferences, None)
    receipt = SimpleNamespace(old_id=old.id, new_id=successor.id, id="receipt")
    monkeypatch.setattr(succession_module, "_advance", AsyncMock(return_value=receipt))
    list_host = AsyncMock(
        return_value=[
            {
                "path": path,
                "branch": "feature/work",
                "is_main": False,
            }
        ]
    )
    remove_host = AsyncMock()
    with (
        patch("omnigent.server.routes._host_worktree.list_worktrees_on_host", list_host),
        patch("omnigent.server.routes._host_worktree.remove_worktree_on_host", remove_host),
    ):
        await succession_module._phase_archive(
            receipt, conversation_store=store, archive_cleanup=coordinator
        )
    row = store.get_conversation(old.id)
    assert row is not None
    assert row.archived is True
    assert row.runner_id == (RUNNER_ID if runner_bound else None)
    assert row.archive_close_requested_revision is None
    assert row.labels[ARCHIVE_DELETE_WORKTREE_LABEL_KEY] == str(row.archive_revision)
    assert store.get_conversation(successor.id).archived is False
    if shared or runner_bound:
        list_host.assert_not_awaited()
        remove_host.assert_not_awaited()
    else:
        list_host.assert_awaited_once()
        remove_host.assert_awaited_once()
        assert remove_host.await_args.kwargs["safe_only"] is True
        assert row.labels[ARCHIVE_REMOVED_WORKTREE_LABEL_KEY] == str(row.archive_revision)


RUNNER_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f01"
RUNNER_ID_B = "b1b2c3d4e5f60718293a4b5c6d7e8f02"
QUESTION_ID = "elicit_q1"


class _HeartbeatStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"type": "session.heartbeat"}\n\n'
        await asyncio.Event().wait()


class _FakeRunnerClient:
    """Records runner POSTs and answers succession/release with canned bodies."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, dict[str, Any] | None]] = []
        self.succession_status = 200
        self.succession_failures = 0
        self.release_failures = 0
        self.dropped: list[dict[str, Any]] = []
        self.moved_timers: list[dict[str, Any]] = []

    @asynccontextmanager
    async def stream(
        self, method: str, url: str, *, timeout: httpx.Timeout
    ) -> AsyncIterator[httpx.Response]:
        del timeout
        response = httpx.Response(
            200,
            request=httpx.Request(method, f"http://runner.test{url}"),
            stream=_HeartbeatStream(),
        )
        try:
            yield response
        finally:
            await response.aclose()

    async def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        del timeout
        self.posts.append((url, json))
        if url.endswith("/succession"):
            if self.succession_failures > 0:
                self.succession_failures -= 1
                return httpx.Response(503, json={"error": "busy"})
            if self.succession_status == 409:
                return httpx.Response(409, json={"error": "target_not_ready"})
            if self.succession_status >= 400:
                return httpx.Response(self.succession_status, json={"error": "bad"})
            return httpx.Response(
                200,
                json={
                    "status": "rekeyed",
                    "dropped": list(self.dropped),
                    "moved_timers": list(self.moved_timers),
                },
            )
        if url.endswith("/succession/release"):
            if self.release_failures > 0:
                self.release_failures -= 1
                return httpx.Response(503, json={"error": "busy"})
            return httpx.Response(200, json={"status": "released", "delivered": 0})
        return httpx.Response(404, json={"error": "not_found"})


@pytest.fixture(autouse=True)
def _clean_pending_elicitations() -> Iterator[None]:
    """Store-only tests must not publish into a previous app's deleted database."""
    session_live_state.configure(None)
    pending_elicitations.reset_for_tests()
    try:
        yield
    finally:
        session_live_state.configure(None)
        pending_elicitations.reset_for_tests()


@pytest.fixture()
def store(
    db_uri: str, tmp_path: Path, request: pytest.FixtureRequest
) -> SqlAlchemyConversationStore:
    """A conversation store backed by per-test SQLite."""
    conversation_uri = (
        f"sqlite:///{tmp_path}/conversations.db" if getattr(request, "param", False) else None
    )
    return SqlAlchemyConversationStore(db_uri, conversation_uri)


class _FakeRunnerPool:
    """One fake runner client per bound runner id."""

    def __init__(self) -> None:
        self.by_runner: dict[str, _FakeRunnerClient] = {}

    def for_runner(self, runner_id: str) -> _FakeRunnerClient:
        """Return (and lazily create) the client for one runner."""
        return self.by_runner.setdefault(runner_id, _FakeRunnerClient())


@pytest.fixture()
def runners(monkeypatch: pytest.MonkeyPatch) -> _FakeRunnerPool:
    """Install a fake runner client resolved by the session's bound runner."""
    pool = _FakeRunnerPool()

    async def _get_runner_client(
        _session_id: str,
        _runner_router: Any,
        *,
        conversation: Any = None,
    ) -> _FakeRunnerClient:
        runner_id = conversation.runner_id if conversation is not None else RUNNER_ID
        return pool.for_runner(runner_id)

    monkeypatch.setattr(sessions_facade, "_get_runner_client", _get_runner_client)
    return pool


@pytest.fixture()
def runner(runners: _FakeRunnerPool) -> _FakeRunnerClient:
    """The fake client for the default test runner."""
    return runners.for_runner(RUNNER_ID)


@pytest.fixture()
def wake(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Capture the successor wake without driving the runner event path."""
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(succession_module, "_post_system_message", mock)
    return mock


@pytest.fixture()
def published(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Capture every SSE event published on a session stream."""
    events: list[tuple[str, dict[str, Any]]] = []
    publish = sessions_facade.session_stream.publish

    def _capture(
        conversation_id: str,
        event: dict[str, Any],
        track_pending: bool = True,
    ) -> int:
        events.append((conversation_id, event))
        return publish(conversation_id, event, track_pending=track_pending)

    monkeypatch.setattr(sessions_facade.session_stream, "publish", _capture)
    return events


@pytest.fixture()
def succession_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Any,
    request: pytest.FixtureRequest,
    store: SqlAlchemyConversationStore,
) -> FastAPI:
    """App with real stores plus a durable peer-message store."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        peer_message_store=SqlAlchemyPeerMessageStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(
            db_uri, store.conversation_storage_location
        ),
        server_config=getattr(request, "param", None),
    )


@pytest_asyncio.fixture()
async def client(succession_app: FastAPI) -> Any:
    """Async client wired to the succession app."""
    transport = httpx.ASGITransport(app=succession_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _create(
    store: SqlAlchemyConversationStore,
    *,
    parent: str | None = None,
    title: str | None = None,
    runner_id: str = RUNNER_ID,
    agent_id: str | None = None,
) -> str:
    """Create a conversation, bound to a test runner, and return its id."""
    conversation = store.create_conversation(
        parent_conversation_id=parent, title=title, agent_id=agent_id
    )
    store.set_runner_id(conversation.id, runner_id)
    return conversation.id


def _question_event() -> dict[str, Any]:
    """An open async question card as the elicitation index stores it."""
    return {
        "type": "response.elicitation_request",
        "elicitation_id": QUESTION_ID,
        "created_at": 1_700_000_000,
        "params": {
            "async_kind": "question",
            "message": "Which database?",
            "ask_user_question": {"questions": [{"question": "Postgres or SQLite?"}]},
        },
    }


def _succession_notices(
    store: SqlAlchemyConversationStore, session_id: str, *, code: str = "session_succession"
) -> list[Any]:
    """All persisted succession notices on a session."""
    page = store.list_items(session_id, limit=200, order="desc", type="error")
    return [item for item in page.data if getattr(item.data, "code", None) == code]


@pytest.mark.parametrize(
    "harness", ["claude-native", "codex-native", "pi", "pi-native", "antigravity-native"]
)
@pytest.mark.parametrize("cap", ["7", "none"])
async def test_successor_preserves_explicit_child_cap(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    db_uri: str,
    harness: str,
    cap: str,
) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        "c" * 32, "Project", None, config={"orchestration": {"child_cap": 2}}
    )
    old = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override=harness,
        reasoning_effort="high",
        project_id=project.id,
        labels={
            **(
                {
                    **ConfirmedPermissionState("ask", 2, "ready").labels(harness),
                    PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
                }
                if harness in {"pi", "pi-native", "antigravity-native"}
                else {}
            ),
            CHILD_CAP_LABEL_KEY: cap,
        },
    ).id
    response = await client.post(f"/v1/sessions/{old}/successor")
    assert response.status_code == 200, response.text
    new = response.json()["id"]
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"
    target = store.get_conversation(new)
    assert target is not None and target.labels.get(CHILD_CAP_LABEL_KEY) == cap
    effective = await client.get(f"/v1/sessions/{new}/child-cap")
    assert effective.status_code == 200, effective.text
    assert effective.json() == {
        "cap": 7 if cap == "7" else None,
        "source": "session",
        "open_children": 0,
    }


async def test_agy_handover_reparents_children_and_wakes_successor_once(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    old = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="antigravity-native",
        reasoning_effort="high",
        labels={
            **ConfirmedPermissionState("plan", 3, "ready").labels("antigravity-native"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    ).id
    child = _create(store, parent=old, title="worker")
    note = await client.post(
        f"/v1/sessions/{old}/handover",
        json={"handover": "Finish the remaining check.", "rotate": True},
    )
    assert note.status_code == 200, note.text
    created = await client.post(f"/v1/sessions/{old}/successor")
    assert created.status_code == 200, created.text
    new = created.json()["id"]
    for _ in range(2):
        result = await client.post(
            f"/v1/sessions/{old}/succession", json={"target_session_id": new, "allow_empty": True}
        )
        assert result.status_code == 200 and result.json()["status"] == "done", result.text
    assert store.get_conversation(child).parent_conversation_id == new
    assert store.get_conversation(old).archived is True
    assert len(_succession_notices(store, new)) == 1
    wake.assert_awaited_once()
    assert wake.call_args.args[0] == new
    assert "Finish the remaining check." in wake.call_args.args[1]


def _assert_transfer_resource_events(
    store: SqlAlchemyConversationStore,
    published: list[tuple[str, dict[str, Any]]],
    old: str,
    new: str,
) -> None:
    assert [
        (session, event["type"])
        for session, event in published
        if event.get("type", "").startswith("session.resource.")
    ] == [(old, "session.resource.deleted"), (new, "session.resource.created")]
    for session_id in (old, new):
        assert len(store.list_items(session_id, type="resource_event").data) == 1


@pytest.mark.parametrize("has_children", [False, True])
@pytest.mark.parametrize("lost_runner_reply", [False, True])
@pytest.mark.parametrize("stale_field", ["instance", "target"])
async def test_claude_transfer_commits_before_forwarder_can_be_cancelled(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    published: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    has_children: bool,
    lost_runner_reply: bool,
    stale_field: str,
) -> None:
    old = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
        reasoning_effort="high",
    ).id
    child = _create(store, parent=old, title="worker") if has_children else None
    note = await client.post(
        f"/v1/sessions/{old}/handover",
        json={"handover": "Continue the work.", "rotate": True},
    )
    assert note.status_code == 200, note.text
    prepared = await client.post(f"/v1/sessions/{old}/successor")
    assert prepared.status_code == 200, prepared.text
    new = prepared.json()["id"]

    terminal = {
        "id": "terminal_claude_main",
        "metadata": {
            "running": True,
            "instance_id": "instance-one",
            "title": "Example terminal " * 20,
        },
    }
    record = succession_module._ClaudeTransferRecord(new, RUNNER_ID, "instance-one")
    store.set_labels(old, {succession_module._CLAUDE_TRANSFER_RECORD: record.encode()})
    await succession_module._save_claude_transfer_result(
        store,
        old,
        uuid4().hex if stale_field == "target" else new,
        _transfer_test_terminal("previous") if stale_field == "instance" else terminal,
    )
    owner: str | None = old
    current_terminal = terminal
    transfer_count = 0
    original_post = runner.post

    async def get_terminal(path: str, *, timeout: float) -> httpx.Response:
        present = f"/sessions/{owner}/" in path
        return httpx.Response(
            200 if present else 404,
            request=httpx.Request("GET", f"http://runner.test{path}"),
            json=current_terminal if present else {},
        )

    async def post(path: str, **kwargs: Any) -> httpx.Response:
        nonlocal owner, transfer_count
        if not path.endswith("/transfer"):
            return await original_post(path, **kwargs)
        assert owner == old
        assert kwargs["json"] == {
            "target_session_id": new,
            "expected_instance_id": "instance-one",
        }
        transfer_count += 1
        owner = new
        if lost_runner_reply:
            raise httpx.ReadTimeout("transfer response lost")
        return httpx.Response(200, json=terminal)

    monkeypatch.setattr(runner, "get", get_terminal, raising=False)
    monkeypatch.setattr(runner, "post", post)

    path = f"/v1/sessions/{old}/resources/terminals/terminal_claude_main/transfer"
    accepted = asyncio.Event()

    async def forwarder_until_transfer() -> None:
        response = await client.post(path, json={"target_session_id": new})
        assert response.status_code == 200, response.text
        accepted.set()
        await asyncio.Future()  # The old forwarder never gets to POST /succession.

    forwarder_task = asyncio.create_task(forwarder_until_transfer())
    async with asyncio.timeout(5):
        done, _ = await asyncio.wait(
            (forwarder_task, asyncio.create_task(accepted.wait())),
            return_when=asyncio.FIRST_COMPLETED,
        )
    if forwarder_task in done:
        await forwarder_task
    forwarder_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await forwarder_task

    receipt = store.get_succession(old, new)
    assert receipt is not None
    source = store.get_conversation(old)
    assert source is not None and source.labels[SUCCEEDED_BY_LABEL_KEY] == new
    assert succession_module._claude_transfer_result(source, new) == terminal
    assert receipt.moved_ids == ([child] if child is not None else [])
    if child is not None:
        moved = store.get_conversation(child)
        assert moved is not None and moved.parent_conversation_id == new
    _assert_transfer_resource_events(store, published, old, new)
    current_terminal = {**terminal, "metadata": {"running": True, "instance_id": "different"}}
    retried = await client.post(path, json={"target_session_id": new})
    assert retried.status_code == 200 and retried.json() == terminal, retried.text
    owner = None
    retried = await client.post(path, json={"target_session_id": new})
    assert retried.status_code == 200 and retried.json() == terminal, retried.text
    assert transfer_count == 1
    _assert_transfer_resource_events(store, published, old, new)
    retried_receipt = store.get_succession(old, new)
    assert retried_receipt is not None and retried_receipt.id == receipt.id

    await succession_module.resume_successions_for_runner(
        RUNNER_ID, conversation_store=store, runner_router=None, peer_message_store=None
    )
    finished = store.get_succession(old, new)
    assert finished is not None and finished.phase == "done"
    source = store.get_conversation(old)
    assert source is not None and source.archived
    assert len(_succession_notices(store, new)) == 1
    wake.assert_awaited_once()


async def _prepare_claude_transfer(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner_id: str = RUNNER_ID,
    *,
    agent_id: str = "a" * 32,
) -> tuple[str, str, str]:
    old = store.create_conversation(
        agent_id=agent_id,
        runner_id=runner_id,
        harness_override="claude-native",
        reasoning_effort="high",
    ).id
    handover = await client.post(
        f"/v1/sessions/{old}/handover", json={"handover": "Continue.", "rotate": True}
    )
    assert handover.status_code == 200, handover.text
    prepared = await client.post(f"/v1/sessions/{old}/successor")
    assert prepared.status_code == 200, prepared.text
    new = prepared.json()["id"]
    store.set_runner_id(new, runner_id)
    return old, new, f"/v1/sessions/{old}/resources/terminals/terminal_claude_main/transfer"


def _transfer_test_terminal(instance_id: str) -> dict[str, Any]:
    return {
        "id": "terminal_claude_main",
        "metadata": {"running": True, "instance_id": instance_id},
    }


def _terminal_probe(url: str, terminal: dict[str, Any] | None) -> httpx.Response:
    return httpx.Response(
        200 if terminal is not None else 404,
        request=httpx.Request("GET", f"http://runner.test{url}"),
        json=terminal or {},
    )


@pytest.mark.parametrize("phase", ["unrecorded", "recorded", "committed"])
async def test_requested_claude_transfer_rejects_different_expected_instance(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    old, new, path = await _prepare_claude_transfer(client, store)
    pane = _transfer_test_terminal("current-pane")
    if phase == "recorded":
        record = succession_module._ClaudeTransferRecord(new, RUNNER_ID, "current-pane")
        store.set_labels(old, {succession_module._CLAUDE_TRANSFER_RECORD: record.encode()})
    elif phase == "committed":
        await succession_module._save_claude_transfer_result(store, old, new, pane)
        await succession_module.commit_succession_move(
            store, old, new, uuid4().hex, reverse_of=False, allow_empty=True
        )
    before = store.get_conversation(old)
    assert before is not None
    receipt = store.get_succession(old, new)
    source_terminal_path = path.removesuffix("/transfer")
    get = AsyncMock(return_value=_terminal_probe(source_terminal_path, pane))
    post = AsyncMock()
    monkeypatch.setattr(runner, "get", get, raising=False)
    monkeypatch.setattr(runner, "post", post)

    response = await client.post(
        path, json={"target_session_id": new, "expected_instance_id": "previous-pane"}
    )

    assert response.status_code == 409, response.text
    post.assert_not_awaited()
    if phase == "unrecorded":
        get.assert_awaited_once_with(source_terminal_path, timeout=10.0)
    else:
        get.assert_not_awaited()
    after = store.get_conversation(old)
    assert after is not None and after.labels == before.labels
    assert store.get_succession(old, new) == receipt


def _wake_event(text: str, *, is_meta: bool = False) -> dict[str, Any]:
    return {
        "type": "message",
        "data": {
            "role": "user",
            "is_meta": is_meta,
            "content": [{"type": "input_text", "text": text}],
        },
    }


async def test_claude_transfer_recovers_forward_after_successor_uses_pane_and_source_unbinds(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(client, "live-successor")
    old, new, path = await _prepare_claude_transfer(client, store, agent_id=agent["id"])
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    pane = _transfer_test_terminal("original")
    owner = old
    terminal_visible = True
    transfers: list[str] = []
    pane_inputs: list[tuple[str, str]] = []
    original_post = runner.post

    async def get_terminal(url: str, *, timeout: float) -> httpx.Response:
        if not terminal_visible:
            raise httpx.ReadTimeout("could not confirm the pane after the lost reply")
        return _terminal_probe(url, pane if f"/sessions/{owner}/" in url else None)

    async def post(url: str, **kwargs: Any) -> httpx.Response:
        nonlocal owner, terminal_visible
        if url == "/v1/sessions":
            assert kwargs["json"]["session_id"] == new
            return httpx.Response(
                201,
                request=httpx.Request("POST", url),
                json={"session_init_protocol_version": 2, "terminal_ready": True},
            )
        if url.endswith("/transfer"):
            transfers.append(url)
            assert transfers == [path]  # An active successor keeps the pane.
            owner = new
            terminal_visible = False
            raise httpx.ReadTimeout("reply lost after moving the pane")
        return await original_post(url, **kwargs)

    async def dispatch(session_id: str, conv: Any, body: Any, *args: Any, **kwargs: Any) -> Any:
        assert session_id == owner == new
        pane_inputs.append((pane["metadata"]["instance_id"], body.data["content"][0]["text"]))
        return SimpleNamespace(forwarded=True, item_id="accepted", pending_id=None, rejected=None)

    monkeypatch.setattr(runner, "get", get_terminal, raising=False)
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())
    response = await client.post(path, json={"target_session_id": new})
    assert response.status_code == 502 and owner == new
    assert store.get_succession(old, new) is None

    terminal_visible = True
    typed = await client.post(f"/v1/sessions/{new}/events", json=_wake_event("Continue here"))
    assert typed.status_code == 202, typed.text
    assert pane_inputs == [("original", "Continue here")]
    assert store.clear_runner_id(old).runner_id is None
    schedule_retry = Mock(wraps=succession_module._schedule_retry)
    monkeypatch.setattr(succession_module, "_schedule_retry", schedule_retry)
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", (0.0,))

    await succession_module.resume_successions_for_runner(
        RUNNER_ID, conversation_store=store, runner_router=None, peer_message_store=None
    )

    finished = store.get_succession(old, new)
    assert finished is not None and finished.phase == "done"
    assert schedule_retry.call_args is not None and schedule_retry.call_args.args == (finished.id,)
    assert owner == new and transfers == [path]
    wake.assert_awaited_once()


async def test_runner_exit_clears_transfer_record_without_fencing_old_claude_input(
    client: httpx.AsyncClient,
    succession_app: FastAPI,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(client, "runner-exit")
    old, new, path = await _prepare_claude_transfer(client, store, agent_id=agent["id"])
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    exit_reports = succession_app.state.runner_exit_reports
    original = runners.for_runner(RUNNER_ID)
    replacement = runners.for_runner(RUNNER_ID_B)
    original_online = True
    offline_lookups: list[str] = []
    pane = _transfer_test_terminal("original")

    async def lookup(session_id: str, router: Any, *, conversation: Any = None) -> Any:
        row = conversation if conversation is not None else store.get_conversation(session_id)
        if row is None or row.runner_id is None:
            return None
        if row.runner_id == RUNNER_ID and not original_online:
            offline_lookups.append(session_id)
            return None
        return runners.for_runner(row.runner_id)

    async def get_terminal(url: str, *, timeout: float) -> httpx.Response:
        return _terminal_probe(url, pane if f"/sessions/{old}/" in url else None)

    async def fail_transfer(url: str, **kwargs: Any) -> httpx.Response:
        assert url == path
        raise httpx.ReadTimeout("transfer timed out before move")

    async def replacement_post(url: str, **kwargs: Any) -> httpx.Response:
        assert url == "/v1/sessions" and kwargs["json"]["session_id"] == old
        return httpx.Response(
            201,
            request=httpx.Request("POST", url),
            json={"session_init_protocol_version": 2, "terminal_ready": True},
        )

    monkeypatch.setattr(sessions_facade, "_get_runner_client", lookup)
    monkeypatch.setattr(original, "get", get_terminal, raising=False)
    transfer = AsyncMock(side_effect=fail_transfer)
    monkeypatch.setattr(original, "post", transfer)
    monkeypatch.setattr(replacement, "post", replacement_post)
    dispatch = AsyncMock(
        return_value=SimpleNamespace(
            forwarded=True, item_id="accepted", pending_id=None, rejected=None
        )
    )
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())

    first = await client.post(path, json={"target_session_id": new})
    assert first.status_code == 502, first.text
    original_online = False
    store.replace_runner_id(old, RUNNER_ID_B)
    source = store.get_conversation(old)
    assert source is not None and succession_module._CLAUDE_TRANSFER_RECORD in source.labels
    accepted = await client.post(f"/v1/sessions/{old}/events", json=_wake_event("Continue"))
    assert accepted.status_code == 202, accepted.text
    timer = await client.post(
        f"/v1/sessions/{old}/events",
        json=_wake_event("[System: timer timer_one fired]", is_meta=True),
    )
    assert timer.status_code == 202 and "timer_delivery" not in timer.json(), timer.text
    answer = AsyncMock(return_value=True)
    monkeypatch.setattr(orchestration, "_post_system_message", answer)
    delivered = await orchestration._deliver_with_retry(
        old,
        "[System: question answered #question]",
        conversation_store=store,
        runner_router=None,
        persist_failure=False,
        card_answer_wake=orchestration._CardAnswerWake(None, QUESTION_ID),
    )
    assert delivered is True
    answer.assert_awaited_once()
    assert answer.await_args is not None and answer.await_args.args[0] == old
    assert not offline_lookups

    exit_reports.record(RUNNER_ID, "runner process exited", None, had_connected=True)
    await succession_module.resume_successions_for_runner(
        RUNNER_ID,
        conversation_store=store,
        runner_router=None,
        peer_message_store=None,
        runner_exit_reports=exit_reports,
    )
    source = store.get_conversation(old)
    assert source is not None and succession_module._CLAUDE_TRANSFER_RECORD not in source.labels
    assert not offline_lookups
    assert store.get_succession(old, new) is None
    transfer.assert_awaited_once()
    assert [call.args[0] for call in dispatch.await_args_list] == [old, old]
    assert all(call.args[4] is replacement for call in dispatch.await_args_list)


async def test_claude_transfer_uses_replacement_runner_without_original_exit_report(
    client: httpx.AsyncClient,
    succession_app: FastAPI,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new, path = await _prepare_claude_transfer(client, store)
    child = _create(store, parent=old, title="worker", runner_id=RUNNER_ID_B)
    original = runners.for_runner(RUNNER_ID)
    replacement = runners.for_runner(RUNNER_ID_B)
    original_online = True
    terminal = _transfer_test_terminal("replacement-pane")

    async def lookup(session_id: str, router: Any, *, conversation: Any = None) -> Any:
        row = conversation if conversation is not None else store.get_conversation(session_id)
        assert row is not None and isinstance(row.runner_id, str)
        if row.runner_id == RUNNER_ID and not original_online:
            pytest.fail("A fresh handover probed the superseded runner")
        return runners.for_runner(row.runner_id)

    async def probe_original(url: str, *, timeout: float) -> httpx.Response:
        pane = _transfer_test_terminal("original-pane") if f"/sessions/{old}/" in url else None
        return _terminal_probe(url, pane)

    async def probe_replacement(url: str, *, timeout: float) -> httpx.Response:
        return _terminal_probe(url, terminal if f"/sessions/{old}/" in url else None)

    failed_move = AsyncMock(side_effect=httpx.ReadTimeout("Runner stopped before moving the pane"))
    successful_move = AsyncMock(return_value=httpx.Response(200, json=terminal))
    monkeypatch.setattr(sessions_facade, "_get_runner_client", lookup)
    monkeypatch.setattr(original, "get", probe_original, raising=False)
    monkeypatch.setattr(original, "post", failed_move)
    monkeypatch.setattr(replacement, "get", probe_replacement, raising=False)
    monkeypatch.setattr(replacement, "post", successful_move)
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())

    first = await client.post(path, json={"target_session_id": new})
    assert first.status_code == 502, first.text
    source = store.get_conversation(old)
    assert source is not None
    assert succession_module._ClaudeTransferRecord.read(source) == (
        succession_module._ClaudeTransferRecord(new, RUNNER_ID, "original-pane")
    )
    assert store.get_succession(old, new) is None

    original_online = False
    store.replace_runner_id(old, RUNNER_ID_B)
    fresh = await client.post(
        f"/v1/sessions/{old}/handover",
        json={"handover": "Continue on the new runner.", "rotate": True},
    )
    assert fresh.status_code == 200, fresh.text
    prepared = await client.post(f"/v1/sessions/{old}/successor")
    assert prepared.status_code == 200 and prepared.json()["id"] == new, prepared.text
    store.replace_runner_id(new, RUNNER_ID_B)
    assert succession_app.state.runner_exit_reports.get(RUNNER_ID) is None

    transferred = await client.post(path, json={"target_session_id": new})
    assert transferred.status_code == 200 and transferred.json() == terminal, transferred.text
    failed_move.assert_awaited_once()
    successful_move.assert_awaited_once_with(
        path,
        json={"target_session_id": new, "expected_instance_id": "replacement-pane"},
        timeout=30.0,
    )
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.moved_ids == [child]
    source = store.get_conversation(old)
    assert source is not None and succession_module._ClaudeTransferRecord.read(source) is None


async def test_claude_transfer_background_recovers_receipt_after_commit_readback_failure(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    published: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new, path = await _prepare_claude_transfer(client, store)
    child = _create(store, parent=old, title="worker")
    terminal = _transfer_test_terminal("original")
    owner = old
    original_post = runner.post
    move = succession_module.commit_succession_move
    read = SqlAlchemyConversationStore.get_succession
    fail_next_read = False
    read_failed = False

    async def get_terminal(url: str, *, timeout: float) -> httpx.Response:
        return _terminal_probe(url, terminal if f"/sessions/{owner}/" in url else None)

    async def post(url: str, **kwargs: Any) -> httpx.Response:
        nonlocal owner
        if not url.endswith("/transfer"):
            return await original_post(url, **kwargs)
        assert owner == old
        owner = new
        return httpx.Response(200, json=terminal)

    async def commit_then_break_readback(*args: Any, **kwargs: Any) -> None:
        nonlocal fail_next_read
        await move(*args, **kwargs)
        fail_next_read = True

    def get_succession_once_broken(
        db: SqlAlchemyConversationStore, source: str, target: str
    ) -> Any:
        nonlocal fail_next_read, read_failed
        receipt = read(db, source, target)
        if fail_next_read and (source, target) == (old, new):
            assert receipt is not None and receipt.phase == "moved"
            fail_next_read = False
            read_failed = True
            raise ConnectionError("receipt read-back interrupted after the committed move")
        return receipt

    monkeypatch.setattr(runner, "get", get_terminal, raising=False)
    monkeypatch.setattr(runner, "post", post)
    monkeypatch.setattr(succession_module, "commit_succession_move", commit_then_break_readback)
    monkeypatch.setattr(SqlAlchemyConversationStore, "get_succession", get_succession_once_broken)
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", (0.0,))

    first = await client.post(path, json={"target_session_id": new})
    assert first.status_code == 502 and read_failed
    async with asyncio.timeout(5):
        while True:
            receipt = await asyncio.to_thread(read, store, old, new)
            if receipt is not None and receipt.phase == "done":
                break
            await asyncio.sleep(0.01)
    assert receipt.moved_ids == [child]
    assert owner == new
    source = store.get_conversation(old)
    assert source is not None and source.archived
    wake.assert_awaited_once()
    _assert_transfer_resource_events(store, published, old, new)


async def test_claude_transfer_replay_drives_receipt_after_record_cleanup_failure(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    published: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new, path = await _prepare_claude_transfer(client, store)
    terminal = _transfer_test_terminal("original")
    owner = old
    original_post = runner.post
    clear = SqlAlchemyConversationStore.compare_and_set_label
    schedule = succession_module._schedule_retry

    async def get_terminal(url: str, *, timeout: float) -> httpx.Response:
        return _terminal_probe(url, terminal if f"/sessions/{owner}/" in url else None)

    async def post(url: str, **kwargs: Any) -> httpx.Response:
        nonlocal owner
        if not url.endswith("/transfer"):
            return await original_post(url, **kwargs)
        assert owner == old
        owner = new
        return httpx.Response(200, json=terminal)

    monkeypatch.setattr(runner, "get", get_terminal, raising=False)
    monkeypatch.setattr(runner, "post", post)

    def fail_cleanup(
        db: SqlAlchemyConversationStore, session_id: str, key: str, *args: Any, **kwargs: Any
    ) -> bool:
        if session_id == old and key == succession_module._CLAUDE_TRANSFER_RECORD:
            raise ConnectionError("transfer record cleanup failed")
        return clear(db, session_id, key, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "compare_and_set_label", fail_cleanup)
    # Simulate the process losing its in-memory driver after persisting the receipt.
    monkeypatch.setattr(succession_module, "_schedule_retry", Mock())
    result = await client.post(path, json={"target_session_id": new})
    assert result.status_code == 502, result.text
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "moved"
    source = store.get_conversation(old)
    assert source is not None and succession_module._CLAUDE_TRANSFER_RECORD in source.labels

    armed: list[asyncio.Task[None]] = []

    def capture_schedule(receipt_id: str, **kwargs: Any) -> None:
        schedule(receipt_id, **kwargs)
        armed.append(succession_module._retry_tasks[receipt_id])

    monkeypatch.setattr(SqlAlchemyConversationStore, "compare_and_set_label", clear)
    monkeypatch.setattr(succession_module, "_schedule_retry", capture_schedule)
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", (0.0,))
    result = await client.post(path, json={"target_session_id": new})
    assert result.status_code == 200 and result.json() == terminal, result.text
    assert len(armed) == 1
    await asyncio.wait_for(armed[0], timeout=5)
    receipt = store.get_succession(old, new)
    source = store.get_conversation(old)
    assert receipt is not None and receipt.phase == "done"
    assert source is not None and source.archived
    wake.assert_awaited_once()
    _assert_transfer_resource_events(store, published, old, new)


@pytest.mark.parametrize(
    "harness", ["claude-native", "codex-native", "pi-native", "antigravity-native"]
)
async def test_ordinary_succession_forwards_sends_before_the_opening(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    succession_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    from tests.server.helpers import create_test_agent

    monkeypatch.setattr(
        succession_app.state, "user_preferences_store", SqlAlchemyUserPreferencesStore(db_uri)
    )
    agent = await create_test_agent(client, "ordinary-succession")
    old, new = (
        store.create_conversation(
            agent_id=agent["id"], runner_id=RUNNER_ID, harness_override=harness
        ).id
        for _ in range(2)
    )
    await succession_module.commit_succession_move(
        store, old, new, uuid4().hex, reverse_of=False, allow_empty=True
    )
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "moved"

    def initialize_runner(url: str, **request: Any) -> httpx.Response:
        assert url == "/v1/sessions"
        init = parse_runner_session_init_envelope(request["json"])
        assert init is not None and init.session_id == new and init.agent_id == agent["id"]
        reply: dict[str, Any] = {"session_init_protocol_version": 2, "terminal_ready": True}
        permission_state = init.snapshot.labels.get(PERMISSION_STATE_LABEL_KEY)
        if permission_state is not None:
            reply.update(
                permission_tiers_capability=PERMISSION_CAPABILITY_VALUE,
                permission_tier_revision=json.loads(permission_state)["revision"],
                permission_tier_runtime_id="a" * 32,
            )
        return httpx.Response(201, request=httpx.Request("POST", url), json=reply)

    runner_init = AsyncMock(side_effect=initialize_runner)
    monkeypatch.setattr(runner, "post", runner_init)
    dispatch = AsyncMock(
        return_value=SimpleNamespace(
            forwarded=True, item_id="accepted", pending_id=None, rejected=None
        )
    )
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())

    for body in (
        _wake_event("Continue"),
        _wake_event("[System: timer timer_one fired]", is_meta=True),
    ):
        result = await client.post(
            f"/v1/sessions/{old}/events",
            json=body,
            headers={PERMISSION_PROTOCOL_HEADER: PERMISSION_PROTOCOL_VERSION},
        )
        assert result.status_code == 202, result.text
        assert "timer_delivery" not in result.json()
        assert result.json()["redirected_to"] == new
    runner_init.assert_awaited()
    assert [call.args[0] for call in dispatch.await_args_list] == [new, new]


async def test_unconfirmed_claude_transfer_leaves_child_wake_on_the_source(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import subagent_work

    token = "example-runner-token"
    runner_id = token_bound_runner_id(token)
    old, new, path = await _prepare_claude_transfer(client, store, runner_id)
    runner = runners.for_runner(runner_id)
    original_post = runner.post
    transfer_entered = asyncio.Event()
    reject_transfer = asyncio.Event()

    async def get_terminal(url: str, *, timeout: float) -> httpx.Response:
        instance = "original" if f"/sessions/{old}/" in url else "target-own-pane"
        return _terminal_probe(url, _transfer_test_terminal(instance))

    async def post(url: str, **kwargs: Any) -> httpx.Response:
        if not url.endswith("/transfer"):
            return await original_post(url, **kwargs)
        transfer_entered.set()
        await reject_transfer.wait()
        return httpx.Response(409, json={"error": {"message": "Target owns a pane"}})

    dispatch = AsyncMock(
        return_value=SimpleNamespace(
            forwarded=True, item_id="accepted", pending_id=None, rejected=None
        )
    )
    monkeypatch.setattr(sessions_facade, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(runner, "get", get_terminal, raising=False)
    monkeypatch.setattr(runner, "post", post)
    client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = token
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        transfer = tasks.create_task(client.post(path, json={"target_session_id": new}))
        await transfer_entered.wait()
        try:
            assert await subagent_work._deliver_subagent_wake_post(
                client, old, "[System: sub-agent worker finished]", created_by=None
            )
            assert not transfer.done()
            dispatch.assert_awaited_once()
            assert dispatch.await_args is not None and dispatch.await_args.args[0] == old
        finally:
            reject_transfer.set()
    assert transfer.result().status_code == 409
    source = store.get_conversation(old)
    assert source is not None and succession_module._CLAUDE_TRANSFER_RECORD not in source.labels
    assert store.get_succession(old, new) is None


async def test_committed_claude_handover_releases_child_and_delivers_saved_answers_once(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "example-runner-token"
    runner_id = token_bound_runner_id(token)
    old = store.create_conversation(
        agent_id="a" * 32,
        runner_id=runner_id,
        harness_override="claude-native",
        reasoning_effort="high",
    ).id
    child = _create(store, parent=old, title="worker", runner_id=runner_id)
    response = await client.post(
        f"/v1/sessions/{old}/handover", json={"handover": "Continue.", "rotate": True}
    )
    assert response.status_code == 200, response.text
    response = await client.post(f"/v1/sessions/{old}/successor")
    assert response.status_code == 200, response.text
    new = response.json()["id"]
    store.set_runner_id(new, runner_id)
    dispatch = AsyncMock(return_value=True)
    launch = AsyncMock()
    monkeypatch.setattr(orchestration, "_post_system_message", dispatch)
    monkeypatch.setattr(sessions_facade, "_launch_runner_on_host", launch)
    monkeypatch.setattr(orchestration, "_DELIVER_RETRY_MAX_S", 0.0)
    monkeypatch.setattr(routes_hooks, "_CARD_RETRY_INTERVAL_S", 0.01)

    async def old_wake(text: str, *, status: int = 202) -> httpx.Response:
        response = await client.post(
            f"/v1/sessions/{old}/events",
            headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "is_meta": True,
                    "content": [{"type": "input_text", "text": text}],
                },
            },
        )
        assert response.status_code == status, response.text
        return response

    def save_answer(elicitation_id: str) -> DetachedCard:
        now = int(time.time())
        verdict = {"action": "accept", "content": {"Which database?": "SQLite"}}
        payload = {
            "questions": [{"question": "Which database?"}],
            "qid": "q" + elicitation_id.removeprefix("elicit_")[:6],
        }
        card = DetachedCard(
            elicitation_id=elicitation_id,
            session_id=old,
            kind="question",
            state="answered",
            mirror=False,
            params={},
            payload=payload,
            grant_key=None,
            verdict=verdict,
            delivery_text=routes_hooks._render_card_verdict(
                "question", payload, ElicitationResult.model_validate(verdict)
            ),
            created_at=now,
            expires_at=now + 60,
        )
        store.add_detached_card(card)
        return card

    async def deliver(card: DetachedCard) -> None:
        assert card.delivery_text is not None
        await routes_hooks._deliver_card_verdict(
            card,
            card.delivery_text,
            granted=False,
            conversation_store=store,
            runner_router=None,
        )

    timer_text = "[System: timer timer_one fired]"
    child_text = "[System: sub-agent worker finished]"
    await succession_module._save_claude_transfer_result(
        store, old, new, _transfer_test_terminal("original")
    )
    await succession_module.commit_succession_move(
        store, old, new, uuid4().hex, reverse_of=False, allow_empty=True
    )
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "moved"
    before = save_answer(QUESTION_ID)
    pending_elicitations.record_publish(old, _question_event())
    waiting = asyncio.Event()
    persist_notice = routes_hooks._persist_answer_delivery_notice

    async def record_notice(
        *args: Any,
        status: Literal["waiting", "delivered", "expired", "undelivered", "delivery_uncertain"],
    ) -> None:
        await persist_notice(*args, status=status)
        if status == "waiting":
            waiting.set()

    monkeypatch.setattr(routes_hooks, "_persist_answer_delivery_notice", record_notice)
    runner = runners.for_runner(runner_id)
    runner.dropped = [{"kind": "timer", "id": "timer_one", "label": "check status"}]
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        tasks.create_task(deliver(before))
        await waiting.wait()
        dispatch.assert_not_awaited()
        moved = store.get_conversation(child)
        assert moved is not None and moved.parent_conversation_id == new
        assert (await old_wake(timer_text)).json()["timer_delivery"] == "held"
        assert (await old_wake(child_text)).json() == {"queued": False}
        dispatch.assert_not_awaited()
        result = await succession_module.advance_succession(
            receipt.id, conversation_store=store, runner_router=None, peer_message_store=None
        )
        assert result.phase == "done"
        assert store.clear_runner_id(old).runner_id is None
        assert (await old_wake(timer_text)).json()["timer_delivery"] == "dropped"
        assert (await old_wake(child_text)).json() == {"queued": False}
        tasks.create_task(deliver(before))  # Concurrent recovery of the same saved answer.
        after = save_answer("elicit_after")
        tasks.create_task(deliver(after))

    assert sorted(call.args[:2] for call in dispatch.await_args_list) == sorted(
        [(new, before.delivery_text), (new, after.delivery_text)]
    )
    assert not store.list_detached_cards()
    assert [path for path, _ in runner.posts].count(f"/v1/sessions/{new}/succession/release") == 1
    assert wake.await_args is not None
    opening = wake.await_args.args[1]
    assert "timer_one" in opening
    assert "Which database?" not in opening
    assert pending_elicitations.snapshot_for(new) == []
    assert not any(path.endswith("/events") for path, _ in runner.posts)
    launch.assert_not_awaited()


@pytest.mark.parametrize("failed", [False, True])
async def test_late_claude_clear_delivers_note_and_resets_rotation(
    failed: bool,
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.entities import CompactionData
    from omnigent.harnesses.claude_native import forwarder
    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
    from omnigent.server.auto_rotation import auto_rotation_for

    old = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
        reasoning_effort="high",
        labels={"omnigent.auto_rotation": "on"},
    ).id
    child = _create(store, parent=old, title="worker")
    for _ in range(4):
        store.append(
            old,
            [
                NewConversationItem(
                    type="compaction",
                    response_id=generate_task_id(),
                    data=CompactionData(
                        summary="Summary",
                        last_item_id="a" * 32,
                        model="example/model",
                        token_count=10,
                    ),
                )
            ],
        )
    note = await client.post(
        f"/v1/sessions/{old}/handover",
        json={"handover": "Finish the remaining check.", "rotate": True},
    )
    assert note.status_code == 200, note.text
    if failed:
        store.set_labels(
            old,
            {
                "omnigent.auto_rotation_state.attempt": "late-attempt",
                "omnigent.auto_rotation_state.failed_attempt": "0:late-attempt",
                "omnigent.auto_rotation_state.injected_attempt": "0:late-attempt",
                "omnigent.auto_rotation_state.draft_may_remain": "true",
            },
        )
    assert auto_rotation_for(store.get_conversation(old), store).rotation_pending
    assert auto_rotation_for(store.get_conversation(old), store).compactions == 4
    # A worker's pytest basetemp can be outside the runtime's trusted temp directory.
    bridges = tempfile.TemporaryDirectory(prefix="succession-")
    request.addfinalizer(bridges.cleanup)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", Path(bridges.name))
    bridge_dir = prepare_bridge_dir(old, bridge_id="bridge_shared", workspace=tmp_path)
    state = await forwarder._ensure_hook_state(bridge_dir, start_at_end=False, session_id=old)
    assert (
        await forwarder._maybe_rotate_session_on_clear(
            client=client, session_id=old, bridge_dir=bridge_dir, state=state
        )
        is None
    )
    record_hook_event(bridge_dir, {"hook_event_name": "SessionStart", "source": "clear"})

    async def route(request: httpx.Request) -> httpx.Response:
        if "/resources/terminals/" in request.url.path:
            return httpx.Response(200, json={})
        if request.method == "PATCH":
            body = json.loads(request.content)
            if "runner_id" in body:
                # Runtime binding is simulated alongside the terminal transfer.
                session_id = request.url.path.rsplit("/", 1)[-1]
                if body["runner_id"]:
                    store.set_runner_id(session_id, body["runner_id"])
                else:
                    store.clear_runner_id(session_id)
                if "labels" in body:
                    store.set_labels(session_id, body["labels"])
                return httpx.Response(200, json={"id": session_id})
        response = await client.request(
            request.method,
            str(request.url),
            content=request.content,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code < 400, response.text
        return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(route), base_url="http://test"
    ) as native:
        state = await forwarder._forward_available_status_events(
            client=native,
            session_id=old,
            bridge_dir=bridge_dir,
            state=state,
            retry_tracker=forwarder._PostRetryTracker(),
            dedupe=forwarder._ForwardDedupeState(),
            task_subjects={},
            task_statuses={},
            task_order=[],
        )
        new = await forwarder._maybe_rotate_session_on_clear(
            client=native, session_id=old, bridge_dir=bridge_dir, state=state
        )
        assert new is not None
        await forwarder.post_session_succession(native, old_session_id=old, new_session_id=new)
    wake.assert_awaited_once()
    assert wake.call_args.args[0] == new
    assert "Finish the remaining check." in wake.call_args.args[1]
    assert store.get_conversation(child).parent_conversation_id == new
    status = auto_rotation_for(store.get_conversation(new), store)
    assert not status.rotation_pending
    assert status.compactions == 0
    assert store.get_conversation(old).archived


async def test_succession_reports_dropped_configuration_without_values(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
) -> None:
    old = _create(store)
    new = _create(store)
    store.set_labels(
        old,
        {
            "omnigent.custom_setting": "private-config-value",
            "omnigent.mcp_service.disabled": "0",
            "cost_control.current": "old-cost",
            "omnigent.pi.bridge_id": "old-bridge",
            "omnigent.last_context_tokens": "123",
            "omnigent.last_context_window": "456",
            "omnigent.last_provider_usage_limits": "old-usage",
            "omnigent.startup": "ready",
            "omnigent.keep_warm": "old-episode",
            **ConfirmedPermissionState("ask", 2, "ready").labels("pi"),
        },
    )
    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new, "allow_empty": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"
    assert response.json()["dropped"] == [
        {"kind": "configuration label", "id": "omnigent.custom_setting"},
        {"kind": "configuration label", "id": "omnigent.mcp_service.disabled"},
    ]
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.opening is not None
    assert "configuration label omnigent.custom_setting" in receipt.opening["text"]
    assert "private-config-value" not in receipt.opening["text"]
    assert len(_succession_notices(store, new)) == 1


async def test_succession_lists_moved_timers_apart_from_stopped_work(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
) -> None:
    """Timers the runner moved are listed as moved; only the rest reads as stopped."""
    old = _create(store)
    new = _create(store)
    repeating = {
        "kind": "timer",
        "id": "timer_check",
        "seconds": 900.0,
        "repeat": True,
        "note": "check children",
        "due_at": 1_800_000_000.0,
    }
    one_shot = {
        "kind": "timer",
        "id": "timer_resume",
        "seconds": 60.0,
        "repeat": False,
        "note": None,
        "due_at": 1_800_000_000.0,
    }
    runner.moved_timers = [repeating, one_shot]
    # An older runner still cancels its timers and reports them unmarked.
    runner.dropped = [
        {"kind": "flow", "id": "flow_watch", "label": "watch CI"},
        {"kind": "timer", "id": "timer_old", "label": "timer-timer_old"},
    ]
    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new, "allow_empty": True},
    )
    assert response.status_code == 200, response.text
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.opening is not None
    assert receipt.dropped == [
        *runner.dropped,
        {**repeating, "moved": True},
        {**one_shot, "moved": True},
    ]
    assert (
        "Timers moved to this session (same schedule; they fire here):\n"
        "- timer timer_check: every 900s, next 2027-01-15 08:00:00 UTC; "
        f"note: 'check children'; target /c/{new}\n"
        f"- timer timer_resume: next 2027-01-15 08:00:00 UTC; target /c/{new}\n\n"
        "Stopped and not carried over:\n"
        "- flow flow_watch: watch CI\n"
        "- timer timer_old: timer-timer_old"
    ) in receipt.opening["text"]


async def test_succession_happy_path_moves_children_and_completes(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    published: list[tuple[str, dict[str, Any]]],
) -> None:
    """The whole phase sequence runs, publishes, archives and wakes once."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    child_a = _create(store, parent=old, title="A")
    grandchild = _create(store, parent=child_a, title="A1")
    child_b = _create(store, parent=old, title="B")
    archived_child = _create(store, parent=old, title="C")
    store.update_conversation(archived_child, archived=True)

    handover = store.append(
        old,
        [
            NewConversationItem(
                type="message",
                response_id=generate_task_id(),
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Continue the migration."}],
                ),
                stable_id="a" * 32,
            )
        ],
    )[0]
    store.set_labels(old, {HANDOVER_ITEM_LABEL_KEY: handover.id})
    pending_elicitations.record_publish(old, _question_event())

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["phase"] == "done"
    assert set(body["moved_ids"]) == {child_a, grandchild, child_b}

    for session_id in (child_a, child_b):
        moved = store.get_conversation(session_id)
        assert moved is not None
        assert moved.parent_conversation_id == new
        assert moved.root_conversation_id == new
    grandchild_row = store.get_conversation(grandchild)
    assert grandchild_row is not None
    assert grandchild_row.root_conversation_id == new
    stayed = store.get_conversation(archived_child)
    assert stayed is not None
    assert stayed.parent_conversation_id == old

    old_row = store.get_conversation(old)
    new_row = store.get_conversation(new)
    assert old_row is not None and new_row is not None
    assert old_row.archived is True
    assert old_row.archive_close_requested_revision is None
    assert old_row.labels[SUCCEEDED_BY_LABEL_KEY] == new
    assert new_row.labels[SUCCEEDS_LABEL_KEY] == old
    assert store.list_pending_archive_closes() == []

    receipt = store.get_succession(old, new)
    assert receipt is not None
    assert receipt.phase == "done"
    assert [question["elicitation_id"] for question in receipt.questions or []] == [QUESTION_ID]
    assert receipt.opening is not None
    assert "Previous session" in receipt.opening["text"]

    succession_posts = [payload for url, payload in runner.posts if url.endswith("/succession")]
    assert len(succession_posts) == 1
    assert succession_posts[0] is not None
    assert succession_posts[0]["target_session_id"] == new
    assert set(succession_posts[0]["moved_ids"]) == {child_a, grandchild, child_b}
    archive_states = succession_posts[0]["archive_states"]
    assert set(archive_states) == {child_a, grandchild, child_b}
    for states in archive_states.values():
        scope_ids = {state["scope_id"] for state in states}
        assert old not in scope_ids
        assert {child_a, grandchild, child_b, new} & scope_ids

    release_posts = [url for url, _payload in runner.posts if url.endswith("/succession/release")]
    assert release_posts == [f"/v1/sessions/{new}/succession/release"]

    assert wake.await_count == 1
    wake_text = wake.await_args.args[1]
    assert "Continue the migration." in wake_text
    assert "Postgres or SQLite?" in wake_text
    assert f"Previous session: /c/{old}" in wake_text
    assert f"- {child_a}: A" in wake_text

    notices = _succession_notices(store, new)
    assert len(notices) == 1
    assert notices[0].id == receipt.opening_item_id

    superseded = [
        event
        for session_id, event in published
        if event.get("type") == "session.superseded" and session_id == old
    ]
    assert len(superseded) == 1
    assert superseded[0]["target_conversation_id"] == new
    child_created = [
        event
        for session_id, event in published
        if event.get("type") == "session.created" and session_id == new
    ]
    assert {event["child_session_id"] for event in child_created} == {child_a, child_b}
    assert pending_elicitations.count_for(old) == 0


async def test_succession_calls_every_distinct_runner_with_the_full_move(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
) -> None:
    """A cross-host child's runner gets the same full moved set as the successor's."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    local_child = _create(store, parent=old, title="local")
    remote_child = _create(store, parent=old, title="remote", runner_id=RUNNER_ID_B)

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"

    for runner_id in (RUNNER_ID, RUNNER_ID_B):
        posts = runners.for_runner(runner_id).posts
        succession_posts = [payload for url, payload in posts if url.endswith("/succession")]
        assert len(succession_posts) == 1, runner_id
        assert succession_posts[0] is not None
        assert set(succession_posts[0]["moved_ids"]) == {local_child, remote_child}
        assert set(succession_posts[0]["archive_states"]) == {local_child, remote_child}
        release_posts = [url for url, _payload in posts if url.endswith("/succession/release")]
        assert release_posts == [f"/v1/sessions/{new}/succession/release"], runner_id


async def test_succession_later_runner_failure_keeps_earlier_dropped_inventory(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later runner's failure must not lose an earlier runner's dropped list."""
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    monkeypatch.setattr(succession_module, "_retry_attempts", {})
    monkeypatch.setattr(succession_module, "_retry_tasks", {})
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="remote", runner_id=RUNNER_ID_B)
    item = {"kind": "timer", "id": "timer_1", "label": "wake"}
    first_runner = runners.for_runner(RUNNER_ID)
    first_runner.dropped = [item]
    second_runner = runners.for_runner(RUNNER_ID_B)
    _create(store, title="other state on remote runner", runner_id=RUNNER_ID_B)
    second_runner.succession_failures = 1

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200
    assert first.json()["phase"] == "moved"
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.dropped == [item]

    # The runner is done cancelling: its retry answers nothing new.
    first_runner.dropped = []
    second = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert second.status_code == 200
    assert second.json()["status"] == "done"
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.dropped == [item]


async def test_succession_without_handover_or_questions_does_not_wake(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    """With nothing to re-ask, the opening is only a persisted notice."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="A")

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"
    assert wake.await_count == 0
    assert len(_succession_notices(store, new)) == 1


async def test_succession_noop_without_live_children(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """An ordinary rotation of a childless session writes nothing."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "noop"}
    assert store.get_succession(old, new) is None


async def test_succession_can_archive_without_live_children(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    """A user clear finishes the same phases even without live children."""
    old = _create(store, title="previous")
    new = _create(store, title="successor")
    pending_elicitations.record_publish(old, _question_event())
    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new, "allow_empty": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"
    assert response.json()["moved_ids"] == []
    previous = store.get_conversation(old)
    assert previous is not None and previous.archived
    assert previous.labels[SUCCEEDED_BY_LABEL_KEY] == new
    assert pending_elicitations.count_for(old) == 0
    assert len(_succession_notices(store, new)) == 1
    assert wake.await_count == 1
    retry = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new, "allow_empty": True},
    )
    assert retry.json()["status"] == "done"
    assert len(_succession_notices(store, new)) == 1


@pytest.mark.parametrize("requested_handover", [False, True])
@pytest.mark.parametrize("source_failure", [None, "503", "timeout", "nonobject", "invalid-json"])
async def test_codex_childless_rotation_carries_handover_only_on_user_clear(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    requested_handover: bool,
    source_failure: str | None,
) -> None:
    from omnigent.harnesses.codex_native import forwarder
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(
        client,
        executor={"type": "omnigent", "config": {"harness": "codex-native"}},
        include_llm=False,
    )
    old = agent["_session_id"]
    store.update_conversation(old, title="mother")
    store.set_runner_id(old, RUNNER_ID)
    new = store.create_conversation(agent_id=agent["id"], title="mother").id
    store.set_runner_id(new, RUNNER_ID)
    handover = store.append(
        old,
        [
            NewConversationItem(
                type="message",
                response_id=generate_task_id(),
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Continue the migration."}],
                ),
            )
        ],
    )[0]
    labels = {HANDOVER_ITEM_LABEL_KEY: handover.id}
    if requested_handover:
        labels[ROTATE_REQUESTED_LABEL_KEY] = "true"
    store.set_labels(old, labels)
    # A prepared replacement is the retry path after its terminal was transferred.
    monkeypatch.setattr(
        forwarder,
        "read_bridge_state",
        lambda _path: SimpleNamespace(
            permission_profile=None, thread_id="thread_new", session_id=new
        ),
    )
    if source_failure is not None:
        request = httpx.Request("GET", f"http://test/v1/sessions/{old}")
        failures = {
            "503": httpx.HTTPStatusError(
                "unavailable", request=request, response=httpx.Response(503, request=request)
            ),
            "timeout": httpx.ReadTimeout("unavailable", request=request),
            "nonobject": RuntimeError("Codex session snapshot response was not an object"),
            "invalid-json": ValueError("invalid JSON"),
        }
        monkeypatch.setattr(
            forwarder, "_fetch_session_snapshot", AsyncMock(side_effect=failures[source_failure])
        )
    target = forwarder._ForwarderTarget(
        session_id=old,
        thread_id="thread_old",
        delta_coalescer=forwarder._OutputTextDeltaCoalescer(client, old),
        usage_coalescer=forwarder._SessionUsageCoalescer(client, old),
        elicitation_tracker=forwarder._CodexElicitationTaskTracker(),
    )
    try:
        rotated = await forwarder._maybe_rotate_session_on_thread_started(
            ap_client=client,
            target=target,
            bridge_dir=tmp_path,
            app_server_url="ws://test",
            event={"method": "thread/started", "params": {"thread": {"id": "thread_new"}}},
        )
        assert rotated and target.session_id == new and target.thread_id == "thread_new"
        receipt = store.get_succession(old, new)
        if requested_handover or source_failure is not None:
            assert receipt is None
            assert not store.get_conversation(old).archived
            wake.assert_not_awaited()
        else:
            assert receipt is not None and receipt.phase == "done"
            assert receipt.moved_ids == []
            assert receipt.opening is not None
            assert "Continue the migration." in receipt.opening["text"]
            assert len(_succession_notices(store, new)) == 1
            assert store.get_conversation(old).archived
            wake.assert_awaited_once()
            assert "Continue the migration." in wake.await_args.args[1]
    finally:
        await target.delta_coalescer.close()
        await target.usage_coalescer.close()
        await target.elicitation_tracker.close()


async def test_succession_noop_for_child_session(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """A child session never starts a succession."""
    root = _create(store, title="root")
    child = _create(store, parent=root, title="child")
    _create(store, parent=child, title="grandchild")
    new = _create(store, title="successor")

    response = await client.post(
        f"/v1/sessions/{child}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "noop"}
    assert store.get_succession(child, new) is None


async def test_succession_target_not_ready_stays_moved_then_resumes(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 keeps the receipt at ``moved`` and a later call completes it."""
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    child = _create(store, parent=old, title="A")
    runner.succession_status = 409

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "pending"
    assert first.json()["phase"] == "moved"
    moved = store.get_conversation(child)
    assert moved is not None and moved.parent_conversation_id == new

    runner.succession_status = 200
    second = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert second.status_code == 200
    assert second.json()["status"] == "done"
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.phase == "done"


@pytest.mark.parametrize("phase", ["moved", "rekeyed", "opened"])
@pytest.mark.parametrize("availability", ["offline", "archived", "online"])
async def test_advance_succession_parks_unavailable_successor_and_recovers(
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    phase: str,
    availability: str,
) -> None:
    """Unavailable successors park quietly; a usable successor completes the receipt."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="child")
    receipt_id = generate_task_id()
    store.reassign_live_children(old, new, receipt_id)
    receipt = store.get_succession_by_id(receipt_id)
    assert receipt is not None
    store.update_succession(
        receipt.id,
        expected_phase="moved",
        phase=phase,
        questions=[_question_event()] if phase == "opened" else None,
    )
    pending_elicitations.record_publish(old, _question_event())
    if availability == "archived":
        store.update_conversation(new, archived=True)
    resolve = AsyncMock(return_value=None if availability == "offline" else runner)
    retry = Mock()
    monkeypatch.setattr(succession_module, "_get_runner_client", resolve)
    monkeypatch.setattr(succession_module, "_schedule_retry", retry)
    caplog.set_level("INFO", logger=succession_module.__name__)

    for _ in range(2):
        result = await succession_module.advance_succession(
            receipt.id, conversation_store=store, runner_router=None, peer_message_store=None
        )
        assert result.phase == ("done" if availability == "online" else phase)
    retry.assert_not_called()
    assert not [record for record in caplog.records if record.exc_info or record.levelno >= 40]
    if availability != "online":
        assert runner.posts == []
        wake.assert_not_awaited()
        assert result.error is not None and availability in result.error
        if phase != "moved":
            assert result.questions == [_question_event()]
        assert len([record for record in caplog.records if "parked" in record.message]) == 1
        assert store.get_conversation(old).archived is False
        assert pending_elicitations.count_for(old) == 1
        if availability == "archived":
            resolve.assert_not_awaited()
        store.update_conversation(new, archived=False)
        resolve.return_value = runner
        if phase != "moved":
            pending_elicitations.reset_for_tests()
        result = await succession_module.advance_succession(
            receipt.id, conversation_store=store, runner_router=None, peer_message_store=None
        )
    assert result.phase == "done" and result.error is None
    assert store.get_conversation(old).archived is True
    if phase != "opened":
        wake.assert_awaited_once()
        assert "Postgres or SQLite?" in wake.await_args.args[1]
    assert pending_elicitations.count_for(old) == 0


async def test_succession_retry_that_fails_again_keeps_retrying(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-process retry that fails schedules the next attempt until done."""
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", (0.01, 0.01, 0.01, 0.01))
    monkeypatch.setattr(succession_module, "_retry_attempts", {})
    monkeypatch.setattr(succession_module, "_retry_tasks", {})
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="A")
    runner.release_failures = 3

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200
    assert first.json()["phase"] == "opened"

    receipt = None
    for _ in range(300):
        receipt = store.get_succession(old, new)
        if receipt is not None and receipt.phase == "done":
            break
        await asyncio.sleep(0.02)
    assert receipt is not None and receipt.phase == "done"


async def test_answer_lands_before_move_while_detached_callback_is_outstanding(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    old, new = _create(store), _create(store)
    _create(store, parent=old)
    question = _question_event()
    pending_elicitations.record_publish(old, question)
    # Only the transcript is visible to the resuming server, which has
    # cached the unanswered question and has no local verdict observer.
    await orchestration._persist_elicitation_answer(
        old,
        QUESTION_ID,
        question["params"],
        ElicitationResult.model_validate(
            {"action": "accept", "content": {"Postgres or SQLite?": "SQLite"}}
        ),
        store,
    )
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json()["status"] == "done", response.text
    [notice] = _succession_notices(store, new)
    assert "Postgres or SQLite?" not in notice.data.message
    assert pending_elicitations.snapshot_for(new) == []
    assert not any(card.session_id == new for card in store.list_detached_cards())
    wake.assert_not_awaited()


async def test_opening_retry_reuses_wake_identity_after_lost_phase_write(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old, new = _create(store), _create(store)
    _create(store, parent=old)
    pending_elicitations.record_publish(old, _question_event())
    monkeypatch.setattr(succession_module, "_schedule_retry", lambda *args, **kwargs: None)
    advance = succession_module._advance

    async def fail_opened(receipt, phase, **kwargs):
        if phase == "opened":
            raise ConnectionError("opening wake reached the runner before the phase write")
        return await advance(receipt, phase, **kwargs)

    url = f"/v1/sessions/{old}/succession"
    with monkeypatch.context() as fault:
        # A pre-existing frozen payload can differ from the stripped display notice.
        render = succession_module._opening_text
        fault.setattr(succession_module, "_opening_text", lambda **kw: render(**kw) + " ")
        fault.setattr(succession_module, "_advance", fail_opened)
        first = await client.post(url, json={"target_session_id": new})
    assert first.json()["phase"] == "rekeyed"
    wake.assert_awaited_once()
    monkeypatch.setattr(succession_module, "_session_status_from_cache", lambda *_: "changed")
    second = await client.post(url, json={"target_session_id": new})
    assert second.json()["status"] == "done"
    [notice] = _succession_notices(store, new)
    assert wake.await_count == 2
    keys = {call.kwargs["pending_notice_id"] for call in wake.await_args_list}
    assert len(keys) == 1 and notice.id not in keys
    frozen = wake.await_args_list[0].args[1]
    assert frozen == notice.data.message + " "
    assert [call.args[1] for call in wake.await_args_list] == [frozen] * 2
    completed = store.get_succession(old, new)
    assert completed and completed.opening and completed.opening["text"] == frozen


async def test_succession_resumes_from_opened_without_second_notice(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    """A release failure parks the receipt at ``opened``; resume keeps one notice."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="A")
    pending_elicitations.record_publish(old, _question_event())
    runner.release_failures = 1

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "pending"
    assert first.json()["phase"] == "opened"
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.error is not None
    assert len(_succession_notices(store, new)) == 1
    assert wake.await_count == 1

    second = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert second.status_code == 200
    assert second.json()["status"] == "done"
    assert len(_succession_notices(store, new)) == 1
    assert wake.await_count == 1


async def test_succession_title_clash_is_conflict_and_changes_nothing(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    """A kept child colliding with an existing child of the target is refused."""
    old = _create(store, title="mother")
    child = _create(store, parent=old, title="clashing")
    new = _create(store, title="successor")
    _create(store, parent=new, title="clashing")

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert "title_clash" in response.json()["error"]["message"]
    assert store.get_succession(old, new) is None
    unchanged = store.get_conversation(child)
    assert unchanged is not None
    assert unchanged.parent_conversation_id == old
    old_row = store.get_conversation(old)
    assert old_row is not None and SUCCEEDED_BY_LABEL_KEY not in old_row.labels


async def test_succession_questions_are_stored_before_cards_close(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipt holds the questions before the old card is resolved."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="A")
    pending_elicitations.record_publish(old, _question_event())

    observed: list[list[dict[str, Any]] | None] = []
    real_signal = succession_module._signal_harness_elicitation_resolved_by_id

    def _record_signal(session_id: str, elicitation_id: str) -> None:
        receipt = store.get_succession(old, new)
        observed.append(receipt.questions if receipt is not None else None)
        real_signal(session_id, elicitation_id)

    monkeypatch.setattr(
        succession_module,
        "_signal_harness_elicitation_resolved_by_id",
        _record_signal,
    )

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200
    assert len(observed) == 1 and observed[0] is not None
    [stored] = observed[0]
    assert {key: stored[key] for key in _question_event()} == _question_event()
    assert stored["carried_to"] != QUESTION_ID
    assert pending_elicitations.count_for(old) == 0


@pytest.mark.parametrize("first_status", [204, 202, 503])
@pytest.mark.parametrize("mode", ["answer", "note_only"])
async def test_succession_lists_and_restores_the_pending_child_approval(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    mode: str,
    first_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import child_approvals
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(client, "child-approval-agent")
    old = _create(store, title="mother", agent_id=agent["id"])
    new = _create(store, title="successor", agent_id=agent["id"])
    child = _create(store, parent=old, title="worker", agent_id=agent["id"])
    elicitation_id = "elicit_child_approval"
    source = store.get_conversation(old)
    assert source is not None
    StandingApprovalService(store).change(
        source, "grant", [child_approvals.APPROVAL_KIND], "approval:test"
    )
    monkeypatch.setattr(child_approvals.OfferTicket, "deliver", Mock())
    await child_approvals.publish_request(
        child,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {
                "message": "Run the check?",
                "phase": "pre_tool_use",
                "policy_name": "claude_native_permission",
                "tool_name": "Bash",
                "command": "echo ready",
                "requestedSchema": {},
                "approval_policy_degree": "advise" if mode == "note_only" else "approval",
            },
        },
        store,
    )
    [pending_child] = pending_elicitations.snapshot_for(child)
    assert pending_child["params"]["triage"]["mode"] == mode
    _publish_elicitation_request_to_ancestors(store, child, pending_child)

    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"
    receipt = store.get_succession(old, new)
    assert receipt is not None and receipt.opening is not None
    offer_line = next(
        (line for line in receipt.opening["text"].splitlines() if elicitation_id in line), ""
    )
    assert all(value in offer_line for value in (child, elicitation_id, mode))
    wake.assert_awaited_once()
    assert elicitation_id in wake.await_args.args[1]

    assert receipt.opening["child_approval_offers"] == [
        {"child_session_id": child, "elicitation_id": elicitation_id, "mode": mode}
    ]
    successor = store.get_conversation(new)
    assert successor is not None
    assert child_approvals._inherits_offer(
        successor, old, store, announced_prompt=(child, elicitation_id)
    )
    assert not child_approvals._inherits_offer(
        successor, old, store, announced_prompt=(child, "elicit_unannounced")
    )
    # An old browser may still have a stale copy targeting the child.
    resolve_paths = [f"/v1/sessions/{child}/elicitations/{elicitation_id}/resolve"]
    for segment in (old, new):
        snapshot = await client.get(f"/v1/sessions/{segment}")
        assert snapshot.status_code == 200, snapshot.text
        mirrors = [
            event
            for event in snapshot.json()["pending_elicitations"]
            if event["elicitation_id"] == elicitation_id
        ]
        if segment == old:
            assert not mirrors
            assert pending_elicitations.lookup(elicitation_id, conversation_id=old) is None
            continue
        [mirror] = mirrors
        target = mirror["params"]["target_session_id"]
        assert target == child
        resolve_paths.append(f"/v1/sessions/{target}/elicitations/{elicitation_id}/resolve")
    assert pending_elicitations.count_for(child) == 1
    actions: list[str] = []
    original_post = runner.post

    async def post(path: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json")
        if path == f"/v1/sessions/{child}/events" and body and body["type"] == "approval":
            actions.append(body["data"]["action"])
            return httpx.Response(first_status if len(actions) == 1 else 204)
        return await original_post(path, **kwargs)

    monkeypatch.setattr(runner, "post", post)
    if first_status != 204:
        responses = [
            await client.post(resolve_paths[0], json={"action": "accept"}),
            await client.post(resolve_paths[1], json={"action": "decline"}),
        ]
    else:
        responses = await asyncio.gather(
            *(client.post(path, json={"action": "accept"}) for path in resolve_paths)
        )
    assert all(response.status_code == 202 for response in responses)
    retry = await client.post(resolve_paths[0], json={"action": "decline"})
    assert retry.status_code == 202
    assert actions == (["accept"] if first_status == 204 else ["accept", "accept"])
    state = await client.get(f"/v1/sessions/{child}/elicitations/{elicitation_id}")
    assert state.json() == {"status": "resolved", "approval_action": "accept"}
    for segment in (old, new):
        snapshot = await client.get(f"/v1/sessions/{segment}")
        assert snapshot.json()["pending_elicitations"] == []


@pytest.mark.parametrize(
    "harness", ["claude-native", "codex-native", "pi-native", "antigravity-native"]
)
async def test_ordinary_succession_opening_keeps_question_answered_while_runner_offline(
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
) -> None:
    old, new = (
        store.create_conversation(runner_id=RUNNER_ID, harness_override=harness).id
        for _ in range(2)
    )
    question = _question_event()
    now = int(time.time())
    store.add_detached_card(
        DetachedCard(
            elicitation_id=QUESTION_ID,
            session_id=old,
            kind="question",
            state="pending",
            mirror=False,
            params=question["params"],
            payload={"questions": [{"question": "Postgres or SQLite?"}], "qid": "qq1"},
            grant_key=None,
            verdict=None,
            delivery_text=None,
            created_at=now,
            expires_at=now + 60,
        )
    )
    pending_elicitations.record_publish(old, question)
    runner_online = True
    original_post = runner.post

    async def runner_lookup(*args: Any, **kwargs: Any) -> _FakeRunnerClient | None:
        return runner if runner_online else None

    async def post(url: str, **kwargs: Any) -> httpx.Response:
        nonlocal runner_online
        response = await original_post(url, **kwargs)
        if url == f"/v1/sessions/{old}/succession":
            runner_online = False
        return response

    monkeypatch.setattr(succession_module, "_get_runner_client", runner_lookup)
    monkeypatch.setattr(runner, "post", post)
    await succession_module.commit_succession_move(
        store, old, new, uuid4().hex, reverse_of=False, allow_empty=True
    )
    receipt = store.get_succession(old, new)
    assert receipt is not None
    parked = await succession_module.advance_succession(
        receipt.id, conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert not runner_online and parked.phase == "rekeyed"
    assert parked.questions == [question] and parked.opening is None
    wake.assert_not_awaited()

    store.update_detached_card(
        QUESTION_ID,
        state="answered",
        verdict={"action": "accept", "content": {"Postgres or SQLite?": "SQLite"}},
        delivery_text="[System: answers to your question card #qq1]\nPostgres or SQLite? → SQLite",
    )
    pending_elicitations.resolve(old, QUESTION_ID)
    runner_online = True
    await succession_module.resume_successions_for_runner(
        RUNNER_ID, conversation_store=store, runner_router=None, peer_message_store=None
    )

    finished = store.get_succession(old, new)
    assert finished is not None and finished.phase == "done" and finished.opening is not None
    assert "Postgres or SQLite?" not in finished.opening["text"]
    assert pending_elicitations.snapshot_for(new) == []
    wake.assert_not_awaited()


async def test_succession_undo_flips_links_and_children(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
) -> None:
    """After A→B, calling B→A (with A unarchived) reverses the move."""
    old = _create(store, title="A")
    new = _create(store, title="B")
    child = _create(store, parent=old, title="child")

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200 and first.json()["status"] == "done"

    unarchived = store.update_conversation(old, archived=False)
    assert unarchived is not None

    undo = await client.post(
        f"/v1/sessions/{new}/succession",
        json={"target_session_id": old},
    )
    assert undo.status_code == 200, undo.text
    assert undo.json()["status"] == "done"

    old_row = store.get_conversation(old)
    new_row = store.get_conversation(new)
    assert old_row is not None and new_row is not None
    assert SUCCEEDED_BY_LABEL_KEY not in old_row.labels
    assert old_row.labels[SUCCEEDS_LABEL_KEY] == new
    assert new_row.labels[SUCCEEDED_BY_LABEL_KEY] == old
    assert SUCCEEDS_LABEL_KEY not in new_row.labels
    moved_back = store.get_conversation(child)
    assert moved_back is not None
    assert moved_back.parent_conversation_id == old
    assert moved_back.root_conversation_id == old


async def test_succession_refused_undo_keeps_the_forward_link(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
) -> None:
    """A refused inverse move must leave the forward labels intact."""
    old = _create(store, title="A")
    new = _create(store, title="B")
    _create(store, parent=old, title="child")

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200 and first.json()["status"] == "done"

    undo = await client.post(
        f"/v1/sessions/{new}/succession",
        json={"target_session_id": old},
    )
    assert undo.status_code == 409

    old_row = store.get_conversation(old)
    new_row = store.get_conversation(new)
    assert old_row is not None and old_row.labels[SUCCEEDED_BY_LABEL_KEY] == new
    assert new_row is not None and new_row.labels[SUCCEEDS_LABEL_KEY] == old


async def test_succession_retargets_queued_peer_mail(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    db_uri: str,
) -> None:
    """Queued mail addressed to the old id moves; delivered mail stays."""
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    child = _create(store, parent=old, title="A")
    peer_store = SqlAlchemyPeerMessageStore(db_uri)

    now = int(time.time())
    queued = peer_store.create(
        SessionPeerMessage(
            id="1" * 32,
            sender_session_id=child,
            receiver_session_id=old,
            ref="1" * 32,
            text="for the mother",
            state="queued",
            created_at=now,
            expires_at=now + 3600,
        )
    )
    delivered = peer_store.create(
        SessionPeerMessage(
            id="3" * 32,
            sender_session_id=child,
            receiver_session_id=old,
            ref="3" * 32,
            text="already landed",
            state="delivered",
            created_at=now,
            expires_at=now + 3600,
        )
    )

    response = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "done"

    retargeted = peer_store.get(queued.id)
    assert retargeted is not None
    assert retargeted.receiver_session_id == new
    untouched = peer_store.get(delivered.id)
    assert untouched is not None
    assert untouched.receiver_session_id == old


@pytest.mark.parametrize(
    ("store", "interrupt_capture"),
    [(False, False), (True, False), (True, True)],
    indirect=["store"],
    ids=["single-db", "split-db", "split-db-interrupted"],
)
async def test_succession_reports_only_work_retargeted_in_the_rotation(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    db_uri: str,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_capture: bool,
) -> None:
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    task_id, agent_id = uuid4().hex, uuid4().hex
    automation_labels = {
        SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id,
        SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: "worktree-source-fingerprint",
    }
    old = store.create_conversation(
        title="mother",
        runner_id=RUNNER_ID,
        agent_id=agent_id,
        harness_override="codex-native",
        reasoning_effort="high",
        labels=automation_labels,
    ).id
    _create(store, parent=old, title="child")
    tasks = SqlAlchemyScheduledTaskStore(db_uri, store.conversation_storage_location)

    continuing = tasks.create(
        task_id,
        "Continue",
        "Private automation prompt",
        "FREQ=HOURLY",
        None,
        agent_id,
        "UTC",
        session_mode="continue",
        session_id=old,
        state="paused",
    )
    copying = tasks.create(
        uuid4().hex,
        "Copy",
        "Prompt",
        "FREQ=HOURLY",
        None,
        uuid4().hex,
        "UTC",
        session_id=old,
        source_session_id=old,
    )
    foreign = tasks.create(
        uuid4().hex,
        "Foreign",
        "Prompt",
        "FREQ=HOURLY",
        "other@example.test",
        uuid4().hex,
        "UTC",
        session_mode="continue",
        session_id=old,
    )

    timer = tasks.create(
        uuid4().hex,
        "Timer: recheck",
        "Private timer prompt",
        "FREQ=SECONDLY;INTERVAL=300",
        None,
        agent_id,
        "UTC",
        session_mode="continue",
        session_id=old,
        first_run_at=1_800_000_000,
        kind="timer",
    )
    prepared = await client.post(f"/v1/sessions/{old}/successor")
    assert prepared.status_code == 200, prepared.text
    new = prepared.json()["id"]
    unrelated = tasks.create(
        uuid4().hex,
        "Existing at successor",
        "Prompt",
        "FREQ=DAILY",
        None,
        agent_id,
        "UTC",
        session_mode="continue",
        session_id=new,
    )
    collision_id = "1234abcd"
    followup_key = f"{FOLLOWUP_PREFIX}{collision_id}"
    store.set_labels(
        old,
        {followup_key: encode_followup(FollowUp(collision_id, 1_800_000_000, "check release"))},
    )
    store.set_labels(
        new,
        {
            followup_key: encode_followup(
                FollowUp(collision_id, 1_800_000_100, "existing follow-up")
            )
        },
    )
    runner.moved_timers = [
        {
            "kind": "timer",
            "id": "timer_live",
            "seconds": 90.0,
            "repeat": True,
            "note": "poll runner",
            "due_at": 1_800_000_000.0,
        }
    ]
    # A failed wake must not lose the moved work or repeat the visible opening.
    pending_elicitations.record_publish(old, _question_event())
    wake.side_effect = [False, True]
    path, body = f"/v1/sessions/{old}/succession", {"target_session_id": new}
    if interrupt_capture:
        update = store.update_succession

        def disconnect_before_receipt_write(receipt_id: str, **fields: Any) -> bool:
            if (fields.get("opening") or {}).get("tasks_captured"):
                raise ConnectionError("AP connection lost before recording task moves")
            return update(receipt_id, **fields)

        with monkeypatch.context() as fault:
            fault.setattr(store, "update_succession", disconnect_before_receipt_write)
            interrupted = await client.post(path, json=body)
        assert interrupted.status_code == 200 and interrupted.json()["phase"] == "rekeyed"
        saved = store.get_succession(old, new)
        assert saved is not None and not (saved.opening or {}).get("tasks_captured")
        rebound = tasks.get(continuing.id)
        assert rebound is not None and rebound.session_id == new
        wake.assert_not_awaited()

    first = await client.post(path, json=body)
    assert first.status_code == 200 and first.json()["phase"] == "rekeyed"
    resumed = await client.post(path, json=body)
    assert resumed.status_code == 200 and resumed.json()["status"] == "done"

    old_row = store.get_conversation(old)
    assert old_row is not None and old_row.archived
    moved = tasks.get(continuing.id)
    assert moved is not None
    assert (moved.session_id, moved.state) == (new, "paused")
    successor = store.get_conversation(new)
    assert successor is not None
    assert automation_labels.items() <= successor.labels.items()
    carried_followup_ids = [
        key.removeprefix(FOLLOWUP_PREFIX)
        for key, value in successor.labels.items()
        if key.startswith(FOLLOWUP_PREFIX)
        and (item := decode_followup(value)) is not None
        and item.text == "check release"
    ]
    [carried_followup_id] = carried_followup_ids
    assert carried_followup_id != collision_id
    [opening] = _succession_notices(store, new)
    text = opening.data.message
    assert wake.await_args is not None and wake.await_args.args == (new, text)
    assert (
        "- timer timer_live: every 90s, next 2027-01-15 08:00:00 UTC; "
        f"note: 'poll runner'; target /c/{new}"
    ) in text
    assert text.count("timer_live") == 1
    assert text.count("poll runner") == 1
    assert f"{continuing.id}" in text and "Continue" in text and "FREQ=HOURLY" in text
    assert text.count(continuing.id) == 1
    assert f"{timer.id}" in text and "recheck" in text and "2027-01-15 08:00:00 UTC" in text
    assert text.count(timer.id) == 1
    assert carried_followup_id in text and "check release" in text
    assert text.count(carried_followup_id) == 1
    assert f"/c/{new}" in text
    for omitted in (
        unrelated.id,
        copying.id,
        foreign.id,
        collision_id,
        "existing follow-up",
        "Private automation prompt",
        "Private timer prompt",
    ):
        assert omitted not in text
    copy = tasks.get(copying.id)
    assert copy is not None
    assert (copy.session_id, copy.source_session_id) == (old, old)
    foreign_row = tasks.get(foreign.id)
    assert foreign_row is not None and foreign_row.session_id == old
    moved_timer = tasks.get(timer.id)
    assert moved_timer is not None and moved_timer.session_id == new
    if interrupt_capture:
        from omnigent.db.db_models import SqlPreference, current_workspace_id
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
            _SUCCESSION_MOVE_RECEIPT_OWNER,
        )

        receipt = store.get_succession(old, new)
        assert receipt is not None
        with tasks._session("test_succession_move_cleanup") as session:
            assert (
                session.get(
                    SqlPreference,
                    (current_workspace_id(), _SUCCESSION_MOVE_RECEIPT_OWNER, receipt.id),
                )
                is None
            )


@pytest.mark.parametrize("store", [True], indirect=["store"], ids=["split-db"])
async def test_succession_stale_recovery_worker_keeps_single_carried_list_and_no_snapshot(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db.db_models import SqlPreference, current_workspace_id
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        _SUCCESSION_MOVE_RECEIPT_OWNER,
    )

    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    agent_id = uuid4().hex
    old = store.create_conversation(
        title="mother",
        runner_id=RUNNER_ID,
        agent_id=agent_id,
        harness_override="codex-native",
        reasoning_effort="high",
    ).id
    _create(store, parent=old, title="child")
    tasks = SqlAlchemyScheduledTaskStore(db_uri, store.conversation_storage_location)
    continuing = tasks.create(
        uuid4().hex,
        "Continue",
        "Private automation prompt",
        "FREQ=HOURLY",
        None,
        agent_id,
        "UTC",
        session_mode="continue",
        session_id=old,
        state="paused",
    )
    prepared = await client.post(f"/v1/sessions/{old}/successor")
    assert prepared.status_code == 200, prepared.text
    new = prepared.json()["id"]
    followup_id = "abcd1234"
    store.set_labels(
        old,
        {
            f"{FOLLOWUP_PREFIX}{followup_id}": encode_followup(
                FollowUp(followup_id, 1_800_000_000, "check release")
            )
        },
    )

    update = store.update_succession

    def disconnect_before_receipt_write(receipt_id: str, **fields: Any) -> bool:
        if (fields.get("opening") or {}).get("tasks_captured"):
            raise ConnectionError("AP connection lost before recording task moves")
        return update(receipt_id, **fields)

    with monkeypatch.context() as fault:
        fault.setattr(store, "update_succession", disconnect_before_receipt_write)
        interrupted = await client.post(
            f"/v1/sessions/{old}/succession", json={"target_session_id": new}
        )
    assert interrupted.status_code == 200 and interrupted.json()["phase"] == "rekeyed"
    stale_receipt = store.get_succession(old, new)
    assert stale_receipt is not None
    assert not (stale_receipt.opening or {}).get("tasks_captured")

    def fail_ack(_receipt_id: str) -> None:
        raise ConnectionError("Task DB connection lost before acknowledging snapshot")

    with monkeypatch.context() as fault:
        fault.setattr(tasks, "acknowledge_continued_task_moves", fail_ack)
        with pytest.raises(ConnectionError, match="acknowledging snapshot"):
            succession_module._capture_scheduled_task_moves(stale_receipt, store, tasks)
    after_worker_one = store.get_succession(old, new)
    assert after_worker_one is not None
    assert (after_worker_one.opening or {}).get("tasks_captured") is True
    expected_opening = after_worker_one.opening
    with tasks._session("test_stale_recovery_snapshot_kept") as session:
        assert (
            session.get(
                SqlPreference,
                (current_workspace_id(), _SUCCESSION_MOVE_RECEIPT_OWNER, stale_receipt.id),
            )
            is not None
        )

    second_done = succession_module._capture_scheduled_task_moves(stale_receipt, store, tasks)
    assert second_done.opening == expected_opening
    stored = store.get_succession(old, new)
    assert stored is not None and stored.opening == expected_opening
    carried = (stored.opening or {}).get("carried", [])
    assert [item["id"] for item in carried if item["kind"] == "automation"] == [continuing.id]
    assert [item["id"] for item in carried if item["kind"] == "follow-up"] == [followup_id]
    assert len(carried) == 2
    with tasks._session("test_stale_recovery_no_snapshot") as session:
        assert (
            session.get(
                SqlPreference,
                (current_workspace_id(), _SUCCESSION_MOVE_RECEIPT_OWNER, stale_receipt.id),
            )
            is None
        )

    resumed = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert resumed.status_code == 200 and resumed.json()["status"] == "done"
    [opening] = _succession_notices(store, new)
    assert opening.data.message.count(continuing.id) == 1
    assert opening.data.message.count(followup_id) == 1
    assert runner.posts
    wake.assert_not_awaited()
    with tasks._session("test_stale_recovery_final_no_snapshot") as session:
        assert (
            session.get(
                SqlPreference,
                (current_workspace_id(), _SUCCESSION_MOVE_RECEIPT_OWNER, stale_receipt.id),
            )
            is None
        )


async def test_succession_auth_requires_edit_on_target(
    runtime_init: None,
    db_uri: str,
    tmp_path: Any,
    store: SqlAlchemyConversationStore,
) -> None:
    """A caller with edit on old but only read on the target gets 403."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        peer_message_store=SqlAlchemyPeerMessageStore(db_uri),
    )
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="A")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant("bob@example.com", old, LEVEL_EDIT)
    permissions.grant("bob@example.com", new, LEVEL_READ)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/v1/sessions/{old}/succession",
            json={"target_session_id": new},
            headers={"X-Forwarded-Email": "bob@example.com"},
        )
    assert response.status_code == 403
    assert store.get_succession(old, new) is None
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/v1/sessions/{new}/handover/injection",
            json={"archive_revision": "0"},
            headers={"X-Forwarded-Email": "bob@example.com"},
        )
    assert response.status_code == 403
    unchanged = store.get_conversation(new)
    assert unchanged is not None
    assert INJECTED_REVISION_LABEL_KEY not in unchanged.labels


async def test_succession_undelivered_wake_stays_rekeyed_and_keeps_old_cards(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A carried question whose wake never lands must not close the old card."""
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    latest = _create(store, title="latest")
    _create(store, parent=old, title="A")
    question = _question_event()
    question["params"]["interaction_id"] = "elicit_other_interaction"
    now = int(time.time())
    store.add_detached_card(
        DetachedCard(
            elicitation_id=QUESTION_ID,
            session_id=old,
            kind="question",
            state="pending",
            mirror=False,
            params=question["params"],
            payload={**question["params"]["ask_user_question"], "qid": "qq1"},
            grant_key=None,
            verdict=None,
            delivery_text=None,
            created_at=now,
            expires_at=now + 60,
        )
    )
    pending_elicitations.record_publish(old, question)
    publish = Mock(wraps=session_stream.publish)
    monkeypatch.setattr(session_stream, "publish", publish)
    wake.return_value = False

    first = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert first.status_code == 200
    assert first.json()["phase"] == "rekeyed"
    assert pending_elicitations.count_for(old) == 1

    wake.return_value = True
    second = await client.post(
        f"/v1/sessions/{old}/succession",
        json={"target_session_id": new},
    )
    assert second.json()["status"] == "done"
    assert len(_succession_notices(store, new)) == 1
    assert wake.await_count == 2
    first_key, second_key = [call.kwargs["pending_notice_id"] for call in wake.await_args_list]
    assert first_key == second_key and len(first_key) == 32
    assert pending_elicitations.count_for(old) == 0
    assert any(
        call.args[0] == old
        and call.args[1].get("elicitation_id") == QUESTION_ID
        and call.args[1].get("reason") == "carried"
        for call in publish.call_args_list
    )
    [carried] = pending_elicitations.snapshot_for(new)
    assert carried["elicitation_id"] != QUESTION_ID
    expected_params = ElicitationRequestParams.model_validate(
        {**question["params"], "interaction_id": QUESTION_ID}
    ).model_dump()
    assert carried["params"] == expected_params
    assert (
        sum(
            card.session_id == new and card.state == "pending"
            for card in store.list_detached_cards()
        )
        == 1
    )
    assert wake.await_args is not None
    assert "already open" in wake.await_args.args[1].lower()

    third = await client.post(
        f"/v1/sessions/{new}/succession",
        json={"target_session_id": latest},
    )
    assert third.status_code == 200, third.text
    assert third.json()["status"] == "done"
    assert pending_elicitations.snapshot_for(new) == []
    [carried_again] = pending_elicitations.snapshot_for(latest)
    assert carried_again["elicitation_id"] not in {QUESTION_ID, carried["elicitation_id"]}
    assert carried_again["params"] == expected_params

    submit = {"action": "accept", "content": {"Postgres or SQLite?": "SQLite"}, "revision": 3}
    old_path = f"/v1/sessions/{old}/elicitations/{QUESTION_ID}"
    refused = await client.post(f"{old_path}/resolve", json=submit)
    assert refused.status_code == 409
    assert (await client.get(old_path)).json() == {"status": "resolved", "reason": "carried"}
    delivery = AsyncMock(return_value=True)
    monkeypatch.setattr(routes_hooks, "_deliver_with_retry", delivery)
    final_id = carried_again["elicitation_id"]
    final_path = f"/v1/sessions/{latest}/elicitations/{final_id}/resolve"
    # A stale replica may still have the old prompt indexed after both moves.
    pending_elicitations.record_publish(old, question)
    try:
        assert (await client.get(old_path)).json() == {"status": "resolved", "reason": "carried"}
        replay, ack = await asyncio.gather(
            client.post(f"{old_path}/resolve", json=submit),
            client.post(final_path, json=submit),
        )
        assert replay.status_code == 409, replay.text
        assert not any(
            "SQLite" in str(item.data)
            for item in store.list_items(old, type="message", limit=20).data
        )
    finally:
        pending_elicitations.resolve(old, QUESTION_ID)
    assert ack.status_code == 202, ack.text
    assert ack.json() == {"queued": False, "interaction_id": QUESTION_ID, "revision": 3}
    assert (await client.post(final_path, json=submit)).status_code == 409
    # A legacy client retry without a revision cannot re-forward the detached verdict.
    before_retry = list(runner.posts)
    retry = await client.post(final_path, json={"action": "decline"})
    assert retry.status_code == 202, retry.text
    assert runner.posts == before_retry
    answered = store.list_items(latest, type="message", limit=20)
    assert sum("SQLite" in str(item.data) for item in answered.data) == 1


@pytest.mark.parametrize(
    "succession_app", [{"succession": {"carry_question_cards": False}}], indirect=True
)
async def test_succession_carry_questions_disabled_survives_opening_retry(
    client: httpx.AsyncClient,
    succession_app: FastAPI,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="worker")
    pending_elicitations.record_publish(old, _question_event())
    wake.return_value = False
    path = f"/v1/sessions/{old}/succession"

    response = await client.post(path, json={"target_session_id": new})
    assert response.json()["phase"] == "rekeyed"
    assert pending_elicitations.count_for(old) == 1
    parked = store.get_succession(old, new)
    assert parked is not None and parked.opening is not None
    assert parked.opening["carry_question_cards"] is False

    succession_app.state.succession_carry_question_cards = True
    wake.return_value = True
    response = await client.post(path, json={"target_session_id": new})
    assert response.json()["status"] == "done"
    completed = store.get_succession(old, new)
    assert completed is not None and completed.opening is not None
    assert completed.opening["carry_question_cards"] is False
    assert "ask again" in completed.opening["text"]
    assert "Postgres or SQLite?" in completed.opening["text"]
    assert wake.await_args is not None and "ask again" in wake.await_args.args[1]
    assert pending_elicitations.snapshot_for(old) == []
    assert pending_elicitations.snapshot_for(new) == []
    assert not store.list_detached_cards()


@pytest.mark.parametrize("failure", ["offline", "unreachable", "server_error"])
async def test_child_only_runner_failure_does_not_block_opening(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    child = _create(store, parent=old, title="offline child", runner_id=RUNNER_ID_B)
    child_runner = _FakeRunnerClient()
    child_runner.succession_status = 503

    async def resolve(_id: str, _router: Any, *, conversation: Any) -> Any:
        if conversation.runner_id == RUNNER_ID:
            return runner
        return None if failure == "offline" else child_runner

    if failure == "unreachable":
        monkeypatch.setattr(
            child_runner, "post", AsyncMock(side_effect=httpx.ConnectError("gone"))
        )
    monkeypatch.setattr(succession_module, "_get_runner_client", resolve)
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    pending_elicitations.record_publish(old, _question_event())

    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json()["status"] == "done", response.text
    receipt = store.get_succession(old, new)
    assert receipt.deferred_runners == [{"runner_id": RUNNER_ID_B, "session_ids": [child]}]
    assert len(_succession_notices(store, new)) == 1
    wake.assert_awaited_once()
    assert store.get_conversation(old).archived
    assert any(url.endswith("/succession/release") for url, _ in runner.posts)


@pytest.mark.parametrize("status", ["running", "waiting", "idle", "offline", "unbound"])
async def test_opening_lists_each_child_state(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    if status == "unbound":
        child = store.create_conversation(parent_conversation_id=old, title="worker").id
    else:
        child = _create(store, parent=old, title="worker", runner_id=RUNNER_ID_B)
        store.set_session_live_status(child, status if status != "offline" else "running")

    async def resolve(_id: str, _router: Any, *, conversation: Any) -> Any:
        if conversation.id == child and status in {"offline", "unbound"}:
            return None
        return runner

    monkeypatch.setattr(succession_module, "_get_runner_client", resolve)
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json()["status"] == "done", response.text
    text = store.get_succession(old, new).opening["text"]
    expected = (
        "runner offline — send a message to restart it"
        if status in {"offline", "unbound"}
        else "running"
        if status == "waiting"
        else status
    )
    assert f"- {child}: worker ({expected})" in text


@pytest.mark.parametrize("reason", ["pool_full", "host_load"])
@pytest.mark.parametrize("bound_idle", [False, True])
async def test_succession_opening_preserves_startup_hold_instead_of_runner_offline(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    bound_idle: bool,
) -> None:
    """Queued children must not appear offline or idle during mother handover."""
    from omnigent.server.host_load_queue import LABEL
    from omnigent.server.session_choice import SLOT_LABEL

    old = _create(store, title="mother")
    new = _create(store, title="successor")
    labels = (
        {SLOT_LABEL: "queued@host_a@pool_alpha@1"}
        if reason == "pool_full"
        else {LABEL: "queued@host_a@1"}
    )
    child = store.create_conversation(
        parent_conversation_id=old,
        title="queued",
        runner_id=RUNNER_ID_B if bound_idle else None,
        labels=labels,
    ).id
    if bound_idle:
        store.set_session_live_status(child, "idle")

    async def resolve(_id: str, _router: Any, *, conversation: Any) -> Any:
        if conversation.id == child and not bound_idle:
            return None
        return runner

    monkeypatch.setattr(succession_module, "_get_runner_client", resolve)
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json()["status"] == "done", response.text
    text = store.get_succession(old, new).opening["text"]
    assert "runner offline — send a message to restart it" not in text
    assert f"- {child}: queued (idle)" not in text
    assert f"queued ({reason}" in text
    assert "do not resend" in text


@pytest.mark.parametrize("shared_owner", [False, True])
async def test_non_successor_runner_409_or_shared_owner_is_never_deferred(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
    shared_owner: bool,
) -> None:
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    _create(store, parent=old, title="child", runner_id=RUNNER_ID_B)
    if shared_owner:
        _create(store, title="unrelated state holder", runner_id=RUNNER_ID_B)
    child_runner = _FakeRunnerClient()
    child_runner.succession_status = 503 if shared_owner else 409
    monkeypatch.setattr(
        succession_module,
        "_get_runner_client",
        AsyncMock(
            side_effect=lambda _id, _router, *, conversation: (
                runner if conversation.runner_id == RUNNER_ID else child_runner
            )
        ),
    )
    retry = Mock()
    monkeypatch.setattr(succession_module, "_schedule_retry", retry)
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json()["phase"] == "moved"
    assert not getattr(store.get_succession(old, new), "deferred_runners", None)
    retry.assert_called()
    assert not _succession_notices(store, new)


@pytest.mark.parametrize("trigger", ["connect", "startup"])
async def test_deferred_runner_rekeys_and_releases_after_done(
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
) -> None:
    runner = runners.for_runner(RUNNER_ID_B)
    old = _create(store, title="mother")
    new = _create(store, title="successor")
    child = _create(store, parent=old, title="child", runner_id=RUNNER_ID_B)
    receipt_id = generate_task_id()
    store.reassign_live_children(old, new, receipt_id)
    store.update_succession(
        receipt_id,
        expected_phase="moved",
        phase="done",
        deferred_runners=[{"runner_id": RUNNER_ID_B, "session_ids": [child]}],
    )
    dropped = {"kind": "timer", "id": "late-timer"}
    runner.dropped = [dropped]
    if trigger == "connect":
        await succession_module.resume_successions_for_runner(
            RUNNER_ID_B, conversation_store=store, runner_router=None, peer_message_store=None
        )
    else:
        await succession_module.resume_unfinished_successions(
            conversation_store=store, runner_router=None, peer_message_store=None
        )
    assert [url for url, _ in runner.posts] == [
        f"/v1/sessions/{old}/succession",
        f"/v1/sessions/{new}/succession/release",
    ]
    assert runner.posts[0][1]["moved_ids"] == [child]
    assert set(runner.posts[0][1]["archive_states"]) == {child}
    receipt = store.get_succession_by_id(receipt_id)
    assert not receipt.deferred_runners
    assert receipt.dropped == [dropped]


@pytest.mark.parametrize(
    "phase", ["moved", "rekeyed", "opened", "released", "cards_closed", "archived", "done"]
)
async def test_stale_receipt_is_retired_without_side_effects(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
    phase: str,
) -> None:
    old = _create(store, title="mother")
    new = _create(store, title="first successor")
    other = _create(store, title="actual successor")
    _create(store, parent=old, title="child")
    receipt_id = generate_task_id()
    store.reassign_live_children(old, new, receipt_id)
    store.update_succession(receipt_id, expected_phase="moved", phase=phase)
    store.set_labels(old, {SUCCEEDED_BY_LABEL_KEY: other})
    response = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert response.json() == {"status": "retired", "successor_id": other}
    receipt = store.get_succession_by_id(receipt_id)
    assert receipt.phase == "void" and other in receipt.error
    assert not receipt.deferred_runners
    assert runner.posts == []
    wake.assert_not_awaited()
    assert not store.get_conversation(old).archived


async def test_second_successor_is_conflict(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", ())
    old = _create(store, title="mother")
    new = _create(store, title="first successor")
    other = _create(store, title="second successor")
    _create(store, parent=old, title="child")
    runner.succession_status = 409
    await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    response = await client.post(
        f"/v1/sessions/{old}/succession", json={"target_session_id": other, "allow_empty": True}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_succeeded"
    assert response.json()["error"]["successor_id"] == new
    assert store.get_conversation(old).labels[SUCCEEDED_BY_LABEL_KEY] == new


@pytest.mark.parametrize("change", ["undo", "relaunch", "stale"])
async def test_deferred_runner_revalidates_before_posting(
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    change: str,
) -> None:
    old = _create(store, title="old")
    new = _create(store, title="new")
    child = _create(store, parent=old, runner_id=RUNNER_ID_B)
    store.reassign_live_children(old, new, "forward")
    store.update_succession(
        "forward",
        expected_phase="moved",
        phase="done",
        deferred_runners=[{"runner_id": RUNNER_ID_B, "session_ids": [child]}],
    )
    if change == "undo":
        store.reassign_live_children(new, old, "reverse", reverse_of=True)
    elif change == "relaunch":
        store.set_runner_id(child, RUNNER_ID)
    else:
        store.set_labels(old, {SUCCEEDED_BY_LABEL_KEY: "another-successor"})
    await succession_module.advance_succession(
        "forward", conversation_store=store, runner_router=None, peer_message_store=None
    )
    assert not store.get_succession_by_id("forward").deferred_runners
    assert runner.posts == []


async def test_deferred_online_retry_keeps_dropped_and_releases(
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = runners.for_runner(RUNNER_ID_B)
    old = _create(store, title="old")
    new = _create(store, title="new")
    child = _create(store, parent=old, runner_id=RUNNER_ID_B)
    store.reassign_live_children(old, new, "retry-late")
    store.update_succession(
        "retry-late",
        expected_phase="moved",
        phase="done",
        deferred_runners=[{"runner_id": RUNNER_ID_B, "session_ids": [child]}],
    )
    runner.dropped = [{"kind": "timer", "id": "one-shot"}]
    runner.moved_timers = [{"kind": "timer", "id": "timer_moved", "seconds": 60.0}]
    runner.release_failures = 1
    monkeypatch.setattr(succession_module, "_RETRY_BACKOFFS_S", (0.01,))
    await succession_module.advance_succession(
        "retry-late", conversation_store=store, runner_router=None, peer_message_store=None
    )
    from tests._helpers.polling import poll_until_async

    await poll_until_async(
        lambda: not store.get_succession_by_id("retry-late").deferred_runners,
        timeout_s=3,
        interval_s=0.02,
    )
    assert store.get_succession_by_id("retry-late").dropped == [
        *runner.dropped,
        {**runner.moved_timers[0], "moved": True},
    ]
    assert len(runner.posts) == 4


async def test_late_opening_reports_rotation_time(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _create(store, title="old")
    new = _create(store, title="new")
    _create(store, parent=old)
    store.reassign_live_children(old, new, "late")
    store.update_succession("late", expected_phase="moved", created_at=0)
    monkeypatch.setattr(succession_module, "now_epoch", lambda: 601)
    result = await client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
    assert result.json()["status"] == "done"
    opening = store.get_succession_by_id("late").opening["text"]
    assert opening.startswith("Delivered late: rotation at 1970-01-01 00:00:00 UTC.")


async def test_concurrent_same_pair_resumes_one_receipt(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from threading import Barrier, Lock

    old = _create(store, title="old")
    new = _create(store, title="new")
    _create(store, parent=old, title="child")
    read = SqlAlchemyConversationStore.get_succession
    barrier = Barrier(2)
    gate = Lock()
    initial_reads = 0

    def concurrent_read(self: SqlAlchemyConversationStore, old_id: str, new_id: str) -> Any:
        nonlocal initial_reads
        result = read(self, old_id, new_id)
        with gate:
            wait = (old_id, new_id) == (old, new) and result is None and initial_reads < 2
            if wait:
                initial_reads += 1
        if wait:
            barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_succession", concurrent_read)
    responses = await asyncio.gather(
        *[
            client.post(f"/v1/sessions/{old}/succession", json={"target_session_id": new})
            for _ in range(2)
        ]
    )
    assert [response.status_code for response in responses] == [200, 200]
    assert all(response.json()["status"] == "done" for response in responses)
    assert len({response.json()["receipt_id"] for response in responses}) == 1
    assert len(_succession_notices(store, new)) == 1


@pytest.mark.parametrize("trigger", ["connect", "startup"])
async def test_deferred_recovery_scans_past_offline_backlog(
    store: SqlAlchemyConversationStore,
    runners: _FakeRunnerPool,
    db_uri: str,
    trigger: str,
) -> None:
    import json

    import sqlalchemy as sa

    from omnigent.db.db_models import SqlSessionSuccession

    old = _create(store, title="old")
    new = _create(store, title="new")
    child = _create(store, parent=old, runner_id=RUNNER_ID_B)
    store.reassign_live_children(old, new, "after-backlog")
    store.update_succession(
        "after-backlog",
        expected_phase="moved",
        phase="done",
        deferred_runners=[{"runner_id": RUNNER_ID_B, "session_ids": [child]}],
    )
    engine = sa.create_engine(db_uri)
    try:
        with engine.begin() as conn:
            conn.execute(
                SqlSessionSuccession.__table__.insert(),
                [
                    {
                        "id": f"backlog-{i}",
                        "old_id": uuid4().hex,
                        "new_id": uuid4().hex,
                        "phase": "done",
                        "direct_ids": "[]",
                        "moved_ids": "[]",
                        "created_at": 0,
                        "updated_at": 0,
                        "deferred_runners": json.dumps(
                            [{"runner_id": "offline", "session_ids": [uuid4().hex]}]
                        ),
                    }
                    for i in range(100)
                ],
            )
        if trigger == "connect":
            await succession_module.resume_successions_for_runner(
                RUNNER_ID_B, conversation_store=store, runner_router=None, peer_message_store=None
            )
        else:
            await succession_module.resume_unfinished_successions(
                conversation_store=store, runner_router=None, peer_message_store=None
            )
        assert not store.get_succession_by_id("after-backlog").deferred_runners
        assert len(runners.for_runner(RUNNER_ID_B).posts) == 2
    finally:
        engine.dispose()


async def test_successor_allowed_after_agent_blocked_on_project(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    db_uri: str,
) -> None:
    """Scenario 8: rotating a running session succeeds even after its agent is blocked."""
    blocked_agent = "a" * 32
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        "d" * 32,
        "RotateProj",
        None,
        config={"blocked_agents": {"*": [blocked_agent]}},
    )
    old = store.create_conversation(
        agent_id=blocked_agent,
        project_id=project.id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
        reasoning_effort="high",
    ).id
    note = await client.post(
        f"/v1/sessions/{old}/handover",
        json={"handover": "Continue after block.", "rotate": True},
    )
    assert note.status_code == 200, note.text
    created = await client.post(f"/v1/sessions/{old}/successor")
    assert created.status_code == 200, created.text
    successor = store.get_conversation(created.json()["id"])
    assert successor is not None and successor.agent_id == blocked_agent


@pytest.mark.parametrize("while_waiting", ["released", "permission_downgraded", "still_busy"])
async def test_successor_host_admission(
    runtime_init: None,
    store: SqlAlchemyConversationStore,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    while_waiting: str,
) -> None:
    host_id = "1" * 32
    member = "member@example.com"
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(host_id, "test-host", RESERVED_USER_LOCAL)
    source = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        host_id=host_id,
        workspace="/opt/work/omnigent/fork/tree",
        harness_override="claude-native",
        reasoning_effort="high",
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(member, source.id, LEVEL_EDIT)
    monkeypatch.setattr(permissions, "_resolve_cache_clock", lambda: 0.0)
    assert permissions.resolve_access(member, source.id).user_grant_level == LEVEL_EDIT
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=permissions,
    )
    lease = host_store.acquire_worktree_admission(host_id, required=True)
    assert lease is not None
    acquire = HostStore.acquire_worktree_admission
    conflicts = 0

    def acquire_with_contention(hosts: HostStore, target_host: str, **kwargs: Any) -> str | None:
        nonlocal conflicts
        try:
            return acquire(hosts, target_host, **kwargs)
        except OmnigentError:
            conflicts += 1
            assert target_host == host_id
            if while_waiting == "permission_downgraded":
                SqlAlchemyPermissionStore(db_uri).grant(member, source.id, LEVEL_READ)
            if while_waiting != "still_busy":
                assert host_store.release_cli_retention(host_id, lease)
            raise

    monkeypatch.setattr(HostStore, "acquire_worktree_admission", acquire_with_contention)
    if while_waiting == "still_busy":
        clock = iter([0.0, 0.25, 5.0])
        monkeypatch.setattr(orchestration, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    path = f"/v1/sessions/{source.id}/successor"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Forwarded-Email": member},
        ) as client:
            prepared = await client.post(path)
            if while_waiting == "released":
                assert prepared.status_code == 200, prepared.text
                repeated = await client.post(path)
                assert repeated.status_code == 200, repeated.text
                assert repeated.json() == prepared.json()
                return
    finally:
        host_store.release_cli_retention(host_id, lease)

    if while_waiting == "permission_downgraded":
        assert prepared.status_code == 403, prepared.text
    else:
        assert conflicts == 2
        assert prepared.status_code == 409, prepared.text
        assert prepared.json()["error"]["code"] == "conflict"
        assert prepared.json()["error"]["reason"] == "host_admission_busy"
        assert f"session={source.id} reason=host_admission_busy" in caplog.text
    current = store.get_conversation(source.id)
    assert current is not None and ROTATION_SUCCESSOR_LABEL_KEY not in current.labels


async def test_successor_refusal_exposes_store_reason(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
        reasoning_effort="high",
    )
    store.update_conversation(source.id, archived=True)
    response = await client.post(f"/v1/sessions/{source.id}/successor")
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"
    assert response.json()["error"]["reason"] == "archived"
    assert f"session={source.id} reason=archived" in caplog.text


async def test_board_succession_refuses_a_resumed_source_without_moving_children(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
) -> None:
    old, new = _create(store), _create(store)
    child = _create(store, parent=old, title="Worker")
    store.set_session_live_status(old, "running")
    headers = {"X-Omnigent-If-Stopped": "1"}
    response = await client.post(f"/v1/sessions/{old}/successor", headers=headers)
    assert response.status_code == 409
    response = await client.post(
        f"/v1/sessions/{old}/succession",
        headers=headers,
        json={"target_session_id": new, "allow_empty": True, "extractive_handover": True},
    )
    assert response.status_code == 409
    assert store.get_succession(old, new) is None
    original = store.get_conversation(old)
    worker = store.get_conversation(child)
    assert original and not original.archived and SUCCEEDED_BY_LABEL_KEY not in original.labels
    assert worker and worker.parent_conversation_id == old


async def test_extractive_handover_synthesizes_digest_and_preserves_explicit_note(
    client: httpx.AsyncClient,
    succession_app: FastAPI,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    wake: AsyncMock,
) -> None:
    del runner
    agent_id = "a" * 32
    old = store.create_conversation(
        title="Stopped auth refactor",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        workspace="/opt/work/omnigent/fork/wt-auth",
        git_branch="feature/auth-retry",
        harness_override="claude-native",
    )
    store.set_session_todos(
        old.id,
        [
            {"content": "Fix refresh race", "status": "in_progress", "activeForm": "Fixing"},
            {"content": "Done step", "status": "completed", "activeForm": "Done"},
        ],
    )
    store.append(
        old.id,
        [
            NewConversationItem(
                type="message",
                response_id="u1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Debug the token refresh loop."}],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="a1",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    content=[{"type": "output_text", "text": "Found lock ordering bug in cache."}],
                ),
            ),
        ],
    )
    target = store.create_conversation(
        title="Successor",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        workspace="/opt/work/omnigent/fork/wt-auth",
        harness_override="claude-native",
    )

    resp = await client.post(
        f"/v1/sessions/{old.id}/succession",
        json={
            "target_session_id": target.id,
            "allow_empty": True,
            "extractive_handover": True,
        },
    )
    assert resp.status_code == 200, resp.text
    updated_old = store.get_conversation(old.id)
    assert updated_old is not None and updated_old.labels.get(HANDOVER_ITEM_LABEL_KEY)
    assert wake.await_count == 1
    opening = wake.await_args.kwargs.get("text") or wake.await_args.args[-1]
    assert "Stopped auth refactor" in opening
    assert "Fix refresh race" in opening
    assert "Done step" not in opening
    assert "Found lock ordering bug in cache." in opening

    # Explicit handover item already present must not be overwritten.
    old_explicit = store.create_conversation(
        title="Explicit handover session",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    explicit_items = store.append(
        old_explicit.id,
        [
            NewConversationItem(
                type="message",
                response_id="h-explicit",
                data=MessageData(
                    role="assistant",
                    agent="example-agent",
                    is_handover_note=True,
                    content=[{"type": "output_text", "text": "EXPLICIT_KEEP_TEXT"}],
                ),
            )
        ],
    )
    store.set_labels(old_explicit.id, {HANDOVER_ITEM_LABEL_KEY: explicit_items[0].id})
    target_2 = store.create_conversation(
        title="Successor 2",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    wake.reset_mock()
    resp_2 = await client.post(
        f"/v1/sessions/{old_explicit.id}/succession",
        json={
            "target_session_id": target_2.id,
            "allow_empty": True,
            "extractive_handover": True,
        },
    )
    assert resp_2.status_code == 200, resp_2.text
    preserved = store.get_conversation(old_explicit.id)
    assert preserved is not None
    assert preserved.labels.get(HANDOVER_ITEM_LABEL_KEY) == explicit_items[0].id
    assert wake.await_count == 1
    opening_2 = wake.await_args.kwargs.get("text") or wake.await_args.args[-1]
    assert "EXPLICIT_KEEP_TEXT" in opening_2

    # Refused succession (already_succeeded -> 409) and noop child move must not mutate transcript.
    third = store.create_conversation(
        title="Successor 3",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    unhandover = store.create_conversation(
        title="Unmoved root",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    # Mark already succeeded by pointing unhandover -> target_2.
    res_ok = await client.post(
        f"/v1/sessions/{unhandover.id}/succession",
        json={"target_session_id": target_2.id, "allow_empty": True},
    )
    assert res_ok.status_code == 200
    before_items = len(store.list_items(unhandover.id, limit=50).data)
    res_409 = await client.post(
        f"/v1/sessions/{unhandover.id}/succession",
        json={
            "target_session_id": third.id,
            "allow_empty": True,
            "extractive_handover": True,
        },
    )
    assert res_409.status_code == 409
    assert len(store.list_items(unhandover.id, limit=50).data) == before_items
    assert not (store.get_conversation(unhandover.id).labels or {}).get(HANDOVER_ITEM_LABEL_KEY)

    child_noop = store.create_conversation(
        title="Child noop",
        agent_id=agent_id,
        parent_conversation_id=old.id,
        harness_override="claude-native",
    )
    res_noop = await client.post(
        f"/v1/sessions/{child_noop.id}/succession",
        json={
            "target_session_id": third.id,
            "allow_empty": True,
            "extractive_handover": True,
        },
    )
    assert res_noop.status_code == 200
    assert res_noop.json()["status"] == "noop"
    assert store.list_items(child_noop.id, limit=50).data == []

    # Concurrent explicit handover winning during digest generation is preserved by atomic claim.
    race_old = store.create_conversation(
        title="Race handover",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    race_target = store.create_conversation(
        title="Race successor",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    from omnigent.server import session_succession as ss_mod

    real_digest = ss_mod.build_extractive_handover_digest
    winner_id = ["explicit-winner-id"]

    def racing_digest(conv_store, conv):
        out = real_digest(conv_store, conv)
        if conv.id == race_old.id:
            conv_store.insert_label_if_absent(race_old.id, HANDOVER_ITEM_LABEL_KEY, winner_id[0])
        return out

    with patch.object(ss_mod, "build_extractive_handover_digest", racing_digest):
        res_race = await client.post(
            f"/v1/sessions/{race_old.id}/succession",
            json={
                "target_session_id": race_target.id,
                "allow_empty": True,
                "extractive_handover": True,
            },
        )
    assert res_race.status_code == 200, res_race.text
    raced = store.get_conversation(race_old.id)
    assert raced is not None
    assert raced.labels.get(HANDOVER_ITEM_LABEL_KEY) == winner_id[0]
    assert [
        item
        for item in store.list_items(race_old.id, limit=50).data
        if getattr(item.data, "is_handover_note", False)
    ] == []

    # R2-7b: crash between commit_succession_move and HTTP ensure_extractive_handover_item
    # still generates the extractive handover in _phase_open upon receipt resume.
    crash_old = store.create_conversation(
        title="Crash recovery old",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    store.append(
        crash_old.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-u1",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Inspect the recovery marker."}],
                ),
            )
        ],
    )
    crash_target = store.create_conversation(
        title="Crash recovery target",
        agent_id=agent_id,
        runner_id=RUNNER_ID,
        harness_override="claude-native",
    )
    crash_receipt_id = uuid4().hex
    await ss_mod.commit_succession_move(
        store,
        crash_old.id,
        crash_target.id,
        crash_receipt_id,
        reverse_of=False,
        allow_empty=True,
        extractive_handover=True,
    )
    committed_old = store.get_conversation(crash_old.id)
    assert committed_old is not None
    assert committed_old.labels.get(EXTRACTIVE_HANDOVER_REQUESTED_LABEL_KEY) == crash_receipt_id
    assert not committed_old.labels.get(HANDOVER_ITEM_LABEL_KEY)

    wake.reset_mock()
    resumed = await ss_mod.advance_succession(
        crash_receipt_id,
        conversation_store=store,
        runner_router=succession_app.state.runner_router,
        peer_message_store=succession_app.state.peer_message_store,
    )
    assert resumed.phase == "done"
    after_resume_old = store.get_conversation(crash_old.id)
    assert after_resume_old is not None
    assert after_resume_old.labels.get(HANDOVER_ITEM_LABEL_KEY)
    opening_items = store.list_items(crash_target.id, limit=50).data
    assert any(
        "Inspect the recovery marker." in getattr(item.data, "message", "")
        for item in opening_items
    )
    assert wake.await_count == 1


@pytest.mark.asyncio
async def test_successor_preserves_effort_source_and_rotates_unknown_after_catalog_sync(
    succession_app: FastAPI,
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    runner: _FakeRunnerClient,
    db_uri: str,
) -> None:
    from omnigent.stores.host_model_catalog_cache_store import HostModelCatalogCacheStore
    from omnigent.util.reasoning_effort import EFFORT_SOURCE_LABEL_KEY

    # 1. Successor preserves effort and records inherited source across native label reset.
    src_ok = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="codex-native",
        model_override="gpt-5.4",
        reasoning_effort="xhigh",
    )
    ok_resp = await client.post(f"/v1/sessions/{src_ok.id}/successor")
    assert ok_resp.status_code == 200, ok_resp.text
    succ_ok = store.get_conversation(ok_resp.json()["id"])
    assert succ_ok is not None
    assert succ_ok.reasoning_effort == "xhigh"
    assert succ_ok.labels.get(EFFORT_SOURCE_LABEL_KEY) == "inherited"

    # 2. Legacy effortless source (no EFFORT_SOURCE_LABEL_KEY) rotates cleanly without refusal.
    src_legacy = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="codex-native",
        model_override="gpt-5.4",
        reasoning_effort=None,
    )
    legacy_resp = await client.post(f"/v1/sessions/{src_legacy.id}/successor")
    assert legacy_resp.status_code == 200, legacy_resp.text
    succ_legacy = store.get_conversation(legacy_resp.json()["id"])
    assert succ_legacy is not None
    assert succ_legacy.reasoning_effort is None
    assert EFFORT_SOURCE_LABEL_KEY not in succ_legacy.labels

    # 3. Unknown-sourced pi session keeps rotating even after catalog syncs effort levels.
    host_id = "b" * 32
    HostStore(db_uri).upsert_on_connect(host_id, "test-host", RESERVED_USER_LOCAL)
    src_pi = store.create_conversation(
        agent_id="a" * 32,
        host_id=host_id,
        workspace="/opt/work/sample-app/tree",
        runner_id=RUNNER_ID,
        harness_override="pi",
        model_override="custom-pi-model",
        reasoning_effort=None,
        labels={
            **ConfirmedPermissionState("plan", 3, "ready").labels("pi"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    pi_hop1 = await client.post(f"/v1/sessions/{src_pi.id}/successor")
    assert pi_hop1.status_code == 200, pi_hop1.text
    succ_pi1 = store.get_conversation(pi_hop1.json()["id"])
    assert succ_pi1 is not None
    assert succ_pi1.reasoning_effort is None
    assert succ_pi1.labels.get(EFFORT_SOURCE_LABEL_KEY) == "unknown"

    catalogs = HostModelCatalogCacheStore(db_uri)
    catalogs.upsert(
        host_id,
        "pi",
        [{"id": "custom-pi-model", "efforts": ["low", "high"]}],
        int(time.time()),
    )
    succession_app.state.host_model_catalog_cache_store = catalogs
    if succ_pi1.runner_id is None:
        store.set_runner_id(succ_pi1.id, RUNNER_ID)
    pi_hop2 = await client.post(f"/v1/sessions/{succ_pi1.id}/successor")
    assert pi_hop2.status_code == 200, pi_hop2.text
    succ_pi2 = store.get_conversation(pi_hop2.json()["id"])
    assert succ_pi2 is not None
    assert succ_pi2.reasoning_effort is None
    assert succ_pi2.labels.get(EFFORT_SOURCE_LABEL_KEY) == "unknown"

    # 4. AG O mode passes without reasoning_effort and records allowlist source.
    src_ag_o = store.create_conversation(
        agent_id="a" * 32,
        runner_id=RUNNER_ID,
        harness_override="antigravity-native",
        model_override="gemini-pro-orchestrator-neon",
        reasoning_effort=None,
        labels={
            **ConfirmedPermissionState("plan", 3, "ready").labels("antigravity-native"),
            PERMISSION_CAPABILITY_LABEL_KEY: PERMISSION_CAPABILITY_VALUE,
        },
    )
    ag_o_resp = await client.post(f"/v1/sessions/{src_ag_o.id}/successor")
    assert ag_o_resp.status_code == 200, ag_o_resp.text
    succ_ag_o = store.get_conversation(ag_o_resp.json()["id"])
    assert succ_ag_o is not None
    assert succ_ag_o.reasoning_effort is None
    assert succ_ag_o.labels.get(EFFORT_SOURCE_LABEL_KEY) == "allowlist"
