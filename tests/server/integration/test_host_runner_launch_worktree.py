"""
Integration tests for git worktree creation on the dedicated per-session
bind endpoint ``POST /v1/hosts/{host_id}/runners`` (``launch_runner``).

This is the endpoint the fork-resume flow uses to bind an already-existing
(unbound) session to a host + directory. Unlike ``POST /v1/sessions`` —
which creates the worktree before the conversation row exists —
``launch_runner`` operates on a row that already exists, so it must create
the worktree at bind time and roll it back if the bind/launch fails.

Drives the endpoint through the full app and a fake host that auto-replies
to the host control frames (``host.stat`` for workspace validation,
``host.create_worktree``, ``host.launch_runner``, and
``host.remove_worktree`` for rollback). See designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.entities import ProjectHostBinding, ProjectHostEntry
from omnigent.host.frames import (
    HostCreateWorktreeFrame,
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostListWorktreesFrame,
    HostRemoveWorktreeFrame,
    HostStatFrame,
    decode_host_frame,
)
from omnigent.host.git_worktree import _resolve_worktree_path
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.host_registry import HostConnection
from omnigent.server.routes import hosts as hosts_routes
from omnigent.server.sharing_settings import SiblingSessionDestinations
from omnigent.server.user_preferences_store import SqlAlchemyUserPreferencesStore
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import (
    ARCHIVE_REMOVED_WORKTREE_LABEL_KEY,
    ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY,
    worktree_admission_fingerprint,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_repository_store.sqlalchemy_store import (
    SqlAlchemyProjectRepositoryStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.budgets import budget
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_HOST_ID = "51dc949aba31e24ca8f047d6fba31a0d"
_SOURCE_REPO = "/opt/work/myrepo"
_ENTRY = "/opt/work/entry"
_CHECKOUT = "/opt/work/entry/fork/omnigent"
_PROJECT_ID = "f0e1d2c3b4a5968778695a4b3c2d1e0f"


class _ProjectDirs:
    """In-memory project entries and bindings for ``launch_runner`` tests."""

    def __init__(
        self,
        *,
        entries: list[tuple[str, str]] = (),
        bindings: list[tuple[str, str]] = (),
    ) -> None:
        self._entries = list(entries)
        self._bindings = list(bindings)

    def list_entries(self, project_id: str) -> list[ProjectHostEntry]:
        """Return the project's ``(host_id, workspace)`` entries."""
        return [
            ProjectHostEntry(project_id, host_id, workspace, 1)
            for host_id, workspace in self._entries
        ]

    def list_by_project(self, project_id: str) -> list[ProjectHostBinding]:
        """Return the project's primary bindings."""
        return [
            ProjectHostBinding(
                f"{project_id}-{host_id}",
                project_id,
                host_id,
                "primary",
                "repo",
                workspace,
                1,
                1,
                is_primary=True,
            )
            for host_id, workspace in self._bindings
        ]


async def _project_session(client: httpx.AsyncClient, db_uri: str) -> str:
    """Create an unbound session filed under a project (no host, no workspace).

    :param client: The test HTTP client.
    :param db_uri: DB URI for the conversation store.
    :returns: The new session id.
    """
    agent = await create_test_agent(client, name="entry-launch-agent")
    conv = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=agent["id"], project_id=_PROJECT_ID
    )
    return conv.id


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """FastAPI app wired WITH ``host_store`` so ``launch_runner`` can
    resolve host ownership and launch a runner.

    Overrides the shared ``app`` fixture (which passes
    ``host_store=None`` and so can't run the dedicated launch endpoint).
    The shared ``client`` fixture depends on this ``app``.

    :param runtime_init: Initializes the runtime + mock LLM.
    :param db_uri: SQLite database URI.
    :param tmp_path: Pytest temp dir for artifacts and cache.
    :returns: A configured FastAPI app with host routes mounted.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        host_store=HostStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "sibling_sessions"}),
        project_store=SqlAlchemyProjectStore(db_uri),
    )


@pytest.fixture()
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """Auth-enabled twin of ``app``: same stores plus header auth.

    Overrides the shared conftest ``auth_app`` (which wires no ``host_store``
    and so cannot run ``launch_runner``) for this module. The shared
    ``auth_client`` fixture then serves this app.
    """
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        host_store=HostStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )


class _FakeWebSocket:
    """Minimal WebSocket stand-in (the registry only enqueues)."""

    async def send_text(self, data: str) -> None:
        """No-op send — frames flow through the outbound queue.

        :param data: JSON-encoded frame text (ignored).
        """


@dataclass
class _HostCapture:
    """
    Frames a fake host received during one ``launch_runner`` call.

    :param create: ``host.create_worktree`` frames received.
    :param launch: ``host.launch_runner`` frames received.
    :param remove: ``host.remove_worktree`` frames received (a non-empty
        list proves the rollback path fired).
    """

    create: list[HostCreateWorktreeFrame] = field(default_factory=list)
    launch: list[HostLaunchRunnerFrame] = field(default_factory=list)
    remove: list[HostRemoveWorktreeFrame] = field(default_factory=list)
    create_started: asyncio.Event = field(default_factory=asyncio.Event)
    remove_started: asyncio.Event = field(default_factory=asyncio.Event)


# register(*, create_status=, create_error=, launch_status=) -> _HostCapture
RegisterHost = Callable[..., _HostCapture]


@pytest_asyncio.fixture()
async def register_host(
    app: FastAPI,
    db_uri: str,
) -> AsyncIterator[RegisterHost]:
    """Yield a factory that registers a fake host with a replying drain.

    The drain answers ``host.stat`` (workspace validation passes),
    ``host.create_worktree``, ``host.launch_runner``, and
    ``host.remove_worktree`` — capturing each into a :class:`_HostCapture`.
    Every drain is poisoned and awaited at teardown so no background task
    leaks into the next test's event loop.

    :param app: App whose ``host_registry`` to register into.
    :param db_uri: DB URI so the ``host_id`` FK target row exists.
    :returns: Async iterator yielding a ``register`` factory. Kwargs:
        ``create_status`` (``"ok"``/``"failed"``), ``create_error``
        (host failure detail), ``launch_status``
        (``"launched"``/``"failed"``), ``owner`` (the host's owner, so an
        auth-enabled test can own it; defaults to
        ``RESERVED_USER_LOCAL``), and ``app_override`` (register into that
        app's registry instead of the fixture's). Returns the
        :class:`_HostCapture` accumulating frames the host received.
    """
    conns: list[HostConnection] = []
    resolver_tasks: list[asyncio.Task[None]] = []

    def _register(
        *,
        create_status: str = "ok",
        create_error: str | None = None,
        create_gate: asyncio.Event | None = None,
        launch_status: str = "launched",
        stat_fails_for: Callable[[str], bool] | None = None,
        workspace: str | None = None,
        existing_branch: str | None = None,
        existing_root: str | None = None,
        owner: str = RESERVED_USER_LOCAL,
        app_override: FastAPI | None = None,
    ) -> _HostCapture:
        target_app = app_override if app_override is not None else app
        HostStore(db_uri).upsert_on_connect(_HOST_ID, "wt-host", owner)
        conn = target_app.state.host_registry.register(
            host_id=_HOST_ID,
            ws=_FakeWebSocket(),  # type: ignore[arg-type] — duck-typed
            hello=HostHelloFrame(
                version="0.1.0-test",
                frame_protocol_version=1,
                name="wt-host",
                capabilities=["worktree_archive_content_v1"] if existing_branch else [],
            ),
            owner=owner,
        )
        cap = _HostCapture()

        async def _resolve_create(
            frame: HostCreateWorktreeFrame,
            future: asyncio.Future[dict[str, object]],
        ) -> None:
            if create_gate is not None:
                await create_gate.wait()
            if future.done():
                return
            if create_status == "ok":
                repo_root = frame.repo_path
                if repo_root != _SOURCE_REPO and repo_root.startswith(f"{_SOURCE_REPO}/"):
                    # A launch into a checkout subdirectory still nests the
                    # worktree beside the checkout root, like the real host.
                    repo_root = _SOURCE_REPO
                worktree_path = str(
                    _resolve_worktree_path(
                        repo_root,
                        frame.branch_name,
                        path_template=frame.path_template,
                        entry=frame.entry,
                    )[0]
                )
                future.set_result(
                    {
                        "status": "ok",
                        "worktree_path": worktree_path,
                        "workspace": workspace,
                        "branch": frame.branch_name,
                        "error": None,
                    }
                )
            else:
                future.set_result(
                    {
                        "status": "failed",
                        "worktree_path": None,
                        "branch": None,
                        "error": create_error,
                    }
                )

        async def _drain() -> None:
            """Answer stat/create/launch/remove frames; capture them."""
            while True:
                frame_text = await conn.outbound_queue.get()
                if frame_text is None:
                    return
                frame = decode_host_frame(frame_text.data)
                if isinstance(frame, HostStatFrame):
                    fut = conn.pending_stats.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        if stat_fails_for is not None and stat_fails_for(frame.path):
                            fut.set_result(
                                {
                                    "status": "failed",
                                    "exists": False,
                                    "type": None,
                                    "canonical_path": None,
                                    "error": "stat failed",
                                }
                            )
                        else:
                            fut.set_result(
                                {
                                    "status": "ok",
                                    "exists": True,
                                    "type": "directory",
                                    "canonical_path": frame.path,
                                    "error": None,
                                }
                            )
                elif isinstance(frame, HostCreateWorktreeFrame):
                    cap.create.append(frame)
                    cap.create_started.set()
                    fut = conn.pending_create_worktrees.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        resolver_tasks.append(asyncio.create_task(_resolve_create(frame, fut)))
                elif isinstance(frame, HostListWorktreesFrame):
                    fut = conn.pending_list_worktrees.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(
                            {
                                "status": "ok",
                                "worktrees": [
                                    {
                                        "path": existing_root or frame.repo_path,
                                        "branch": existing_branch,
                                        "is_main": False,
                                        "detached": False,
                                    }
                                ],
                            }
                        )
                elif isinstance(frame, HostLaunchRunnerFrame):
                    cap.launch.append(frame)
                    fut = conn.pending_launches.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(
                            {
                                "status": launch_status,
                                "runner_id": (
                                    "runner_from_host" if launch_status == "launched" else None
                                ),
                                "error": None if launch_status == "launched" else "boom",
                            }
                        )
                elif isinstance(frame, HostRemoveWorktreeFrame):
                    cap.remove.append(frame)
                    cap.remove_started.set()
                    fut = conn.pending_remove_worktrees.pop(frame.request_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result({"status": "ok", "error": None})

        conn._drain_task_for_test = asyncio.create_task(_drain())  # type: ignore[attr-defined]
        conns.append(conn)
        return cap

    yield _register

    for conn in conns:
        conn.outbound_queue.put_nowait(None)
        task = conn._drain_task_for_test  # type: ignore[attr-defined]
        with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=budget(1.0))
        if not task.done():
            task.cancel()
    for task in resolver_tasks:
        task.cancel()
    if resolver_tasks:
        await asyncio.gather(*resolver_tasks, return_exceptions=True)


async def _bare_session(client: httpx.AsyncClient, name: str, *, user: str | None = None) -> str:
    """Create an unbound session (agent only, no host/workspace).

    :param client: The test HTTP client.
    :param name: Agent name to create.
    :param user: Optional authenticated identity for both requests; its
        ``X-Forwarded-Email`` header is sent when set.
    :returns: The new session id.
    """
    agent = await create_test_agent(client, name=name, user=user)
    headers = {"X-Forwarded-Email": user} if user is not None else None
    resp = await client.post("/v1/sessions", json={"agent_id": agent["id"]}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _launch(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    workspace: str = _SOURCE_REPO,
    git: dict[str, object] | None = None,
    user: str | None = None,
) -> httpx.Response:
    """POST the dedicated per-session bind+launch endpoint.

    :param client: The test HTTP client.
    :param session_id: Existing session to bind.
    :param workspace: Directory to bind (the worktree for a Fork reuse),
        e.g. ``"/opt/work/myrepo"``.
    :param git: Optional ``git`` block. Create mode, e.g.
        ``{"branch_name": "feature/x"}``; bind mode, e.g.
        ``{"branch_name": "feature/x", "existing_worktree": True}``.
    :param user: Optional authenticated identity; sent as
        ``X-Forwarded-Email`` when set.
    :returns: The raw HTTP response.
    """
    body: dict[str, object] = {"session_id": session_id, "workspace": workspace}
    if git is not None:
        body["git"] = git
    headers = {"X-Forwarded-Email": user} if user is not None else None
    return await client.post(f"/v1/hosts/{_HOST_ID}/runners", json=body, headers=headers)


_ENTRY_TEMPLATE = "{entry}/.worktrees/{repo}/{branch}"


def _store_path_template(app: FastAPI, db_uri: str) -> None:
    """Wire a preferences store carrying the ``{entry}`` worktree template.

    Auth is off in these tests, so the launch request's owner resolves to
    ``RESERVED_USER_LOCAL``.
    """
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(
        RESERVED_USER_LOCAL, "worktree_location", {"pathTemplate": _ENTRY_TEMPLATE}
    )
    app.state.user_preferences_store = store


async def test_launch_runner_with_git_creates_worktree_and_persists_branch(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``launch_runner`` with a ``git`` block creates a worktree off the
    source repo and binds the session to the worktree path + branch.

    Proves the new worktree step on the dedicated bind endpoint: the
    request's branch reaches ``host.create_worktree``, and the resulting
    worktree path + branch are persisted on the (previously unbound)
    session row via the extended ``set_host_id``. Without the new code the
    session would bind to the source repo with ``git_branch=NULL``.
    """
    cap = register_host()
    session_id = await _bare_session(client, "wt-launch-agent")

    resp = await _launch(
        client, session_id, git={"branch_name": "feature/login", "base_branch": "main"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["runner_id"]  # a runner was bound

    # The host received exactly one create-worktree frame off the source
    # repo, carrying the requested branch + base ref.
    assert len(cap.create) == 1, f"expected one create_worktree frame, got {len(cap.create)}"
    assert cap.create[0].repo_path == _SOURCE_REPO
    assert cap.create[0].branch_name == "feature/login"
    assert cap.create[0].base_branch == "main"
    # No project on this session: no entry, so the legacy location is used.
    assert cap.create[0].entry is None
    # No stored template either: the upstream sibling layout.
    assert cap.create[0].path_template is None
    # Success path: no rollback.
    assert cap.remove == [], "worktree was rolled back on a successful launch"

    # Persisted row: workspace is the worktree path (NOT the source repo),
    # git_branch is the new branch, host_id is bound. A NULL git_branch
    # here means set_host_id didn't receive/persist the branch.
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == f"{_SOURCE_REPO}-worktrees/feature-login"
    assert conv.git_branch == "feature/login"
    assert conv.host_id == _HOST_ID


async def test_launch_runner_without_git_binds_source_dir_no_worktree(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Without a ``git`` block the endpoint binds the source directory
    directly and creates no worktree (the same-directory resume path).

    Pins that the new worktree code is inert when ``git`` is omitted:
    no ``host.create_worktree`` frame, workspace stays the source repo,
    and ``git_branch`` stays NULL.
    """
    cap = register_host()
    session_id = await _bare_session(client, "no-wt-agent")

    resp = await _launch(client, session_id, git=None)
    assert resp.status_code == 200, resp.text

    assert cap.create == [], "no worktree should be created without a git block"
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == _SOURCE_REPO
    assert conv.git_branch is None
    assert conv.host_id == _HOST_ID


async def test_workspace_only_launch_binds_existing_linked_root_and_branch(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    root = "/opt/work/sample-app/topic"
    workspace = f"{root}/src"
    cap = register_host(existing_branch="feature/topic", existing_root=root)
    session_id = await _bare_session(client, "workspace-launch-agent")
    response = await _launch(client, session_id, workspace=workspace)
    assert response.status_code == 200, response.text
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == workspace
    assert conv.worktree == root
    assert conv.git_branch == "feature/topic"
    assert conv.labels[WORKTREE_ROOT_LABEL_KEY] == worktree_root_fingerprint(root)
    assert cap.create == []
    assert cap.remove == []


async def test_workspace_only_failed_launch_never_removes_existing_tree(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    cap = register_host(
        existing_branch="feature/existing",
        existing_root="/opt/work/sample-app/existing",
        launch_status="failed",
    )
    session_id = await _bare_session(client, "workspace-failed-launch-agent")
    response = await _launch(client, session_id, workspace="/opt/work/sample-app/existing/src")
    assert response.status_code != 200
    row = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert row is not None
    assert row.worktree is None
    assert row.git_branch is None
    assert cap.remove == []


async def test_launch_runner_relays_only_a_well_formed_session_env_handoff_id(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
) -> None:
    """The host receives the CLI's opaque handoff ID; malformed IDs never reach it."""
    cap = register_host()
    session_id = await _bare_session(client, "session-env-agent")
    endpoint = f"/v1/hosts/{_HOST_ID}/runners"

    rejected = await client.post(
        endpoint,
        json={
            "session_id": session_id,
            "workspace": _SOURCE_REPO,
            "session_env_handoff_id": "../escape",
        },
    )
    assert rejected.status_code == 422, rejected.text
    assert cap.launch == []

    resp = await client.post(
        endpoint,
        json={
            "session_id": session_id,
            "workspace": _SOURCE_REPO,
            "session_env_handoff_id": "Hq3_x-9ZlaunchA",
        },
    )
    assert resp.status_code == 200, resp.text
    (launch,) = cap.launch
    assert launch.session_env_handoff_id == "Hq3_x-9ZlaunchA"


async def test_concurrent_source_launch_cannot_overtake_worktree_launch(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source-directory launch cannot bind while worktree creation is pending."""
    create_gate = asyncio.Event()
    cap = register_host(create_gate=create_gate)
    source_launch_started = asyncio.Event()
    original_launch = app.state.host_registry.startup_launch

    @contextlib.asynccontextmanager
    async def _launch_and_signal(*args: Any, **kwargs: Any):
        if cap.create_started.is_set():
            source_launch_started.set()
        async with original_launch(*args, **kwargs) as admitted:
            yield admitted

    monkeypatch.setattr(app.state.host_registry, "startup_launch", _launch_and_signal)
    session_id = await _bare_session(client, "wt-race-agent")

    worktree_launch = asyncio.create_task(
        _launch(client, session_id, git={"branch_name": "feature/b"})
    )
    await asyncio.wait_for(cap.create_started.wait(), timeout=budget(1.0))

    source_launch = asyncio.create_task(_launch(client, session_id, git=None))
    await asyncio.wait_for(source_launch_started.wait(), timeout=budget(1.0))
    assert not source_launch.done()
    create_gate.set()

    worktree_response, source_response = await asyncio.gather(worktree_launch, source_launch)
    assert worktree_response.status_code == 200, worktree_response.text
    assert source_response.status_code == 400, source_response.text
    assert len(cap.create) == 1
    assert len(cap.launch) == 1
    assert cap.launch[0].workspace == f"{_SOURCE_REPO}-worktrees/feature-b"

    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == f"{_SOURCE_REPO}-worktrees/feature-b"
    assert conv.git_branch == "feature/b"


async def test_waiting_nested_launch_restores_the_latest_binding(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    register_host(launch_status="failed")
    session_id = await _bare_session(client, "waiting-nested-launch")
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(agent_id=None)
    store.add_new_sibling(source.id, session_id, user_id=None)
    store.set_host_id(session_id, _HOST_ID, "/initial", "initial")
    launch_lock = asyncio.Lock()
    monkeypatch.setitem(hosts_routes._runner_launch_locks, session_id, launch_lock)
    waiting = asyncio.Event()
    acquire = launch_lock.acquire

    async def observe_waiter() -> bool:
        waiting.set()
        return await acquire()

    async with launch_lock:
        monkeypatch.setattr(launch_lock, "acquire", observe_waiter)
        launch = asyncio.create_task(_launch(client, session_id, git={"branch_name": "retry"}))
        await asyncio.wait_for(waiting.wait(), timeout=budget(2.0))
        store.set_host_id(session_id, _HOST_ID, "/committed", "committed")
        labels = {WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/committed")}
        store.set_labels(session_id, labels)
        committed = store.get_conversation(session_id)
        assert committed is not None

    response = await launch
    assert response.status_code == 502, response.text
    restored = store.get_conversation(session_id)
    assert restored is not None
    assert restored.runner_id is None and restored.host_id == _HOST_ID
    assert restored.workspace == "/committed" and restored.git_branch == "committed"
    assert restored.labels == committed.labels


@pytest.mark.parametrize("binding_fails", [False, True])
@pytest.mark.parametrize(
    "nested,previous_host,unbind_before_lock",
    [
        (False, None, False),
        (True, None, False),
        (True, "09f9970096984b2692af29d0712ad4b3", False),
        (True, "09f9970096984b2692af29d0712ad4b3", True),
    ],
    ids=["ordinary", "nested-unbound", "nested-other-host", "nested-unbound-during-preflight"],
)
async def test_cancellation_waits_for_host_binding_before_rollback(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    app: FastAPI,
    nested: bool,
    previous_host: str | None,
    unbind_before_lock: bool,
    binding_fails: bool,
) -> None:
    """Cancellation cannot race rollback against the host-binding write."""
    loop = asyncio.get_running_loop()
    bind_started = asyncio.Event()
    release_bind = threading.Event()
    original_set_host_id = SqlAlchemyConversationStore.set_host_id

    def _delayed_set_host_id(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(bind_started.set)
        assert release_bind.wait(timeout=budget(2.0))
        if binding_fails:
            raise RuntimeError("host binding persistence failed")
        return original_set_host_id(*args, **kwargs)

    cap = register_host()
    session_id = await _bare_session(client, "wt-bind-cancel-agent")
    store = SqlAlchemyConversationStore(db_uri)
    if nested:
        app.state.sibling_session_destinations = lambda: SiblingSessionDestinations.ANY_HOST
        source = store.create_conversation(agent_id=None)
        store.add_new_sibling(source.id, session_id, user_id=None)
        if previous_host is not None:
            HostStore(db_uri).upsert_on_connect(previous_host, "source", RESERVED_USER_LOCAL)
            store.set_host_id(session_id, previous_host, workspace="/previous", git_branch="main")
    previous = store.get_conversation(session_id)
    if unbind_before_lock:
        resolve_harness = hosts_routes._resolve_agent_harness

        async def unbind_during_preflight(*args: Any, **kwargs: Any) -> str | None:
            nonlocal previous
            harness = await resolve_harness(*args, **kwargs)
            store.clear_host_binding(session_id)
            previous = store.get_conversation(session_id)
            return harness

        monkeypatch.setattr(hosts_routes, "_resolve_agent_harness", unbind_during_preflight)
    assert previous is not None
    monkeypatch.setattr(SqlAlchemyConversationStore, "set_host_id", _delayed_set_host_id)

    launch_task = asyncio.create_task(
        _launch(client, session_id, git={"branch_name": "feature/cancel"})
    )
    assert await asyncio.wait_for(bind_started.wait(), timeout=budget(2.0))
    launch_task.cancel()
    release_bind.set()
    with pytest.raises(asyncio.CancelledError):
        _ = await launch_task

    await asyncio.wait_for(cap.remove_started.wait(), timeout=budget(1.0))
    assert len(cap.remove) == 1
    assert cap.launch == []
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert previous is not None
    assert conv.runner_id is None
    assert conv.host_id == previous.host_id
    assert conv.workspace == previous.workspace
    assert conv.git_branch == previous.git_branch
    assert conv.labels == previous.labels

    monkeypatch.setattr(SqlAlchemyConversationStore, "set_host_id", original_set_host_id)
    retry = await _launch(client, session_id, git=None)
    assert retry.status_code == 200, retry.text


async def test_launch_runner_with_existing_worktree_persists_without_creating(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """``git.existing_worktree`` binds the existing worktree dir and records
    its branch without creating a worktree (the existing-worktree resume path).

    The workspace is already a worktree, so no ``host.create_worktree``
    frame is sent; ``branch_name`` is persisted as ``git_branch`` so the
    sidebar shows it and the opt-in delete flow can offer to remove it.
    """
    cap = register_host()
    session_id = await _bare_session(client, "existing-wt-agent")

    resp = await _launch(
        client,
        session_id,
        git={"branch_name": "feature/existing", "existing_worktree": True},
    )
    assert resp.status_code == 200, resp.text

    assert cap.create == [], "no worktree should be created for an existing worktree"
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == _SOURCE_REPO
    assert conv.git_branch == "feature/existing"
    assert conv.host_id == _HOST_ID


async def test_launch_runner_can_choose_new_tree_after_old_archive_removal(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    cap = register_host()
    session_id = await _bare_session(client, "replacement-wt-agent")
    store = SqlAlchemyConversationStore(db_uri)
    old_root = "/opt/work/sample-app/removed"
    store.set_host_id(session_id, _HOST_ID, workspace=old_root, git_branch="feature/old")
    archived = store.update_conversation(session_id, archived=True)
    assert archived is not None
    store.set_labels(
        session_id,
        {
            ARCHIVE_WORKTREE_ADMISSION_FENCE_LABEL_KEY: worktree_admission_fingerprint(
                _HOST_ID, old_root
            ),
            ARCHIVE_REMOVED_WORKTREE_LABEL_KEY: str(archived.archive_revision),
        },
    )
    store.update_conversation(session_id, archived=False)

    response = await _launch(
        client,
        session_id,
        git={"branch_name": "feature/new", "existing_worktree": True},
    )
    assert response.status_code == 200, response.text
    assert len(cap.launch) == 1
    assert cap.create == []
    rebound = store.get_conversation(session_id)
    assert rebound is not None
    assert rebound.workspace == _SOURCE_REPO
    assert rebound.git_branch == "feature/new"


async def test_launch_runner_rolls_back_worktree_on_launch_failure(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """When the host fails the launch, the just-created worktree is
    rolled back AND the runner binding is cleared so the picker can retry.

    The worktree is created (status ok) but the launch reports
    ``failed`` → the endpoint returns 502, sends a
    ``host.remove_worktree`` for the created worktree, and clears the
    session's ``runner_id``. If the rollback were missing, ``cap.remove``
    would be empty; if the binding weren't cleared, ``runner_id`` would
    stay set and a retry would dead-end on the atomic ``set_runner_id``
    CAS with "session already has a runner bound" (the whole point of the
    fork-resume picker is that the user can retry after a failed bind).
    """
    cap = register_host(launch_status="failed")
    session_id = await _bare_session(client, "wt-rollback-agent")

    resp = await _launch(client, session_id, git={"branch_name": "feature/x"})

    # Launch failed → 502 (host fault), as the no-git path already does.
    assert resp.status_code == 502, resp.text
    # The worktree was created, then removed (rollback fired) for the same path.
    assert len(cap.create) == 1
    assert len(cap.remove) == 1, "expected a rollback remove_worktree frame after launch failure"
    created_path = f"{_SOURCE_REPO}-worktrees/feature-x"
    assert cap.remove[0].worktree_path == created_path
    assert cap.remove[0].delete_branch is True  # orphan branch also cleaned up

    # The session is fully unbound so the DB matches the host's actual
    # state (worktree removed) and a retry starts clean. A non-None
    # runner_id would stick the session as "already bound"; a leftover
    # workspace/git_branch would point at the deleted worktree/branch and
    # could wrongly trigger worktree-cleanup paths (git_branch IS NOT NULL).
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.runner_id is None, (
        "runner_id should be cleared after a failed launch so the picker can "
        f"rebind; got {conv.runner_id!r} (retry would 400 'already has a runner bound')"
    )
    assert conv.host_id is None, f"host_id should be cleared on rollback; got {conv.host_id!r}"
    assert conv.workspace is None, (
        f"workspace should be cleared (worktree was removed); got {conv.workspace!r}"
    )
    assert conv.git_branch is None, (
        f"git_branch should be cleared (branch was removed); got {conv.git_branch!r}"
    )


async def test_launch_runner_rolls_back_worktree_on_canonicalize_failure(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """F-B3: a host.stat failure resolving the just-created worktree's
    canonical path must not leak it.

    The worktree is created (status ok), but the follow-up ``host.stat``
    that canonicalises its path fails — before the session row is ever
    bound. Without the fix, the worktree would be created on the host and
    never rolled back (the failure propagated past ``_rollback_worktree``
    unnoticed).
    """
    created_path = f"{_SOURCE_REPO}-worktrees/feature-x"
    cap = register_host(stat_fails_for=lambda path: path == created_path)
    session_id = await _bare_session(client, "wt-canonicalize-rollback-agent")

    resp = await _launch(client, session_id, git={"branch_name": "feature/x"})

    assert resp.status_code == 400, resp.text
    assert len(cap.create) == 1
    assert len(cap.remove) == 1, "expected a rollback remove_worktree frame after stat failure"
    assert cap.remove[0].worktree_path == created_path
    assert cap.remove[0].delete_branch is True

    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.runner_id is None
    assert conv.host_id is None
    assert conv.workspace is None


async def test_launch_runner_retry_succeeds_after_failed_launch(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A second bind succeeds after the first launch failed.

    End-to-end proof of the cleared-binding fix: a failed launch (502)
    must leave the session re-bindable. The retry creates a fresh
    worktree and binds the runner. Without clearing ``runner_id`` on the
    first failure, this retry returns 400 "session already has a runner
    bound" — the dead-end the fork-resume picker would otherwise hit.
    """
    register_host(launch_status="failed")
    session_id = await _bare_session(client, "wt-retry-agent")

    first = await _launch(client, session_id, git={"branch_name": "feature/x"})
    assert first.status_code == 502, first.text

    # Re-register the host to launch successfully this time (newest-wins
    # replaces the failing connection), then retry the bind.
    cap_ok = register_host(launch_status="launched")
    second = await _launch(client, session_id, git={"branch_name": "feature/y"})

    # Retry binds cleanly — proves runner_id was released by the failure.
    assert second.status_code == 200, second.text
    assert second.json()["runner_id"]
    assert len(cap_ok.create) == 1, "retry created a fresh worktree off the source repo"
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == f"{_SOURCE_REPO}-worktrees/feature-y"
    assert conv.git_branch == "feature/y"


async def test_launch_runner_rollback_preserves_existing_branch(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A failed launch after an ``existing_branch`` recreate must NOT
    delete the branch.

    The deleted-worktree recreate path checks out a branch that predates
    the request (it may carry unpushed commits). Rollback still removes
    the just-recreated directory, but ``delete_branch`` must be False —
    ``git branch -D`` here would destroy the user's work.
    """
    cap = register_host(launch_status="failed")
    session_id = await _bare_session(client, "wt-existing-branch-rollback-agent")

    resp = await _launch(
        client,
        session_id,
        git={"branch_name": "feature/x", "existing_branch": True},
    )

    assert resp.status_code == 502, resp.text
    assert len(cap.create) == 1
    assert cap.create[0].existing_branch is True
    assert len(cap.remove) == 1, "rollback must still remove the recreated worktree dir"
    assert cap.remove[0].delete_branch is False, (
        "rollback of an existing-branch recreate must preserve the user's "
        "pre-existing branch (unpushed commits would be lost)"
    )
    # The session is still fully unbound so a retry starts clean.
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.runner_id is None
    assert conv.git_branch is None


# ── R-PLACE at launch_runner ─────────────────────────────────────────────


async def test_launch_runner_reuse_binds_the_picked_directory(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Scenario 20: a no-git Fork reuse of a nested directory launches there.

    The user picked ``T`` inside the entry (the Fork dialog pre-fills the
    source's effective worktree) and sent no git options, so nothing is
    created or recorded: the session launches in ``T``.
    """
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(entries=[(_HOST_ID, _ENTRY)])
    session_id = await _project_session(client, db_uri)

    response = await _launch(client, session_id, workspace=f"{_ENTRY}/nested", git=None)

    assert response.status_code == 200, response.text
    assert cap.create == [], "a Fork reuse must not create a worktree"
    assert len(cap.launch) == 1
    assert cap.launch[0].workspace == f"{_ENTRY}/nested"
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == f"{_ENTRY}/nested"
    assert conv.worktree is None
    assert conv.host_id == _HOST_ID


async def test_launch_runner_binds_an_existing_worktree_inside_the_entry(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Binding an existing worktree inside the entry launches in it."""
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(entries=[(_HOST_ID, _ENTRY)])
    session_id = await _project_session(client, db_uri)
    existing = f"{_ENTRY}/.worktrees/omnigent/task"

    response = await _launch(
        client,
        session_id,
        workspace=existing,
        git={"branch_name": "task/fix", "existing_worktree": True},
    )

    assert response.status_code == 200, response.text
    assert cap.create == []
    assert cap.launch[0].workspace == existing
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == existing
    assert conv.worktree == existing


async def test_launch_runner_git_create_at_entry_sources_the_checkout(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A branch created with the entry picked sources the checkout and launches in it."""
    cap = register_host()
    _store_path_template(app, db_uri)
    app.state.project_host_binding_store = _ProjectDirs(
        entries=[(_HOST_ID, _ENTRY)], bindings=[(_HOST_ID, _CHECKOUT)]
    )
    session_id = await _project_session(client, db_uri)

    response = await _launch(
        client, session_id, workspace=_ENTRY, git={"branch_name": "feature/x"}
    )

    assert response.status_code == 200, response.text
    assert len(cap.create) == 1
    assert cap.create[0].repo_path == _CHECKOUT, "the worktree must come from the checkout"
    # The project's entry and the owner's stored template both travel with
    # the frame, and the fake host renders the path from them (entry + repo
    # dir name + sanitized branch).
    assert cap.create[0].entry == _ENTRY
    assert cap.create[0].path_template == _ENTRY_TEMPLATE
    created = "/opt/work/entry/.worktrees/omnigent/feature-x"
    assert cap.launch[0].workspace == created
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == created
    assert conv.worktree == created
    assert conv.git_branch == "feature/x"


async def test_launch_runner_git_create_at_entry_without_template_uses_sibling(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Same entry checkout, no stored template: the upstream sibling layout.

    The frame still carries the project's entry, but with no
    ``worktree_location`` preference the fake host's real resolver falls
    back to ``<checkout>-worktrees/<branch>``.
    """
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(
        entries=[(_HOST_ID, _ENTRY)], bindings=[(_HOST_ID, _CHECKOUT)]
    )
    session_id = await _project_session(client, db_uri)

    response = await _launch(
        client, session_id, workspace=_ENTRY, git={"branch_name": "feature/x"}
    )

    assert response.status_code == 200, response.text
    assert len(cap.create) == 1
    assert cap.create[0].repo_path == _CHECKOUT
    assert cap.create[0].entry == _ENTRY
    assert cap.create[0].path_template is None
    sibling = "/opt/work/entry/fork/omnigent-worktrees/feature-x"
    assert cap.launch[0].workspace == sibling
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == sibling
    assert conv.worktree == sibling
    assert conv.git_branch == "feature/x"


@pytest.mark.parametrize(
    ("checkout", "allowed"),
    [(_CHECKOUT, True), ("/opt/work/other/omnigent", False)],
)
async def test_launch_runner_checkout_meets_the_agent_boundary_before_the_cut(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    checkout: str,
    allowed: bool,
) -> None:
    """A branch created with the entry picked validates the checkout it swaps to.

    The entry passes the agent's boundary; a checkout outside it is refused
    with 400 before any ``host.create_worktree`` frame.
    """
    from omnigent.server.routes import _workspace_validation

    seen: list[str] = []

    async def _validate(*, workspace: str, **kwargs: object) -> str:
        seen.append(workspace)
        if workspace != _ENTRY and not workspace.startswith(f"{_ENTRY}/"):
            raise _workspace_validation.WorkspaceValidationError(
                f"workspace '{workspace}' is outside the agent's required path"
            )
        return workspace

    monkeypatch.setattr(_workspace_validation, "validate_workspace", _validate)
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(
        entries=[(_HOST_ID, _ENTRY)], bindings=[(_HOST_ID, checkout)]
    )
    session_id = await _project_session(client, db_uri)

    response = await _launch(
        client, session_id, workspace=_ENTRY, git={"branch_name": "feature/x"}
    )

    if allowed:
        assert response.status_code == 200, response.text
        assert [frame.repo_path for frame in cap.create] == [checkout]
        # The created worktree is canonicalised through the same validator.
        assert seen == [_ENTRY, checkout, f"{checkout}-worktrees/feature-x"]
    else:
        assert seen == [_ENTRY, checkout]
        assert response.status_code == 400, response.text
        assert "outside the agent's required path" in response.json()["detail"]
        assert cap.create == []
        assert cap.launch == []


async def test_launch_runner_sends_the_entry_even_outside_it(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """The project's entry is sent whenever it exists on the host.

    The picked directory here is not the entry, so the worktree keeps
    sourcing from it — but the host still learns the entry, which is what
    decides where a worktree created from the entry would go.
    """
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(entries=[(_HOST_ID, _ENTRY)])
    session_id = await _project_session(client, db_uri)

    response = await _launch(client, session_id, git={"branch_name": "feature/y"})

    assert response.status_code == 200, response.text
    assert len(cap.create) == 1
    assert cap.create[0].repo_path == _SOURCE_REPO
    assert cap.create[0].entry == _ENTRY


@pytest.mark.parametrize(
    ("base_branch", "expected_base"),
    [(None, "release"), ("topic/base", "topic/base")],
)
async def test_launch_runner_new_branch_base_falls_back_to_code_repository(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    base_branch: str | None,
    expected_base: str,
) -> None:
    """A project launch's new branch forks from its code repo default; explicit wins."""
    cap = register_host()
    SqlAlchemyProjectStore(db_uri).create(_PROJECT_ID, "Code project", None)
    repositories = SqlAlchemyProjectRepositoryStore(db_uri)
    repositories.apply_repository(
        project_id=_PROJECT_ID,
        name="root",
        remote_url="https://git.example.test/x.git",
        default_branch="release",
        role="code",
    )
    app.state.project_repository_store = repositories
    session_id = await _project_session(client, db_uri)
    git: dict[str, object] = {"branch_name": "feature/x"}
    if base_branch is not None:
        git["base_branch"] = base_branch

    response = await _launch(client, session_id, git=git)

    assert response.status_code == 200, response.text
    assert len(cap.create) == 1, cap.create
    assert cap.create[0].base_branch == expected_base


async def test_launch_runner_project_without_entry_on_host_is_unchanged(
    app: FastAPI,
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A project with no entry on this host binds the picked directory, as today."""
    cap = register_host()
    app.state.project_host_binding_store = _ProjectDirs(entries=[("b" * 32, _ENTRY)])
    session_id = await _project_session(client, db_uri)

    response = await _launch(client, session_id, git=None)

    assert response.status_code == 200, response.text
    assert cap.launch[0].workspace == _SOURCE_REPO
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    assert conv.workspace == _SOURCE_REPO
    assert conv.worktree is None


@pytest.mark.parametrize("launch_status", ["launched", "failed"])
@pytest.mark.parametrize("inherited_identity", [True, False])
async def test_launch_runner_preserves_subdirectory_and_rolls_back_root(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    launch_status: str,
    inherited_identity: bool,
) -> None:
    """Launch in the selected subdirectory, but remove the whole worktree on failure."""
    root = f"{_SOURCE_REPO}-worktrees/feature-subdir"
    workspace = f"{root}/packages/app"
    cap = register_host(workspace=workspace, launch_status=launch_status)
    session_id = await _bare_session(client, "subdirectory-launch-agent")
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    previous_root = worktree_root_fingerprint(_SOURCE_REPO) if inherited_identity else None
    if previous_root is not None:
        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {WORKTREE_ROOT_LABEL_KEY: previous_root}
        )
    response = await client.post(
        f"/v1/hosts/{_HOST_ID}/runners",
        json={
            "session_id": session_id,
            "workspace": f"{_SOURCE_REPO}/packages/app",
            "git": {"branch_name": "feature/subdir"},
        },
    )
    assert response.status_code == (200 if launch_status == "launched" else 502), response.text
    assert cap.create[0].repo_path == f"{_SOURCE_REPO}/packages/app"
    assert cap.launch[0].workspace == workspace
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    if launch_status == "launched":
        assert conv.workspace == workspace
        assert conv.labels[WORKTREE_ROOT_LABEL_KEY] == worktree_root_fingerprint(root)
        assert cap.remove == []
    else:
        assert conv.workspace is None
        assert cap.remove[0].worktree_path == root
        assert conv.labels.get(WORKTREE_ROOT_LABEL_KEY) == previous_root


@pytest.mark.parametrize("different_worktree", [True, False])
@pytest.mark.parametrize("launch_status", ["launched", "failed"])
async def test_bind_existing_subdirectory_preserves_inherited_cleanup_root(
    register_host: RegisterHost,
    client: httpx.AsyncClient,
    db_uri: str,
    different_worktree: bool,
    launch_status: str,
) -> None:
    """Binding a fork in the same directory keeps its source's cleanup identity."""
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    cap = register_host(launch_status=launch_status)
    workspace = "/other-worktree" if different_worktree else f"{_SOURCE_REPO}/web"
    session_id = await _bare_session(client, "bind-existing-subdir")
    store = SqlAlchemyConversationStore(db_uri)
    expected = worktree_root_fingerprint(_SOURCE_REPO)
    store.set_labels(session_id, {WORKTREE_ROOT_LABEL_KEY: expected})
    response = await client.post(
        f"/v1/hosts/{_HOST_ID}/runners",
        json={
            "session_id": session_id,
            "workspace": workspace,
            "git": {"branch_name": "feature/login", "existing_worktree": True},
        },
    )
    assert response.status_code == (200 if launch_status == "launched" else 502), response.text
    conv = store.get_conversation(session_id)
    assert conv is not None
    if different_worktree and launch_status == "launched":
        assert WORKTREE_ROOT_LABEL_KEY not in conv.labels
    else:
        assert conv.labels[WORKTREE_ROOT_LABEL_KEY] == expected
    assert conv.workspace == (workspace if launch_status == "launched" else None)
    assert cap.create == []


async def test_launch_runner_reads_the_authenticated_owners_template(
    auth_app: FastAPI,
    register_host: RegisterHost,
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """With auth on, the launching user's own template is read, not ``"local"``'s.

    Bob and the reserved local owner each hold a different template, so a
    hard-coded owner would surface in the frame: it must carry alice's.
    """
    alice = "alice@example.com"
    store = SqlAlchemyUserPreferencesStore(db_uri)
    store.patch_namespace(alice, "worktree_location", {"pathTemplate": _ENTRY_TEMPLATE})
    store.patch_namespace(
        "bob@example.com", "worktree_location", {"pathTemplate": "/data/wt/{repo}/{branch}"}
    )
    store.patch_namespace(
        RESERVED_USER_LOCAL, "worktree_location", {"pathTemplate": "/tmp/local/{repo}/{branch}"}
    )
    auth_app.state.user_preferences_store = store
    cap = register_host(app_override=auth_app, owner=alice)
    session_id = await _bare_session(auth_client, "wt-auth-owner-agent", user=alice)

    response = await _launch(auth_client, session_id, git={"branch_name": "feature/x"}, user=alice)

    assert response.status_code == 200, response.text
    assert len(cap.create) == 1, cap.create
    assert cap.create[0].path_template == _ENTRY_TEMPLATE
